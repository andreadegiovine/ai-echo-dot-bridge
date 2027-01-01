""""Alexa" (con la wake word nella richiesta), pausa, poi il comando: il bridge deve continuare ad ascoltare."""
import asyncio
import os
import sys
from unittest import mock

os.environ["QUICK_REPLIES"] = "0"                                 # qui conta il testo che arriva all'agente
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from echobridge import esphome_echo, speech  # noqa: E402
from echobridge.config import ECHOS  # noqa: E402,F401


async def run(parts):
    """parts: [(secondi di voce, trascrizione)], uno per ogni pezzo sentito. Restituisce cosa arriva all'agente."""
    e = object.__new__(esphome_echo.EsphomeEcho)
    e.by_id, e.state_seq, e.states, e.listener, sent, got = {}, {}, {}, None, [], []
    e.ss_music, e.url_music = None, mock.Mock(session=None)       # non suona niente
    e._send = lambda ev, data=None: sent.append(ev)
    e.url = lambda p: p
    texts = iter(t for _, t in parts)

    class L:
        ended, no_speech_s, n, who, pause_s = False, 6, 0, None, 0.5

        async def result(self):
            if self.n >= len(parts):
                return None, 1.0
            self.voiced_s = parts[self.n][0]
            self.n += 1
            return b"\0\0", 1.0

        async def hear(self, pcm):
            return await speech.hear(pcm)

        def close(self):
            pass

    async def transcribe(pcm):
        return next(texts)

    async def reply(text, stream, talk, clear=""):
        got.append(text)
    e._reply = reply
    with mock.patch.object(speech, "transcribe", transcribe), \
            mock.patch.object(type(e), "name", "Echo", create=True):
        await e._run(L())
    return got

CASES = [([(0.5, "Alexa."), (1.5, "Accendi la luce.")], ["Accendi la luce."]),
         ([(0.8, "Alex avanti.")], ["avanti."]),
         ([(2.0, "Alexa, che ore sono?")], ["che ore sono?"]),
         ([(0.5, "Alexa.")], []),
         ([(0.5, "Grazie."), (1.5, "Che ore sono?")], ["Che ore sono?"]),        # inventato sul sottofondo
         ([(0.8, "Alexa, grazie.")], ["grazie."]),                               # detto davvero
         ([(0.8, "Alexa, grazie mille."), (0.3, "")], ["grazie mille."])]
bad = 0
for parts, want in CASES:
    got = asyncio.run(run(parts))
    bad += got != want
    print("ok  " if got == want else "FAIL", parts, "->", got)
sys.exit(bool(bad))
