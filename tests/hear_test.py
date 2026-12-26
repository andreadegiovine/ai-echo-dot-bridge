"""Due riconoscimenti insieme (STT2_URI): cosa arriva all'agente, con due server Wyoming finti."""
import asyncio
import functools
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from wyoming.asr import Transcript  # noqa: E402
from wyoming.audio import AudioStop  # noqa: E402
from wyoming.error import Error  # noqa: E402
from wyoming.server import AsyncEventHandler, AsyncServer  # noqa: E402

from echobridge import config as c, speech  # noqa: E402

SAY = {}


class Fake(AsyncEventHandler):
    def __init__(self, port, *a, **k):
        super().__init__(*a, **k)
        self.port = port

    async def handle_event(self, ev):
        if not AudioStop.is_type(ev.type):
            return True
        say = SAY[self.port]
        if isinstance(say, float):
            await asyncio.sleep(say)
            say = "tardi"
        if say is not None:                                       # None: chiude senza rispondere
            await self.write_event((Error(text="rotto") if say == "ERRORE" else Transcript(text=say)).event())
        return False


CASES = [  # primo, secondo, (cosa hai detto, messaggio per l'agente)
    ("Alexa, che ore sono?", "Alexa che ore sono", ("che ore sono?", "che ore sono?")),
    ("Alexa, timer di 10 minuti.", "timer di dieci minuti", ("timer di 10 minuti.", "timer di 10 minuti.")),
    ("Alexa, chiore sono.", "Alexa, che ore sono?", ("chiore sono.", 'La richiesta è "chiore sono." o "che ore sono?"')),
    ('metti "Azzurro"', "metti azzurra", ('metti "Azzurro"', "La richiesta è \"metti 'Azzurro'\" o \"metti azzurra\"")),
    ("Top.", "Alexa, stop.", ("stop.", "stop.")),
    ("", "ciao", ("", "")),                                        # rumore
    ("che ore sono?", "", ("che ore sono?", "che ore sono?")),
    ("che ore sono?", "...", ("che ore sono?", "che ore sono?")),
    ("che ore sono?", None, ("che ore sono?", "che ore sono?")),
    ("che ore sono?", "ERRORE", ("che ore sono?", "che ore sono?")),
    ("che ore sono?", 5.0, ("che ore sono?", "che ore sono?")),    # il secondo è lento: si aspetta STT2_WAIT_S
    (None, "Alexa, che ore sono?", ("che ore sono?", "che ore sono?")),
    ("ERRORE", "che ore sono?", ("che ore sono?", "che ore sono?")),
    ("ERRORE", None, speech.SttError),
]


async def main():
    ports = 10391, 10392
    tasks = [asyncio.create_task(AsyncServer.from_uri(f"tcp://127.0.0.1:{p}").run(functools.partial(Fake, p))) for p in ports]
    await asyncio.sleep(0.5)
    c.STT_URI, c.STT2_URI = (f"tcp://127.0.0.1:{p}" for p in ports)
    c.STT2_WAIT_S, bad = 0.5, 0
    for one, two, want in CASES:
        SAY.update(zip(ports, (one, two)))
        t = time.monotonic()
        try:
            got = await speech.hear(b"\0\0" * 1600)
        except Exception as e:                                    # noqa: BLE001
            got = type(e)
        ok = got == want and time.monotonic() - t < 2
        bad += not ok
        print("ok  " if ok else "FAIL", repr(one), "|", repr(two), "->", got)
    c.STT2_URI = ""
    SAY.update(zip(ports, ("Alexa, avanti.", "altro")))
    ok = await speech.hear(b"\0\0" * 1600) == ("avanti.", "avanti.")
    print("ok  " if ok else "FAIL", "spento")
    for t in tasks:
        t.cancel()
    return bad + (not ok)

sys.exit(bool(asyncio.run(main())))
