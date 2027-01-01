"""Voci italiane alternative (Piper "serena", ZONOS3 "ginevra", "giulia" dell'Alexa originale, oppure sherpa-onnx) dietro lo stesso protocollo Wyoming:
    python -m echobridge.tts_server --voice kokoro-sara --uri tcp://127.0.0.1:10200 --data-dir <cartella>
Il modello viene scaricato al primo avvio (serena da Hugging Face, giulia da Amazon, le altre da GitHub). La voce chiesta dal client è ignorata: vale --voice."""
import argparse
import asyncio
import contextlib
import functools
import hashlib
import json
import logging
import os
import re
import shutil
import tarfile
import tempfile
import time
import urllib.request

import numpy as np
import sherpa_onnx as so
from num2words import num2words
from piper_tts import PiperVoice, SynthesisConfig
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.error import Error
from wyoming.event import Event
from wyoming.info import Attribution, Describe, Info, TtsProgram, TtsVoice
from wyoming.server import AsyncEventHandler, AsyncServer
from wyoming.tts import Synthesize

from . import ginevra, giulia, watchdog

log = logging.getLogger("tts")
URL = "https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/{}.tar.bz2"
KOKORO, SUPERTONIC, DII = "kokoro-multi-lang-v1_0", "sherpa-onnx-supertonic-3-tts-int8-2026-05-11", "vits-piper-it_IT-dii-high"
# Serena: voce Piper di Marco Baccarani, CC BY 4.0. Versione fissata, con controllo sha256.
SERENA = "it_IT-serena-high"
SERENA_URL = "https://huggingface.co/committa/it_IT-serena-high/resolve/d1884110c2ac2ffaf87aa7637405fce1d08497a3/"
SERENA_SHA = {"it_IT-serena-high.onnx": "7462fbdf03727fb4c0c161286ad538fe6436b7e4b1c3059ef52930032475955f",
              "it_IT-serena-high.onnx.json": "60597bac737a20766591fe24d1315df9a3811dc3509e69bc394cdee19eccbae7"}
# nome: (modello, voce nel modello, velocità di base)
VOICES = {"serena": (SERENA, 0, 1.0), "kokoro-sara": (KOKORO, 35, 1.0), "dii": (DII, 0, 1.0),
          **{f"supertonic-f{i + 1}": (SUPERTONIC, i, 1.15) for i in range(5)}}

MONTHS = "gennaio|febbraio|marzo|aprile|maggio|giugno|luglio|agosto|settembre|ottobre|novembre|dicembre"


def _int(n):
    return num2words(int(n), lang="it")


def _decimal(m):
    whole, dec = m.group(1), m.group(2)
    zeros = len(dec) - len(dec.lstrip("0"))
    return f"{_int(whole)} virgola " + " ".join(["zero"] * zeros + ([_int(dec)] if dec.strip("0") else []))


def _time(m):
    h, mi = int(m.group(1)), int(m.group(2))
    return _int(h) + (f" e {_int(mi)}" if mi else "")


def spoken(text: str) -> str:
    """Numeri, ore e simboli in parole: non tutti i modelli leggono bene "19,5°C" o "7:30"."""
    text = re.sub(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", _time, text)
    text = re.sub(r"\b((?:alle|dalle|le|ore)\s+)([01]?\d|2[0-3])\.([0-5]\d)\b(?![.,]?\d)",
                  lambda m: m.group(1) + _time(re.match(r"(\d+):(\d+)", f"{m.group(2)}:{m.group(3)}")), text, flags=re.I)
    text = re.sub(r"(?<![\w,.])[-−](?=\d)", "meno ", text)
    text = re.sub(r"(?<=\d)\s*km/h\b", " chilometri orari", text)
    text = re.sub(rf"\b1°?\s+(?={MONTHS})", "primo ", text, flags=re.I)
    text = re.sub(r"(?<=\d)\s*°(?:\s*C\b)?", " gradi", text)
    text = re.sub(r"(?<=\d)\s*%", " per cento", text)
    text = re.sub(r"€\s*(\d+(?:[.,]\d+)*)", r"\1 euro", text)
    text = re.sub(r"(?<=\d)\s*€", " euro", text)
    text = re.sub(r"(?<=\d)\s*kWh\b", " chilowattora", text)
    text = re.sub(r"(?<=\d)\s*W\b", " watt", text)
    text = re.sub(r"(?<![\d.])\d{1,3}(?:\.\d{3})+(?![\d.])", lambda m: m.group(0).replace(".", ""), text)
    text = re.sub(r"(?<![\d.,])(\d{1,12})[,.](\d{1,4})(?![\d]|[.,]\d)", _decimal, text)
    text = re.sub(r"(?<![\w])\d{1,12}(?!\w)", lambda m: _int(m.group(0)), text)
    text = re.sub(r"(?<!e )\buno gradi\b", "un grado", text)
    return re.sub(r"\buno (?=(?:grado|euro|watt|minuto|secondo)\b)", "un ", text)


def ensure(model: str, data_dir: str) -> str:
    path = os.path.join(data_dir, model)
    if not os.path.isdir(path):
        os.makedirs(data_dir, exist_ok=True)
        log.info("scarico %s", model)
        tmp = tempfile.mkdtemp(prefix=".parziale-", dir=data_dir)      # spostato solo se completo
        try:
            if model == SERENA:
                os.mkdir(os.path.join(tmp, model))
                for name, sha in SERENA_SHA.items():
                    file = os.path.join(tmp, model, name)
                    with urllib.request.urlopen(SERENA_URL + name) as r, open(file, "wb") as f:
                        shutil.copyfileobj(r, f)
                    with open(file, "rb") as f:
                        if hashlib.file_digest(f, "sha256").hexdigest() != sha:
                            raise RuntimeError(f"{name}: scaricato male (sha256 diverso)")
            else:
                with urllib.request.urlopen(URL.format(model)) as r, tarfile.open(fileobj=r, mode="r|bz2") as tar:
                    tar.extractall(tmp, filter="data")
            os.rename(os.path.join(tmp, model), path)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    return path + "/"


def load(voice: str, data_dir: str, threads: int):
    model, sid, speed = VOICES[voice]
    d = ensure(model, data_dir)
    if model == SERENA:
        return PiperVoice.load(d + SERENA + ".onnx"), sid, speed
    if model == KOKORO:
        kw = {"kokoro": so.OfflineTtsKokoroModelConfig(model=d + "model.onnx", voices=d + "voices.bin", tokens=d + "tokens.txt",
                                                       data_dir=d + "espeak-ng-data", lang="it")}
    elif model == SUPERTONIC:
        kw = {"supertonic": so.OfflineTtsSupertonicModelConfig(
            duration_predictor=d + "duration_predictor.int8.onnx", text_encoder=d + "text_encoder.int8.onnx",
            vector_estimator=d + "vector_estimator.int8.onnx", vocoder=d + "vocoder.int8.onnx", tts_json=d + "tts.json",
            unicode_indexer=d + "unicode_indexer.bin", voice_style=d + "voice.bin")}
    else:
        kw = {"vits": so.OfflineTtsVitsModelConfig(model=d + "it_IT-dii-high.onnx", tokens=d + "tokens.txt", data_dir=d + "espeak-ng-data")}
    return so.OfflineTts(so.OfflineTtsConfig(model=so.OfflineTtsModelConfig(num_threads=threads, **kw))), sid, speed


class Synth:
    def __init__(self, voice, data_dir, threads, speed):
        self.voice = voice
        self.tts, self.sid, base = load(voice, data_dir, threads)
        self.speed = base * speed
        self.lock = asyncio.Lock()                               # una frase alla volta: usa già tutti i core

    def _say(self, text):
        if isinstance(self.tts, PiperVoice):                     # noise dell'autore: gli altri valori mangiano i fonemi
            chunks = list(self.tts.synthesize(spoken(text), SynthesisConfig(length_scale=1 / self.speed, noise_scale=0.6, noise_w_scale=0.4)))
            return b"".join(ch.audio_int16_bytes for ch in chunks), self.tts.config.sample_rate
        g = so.GenerationConfig()
        g.sid, g.speed, g.num_steps = self.sid, self.speed, 8
        if VOICES[self.voice][0] == SUPERTONIC:
            g.extra = {"lang": "it"}
        a = self.tts.generate(spoken(text), g)
        return (np.clip(np.array(a.samples, dtype=np.float32), -1, 1) * 32767).astype("<i2").tobytes(), a.sample_rate

    async def stream(self, text):
        """(frequenza, pcm a 16 bit) a pezzi: qui uno solo."""
        async with self.lock:
            with watchdog.working():
                pcm, rate = await asyncio.to_thread(self._say, text)
        yield rate, pcm


def double(pcm: bytes) -> bytes:
    """Da 22050 a 44100 Hz: a risposta cominciata l'Echo non può cambiare formato."""
    x = np.frombuffer(pcm, "<i2").astype(np.float32)
    if not len(x):
        return pcm
    y = np.fft.irfft(np.pad(np.fft.rfft(x), (0, len(x) + 1 - (len(x) // 2 + 1))), 2 * len(x)) * 2
    return np.clip(y, -32768, 32767).astype("<i2").tobytes()


class Phrases:
    """Le frasi brevi già dette, su disco: "Fatto." o "Ho acceso la luce del salotto." la seconda volta partono subito."""
    CHARS, FILES = 80, 300                                       # circa 60 MB: poi toglie quelle non usate da più tempo

    def __init__(self, folder, key):
        self.folder, self.key = folder, key

    def _path(self, text):
        return os.path.join(self.folder, hashlib.sha256(f"{self.key}|{text}".encode()).hexdigest()[:24] + ".pcm")

    def get(self, text):
        path = self._path(text)
        with contextlib.suppress(OSError), open(path, "rb") as f:
            os.utime(path)
            return f.read()

    def put(self, text, pcm):
        if len(text) > self.CHARS:
            return
        try:
            os.makedirs(self.folder, mode=0o700, exist_ok=True)
            path = self._path(text)
            with open(path + ".tmp", "wb") as f:
                f.write(pcm)
            os.replace(path + ".tmp", path)
            files = sorted(os.scandir(self.folder), key=lambda f: f.stat().st_mtime)
            for f in files[:-self.FILES]:
                os.remove(f.path)
        except OSError as e:
            log.warning("frase non conservata: %s", e)


class Live:
    """Una voce con un motore a parte, che parla mentre genera; Serena quando non risponde: l'Echo non deve restare muto."""
    phrases = None                                               # Phrases, se conviene conservare le frasi brevi
    IDLE_S, REST_S = 20, 1                                       # preparando le frasi: solo se nessuno parla da un po', e con una pausa fra l'una e l'altra

    def __init__(self, voice, rate, engine, data_dir, threads, speed):
        self.voice, self.rate, self.engine = voice, rate, engine
        self.spare = functools.partial(Synth, "serena", data_dir, threads, speed)
        self.serena, self.lock = None, asyncio.Lock()
        self.asked, self.preparing = time.monotonic(), None      # l'ultima richiesta; la frase che si sta preparando

    async def start(self):
        try:
            await self.engine.start()
        except Exception as e:                                   # noqa: BLE001
            log.error("%s non disponibile, uso serena: %s", self.voice, e)

    async def stream(self, text):
        words = spoken(text)
        if have := self.phrases and self.phrases.get(words):
            yield self.rate, have
            return
        self.asked = time.monotonic()
        if self.preparing:                                       # prima chi aspetta
            self.preparing.cancel()
        async with self.lock:                                    # una frase alla volta: usa già tutti i core
            begun, whole = False, []
            try:
                async with contextlib.aclosing(self.engine.stream(words)) as parts:
                    async for pcm in parts:
                        begun = True
                        whole.append(pcm)
                        yield self.rate, pcm
                if self.phrases:
                    self.phrases.put(words, b"".join(whole))     # solo quelle finite: non dopo "stop" o un errore
                return
            except RuntimeError as e:
                log.error("%s: %s%s", self.voice, e, "" if begun else "; questa frase la dice serena")
                if begun:                                        # non la ripete da capo
                    return
            self.serena = self.serena or await asyncio.to_thread(self.spare)
            async for rate, pcm in self.serena.stream(text):
                yield (self.rate, double(pcm)) if self.rate == 2 * rate else (rate, pcm)


    async def prepare(self, texts):
        """Dice in anticipo, a vuoto, le frasi che si useranno di sicuro: la prima volta partono già come la seconda."""
        made = 0
        for words in dict.fromkeys(map(spoken, texts)):
            while self.phrases.get(words) is None:
                await asyncio.sleep(self.REST_S)
                if self.lock.locked() or time.monotonic() - self.asked < self.IDLE_S:
                    continue
                self.preparing = asyncio.get_running_loop().create_task(self._store(words))
                done = (await asyncio.gather(self.preparing, return_exceptions=True))[0]
                self.preparing = None
                if isinstance(done, RuntimeError):               # il motore non va: ci riprova più tardi
                    self.asked = time.monotonic()
                elif isinstance(done, Exception):
                    raise done
                elif not isinstance(done, BaseException):
                    made += 1
                    if self.phrases.get(words) is None:          # disco pieno: inutile insistere
                        return
        if made:
            log.info("%s: %d frasi pronte in anticipo", self.voice, made)

    async def _store(self, words):
        async with self.lock, contextlib.aclosing(self.engine.stream(words)) as parts:
            self.phrases.put(words, b"".join([pcm async for pcm in parts]))


class Ginevra(Live):
    def __init__(self, data_dir, threads, speed, style):
        super().__init__("ginevra", ginevra.RATE, ginevra.Ginevra(data_dir, threads, speed, style), data_dir, threads, speed)
        self.phrases = Phrases(os.path.join(data_dir, "ginevra-frasi"),
                               json.dumps([ginevra.ENGINE, ginevra.SEED, ginevra.SHORT_SEED, self.engine.controls]))


class Giulia(Live):
    def __init__(self, data_dir, threads, speed):
        super().__init__("giulia", giulia.RATE, giulia.Giulia(data_dir, speed), data_dir, threads, speed)


class Handler(AsyncEventHandler):
    def __init__(self, synth, *a, **k):
        super().__init__(*a, **k)
        self.synth = synth

    async def handle_event(self, ev: Event) -> bool:
        if Describe.is_type(ev.type):
            by = Attribution(name="echo-bridge", url="https://github.com/andreadegiovine/ai-echo-dot-bridge")
            v = TtsVoice(name=self.synth.voice, attribution=by, installed=True, description=self.synth.voice, version=None, languages=["it"])
            await self.write_event(Info(tts=[TtsProgram(name="echo-bridge-tts", attribution=by, installed=True,
                                                        description="Voci italiane", version=None, voices=[v])]).event())
        elif Synthesize.is_type(ev.type):
            text = Synthesize.from_event(ev).text
            started = False
            try:
                if re.search(r"\w", text):
                    async with contextlib.aclosing(self.synth.stream(text)) as parts:
                        async for rate, pcm in parts:
                            if not started:
                                started = True
                                await self.write_event(AudioStart(rate=rate, width=2, channels=1).event())
                            for i in range(0, len(pcm), 8192):
                                await self.write_event(AudioChunk(rate=rate, width=2, channels=1, audio=pcm[i:i + 8192]).event())
            except ConnectionError:                              # il bridge non la vuole più ("Alexa, stop"): si smette di generarla
                return False
            except Exception as e:                               # noqa: BLE001
                log.exception("sintesi non riuscita")
                await self.write_event(Error(text=str(e)).event())
                return True
            if not started:
                await self.write_event(AudioStart(rate=24000, width=2, channels=1).event())
            await self.write_event(AudioStop().event())
        return True


async def main():
    p = argparse.ArgumentParser()
    p.add_argument("--voice", choices=sorted([*VOICES, "ginevra", "giulia"]), required=True)
    p.add_argument("--uri", default="tcp://127.0.0.1:10200")
    p.add_argument("--data-dir", required=True)
    p.add_argument("--threads", type=int, default=4)
    p.add_argument("--speed", type=float, default=1.0)
    a = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if a.voice in ("ginevra", "giulia"):
        synth = (Giulia(a.data_dir, a.threads, a.speed) if a.voice == "giulia" else
                 Ginevra(a.data_dir, a.threads, a.speed, os.environ.get("TTS_STYLE") or ginevra.STYLE))
        await synth.start()
    else:
        synth = Synth(a.voice, a.data_dir, a.threads, a.speed)
    async for _ in synth.stream("Pronto."):                      # la prima frase vera parte subito
        pass
    log.info("voce %s pronta su %s", a.voice, a.uri)
    watchdog.start()
    if a.voice == "ginevra":
        from .quick import replies                                # solo qui: porta con sé mezzo bridge
        preparing = asyncio.create_task(synth.prepare(replies()))      # noqa: F841 - senza un nome si perderebbe
    await AsyncServer.from_uri(a.uri).run(functools.partial(Handler, synth))


if __name__ == "__main__":
    asyncio.run(main())
