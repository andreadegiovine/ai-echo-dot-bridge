"""Voce "ginevra" (echobridge/ginevra.py) con un motore finto: niente pause mentre parla, riserva, stop, riavvio.
Con il motore vero:  python tests/ginevra_test.py <zonos3-server> <cartella con i modelli>"""
import asyncio
import contextlib
import json
import os
import sys
import tempfile
import time

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from wyoming.audio import AudioChunk, AudioStart, AudioStop  # noqa: E402
from wyoming.client import AsyncClient  # noqa: E402
from wyoming.server import AsyncServer  # noqa: E402
from wyoming.tts import Synthesize  # noqa: E402

from echobridge import ginevra, tts_server  # noqa: E402

FAKE = f"""#!{sys.executable}
import http.server, json, os, sys, time
import numpy as np
LOG = {{log!r}}
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b"{{{{}}}}")
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        open(LOG, "a").write(json.dumps(body) + "\\n")
        text = body["text"]
        if "rotto" in text: self.send_response(400); self.end_headers(); self.wfile.write(b'{{{{"detail": "no"}}}}'); return
        if "muori" in text: os._exit(3)
        slow = 1.6 if "lento" in text else 0.5
        self.send_response(200); self.end_headers()
        tone = (np.sin(np.arange(44100) * .06) * .3).astype("<f4")
        try:
            self.wfile.write(np.zeros(13230, "<f4").tobytes()[:-1]); self.wfile.flush()   # silenzio, e un campione spezzato
            self.wfile.write(b"\\0")
            if text == "Fatto.":                                  # poi una pausa e suoni inventati
                self.wfile.write(tone[:26460].tobytes()); self.wfile.flush(); time.sleep(.1)
                self.wfile.write(np.zeros(13230, "<f4").tobytes()); self.wfile.flush()
            for i in range(20 if "lungo" in text else 8):
                time.sleep(.25 * slow); self.wfile.write(tone[:11025].tobytes()); self.wfile.flush()
                if "crolla" in text and i == 5: os._exit(4)
            open(LOG, "a").write("fine\\n")
        except OSError:
            open(LOG, "a").write("interrotto\\n")
http.server.ThreadingHTTPServer(("127.0.0.1", int(sys.argv[sys.argv.index("--port") + 1])), H).serve_forever()
"""
bad = []


def check(name, ok, info=""):
    print("ok  " if ok else "FAIL", name, info)
    if not ok:
        bad.append(name)


async def say(port, text, stop_after=None):
    """(pcm, quando comincia, buco più lungo sentendola mentre arriva, frequenza)"""
    began, first, until, hole, pcm, rate = time.monotonic(), None, 0, 0, b"", 0
    async with AsyncClient.from_uri(f"tcp://127.0.0.1:{port}") as cl:
        await cl.write_event(Synthesize(text=text).event())
        while (ev := await asyncio.wait_for(cl.read_event(), 40)) and not AudioStop.is_type(ev.type):
            if AudioStart.is_type(ev.type):
                rate = AudioStart.from_event(ev).rate
            elif AudioChunk.is_type(ev.type):
                now = time.monotonic()
                first = first or now
                until = until or now
                hole = max(hole, now - until)
                data = AudioChunk.from_event(ev).audio
                pcm += data
                until = max(until, now) + len(data) / 2 / rate
                if stop_after and len(pcm) / 2 / rate > stop_after:
                    break
    return pcm, (first or began) - began, hole, rate


async def main():
    c = ginevra.controls("age=-1 chatty=1,5 boh=3 calm=99 pitch=0")
    check("cursori", c == {"identity.age": -1, "delivery.conversational": 1.5, "emotions.serene": 8}, str(c))
    check("velocità", 0.3 < ginevra.controls("", 1.1)["delivery.tempo"] < 0.4 and ginevra.controls("pace=1", 0.8)["delivery.tempo"] < 0.5)
    x = (np.sin(np.arange(2205) * .1) * 9000).astype("<i2")
    y = np.frombuffer(tts_server.double(x.tobytes()), "<i2")
    check("da 22050 a 44100 Hz", len(y) == 2 * len(x) and abs(y[200:-200:2].astype(int) - x[100:-100]).max() < 60)

    check("frasi brevi", [ginevra.short(t) for t in ("Fatto.", "Volume al trenta.", "Va bene, buonanotte.", "Sì. No.", "Ho spento le luci.", "L'ho fatto!")]
          == [True, True, False, False, False, True])
    cut, tone, gap = ginevra.Cut("Tapparelle abbassate."), np.full(26460, .1, "<f4"), np.zeros(13230, "<f4")
    x = np.concatenate([tone, gap, tone, gap, tone])             # la prima pausa è fra le due parole
    n = sum(len(cut(x[i:i + 5000])) for i in range(0, len(x), 5000) if not cut.done) / 44100
    check("taglia alla pausa dopo l'ultima parola", cut.done and 1.65 < n < 1.75, f"{n:.2f} s")

    with tempfile.TemporaryDirectory() as d:
        real, logfile = sys.argv[1:], os.path.join(d, "log")
        binary, model = real or (os.path.join(d, "motore"), d)
        if not real:
            with open(binary, "w") as f:
                f.write(FAKE.format(log=logfile))
            os.chmod(binary, 0o755)
            os.makedirs(os.path.join(d, os.path.dirname(ginevra.VOICE)))
            with open(os.path.join(d, ginevra.VOICE), "wb") as f:
                f.write(b"voce")
            ginevra.RESTART_S = 0.3
        ginevra.ensure = lambda data_dir: (binary, model)
        ginevra.supported = lambda: True

        class Serena:
            async def stream(self, text):
                yield 22050, (np.ones(22050) * 1000).astype("<i2").tobytes()
        synth = tts_server.Ginevra(d, 4, 1.0, ginevra.STYLE)
        synth.spare = Serena
        await synth.start()
        check("motore pronto", synth.engine.up.is_set(), f"costo {synth.engine.cost:.2f}")
        server = AsyncServer.from_uri("tcp://127.0.0.1:10298")
        serve = asyncio.create_task(server.run(lambda *a, **k: tts_server.Handler(synth, *a, **k)))
        await asyncio.sleep(0.2)
        try:
            for text in ("Alle 7:20 piove.", "Un testo lungo, " * 6 + "fine."):
                pcm, first, hole, rate = await say(10298, text)
                x = np.abs(np.frombuffer(pcm, "<i2"))
                check("parla senza buchi", rate == 44100 and hole < 0.05, f"comincia dopo {first:.2f} s, {len(x) / rate:.1f} s, buco {hole:.2f}")
                check("quasi niente silenzio all'inizio", np.flatnonzero(x > 300)[0] < rate * 0.45, f"{np.flatnonzero(x > 300)[0] / rate:.2f} s")
            if real:
                return
            with open(logfile) as f:
                body = [json.loads(line) for line in f if line[0] == "{"][-2]
            check("numeri in parole, voce e cursori", body["text"] == "Alle sette e venti piove." and body["controls"] == ginevra.controls(ginevra.STYLE)
                  and body["speaker_embedding_base64"] == "dm9jZQ==", body["text"])
            pcm, *_ = await say(10298, "Fatto.")
            await asyncio.sleep(0.6)
            with open(logfile) as f:
                lines = f.read().splitlines()
            check("frase breve: niente suoni inventati", 0.8 < len(pcm) / 88200 < 1.6 and lines[-1] == "interrotto", f"{len(pcm) / 88200:.2f} s")
            again, first, _, rate = await say(10298, "Fatto.")
            with open(logfile) as f:
                check("ripetuta: subito e uguale, senza il motore", again == pcm and rate == 44100 and first < 0.1
                      and len(f.read().splitlines()) == len(lines), f"dopo {first * 1000:.0f} ms")
            kept = synth.phrases
            kept.FILES = 3
            for i in range(5):
                kept.put(f"frase {i}", b"xx")
                await asyncio.sleep(0.02)
            check("tiene le ultime", len(os.listdir(kept.folder)) == 3 and kept.get("frase 4") == b"xx" and kept.get("frase 0") is None)
            kept.put("x" * 200, b"xx")
            check("non quelle lunghe", kept.get("x" * 200) is None)
            synth.engine.cost = 1.6
            pcm, first, hole, rate = await say(10298, "lento " + "e ancora " * 2)
            check("processore lento: parte dopo ma senza buchi", hole < 0.05, f"comincia dopo {first:.2f} s, buco {hole:.2f}")
            synth.engine.cost = 0.5
            await say(10298, "lungo, poi stop", stop_after=1)
            await asyncio.sleep(1.5)
            with open(logfile) as f:
                check("\"stop\": il motore smette", f.read().splitlines()[-1] == "interrotto")
            check("quella fermata non è conservata", kept.get(tts_server.spoken("lungo, poi stop")) is None)
            for text in ("rotto", "muori"):
                pcm, first, _, rate = await say(10298, text)
                check(f"{text}: parla serena", rate == 44100 and len(pcm) == 44100 * 2, f"dopo {first:.2f} s")
            for _ in range(50):
                await asyncio.sleep(0.1)
                if synth.engine.up.is_set():
                    break
            check("il motore riparte", (await say(10298, "Eccomi di nuovo."))[0][:200] != b"\xe8\x03" * 100)
            kept.FILES, synth.IDLE_S, synth.REST_S = 300, 0.3, 0.05
            job = asyncio.create_task(synth.prepare(["Ok.", "Volume a 7.", "Volume a 7.", "Timer di 10 minuti, da adesso."]))
            await asyncio.sleep(0.6)
            began = time.monotonic()
            await say(10298, "Chi chiede passa avanti.")
            waited = time.monotonic() - began
            await asyncio.wait_for(job, 20)
            with open(logfile) as f:
                said = [json.loads(line)["text"] for line in f if line[0] == "{"]
            check("frasi pronte in anticipo", all(kept.get(t) for t in ("Ok.", "Volume a sette.", "Timer di dieci minuti, da adesso.")))
            check("chi chiede non aspetta quelle", waited < 3.2 and said.index("Chi chiede passa avanti.") < said.index("Timer di dieci minuti, da adesso."), f"{waited:.1f} s")
            pcm, first, *_ = await say(10298, "Volume a 7.")
            check("e partono subito", first < 0.1, f"dopo {first * 1000:.0f} ms")
            pcm, *_ = await say(10298, "crolla a metà")
            check("si ferma a metà: chiude la frase, non la ripete", 0.5 < len(pcm) / 88200 < 2.4, f"{len(pcm) / 88200:.1f} s")
        finally:
            serve.cancel()
            await synth.engine.stop()
            with contextlib.suppress(asyncio.CancelledError):
                await serve
        check("spento", synth.engine.proc.returncode is not None)

asyncio.run(main())
sys.exit(bool(bad))
