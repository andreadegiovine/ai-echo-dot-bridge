"""Qwen3-ASR 1.7B dietro il protocollo Wyoming, con transcribe.cpp (ggml, su CPU):
    python -m echobridge.stt_qwen --uri tcp://127.0.0.1:10300 --data-dir <cartella>
Il modello viene scaricato al primo avvio (2,2 GB). Le parole di STT_VOCABULARY aiutano a scrivere giusti i nomi.

Con solo rumore Qwen inventa una parola ("sì.", "ciao") oppure, se ha un vocabolario, lo recita tutto. Per questo il
vocabolario non è mai vuoto: una risposta fatta solo di quello vuol dire che non c'era voce, e diventa ""."""
import argparse
import asyncio
import functools
import hashlib
import logging
import os
import re
import shutil
import time
import urllib.request

import numpy as np
import transcribe_cpp
from wyoming.asr import Transcribe, Transcript
from wyoming.audio import AudioChunk, AudioChunkConverter, AudioStart, AudioStop
from wyoming.error import Error
from wyoming.event import Event
from wyoming.info import AsrModel, AsrProgram, Attribution, Describe, Info
from wyoming.server import AsyncEventHandler, AsyncServer

from . import watchdog

log = logging.getLogger("stt")
MODEL = "Qwen3-ASR-1.7B-Q8_0.gguf"                               # versione fissata, con controllo sha256
URL = "https://huggingface.co/handy-computer/Qwen3-ASR-1.7B-gguf/resolve/0e0a596e3959c3f3f2ab7d443a5b6f0f4a4bba6f/" + MODEL
SHA = "9a0d81792dfea2d5f278b8a63deb3ea6e02139ce42c2301f32ea19c4f77526b7"
BASE = ["tapparella", "Zecchino d'Oro", "asciugatrice"]           # sempre presenti: servono a riconoscere il rumore
MAX_S = 60


def words(text: str) -> list[str]:
    return re.findall(r"\w+", text.lower())


def vocabulary(text: str) -> list[str]:
    """"Verona, Coldplay" -> lista, con le parole di base e senza doppioni."""
    out = []
    for t in [*text.split(","), *BASE]:
        t = t.strip()
        if t and words(t) not in [words(o) for o in out]:
            out.append(t)
    return out


def recited(text: str, vocab: list[str]) -> bool:
    """True se il testo è fatto solo di voci del vocabolario, almeno due diverse."""
    left, seen = " ".join(words(text)), set()
    for t in sorted((" ".join(words(v)) for v in vocab), key=len, reverse=True):
        new = re.sub(rf"\b{re.escape(t)}\b", " ", left)
        if new != left:
            seen.add(t)
            left = new
    return len(seen) >= 2 and not left.strip()


def ensure(data_dir: str) -> str:
    path = os.path.join(data_dir, MODEL)
    if not os.path.exists(path):
        os.makedirs(data_dir, exist_ok=True)
        log.info("scarico %s (2,2 GB)", MODEL)
        tmp = path + ".parziale"
        try:
            with urllib.request.urlopen(URL, timeout=60) as r, open(tmp, "wb") as f:
                shutil.copyfileobj(r, f, 1 << 20)
            with open(tmp, "rb") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() != SHA:
                    raise RuntimeError(f"{MODEL}: scaricato male (sha256 diverso)")
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
    return path


class Recognizer:
    def __init__(self, path, threads, language, vocab):
        self.model = transcribe_cpp.Model(path, backend="cpu")
        self.session = self.model.session(n_threads=threads)
        self.language, self.vocab = language, vocab
        self.lock = asyncio.Lock()                               # una frase alla volta: usa già tutti i core

    def _run(self, pcm: bytes) -> str:
        x = np.frombuffer(pcm[:MAX_S * 32000], "<i2").astype(np.float32) / 32768
        if len(x) < 1600:                                        # meno di 0,1 s
            return ""
        text = self.session.run(x, language=self.language, vocabulary=self.vocab).text.strip()
        if recited(text, self.vocab):
            log.info("solo rumore")
            return ""
        return text

    async def transcribe(self, pcm: bytes) -> str:
        async with self.lock:
            with watchdog.working():
                return await asyncio.to_thread(self._run, pcm)


class Handler(AsyncEventHandler):
    def __init__(self, rec, *a, **k):
        super().__init__(*a, **k)
        self.rec, self.pcm = rec, bytearray()
        self.conv = AudioChunkConverter(rate=16000, width=2, channels=1)

    async def handle_event(self, ev: Event) -> bool:
        if Describe.is_type(ev.type):
            by = Attribution(name="Qwen", url="https://huggingface.co/Qwen/Qwen3-ASR-1.7B")
            m = AsrModel(name=MODEL, attribution=by, installed=True, description="Qwen3-ASR 1.7B", version=None, languages=[self.rec.language])
            await self.write_event(Info(asr=[AsrProgram(name="echo-bridge-stt", attribution=by, installed=True,
                                                        description="Qwen3-ASR", version=None, models=[m])]).event())
        elif Transcribe.is_type(ev.type) or AudioStart.is_type(ev.type):
            self.pcm.clear()
        elif AudioChunk.is_type(ev.type):
            self.pcm += self.conv.convert(AudioChunk.from_event(ev)).audio
        elif AudioStop.is_type(ev.type):
            t = time.monotonic()
            try:
                text = await self.rec.transcribe(bytes(self.pcm))
            except Exception as e:                               # noqa: BLE001
                log.exception("trascrizione non riuscita")
                await self.write_event(Error(text=str(e)).event())
                return False
            log.info("%.1f s di audio in %.1f s: %s", len(self.pcm) / 32000, time.monotonic() - t, text)
            await self.write_event(Transcript(text=text, language=self.rec.language).event())
            return False
        return True


async def main():
    p = argparse.ArgumentParser()
    p.add_argument("--uri", default="tcp://127.0.0.1:10300")
    p.add_argument("--data-dir", required=True)
    p.add_argument("--language", default="it")
    p.add_argument("--cpu-threads", type=int, default=4)
    a = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    transcribe_cpp.set_log_callback(None)
    vocab = vocabulary(os.environ.get("STT_VOCABULARY", ""))
    rec = Recognizer(ensure(a.data_dir), a.cpu_threads, a.language, vocab)
    await rec.transcribe(bytes(32000))                           # la prima frase vera parte subito
    log.info("Qwen3-ASR pronto su %s, vocabolario: %s", a.uri, ", ".join(vocab))
    watchdog.start()
    await AsyncServer.from_uri(a.uri).run(functools.partial(Handler, rec))


if __name__ == "__main__":
    asyncio.run(main())
