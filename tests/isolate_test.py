"""Isolamento della voce (echobridge/isolate.py) con i modelli veri: impara dalle registrazioni pulite e basta, riconosce chi parla,
chiude la frase quando hai finito tu anche se un altro continua, e se qualcosa non va ascolta come prima.
    python tests/isolate_test.py <cartella dei modelli>      (li scarica, 105 MB; serve espeak-ng)"""
import asyncio
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
import wave

os.environ.update(STATE_DIR=tempfile.mkdtemp(), VOICE_MODELS=sys.argv[1], STT_EARLY="1")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import numpy as np  # noqa: E402

from echobridge import config as c, isolate, speech  # noqa: E402

rng, bad = np.random.default_rng(0), 0
AUDIO, VOICES = os.path.join(c.STATE_DIR, "audio"), os.path.join(c.STATE_DIR, "voci")
ME, TV = ("it+m7", 20), ("it+f2", 75)


def check(name, ok, detail=""):
    global bad
    bad += not ok
    print("ok  " if ok else "FAIL", name, detail, flush=True)


def say(voice, text):
    with tempfile.NamedTemporaryFile(suffix=".wav") as f:
        subprocess.run(["espeak-ng", "-v", voice[0], "-p", str(voice[1]), "-s", "150", "-w", f.name, text], check=True)
        with wave.open(f.name) as w:
            rate, x = w.getframerate(), np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.float32) / 32768
    n = int(len(x) * 16000 / rate)
    x = np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x)
    return x * 0.08 / np.sqrt((x * x).mean())


def room(x, before=0.6, after=0.9):
    """Con il ronzio della stanza."""
    x = np.pad(x, (int(before * 16000), int(after * 16000)))
    return (x + 0.005 * np.sin(np.arange(len(x)) * 2 * np.pi * 100 / 16000) + 0.002 * rng.normal(size=len(x))).astype(np.float32)


async def listen(x, hear, lis=None):
    """Come dal vivo. (testo, secondi restituiti, secondi dopo cui ha chiuso, Listener)"""
    pcm, lis = isolate.ints(x), lis or speech.Listener()
    fed = 0

    async def mic():
        nonlocal fed
        for i in range(0, len(pcm), 1024):
            lis.feed(pcm[i:i + 1024])
            fed = i + 1024
            await asyncio.sleep(0.03)
    real, speech.hear = speech.hear, hear
    feeding = asyncio.create_task(mic())
    try:
        got, _ = await lis.result()
        at = fed / 32000
        text = await lis.hear(got) if got else ("", "")
    finally:
        feeding.cancel()
        lis.close()
        speech.hear = real
    return text[0], len(got or b"") / 32000, at, lis


async def ready():
    for _ in range(600):
        if isolate.engine:
            await asyncio.wrap_future(isolate.engine.learning.submit(int))
            return
        await asyncio.sleep(0.5)
    raise SystemExit("modelli non caricati")


async def main():
    logging.basicConfig(level=logging.INFO, format="      %(message)s")
    phrases = ["Alexa, accendi la luce del soggiorno", "Alexa, che tempo fa domani mattina", "Alexa, metti un timer di dieci minuti",
               "Alexa, abbassa la tapparella della cucina"]
    clean = [room(say(ME, p)) for p in phrases]
    tv = np.concatenate([say(TV, "e adesso passiamo la linea allo studio, dove si parla di politica e di calcio, "
                                 "e poi le previsioni del tempo per tutto il fine settimana")] * 2)
    os.makedirs(AUDIO)
    for i, x in enumerate(clean):
        isolate.write(f"{AUDIO}/2026010{i}.wav", x)
    isolate.write(f"{AUDIO}/20260108.wav", clean[0] + 0.3 * tv[:len(clean[0])])
    isolate.write(f"{AUDIO}/20260109.wav", room(np.zeros(16000)))
    with open(f"{AUDIO}/20260110.wav", "wb") as f:
        f.write(b"rotto")

    isolate.start()
    await ready()
    e = isolate.engine
    check("campioni solo dalle registrazioni pulite", [sorted(v.clips) for v in e.voices] == [[f"2026010{i}.wav" for i in range(4)]],
          str({v.name: sorted(v.clips) for v in e.voices}))
    check("voce pronta", e.voices[0].ready and len(e.voices[0].sample) == isolate.SAMPLE)
    e.scan(AUDIO)
    check("non le riguarda", len(e.voices[0].clips) == 4)

    calls = []

    async def hear(pcm):
        calls.append(pcm)
        await asyncio.sleep(0.05)
        return "ciao", "ciao"
    me = say(ME, "Alexa, spegni tutte le luci di casa")
    x = room(me, 0.6, 5)
    end = 0.6 + len(me) / 16000
    text, long, at, lis = await listen(x, hear)
    check("senza altri suoni: l'audio com'era", calls[-1] == lis.heard and lis.track.on and at < end + 1.2, f"{lis.info}, chiuso a {at:.1f} s")
    noisy = x + 0.6 * np.resize(tv, len(x))
    _, _, at, lis = await listen(noisy, hear)
    check("la TV continua: chiude quando hai finito tu", lis.track.on and at < end + 1.3, f"{lis.info}, voce fino a {end:.1f}, chiuso a {at:.1f} s")
    check("trascritto l'audio isolato", calls[-1] != lis.heard and len(calls[-1]) == len(lis.heard))
    got = isolate.floats(calls[-1])
    i = isolate.ints(noisy).find(lis.heard) // 2
    want = x[i:i + len(got)]
    snr = [10 * np.log10((want @ want) / ((y - want) @ (y - want))) for y in (got * (got @ want) / (got @ got), noisy[i:i + len(got)])]
    check("la voce spicca di più", snr[0] > snr[1] + 1.5, f"{snr[1]:.1f} -> {snr[0]:.1f} dB")
    late = np.concatenate([np.zeros(int(1.5 * 16000), np.float32), x])
    _, _, at, lis = await listen(late + 0.6 * np.resize(tv, len(late)), hear)
    check("comincia la TV, poi parli tu", lis.track.on and at < end + 1.5 + 1.3, f"{lis.info}, chiuso a {at:.1f} s")
    push = isolate.Track.push

    def slow(self, pcm):
        t = time.perf_counter()
        out = push(self, pcm)
        time.sleep(time.perf_counter() - t)
        return out
    isolate.Track.push = slow
    _, _, at, lis = await listen(noisy, hear)
    isolate.Track.push = push
    check("processore lento la metà: chiude lo stesso in tempo", lis.track.on and at < end + 1.3, f"{lis.info}, chiuso a {at:.1f} s")
    other = isolate.Voice("altro", {str(i): (e.print_of(y), y) for i, y in enumerate(say(("it+f5", 99), p) for p in phrases)})
    e.voices, e.last = (*e.voices, other), "altro"
    _, _, at, lis = await listen(noisy, hear)
    check("scommette sulla voce sbagliata: cambia", other.ready and lis.track.voice.name == e.last == "voce-1" and at < end + 2,
          f"{lis.info}, chiuso a {at:.1f} s")
    e.voices = tuple(v for v in e.voices if v is not other)
    c.STT_EARLY = False
    calls.clear()

    async def deaf(pcm):
        calls.append(pcm)
        return ("", "") if len(calls) == 1 else ("ciao", "ciao")
    text, _, _, lis = await listen(noisy, deaf)
    check("testo vuoto: riprova con l'originale", text == "ciao" and calls[1] == lis.heard != calls[0])

    guest = room(say(TV, "Alexa, che ore sono adesso per favore"), 0.6, 2)
    _, _, _, lis = await listen(guest, hear)
    check("voce sconosciuta: come prima", not lis.track.on and calls[-1] == lis.heard)
    await ready()
    check("che diventa una seconda voce, non ancora pronta", sorted((len(v.clips) > 1, v.ready) for v in e.voices) == [(False, False), (True, True)],
          str([(v.name, len(v.clips)) for v in e.voices]))

    # l'Echo riascolta da solo: risponde chi ha chiesto, la TV no. Una voce ben diversa: quelle di espeak si somigliano
    FAR = "it+f5", 99
    mine, theirs = (isolate.voiceprint(isolate.ints(room(say(v, "Alexa, che ore sono adesso per favore")))) for v in (ME, FAR))
    show = room(say(FAR, "e adesso passiamo la linea allo studio per le previsioni del tempo"), 0.6, 2)
    voices, e.voices, learn, learned = e.voices, (), isolate.learn, []
    isolate.learn = lambda pcm, name: learned.append(name)
    answers = {}
    for name, audio, asked in (("chi ha chiesto", x, mine), ("la TV", show, mine), ("dopo Alexa", show, None), ("lei, se ha chiesto lei", show, theirs)):
        answers[name] = (await listen(audio, hear, speech.Listener(asked=asked)))[0]
    check("riascolto: solo chi ha chiesto", list(answers.values()) == ["ciao", "", "ciao", "ciao"], str(answers))
    check("dalle risposte non impara voci nuove", len(learned) == 1, str(len(learned)))
    brief = isolate.voiceprint(isolate.ints(room(say(ME, "ora"))))
    tv_print, my_print = (isolate.voiceprint(isolate.ints(a)) for a in (show, x))
    check("domanda breve, nessuna voce nota: passa", await isolate.stranger(tv_print, brief) == "")
    e.voices = voices
    check("domanda breve: confronta con le voci di casa", await isolate.stranger(tv_print, brief) and not await isolate.stranger(my_print, brief))
    check("risponde una voce di casa", (await listen(x, hear, speech.Listener(asked=theirs)))[0] == "ciao")
    isolate.learn = learn

    async def stop(pcm):
        return "stop", "stop"
    check("\"stop\" passa sempre", (await listen(show, stop, speech.Listener(asked=mine)))[0] == "stop")
    check("troppo breve per dirlo: passa", await isolate.stranger(isolate.voiceprint(isolate.ints(room(say(FAR, "sì")))), mine) == "")

    real = isolate.Track.push
    isolate.Track.push = lambda self, pcm: 1 / 0
    _, long, at, lis = await listen(x, hear)
    check("un errore: come prima", not lis.track.on and calls[-1] == lis.heard and at < end + 1.3, f"chiuso a {at:.1f} s")
    n = 0

    def broken(self, pcm):
        nonlocal n
        n += 1
        if n > 5:
            raise RuntimeError("rotto a metà")
        return real(self, pcm)
    isolate.Track.push = broken
    _, long, at, lis = await listen(x, hear)
    check("un errore a metà frase: come prima", not lis.track.on and calls[-1] == lis.heard and at < end + 1.3, f"chiuso a {at:.1f} s")
    isolate.Track.push = real

    await ready()
    first = next(v for v in e.voices if v.ready)
    os.rename(f"{VOICES}/{first.name}", f"{VOICES}/andrea")
    e.load()
    for i, p in enumerate(["Alexa, alza il volume della televisione", "Alexa, ferma la musica in salotto adesso"] * 7):
        e.learn(room(say(ME, p)), f"2026020{i:02}.wav")
    mine = next(v for v in e.voices if v.name == "andrea")
    check("cartella rinominata, al massimo 12 campioni", len(mine.clips) == isolate.MAX_CLIPS == len(os.listdir(f"{VOICES}/andrea")))
    check("cartelle e voci corrispondono", {v.name: sorted(v.clips) for v in e.voices} ==
          {d: sorted(os.listdir(f"{VOICES}/{d}")) for d in os.listdir(VOICES) if d != ".visti"})
    isolate.engine = None
    _, _, _, lis = await listen(x, hear)
    check("spento", lis.track.dead and calls[-1] == lis.heard)
    shutil.rmtree(c.STATE_DIR)
    return bad

sys.exit(bool(asyncio.run(main())))
