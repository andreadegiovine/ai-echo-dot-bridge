"""Servizi vocali e agente: STT (Wyoming), TTS (Wyoming), agente OpenAI-compatibile, fine frase, sussurro."""
import asyncio
import collections
import contextlib
import hashlib
import json
import logging
import os
import re
import time
import wave

from . import isolate                                            # prima di Silero: imposta OMP_THREAD_LIMIT

import httpx
import numpy as np
from pysilero_vad import SileroVoiceActivityDetector
from wyoming.asr import Transcribe, Transcript
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.client import AsyncClient
from wyoming.error import Error
from wyoming.tts import Synthesize, SynthesizeVoice

from . import config as c, phrases, shortcuts
from .planner import now_local

log = logging.getLogger("echo-bridge")

RATE, WIDTH, CH = 16000, 2, 1
FRAME, FRAME_S = 512 * WIDTH, 0.032                             # blocco di Silero VAD
PRE_ROLL, POST_ROLL = 4800 * WIDTH, 4000 * WIDTH                 # 0,3 s prima e 0,25 s dopo la voce
EARLY = 4                                                        # blocchi di silenzio dopo cui si trascrive in anticipo: aspettarne di più non serve
TEXT_WAIT_MS = 300                                               # quanto tenere aperto il microfono se il testo anticipato non è pronto
SOFT = round(0.8 / FRAME_S)                                      # quanto può durare la voce più bassa a fine frase
SENTENCE_END = re.compile(r"[.!?;:…]+[\"'”»)]*(?=\s)|\n")
CLAUSE_END = re.compile(r"[,;:](?=\s)")
SHORT, LONG, CLAUSE = 12, 60, 30                                 # lettere: "Certo!" va con la frase dopo; se la prima è lunga si comincia alla
                                                                 # virgola, se prima ce ne sono abbastanza
STALL_S = 0.3                                                    # agente fermo dopo "Cerco sul web.": la frase è finita, non è un "19." di "19.5"
END_OF_STREAM = object()
MAX_LAG = 3 * RATE * WIDTH                                        # isolamento così indietro: il processore non ce la fa
OWN_RANGE_DB = 20                                                # come VAD_RANGE_DB, per la voce isolata: gli altri non ci sono più
CATCH_UP = 4 * RATE * WIDTH                                       # quanto audio già arrivato isolare se aveva scommesso su un'altra voce
BLOCK, BET_BLOCK = 2 * FRAME, 5 * FRAME                          # quanto audio isolare per volta: a blocchi più grandi costa la metà
OVER, WHO = "finita", "chi parla"
STT_TIMEOUT_S = 25                                               # hassmic abbandona dopo 30 s in "penso"
TTS_TIMEOUT_S = 30                                               # senza ricevere niente per una frase
CONNECT_S = 5
RETRY_S = 5                                                      # per quanto si riprova se l'agente si sta riavviando
AGENT_PHRASE = "Scusa, l'agente ha dato un errore."
STT_PHRASE = "Scusa, il riconoscimento vocale non risponde."
VOICE_PHRASE = "Scusa, ho un problema con la voce."


class SttError(RuntimeError):
    """Il riconoscimento vocale non c'è, si è bloccato o ha dato errore."""


class VoiceError(RuntimeError):
    """La sintesi vocale non c'è, si è bloccata o ha dato errore."""


class AgentError(RuntimeError):
    """L'agente risponde, ma con un errore (contesto pieno, tool andato male, modello non caricato)."""


def failure(e):
    """Un errore durante la risposta: (cosa dire nel log, cosa dire a voce)."""
    if isinstance(e, AgentError):
        return "l'agente ha dato un errore", AGENT_PHRASE
    if isinstance(e, VoiceError):
        return "voce non disponibile", VOICE_PHRASE
    return "agente non raggiungibile", c.ERROR_PHRASE


def why(e):
    """Molti errori di rete non hanno testo."""
    return str(e) or type(e).__name__


def clean_for_speech(text):
    text = re.sub(r"<think>.*?</think>", " ", text, flags=re.S)
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"https?://\S+", " ", text)
    text = re.sub(r"[*_`#>|~]+", " ", text)
    text = re.sub("[\U0001F000-\U0001FAFF☀-➿]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


# "Dimmi quale preferisci.": chiede una risposta senza punto di domanda. Non "Fammi sapere se ti serve altro."
ASKS = re.compile(r"(?:ok|va bene|certo|allora|per favore)?[\s,]*(?:dimmi|indicami|specificami|precisami|confermami|scegli|ripeti|ripetimi|"
                  r"fammi sapere)\b(?!.*\b(?:altro|bisogno|serve|servisse|pure)\b)", re.I)


def expects_answer(reply: str) -> bool:
    """La risposta aspetta una replica? Una domanda alla fine, anche seguita da virgolette, parentesi o da una o due
    frasi brevi ("Vuoi che la spenga? Posso anche abbassarla."), oppure un invito a rispondere ("Dimmi quale.")."""
    reply = reply.strip()
    q = reply.rfind("?")
    if q >= 0:
        tail = [s for s in re.split(r"(?<=[.!…])\s+", reply[q + 1:].strip()) if re.search(r"\w", s)]
        if len(tail) <= 2 and sum(map(len, tail)) <= 120:
            return True
    last = [s for s in re.split(r"(?<=[.!?…])\s+", reply) if re.search(r"\w", s)][-1:]
    return bool(last and ASKS.match(last[0]))


def strip_wake_word(text):
    """"Alexa" all'inizio, anche come lo scrive a volte il riconoscimento vocale: "Alessa", "Alex", "Excellent"."""
    return re.sub(r"^\W*(?:alexa|alexia|alessa|alessia|alex|excellent)\b\W*", "", text, flags=re.I).strip()


class Heard(str):
    """Quello che hai detto, con la sicurezza del riconoscimento (0-1), se è una frase di casa già completa e, quando non è sicuro,
    la frase che dici di solito più vicina all'audio."""

    def __new__(cls, text, sure=1.0, complete=False, maybe=""):
        self = super().__new__(cls, text)
        self.sure, self.complete, self.maybe = sure, complete, maybe
        return self


# una frase non finisce così: "metti un timer di", "ricordami che", "accendi". Un punto di domanda non cambia: "quanto fa cinque per?"
UNFINISHED = re.compile(
    r"(?:.*\W)?(?:di|a|da|in|con|per|tra|fra|e|o|che|il|lo|la|i|gli|le|l|un|una|(?:a|da|de|ne|su)(?:l|ll|ll[oae]|i|gli)|devo|mio|mia|ehm?|mh+)"
    r"|(?:metti(?:mi)?|imposta|accendi|spegni|alza|abbassa|apri|chiudi|aggiungi|togli|cerca|chiama|ricordami|svegliami|riproduci|dimmi)", re.I)


def unfinished(text: str) -> bool:
    return bool(UNFINISHED.fullmatch(text.strip(" .!?,;:…'’")))


YES = re.compile(r"(?:\W*\b(?:s[iì]|c|ci|esatto|certo|giusto|corretto|confermo|ok|okay|va bene|proprio così|perfetto|grazie)\b)+\W*", re.I)
NO = re.compile(r"\W*\bno\b(?:\W+(?:grazie|ho detto|dicevo|intendevo|volevo dire)\b)?\W*", re.I)
FORGET = re.compile(r"\W*(?:no\W+)?(?:niente|nulla|annulla|lascia (?:stare|perdere)|fa niente|non importa|no grazie|stop|basta)\W*", re.I)


def invented(text: str) -> bool:
    """Quello che il riconoscimento vocale scrive di solito quando sente solo "Alexa" e il sottofondo. Potresti averlo detto davvero."""
    return bool(re.fullmatch(r"\W*grazie(?: mille| a tutti)?\W*", text, re.I))


def is_voiced(frame: bytes) -> bool:
    """True se il frame ha un tono (corde vocali che vibrano, 70-400 Hz). Il sussurro non ne ha: è solo fruscio.
    Si misura il tono, non il volume, perché l'Echo alza da solo il guadagno di chi parla piano."""
    x = np.frombuffer(frame, dtype="<i2").astype(np.float32)
    x -= x.mean()
    cor = np.correlate(x, x, "full")[len(x) - 1:]
    e = np.cumsum(x * x)
    lags = np.arange(RATE // 400, RATE // 70 + 1)
    head = e[len(x) - 1 - lags]
    tail = e[-1] - e[lags - 1]
    norm = np.sqrt(np.maximum(head * tail, 1e-6))
    return float(np.max(cor[lags] / norm)) > 0.5


def attenuate(pcm: bytes, gain: float) -> bytes:
    if gain == 1.0:
        return pcm
    return (np.frombuffer(pcm, dtype="<i2").astype(np.float32) * gain).astype("<i2").tobytes()


def whisper_gain():
    return 10 ** (c.WHISPER_GAIN_DB / 20)


class Phrase:
    """Dove comincia e finisce la voce, un blocco da 32 ms alla volta."""

    def __init__(self, vad, threshold, range_db=None):
        self.vad, self.threshold = vad, threshold
        self.range_db = c.VAD_RANGE_DB if range_db is None else range_db
        self.soft, self.mine = 0, 0                              # blocchi di voce più bassa di così attaccati alla tua, e dove finiva quella piena
        self.others = False                                      # c'è qualcun altro che parla più piano
        self.used = 0                                            # byte già guardati
        self.run, self.speech, self.silence = 0, False, 0        # in blocchi
        self.first = self.last = 0                               # dove comincia e finisce la voce, in byte
        self.maybe = 0                                           # ultimo punto senza niente che somigli a voce (sussurro, inizio)
        self.speech_frames = self.tonal_frames = 0
        self.recent, self.loud = collections.deque(maxlen=8), 0.0    # potenza degli ultimi 256 ms, e la più alta sentita
        self.powers = []                                         # di ogni blocco, finché non c'è voce
        self.voiced_s = 0.0

    @property
    def over(self):
        return self.quiet(c.SILENCE_MS)

    def quiet(self, ms):
        """Hai parlato, e adesso sono ms millisecondi che non dici niente."""
        return self.speech and self.silence * FRAME_S * 1000 >= ms

    def step(self, frame: bytes) -> bool:
        """True se il blocco è voce."""
        self.used += FRAME
        x = np.frombuffer(frame, "<i2").astype(np.float32)
        self.recent.append(float(np.mean(x * x)))
        if not self.speech:
            self.powers.append(self.recent[-1])
        power = sum(self.recent) / len(self.recent)
        p = self.vad(frame)
        if p < self.threshold / 3:
            self.maybe = self.used
        # una volta cominciato basta meno; chi è molto più piano di te (TV, altre persone) non conta, ma a fine frase si cala:
        # se la voce bassa segue la tua senza stacco è ancora tua. Se però va avanti oltre SOFT era qualcun altro, dall'inizio
        voice = p >= (self.threshold - 0.15 if self.speech else self.threshold)
        if voice and self.speech and self.range_db > 0 and power < self.loud * 10 ** (-self.range_db / 10):
            voice = not self.silence and not self.others and power > self.loud * 10 ** (-(self.range_db + 8) / 10)
            if voice:
                self.soft += 1
                if self.soft > SOFT:
                    voice, self.others = False, True
                    self.last, self.silence = self.mine, self.soft - 1
        elif voice:
            self.soft, self.mine = 0, self.used
        if voice:
            self.voiced_s += FRAME_S
            if c.WHISPER_DETECT:
                self.speech_frames += 1
                self.tonal_frames += is_voiced(frame)
            self.run, self.silence, self.last, self.loud = self.run + 1, 0, self.used, max(self.loud, power)
            if self.run >= 4 and not self.speech:                # 130 ms di voce: stai parlando
                self.speech, self.first = True, self.maybe
        else:
            self.run = 0
            self.silence += 1
            if not self.speech:
                self.loud = 0.0
        return voice

    def whispered(self, audio) -> bool:
        """Blocchi nettamente più forti (12 dB) del silenzio che li segue: un sussurro, che Silero a volte non riconosce."""
        n = round(c.SILENCE_MS / 1000 / FRAME_S)
        if len(self.powers) < n + 10:
            return False
        a = np.array(self.powers)
        strong = np.flatnonzero(a[:-n] > 16 * max(a[-n:].mean(), 100.0))
        if len(strong) < 10 or a[-n:].max() >= a[strong].mean() / 8:
            return False
        self.speech, self.first, self.last = True, int(strong[0]) * FRAME, int(strong[-1] + 1) * FRAME
        self.voiced_s = len(strong) * FRAME_S
        self.speech_frames = len(strong)
        self.tonal_frames = sum(is_voiced(bytes(audio[i * FRAME:(i + 1) * FRAME])) for i in strong)
        return True


class Take(bytes):
    """Una richiesta, con la stessa sentita dall'altro microfono dell'Echo se c'è (Transcription input = Both)."""
    other = b""

    def __new__(cls, pcm, other=b""):
        self = super().__new__(cls, pcm)
        if len(other) == len(pcm):
            self.other = other
        return self


class Listener:
    """Ascolta il microfono finché hai finito di parlare. feed() con i blocchi audio, end() se l'Echo dice che hai
    finito (fine richiesta sentita sull'Echo), poi await result() -> (pcm o None, quota di parlato con tono) e
    await hear(pcm). Con STT_EARLY la trascrizione comincia già alla prima pausa: se non dici altro l'audio è lo stesso, e
    quando la frase è chiusa il testo è pronto o quasi; se riprendi a parlare viene buttata. close() alla fine.
    asked: di chi era la domanda (isolate.voiceprint), se l'Echo riascolta da solo: una voce diversa e sconosciuta, come quella
    della TV, è come non aver sentito niente.
    Appena riconosce chi parla (isolate.py) decide sull'audio con la sua voce sola, e la frase finisce quando finisce lui."""

    def __init__(self, no_speech_s=None, asked=None):
        self.asked, self.who = asked, None                       # who: di chi è l'ultima frase capita
        self.no_speech_s = c.NO_SPEECH_S if no_speech_s is None else no_speech_s
        self.voiced_s = 0.0                                      # quanto parlato c'era nell'ultimo result()
        self.pause_s = 0.0                                       # quanto silenzio ha aspettato prima di chiudere la frase
        self.ended = False                                       # l'Echo ha chiuso il microfono
        self.vad = SileroVoiceActivityDetector()
        self.threshold = {0: 0.3, 1: 0.4, 3: 0.6}.get(c.VAD_MODE, 0.5)
        self.pending = b""
        self.q = asyncio.Queue()
        self.on_speech = None                                    # callback al primo parlato (STT_VAD_START)
        self.early = None                                        # (audio, task, dove finiva) della trascrizione anticipata
        self.track = isolate.Track()
        self.own = None                                          # VAD della voce isolata
        self.own_pending = b""
        self.behind = 0                                          # quanto di pending non è ancora stato isolato
        self.heard = self.around = b""                           # audio del microfono: la frase, e con i suoi dintorni
        self.info = ""                                           # per il log
        self.second, self.two = bytearray(), False               # l'altro microfono, lungo quanto tutto l'audio arrivato
        self.past = 0                                            # quanto audio c'era prima di pending

    def feed(self, data: bytes, other: bytes = b""):
        """other: lo stesso momento dall'altro microfono. Dove manca (il silenzio che l'Echo mette all'inizio) vale data."""
        if len(other) == len(data) and data:
            self.two = True
        else:
            other = data
        self.second += other
        self.q.put_nowait(data)

    def end(self):
        self.q.put_nowait(END_OF_STREAM)

    def close(self):
        if self.early:
            self.early[1].cancel()
            self.early = None

    def _over(self, ph):
        """La frase è finita? Se il testo c'è già il silenzio che serve dipende da quello, come tra persone."""
        ms = c.SILENCE_MS
        if self.early:
            task = self.early[1]
            if not task.done():
                ms += TEXT_WAIT_MS                                # va aspettato comunque: intanto puoi ancora andare avanti
            elif not task.cancelled() and not task.exception():
                text = task.result()[0]
                if getattr(text, "complete", False) and not unfinished(text):
                    ms = min(ms, c.SILENCE_DONE_MS)
                elif unfinished(text):
                    ms = max(ms, c.SILENCE_MORE_MS)
        return ph.quiet(ms)

    def _guess(self, pcm, end):
        self.close()
        task = asyncio.get_running_loop().create_task(hear(pcm))
        task.add_done_callback(lambda t: t.cancelled() or t.exception())     # se fallisce ci riprova hear()
        self.early = (pcm, task, end)

    async def hear(self, pcm):
        """Come speech.hear(), ma se la trascrizione anticipata era di questo audio aspetta quella."""
        name = f"{now_local():%Y%m%d-%H%M%S-%f}.wav"
        if c.SAVE_AUDIO > 0:
            heard = self.heard or pcm                            # com'era, non isolata
            save_audio(heard, name)
            if getattr(heard, "other", b""):
                save_audio(heard.other, name[:-4] + OTHER)
        around, heard = self.around, self.heard                  # prima di un altro result()
        who, known = isolate.voiceprint(heard or pcm), self.track.on
        if self.info:
            log.info("%s", self.info)
        said = await self._hear(pcm)
        if not said[0] and heard and heard != pcm and self.voiced_s >= 1.2:      # più di "Alexa", ma isolato non dice niente
            said = await hear(heard)
        if said[0] and self.asked and not known and not is_stop(said[0]) and (why := await self._stranger(who)):
            log.info("ignoro %r: non è la voce di chi ha chiesto (%s)", said[0], why)
            return Heard(""), ""
        self.who = who
        if said[0] and around and (known or not self.asked):     # nel dubbio la TV non diventa una voce di casa
            isolate.learn(around, name)
        return said

    async def _stranger(self, who):
        try:
            return await isolate.stranger(who, self.asked)
        except Exception as e:                                    # noqa: BLE001
            log.warning("voce di chi risponde non controllata: %s", why(e))
            return ""

    async def _hear(self, pcm):
        early, self.early = self.early, None
        if early:
            try:
                if early[0] == pcm:
                    return await early[1]
            except SttError as e:
                if isinstance(e.__cause__, TimeoutError):         # bloccato: un'altra attesa supererebbe quella dell'Echo
                    raise
            finally:
                early[1].cancel()
        return await hear(pcm)

    async def result(self):
        track = self.track
        audio, own = bytearray(self.pending), bytearray(self.own_pending)    # il microfono, e la sola voce di chi ha chiesto
        given = len(audio) - self.behind                         # quanto audio ha già ricevuto l'isolamento
        raw = Phrase(self.vad, self.threshold)
        mine = Phrase(self.own, self.threshold, OWN_RANGE_DB) if track.on else None
        self.voiced_s, self.info = 0.0, ""
        start, started = time.monotonic(), False

        def done(final=True):
            ph = mine or raw
            base = self.past
            if final:
                self.past += ph.used
                self.voiced_s, self.pause_s = ph.voiced_s, ph.silence * FRAME_S
                self.pending = bytes(audio[ph.used:])
                self.own_pending = bytes(own[ph.used:]) if mine else b""
                self.behind = len(audio) - given if mine else 0
                if not mine:
                    track.guess = track.stream = None            # la prossima frase ricomincia da capo
            if not ph.speech:
                return None, 1.0
            # solo la voce, con un po' di margine: meno audio da trascrivere e niente rumore o TV dopo la frase
            a, b = max(0, ph.first - PRE_ROLL), ph.last + POST_ROLL
            if not final or self.early:                          # lo stesso audio della trascrizione anticipata: il testo è di quello
                b = min(b, self.early[2] if final else ph.used)
            pcm = Take(audio[a:b], bytes(self.second[base + a:base + b]) if self.two else b"")
            if final:
                self.heard, self.around = pcm, bytes(audio[max(0, a - RATE * WIDTH):])
            if mine:
                pcm, others = isolate.blend(pcm, bytes(own[a:b]))
                if final:
                    self.info = f"riconosco {track.voice.name} ({track.like:.2f}), {others}"
            return pcm, (ph.tonal_frames / ph.speech_frames if ph.speech_frames else 1.0)

        def advance(ph, buf):
            """Guarda i blocchi arrivati: OVER se la frase è finita, WHO se è il momento di riconoscere chi parla."""
            nonlocal start, started
            while len(buf) - ph.used >= FRAME:
                voice = ph.step(bytes(buf[ph.used:ph.used + FRAME]))
                if voice:
                    self.close()                                 # la frase continua
                if ph.speech and not started:
                    started, start = True, time.monotonic()      # MAX_REQUEST_S vale da quando cominci
                    if self.on_speech:
                        self.on_speech()
                if self._over(ph) or ph is raw and not ph.speech and not voice and ph.whispered(buf):
                    return OVER
                if ph.speech and ph.silence == EARLY and c.STT_EARLY:
                    self._guess(done(False)[0], ph.used)
                if ph is raw and ph.speech and track.due(ph.voiced_s, ph.silence == 3):
                    return WHO
            return None

        async def isolated():
            """Dà all'isolamento l'audio arrivato."""
            nonlocal given
            if track.fresh:
                given = max(0, raw.first - RATE, raw.used - CATCH_UP)     # mezzo secondo prima che cominci
                own[:], track.fresh = bytes(given), False
            elif len(audio) - given > MAX_LAG:
                raise RuntimeError("il processore non sta al passo")
            piece, given = bytes(audio[given:]), len(audio)
            own.extend(await track.run(track.push, piece))

        async def follow():
            """Riconosce chi parla e ricomincia da capo la frase con la sua voce sola. Se non lo conosce non cambia niente."""
            nonlocal mine
            if not await track.run(track.lock, bytes(audio[raw.first:raw.last])):
                return
            await isolated()
            self.own = SileroVoiceActivityDetector()
            ph = Phrase(self.own, self.threshold, OWN_RANGE_DB)
            while len(own) - ph.used >= FRAME and not ph.over:
                ph.step(bytes(own[ph.used:ph.used + FRAME]))
            if not ph.speech or ph.voiced_s < 0.4:
                raise RuntimeError("della voce non resta quasi niente")
            self.close()
            mine = ph
            if ph.silence >= EARLY and not ph.over and c.STT_EARLY:
                self._guess(done(False)[0], ph.used)

        async def finished(closed):
            """Guarda l'audio arrivato. True se la frase è finita."""
            nonlocal mine
            try:
                if mine:
                    if len(audio) - given < BLOCK and not closed:
                        return False
                    await isolated()
                    while len(audio) - raw.used >= FRAME:        # pronto a riprendere da qui se l'isolamento si ferma
                        raw.step(bytes(audio[raw.used:raw.used + FRAME]))
                    return advance(mine, own) == OVER
                while (now := advance(raw, audio)) == WHO:
                    await follow()
                    if mine:
                        return self._over(mine)
                if now != OVER and raw.speech and not track.dead and not closed:
                    if track.stream is None:
                        await track.run(track.bet)
                    if track.stream and (track.fresh or len(audio) - given >= BET_BLOCK):
                        await isolated()
                return now == OVER
            except Exception as e:                               # noqa: BLE001
                log.warning("isolamento della voce interrotto: %s", why(e))
                track.off()
                mine = None
                self.close()
                return raw.over or advance(raw, audio) == OVER

        while True:
            left = (self.no_speech_s if not started else c.MAX_REQUEST_S) - (time.monotonic() - start)
            if left <= 0:
                return done()
            try:
                data = [await asyncio.wait_for(self.q.get(), timeout=left)]
            except asyncio.TimeoutError:
                continue
            while track.stream and data[-1] is not END_OF_STREAM and not self.q.empty():     # l'isolamento costa meno a blocchi grandi
                data.append(self.q.get_nowait())
            closed = data[-1] is END_OF_STREAM
            for d in data[:len(data) - closed]:
                audio += d
            over = (len(data) > closed or mine and given < len(audio)) and await finished(closed)
            if closed:
                self.ended = True
            if over or closed:
                return done()


def chat_id(device: str) -> str:
    """Una conversazione al giorno per Echo: "echo-show-8-5695c4-20261222" (data nel fuso TIMEZONE)."""
    return f"{re.sub(r'[^A-Za-z0-9_.-]+', '-', device).strip('-')}-{now_local():%Y%m%d}"


def clean_transcript(text: str) -> str:
    """Parakeet non ha il simbolo dei gradi e scrive "22<unk>"."""
    text = re.sub(r"(\d)\s*<unk>", r"\1 gradi", text)
    return re.sub(r"\s+", " ", text.replace("<unk>", " ")).strip()


OTHER = "-asr.wav"                                               # la stessa richiesta dall'altro microfono


def save_audio(pcm: bytes, name: str):
    """Per capire se sbaglia il riconoscimento o se il microfono sente male: le ultime SAVE_AUDIO richieste."""
    d = os.path.join(c.STATE_DIR, "audio")
    try:
        os.makedirs(d, mode=0o700, exist_ok=True)
        with wave.open(os.path.join(d, name), "wb") as w:
            w.setnchannels(CH)
            w.setsampwidth(WIDTH)
            w.setframerate(RATE)
            w.writeframes(pcm)
        files = [f for f in os.listdir(d) if f.endswith(".wav")]
        keep = sorted({f.removesuffix(OTHER).removesuffix(".wav") for f in files})[-c.SAVE_AUDIO:]
        for old in files:
            if old.removesuffix(OTHER).removesuffix(".wav") not in keep:
                os.remove(os.path.join(d, old))
    except OSError as e:
        logging.getLogger("echo-bridge").warning("audio della richiesta non salvato: %s", e)


def same_words(a: str, b: str) -> bool:
    """Uguali a parte maiuscole, punteggiatura, spazi e numeri in cifre o in parole."""
    return phrases.key(a) == phrases.key(b)


async def hear(pcm: bytes) -> tuple[str, str]:
    """(cosa hai detto, messaggio per l'agente), senza "Alexa". Con STT2_URI ascoltano due motori insieme: se capiscono
    cose diverse, il messaggio le contiene tutte e due e sceglie l'agente. Se uno dei due non risponde basta l'altro."""
    if not c.STT2_URI:
        text = await transcribe(pcm)
        text = Heard(strip_wake_word(text), getattr(text, "sure", 1.0), getattr(text, "complete", False),
                     getattr(text, "maybe", ""))
        return text, str(text)
    second = asyncio.get_running_loop().create_task(_transcribe(c.STT2_URI, pcm))
    try:
        try:
            text, failed = strip_wake_word(await transcribe(pcm)), None
        except (OSError, RuntimeError) as e:
            text, failed = "", e
        try:
            other = strip_wake_word(await asyncio.wait_for(second, c.LLM_TIMEOUT if failed else c.STT2_WAIT_S))
        except (OSError, RuntimeError, asyncio.TimeoutError) as e:
            if failed:
                raise failed from e
            log.warning("secondo riconoscimento non disponibile: %s", why(e))
            return text, text
    finally:
        second.cancel()
    if failed:
        log.warning("primo riconoscimento non disponibile: %s", failed)
        return other, other
    # vuoto per il primo: era rumore (Qwen lo riconosce), e il secondo sul rumore può inventare
    if not text or not re.search(r"\w", other) or same_words(text, other):
        return text, text
    log.info("trascrizioni diverse: %r | %r", text, other)
    for t in (text, other):                                       # l'Echo deve vedere "stop" per fermare musica e suoneria
        if is_stop(t):
            return t, t
    return text, 'La richiesta è "{}" o "{}"'.format(text.replace('"', "'"), other.replace('"', "'"))


def is_stop(text: str) -> bool:
    return text.strip(" .!?,").lower() in ("stop", "basta")


SILENCE = re.compile(
    r"\W*(?:ok(?:ay)?\W+|va bene\W+|s[iì]\W+)?(?:"
    r"(?:ferma|spegni|stoppa|blocca|interrompi|disattiva|chiudi|togli|annulla|cancella|stop|basta|silenzia|zittisci)(?:l[oa]|ti)?"
    r"(?:\W+(?:con\W+)?(?:il|la|l|lo|i|le|questo|questa|quel|quella)?\W*(?:timer|sveglia|sveglie|suoneria|allarme|promemoria)"
    r"(?:\W+(?:del|della|dello|dell|dei|delle|di|per)\b(?!.*\b(?:e|poi|dopodomani|domani|stasera|(?:lune|marte|mercole|giove|vener)d[iì]|sabato|domenica)\b).{1,30})?)?"
    r"|(?:il )?timer\W+(?:stop|basta)|basta così|ho (?:sentito|capito)|silenzio|zitt[oa]|smettila)(?:\W+(?:grazie|per favore))?\W*", re.I)


def silences(text: str) -> bool:
    """Mentre suona un timer o una sveglia: "ferma il timer", "spegnila", "basta così" parlano della suoneria."""
    return bool(SILENCE.fullmatch(text))


async def transcribe(pcm: bytes) -> str:
    return await _transcribe(c.STT_URI, pcm)


async def _transcribe(uri: str, pcm: bytes) -> str:
    try:
        async with asyncio.timeout(STT_TIMEOUT_S):
            return await _transcribe_with(uri, pcm)
    except TimeoutError as e:
        raise SttError(f"STT: nessuna risposta da {uri} in {STT_TIMEOUT_S} s") from e
    except OSError as e:
        raise SttError(f"STT: {uri}: {why(e)}") from e


async def _transcribe_with(uri, pcm):
    async with AsyncClient.from_uri(uri) as stt:
        context, channels = {}, CH
        if uri == c.STT_URI and c.FOLLOWUP and c.STT_CONFIDENCE > 0:
            context = {"usual": phrases.house().usual(), "titles": shortcuts.songs().titles(), "below": c.STT_CONFIDENCE}
        other = getattr(pcm, "other", b"")
        if other and uri == c.STT_URI and c.STT_MODEL == "cohere":      # i due microfoni, uno per canale (stt_cohere.py)
            context["two"], channels = True, 2
            pcm = np.stack([np.frombuffer(pcm, "<i2"), np.frombuffer(other, "<i2")], 1).tobytes()
        await stt.write_event(Transcribe(language=c.STT_LANG, context=context or None).event())
        await stt.write_event(AudioStart(rate=RATE, width=WIDTH, channels=channels).event())
        for i in range(0, len(pcm), 3200 * channels):
            await stt.write_event(AudioChunk(rate=RATE, width=WIDTH, channels=channels, audio=pcm[i:i + 3200 * channels]).event())
        await stt.write_event(AudioStop().event())
        while True:
            ev = await stt.read_event()
            if ev is None:
                raise ConnectionError("STT ha chiuso la connessione")
            if Error.is_type(ev.type):
                raise SttError(f"STT: {Error.from_event(ev).text}")
            if Transcript.is_type(ev.type):
                return Heard(clean_transcript(Transcript.from_event(ev).text), float(ev.data.get("confidence", 1)), bool(ev.data.get("complete")),
                             str(ev.data.get("maybe") or ""))


_tts_format = None


async def tts_format():
    """Formato della voce, per cominciare l'audio prima della prima frase: non si può più cambiare dopo."""
    if _tts_format is None:
        try:
            async for _ in synthesize("Ok."):
                pass
        except (OSError, RuntimeError) as e:
            log.warning("formato della voce sconosciuto, uso 22050 Hz: %s", e)
    return _tts_format or (22050, 2, 1)


async def synthesize(text: str):
    """("start", (rate, width, channels)) e poi ("chunk", bytes) per una frase, da Piper."""
    global _tts_format
    tts, sound = AsyncClient.from_uri(c.TTS_URI), False

    async def within(seconds, coro):                             # non asyncio.timeout: qui in mezzo c'è un yield
        try:
            return await asyncio.wait_for(coro, seconds)
        except TimeoutError as e:
            raise VoiceError(f"TTS: nessuna risposta da {c.TTS_URI} in {seconds} s") from e
        except OSError as e:
            raise VoiceError(f"TTS: {c.TTS_URI}: {why(e)}") from e
    try:
        await within(CONNECT_S, tts.connect())
        await within(CONNECT_S, tts.write_event(Synthesize(text=text, voice=SynthesizeVoice(name=c.TTS_VOICE)).event()))
        while True:
            ev = await within(TTS_TIMEOUT_S, tts.read_event())
            if ev is None or AudioStop.is_type(ev.type):
                if not sound and re.search(r"\w", text):
                    raise VoiceError("TTS: nessun audio" if ev else "TTS: connessione chiusa senza audio")
                return
            if AudioStart.is_type(ev.type):
                s = AudioStart.from_event(ev)
                _tts_format = (s.rate, s.width, s.channels)
                yield ("start", _tts_format)
            elif AudioChunk.is_type(ev.type):
                pcm = AudioChunk.from_event(ev).audio
                sound = sound or bool(pcm)
                yield ("chunk", pcm)
            elif Error.is_type(ev.type):
                raise VoiceError(f"TTS: {Error.from_event(ev).text}")
    finally:
        with contextlib.suppress(OSError):
            await tts.disconnect()


# ---------------------------------------------------------------- frasi d'errore già pronte

_ready: dict[str, tuple] = {}                                    # testo -> (formato, pcm)


def _ready_path(text):
    key_ = hashlib.sha256(f"{c.TTS_URI}|{c.TTS_VOICE}|{c.TTS_SPEED}|{c.TTS_STYLE}|{text}".encode()).hexdigest()[:16]
    return os.path.join(c.STATE_DIR, "frasi", key_ + ".wav")


async def prepare_phrases():
    """Le frasi d'errore dette in anticipo e tenute su disco: servono proprio quando la voce non risponde."""
    global _tts_format
    texts = [c.ERROR_PHRASE, AGENT_PHRASE, STT_PHRASE, VOICE_PHRASE]
    for text in texts:
        path = _ready_path(text)
        try:
            with wave.open(path) as w:
                _ready[text] = (w.getframerate(), w.getsampwidth(), w.getnchannels()), w.readframes(w.getnframes())
                _tts_format = _tts_format or _ready[text][0]
                continue
        except (OSError, EOFError, wave.Error):
            pass
        while text not in _ready:
            fmt, pcm = None, b""
            try:
                async with contextlib.aclosing(synthesize(text)) as parts:
                    async for kind, value in parts:
                        if kind == "start":
                            fmt = value
                        else:
                            pcm += value
            except VoiceError as e:
                log.debug("frase d'errore non ancora pronta: %s", e)
                await asyncio.sleep(60)
                continue
            _ready[text] = fmt, pcm
        try:
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            with wave.open(path + ".tmp", "wb") as w:
                w.setframerate(fmt[0])
                w.setsampwidth(fmt[1])
                w.setnchannels(fmt[2])
                w.writeframes(pcm)
            os.replace(path + ".tmp", path)
        except OSError as e:
            log.warning("frase d'errore non salvata: %s", e)
    keep = {os.path.basename(_ready_path(t)) for t in texts}
    with contextlib.suppress(OSError):
        for f in os.listdir(os.path.dirname(_ready_path(""))):    # quelle di altre voci
            if f not in keep:
                os.remove(os.path.join(os.path.dirname(_ready_path("")), f))


def ready(text, fmt=None):
    """(formato, pcm) della frase, o due toni se non c'è ancora o l'audio è già partito in un altro formato (fmt)."""
    have = _ready.get(text)
    if have and fmt in (None, have[0]):
        return have
    fmt = fmt if fmt and fmt[1] == 2 else (22050, 2, 1)
    t = np.arange(int(fmt[0] * 0.25)) / fmt[0]
    env = np.minimum(1, np.minimum(t, t[::-1]) / 0.02)           # senza scatti all'inizio e alla fine
    x = np.concatenate([np.sin(2 * np.pi * hz * t) * env for hz in (440, 330)]) * 6000
    return fmt, np.repeat(x.astype("<i2"), fmt[2]).tobytes()


_bg = set()


async def _stop_stream(headers):
    """Con X-Conversation-Id llama-server continua a generare anche a connessione chiusa: lo ferma solo questo DELETE."""
    url = c.LLM_URL.rsplit("/chat/completions", 1)[0] + "/stream"
    try:
        async with httpx.AsyncClient(timeout=5) as http:
            await http.delete(url, params={"conv_id": headers[c.LLM_CHAT_HEADER]},
                              headers={k: v for k, v in headers.items() if k == "Authorization"})
    except httpx.HTTPError as e:
        log.warning("stop non arrivato a llama.cpp: %s", why(e))


async def ask_agent(messages, user=None, device=None):
    """Testo dell'agente, a pezzi man mano che arriva (streaming SSE) o tutto insieme. Chiuso prima della fine (stop),
    chiude la connessione: è così che llama.cpp ferma la generazione e il tool in corso."""
    headers = {"Content-Type": "application/json"}
    if c.LLM_API_KEY:
        headers["Authorization"] = f"Bearer {c.LLM_API_KEY}"
    if device and c.LLM_CHAT_HEADER.lower() != "off":
        headers[c.LLM_CHAT_HEADER] = chat_id(device)
    body = {"model": c.LLM_MODEL, "messages": messages, "stream": c.LLM_STREAM, **c.LLM_EXTRA}
    if user:
        body["user"] = user                                      # quale Echo ha chiesto (campo standard OpenAI)
    try:
        async with contextlib.aclosing(_ask(headers, body)) as pieces:
            async for piece in pieces:
                yield piece
    except (asyncio.CancelledError, GeneratorExit):
        if c.LLM_CHAT_HEADER.lower() == "x-conversation-id" and c.LLM_CHAT_HEADER in headers:
            t = asyncio.get_running_loop().create_task(_stop_stream(headers))
            _bg.add(t)
            t.add_done_callback(_bg.discard)
        raise


def _agent_says(body):
    """Il messaggio dentro la risposta d'errore: {"error": {"message": ...}}, {"error": "..."} o testo."""
    try:
        e = json.loads(body)
        e = e.get("error") or e.get("detail") or e
        body = e.get("message") if isinstance(e, dict) and e.get("message") else e
    except (ValueError, AttributeError):
        pass
    return re.sub(r"\s+", " ", str(body)).strip()[:300] or "risposta vuota"


def _check_agent(r):
    if r.status_code >= 400:
        raise (_Starting if r.status_code == 503 else AgentError)(f"HTTP {r.status_code}: {_agent_says(r.text)}")


class _Starting(AgentError):
    """llama.cpp si sta avviando: HTTP 503 finché carica il modello."""


async def _ask(headers, body):
    """Le risposte dell'agente. Se non accetta la connessione o sta caricando il modello riprova per RETRY_S: capita quando si riavvia.
    Solo in quei casi, in cui di sicuro non ha ancora cominciato a fare niente."""
    until, wait = time.monotonic() + RETRY_S, 0.3
    while True:
        try:
            async with contextlib.aclosing(_ask_once(headers, body)) as pieces:
                async for piece in pieces:
                    yield piece
            return
        except (httpx.ConnectError, _Starting) as e:
            if time.monotonic() + wait > until:
                raise
            if wait == 0.3:
                log.info("l'agente non è pronto (%s), riprovo per %d s", why(e), RETRY_S)
        await asyncio.sleep(wait)
        wait = min(wait * 2, 1)


async def _ask_once(headers, body):
    async with httpx.AsyncClient(timeout=httpx.Timeout(c.LLM_TIMEOUT, connect=10)) as http:
        if not c.LLM_STREAM:
            r = await http.post(c.LLM_URL, headers=headers, json=body)
            _check_agent(r)
            try:
                answer = r.json()
                text = answer["choices"][0]["message"].get("content") or ""
            except (ValueError, KeyError, IndexError, TypeError, AttributeError):
                raise AgentError(_agent_says(r.text)) from None
            yield text
            return
        async with http.stream("POST", c.LLM_URL, headers=headers, json=body) as r:
            if r.status_code >= 400:
                await r.aread()
            _check_agent(r)
            async for line in r.aiter_lines():
                if line.startswith("error:"):                    # llama.cpp, a risposta cominciata
                    raise AgentError(_agent_says(line[6:]))
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    return
                try:
                    event = json.loads(data)
                    if isinstance(event, dict) and event.get("error"):
                        raise AgentError(_agent_says(data))
                    delta = event["choices"][0].get("delta") or {}
                except (ValueError, KeyError, IndexError, TypeError, AttributeError):
                    continue
                if delta.get("content"):                         # reasoning_content (modelli "thinking") ignorato
                    yield delta["content"]


def _cut(buf, first):
    """Dove finisce la prossima frase da dire, 0 se ancora non si sa. Un punto senza niente dopo può essere quello di "19.5", "21:30" o
    "1.200": si aspetta la lettera che segue."""
    at = next((m.end() for m in SENTENCE_END.finditer(buf) if len(buf[:m.end()].strip()) >= SHORT), 0)
    if not at and first and len(buf) >= LONG:
        at = next((m.end() for m in CLAUSE_END.finditer(buf) if m.end() >= CLAUSE), 0)
    return at


def _line(text):
    """Un elenco su più righe: a voce una virgola al posto dell'a capo."""
    return clean_for_speech(re.sub(r"(\w)[ \t]*\n\s*(?:[-*•][ \t]+)?(?=\w)", r"\1, ", re.sub(r"\A\s*[-*•][ \t]+", "", text)))


async def _pump(pieces, queue):
    try:
        async with contextlib.aclosing(pieces):
            async for piece in pieces:
                queue.put_nowait(piece)
        queue.put_nowait(None)
    except Exception as e:                                        # noqa: BLE001 - la rilancia sentences, al suo posto
        queue.put_nowait(e)


async def sentences(pieces):
    """Raggruppa lo stream dell'agente in frasi, così la voce parte prima che l'agente abbia finito."""
    buf, in_think, first, queue = "", False, True, asyncio.Queue()
    pump = asyncio.get_running_loop().create_task(_pump(pieces, queue))
    try:
        while True:
            whole = not in_think and "<think>" not in buf and re.search(r"[.!?;:…][\"'”»)]*\s*$", buf)
            try:
                piece = await asyncio.wait_for(queue.get(), STALL_S if whole else None)
            except asyncio.TimeoutError:                          # l'agente è fermo, per esempio su un tool: la frase che c'è già si dice
                at = len(buf)
            else:
                if isinstance(piece, Exception):
                    if whole and (said := _line(buf)):            # quello che aveva già detto per intero
                        yield said
                    raise piece
                if piece is None:
                    break
                buf += piece
                in_think = in_think or "<think>" in buf
                if in_think:
                    if "</think>" not in buf:
                        continue
                    buf, in_think = buf.split("</think>", 1)[1], False
                at = _cut(buf, first)
            while at:
                said, buf = _line(buf[:at]), buf[at:].lstrip()
                if said:
                    first = False
                    yield said
                at = _cut(buf, first)
    finally:
        pump.cancel()
        await asyncio.gather(pump, return_exceptions=True)        # è così che l'agente viene fermato
    if not in_think and (said := _line(buf)):
        yield said
