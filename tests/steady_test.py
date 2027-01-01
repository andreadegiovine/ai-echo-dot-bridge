"""Cose che capitano di rado: due richieste attaccate, musica Sendspin che non parte subito, flussi lunghi, il segnale di vita per systemd."""
import asyncio
import os
import socket
import sys
import tempfile
import time
from types import SimpleNamespace as N

DIR = tempfile.mkdtemp()
os.environ.update(ECHO_HOSTS="127.0.0.1", STATE_DIR=DIR, SENDSPIN_SERVER_PORT="18927", HTTP_HOST="127.0.0.1", VOICE_ISOLATION="0")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from echobridge import audio, config as c, esphome_echo, sendspin_music, speech, watchdog  # noqa: E402
from echobridge.hub import Hub  # noqa: E402

bad = []


def check(ok, what, info=""):
    print("ok  " if ok else "FAIL", what, info)
    if not ok:
        bad.append(what)


async def until(cond, seconds=5):
    end = time.monotonic() + seconds
    while not cond() and time.monotonic() < end:
        await asyncio.sleep(0.02)
    return cond()


async def two_requests():
    """"Alexa" mentre il bridge sta ancora generando la risposta di prima: il microfono è della richiesta nuova."""
    async def agent(*a, **k):
        while True:
            await asyncio.sleep(0.05)
            yield ""

    class Said(speech.Listener):
        first = True

        async def result(self):
            if Said.first:
                Said.first, self.voiced_s = False, 2
                return b"\0\0", 1.0
            return await super().result()

        async def hear(self, pcm):
            return speech.Heard("raccontami una storia"), "raccontami una storia"
    keep = speech.ask_agent, speech.Listener
    speech.ask_agent, speech.Listener = agent, Said
    try:
        for stopped in (False, True):
            Said.first = True
            e = esphome_echo.EsphomeEcho(c.ECHOS[0], Hub())
            e._send, e.url = lambda *a: None, lambda p: p
            await e._va_start("", 0, None, "Alexa")
            await asyncio.sleep(0.2)
            if stopped:
                await e._va_stop(True)
            await e._va_start("", 0, None, "Alexa")
            now = e.listener
            await asyncio.sleep(0.2)
            check(now is not None and e.listener is now, f"la richiesta nuova ha il microfono ({'dopo lo stop' if stopped else 'senza stop'})")
            e.run_task.cancel()
            await asyncio.gather(e.run_task, return_exceptions=True)
            check(e.listener is None, "e alla fine lo lascia")
    finally:
        speech.ask_agent, speech.Listener = keep


async def whisper():
    """Il sensore del sussurro arriva dopo: non si aspetta per chiedere all'agente, ma prima di parlare sì."""
    async def voice(text):
        yield "start", (22050, 2, 1)
        yield "audio", (b"\x00\x40" * 100)
    keep, speech.synthesize = speech.synthesize, voice
    try:
        loud = {}
        for said in (True, False):
            s = audio.AudioStream()

            async def sensor(said=said):
                await asyncio.sleep(0.1)
                return said
            s.whisper = asyncio.create_task(sensor())
            await s.feed_sentence("Ciao.")
            await s.feed_sentence("Ciao.")
            loud[said] = [int.from_bytes(p[:2], "little", signed=True) for p in s.parts[1:]]
        check(0 < max(loud[True]) < 0.6 * min(loud[False]) and min(loud[False]) == 0x4000, "risposta bassa solo se hai sussurrato", loud)
    finally:
        speech.synthesize = keep
    e = esphome_echo.EsphomeEcho(c.ECHOS[0], Hub())
    e.by_id = {"last_request_whispered": N(key=7)}
    asyncio.get_running_loop().call_later(0.1, lambda: e._on_state(N(key=7, state=True, missing_state=False)))
    check(await e._whispered(1.0, e.state_seq.get(7, 0)) is True, "lo dice il sensore dell'Echo")
    check(await e._whispered(1.0, e.state_seq.get(7, 0)) is False, "che non dice niente: voce normale")


def times():
    t = esphome_echo.Times(end=100.0, pause=0.4, text=100.3, agent=101.0, sentence=101.2)
    check(t.told(102.0) == "pausa 0.40, testo 0.00, agente 0.60, frase 0.20, voce 0.80: in tutto 2.00 s", "i tempi di una richiesta", t.told(102.0))
    check(esphome_echo.Times(100.0, 0.8, 101.0).told(101.5) == "pausa 0.80, testo 0.20, voce 0.50: in tutto 1.50 s", "risposta immediata: senza l'agente")


async def long_streams():
    keep, audio.MAX_AGE_S = audio.MAX_AGE_S, 0.2
    try:
        heard, idle = audio.AudioStream(), audio.AudioStream()
        heard.start(22050)
        reading = heard.read()
        await anext(reading)
        await asyncio.sleep(0.3)
        audio.AudioStream()
        check(audio.get(heard.id) is heard and audio.get(idle.id) is None, "un flusso che l'Echo sta ascoltando non scade, gli altri sì")
        await reading.aclose()
        audio.AudioStream()
        check(audio.get(heard.id) is heard, "e può riaprirlo, se cade il Wi-Fi")
        await asyncio.sleep(0.3)
        audio.AudioStream()
        check(audio.get(heard.id) is None, "poi scade anche lui")
    finally:
        audio.MAX_AGE_S = keep


async def music_server():
    busy = socket.socket()
    busy.bind(("127.0.0.1", 18927))
    busy.listen()
    hub = sendspin_music.SendspinHub()
    try:
        await hub.get()
        check(False, "porta occupata: errore")
    except OSError:
        check(hub.server is None, "porta occupata: il server non è dato per buono")
    busy.close()
    await hub.get()
    with socket.create_connection(("127.0.0.1", 18927), 2):
        check(True, "al tentativo dopo parte davvero")


async def music_player():
    """Il lettore dell'Echo arriva tardi, o il server al primo colpo non parte: la musica con il volume che si abbassa torna da sola."""
    keep = sendspin_music.decode_psk_token, sendspin_music.SETUP_RETRY_S, sendspin_music.PLAYER_S
    sendspin_music.decode_psk_token = lambda t: N(client_id="x", pairing_psk=b"")
    sendspin_music.SETUP_RETRY_S, sendspin_music.PLAYER_S = 0.1, 0.1
    try:
        players, tries, state = {}, [], {"state": "idle"}

        async def records():
            return [N(client_id="x")]

        async def token():
            return N(token="t", status="ok")
        server = N(pairing_store=N(list_records=records), connect_to_client=lambda *a, **k: None, get_client=players.get)

        async def get():
            tries.append(1)
            if len(tries) == 1:
                raise OSError("porta occupata")
            return server
        url = N(playing=True, interrupted=False, session=None, paused_by=None, saved=None, status=lambda: state)
        echo = N(name="Cucina", connected=True, url_music=url, target=N(host="127.0.0.1"), cli=N(sendspin_pairing_token=token))
        m = sendspin_music.SendspinMusic(echo, N(get=get))
        t = asyncio.create_task(m.setup())
        await asyncio.sleep(0.5)
        check(len(tries) == 2 and not m.ready and not t.done(), "server non partito: riprova; lettore che non risponde: continua ad aspettarlo")
        await asyncio.wait_for(m.setup(), 1)
        check(len(tries) == 2, "un solo tentativo alla volta")
        players["x"] = N(role=lambda r: object())
        await asyncio.sleep(0.5)
        check(not m.ready, "c'è un brano in corso: lo lascia finire")
        url.playing = False
        check(await until(lambda: m.ready and t.done()), "poi passa al lettore Sendspin")
        m.ready, url.playing = False, True
        t = asyncio.create_task(m.setup())
        await asyncio.sleep(0.1)
        echo.connected = False
        check(await until(t.done) and not m.ready, "Echo scollegato: si riprova al prossimo collegamento")
    finally:
        sendspin_music.decode_psk_token, sendspin_music.SETUP_RETRY_S, sendspin_music.PLAYER_S = keep


async def alive():
    path = os.path.join(DIR, "notify")
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
        s.bind(path)
        s.setblocking(False)

        def told():
            out = []
            while True:
                try:
                    out.append(s.recv(200).decode())
                except BlockingIOError:
                    return out
        watchdog.start()
        check(watchdog._beating is None, "senza systemd non fa niente")
        os.environ["NOTIFY_SOCKET"], watchdog.EVERY_S, watchdog.STUCK_S = path, 0.05, 0.3
        watchdog.start()
        await asyncio.sleep(0.2)
        got = told()
        check(got[0] == "WATCHDOG_USEC=60000000\nWATCHDOG=1" and got[1:] and set(got[1:]) == {"WATCHDOG=1"}, "chiede il controllo e manda i segnali", got[:2])
        with watchdog.working():
            await asyncio.sleep(0.2)
            check(told(), "un lavoro normale non lo ferma")
        await asyncio.sleep(0.2)
        told()
        with watchdog.working():
            await asyncio.sleep(0.5)
            told()
            await asyncio.sleep(0.2)
            check(told() == [], "uno che non finisce più sì: systemd riavvia")


async def main():
    times()
    for f in (two_requests, whisper, long_streams, music_server, music_player, alive):
        await asyncio.wait_for(f(), 30)
    print("FALLITI: " + ", ".join(bad) if bad else "TUTTO OK")
    sys.stdout.flush()
    os._exit(bool(bad))                                           # il server Sendspin resta acceso

asyncio.run(main())
