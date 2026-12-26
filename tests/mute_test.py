"""Sorgente musicale che ammutolisce senza chiudere (echobridge/audio.py), con un ffmpeg finto e i tempi accorciati.
Il ricollegamento vero di ffmpeg è provato in esphome_e2e.py, fasi J e K."""
import asyncio, logging, os, stat, sys, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from echobridge import audio

audio.MUTE_LOG_S, audio.RW_TIMEOUT_S, audio.MUTE_MAX_S, audio.ECHO_WAIT_S = 0.3, 0.6, 1.5, 0.9     # l'audio finto arriva a blocchi
URL = "https://sito.example/audio?chiave=SEGRETA" + "x" * 400 + "FINE"
SEC = audio.BITRATE = 200_000
bad, lines = [], []


class Keep(logging.Handler):
    def emit(self, r): lines.append(r.getMessage())


audio.log.addHandler(Keep()); audio.log.setLevel(logging.INFO)


def check(ok, what):
    print(("ok   " if ok else "FAIL ") + what)
    if not ok: bad.append(what)


async def play(script, pause=0.0, close_after=None, **k):
    """Suona con un ffmpeg che esegue script; pause: chi legge si ferma dopo il primo pezzo; close_after: l'Echo chiude."""
    with open(os.path.join(tmp, "ffmpeg"), "w") as f:
        f.write(f"#!/bin/sh\nurl='{URL}'\n{script}\n")
    os.chmod(f.name, stat.S_IRWXU); lines.clear()
    s, got, r = audio.ProcStream(URL, label='Sala: "Brano" da sito.example', **k), 0, None

    async def run():
        nonlocal got
        async for d in s.read():
            got += len(d)
            if pause and got == len(d): await asyncio.sleep(pause)
    t = asyncio.create_task(run())
    if close_after:
        await asyncio.sleep(close_after); t.cancel()
    await asyncio.wait({t}, timeout=5)
    return s, got


async def main():
    out = lambda n: f"head -c {int(n)} /dev/zero"
    s, got = await play(f"{out(SEC // 5)}; sleep 0.9; {out(SEC)}")
    check(s.finished and got == SEC // 5 + SEC, "un silenzio e poi riprende: brano finito, niente perso")
    check(len(lines) == 2 and "nessun audio dalla sorgente" in lines[0] and "ripreso dopo" in lines[1], f"due righe di log: {lines}")
    check(0.5 < s.source.silence() < 0.9, f"conta solo il silenzio che si sente, 0,2 s erano già arrivati: {s.source.silence():.2f} s")
    s, _ = await play(f"{out(SEC)}; sleep 0.9; echo \"$url: Input/output error\" >&2; exit 0")
    check(not s.finished and s.error == "sito.example: Input/output error", f"ffmpeg si arrende ma esce con 0: errore, senza URL: {s.error!r}")
    s, _ = await play(f"{out(SEC)}; sleep 0.9; {out(SEC // 4)}")
    check(not s.finished and s.error and len(lines) == 1, "una coda di 0,25 s prima di arrendersi non è una ripresa")
    s, _ = await play(f"{out(SEC)}; sleep 0.9")
    check(not s.finished and s.error, f"anche se non dice perché: {s.error!r}")
    s, _ = await play(f"{out(3 * SEC)}; sleep 0.9", duration=4, seek=0.5)
    check(s.finished and not s.error, "muta quando il brano era già alla fine: finito")
    s, _ = await play(f"{out(3 * SEC)}; sleep 0.9", duration=4, seek=0.5, live=True)
    check(not s.finished and s.error, "una diretta non ha una fine: errore")
    s, _ = await play(f"{out(SEC)}; exec sleep 30")
    check("per 1.5 s" in s.error, f"muta per sempre: errore: {s.error!r}")
    s, _ = await play(f"{out(SEC)}; exec sleep 30", close_after=1.2)
    check("nessun audio" in s.error, f"l'Echo chiude, stanco di aspettare: errore: {s.error!r}")
    s, _ = await play(f"{out(SEC)}; exec sleep 30", close_after=0.5)
    check(not s.error and not s.finished, "chiusa prima (\"stop\" durante un silenzio breve): non è un errore")
    s, got = await play(out(3 * SEC), pause=1.8)
    check(s.finished and got == 3 * SEC and not lines, "chi legge si ferma più di ogni limite: nessun avviso, nessun errore")
    s, got = await play(f"{out(SEC)}; i=0; while [ $i -lt 3000 ]; do echo \"errore $url\" >&2; i=$((i+1)); done; {out(SEC)}")
    check(s.finished and got == 2 * SEC, "tanti errori di ffmpeg: non si blocca")
    s, _ = await play("echo \"Error opening input file $url: No route\" >&2; exit 1")
    check(s.error == "Error opening input file sito.example: No route", f"sorgente che non si apre: {s.error!r}")
    check(audio.http_options("/tmp/a.mp3") == [] and "-rw_timeout" in audio.http_options(URL), "-rw_timeout solo per http e https")
    check(audio.shown(URL, URL) == "sito.example" and audio.shown("Brano", URL) == "Brano", "senza titolo nel log va il sito")


with tempfile.TemporaryDirectory() as tmp:
    os.environ["PATH"] = tmp + ":" + os.environ["PATH"]
    asyncio.run(main())
print("sorgente muta: " + ("ok" if not bad else f"{len(bad)} errori"))
sys.exit(1 if bad else 0)
