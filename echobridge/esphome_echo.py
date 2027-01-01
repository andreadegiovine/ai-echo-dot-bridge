"""Un Echo con hassmic in modalità ESPHome (default): il bridge fa la parte di Home Assistant.

Cosa replica di Home Assistant, con lo stesso protocollo (aioesphomeapi, la libreria di Home Assistant):
  - chiave di cifratura: generata e impostata al primo collegamento, poi solo il bridge entra
  - ora e fuso orario, posizione di casa (fuso automatico dell'Echo)
  - pipeline vocale: microfono -> fine frase -> STT -> agente -> TTS in streaming via HTTP
  - sussurro: il sensore nativo "Last request whispered" (modello Amazon) se c'è, altrimenti la stima locale
  - domande di seguito (continue_conversation): se la risposta finisce con "?" l'Echo riascolta senza "Alexa"
  - timer (anello e suoneria dell'Echo), annunci, annunci con domanda (start_conversation), media player, volume
  - azioni che l'Echo chiede a Home Assistant: tag di arbitraggio, chiavi tra Echo, annunci Bluetooth
  - entità (interruttori, numeri, selettori, luce dell'anello, aggiornamenti) ed eventi (tasti, wake word)
"""
import asyncio
import base64
import contextlib
import dataclasses
import enum
import logging
import os
import re
import socket
import time

import aioesphomeapi as api
from aioesphomeapi import VoiceAssistantEventType as Ev

from . import actions, audio, config as c, phrases, quick, shortcuts, speech
from .music import Music
from .planner import Planner

log = logging.getLogger("echo-bridge")
ALIVE_S = 5
PING_S = 5                                                        # un controllo ogni tanto: se l'Echo sparisce lo si sa in 4,5 volte tanto
ANNOUNCE_WAIT_S = 20
TALK = 3                                                          # quanti scambi di un dialogo riceve l'agente, oltre al primo
MAYBE = "Non ho capito bene. Hai detto: {}?"


def _jsonable(obj):
    if dataclasses.is_dataclass(obj):
        return {k: _jsonable(v) for k, v in dataclasses.asdict(obj).items()}
    if isinstance(obj, enum.Enum):
        return obj.name
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, dict):
        return {k: _jsonable(v) for k, v in obj.items()}
    return obj


def _turn(request, reply):
    return {"role": "user", "content": request}, {"role": "assistant", "content": reply}


def _story(talk, text):
    """Il messaggio per l'agente. In un dialogo ("Preferisci Anastasia o principessa Anastasia?" "La seconda.") con la prima richiesta e le
    domande dentro, non come messaggi a parte: molti server passano al modello solo l'ultimo, e "la seconda" da sola non dice cosa fare."""
    if not talk:
        return text
    lines = [(f"Mi hai chiesto: «{m['content']}»" if m["role"] == "assistant" else f"La mia risposta: «{m['content']}»") for m in talk[1:]]
    return "\n".join([f"La mia richiesta: «{talk[0]['content']}»", *lines, f"La mia risposta: «{text}»"])


@dataclasses.dataclass
class Times:
    """Dove va il tempo di una richiesta, per il log."""
    end: float                                                    # quando hai finito di parlare
    pause: float                                                  # il silenzio aspettato per esserne sicuri
    text: float = 0.0
    agent: float = 0.0                                            # la prima parola dell'agente
    sentence: float = 0.0                                         # la prima frase intera

    def told(self, voice):
        """"pausa 0.42, testo 0.10, agente 0.80, frase 0.21, voce 0.62: in tutto 2.15 s"."""
        at, parts = self.end + self.pause, [f"pausa {self.pause:.2f}"]
        for name, when in (("testo", self.text), ("agente", self.agent), ("frase", self.sentence), ("voce", voice)):
            if when:
                parts.append(f"{name} {max(0.0, when - at):.2f}")
                at = max(at, when)
        return f"{', '.join(parts)}: in tutto {at - self.end:.2f} s"


def _bare(text):
    return text.rstrip(" .!?,")


def pick_wake_word(words, now, name, lang):
    """La wake word da attivare, None per lasciare quella che c'è. name: WAKE_WORD, un id ("alexa-it-IT") o una parola."""
    def plain(w):
        return w.wake_word.split(" (")[0].lower()                 # due modelli della stessa parola: "Alexa (it-IT)"

    def spoken(w):
        return any(x.split("-")[0] == lang for x in w.trained_languages)
    if name:
        exact = [w for w in words if w.id.lower() == name.lower()]
        same = [w for w in words if plain(w) == name.lower()]
        return next(iter(exact or [w for w in same if spoken(w)] or same), None)
    if now is None or spoken(now):
        return None
    return next((w for w in words if plain(w) == plain(now) and spoken(w)), None)


class KeyStore:
    """Chiavi API degli Echo (come le tiene Home Assistant): STATE_DIR/keys/<host_porta>, permessi 600."""

    def __init__(self):
        self.dir = os.path.join(c.STATE_DIR, "keys")

    def _path(self, label):
        return os.path.join(self.dir, label.replace(":", "_").replace("/", "_"))

    def get(self, label):
        try:
            with open(self._path(label)) as f:
                return f.read().strip() or None
        except OSError:
            return None

    def put(self, label, key):
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        p = self._path(label)
        with open(os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            f.write(key + "\n")

    def drop(self, label):
        try:
            os.remove(self._path(label))
        except OSError:
            pass


class EsphomeEcho:
    proto = "esphome"

    def __init__(self, target, hub):
        self.target, self.hub = target, hub
        self.label = target.label
        self.name = target.label                    # sostituito dal nome dell'Echo appena collegato
        self.node = None
        self.cli: api.APIClient | None = None
        self.connected = False
        self.info = None
        self.entities: dict[int, object] = {}
        self.by_id: dict[str, object] = {}
        self.services: dict[str, api.UserService] = {}
        self.states: dict[int, object] = {}
        self.state_seq: dict[int, int] = {}
        self.state_subs: set[tuple[str, str | None]] = set()
        self.planner = Planner(self, hub.store)
        self.run_task = None
        self.listener = None
        self.reopens = False                        # dopo questa risposta l'Echo riascolta da solo
        self.last_active = 0.0
        self.keys = KeyStore()
        self.url_music = Music(self)                  # musica dal media player (pausa e ripresa fatte dal bridge)
        self.ss_music = None                          # musica via Sendspin (l'Echo la abbassa da solo)
        if hub.sendspin is not None:
            from .sendspin_music import SendspinMusic
            self.ss_music = SendspinMusic(self, hub.sendspin)
        self._abort = False
        self._announcing = 0
        self._announce_lock = asyncio.Lock()          # uno alla volta: hassmic scarta quello che arriva mentre ne dice un altro
        self._thinking_at = 0.0                       # da quando l'Echo è in "penso"

    @property
    def music(self):
        return self.ss_music if self.ss_music is not None and self.ss_music.ready else self.url_music

    def busy(self):
        """Una richiesta vocale o un annuncio in corso."""
        return bool(self._announcing) or bool(self.run_task and not self.run_task.done())

    # ------------------------------------------------------------ collegamento

    def local_host(self):
        if c.PUBLIC_HOST:
            return c.PUBLIC_HOST
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((self.target.host, self.target.port))
            return s.getsockname()[0]

    def url(self, path):
        return f"http://{self.local_host()}:{c.HTTP_PORT}{path}"

    async def alive(self):
        """True se l'Echo risponde: ha anche ricevuto tutto quello che gli è stato mandato prima. Se no chiude il collegamento,
        così si riprova subito: da sola la libreria se ne accorge dopo più di un minuto."""
        cli = self.cli
        if cli is None or not self.connected:
            return False
        try:
            await asyncio.wait_for(cli.device_info(), ALIVE_S)
            return True
        except (api.APIConnectionError, OSError, asyncio.TimeoutError) as e:
            log.warning("%s: l'Echo non risponde (%s), ricollego", self.name, speech.why(e))
            if self.cli is cli:
                self.connected = False
                cli.force_disconnect()
            return False

    async def _provision(self):
        """Come Home Assistant: collegamento in chiaro, poi la chiave su un canale Noise con PSK a zeri."""
        probe = api.APIClient(self.target.host, self.target.port, None, client_info="ai-echo-dot-bridge")
        await probe.connect(login=True)
        info = await probe.device_info()
        await probe.disconnect()
        if not info.api_encryption_provisionable:
            log.warning("%s: l'Echo non supporta la cifratura: collegamento in chiaro", self.label)
            return None
        key = base64.b64encode(os.urandom(32)).decode()
        prov = api.APIClient(self.target.host, self.target.port, None, noise_psk=api.ZERO_NOISE_PSK,
                             client_info="ai-echo-dot-bridge")
        await prov.connect()
        ok = await prov.noise_encryption_set_key(key.encode())
        await prov.disconnect()
        if not ok:
            raise RuntimeError("l'Echo ha rifiutato la chiave")
        self.keys.put(self.label, key)
        log.info("%s: chiave di cifratura impostata e salvata", self.label)
        return key

    async def serve_forever(self):
        self.planner.start()
        while True:
            try:
                await self._session()
            except api.RequiresEncryptionAPIError:
                log.error("%s: l'Echo ha già una chiave che il bridge non conosce (era in Home Assistant?). "
                          "Rimuovilo da Home Assistant, oppure: adb shell rm /data/local/hassmic/state/api_key "
                          "e riavvia l'Echo", self.label)
                await asyncio.sleep(55)
            except api.InvalidEncryptionKeyAPIError:
                log.warning("%s: la chiave salvata non va più bene (reset dell'Echo?): la reimposto", self.label)
                self.keys.drop(self.label)
            except (api.APIConnectionError, OSError, asyncio.TimeoutError) as e:
                log.warning("%s: non raggiungibile (%s)", self.label, e)
            except Exception:                                     # noqa: BLE001
                log.exception("%s: errore nel collegamento", self.label)
            self.connected = False
            if self.run_task and not self.run_task.done():
                self.run_task.cancel()
            await asyncio.sleep(5)

    async def _session(self):
        key = self.keys.get(self.label) or await self._provision()
        cli = api.APIClient(self.target.host, self.target.port, None, noise_psk=key, client_info="ai-echo-dot-bridge",
                            timezone=c.TIMEZONE or None, keepalive=PING_S)
        stopped = asyncio.Event()

        async def on_stop(expected):
            stopped.set()

        await cli.connect(on_stop=on_stop, login=True)
        self.cli = cli
        try:
            self.info = await cli.device_info()
            self.node = self.info.name
            self.name = self.info.friendly_name or self.info.name
            ents, svcs = await cli.list_entities_services()
            self.entities = {e.key: e for e in ents}
            self.by_id = {e.object_id: e for e in ents}
            self.services = {s.name: s for s in svcs}
            self.states.clear()
            cli.subscribe_home_assistant_states_and_services(
                on_state=self._on_state, on_service_call=self._on_action,
                on_state_sub=self._on_state_sub, on_state_request=self._on_state_request)
            cli.subscribe_voice_assistant(handle_start=self._va_start, handle_stop=self._va_stop,
                                          handle_audio=self._va_audio, handle_announcement_finished=self._va_announced)
            self.connected = True
            if self.ss_music is not None and not self.ss_music.ready:
                self.hub.spawn(self.ss_music.setup())
            log.info("%s: collegato a \"%s\" (%s, cifrato: %s, %d entità)", self.label, self.name, self.info.model,
                     "sì" if key else "no", len(ents))
            self.hub.spawn(self._choose_wake_word())
            try:
                self.planner.on_connect()
            except Exception:                                     # noqa: BLE001 - non deve impedire il collegamento
                log.exception("%s: timer e notifiche non rimandati all'Echo", self.name)
            await stopped.wait()
            log.warning("%s: collegamento chiuso", self.label)
        finally:
            self.connected = False
            self.url_music.on_offline()
            self.cli = None
            try:
                await cli.disconnect()
            except Exception:                                     # noqa: BLE001
                pass

    async def _choose_wake_word(self):
        """Il modello che riconosce "Alexa": lo sceglie il bridge, come farebbe Home Assistant. Quello del firmware è in inglese
        americano; se dalla pagina dell'Echo è stato scaricato quello italiano passa a quello, che sente meglio da lontano."""
        cli = self.cli
        try:
            conf = await cli.get_voice_assistant_configuration(5)
            words, active = conf.available_wake_words, list(conf.active_wake_words)
            now = next((w for w in words if active and w.id == active[0]), None)
            want = pick_wake_word(words, now, c.WAKE_WORD, c.STT_LANG)
            if want is None:
                if c.WAKE_WORD:
                    log.warning("%s: WAKE_WORD=%s non c'è sull'Echo. Ci sono: %s", self.name, c.WAKE_WORD, ", ".join(w.id for w in words) or "nessuna")
            elif want is not now:
                await cli.set_voice_assistant_configuration([want.id] + [i for i in active[1:] if i != want.id])
                active = (await cli.get_voice_assistant_configuration(5)).active_wake_words
                if want.id not in active:
                    log.warning("%s: wake word: l'Echo non ha accettato \"%s\"", self.name, want.id)
                    return
            if want or now:
                w = want or now
                log.info("%s: wake word: %s, modello %s (%s)%s", self.name, w.wake_word, w.id, ", ".join(w.trained_languages),
                         "" if w is now else f", prima {now.id if now else 'nessuna'}")
        except (api.APIConnectionError, asyncio.TimeoutError) as e:
            log.warning("%s: wake word non letta dall'Echo: %s", self.name, speech.why(e))

    # ------------------------------------------------------------ stati, eventi, azioni

    def _on_state(self, st):
        self.states[st.key] = st
        self.state_seq[st.key] = self.state_seq.get(st.key, 0) + 1
        ent = self.entities.get(st.key)
        if isinstance(st, api.MediaPlayerEntityState):
            self.url_music.on_media_state(st.state)
        if ent is not None and ent.object_id == "timer_ringing" and self.ss_music is not None:
            self.ss_music.ringing(bool(st.state))
        if isinstance(st, api.model.Event) and ent is not None:
            log.info("%s: evento %s: %s", self.name, ent.object_id, st.event_type)
            self.hub.webhook({"echo": self.name, "type": "event", "entity": ent.object_id, "event": st.event_type})

    def _on_action(self, call: api.HomeassistantServiceCall):
        data = dict(call.data)
        svc = call.service
        if call.is_event and svc == "esphome.tag_scanned":
            self.hub.tag_scanned(data.get("tag_id", ""))
            return
        if svc == "assist_satellite.announce" and data.get("message"):
            log.info("%s: l'Echo chiede un annuncio: %s", self.name, data["message"])
            self.hub.spawn(self.announce(data["message"]))
            return
        if svc.startswith("esphome.") and not call.is_event:
            self.hub.spawn(self.hub.relay_action(self, svc[len("esphome."):], data))
            return
        log.info("%s: azione richiesta dall'Echo: %s %s", self.name, svc, data)
        self.hub.webhook({"echo": self.name, "type": "event" if call.is_event else "action", "service": svc, "data": data})

    def _on_state_sub(self, entity_id, attribute):
        self.state_subs.add((entity_id, attribute))
        self._answer_state(entity_id, attribute)

    def _on_state_request(self, entity_id, attribute):
        self._answer_state(entity_id, attribute)

    def _answer_state(self, entity_id, attribute):
        value = self.hub.ha_state(entity_id, attribute)
        if value is not None and self.cli:
            self.cli.send_home_assistant_state(entity_id, attribute, value)

    def push_state(self, entity_id, attribute, value):
        if self.cli and (entity_id, attribute) in self.state_subs:
            self.cli.send_home_assistant_state(entity_id, attribute, value)

    async def execute_action(self, action, data):
        svc = self.services.get(action)
        if not svc or not self.cli:
            return False
        typed = {}
        for arg in svc.args:
            if arg.name in data:
                v = data[arg.name]
                typed[arg.name] = {api.UserServiceArgType.BOOL: lambda x: str(x).lower() in ("1", "true", "on"),
                                   api.UserServiceArgType.INT: int, api.UserServiceArgType.FLOAT: float}.get(arg.type, str)(v)
        await self.cli.execute_service(svc, typed)
        return True

    # ------------------------------------------------------------ pipeline vocale

    def _send(self, ev, data=None):
        if self.cli:
            self.cli.send_voice_assistant_event(ev, {k: str(v) for k, v in data.items()} if data else None)

    async def _va_start(self, conversation_id, flags, audio_settings, wake_word_phrase):
        if flags & api.VoiceAssistantCommandFlag.USE_WAKE_WORD:
            log.error("%s: l'Echo chiede la wake word al server (-w remote): non supportato, togli -w remote", self.name)
            self._send(Ev.VOICE_ASSISTANT_ERROR, {"code": "wake-word-unsupported", "message": "wake word sull'Echo"})
            return None
        if self.run_task and not self.run_task.done():
            self.run_task.cancel()
        self.url_music.on_run_start()
        self._abort = False
        asked = [x[-1] for x in (self.followup, self.unsure) if x]
        # hassmic manda la wake word anche quando riapre l'ascolto da solo: conta solo la domanda appena fatta
        answer = bool(asked) and time.monotonic() - max(asked) < 90
        alone, self.reopens = answer and self.reopens, False      # riaperto dall'Echo; se invece hai detto "Alexa" vale chiunque
        if not alone:
            self.asker = None
        self.listener = speech.Listener(c.FOLLOWUP_WAIT_S if answer else None, self.asker if c.FOLLOWUP_VOICE else None)
        self.last_active = time.monotonic()
        self.hub.last_echo = self
        log.info("%s: richiesta (%s)", self.name, wake_word_phrase or "tasto o domanda di seguito")
        self.run_task = asyncio.get_running_loop().create_task(self._run(self.listener, answer))
        self.run_task.add_done_callback(self._run_done)
        return 0

    def _run_done(self, task):
        if task is self.run_task:                                 # non sostituita da una richiesta più nuova
            self.url_music.on_run_end(aborted=self._abort)                                                  # 0 = audio sulla connessione API

    def _reply_cut(self, run):
        """"Alexa, stop" mentre l'Echo parla: taglia la voce e basta, al bridge non arriva altro che l'audio chiuso."""
        if run is self.run_task and not run.done():
            log.info("%s: risposta tagliata sull'Echo", self.name)
            run.cancel()
            self._send(Ev.VOICE_ASSISTANT_RUN_END)

    async def _va_stop(self, abort):
        if abort:
            self._abort = True
            if self.run_task and not self.run_task.done():
                log.info("%s: richiesta annullata dall'Echo", self.name)
                self.run_task.cancel()
        elif self.listener:
            self.listener.end()                                   # fine richiesta sentita sull'Echo

    async def _va_audio(self, data, other=None, *_):             # other: l'altro microfono, con Transcription input = Both sull'Echo
        if self.listener:
            self.listener.feed(data, other or b"")

    async def _va_announced(self, msg):
        pass                                                      # le risposte agli annunci arrivano con await

    async def _whispered(self, tonal, seq_before):
        """Sensore nativo dell'Echo (modello Amazon) se esiste; altrimenti la stima locale sul tono della voce."""
        ent = self.by_id.get("last_request_whispered")
        said, why = False, ""
        if ent is not None:
            for _ in range(15):                                   # l'Echo lo imposta alla fine della frase
                if self.state_seq.get(ent.key, 0) != seq_before:
                    break
                await asyncio.sleep(0.04)
            st = self.states.get(ent.key)
            if st is not None and not getattr(st, "missing_state", False) and self.state_seq.get(ent.key, 0) != seq_before:
                said, why = bool(st.state), "sensore dell'Echo"
        if not why and c.WHISPER_DETECT:
            said, why = tonal < c.WHISPER_RATIO, f"parlato con tono {tonal:.0%}"
        if said:
            log.info("%s: sussurrato, %s: risposta a %+.0f dB", self.name, why, c.WHISPER_GAIN_DB)
        return said

    async def _run(self, listener, answer=False):
        stream = whisper = self.times = None
        try:
            wh = self.by_id.get("last_request_whispered")
            seq_before = self.state_seq.get(wh.key, 0) if wh else 0
            stream, self._thinking_at = audio.AudioStream(), 0.0
            self._send(Ev.VOICE_ASSISTANT_RUN_START, {"url": self.url(stream.path)})
            self._send(Ev.VOICE_ASSISTANT_STT_START)
            listener.on_speech = lambda: self._send(Ev.VOICE_ASSISTANT_STT_VAD_START)
            deadline = time.monotonic() + (c.FOLLOWUP_WAIT_S if answer else c.NO_SPEECH_S)
            thanks = None                                         # un "Grazie." che forse non hai detto
            while True:
                text = None                                       # non quello, vuoto, del giro prima
                pcm, tonal = await listener.result()
                if pcm is None and thanks:                        # non hai detto altro: era vero
                    pcm, tonal, text, ask = thanks
                    break
                # Si trascrive prima di chiudere il microfono dopo una domanda (un rumore o la coda della voce dell'Echo
                # non devono chiudere l'ascolto) e se hai detto poco: con "Wake word in the request" può essere solo
                # "Alexa", e il comando arriva dopo una pausa.
                if pcm is None or listener.ended or not (answer or listener.voiced_s < 1.2):
                    break
                text, ask = await self._heard(listener, pcm, answer)
                left = deadline - time.monotonic()
                if text and not answer and not thanks and speech.invented(text):
                    thanks = pcm, tonal, text, ask
                    listener.no_speech_s = 1.5
                    continue
                if text or left <= 0:
                    break
                log.info("%s: solo rumore o \"Alexa\", continuo ad ascoltare", self.name)
                listener.no_speech_s = max(left, 4)          # in tutto resta sotto i 30 s di hassmic
            times = Times(time.monotonic() - listener.pause_s, listener.pause_s)
            self._deaf(listener)
            self._think()                                             # microfono spento, anello "penso"
            if pcm is None:
                log.info("%s: non hai detto niente", self.name)
                self._send(Ev.VOICE_ASSISTANT_ERROR, {"code": "stt-no-text-recognized", "message": "nessun parlato"})
                self._send(Ev.VOICE_ASSISTANT_RUN_END)
                return
            text_task = asyncio.get_running_loop().create_task(self._heard(listener, pcm, answer)) if text is None else None
            stream.whisper = asyncio.get_running_loop().create_task(self._whispered(tonal, seq_before))     # serve solo per il volume della risposta
            whisper = stream.whisper
            if text_task:
                text, ask = await text_task
            times.text = time.monotonic()
            self.asker = self.asker or listener.who
            log.info("%s: hai detto: %r", self.name, text)
            if not text:
                self._send(Ev.VOICE_ASSISTANT_ERROR, {"code": "stt-no-text-recognized", "message": "nessun testo"})
                self._send(Ev.VOICE_ASSISTANT_RUN_END)
                return
            self._send(Ev.VOICE_ASSISTANT_STT_END, {"text": text})
            shortcuts.regret(self, text, speech.is_stop(text))
            actions.regret(self, text)
            if speech.is_stop(text):
                await asyncio.sleep(1)                            # se è per la musica o la suoneria l'Echo annulla qui
            if self.rings_for(text):                              # l'agente non può: per lui quel timer è già finito
                log.info("%s: fermo la suoneria", self.name)
                self.cli.button_command(self.by_id["stop_ringing"].key)
                self.unsure = None
                self._end_silent(stream)
                return
            self.times = times
            talk = self._talk()
            mine = talk is None                                    # la risposta a una domanda dell'agente è per lui
            talk = talk if talk and c.FOLLOWUP_CONTEXT else []
            before = self.unsure and self.unsure[0]
            ask, question = self._sure(text, ask)
            if before and not question and not speech.same_words(before, ask):
                # alla "Hai detto …?" del bridge hai risposto altro, magari solo la parte sbagliata: "principessa Anastasia"
                talk = [*talk, *_turn(before, MAYBE.format(_bare(before)))]
            # solo quello che ha capito bene o che hai confermato; non le risposte alle domande dell'agente
            if mine and not question and (ask == before or ask == str(text) and getattr(text, "sure", 1.0) >= c.STT_CONFIDENCE):
                phrases.house().heard(ask)
            fast = quick.answer(self, ask) if c.QUICK_REPLIES and mine and not question else None
            if question:
                await self._say(question[0], stream, question[1])
            elif fast is not None:
                self.followup = None
                log.info("%s: risposta immediata, senza l'agente", self.name)
                await self._say(fast, stream, False) if fast else self._end_silent(stream)
            elif c.TOOLS_MCP_URL and c.QUICK_REPLIES and mine:
                before = self.music.session
                await self._reply(ask, stream, talk, shortcuts.find(self, ask) or actions.find(self, ask), shortcuts.clear(self, ask))
                shortcuts.after(self, ask, before, self.alone)
                actions.after(self, ask, self.alone)
                self.used = None
            else:
                before = self.music.session if talk else None
                await self._reply(ask, stream, talk, clear=shortcuts.clear(self, ask) if mine else "")
                if talk:
                    shortcuts.played(self, ask, before, talk)
        except asyncio.CancelledError:
            if stream:
                stream.finish()
            raise
        except speech.SttError as e:
            log.error("%s: riconoscimento vocale non disponibile: %s", self.name, e)
            self._deaf(listener)
            if not self._thinking_at:
                self._think()
            self._send(Ev.VOICE_ASSISTANT_STT_END, {"text": ""})
            self._send(Ev.VOICE_ASSISTANT_INTENT_START)
            stream.say_ready(speech.STT_PHRASE)
            self._send(Ev.VOICE_ASSISTANT_INTENT_PROGRESS, {"tts_start_streaming": "1"})
            self._send(Ev.VOICE_ASSISTANT_INTENT_END, {"conversation_id": stream.id, "continue_conversation": "0"})
            self._speak_end(stream, speech.STT_PHRASE)
        except Exception as e:                                    # noqa: BLE001
            log.exception("%s: errore: %s", self.name, e)
            if stream:
                stream.finish()
            self._send(Ev.VOICE_ASSISTANT_ERROR, {"code": "bridge-error", "message": str(e)[:200]})
            self._send(Ev.VOICE_ASSISTANT_RUN_END)
        finally:
            self._deaf(listener)
            listener.close()
            if whisper:
                whisper.cancel()

    def _deaf(self, listener):
        """Questa richiesta non ascolta più. Solo lei: se hai già detto di nuovo "Alexa" il microfono è della richiesta nuova."""
        if self.listener is listener:
            self.listener = None

    times = None                                                  # Times della richiesta in corso
    asker = None                                                  # impronta della voce di chi ha cominciato questo dialogo
    alone = False                                                 # l'ultima risposta l'ha data un tool, senza l'agente
    used = None                                                   # i tool usati dall'agente per questa richiesta (vedi actions.py)
    just_did = None                                               # (frase, quando) dell'ultima azione di casa
    just_played = None                                            # (canzone, quando) se l'ha appena fatta partire senza l'agente
    followup = None                                               # (messaggi fin qui, quando) se l'ultima risposta dell'agente era una domanda
    unsure = None                                                 # (testo, quando) se ha chiesto "Hai detto …?"

    async def _heard(self, listener, pcm, answer):
        """Cosa hai detto. Dopo una domanda, "Grazie." da solo è quello che il riconoscimento scrive quando sente solo la stanza: non è una
        risposta, e non deve confermare niente."""
        text, ask = await listener.hear(pcm)
        if answer and speech.invented(text):
            log.info("%s: %r dopo una domanda: non conta", self.name, text)
            return "", ""
        return text, ask

    def _talk(self):
        """I messaggi del dialogo aperto da una domanda dell'agente, None se non ce n'è uno."""
        return self.followup[0] if self.followup and time.monotonic() - self.followup[1] < 90 else None

    def _sure(self, text, ask):
        """(messaggio per l'agente, None), oppure (_, (cosa dire, riascoltare)) se non è sicuro di aver capito: come Alexa,
        meglio una domanda di un'azione sbagliata. Una volta sola: se non capisce nemmeno la seconda lascia stare."""
        before, self.unsure = self.unsure, None
        before = before[0] if before and time.monotonic() - before[1] < 90 else None
        if before is not None:
            if before and speech.YES.fullmatch(text):
                log.info("%s: confermato: %r", self.name, before)
                return before, None
            if speech.FORGET.fullmatch(text):
                return ask, ("Va bene.", False)
            if speech.NO.fullmatch(text):
                self.unsure = "", time.monotonic()
                return ask, ("Ripeti pure.", True)
            ask = re.sub(r"^\W*no\b(?:\W+(?:ho detto|dicevo|intendevo|volevo dire)\b)?[\s,.:]+", "", ask, flags=re.I)
        sure, maybe = getattr(text, "sure", 1.0), getattr(text, "maybe", "")      # maybe: la frase di casa o la canzone più vicina all'audio
        if quick.numbers(text) and quick.numbers(text) != quick.numbers(maybe):      # "timer di 9 minuti" non è quello solito da 5
            maybe = ""
        # con una frase di casa così vicina chiede anche se il motore è sicuro ("dottorino amoroso"), ma non insiste
        if sure >= c.STT_CONFIDENCE and (before is not None or not maybe) or not c.FOLLOWUP or speech.is_stop(text) or before and speech.same_words(before, ask):
            return ask, None
        if before is not None:
            log.info("%s: ancora non sicuro (%.2f): lascio stare", self.name, sure)
            return ask, ("Scusa, non ho capito.", False)
        repeat = not maybe and (len(text.split()) < 2 or sure < c.STT_CONFIDENCE - 0.2)      # così incerto che ridirlo non serve
        if maybe:
            log.info("%s: somiglia a una frase di casa: %r", self.name, maybe)
        log.info("%s: non sono sicuro di aver capito (%.2f): chiedo %s", self.name, sure, "di ripetere" if repeat else "conferma")
        self.unsure = "" if repeat else maybe or ask, time.monotonic()
        return ask, ("Scusa, non ho capito. Puoi ripetere?" if repeat else MAYBE.format(_bare(maybe or text)), True)

    async def _say(self, text, stream, listen):
        """Una frase del bridge al posto della risposta dell'agente."""
        log.info("%s: %s", self.name, text)
        self._send(Ev.VOICE_ASSISTANT_INTENT_START)
        try:
            await stream.feed_sentence(text)
        except (OSError, speech.VoiceError) as e:
            log.error("%s: voce non disponibile: %s", self.name, speech.why(e))
            text, listen, self.unsure = speech.VOICE_PHRASE, False, None
            stream.say_ready(text)
        self._send(Ev.VOICE_ASSISTANT_INTENT_PROGRESS, {"tts_start_streaming": "1"})
        self._send(Ev.VOICE_ASSISTANT_INTENT_END, {"conversation_id": stream.id, "continue_conversation": "1" if listen else "0"})
        self.reopens = listen
        self._speak_end(stream, text)

    def _end_silent(self, stream):
        """Fatto, senza dire niente."""
        stream.finish()
        self._send(Ev.VOICE_ASSISTANT_INTENT_START)
        self._send(Ev.VOICE_ASSISTANT_INTENT_END, {"conversation_id": stream.id, "continue_conversation": "0"})
        self._send(Ev.VOICE_ASSISTANT_RUN_END)

    def _think(self):
        self._thinking_at = time.monotonic()
        self._send(Ev.VOICE_ASSISTANT_STT_VAD_END)

    def _speak_end(self, stream, text):
        self._send(Ev.VOICE_ASSISTANT_TTS_START, {"text": text})
        stream.finish()
        self._send(Ev.VOICE_ASSISTANT_TTS_END, {"url": self.url(stream.path)})
        self._send(Ev.VOICE_ASSISTANT_RUN_END)
        if self.times:
            log.info("%s: tempi: %s", self.name, self.times.told(stream.first_voice))

    async def _pieces(self, messages, direct):
        """La risposta a pezzi: del tool chiamato direttamente (vedi shortcuts.py), o dell'agente."""
        self.alone, self.used = False, None
        if direct:
            before = self.music.session
            try:
                said = await shortcuts.call(direct.tool, direct.args, direct.said)
                self.alone = True
                log.info("%s: %s senza l'agente", self.name, direct.tool)
                if said and (not direct.quiet or self.music.session in (None, before)):
                    yield said
                return
            except shortcuts.ToolError as e:
                log.warning("%s: %s non riuscito, chiedo all'agente: %s", self.name, direct.tool, e)
                direct.forget()
        self.used = []
        async with contextlib.aclosing(speech.ask_agent(messages, user=self.name, device=self.node or self.label)) as pieces:
            async for piece in pieces:
                if self.times and not self.times.agent and piece.strip():
                    self.times.agent = time.monotonic()
                yield piece

    async def _reply(self, text, stream, talk=(), direct=None, clear=""):
        """clear: la richiesta com'è meglio dirla all'agente, se da sola non si capisce ("avanti")."""
        self._send(Ev.VOICE_ASSISTANT_INTENT_START)
        self.followup = None
        messages = [{"role": "user", "content": _story(talk, clear or text)}]
        said, streaming, sorry = [], False, ""

        def go():                                                 # da qui l'Echo scarica e suona l'URL
            nonlocal streaming
            if not streaming:
                streaming = True
                self._send(Ev.VOICE_ASSISTANT_INTENT_PROGRESS, {"tts_start_streaming": "1"})

        async def keepalive():
            """Silenzio all'Echo quando l'agente non dice niente: hassmic abbandona dopo 30 s in "penso" e, a risposta
            cominciata ("Cerco sul web." e poi un tool lungo), chiude l'audio se non arriva niente per 15 s."""
            began, told = self._thinking_at or time.monotonic(), False
            while not stream.done:
                quiet = time.monotonic() - (stream.voice_until or began)
                if not told and quiet > (10 if stream.voice_until else c.KEEPALIVE_S):
                    told = True
                    log.info("%s: l'agente ci mette molto, tengo viva la richiesta", self.name)
                    if not stream.started:
                        stream.start(*await speech.tts_format())
                        go()
                if stream.started and quiet > 2:
                    stream.silence(0.5)
                await asyncio.sleep(0.5)

        ka = asyncio.get_running_loop().create_task(keepalive())
        run = asyncio.current_task()
        stream.on_abandoned = lambda: self._reply_cut(run)
        try:
            try:
                answer = speech.sentences(self._pieces(messages, direct))
                async with contextlib.aclosing(answer):
                    async for sentence in answer:
                        said.append(sentence)
                        if self.times and not self.times.sentence:
                            self.times.sentence = time.monotonic()
                        log.info("%s: risposta: %s", self.name, sentence)
                        await stream.feed_sentence(sentence)
                        go()
            except (speech.httpx.HTTPError, OSError, speech.AgentError, speech.VoiceError) as e:
                what, sorry = speech.failure(e)
                log.error("%s: %s: %s", self.name, what, speech.why(e))
                ka.cancel()
                said = []
                stream.say_ready(sorry)
                go()
        except asyncio.CancelledError:
            log.info("%s: agente fermato: %r", self.name, text)
            self.hub.webhook({"echo": self.name, "type": "request", "event": "cancelled", "text": text})
            raise
        finally:
            ka.cancel()
        reply = " ".join(said)
        ask_again = bool(c.FOLLOWUP and speech.expects_answer(reply))
        if ask_again:
            talk = [*talk, *_turn(clear or text, reply)]           # la prima richiesta resta: dice cosa volevi
            self.followup = (talk[:2] + talk[2:][-2 * TALK:], time.monotonic())
        self._send(Ev.VOICE_ASSISTANT_INTENT_END, {"conversation_id": stream.id, "continue_conversation": "1" if ask_again else "0"})
        self.reopens = ask_again
        if self.alone and not reply and not sorry:                    # fatto, senza niente da dire
            stream.finish()
            self._send(Ev.VOICE_ASSISTANT_RUN_END)
            return
        if not stream.started:
            log.warning("%s: l'agente non ha detto niente", self.name)
            stream.finish()
            self._send(Ev.VOICE_ASSISTANT_ERROR, {"code": "empty-reply", "message": "risposta vuota"})
            self._send(Ev.VOICE_ASSISTANT_RUN_END)
            return
        self._speak_end(stream, reply or sorry)
        log.info("%s: fine risposta (%d frasi%s)", self.name, len(said), ", riascolta" if ask_again else "")

    # ------------------------------------------------------------ comandi (per MCP e API)

    async def announce(self, text, listen=False):
        """Dice un testo sull'Echo. listen=True: poi ascolta la risposta (start_conversation), che va all'agente."""
        if not self.cli:
            raise RuntimeError(f"{self.name} non è collegato")
        self._announcing += 1
        try:
            async with self._announce_lock:
                return await self._announce(text, listen)
        finally:
            self._announcing -= 1
            self.url_music.after_announce()

    async def _announce(self, text, listen):
        await self.url_music.before_announce()                    # l'Echo suona un URL alla volta: pausa
        # Una risposta in corso: hassmic scarterebbe l'annuncio. Non all'infinito: può averlo chiesto l'agente, che per finire
        # la risposta aspetta noi.
        try:
            await asyncio.wait_for(self.url_music.media_idle.wait(), ANNOUNCE_WAIT_S)
        except asyncio.TimeoutError:
            pass
        if not self.cli:
            raise RuntimeError(f"{self.name} non è collegato")
        stream = audio.AudioStream()
        feeder = asyncio.get_running_loop().create_task(self._feed_text(stream, text))
        try:
            res = await self.cli.send_voice_assistant_announcement_await_response(
                self.url(stream.path), c.ANNOUNCE_TIMEOUT, text, start_conversation=listen)
        finally:
            await feeder
        log.info("%s: annuncio %s: %s", self.name, "riprodotto" if res.success else "non riprodotto", text)
        await asyncio.sleep(0.3)                                  # l'Echo libera il lettore un attimo dopo averlo detto
        return res.success

    async def _feed_text(self, stream, text):
        try:
            async for s in speech.sentences(_one(text)):
                await stream.feed_sentence(s)
        finally:
            stream.finish()

    def _entity(self, ref, kinds=None):
        ent = self.by_id.get(ref) or next((e for e in self.entities.values() if e.name.lower() == str(ref).lower()), None)
        if ent is None or (kinds and not isinstance(ent, kinds)):
            raise ValueError(f"entità sconosciuta su {self.name}: {ref}")
        return ent

    def rings_for(self, text) -> bool:
        """Sta suonando un timer o una sveglia, e la frase chiede di farlo smettere (non nomina un altro ancora in corso)."""
        ent = self.by_id.get("timer_ringing")
        if ent is None or "stop_ringing" not in self.by_id or not getattr(self.states.get(ent.key), "state", False):
            return False
        names = [t["name"] for t in self.planner.timers_list() if t.get("name")]
        return speech.silences(text) and not any(re.search(rf"\b{re.escape(n)}\b", text, re.I) for n in names)

    def media_player(self):
        return next(e for e in self.entities.values() if isinstance(e, api.MediaPlayerInfo))

    def volume(self):
        mp = next((s for s in self.states.values() if isinstance(s, api.MediaPlayerEntityState)), None)
        return round(mp.volume, 3) if mp is not None else None

    def set_volume(self, level: float):
        self.cli.media_player_command(self.media_player().key, volume=max(0.0, min(1.0, level)))

    def media(self, command=None, url=None, title="", headers=None, seek=0.0, live=False):
        """url: musica gestita dal bridge (vedi music.py). command: pause/resume(play)/stop della musica, oppure
        mute, unmute, volume_up, volume_down del media player."""
        if url:
            return self.music.play(url, title, headers, seek, live)
        cmd = (command or "").lower()
        if cmd == "pause":
            return self.music.pause()
        if cmd in ("play", "resume"):
            return self.music.resume()
        if cmd == "stop":
            self.music.stop()
            self.cli.media_player_command(self.media_player().key, command=api.MediaPlayerCommand.STOP)
            return self.music.status()
        if cmd:
            if cmd.upper() not in api.MediaPlayerCommand.__members__:
                raise ValueError(f"comando sconosciuto: {command}")
            self.cli.media_player_command(self.media_player().key, command=api.MediaPlayerCommand[cmd.upper()])
        return self.music.status()

    def describe(self, entities=False):
        p = self.planner
        d = {"name": self.name, "node": self.node, "protocol": self.proto, "address": self.label,
             "connected": self.connected, "timers": p.timers_list(), "alarms": p.alarms_list(),
             "reminders": p.reminders_list(), "notifications": len(p.s["notifications"]), "night": p.night_status()}
        mp = next((s for s in self.states.values() if isinstance(s, api.MediaPlayerEntityState)), None)
        if mp is not None:
            d["volume"] = round(mp.volume, 2)
            d["media_state"] = mp.state.name if hasattr(mp.state, "name") else mp.state
        d["music"] = {**self.music.status(), "sleep": p.sleep_status()}
        if entities:
            d["entities"] = []
            for e in sorted(self.entities.values(), key=lambda e: e.object_id):
                st = self.states.get(e.key)
                item = {"id": e.object_id, "name": e.name, "type": type(e).__name__.removesuffix("Info").lower()}
                if st is not None:
                    s = _jsonable(st)
                    for k in ("key", "device_id"):
                        s.pop(k, None)
                    item["state"] = s
                for extra in ("options", "min_value", "max_value", "step", "effects", "event_types", "unit_of_measurement"):
                    if getattr(e, extra, None):
                        item[extra] = _jsonable(getattr(e, extra))
                d["entities"].append(item)
            d["actions"] = sorted(self.services)
        return d

    def command(self, ref, value=None, **kw):
        """Comando generico su un'entità: switch/number/select/button/light/update/text/fan..."""
        e = self._entity(ref)
        k, cli = e.key, self.cli
        if isinstance(e, api.SwitchInfo):
            cli.switch_command(k, str(value).lower() in ("1", "true", "on"))
        elif isinstance(e, api.NumberInfo):
            cli.number_command(k, float(value))
        elif isinstance(e, api.SelectInfo):
            cli.select_command(k, str(value))
        elif isinstance(e, api.ButtonInfo):
            cli.button_command(k)
        elif isinstance(e, api.TextInfo):
            cli.text_command(k, str(value))
        elif isinstance(e, api.UpdateInfo):
            cli.update_command(k, api.UpdateCommand[(str(value) if value else "install").upper()])
        elif isinstance(e, api.LightInfo):
            on = str(value).lower() not in ("0", "false", "off") if value is not None else True
            args = {"state": on}
            if kw.get("brightness") is not None:
                args["brightness"] = float(kw["brightness"])
            if kw.get("rgb"):
                args["rgb"] = tuple(float(x) for x in kw["rgb"])
            if kw.get("effect"):
                args["effect"] = kw["effect"]
            cli.light_command(k, **args)
        elif isinstance(e, api.MediaPlayerInfo):
            self.media(command=value)
        else:
            raise ValueError(f"{e.object_id}: tipo {type(e).__name__} non comandabile")
        return e.object_id


async def _one(text):
    yield text
