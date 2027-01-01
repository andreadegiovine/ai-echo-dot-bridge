"""Musica via Sendspin: il bridge fa da server di musica per l'Echo, come Music Assistant (aiosendspin, la libreria di
riferimento che usa Music Assistant).

Così la musica non passa dal media player ma dal lettore Sendspin di hassmic, e l'Echo si comporta come Alexa:
  - quando dici "Alexa" o arriva un annuncio abbassa la musica (Music ducking, 16 dB di default) e poi la rialza,
    senza interromperla; le risposte e gli annunci si sentono sopra la musica
  - mentre suona un timer o una sveglia la abbassa invece il bridge (Fader): l'Echo non lo fa
  - "Alexa, stop" la mette in pausa, il tasto azione la mette in pausa e la riprende
  - con più Echo che hanno sentito "Alexa", la abbassano tutti
  - un Echo con lo schermo mostra titolo, artista, album, copertina e la barra del tempo, che si può trascinare
L'abbinamento usa il token che l'Echo dà al bridge sul collegamento ESPHome cifrato, come fa Home Assistant con Music
Assistant: nessun passaggio a mano.
"""
import asyncio
import base64
import collections
import logging
import os
import socket
import sys
import time
from dataclasses import replace

import aiohttp
import numpy as np
from aiosendspin.models.types import AudioCodec, MediaCommand, PairMethod
from aiosendspin.noise import FileServerPairingStore, Identity, decode_psk_token
from aiosendspin.noise.pairing import PairingAttempt
from aiosendspin.server import AudioFormat, SendspinServer
from aiosendspin.server.roles.controller.events import (ControllerPauseEvent, ControllerPlayEvent, ControllerSeekEvent,
                                                         ControllerStopEvent)
from aiosendspin.server.roles.metadata.state import Metadata

from . import audio, cover
from . import config as c
from .music import track_info

log = logging.getLogger("echo-bridge")
RATE, CH = 48000, 2
CHUNK = RATE // 10 * CH * 2                    # 100 ms di PCM s16le stereo
FMT = AudioFormat(sample_rate=RATE, bit_depth=16, channels=CH)
BUFFER_US = 5_000_000                          # quanto audio tenere sull'Echo: copre gli intoppi del Wi-Fi e del bridge (ne accetta 10 s)
READ_AHEAD_S = 60                              # quanto audio tenere qui: copre quelli della sorgente
DRY_S = 0.3                                    # scorta finita: si ferma la barra e si aspetta di averne altra
REFILL_S = (5, 10, 20)                         # quanta, la prima volta, la seconda e poi
LAG_S, SLOW_LINK_S = 1.5, 2                    # audio che l'Echo non ha ancora ricevuto, e per quanto: il Wi-Fi non regge
PLAYER_S, SETUP_RETRY_S = 20, 30               # lettore che non risponde: avviso nel log; server non partito: nuovo tentativo
OFFLINE_S = 10                                 # Echo sparito mentre suona: oltre, in pausa dov'era
KEEP_S = 10                                    # a brano finito lo schermo aspetta il prossimo, poi si svuota
RING_GAIN = 10 ** (-16 / 20)                   # musica mentre suona un timer: come "Music ducking" dell'Echo


class Offline(Exception):
    """L'Echo non c'è più da OFFLINE_S."""


def short_queue(addr):
    """Una connessione in cui il sistema non accetta più di così oltre a quello in viaggio (di suo arriva a qualche MB): solo
    così si vede se il Wi-Fi non sta al passo, e l'audio in ritardo si può scartare invece di mandarlo inutilmente."""
    s = socket.socket(*addr[:3])
    if sys.platform == "linux":
        s.setsockopt(socket.IPPROTO_TCP, 25, 16384)               # TCP_NOTSENT_LOWAT: in Python non ha un nome
    return s


class Fader:
    """Il volume della musica nel tempo: cambia gradualmente, a partire da un istante dell'orologio del server."""
    WAIT_US, RAMP_US = 500_000, 200_000            # l'Echo suona ancora fino a 300 ms di quello che aveva già

    def __init__(self, gain=1.0):
        self.old = self.gain = gain
        self.at = 0

    def turn(self, gain, now_us):
        self.old, self.gain, self.at = self.gain, gain, now_us + self.WAIT_US

    def apply(self, pcm, start_us):
        if self.gain == 1.0 and start_us >= self.at + self.RAMP_US:
            return pcm
        x = np.frombuffer(pcm, dtype="<i2").reshape(-1, CH)
        t = start_us - self.at + np.arange(len(x)) * (1e6 / RATE)
        g = np.interp(t, (0, self.RAMP_US), (self.old, self.gain))
        return np.rint(x * g[:, None]).astype("<i2").tobytes()


class SendspinHub:
    """Un solo server Sendspin per tutto il bridge, con identità e abbinamenti salvati in STATE_DIR."""

    def __init__(self):
        self.server = None
        self._lock = asyncio.Lock()

    async def get(self):
        async with self._lock:
            if self.server is None:
                os.makedirs(c.STATE_DIR, mode=0o700, exist_ok=True)
                idp = os.path.join(c.STATE_DIR, "sendspin_identity")
                try:
                    ident = Identity.from_private_bytes(base64.b64decode(open(idp).read().strip()))
                except (OSError, ValueError):
                    ident = Identity.generate()
                    with open(os.open(idp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
                        f.write(base64.b64encode(ident.private_bytes).decode() + "\n")
                store = await FileServerPairingStore.open(os.path.join(c.STATE_DIR, "sendspin_pairings.json"))
                web = aiohttp.ClientSession(connector=aiohttp.TCPConnector(socket_factory=short_queue),
                                            timeout=aiohttp.ClientTimeout(total=30))
                server = SendspinServer(asyncio.get_running_loop(), ident, "ai-echo-dot-bridge", pairing_store=store, client_session=web)
                try:
                    await server.start_server(port=c.SENDSPIN_SERVER_PORT, host=c.HTTP_HOST, discover_clients=False)
                except BaseException:                             # porta occupata: al prossimo tentativo si ricomincia da capo
                    await web.close()
                    raise
                self.server = server
                log.info("server di musica Sendspin pronto (porta %d)", c.SENDSPIN_SERVER_PORT)
            return self.server


class SendspinMusic:
    def __init__(self, echo, hub: SendspinHub):
        self.echo, self.hub = echo, hub
        self.server = None
        self.client_id = None
        self.ready = self._setting = False
        self.session = None             # dict: url, headers, title, live, position; se ci sono, i dati di track_info
        self.state = "idle"             # idle | playing | paused
        self.saved = echo.url_music.saved
        self.paused_by = self.reason = None                       # come in music.Music
        self._feeder = None
        self._stream_lock = asyncio.Lock()                        # un flusso alla volta: il nuovo aspetta che il vecchio chiuda
        self._cover = None                                        # task che scarica la copertina
        self._cover_url = None                                    # quella sullo schermo, o in arrivo
        self._clear_timer = None
        self._started_at = 0.0
        self._slow_links = 0                                      # brani in cui il Wi-Fi non ha retto il FLAC
        self._sent_s = 0.0
        self._group = None
        self._ringing = False                                     # suona un timer o una sveglia

    # ------------------------------------------------------------ abbinamento

    async def setup(self):
        """Dopo il collegamento ESPHome. Se il lettore non è pronto continua a provare finché l'Echo è collegato: intanto la musica esce
        dal media player, che per la voce la interrompe invece di abbassarla."""
        if self._setting:
            return
        self._setting = True
        try:
            while self.echo.connected and not self.ready:
                try:
                    if not await self._setup():
                        return
                except (OSError, RuntimeError) as e:
                    log.warning("%s: musica Sendspin non pronta (%s), riprovo tra %d s", self.echo.name, e or type(e).__name__, SETUP_RETRY_S)
                    await asyncio.sleep(SETUP_RETRY_S)
        finally:
            self._setting = False

    async def _setup(self):
        """Token dall'Echo, abbinamento (la prima volta), lettore pronto. False se questo Echo non ha Sendspin."""
        try:
            tok_resp = await asyncio.wait_for(self.echo.cli.sendspin_pairing_token(), 5)
        except Exception as e:                                    # noqa: BLE001 - Echo senza Sendspin (-z 0) o vecchio
            log.info("%s: Sendspin non disponibile (%s): musica dal media player", self.echo.name, e or type(e).__name__)
            return False
        if not tok_resp.token:
            log.info("%s: Sendspin non disponibile (%s): musica dal media player", self.echo.name, tok_resp.status)
            return False
        tok = decode_psk_token(tok_resp.token)
        self.client_id = tok.client_id
        self.server = await self.hub.get()
        paired = any(r.client_id == tok.client_id for r in await self.server.pairing_store.list_records())
        attempt = None if paired else PairingAttempt(method=PairMethod.PAIRING_PSK, pairing_psk=tok.pairing_psk,
                                                     client_id=tok.client_id)
        url = f"ws://{self.echo.target.host}:{c.SENDSPIN_ECHO_PORT}/sendspin"
        self.server.connect_to_client(url, retry_initial_connection=True, retry_indefinitely=True, pairing_attempt=attempt)
        began, old = time.monotonic(), self.echo.url_music
        told = False
        while (cl := self.server.get_client(self.client_id)) is None or cl.role("player@v1") is None:
            if not self.echo.connected:                           # ci si torna al prossimo collegamento
                return True
            if not told and time.monotonic() - began > PLAYER_S:
                told = True
                log.warning("%s: il lettore Sendspin non risponde: per ora musica dal media player", self.echo.name)
            await asyncio.sleep(0.1)
        while old.playing or old.interrupted or old.status()["state"] == "playing":      # finisce prima il brano che c'è
            if not self.echo.connected:
                return True
            await asyncio.sleep(0.2)
        self.ready = True
        if self.session is None and old.session and not old.playing and not old.interrupted:    # brano di prima del riavvio
            self.session, self.state, self.paused_by, old.session = old.session, "paused", old.paused_by, None
            self._watch(self._client().group)                     # sullo schermo torna in pausa, e si riprende da lì
            self._show()
        log.info("%s: lettore Sendspin %s: la musica si abbassa per voce, annunci e timer",
                 self.echo.name, "abbinato" if not paired else "collegato")
        return True

    def _client(self):
        cl = self.server.get_client(self.client_id) if self.server else None
        if cl is None or cl.role("player@v1") is None:
            raise RuntimeError(f"il lettore Sendspin di {self.echo.name} non è collegato")
        return cl

    def _watch(self, group):
        if group is self._group:
            return
        self._group, self._cover_url = group, None
        ctl = group.group_role("controller")
        if ctl is not None:
            ctl.set_supported_commands([MediaCommand.PLAY, MediaCommand.PAUSE, MediaCommand.STOP, MediaCommand.SEEK])
        group.add_event_listener(self._on_group_event)

    def _on_group_event(self, group, ev):
        if group is not self._group:
            return
        if isinstance(ev, ControllerPauseEvent) and self.state == "playing":
            log.info("%s: pausa dall'Echo (\"stop\" o tasto)", self.echo.name)
            self.pause("echo")
        elif isinstance(ev, ControllerPlayEvent) and self.state == "paused":
            log.info("%s: ripresa dall'Echo (tasto)", self.echo.name)
            self.resume()
        elif isinstance(ev, ControllerStopEvent):
            self.stop()
        elif isinstance(ev, ControllerSeekEvent) and self.session and self._duration():
            self.seek(ev.position_ms / 1000)

    # ------------------------------------------------------------ comandi (stessa interfaccia di music.Music)

    def status(self):
        if not self.session:
            return {"state": "idle", "reason": self.reason, "backend": "sendspin"}
        s = self.session
        return {"state": self.state, **({"paused_by": self.paused_by} if self.state == "paused" else {}), "title": s["title"], "url": s["url"],
                **track_info(s), "position": round(self._position()), "live": s["live"], "backend": "sendspin"}

    def ringing(self, on):
        """L'Echo ha cominciato, o finito, di far suonare un timer: il flusso in corso se ne accorge da solo."""
        if on != self._ringing and self.state == "playing":
            log.info("%s: %s", self.echo.name, "suona un timer: musica abbassata" if on else "timer finito di suonare: musica al volume di prima")
        self._ringing = on

    def _position(self):
        if self.state != "playing":
            return self.session["position"]
        played = min(self._sent_s, time.monotonic() - self._started_at)
        return self.session["position"] + max(0.0, played)

    def play(self, url, title="", headers=None, seek=0.0, live=False, info=None):
        audio.check_url(url)
        self._client()                                            # se non c'è, il brano di prima resta com'è
        self.session = {"url": url, "title": title or url, "headers": headers or {}, "live": live, "position": float(seek),
                        **(info or {})}
        self._start()
        return self.status()

    def pause(self, by="tool"):
        if self.session and self.state == "playing":
            self.session["position"] = self._position()
            self._cancel()
            self.state, self.paused_by = "paused", by
            self.saved.save(self.session)
            self._show()
            log.info("%s: musica in pausa a %d s", self.echo.name, self.session["position"])
            self._event("paused", by=by)
        return self.status()

    def resume(self):
        if self.session and self.state != "playing":
            self._start()
        return self.status()

    def stop(self):
        if self.session:
            log.info("%s: musica fermata", self.echo.name)
        self._cancel()
        self.session, self.state, self.reason = None, "idle", "stopped"
        self.saved.save(None)
        self._clear()
        return self.status()

    def seek(self, position):
        """Dalla barra sullo schermo: se suona riparte da lì, se è in pausa ci resta."""
        self.session["position"] = min(max(0.0, position), self._duration())
        log.info("%s: spostato a %d s dallo schermo", self.echo.name, self.session["position"])
        if self.state == "playing":
            self._freeze(self.session["position"])                # la barra aspetta lì che l'audio riparta
            self._start()
        else:
            self.saved.save(self.session)
            self._show()

    # ------------------------------------------------------------ schermo (dove c'è: senza, questi ruoli non hanno membri)

    def _duration(self):
        return None if self.session["live"] else self.session.get("duration")

    def _role(self, family):
        return self._group.group_role(family) if self._group is not None else None

    def _show(self, heard_us=None, played=0.0):
        """Titolo e posizione del brano. heard_us: l'istante in cui si sente l'audio dopo i primi played secondi; None: è in
        pausa."""
        s, playing = self.session, heard_us is not None
        duration = self._duration()
        ctl, meta = self._role("controller"), self._role("metadata")
        if ctl is not None:
            ctl.set_seek_max_ms(round(duration * 1000) if duration else None)
        if meta is not None:
            position = round((s["position"] + played) * 1000)
            if s["live"]:                                         # una diretta non ha posizione; in pausa però ne serve una,
                position = None if playing else 0                 # o l'Echo la crede finita e chiude la pagina
            meta.set_metadata(Metadata(
                title=str(s["title"]) if s["title"] != s["url"] else "Musica", artist=s.get("artist"), album=s.get("album"),
                track_progress=position, track_duration=round(duration * 1000) if duration else None,
                playback_speed=1000 if playing else 0, timestamp_us=heard_us))
            if not playing:
                meta.seek(position)                               # anche se non è cambiata: vedi _freeze
        self._show_cover()

    def _freeze(self, position=None):
        """Ferma la barra dov'è. Va ripetuto dopo ogni stop del flusso: per l'Echo un gruppo fermo è musica finita, e dopo
        5 s chiude la pagina, finché non riceve una posizione a velocità 0, che è una pausa."""
        meta = self._role("metadata")
        now = meta.metadata if meta is not None else None
        if now is None:
            return
        at = (meta.track_progress or 0) if position is None else round(position * 1000)
        meta.set_metadata(replace(now, track_progress=at, playback_speed=0, timestamp_us=None))
        meta.seek(at)

    def _clear(self):
        """Toglie tutto dallo schermo."""
        self._cancel_clear()
        ctl, meta = self._role("controller"), self._role("metadata")
        if ctl is not None:
            ctl.set_seek_max_ms(None)
        if meta is not None:
            meta.clear()
        self._show_cover()

    def _clear_later(self):
        self._cancel_clear()
        self._clear_timer = asyncio.get_running_loop().call_later(KEEP_S, self._clear)

    def _cancel_clear(self):
        if self._clear_timer is not None:
            self._clear_timer.cancel()
            self._clear_timer = None

    def _show_cover(self):
        """La copertina del brano attuale, in un task a parte: l'audio non la aspetta mai."""
        art = self._role("artwork")
        url = (self.session or {}).get("image")
        if art is None or url == self._cover_url:                 # già sullo schermo o in arrivo
            return
        if self._cover is not None:
            self._cover.cancel()                                  # di un altro brano: non deve più arrivare
        self._cover_url = url
        self._cover = asyncio.get_running_loop().create_task(self._load_cover(art, url, bool(url and self.session["live"])))

    async def _load_cover(self, art, url, logo):
        try:
            await art.set_album_artwork(None)                     # intanto via quella di prima
            if url:
                await art.set_album_artwork(await cover.fetch(url, logo))
        except Exception as e:                                    # noqa: BLE001 - senza copertina si suona lo stesso
            log.info("%s: niente copertina da %s: %s", self.echo.name, audio.site(url), e or type(e).__name__)

    # ------------------------------------------------------------ flusso

    def _start(self):
        cl = self._client()
        self._watch(cl.group)
        self._cancel_clear()
        self._cancel()
        self.state, self._sent_s = "playing", 0.0
        self._feeder = asyncio.get_running_loop().create_task(self._feed(cl, dict(self.session)))
        s = self.session
        self.saved.save(s)
        log.info("%s: musica \"%s\" (Sendspin)%s", self.echo.name, audio.shown(s["title"], s["url"]),
                 f" da {s['position']:.0f} s" if s["position"] > 1 and not s["live"] else "")

    def _cancel(self):
        """Ferma il flusso in corso."""
        prev, self._feeder = self._feeder, None
        if prev and not prev.done():
            prev.cancel()

    def _ffmpeg(self, s):
        cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error"]
        if s["headers"]:
            cmd += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in s["headers"].items())]
        cmd += audio.http_options(s["url"])
        if s["position"] > 0 and not s["live"]:
            cmd += ["-ss", f"{s['position']:.1f}"]
        return cmd + ["-i", s["url"], "-vn", "-ac", str(CH), "-ar", str(RATE), "-f", "s16le", "pipe:1"]

    @staticmethod
    def _on_echo(client) -> float:
        """Secondi di audio già arrivati all'Echo e non ancora suonati."""
        role = client.role("player@v1")
        tracker = role.get_buffer_tracker() if role is not None else None
        return tracker.buffered_horizon_us() / 1e6 if tracker is not None else BUFFER_US / 1e6

    @staticmethod
    def _codec(client, codec) -> bool:
        """None: quello preferito dall'Echo, FLAC."""
        role = client.role("player@v1")
        return role is not None and role.set_preferred_format(None, codec)

    async def _feed(self, client, s):
        async with self._stream_lock:
            await self._stream(client, s)

    async def _stream(self, client, s):
        proc = await asyncio.create_subprocess_exec(*self._ffmpeg(s), stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.PIPE)
        group = client.group
        finished = error = None
        name = audio.shown(s["title"], s["url"])
        away = None                                               # l'Echo non c'è: (da quando, posizione del brano)
        resync = True                                             # la barra parte, o riparte, dal prossimo audio mandato
        ends_us = 0                                               # quando finisce di suonare l'audio mandato
        refill = dry = 0                                          # quanto audio aspettare prima di ripartire; quante volte è finito
        behind = None                                             # da quando l'Echo riceve più piano di quanto suona
        label = f'{self.echo.name}: "{name}" da {audio.site(s["url"])}'
        source = audio.Source(proc, label, RATE * CH * 2)
        ahead = audio.ReadAhead(source, READ_AHEAD_S)

        fader = Fader(RING_GAIN if self._ringing else 1.0)
        sent = collections.deque()                                # (quando si sente, audio a volume pieno), se non è già passato

        def left():
            return (ends_us - self.server.clock.now_us()) / 1e6

        async def follow():
            """Se un timer ha cominciato o smesso di suonare cambia volume subito: l'Echo ha già qualche secondo di audio, che
            va buttato e rimandato con gli stessi istanti."""
            gain, now = RING_GAIN if self._ringing else 1.0, self.server.clock.now_us()
            if gain == fader.gain:
                return
            fader.turn(gain, now)
            stream.clear()
            for at, pcm in list(sent):
                skip = max(0, (now + 30_000 - at) * RATE // 1_000_000) * CH * 2     # già sentito, o quasi
                if skip < len(pcm):
                    at += skip // (CH * 2) * 1_000_000 // RATE
                    stream.prepare_audio(fader.apply(pcm[skip:], at), FMT)
                    await stream.commit_audio(play_start_us=at)
        try:
            opus = self._slow_links > 1 and self._codec(client, AudioCodec.OPUS)     # una volta può essere un caso
            if not opus:
                self._codec(client, None)
            stream = group.start_stream()
            while (proc.returncode or 0) in range(255):           # fermato dal sistema: si salva subito dov'era, senza finire la scorta
                await follow()
                spare = max(0.0, left() - DRY_S)
                try:
                    data = await ahead.take(CHUNK, refill, None if resync else min(spare, 0.2))
                except asyncio.TimeoutError:
                    if spare > 0.2:                               # c'è tempo: intanto il volume può cambiare
                        continue
                    # l'audio sta per finire: meglio una pausa che gli scatti
                    resync, wait_s = True, REFILL_S[min(dry, len(REFILL_S) - 1)]
                    refill, dry = wait_s * RATE * CH * 2, dry + 1
                    log.warning("%s: la sorgente manda l'audio troppo piano (%.1f volte la velocità di ascolto): aspetto %d s di scorta",
                                label, ahead.speed(), wait_s)
                    try:
                        self._freeze(s["position"] + self._sent_s)         # la barra aspetta; lo stato resta "playing"
                    except Exception:                             # noqa: BLE001 - lo schermo non deve fermare la musica
                        log.exception("%s: barra del tempo non fermata", self.echo.name)
                    continue
                refill, n = 0, len(data) // 4 * 4
                if not n:
                    break
                stream.prepare_audio(fader.apply(data[:n], max(ends_us, self.server.clock.now_us())), FMT)
                heard_us = await stream.commit_audio()
                sent.append((heard_us, data[:n]))
                while sent[0][0] + 1_000_000 < self.server.clock.now_us():
                    sent.popleft()
                ends_us = heard_us + n * 1_000_000 // (RATE * CH * 2)
                if resync:                                        # la posizione vale da quando si sente
                    resync = False
                    self._started_at = time.monotonic() + (heard_us - self.server.clock.now_us()) / 1e6 - self._sent_s
                    try:
                        self._show(heard_us, self._sent_s)
                    except Exception:                             # noqa: BLE001 - lo schermo non deve fermare la musica
                        log.exception("%s: dati del brano non mandati allo schermo", self.echo.name)
                self._sent_s += n / (RATE * CH * 2)
                await stream.sleep_to_limit_buffer(BUFFER_US)
                if left() - self._on_echo(client) < LAG_S:
                    behind = None
                elif behind is None:
                    behind = time.monotonic()
                elif not opus and time.monotonic() - behind > SLOW_LINK_S and client.is_connected:
                    opus, self._slow_links = True, self._slow_links + 1
                    log.warning("%s: il Wi-Fi non regge la musica in FLAC: %s", self.echo.name,
                                "passo a Opus, più leggero" if self._codec(client, AudioCodec.OPUS) else "si sentirà a scatti")
                if client.is_connected:
                    away = None
                elif away is None:
                    away = time.monotonic(), self._position()
                elif time.monotonic() - away[0] > OFFLINE_S:
                    raise Offline
            await proc.wait()
            duration = None if s["live"] else s.get("duration")
            at_end = duration and s["position"] + self._sent_s >= duration - 2
            if proc.returncode == 0 and source.gave_up() and not at_end:
                error = await source.error() or "la sorgente non manda più audio"
            elif proc.returncode == 0 and self._sent_s > 0:
                while left() > 0:                                 # quello che è ancora in viaggio
                    await follow()
                    await asyncio.sleep(min(max(0.0, left()), 0.2))
                await asyncio.sleep(0.3)
                finished = True
            elif proc.returncode == 0 and s["position"] > 0 and not s["live"]:
                finished = True                                   # spostato oltre l'ultimo pezzo di audio
            else:
                error = await source.error() or "nessun audio"
        except asyncio.CancelledError:
            raise
        except Offline:
            pass
        except Exception as e:                                    # noqa: BLE001
            error = str(e)
        finally:
            ahead.close()
            code = proc.returncode                                # None: ancora vivo, lo chiudiamo noi
            if code is None:
                proc.kill()
            try:
                await group.stop(keep_progress=True)
                if self.session and (self.state == "paused" or self._feeder is not asyncio.current_task()):
                    self._freeze()                                # in pausa, o sta per ripartire
            except Exception:                                     # noqa: BLE001
                pass
        if asyncio.current_task() is not self._feeder:
            return
        title = s["title"]
        if away and not client.is_connected:                      # spento o riavviato: non è finito, si riprende da lì
            self.session["position"] = away[1]
            self._feeder, self.state, self.paused_by = None, "paused", "restart"
            self._show()
            self.saved.save(self.session)
            log.info("%s: Echo scollegato: musica in pausa a %d s", self.echo.name, away[1])
            self._event("paused", by="restart")
            return
        if error and code == 255 or (code or 0) < 0:       # ffmpeg chiuso da un segnale: il sistema
            self.session["position"] = self._position()                          # si ferma, il brano non è sbagliato
            self._feeder, self.state, self.paused_by = None, "paused", "restart"
            self._show()
            self.saved.save(self.session)
            log.info("%s: musica interrotta dal sistema a %d s", self.echo.name, self.session["position"])
            return
        at = None if s["live"] else round(self._position())
        self._feeder, self.session, self.state, self.reason = None, None, "idle", "finished" if finished else "error"
        self.saved.save(None)
        self._clear_later()
        if finished:
            log.info("%s: brano finito: %s", self.echo.name, name)
            self._event("finished", title)
        else:
            log.error("%s: musica non riproducibile: %s", self.echo.name, error)
            self._event("error", title, error, position=at)

    def _event(self, what, title=None, error="", by="", position=None):
        payload = {"echo": self.echo.name, "type": "music", "event": what,
                   "title": title or (self.session or {}).get("title", "")}
        if error:
            payload["error"] = error
        if by:
            payload["by"] = by
        if position is not None:
            payload["position"] = position
        over, name = what != "paused", payload["title"]           # finito o in errore: vale finché non ne parte un altro
        self.echo.hub.webhook(payload, lambda: self.session is None if over else
                              self.state == "paused" and self.session["title"] == name)
