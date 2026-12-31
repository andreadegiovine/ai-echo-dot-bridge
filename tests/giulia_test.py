"""Voce "giulia" (echobridge/giulia.py) con scaricamenti e motore finti: solo i file giusti, stop, riserva, riavvio.
Con il motore vero:  python tests/giulia_test.py <cartella dei dati>   (serve qemu-arm; se manca qualcosa lo scarica, 520 MB)"""
import asyncio
import contextlib
import functools
import hashlib
import http.server
import io
import os
import sys
import tempfile
import threading
import time
import zipfile
import zlib

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from wyoming.audio import AudioChunk, AudioStart, AudioStop  # noqa: E402
from wyoming.client import AsyncClient  # noqa: E402
from wyoming.server import AsyncServer  # noqa: E402
from wyoming.tts import Synthesize  # noqa: E402

from echobridge import giulia, tts_server  # noqa: E402

FAKE = f"""#!{sys.executable}
import os, select, struct, sys, time
LOG = {{log!r}}
note = lambda s: open(LOG, "a").write(s + "\\n")
def block(n, data=b""): os.write(1, struct.pack("<i", n) + data)
assert sys.argv[1] == "-L" and os.path.exists("vox_it_giulia22i-xa")   # parte dalla cartella della voce
note("avvio " + sys.argv[-1])
if os.path.exists(LOG + ".rotto"): sys.stderr.write("niente emulazione\\n"); sys.exit(1)
sys.stderr.write("x" * 200000 + "\\n"); block(0)
buf = b""
while True:
    while b"\\n" not in buf:
        d = os.read(0, 4096)
        if not d: sys.exit()
        buf += d
    line, buf = buf.split(b"\\n", 1)
    if not line: continue
    text = line.decode(); note(text)
    if "rotto" in text: block(-1); continue
    if "muori" in text: sys.exit(3)
    for i in range(100 if "lungo" in text else 5):
        if select.select([0], [], [], .02)[0]: note("interrotto"); break
        block(8192, b"\\xe8\\x03" * 4096)
        if "crolla" in text and i == 2: sys.exit(4)
    block(0)
"""
bad = []


def check(name, ok, info=""):
    print("ok  " if ok else "FAIL", name, info)
    if not ok:
        bad.append(name)


async def say(port, text, stop_after=None):
    """(pcm, quando comincia, quanto ci mette, frequenza)"""
    began, first, pcm, rate = time.monotonic(), None, b"", 0
    async with AsyncClient.from_uri(f"tcp://127.0.0.1:{port}") as cl:
        await cl.write_event(Synthesize(text=text).event())
        while (ev := await asyncio.wait_for(cl.read_event(), 40)) and not AudioStop.is_type(ev.type):
            if AudioStart.is_type(ev.type):
                rate = AudioStart.from_event(ev).rate
            elif AudioChunk.is_type(ev.type):
                first = first or time.monotonic()
                pcm += AudioChunk.from_event(ev).audio
                if stop_after and len(pcm) / 2 / rate > stop_after:
                    break
    return pcm, (first or began) - began, time.monotonic() - began, rate


class Site(http.server.BaseHTTPRequestHandler):
    files, asked = {}, []

    def log_message(self, *a):
        pass

    def do_GET(self):
        data, start = self.files[self.path], int(self.headers.get("Range", "bytes=0-")[6:-1])
        self.asked.append(self.path)
        self.send_response(206 if "Range" in self.headers else 200)
        self.end_headers()
        with contextlib.suppress(OSError):
            self.wfile.write(data[start:])


def fake_site():
    """Programma, voce e firmware finti, con le impronte giuste."""
    jar = io.BytesIO()
    with zipfile.ZipFile(jar, "w") as z:
        for name in (*giulia.VOICE_FILES, "META-INF/MANIFEST.MF"):
            z.writestr(name, name.encode())
    image, system = bytearray(os.urandom(40 * giulia.BLOCK)), {}
    for i, name in enumerate(giulia.SYSTEM):
        data = os.urandom(5000 + i)
        image[i * 3 * giulia.BLOCK:i * 3 * giulia.BLOCK + len(data)] = data
        system[name] = i * 3, len(data), hashlib.sha256(data).hexdigest()
    z = zlib.compressobj(wbits=-15)
    Site.files = {"/giulia": b"programma", "/giulia.sha256": hashlib.sha256(b"programma").hexdigest().encode() + b"  giulia\n",
                  "/voce": jar.getvalue(), "/firmware": b"PK" * 10 + z.compress(bytes(image)) + z.flush()}
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}/"
    giulia.HOST_URL, giulia.VOICE_URL, giulia.FIRMWARE_URL = base + "giulia", base + "voce", base + "firmware"
    giulia.VOICE_SHA, giulia.SYSTEM, giulia.FIRMWARE_AT = hashlib.sha256(jar.getvalue()).hexdigest(), system, 20


def downloads(d):
    good = Site.files["/voce"]
    Site.files["/voce"] = good[:-100]
    try:
        giulia.ensure(d)
        check("voce incompleta: errore", False)
    except RuntimeError as e:
        check("voce incompleta: errore, e non resta niente a metà", "sha256" in str(e)
              and not os.path.isdir(os.path.join(d, "giulia", giulia.VOICE_DIR.strip("/"))) and not [f for f in os.listdir(os.path.join(d, "giulia")) if f[0] == "."])
    Site.files["/voce"], Site.asked[:] = good, []
    root = giulia.ensure(d)
    check("poi scarica solo quello che manca", Site.asked == ["/voce", "/firmware"], str(Site.asked))
    ok = all(hashlib.sha256(open(os.path.join(root, "system", n), "rb").read()).hexdigest() == s for n, (_, _, s) in giulia.SYSTEM.items())
    check("dal firmware i file giusti", ok and len(os.listdir(os.path.join(root, "system/lib"))) == 7)
    check("eseguibile", os.access(os.path.join(root, giulia.HOST, "giulia"), os.X_OK))
    Site.asked.clear()
    giulia.ensure(d)
    check("la seconda volta non scarica niente", not Site.asked)


async def main():
    check("testo ripulito", giulia.clean(" Tom & Jerry\n<b>ciao</b>\t5 < 6 ") == "Tom e Jerry b ciao /b 5 6")
    with tempfile.TemporaryDirectory() as d:
        real, logfile = sys.argv[1:], os.path.join(d, "log")
        if real:
            d = real[0]
        else:
            with open(os.path.join(d, "qemu-arm"), "w") as f:
                f.write(FAKE.format(log=logfile))
            os.chmod(f.name, 0o755)
            os.environ["PATH"] = d + os.pathsep + os.environ["PATH"]
            giulia.RESTART_S = 0.3
            fake_site()
            downloads(d)

        class Serena:
            async def stream(self, text):
                yield 22050, b"\x07\x00" * 22050
        make = functools.partial(tts_server.Giulia, d, 4)
        synth = make(1.2 if not real else 1.0)
        synth.spare = Serena
        await synth.start()
        check("motore pronto", synth.engine.up.is_set())
        server = AsyncServer.from_uri("tcp://127.0.0.1:10297")
        serve = asyncio.create_task(server.run(lambda *a, **k: tts_server.Handler(synth, *a, **k)))
        await asyncio.sleep(0.2)
        try:
            text = "Alle 7:20 ci sono -3°, vento da nord e cielo sereno."
            pcm, first, took, rate = await say(10297, text)
            check("parla", rate == 22050 and len(pcm) > 40000 and any(pcm), f"comincia dopo {first:.2f} s, {len(pcm) / 44100:.1f} s in {took:.2f}")
            cut, *_ = await say(10297, "lungo " + "e ancora qualche parola, " * 20, stop_after=0.5)
            again, _, took, _ = await say(10297, text)
            check("dopo uno stop la frase nuova è intera", again == pcm and took < 3, f"{took:.2f} s")
            both = await asyncio.gather(say(10297, text), say(10297, text))
            check("due insieme: una alla volta", all(b[0] == pcm for b in both))
            if real:
                return
            with open(logfile) as f:
                lines = f.read().splitlines()
            check("velocità e numeri in parole", lines[0] == "avvio 120" and lines[2].startswith("Alle sette e venti ci sono meno tre gradi"), lines[2])
            check("\"stop\": il motore smette", "interrotto" in lines)
            for text in ("rotto", "muori"):
                pcm, first, _, rate = await say(10297, text)
                check(f"{text}: parla serena", rate == 22050 and pcm[:2] == b"\x07\x00", f"dopo {first:.2f} s")
            for _ in range(50):
                await asyncio.sleep(0.1)
                if synth.engine.up.is_set():
                    break
            check("il motore riparte", (await say(10297, "Eccomi."))[0][:2] == b"\xe8\x03")
            pcm, *_ = await say(10297, "crolla a metà")
            check("si ferma a metà: chiude la frase, non la ripete", len(pcm) == 3 * 8192, str(len(pcm)))
        finally:
            serve.cancel()
            await synth.engine.stop()
            with contextlib.suppress(asyncio.CancelledError):
                await serve
        check("spento", synth.engine.proc.returncode is not None)

        open(logfile + ".rotto", "w").close()
        synth = make(1.0)
        synth.spare, began = Serena, time.monotonic()
        with contextlib.redirect_stderr(io.StringIO()):
            await synth.start()
        parts = [p async for p in synth.stream("Ciao.")]
        check("emulazione bloccata: lo dice subito e parla serena", time.monotonic() - began < 5 and parts[0][1][:2] == b"\x07\x00"
              and "niente emulazione" in synth.engine.error, synth.engine.error)

asyncio.run(main())
sys.exit(bool(bad))
