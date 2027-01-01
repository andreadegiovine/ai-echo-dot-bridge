"""wyoming_faster_whisper con Whisper accelerato per richieste brevi.

Whisper aggiunge silenzio a ogni frase fino a 30 secondi e li elabora tutti: su CPU è quasi tutto il tempo. Qui la
finestra è STT_WINDOW secondi (o la durata della frase, se è più lunga). L'effetto collaterale è che ogni tanto scrive
la stessa frase due volte di seguito: once() toglie la copia.
Uso: come `python -m wyoming_faster_whisper`, con gli stessi parametri. STT_WINDOW=0 torna alla finestra normale."""
import asyncio
import os
import re
import threading
import wave

import faster_whisper.transcribe as fw
from wyoming.server import AsyncTcpServer
from wyoming_faster_whisper import __main__ as server
from wyoming_faster_whisper.faster_whisper_handler import FasterWhisperTranscriber
from wyoming_faster_whisper.languages import whisper_language

from . import watchdog

WINDOW = int(float(os.environ.get("STT_WINDOW") or 10) * 100)    # in blocchi da 10 ms, come le feature di Whisper
FULL = 3000
_local = threading.local()                                       # una trascrizione per thread
_pad = fw.pad_or_trim


def window(blocks: int) -> int:
    """Finestra per una frase di questa durata: con 3 s di margine se supera quella breve. Pari, come vuole Whisper."""
    n = min(FULL, max(WINDOW, blocks + 300 if blocks > WINDOW - 100 else 0))
    return n + n % 2


def once(text: str) -> str:
    """"Spegni la luce. Spegni la luce." -> "Spegni la luce.", anche se l'ultima copia è tronca."""
    if not re.search(r"\w", text):                                # solo rumore: "... ..."
        return ""
    words = text.split()
    keys = [re.sub(r"\W", "", w).lower() for w in words]
    for n in range(2, len(words) // 2 + 1):
        if all(keys[i] == keys[i % n] for i in range(len(words) - 1)) and keys[(len(words) - 1) % n].startswith(keys[-1]):
            return " ".join(words[:n])
    return text


def pad(array, length=FULL, **kw):
    return _pad(array, getattr(_local, "window", None) or length, **kw)


def transcribe(self, wav_path, language, beam_size=5, initial_prompt=None):
    with wave.open(str(wav_path)) as w:
        seconds = w.getnframes() / w.getframerate()
    n = window(int(seconds * 100))
    if n >= FULL or self.vad_filter:
        return _transcribe(self, wav_path, language, beam_size, initial_prompt)
    _local.window = n
    try:
        segments, _ = self.model.transcribe(
            str(wav_path), language=whisper_language(language), beam_size=beam_size, initial_prompt=initial_prompt,
            task=self.task or "transcribe", temperature=0, without_timestamps=True, max_new_tokens=40 + int(seconds * 8))
        return once(" ".join(s.text.strip() for s in segments))
    finally:
        _local.window = None


_transcribe = FasterWhisperTranscriber.transcribe
_run = AsyncTcpServer.run


async def run(self, *a, **k):                                     # a modello caricato
    watchdog.start()
    await _run(self, *a, **k)

if __name__ == "__main__":
    AsyncTcpServer.run = run
    if WINDOW > 0:
        fw.pad_or_trim = pad
        FasterWhisperTranscriber.transcribe = transcribe
    try:
        asyncio.run(server.main())
    except KeyboardInterrupt:
        pass
