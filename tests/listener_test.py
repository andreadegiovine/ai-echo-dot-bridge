"""Fine della frase: il ronzio della stanza e una voce lontana non devono allungare la richiesta.
    python tests/listener_test.py voce.wav"""
import asyncio
import os
import sys
import wave

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from echobridge import config as c, speech  # noqa: E402

with wave.open(sys.argv[1], "rb") as w:
    rate, x = w.getframerate(), np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.float32)
n = int(len(x) * 16000 / rate)
x = np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x)
x *= 8000 / np.abs(x).max()
rng, t = np.random.default_rng(0), np.arange(16000 * 6) / 16000
hum = 250 * np.sin(2 * np.pi * 100 * t) + 200 * np.sin(2 * np.pi * 150 * t) + 150 * rng.normal(size=len(t))


async def listen(voice, tail):
    """(secondi restituiti, secondi ascoltati dopo la fine della voce)"""
    y = np.concatenate([hum[:16000], voice + np.resize(hum, len(voice)), hum + tail]).astype("<i2").tobytes()
    lis = speech.Listener()
    for i in range(0, len(y), 1024):
        lis.feed(y[i:i + 1024])
    lis.end()
    pcm, _ = await lis.result()
    left = sum(len(q) for q in lis.q._queue if isinstance(q, bytes))
    return len(pcm or b"") / 32000, (len(y) - left) / 32000 - 1 - len(voice) / 16000, lis.ended


async def main():
    noise = rng.normal(size=len(x))                              # fruscio con il ritmo della voce, senza tono: un sussurro
    whisper = noise * np.convolve(np.abs(x), np.ones(400) / 400, "same") * 1.5
    far = np.resize(x, len(hum)) * 10 ** (-16 / 20)
    bad = 0
    for name, voice, tail, want in (("ronzio", x, 0, True), ("voce lontana", x, far, True), ("sussurro", whisper, 0, True), ("nessuno", x * 0, 0, False)):
        got, late, ended = await listen(voice, tail)
        ok = (abs(got - len(x) / 16000) < 0.7 and late < c.SILENCE_MS / 1000 + 0.3 and not ended) if want else got == 0
        bad += not ok
        print("ok  " if ok else "FAIL", f"{name}: {got:.1f} s su {len(voice) / 16000:.1f}, chiuso {late:.1f} s dopo")
    return bad

sys.exit(bool(asyncio.run(main())))
