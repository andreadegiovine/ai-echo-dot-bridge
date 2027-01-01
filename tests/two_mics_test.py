"""I due microfoni dell'Echo (Transcription input = Both): restano allineati, arrivano tutti e due al motore, e quale frase si sceglie.
    python tests/two_mics_test.py voce.wav"""
import asyncio
import functools
import os
import sys
import tempfile
import wave

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from wyoming.server import AsyncServer  # noqa: E402

from echobridge import config as c, isolate, speech  # noqa: E402
from echobridge.stt_cohere import Bias, Handler, Recognizer  # noqa: E402

bad = 0


def check(ok, name):
    global bad
    bad += not ok
    print("ok  " if ok else "FAIL", name)


# --- la scelta: punteggi finti di ogni frase su ogni microfono
class Fake(Recognizer):
    def __init__(self, *mics):
        super().__init__(self, Bias(["che ore sono", "spegni la luce"], []))
        self.mics, self.heard = mics, 0

    def _hear(self, pcm, job):
        said = self.mics[pcm[0]]                                  # {frase: punteggio}, la prima è la scelta
        self.heard += 1
        found = [(s + self.bias(t, True), s, t, tuple(t)) for t, s in said.items()]
        return found, found[0][1], (pcm[0], None)

    def score(self, mic, start, ids):
        return self.mics[mic].get("".join(ids), -40.0)

    def tree(self, phrases, wake):
        return {}

    def closest(self, *a):
        return "", 0.0


def pick(one, two, usual=()):
    r = Fake(one, two)
    text, sure, _, _ = r.run(b"\0", usual=usual, below=0.82, other=b"\1")
    return text, round(sure, 2), r.heard


L = len("apri la tenda") + 1                                      # un punteggio di -L vale una sicurezza di 0,37
check(pick({"apri la tenda": -0.05 * L}, {"apri la benda": 0}) == ("apri la tenda", 0.95, 1), "il primo è sicuro: il secondo non si ascolta")
text, sure, n = pick({"apri la benda": -.2 * L, "apri la tenda": -.25 * L}, {"apri la tenda": -.02 * L, "apri la benda": -.9 * L})
check((text, n) == ("apri la tenda", 2) and sure == 0.87, f"incerto: vince la frase che va meglio su tutti e due ({text!r} {sure})")
text, sure, n = pick({"apri la benda": -.2 * L}, {"apri la tenda": -.2 * L})
check(n == 2 and sure < 0.82, f"ognuno sente la sua: non è sicuro, chiederà conferma ({sure})")
check(pick({"Spegni la luce.": -.15 * 16}, {})[2] == 1, "frase di casa: basta la sicurezza di sempre")
check(pick({"": 0}, {"spegni la luce": 0})[0] == "spegni la luce", "il primo non sente niente, il secondo una frase di casa: vale")
check(pick({"": 0}, {"questa sera alle nove": 0})[0] == "", "il secondo sente altro (la TV): non hai detto niente")
check(pick({"": 0}, {"apri la tenda": 0}, ["apri la tenda"])[0] == "apri la tenda", "anche una frase che dici spesso è di casa")
check(pick({"apri la tenda": -.3 * L}, {"Grazie.": 0})[0] == "apri la tenda", "il secondo non sente niente: resta quello del primo")
check(pick({"Alexa.": 0}, {"spegni la luce": 0}) == ("Alexa.", 1.0, 1), "solo \"Alexa\", sentito bene: basta")
check(Recognizer(Fake(), Bias([], [])).run(b"\0\0" * 9000, other=b"\1\0" * 9000) == ("", 1.0, False, ""), "silenzio")


# --- l'ascolto: il secondo microfono resta allineato al primo
with wave.open(sys.argv[1], "rb") as w:
    rate, x = w.getframerate(), np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.float32)
x = np.interp(np.arange(0, len(x) - 1, rate / 16000), np.arange(len(x)), x)
x *= 8000 / np.abs(x).max()
minus = lambda b: (-np.frombuffer(b, "<i2")).tobytes()            # noqa: E731


async def listening():
    gap = np.random.default_rng(0).normal(size=32000) * 30
    y = np.concatenate([x, gap, x, gap]).astype("<i2").tobytes()
    lis = speech.Listener()
    lis.feed(bytes(25600))                                        # il silenzio all'inizio arriva una volta sola
    for i in range(0, len(y), 2048):
        lis.feed(y[i:i + 2048], minus(y[i:i + 2048]))
    got = [(await lis.result())[0] for _ in range(2)]
    check(all(g and len(g) > 16000 and g.other == minus(g) for g in got), f"due frasi di seguito, allineate: {[len(g or b'') // 32 for g in got]} ms")
    one = speech.Listener()
    for i in range(0, len(y), 2048):
        one.feed(y[i:i + 2048])
    check((await one.result())[0].other == b"", "un microfono solo: niente secondo")

    c.STATE_DIR, c.SAVE_AUDIO = tempfile.mkdtemp(), 2
    said = []

    async def hear(pcm):
        said.append(pcm)
        return speech.Heard("ciao"), "ciao"
    real, speech.hear = speech.hear, hear
    for take in (got[0], got[1], speech.Take(got[0]), got[0]):
        lis.heard, lis.around = take, b""
        await lis.hear(take)
        await asyncio.sleep(0.002)
    speech.hear = real
    files = sorted(os.listdir(os.path.join(c.STATE_DIR, "audio")))
    check(len(files) == 3 and sum(f.endswith("-asr.wav") for f in files) == 1, f"SAVE_AUDIO=2: le ultime due richieste, una con due microfoni: {files}")
    with wave.open(os.path.join(c.STATE_DIR, "audio", next(f for f in files if f.endswith("-asr.wav")))) as w:
        check(w.readframes(w.getnframes()) == got[0].other and w.getnchannels() == 1, "e il secondo è nel suo file")
    seen = []
    e = isolate.Isolator.__new__(isolate.Isolator)
    e.dir, e.learn, e.seen = tempfile.mkdtemp(), lambda x, f: seen.append(f) or 0, lambda f: None
    e.scan(os.path.join(c.STATE_DIR, "audio"))
    check(seen == [f for f in files if not f.endswith("-asr.wav")], "le voci di casa si imparano da uno solo")
    return got[0]


# --- verso il motore
class Rec:
    async def transcribe(self, *a):
        self.got = a
        return "ciao", 0.9, False, ""


async def engine(take):
    rec, port = Rec(), 10395
    c.STT_URI, c.STT2_URI = f"tcp://127.0.0.1:{port}", ""
    task = asyncio.create_task(AsyncServer.from_uri(c.STT_URI).run(functools.partial(Handler, rec)))
    await asyncio.sleep(0.3)
    for model, two in (("cohere", True), ("parakeet", False)):
        c.STT_MODEL = model
        text = await speech.hear(take)
        check(text[0] == "ciao" and rec.got[0] == take and rec.got[3] == (take.other if two else b""), f"{model}: {'tutti e due' if two else 'solo il primo'}")
    c.STT_MODEL = "cohere"
    await speech.hear(speech.Take(take))
    check(rec.got[0] == take and rec.got[3] == b"", "cohere con un microfono solo: come prima")
    task.cancel()


async def main():
    await engine(await listening())

asyncio.run(main())
sys.exit(bool(bad))
