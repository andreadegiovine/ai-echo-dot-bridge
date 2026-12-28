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


async def early():
    """Trascrizione anticipata: una pausa a metà frase la butta, e alla fine il testo c'è già, dello stesso audio."""
    calls = []

    async def hear(pcm):
        calls.append([pcm, "in corso"])
        me = calls[-1]
        try:
            await asyncio.sleep(0.2)
        except asyncio.CancelledError:
            me[1] = "interrotta"
            raise
        me[1] = "finita"
        return "ciao", "ciao"
    real, speech.hear, c.STT_EARLY = speech.hear, hear, True
    cut = int(1.2 * 16000)
    y = np.concatenate([hum[:16000], x[:cut] + np.resize(hum, cut), hum[:8000], x[cut:] + np.resize(hum, len(x) - cut), hum[:32000]])
    y, lis = y.astype("<i2").tobytes(), speech.Listener()

    async def mic():                                             # un po' più veloce del vero
        for i in range(0, len(y), 1024):
            lis.feed(y[i:i + 1024])
            await asyncio.sleep(0.016)
    feeding = asyncio.create_task(mic())
    pcm, _ = await lis.result()
    before = asyncio.get_running_loop().time()
    text = await lis.hear(pcm)
    waited = asyncio.get_running_loop().time() - before
    feeding.cancel()
    lis.close()
    speech.hear, c.STT_EARLY = real, False
    states = [s for _, s in calls]
    ok = states == ["interrotta"] * (len(states) - 1) + ["finita"] and len(states) >= 2 and calls[-1][0] == pcm and text[0] == "ciao" and waited < 0.1
    print("ok  " if ok else "FAIL", f"anticipata: {states}, attesa dopo la chiusura {waited:.2f} s")
    return not ok


async def by_text():
    """Il silenzio che chiude la frase dipende da cosa hai detto. Tempi veri, trascrizione di 0,15 s."""
    bad, real, c.STT_EARLY = 0, speech.hear, True
    y = np.concatenate([hum[:8000], x + np.resize(hum, len(x)), hum[:48000]]).astype("<i2").tobytes()
    end = 0.5 + (len(x) - np.argmax(np.abs(x[::-1]) > 500)) / 16000

    async def one(text):
        async def hear(pcm):
            await asyncio.sleep(0.15)
            return text, str(text)
        lis, sent = speech.Listener(), 0

        async def mic():
            nonlocal sent
            for sent in range(0, len(y), 1024):
                lis.feed(y[sent:sent + 1024])
                await asyncio.sleep(0.03)
        feeding, _ = asyncio.create_task(mic()), speech.__dict__.update(hear=hear)
        try:
            pcm, _ = await lis.result()
            return sent / 32000 - end, (await lis.hear(pcm))[0]
        finally:
            feeding.cancel()
            lis.close()
    cases = ((speech.Heard("Che ore sono?", 1, True), 0.4), (speech.Heard("Che tempo fa?"), 0.8), (speech.Heard("Metti un timer di."), 1.5))
    for (text, want), (got, heard) in zip(cases, [await one(t) for t, _ in cases]):
        ok = abs(got - want) < 0.25 and heard == text
        bad += not ok
        print("ok  " if ok else "FAIL", f"{text!r}: chiuso dopo {got:.1f} s, atteso {want}")
    speech.hear, c.STT_EARLY = real, False
    return bad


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
    fade = np.ones(len(x))                                       # calando di voce: l'ultimo mezzo secondo 11 dB più piano
    end = len(x) - np.argmax(np.abs(x[::-1]) > 500)
    fade[end - 8000:] = 10 ** (-11 / 20)
    got, late, _ = await listen(x * fade, 0)
    ok = got > (await listen(x, 0))[0] - 0.2
    bad += not ok
    print("ok  " if ok else "FAIL", f"voce che cala a fine frase: {got:.1f} s su {len(x) / 16000:.1f}")
    return bad + await early() + await by_text()

sys.exit(bool(asyncio.run(main())))
