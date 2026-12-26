"""Servizi vocali e agente: STT (Wyoming), TTS (Wyoming), agente OpenAI-compatibile, fine frase, sussurro."""
import asyncio
import collections
import contextlib
import json
import logging
import os
import re
import time
import wave

# Silero VAD (OpenMP) usa 4 thread per 0,1 ms di lavoro ogni 32 ms, e chi aspetta tiene occupati i core: il motore vocale,
# che trascrive intanto, ci metteva il doppio. Va impostato prima di caricarlo.
os.environ.setdefault("OMP_THREAD_LIMIT", "1")

import httpx
import numpy as np
from num2words import num2words
from pysilero_vad import SileroVoiceActivityDetector
from wyoming.asr import Transcribe, Transcript
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.client import AsyncClient
from wyoming.error import Error
from wyoming.tts import Synthesize, SynthesizeVoice

from . import config as c
from .planner import now_local

log = logging.getLogger("echo-bridge")

RATE, WIDTH, CH = 16000, 2, 1
FRAME, FRAME_S = 512 * WIDTH, 0.032                             # blocco di Silero VAD
PRE_ROLL, POST_ROLL = 4800 * WIDTH, 4000 * WIDTH                 # 0,3 s prima e 0,25 s dopo la voce
PAUSE = -(-POST_ROLL // FRAME)                                   # blocchi di silenzio dopo cui l'audio da trascrivere c'è tutto
SENTENCE_END = re.compile(r"(.+?[.!?;:…])(\s+|$)|(.+?)\n+", re.S)
END_OF_STREAM = object()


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
    """"Alexa" all'inizio, anche come lo scrive a volte il riconoscimento vocale: "Alessa", "Alex"."""
    return re.sub(r"^\W*(?:alexa|alexia|alessa|alessia|alex)\b\W*", "", text, flags=re.I).strip()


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


class Listener:
    """Ascolta il microfono finché hai finito di parlare. feed() con i blocchi audio, end() se l'Echo dice che hai
    finito (fine richiesta sentita sull'Echo), poi await result() -> (pcm o None, quota di parlato con tono) e
    await hear(pcm). Con STT_EARLY la trascrizione comincia già alla prima pausa: se non dici altro l'audio è lo stesso, e
    quando la frase è chiusa il testo è pronto o quasi; se riprendi a parlare viene buttata. close() alla fine."""

    def __init__(self, no_speech_s=None):
        self.no_speech_s = c.NO_SPEECH_S if no_speech_s is None else no_speech_s
        self.voiced_s = 0.0                                      # quanto parlato c'era nell'ultimo result()
        self.ended = False                                       # l'Echo ha chiuso il microfono
        self.vad = SileroVoiceActivityDetector()
        self.threshold = {0: 0.3, 1: 0.4, 3: 0.6}.get(c.VAD_MODE, 0.5)
        self.pending = b""
        self.q = asyncio.Queue()
        self.on_speech = None                                    # callback al primo parlato (STT_VAD_START)
        self.early = None                                        # (audio, task) della trascrizione anticipata

    def feed(self, data: bytes):
        self.q.put_nowait(data)

    def end(self):
        self.q.put_nowait(END_OF_STREAM)

    def close(self):
        if self.early:
            self.early[1].cancel()
            self.early = None

    def _guess(self, pcm):
        self.close()
        task = asyncio.get_running_loop().create_task(hear(pcm))
        task.add_done_callback(lambda t: t.cancelled() or t.exception())     # se fallisce ci riprova hear()
        self.early = (pcm, task)

    async def hear(self, pcm):
        """Come speech.hear(), ma se la trascrizione anticipata era di questo audio aspetta quella."""
        if c.SAVE_AUDIO > 0:
            save_audio(pcm)
        early, self.early = self.early, None
        if early:
            try:
                if early[0] == pcm:
                    return await early[1]
            except (OSError, RuntimeError):
                pass
            finally:
                early[1].cancel()
        return await hear(pcm)

    async def result(self):
        audio = bytearray(self.pending)
        run, speech, silence = 0, False, 0                       # in blocchi da 32 ms
        first = last = 0                                         # dove comincia e finisce la voce, in byte
        maybe = 0                                                # ultimo punto senza niente che somigli a voce (sussurro, inizio)
        speech_frames = tonal_frames = 0
        recent, loud = collections.deque(maxlen=8), 0.0          # potenza degli ultimi 256 ms, e la più alta sentita
        powers = []                                              # di ogni blocco, finché non c'è voce
        self.voiced_s = 0.0
        start, used = time.monotonic(), 0

        def whispered():
            """Blocchi nettamente più forti (12 dB) del silenzio che li segue: un sussurro, che Silero a volte non riconosce."""
            n = round(c.SILENCE_MS / 1000 / FRAME_S)
            if len(powers) < n + 10:
                return []
            a = np.array(powers)
            strong = np.flatnonzero(a[:-n] > 16 * max(a[-n:].mean(), 100.0))
            return strong if len(strong) >= 10 and a[-n:].max() < a[strong].mean() / 8 else []

        def done():
            if not speech:
                return None, 1.0
            # solo la voce, con un po' di margine: meno audio da trascrivere e niente rumore o TV dopo la frase
            pcm = bytes(audio[max(0, first - PRE_ROLL):last + POST_ROLL])
            return pcm, (tonal_frames / speech_frames if speech_frames else 1.0)

        while True:
            left = (self.no_speech_s if not speech else c.MAX_REQUEST_S) - (time.monotonic() - start)
            if left <= 0:
                return done()
            try:
                data = await asyncio.wait_for(self.q.get(), timeout=left)
            except asyncio.TimeoutError:
                continue
            if data is END_OF_STREAM:
                self.ended = True
                return done()
            audio += data
            while len(audio) - used >= FRAME:
                frame = bytes(audio[used:used + FRAME])
                used += FRAME
                self.pending = bytes(audio[used:])
                x = np.frombuffer(frame, "<i2").astype(np.float32)
                recent.append(float(np.mean(x * x)))
                if not speech:
                    powers.append(recent[-1])
                power = sum(recent) / len(recent)
                p = self.vad(frame)
                if p < self.threshold / 3:
                    maybe = used
                # una volta cominciato basta meno; chi è molto più piano di te (TV, altre persone) non conta
                voice = p >= (self.threshold - 0.15 if speech else self.threshold)
                if voice and speech and c.VAD_RANGE_DB > 0 and power < loud * 10 ** (-c.VAD_RANGE_DB / 10):
                    voice = False
                if voice:
                    self.voiced_s += FRAME_S
                    if c.WHISPER_DETECT:
                        speech_frames += 1
                        tonal_frames += is_voiced(frame)
                    run, silence, last, loud = run + 1, 0, used, max(loud, power)
                    self.close()                                 # la frase continua
                    if run >= 4 and not speech:                  # 130 ms di voce: stai parlando
                        speech, start = True, time.monotonic()  # MAX_REQUEST_S vale da quando cominci
                        first = maybe
                        if self.on_speech:
                            self.on_speech()
                else:
                    run = 0
                    silence += 1
                    if speech and silence * FRAME_S * 1000 >= c.SILENCE_MS:
                        return done()
                    if speech and silence == PAUSE and c.STT_EARLY:
                        self._guess(done()[0])
                    if not speech:
                        loud = 0.0
                        strong = whispered()
                        if len(strong):
                            speech, first, last = True, int(strong[0]) * FRAME, int(strong[-1] + 1) * FRAME
                            self.voiced_s = len(strong) * FRAME_S
                            speech_frames = len(strong)
                            tonal_frames = sum(is_voiced(bytes(audio[i * FRAME:(i + 1) * FRAME])) for i in strong)
                            return done()


def chat_id(device: str) -> str:
    """Una conversazione al giorno per Echo: "echo-show-8-5695c4-20261222" (data nel fuso TIMEZONE)."""
    return f"{re.sub(r'[^A-Za-z0-9_.-]+', '-', device).strip('-')}-{now_local():%Y%m%d}"


def clean_transcript(text: str) -> str:
    """Parakeet non ha il simbolo dei gradi e scrive "22<unk>"."""
    text = re.sub(r"(\d)\s*<unk>", r"\1 gradi", text)
    return re.sub(r"\s+", " ", text.replace("<unk>", " ")).strip()


def save_audio(pcm: bytes):
    """Per capire se sbaglia il riconoscimento o se il microfono sente male: le ultime SAVE_AUDIO richieste."""
    d = os.path.join(c.STATE_DIR, "audio")
    try:
        os.makedirs(d, mode=0o700, exist_ok=True)
        with wave.open(os.path.join(d, f"{now_local():%Y%m%d-%H%M%S-%f}.wav"), "wb") as w:
            w.setnchannels(CH)
            w.setsampwidth(WIDTH)
            w.setframerate(RATE)
            w.writeframes(pcm)
        for old in sorted(f for f in os.listdir(d) if f.endswith(".wav"))[:-c.SAVE_AUDIO]:
            os.remove(os.path.join(d, old))
    except OSError as e:
        logging.getLogger("echo-bridge").warning("audio della richiesta non salvato: %s", e)


def same_words(a: str, b: str) -> bool:
    """Uguali a parte maiuscole, punteggiatura, spazi e numeri in cifre o in parole."""
    def key(t):
        t = re.sub(r"\d{1,12}", lambda m: num2words(int(m.group()), lang="it"), t.lower())
        return re.sub(r"[\W_]", "", t)
    return key(a) == key(b)


async def hear(pcm: bytes) -> tuple[str, str]:
    """(cosa hai detto, messaggio per l'agente), senza "Alexa". Con STT2_URI ascoltano due motori insieme: se capiscono
    cose diverse, il messaggio le contiene tutte e due e sceglie l'agente. Se uno dei due non risponde basta l'altro."""
    if not c.STT2_URI:
        text = strip_wake_word(await transcribe(pcm))
        return text, text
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
            log.warning("secondo riconoscimento non disponibile: %s", str(e) or type(e).__name__)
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


async def transcribe(pcm: bytes) -> str:
    return await _transcribe(c.STT_URI, pcm)


async def _transcribe(uri: str, pcm: bytes) -> str:
    async with AsyncClient.from_uri(uri) as stt:
        await stt.write_event(Transcribe(language=c.STT_LANG).event())
        await stt.write_event(AudioStart(rate=RATE, width=WIDTH, channels=CH).event())
        for i in range(0, len(pcm), 3200):
            await stt.write_event(AudioChunk(rate=RATE, width=WIDTH, channels=CH, audio=pcm[i:i + 3200]).event())
        await stt.write_event(AudioStop().event())
        while True:
            ev = await stt.read_event()
            if ev is None:
                raise ConnectionError("STT ha chiuso la connessione")
            if Error.is_type(ev.type):
                raise RuntimeError(f"STT: {Error.from_event(ev).text}")
            if Transcript.is_type(ev.type):
                return clean_transcript(Transcript.from_event(ev).text)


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
    async with AsyncClient.from_uri(c.TTS_URI) as tts:
        await tts.write_event(Synthesize(text=text, voice=SynthesizeVoice(name=c.TTS_VOICE)).event())
        while True:
            ev = await tts.read_event()
            if ev is None or AudioStop.is_type(ev.type):
                return
            if AudioStart.is_type(ev.type):
                s = AudioStart.from_event(ev)
                _tts_format = (s.rate, s.width, s.channels)
                yield ("start", _tts_format)
            elif AudioChunk.is_type(ev.type):
                yield ("chunk", AudioChunk.from_event(ev).audio)
            elif Error.is_type(ev.type):
                raise RuntimeError(f"TTS: {Error.from_event(ev).text}")


_bg = set()


async def _stop_stream(headers):
    """Con X-Conversation-Id llama-server continua a generare anche a connessione chiusa: lo ferma solo questo DELETE."""
    url = c.LLM_URL.rsplit("/chat/completions", 1)[0] + "/stream"
    try:
        async with httpx.AsyncClient(timeout=5) as http:
            await http.delete(url, params={"conv_id": headers[c.LLM_CHAT_HEADER]},
                              headers={k: v for k, v in headers.items() if k == "Authorization"})
    except httpx.HTTPError as e:
        log.warning("stop non arrivato a llama.cpp: %s", e or type(e).__name__)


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


async def _ask(headers, body):
    async with httpx.AsyncClient(timeout=httpx.Timeout(c.LLM_TIMEOUT, connect=10)) as http:
        if not c.LLM_STREAM:
            r = await http.post(c.LLM_URL, headers=headers, json=body)
            r.raise_for_status()
            yield r.json()["choices"][0]["message"].get("content") or ""
            return
        async with http.stream("POST", c.LLM_URL, headers=headers, json=body) as r:
            r.raise_for_status()
            async for line in r.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    return
                try:
                    delta = json.loads(data)["choices"][0].get("delta") or {}
                except (ValueError, KeyError, IndexError):
                    continue
                if delta.get("content"):                         # reasoning_content (modelli "thinking") ignorato
                    yield delta["content"]


async def sentences(pieces):
    """Raggruppa lo stream dell'agente in frasi, così Piper parte prima che l'agente abbia finito."""
    buf, in_think = "", False
    async with contextlib.aclosing(pieces):
        async for piece in pieces:
            buf += piece
            if "<think>" in buf:
                in_think = True
            if in_think:
                if "</think>" not in buf:
                    continue
                buf, in_think = buf.split("</think>", 1)[1], False
            while (m := SENTENCE_END.match(buf)) and len(m.group(0)) >= 12:
                buf = buf[m.end():]
                if s := clean_for_speech(m.group(1) or m.group(3)):
                    yield s
    if not in_think and (s := clean_for_speech(buf)):
        yield s
