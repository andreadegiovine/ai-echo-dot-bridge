"""Musica su un Echo (modalità ESPHome), gestita dal bridge.

hassmic suona un URL alla volta: se dici "Alexa" mentre suona, la musica si interrompe e non riprende, e un annuncio
che arriva mentre suona viene scartato. Il bridge quindi:
  - converte la sorgente in MP3 con ffmpeg (YouTube dà audio in Opus/AAC, che l'Echo non legge) e la serve all'Echo
    sulla rete locale (il firewall dell'Echo non lo lascia uscire su internet);
  - la mette in pausa quando parli, quando c'è un annuncio o quando l'agente la avvia mentre sta ancora rispondendo;
  - la riprende dal punto in cui era, a risposta finita;
  - non la riprende se hai detto "Alexa, stop", o se il tool l'ha fermata o messa in pausa.
"""
import asyncio
import json
import logging
import math
import os
import time

import aioesphomeapi as api

from . import audio
from . import config as c

log = logging.getLogger("echo-bridge")
IDLE_STATES = {api.MediaPlayerState.IDLE, api.MediaPlayerState.OFF, api.MediaPlayerState.NONE}


def track_info(b):
    """I dati facoltativi del brano per lo schermo dell'Echo: artist, album, image, duration (secondi). Quelli mancanti
    o non validi non ci sono: non devono mai impedire di suonare."""
    info = {k: b[k].strip() for k in ("artist", "album", "image") if isinstance(b.get(k), str) and b[k].strip()}
    try:
        seconds = float(b.get("duration") or 0)
    except (TypeError, ValueError):
        seconds = 0
    if math.isfinite(seconds) and seconds > 0:
        info["duration"] = seconds
    return info


class Saved:
    """Il brano di ogni Echo in STATE_DIR/music.json: dopo un riavvio del bridge risulta in pausa dov'era, non "idle",
    che per un tool con una coda vorrebbe dire "finito, suona il prossimo"."""

    def __init__(self, key):
        self.path, self.key = os.path.join(c.STATE_DIR, "music.json"), key

    def _read(self):
        try:
            with open(self.path) as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def load(self):
        s = self._read().get(self.key)
        return s if isinstance(s, dict) and {"url", "title", "headers", "live", "position"} <= s.keys() else None

    def save(self, session):
        data = self._read()
        if session is None and self.key not in data:
            return
        data.pop(self.key, None)
        if session:
            data[self.key] = session
        try:
            os.makedirs(c.STATE_DIR, mode=0o700, exist_ok=True)
            tmp = self.path + ".tmp"
            with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("stato della musica non salvato: %s", e)


class Music:
    def __init__(self, echo):
        self.echo = echo
        self.saved = Saved(echo.label)
        self.session = self.saved.load()     # dict: url, headers, title, live, position; se ci sono, anche i dati di track_info
        self.paused_by = "restart" if self.session else None     # echo | tool | restart
        self.reason = None           # perché è idle: finished | error | stopped (None: niente da quando è partito)
        self.stream = None
        self.playing = False         # l'Echo la sta suonando (secondo il bridge)
        self.interrupted = False     # in pausa per voce o annuncio: riprende da sola
        self.started_at = 0.0
        self.media_idle = asyncio.Event()
        self.media_idle.set()
        self._resume_task = None
        self._idle_task = None
        self._starting = None        # aspetta che l'Echo abbia fermato il brano prima di mandare il nuovo

    # ------------------------------------------------------------ stato

    def status(self):
        if not self.session:
            return {"state": "idle", "reason": self.reason, "backend": "url"}
        s = self.session
        state = "playing" if self.playing or self._starting else ("interrupted" if self.interrupted else "paused")
        return {"state": state, **({"paused_by": self.paused_by} if state == "paused" else {}),
                "title": s["title"], "url": s["url"], **track_info(s), "position": round(self._position()), "live": s["live"],
                "backend": "url"}

    def _position(self):
        s = self.session
        lost = self.stream.source.silence() if self.stream and self.stream.source else 0.0
        return s["position"] + (max(0.0, time.monotonic() - self.started_at - lost) if self.playing else 0)

    # ------------------------------------------------------------ comandi (tool, API)

    def play(self, url, title="", headers=None, seek=0.0, live=False, info=None):
        audio.check_url(url)
        self._halt(stop_echo=self.playing)
        self.session = {"url": url, "title": title or url, "headers": headers or {}, "live": live, "position": float(seek),
                        **(info or {})}
        if self.echo.busy():
            self.interrupted = True              # l'agente sta ancora rispondendo: parte a risposta finita
            log.info("%s: musica \"%s\" in coda, parte dopo la risposta", self.echo.name, self._shown())
            self._schedule_resume()
        else:
            self.interrupted = False
            self._begin()
        return self.status()

    def pause(self):
        if not self.session:
            return self.status()
        was_on = self.playing or self.interrupted or self._starting
        self._halt(stop_echo=self.playing)
        self.interrupted, self.paused_by = False, "tool"
        self.saved.save(self.session)
        if was_on:
            self._event("paused", self.session["title"], by="tool")
        log.info("%s: musica in pausa a %d s", self.echo.name, self.session["position"])
        return self.status()

    def resume(self):
        if self.session and not self.playing and not self._starting:
            self.interrupted = False
            if self.echo.busy():
                self.interrupted = True
                self._schedule_resume()
            else:
                self._begin()
        return self.status()

    def stop(self):
        self._halt(stop_echo=self.playing)
        if self.session:
            log.info("%s: musica fermata", self.echo.name)
        self.session, self.interrupted, self.reason = None, False, "stopped"
        self.saved.save(None)
        return self.status()

    # ------------------------------------------------------------ interno

    def _shown(self):
        return audio.shown(self.session["title"], self.session["url"])

    def _begin(self):
        """Come _start(), ma se l'Echo sta ancora fermando il brano di prima lo aspetta: un URL mandato in quel momento lo scarta,
        e il brano nuovo risulterebbe in pausa."""
        if self.media_idle.is_set():
            self._start()
        else:
            self._starting = asyncio.get_running_loop().create_task(self._start_when_idle())

    async def _start_when_idle(self):
        try:
            await asyncio.wait_for(self.media_idle.wait(), 3)
        except asyncio.TimeoutError:
            pass
        self._starting = None
        if self.session and self.echo.cli:
            self._start()

    def _start(self):
        s = self.session
        self.stream = audio.ProcStream(s["url"], s["headers"], s["position"], s["live"],
                                        f"{self.echo.name}: \"{self._shown()}\" da {audio.site(s['url'])}", s.get("duration"))
        self.echo.cli.media_player_command(self.echo.media_player().key, media_url=self.echo.url(self.stream.path),
                                           announcement=False)
        self.started_at, self.playing = time.monotonic(), True
        self.saved.save(s)
        self.media_idle.clear()
        log.info("%s: musica \"%s\"%s", self.echo.name, self._shown(),
                 f" da {s['position']:.0f} s" if s["position"] > 1 and not s["live"] else "")

    def _halt(self, stop_echo=False):
        if self.playing:
            self.session["position"] = self._position()
            self.playing = False
        if self.stream:
            self.stream.close()
            self.stream = None
        if self._resume_task:
            self._resume_task.cancel()
            self._resume_task = None
        if self._starting:
            self._starting.cancel()
            self._starting = None
        if stop_echo and self.echo.cli:
            self.echo.cli.media_player_command(self.echo.media_player().key, command=api.MediaPlayerCommand.STOP)

    def _schedule_resume(self):
        if self._resume_task:
            self._resume_task.cancel()
        self._resume_task = asyncio.get_running_loop().create_task(self._resume_when_free())

    async def _resume_when_free(self):
        """A risposta (o annuncio) finita: l'Echo è libero e silenzioso da un attimo, nessuna nuova richiesta."""
        try:
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                if not self.echo.busy() and self.media_idle.is_set():
                    await asyncio.sleep(1.5)             # una domanda di seguito parte subito dopo la risposta
                    if not self.echo.busy() and self.media_idle.is_set():
                        break
                await asyncio.sleep(0.2)
            self._resume_task = None
            if self.session and self.interrupted and not self.playing:
                self.interrupted = False
                self._start()
        except asyncio.CancelledError:
            pass

    # ------------------------------------------------------------ eventi dall'Echo e dal bridge

    def on_offline(self):
        """L'Echo si è scollegato: in pausa dov'era, non un brano che va avanti a vuoto."""
        on = self.playing or self.interrupted or self._starting
        self._halt()
        self.media_idle.set()
        if on:
            self.interrupted, self.paused_by = False, "restart"
            self.saved.save(self.session)
            log.info("%s: Echo scollegato: musica in pausa a %d s", self.echo.name, self.session["position"])
            self._event("paused", self.session["title"], by="restart")

    def on_run_start(self):
        if self.playing or self._starting:       # l'Echo ha già tagliato la musica per ascoltarti
            self._halt()
            self.interrupted = True
            log.info("%s: musica interrotta per una richiesta, riprende a %d s", self.echo.name, self.session["position"])
        if self._resume_task:
            self._resume_task.cancel()
            self._resume_task = None

    def on_run_end(self, aborted):
        if not (self.session and self.interrupted):
            return
        if aborted:                              # "Alexa, stop": la musica resta in pausa
            self.interrupted, self.paused_by = False, "echo"
            self.saved.save(self.session)
            self._event("paused", self.session["title"], by="echo")
            log.info("%s: \"stop\": musica in pausa a %d s", self.echo.name, self.session["position"])
            return
        self._schedule_resume()

    async def before_announce(self):
        if not (self.playing or self._starting):
            return
        self._halt(stop_echo=self.playing)
        self.interrupted = True
        try:
            await asyncio.wait_for(self.media_idle.wait(), 3)
        except asyncio.TimeoutError:
            pass

    def after_announce(self):
        if self.session and self.interrupted:
            self._schedule_resume()

    def on_media_state(self, state):
        if state in IDLE_STATES:
            self.media_idle.set()
            if self.playing and not (self._idle_task and not self._idle_task.done()):
                self._idle_task = asyncio.get_running_loop().create_task(self._stopped_by_echo())
        else:
            self.media_idle.clear()

    async def _stopped_by_echo(self):
        """L'Echo ha smesso di suonare senza che il bridge lo chiedesse: fine del brano, "stop", o una richiesta."""
        await asyncio.sleep(1.5)
        if not self.playing or not self.media_idle.is_set():
            return                               # nel frattempo è partita una richiesta (on_run_start) o altro
        stream = self.stream
        self._halt()
        title, name = self.session["title"], self._shown()
        if stream and stream.finished:
            log.info("%s: brano finito: %s", self.echo.name, name)
            self.session, self.reason = None, "finished"
            self.saved.save(None)
            self._event("finished", title)
        elif stream and stream.error:
            log.error("%s: musica non riproducibile: %s", self.echo.name, stream.error)
            at = None if self.session["live"] else round(self.session["position"])
            self.session, self.reason = None, "error"
            self.saved.save(None)
            self._event("error", title, stream.error, position=at)
        else:
            log.info("%s: musica fermata sull'Echo, in pausa a %d s", self.echo.name, self.session["position"])
            self.paused_by = "echo"
            self.saved.save(self.session)
            self._event("paused", title, by="echo")

    def _event(self, what, title, error="", by="", position=None):
        """Al webhook (EVENT_WEBHOOK): così il tool musica sa quando far partire il brano successivo."""
        payload = {"echo": self.echo.name, "type": "music", "event": what, "title": title}
        if error:
            payload["error"] = error
        if by:
            payload["by"] = by
        if position is not None:
            payload["position"] = position
        over = what != "paused"                  # finito o in errore: vale finché non ne parte un altro
        self.echo.hub.webhook(payload, lambda: self.session is None if over else
                              bool(self.session) and not self.playing and self.session["title"] == title)
