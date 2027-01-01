#!/usr/bin/env python3
"""Test end-to-end della modalità ESPHome: build/hassmic-host (Echo simulato, -P esphome) <-> echobridge <-> server
finti (tests/fakes.py), più il server MCP del bridge. Uso: esphome_e2e.py <hassmic-host> <wav voce>
La fase I usa il simulatore con lo schermo: <hassmic-host>-screen, compilato con make build/hassmic-host-screen."""
import asyncio, glob, json, os, re, shutil, signal, subprocess, sys, tempfile, time, wave

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
HOST_BIN, VOICE_WAV = sys.argv[1], sys.argv[2]
FAILED = []


def check(ok, what):
    print(("ok   " if ok else "FAIL ") + what, flush=True)
    if not ok:
        FAILED.append(what)


def cap_file(path):
    w = wave.open(VOICE_WAV); r = w.getframerate()
    x = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32)
    x = np.interp(np.linspace(0, len(x) - 1, int(len(x) * 16000 / r)), np.arange(len(x)), x)
    x = x / np.sqrt(np.mean(x[np.abs(x) > 200] ** 2)) * 32768 * 10 ** (-25 / 20)
    x = np.concatenate([np.zeros(16000), x, np.zeros(int(2.4 * 16000))])
    x += np.random.default_rng(0).normal(0, 32768 * 10 ** (-55 / 20), len(x))
    open(path, "wb").write(np.clip(x, -32768, 32767).astype("<i2").tobytes())


def read(p):
    try:
        return open(p, errors="replace").read()
    except OSError:
        return ""


async def wait_for(cond, timeout=20):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        await asyncio.sleep(0.1)
    return cond()


def peak(path, start=0):
    d = np.fromfile(path, dtype="<i2")[start // 2:]
    return int(np.abs(d).max()) if d.size else 0


class Setup:
    def __init__(self, port, http_port, whisper_model):
        self.dir = tempfile.mkdtemp()
        self.port, self.http_port = port, http_port
        st = os.path.join(self.dir, "echo-state"); os.makedirs(st)
        open(os.path.join(st, "config"), "w").write("even_volume=off\n")
        self.echo_state = st
        cap_file(os.path.join(self.dir, "cap.raw"))
        self.play = os.path.join(self.dir, "play.raw"); open(self.play, "wb").close()
        self.echo_log, self.bridge_log, self.fakes_log = (os.path.join(self.dir, n) for n in ("echo.log", "bridge.log", "fakes.log"))
        env = dict(os.environ, HASSMIC_STATE=st, HASSMIC_CAP=os.path.join(self.dir, "cap.raw"), HASSMIC_PLAY=self.play,
                   HASSMIC_MDNS_FILE=os.path.join(st, "hassmic.service"), HASSMIC_ARB_ADDR="127.255.255.255",
                   HASSMIC_FAKE_ADDRS=os.path.join(st, "addrs"), HASSMIC_FAKE_COUNTRY=os.path.join(st, "country"),
                   HASSMIC_CLOCK_SYNCED="0", HASSMIC_MODELS=os.path.join(st, "models"))
        if whisper_model:
            env["HASSMIC_FAKE_WHISPER"] = "1"                   # modello Amazon presente, ogni richiesta sussurrata
        open(env["HASSMIC_FAKE_ADDRS"], "w").write("127.0.0.1\n")
        self.echo_env = env
        self.procs = {}
        self.keys = os.path.join(self.dir, "keypad"); os.mkfifo(self.keys)
        self.keypad = os.open(self.keys, os.O_RDWR)             # tastiera finta (-b): eventi input scritti dal test

    def key(self, code, value):
        import struct
        os.write(self.keypad, struct.pack("llHHi", 0, 0, 1, code, value))

    def start_echo(self, name="Echo Dot", extra=(), env=None, host=HOST_BIN):
        self.procs["echo"] = subprocess.Popen([host, "-P", "esphome", "-p", str(self.port), "-n", name, "-W", "0", "-b", self.keys, *extra],
                                              env={**self.echo_env, **(env or {})}, stderr=open(self.echo_log, "a"))

    def start_fakes(self, slow=0, **env):
        self.procs["fakes"] = subprocess.Popen([sys.executable, os.path.join(HERE, "fakes.py"), self.fakes_log, str(slow), "followup"], env={**os.environ, **env},
                                               stderr=subprocess.DEVNULL)

    def start_bridge(self, hosts=None, run=("-m", "echobridge"), **extra):
        env = dict({"VOICE_ISOLATION": "0", **os.environ}, ECHO_HOSTS=hosts or f"127.0.0.1:{self.port}", STATE_DIR=os.path.join(self.dir, "bridge-state"),
                   HTTP_PORT=str(self.http_port), HTTP_HOST="127.0.0.1", PUBLIC_HOST="127.0.0.1",
                   LLM_URL="http://127.0.0.1:18080/v1/chat/completions", TIMEZONE="Europe/Rome", **extra)
        self.procs["bridge"] = subprocess.Popen([sys.executable, *run], cwd=ROOT, env=env,
                                                stderr=open(self.bridge_log, "a"))

    def stop(self, name):
        p = self.procs.pop(name, None)
        if p:
            p.kill(); p.wait()

    def close(self):
        for n in list(self.procs):
            self.stop(n)
        try:
            os.close(self.keypad)
        except OSError:
            pass

    def wake(self):
        self.procs["echo"].send_signal(signal.SIGUSR1)


async def mcp_call(port, tool, args=None):
    from mcp.client import Client
    async with Client(f"http://127.0.0.1:{port}/mcp") as cl:
        r = await cl.call_tool(tool, args or {})
        sc = getattr(r, "structured_content", None)
        if sc is not None:
            return sc
        text = "".join(getattr(x, "text", "") for x in r.content)
        try:
            import json
            v = json.loads(text)
            return v
        except ValueError:
            return text


async def phase_a():
    print("== A. chiave, ora, voce, domanda di seguito, MCP (timer, annunci, volume, entità)")
    s = Setup(16971, 18124, whisper_model=False)
    try:
        hooks = []
        async def hook(reader, writer):
            head = await reader.readuntil(b"\r\n\r\n")
            n = next((int(l.split(b":")[1]) for l in head.split(b"\r\n") if l.lower().startswith(b"content-length")), 0)
            hooks.append((await reader.readexactly(n)).decode(errors="replace"))
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"); await writer.drain(); writer.close()
        hook_srv = await asyncio.start_server(hook, "127.0.0.1", 18199)
        s.start_fakes(); s.start_echo(); await asyncio.sleep(1.5); s.start_bridge(EVENT_WEBHOOK="http://127.0.0.1:18199/hook", SAVE_AUDIO="1", STT_EARLY="1")
        ok = await wait_for(lambda: "collegato a \"Echo Dot\"" in read(s.bridge_log))
        check(ok, "il bridge si collega all'Echo")
        check("chiave di cifratura impostata" in read(s.bridge_log) and "cifrato: sì" in read(s.bridge_log),
              "chiave di cifratura generata, impostata e usata")
        check(os.path.exists(os.path.join(s.echo_state, "api_key")), "l'Echo ha salvato la chiave (state/api_key)")
        check(await wait_for(lambda: "clock: Home Assistant's time handed to root" in read(s.echo_log), 10),
              "l'Echo ha preso l'ora dal bridge")

        before = os.path.getsize(s.play)
        s.wake()
        check(await wait_for(lambda: "fine risposta (2 frasi, riascolta)" in read(s.bridge_log), 25),
              "risposta che finisce con una domanda: l'Echo riascolterà")
        log = read(s.bridge_log)
        check("hai detto: 'che tempo fa domani?'" in log and "sussurrato" not in log, "trascrizione, voce normale")
        check(await wait_for(lambda: os.path.getsize(s.play) > before, 10), "risposta scaricata e suonata dall'Echo")
        a_peak = peak(s.play, before)
        check(await wait_for(lambda: "fine risposta (1 frasi)" in read(s.bridge_log), 30),
              "domanda di seguito senza \"Alexa\": seconda richiesta e risposta")
        check(read(s.bridge_log).count(": richiesta (") == 2, "la seconda richiesta l'ha aperta l'Echo da solo (un solo \"Alexa\")")
        llm = [l for l in read(s.fakes_log).splitlines() if l.startswith("llm:")]
        check(len(llm) >= 2 and "La mia richiesta" not in llm[0] and "La mia richiesta: «che tempo fa domani?»" in llm[1] and "Ti serve altro?" in llm[1],
              "domanda di seguito con dentro la richiesta e la domanda di prima, la prima senza")
        check(all(l.count('"role"') == 1 for l in llm), "sempre un messaggio solo")
        check(all('"role": "system"' not in l for l in llm), "nessun system prompt")
        import datetime as dtm
        from zoneinfo import ZoneInfo
        ids = [l.split(": ", 1)[1] for l in read(s.fakes_log).splitlines() if l.startswith("chat-id:")]
        want = f"echo-dot-{dtm.datetime.now(ZoneInfo('Europe/Rome')):%Y%m%d}"
        check(len(ids) >= 2 and set(ids) == {want}, f"header X-OpenWebUI-Chat-Id: {ids}, atteso {want}")
        wavs = os.listdir(os.path.join(s.dir, "bridge-state", "audio"))
        check(len(wavs) == 1, f"SAVE_AUDIO=1: resta solo l'ultima richiesta: {wavs}")

        echos = (await mcp_call(s.http_port, "list_echos"))["echos"]
        check(isinstance(echos, list) and echos and echos[0]["name"] == "Echo Dot" and echos[0]["connected"],
              f"MCP list_echos: {echos[0]['name'] if echos else echos}")
        st = await mcp_call(s.http_port, "echo_status")
        ids = {e["id"] for e in st.get("entities", [])}
        check({"do_not_disturb", "mute", "wake_sound"} <= ids, f"MCP echo_status: {len(ids)} entità, azioni {st.get('actions')}")

        t = await mcp_call(s.http_port, "set_timer", {"seconds": 3, "name": "tè"})
        check(isinstance(t, dict) and t["timers"][0]["name"] == "tè", f"MCP set_timer: {t}")
        check(await wait_for(lambda: "timer started: tè" in read(s.echo_log), 5), "l'Echo ha ricevuto il timer")
        lt = (await mcp_call(s.http_port, "list_timers"))["timers"]
        check(isinstance(lt, list) and len(lt) == 1, f"MCP list_timers: {lt}")
        check(await wait_for(lambda: "timer finished: tè" in read(s.echo_log), 8), "alla fine il timer suona sull'Echo")
        t2 = await mcp_call(s.http_port, "set_timer", {"seconds": 600, "name": "pasta"})
        await mcp_call(s.http_port, "pause_timer", {"name": "pasta"})
        check(await wait_for(lambda: "paused" in read(s.echo_log), 5), "timer in pausa")
        await mcp_call(s.http_port, "cancel_timer", {"name": "pasta"})
        check(await wait_for(lambda: "timer cancelled: pasta" in read(s.echo_log), 5), "timer annullato")
        import json as js, urllib.request
        req = urllib.request.Request(f"http://127.0.0.1:{s.http_port}/api/timers", headers={"Content-Type": "application/json"},
                                     data=js.dumps({"action": "start", "seconds": 2, "name": "dal tool"}).encode())
        r = js.loads(urllib.request.urlopen(req, timeout=10).read())
        check(r["timers"][0]["name"] == "dal tool", f"REST /api/timers: {r}")
        check(await wait_for(lambda: "timer finished: dal tool" in read(s.echo_log), 6), "timer creato da un tool via REST: suona sull'Echo")

        before = os.path.getsize(s.play)
        r = await mcp_call(s.http_port, "announce", {"text": "La lavatrice ha finito."})
        check(r.get("played") is True and os.path.getsize(s.play) > before, f"MCP announce: {r}")
        await mcp_call(s.http_port, "set_volume", {"level": 30})
        await asyncio.sleep(1)
        echos = (await mcp_call(s.http_port, "list_echos"))["echos"]
        check(abs(echos[0].get("volume", 0) - 0.3) < 0.02, f"MCP set_volume: volume {echos[0].get('volume')}")
        await mcp_call(s.http_port, "set_entity", {"entity": "do_not_disturb", "value": "on"})
        await asyncio.sleep(0.5)
        r = await mcp_call(s.http_port, "announce", {"text": "Non dovresti sentirmi."})
        check(r.get("played") is False, f"non disturbare blocca gli annunci: {r}")
        await mcp_call(s.http_port, "set_entity", {"entity": "do_not_disturb", "value": "off"})

        s.key(115, 1); await asyncio.sleep(0.15); s.key(115, 0)          # Volume + premuto e rilasciato
        check(await wait_for(lambda: "evento button:" in read(s.bridge_log), 5), "tasto Volume + arrivato come evento")
        check(await wait_for(lambda: any(__import__("json").loads(h or "{}").get("entity") == "button" for h in hooks), 5), f"evento inoltrato al webhook: {hooks[-1:] }")
        hook_srv.close()

        s.stop("bridge"); open(s.bridge_log, "w").close(); s.start_bridge()
        check(await wait_for(lambda: "collegato a \"Echo Dot\"" in read(s.bridge_log)), "riavvio del bridge: si ricollega")
        check("chiave di cifratura impostata" not in read(s.bridge_log) and "cifrato: sì" in read(s.bridge_log),
              "riavvio del bridge: usa la chiave salvata")
        return a_peak
    finally:
        s.close()
        if FAILED:
            print("--- bridge.log ---\n" + read(s.bridge_log)[-3000:])
            print("--- echo.log ---\n" + read(s.echo_log)[-3000:])
        shutil.rmtree(s.dir, ignore_errors=True)


def check_expects_answer():
    print("== quando la risposta aspetta una replica")
    sys.path.insert(0, ROOT)
    from echobridge.speech import expects_answer
    for text, want in [("Ti serve altro?", True), ('Vuoi dire "cucina?"', True), ("Quale luce (sala o cucina?)", True),
                       ("Vuoi che la spenga? Posso anche abbassarla.", True), ("Dimmi quale stanza preferisci.", True),
                       ("Ci sono due luci. Fammi sapere quale accendere.", True), ("Ho acceso la luce.", False), ("", False),
                       ("Fatto. Fammi sapere se ti serve altro.", False), ("Fatto, dimmi pure.", False),
                       ("Sai perché? Il cielo è azzurro. La luce blu si diffonde di più. Al tramonto è rosso.", False)]:
        check(expects_answer(text) == want, f"{'riascolta' if want else 'non riascolta'}: {text!r}")


async def phase_a2():
    print("== A2. domanda non in fondo e rumore prima della risposta: l'Echo continua ad ascoltare")
    s = Setup(16975, 18128, whisper_model=False)
    try:
        s.start_fakes(FAKE_NOISE="1"); s.start_echo(); await asyncio.sleep(1.5)
        s.start_bridge(STT_EARLY="0")                    # l'STT finto conta le richieste: una interrotta sposterebbe quella vuota
        check(await wait_for(lambda: "collegato a \"Echo Dot\"" in read(s.bridge_log)), "collegato")
        s.wake()
        check(await wait_for(lambda: "fine risposta (3 frasi, riascolta)" in read(s.bridge_log), 25), "domanda seguita da un'altra frase: riascolta")
        check(await wait_for(lambda: "continuo ad ascoltare" in read(s.bridge_log), 25), "un rumore non chiude l'ascolto")
        check(await wait_for(lambda: "fine risposta (1 frasi)" in read(s.bridge_log), 25), "la risposta vera arriva all'agente")
        check(read(s.bridge_log).count(": richiesta (") == 2, "tutto nella stessa richiesta di seguito")
    finally:
        s.close()
        if FAILED:
            print("--- bridge.log ---\n" + read(s.bridge_log)[-3000:])


async def phase_b(a_peak):
    print("== B. sussurro riconosciuto dal sensore nativo dell'Echo (modello Amazon)")
    s = Setup(16981, 18134, whisper_model=True)
    try:
        s.start_fakes(); s.start_echo(); await asyncio.sleep(1.5); s.start_bridge(FOLLOWUP="0")
        check(await wait_for(lambda: "collegato a \"Echo Dot\"" in read(s.bridge_log)), "collegato")
        before = os.path.getsize(s.play)
        s.wake()
        check(await wait_for(lambda: "fine risposta (2 frasi)" in read(s.bridge_log), 25), "risposta (FOLLOWUP=0: senza riascolto)")
        check("sussurrato, sensore dell'Echo" in read(s.bridge_log), "sussurro dal sensore \"Last request whispered\" dell'Echo")
        await wait_for(lambda: os.path.getsize(s.play) > before, 10); await asyncio.sleep(1.5)
        b_peak = peak(s.play, before)
        check(0 < b_peak < a_peak, f"risposta sussurrata più bassa: picco {b_peak} contro {a_peak}")
    finally:
        s.close()
        if FAILED:
            print("--- bridge.log ---\n" + read(s.bridge_log)[-3000:])
        shutil.rmtree(s.dir, ignore_errors=True)


def net(state):
    import re
    m = re.search(r"^net (\S+) ", read(os.path.join(state, "arbitration")), re.M)
    return m.group(1) if m else None


async def phase_c():
    print("== C. due Echo: entrano nella stessa rete di arbitraggio passando dal bridge (tag, come con Home Assistant)")
    arb = ["-a", "28990", "-z", "0", "-o", "0", "-L"]
    env = {"HASSMIC_ARB_SCALE": "0.1", "HASSMIC_KIOSK_PORT": "28991"}
    k, l = Setup(16991, 18144, False), Setup(16992, 18144, False)
    try:
        k.start_echo("Echo Cucina", arb, {**env, "HASSMIC_TEST_SCORE": "500"})
        l.start_echo("Echo Sala", arb, {**env, "HASSMIC_TEST_SCORE": "900"})
        await asyncio.sleep(1.5)
        k.start_bridge(hosts="127.0.0.1:16991,127.0.0.1:16992")
        check(await wait_for(lambda: read(k.bridge_log).count("collegato a") == 2), "il bridge si collega a entrambi")
        ok = await wait_for(lambda: net(k.echo_state) and net(k.echo_state) == net(l.echo_state), 40)
        both = read(k.echo_log) + read(l.echo_log)
        check(ok, f"stessa rete di arbitraggio: {net(k.echo_state)} / {net(l.echo_state)}")
        check("confirmed by Home Assistant" in both, "chiave passata tra Echo con la conferma del bridge (tag)")
    finally:
        k.close(); l.close()
        if FAILED:
            print("--- bridge.log ---\n" + read(k.bridge_log)[-2500:])
            print("--- cucina ---\n" + read(k.echo_log)[-2000:]); print("--- sala ---\n" + read(l.echo_log)[-2000:])
        shutil.rmtree(k.dir, ignore_errors=True); shutil.rmtree(l.dir, ignore_errors=True)


async def phase_d():
    print("== D. agente lento (35 s, oltre il limite di 30 s di hassmic)")
    s = Setup(16975, 18154, False)
    try:
        s.start_fakes(slow=35, FAKE_RATE="24000"); s.start_echo(); await asyncio.sleep(1.5); s.start_bridge(FOLLOWUP="0")
        check(await wait_for(lambda: "collegato a" in read(s.bridge_log)), "collegato")
        s.wake()
        check(await wait_for(lambda: "fine risposta (2 frasi)" in read(s.bridge_log), 60), "risposta arrivata dopo 35 s")
        check("tengo viva la richiesta" in read(s.bridge_log), "keepalive attivato")
        check("WAV 24000 Hz" in read(s.echo_log), "il silenzio d'attesa ha già la frequenza della voce")
        check("pipeline timeout" not in read(s.echo_log), "l'Echo non ha abbandonato la richiesta")
    finally:
        s.close()
        if FAILED:
            print("--- bridge.log ---\n" + read(s.bridge_log)[-2500:]); print("--- echo ---\n" + read(s.echo_log)[-2000:])
        shutil.rmtree(s.dir, ignore_errors=True)


async def phase_d2():
    print("== D2. l'agente dice \"Cerco sul web.\" e poi il tool lavora per 35 s: la risposta arriva lo stesso")
    s = Setup(16979, 18158, False)
    try:
        s.start_fakes(FAKE_TOOL="35"); s.start_echo(); await asyncio.sleep(1.5); s.start_bridge(FOLLOWUP="0")
        check(await wait_for(lambda: "collegato a" in read(s.bridge_log)), "collegato")
        s.wake()
        check(await wait_for(lambda: "risposta: Cerco sul web." in read(s.bridge_log), 20), "la prima frase è detta subito")
        check(await wait_for(lambda: "fine risposta (3 frasi)" in read(s.bridge_log), 50), "risposta arrivata dopo 35 s di tool")
        check("nothing came for" not in read(s.echo_log), "l'Echo non ha chiuso l'audio della risposta")
        check("interrotta dal client" not in read(s.fakes_log), "l'agente non è stato fermato")
        check(await wait_for(lambda: "speaking -> idle" in read(s.echo_log), 15), "e l'Echo l'ha suonata fino alla fine")
    finally:
        s.close()
        if FAILED:
            print("--- bridge.log ---\n" + read(s.bridge_log)[-2500:]); print("--- echo ---\n" + read(s.echo_log)[-2500:])
        shutil.rmtree(s.dir, ignore_errors=True)


async def phase_e():
    print("== E. musica da un URL come quello di YouTube (Opus/WebM): conversione, pausa per voce e annunci, ripresa")
    import functools, http.server, json as js, threading, urllib.request
    www = tempfile.mkdtemp(); seen = []
    for name, secs in (("song.webm", 40), ("short.webm", 3)):
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"sine=frequency=330:duration={secs}",
                        "-ac", "2", "-c:a", "libopus", "-b:a", "96k", os.path.join(www, name)], check=True)
    class H(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **k): super().__init__(*a, directory=www, **k)
        def do_GET(self): seen.append(self.headers.get("X-Test")); super().do_GET()
        def log_message(self, *a): pass
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 18310), H)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    s = Setup(16976, 18174, False)
    hooks = []
    async def hook(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        n = next((int(l.split(b":")[1]) for l in head.split(b"\r\n") if l.lower().startswith(b"content-length")), 0)
        hooks.append(js.loads(await reader.readexactly(n)))
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"); await writer.drain(); writer.close()
    hook_srv = await asyncio.start_server(hook, "127.0.0.1", 18311)

    def api(body):
        req = urllib.request.Request(f"http://127.0.0.1:{s.http_port}/api/music", data=js.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        return js.loads(urllib.request.urlopen(req, timeout=10).read())
    blog = lambda: read(s.bridge_log)
    elog = lambda: read(s.echo_log)
    try:
        s.start_fakes(); s.start_echo(); await asyncio.sleep(1.5)
        s.start_bridge(FOLLOWUP="0", SENDSPIN="0", EVENT_WEBHOOK="http://127.0.0.1:18311/hook")
        check(await wait_for(lambda: "collegato a" in blog()), "collegato")
        st = api({"url": "http://127.0.0.1:18310/song.webm", "title": "Canzone", "headers": {"X-Test": "yt"},
                  "artist": "Artista", "duration": "boh"})
        check(st.get("state") == "playing" and st.get("artist") == "Artista" and "duration" not in st, f"play: {st}")
        check(await wait_for(lambda: "media: MP3 44100 Hz x2" in elog(), 10), "l'Echo suona l'MP3 convertito dal bridge (sorgente Opus)")
        check(seen and seen[0] == "yt", f"gli headers della sorgente arrivano a ffmpeg: {seen}")

        await asyncio.sleep(4); s.wake()
        check(await wait_for(lambda: "musica interrotta per una richiesta" in blog(), 5), "\"Alexa\" mette in pausa la musica")
        check(await wait_for(lambda: "fine risposta" in blog(), 25), "la risposta arriva")
        check(await wait_for(lambda: blog().count('musica "Canzone" da ') >= 1, 15), "a risposta finita la musica riprende")
        import re
        pos = [int(x) for x in re.findall(r'musica "Canzone" da (\d+) s', blog())]
        check(pos and pos[0] >= 3, f"riprende dal punto in cui era: {pos} s")

        await asyncio.sleep(2)
        n = blog().count('musica "Canzone" da ')
        r = urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{s.http_port}/api/announce",
            data=js.dumps({"text": "La lavatrice ha finito."}).encode(), headers={"Content-Type": "application/json"}), timeout=60)
        check(js.loads(r.read()).get("played") is True, "annuncio durante la musica: riprodotto (non scartato)")
        check(await wait_for(lambda: blog().count('musica "Canzone" da ') > n, 10), "dopo l'annuncio la musica riprende")

        await asyncio.sleep(2); s.wake(); await asyncio.sleep(0.5)
        s.procs["echo"].send_signal(signal.SIGHUP)                       # "Alexa, stop"
        check(await wait_for(lambda: '"stop": musica in pausa' in blog(), 8), "\"Alexa, stop\": musica in pausa")
        n = blog().count('musica "Canzone" da '); await asyncio.sleep(5)
        check(blog().count('musica "Canzone" da ') == n and api({"action": "status"})["state"] == "paused",
              "dopo \"stop\" non riprende da sola")
        st = api({"action": "resume"})
        check(st["state"] == "playing" and await wait_for(lambda: blog().count('musica "Canzone" da ') > n, 5), f"resume dal tool: {st}")
        await asyncio.sleep(2)
        st = api({"action": "pause"}); await asyncio.sleep(4)
        check(st["state"] == "paused" and api({"action": "status"})["state"] == "paused", "pause dal tool: resta in pausa")
        st = api({"action": "stop"})
        check(st["state"] == "idle", f"stop dal tool: {st}")

        s.wake(); await asyncio.sleep(1.0)                               # l'agente avvia la musica mentre risponde
        st = api({"url": "http://127.0.0.1:18310/short.webm", "title": "Breve"})
        check(st["state"] == "interrupted" and "in coda, parte dopo la risposta" in blog(), f"play durante una richiesta: in coda ({st['state']})")
        check(await wait_for(lambda: 'musica "Breve"' in blog(), 30), "parte a risposta finita")
        check(await wait_for(lambda: "brano finito: Breve" in blog(), 20), "fine del brano riconosciuta")
        check(api({"action": "status"})["state"] == "idle", "dopo la fine: nessuna musica")
        check(await wait_for(lambda: any(h.get("type") == "music" and h.get("event") == "finished" and h.get("title") == "Breve"
                                         for h in hooks), 5), "webhook: evento \"finished\" per il tool musica")
        api({"url": "http://127.0.0.1:18310/manca.webm", "title": "Sparito"})
        check(await wait_for(lambda: "musica non riproducibile" in blog(), 15), "sorgente che non si apre: errore nel log")
        check(await wait_for(lambda: any(h.get("event") == "error" and h.get("title") == "Sparito" for h in hooks), 5),
              "webhook: evento \"error\"")
        check(api({"action": "status"})["state"] == "idle", "dopo l'errore: nessuna musica")
    finally:
        s.close(); httpd.shutdown(); hook_srv.close()
        if FAILED:
            print("--- bridge.log ---\n" + read(s.bridge_log)[-4000:]); print("--- echo ---\n" + read(s.echo_log)[-3000:])
        shutil.rmtree(s.dir, ignore_errors=True); shutil.rmtree(www, ignore_errors=True)


async def phase_f():
    print("== F. musica via Sendspin: l'Echo la abbassa per voce e annunci senza interromperla (come Alexa)")
    import functools, http.server, json as js, re, threading, urllib.request
    www = tempfile.mkdtemp()
    for name, secs in (("song.webm", 90), ("short.webm", 3)):
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"sine=frequency=330:duration={secs}",
                        "-ac", "2", "-c:a", "libopus", "-b:a", "96k", os.path.join(www, name)], check=True)
    class H(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **k): super().__init__(*a, directory=www, **k)
        def log_message(self, *a): pass
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 18320), H)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    s = Setup(16977, 18184, False)
    music = os.path.join(s.dir, "music.raw")
    def api(path, body=None):
        req = urllib.request.Request(f"http://127.0.0.1:{s.http_port}{path}", data=js.dumps(body).encode() if body else None,
                                     headers={"Content-Type": "application/json"})
        return js.loads(urllib.request.urlopen(req, timeout=60).read())
    blog, elog = (lambda: read(s.bridge_log)), (lambda: read(s.echo_log))
    msize = lambda: os.path.getsize(music) if os.path.exists(music) else 0
    def levels(start):                                   # RMS per 100 ms della musica scritta dall'Echo da start in poi
        d = np.fromfile(music, dtype="<i2")[start // 2:].astype(float)
        n = len(d) // 9600
        return np.sqrt((d[:n * 9600].reshape(n, 9600) ** 2).mean(axis=1)) if n else np.array([])
    def ducked(start):                                   # abbassata (sotto metà) ma mai muta, e poi di nuovo piena
        lv = levels(start)
        if len(lv) < 5: return False
        full = lv.max()
        return lv.min() > 0.02 * full and lv.min() < 0.5 * full and lv[-1] > 0.8 * full
    br = dict(FOLLOWUP="0", SENDSPIN_ECHO_PORT="16978", SENDSPIN_SERVER_PORT="18927")
    try:
        s.start_fakes(); s.start_echo(extra=("-z", "16978"), env={"HASSMIC_MUSIC": music, "HASSMIC_OUTPUT_LATENCY_MS": "0"})
        await asyncio.sleep(1.5); s.start_bridge(**br)
        check(await wait_for(lambda: "lettore Sendspin abbinato" in blog(), 25), "abbinato al lettore Sendspin con il token dell'Echo")
        st = api("/api/music", {"url": "http://127.0.0.1:18320/song.webm", "title": "Canzone"})
        check(st.get("backend") == "sendspin" and st["state"] == "playing", f"play via Sendspin: {st}")
        check(await wait_for(lambda: "sendspin: stream start" in elog() and msize() > 96000, 15), "l'Echo riceve la musica dal suo lettore Sendspin")

        await asyncio.sleep(2); m0 = msize(); s.wake()
        check(await wait_for(lambda: "fine risposta" in blog(), 25), "la risposta arriva")
        await asyncio.sleep(3)
        lv = levels(m0)
        print("     livelli dopo \"Alexa\" (ogni 0,5 s):", [int(x) for x in lv[::5]], flush=True)
        check(ducked(m0), f"\"Alexa\": musica abbassata (livello {lv.min():.0f} contro {lv.max():.0f}), mai muta, poi di nuovo piena")
        check("musica interrotta" not in blog() and api("/api/music")["state"] == "playing", "lo stato resta \"playing\"")

        await asyncio.sleep(1); m0 = msize()
        r = api("/api/announce", {"text": "La lavatrice ha finito."})
        check(r.get("played") is True, "annuncio sopra la musica: riprodotto")
        await asyncio.sleep(2)
        lv = levels(m0)
        check(ducked(m0) and api("/api/music")["state"] == "playing",
              f"durante l'annuncio la musica si abbassa e continua (livello {lv.min():.0f} contro {lv.max():.0f})")

        await asyncio.sleep(1); s.wake(); await asyncio.sleep(0.5); s.procs["echo"].send_signal(signal.SIGHUP)   # "Alexa, stop"
        check(await wait_for(lambda: "pausa dall'Echo" in blog() and api("/api/music")["state"] == "paused", 8), "\"Alexa, stop\": in pausa")
        n = blog().count("fine risposta") + blog().count("non hai detto niente")
        await wait_for(lambda: blog().count("fine risposta") + blog().count("non hai detto niente") > n, 25)   # la richiesta finisce
        await asyncio.sleep(2)
        s.procs["echo"].send_signal(signal.SIGUSR2)                              # tasto azione
        check(await wait_for(lambda: "ripresa dall'Echo" in blog() and api("/api/music")["state"] == "playing", 8),
              "il tasto azione la riprende")
        pos = api("/api/music")["position"]
        check(pos >= 3, f"riprende dal punto in cui era: {pos} s")
        check(api("/api/music", {"action": "stop"})["state"] == "idle", "stop dal tool")
        api("/api/music", {"url": "http://127.0.0.1:18320/short.webm", "title": "Breve"})
        check(await wait_for(lambda: "brano finito: Breve" in blog(), 20) and api("/api/music")["state"] == "idle",
              "fine del brano riconosciuta")
        api("/api/music", {"url": "http://127.0.0.1:18320/manca.webm", "title": "Sparito"})
        check(await wait_for(lambda: "musica non riproducibile" in blog(), 15) and api("/api/music")["state"] == "idle",
              "sorgente che non si apre: errore")

        check(api("/api/music")["reason"] == "error", "idle con il motivo: error")
        api("/api/music", {"url": "http://127.0.0.1:18320/song.webm", "title": "Canzone"}); await asyncio.sleep(4)
        s.wake(); await asyncio.sleep(0.5); s.procs["echo"].send_signal(signal.SIGHUP)                        # "Alexa, stop"
        check(await wait_for(lambda: api("/api/music").get("paused_by") == "echo", 8), "\"Alexa, stop\": paused_by echo")
        s.stop("bridge"); open(s.bridge_log, "w").close(); s.start_bridge(**br)
        check(await wait_for(lambda: "lettore Sendspin collegato" in blog(), 25), "riavvio del bridge: abbinamento salvato, nessun nuovo abbinamento")
        await asyncio.sleep(2); st = api("/api/music"); m0 = msize()
        check(st["state"] == "paused" and st["title"] == "Canzone" and st["position"] >= 2 and "musica \"" not in blog(),
              f"dopo il riavvio resta in pausa, non riparte e non risulta finita: {st}")
        api("/api/music", {"action": "resume"})
        check(await wait_for(lambda: msize() > m0 + 96000, 15) and api("/api/music")["state"] == "playing", "e si può riprendere")
        for p in subprocess.run(["pgrep", "-P", str(s.procs["bridge"].pid), "ffmpeg"], capture_output=True, text=True).stdout.split():
            os.kill(int(p), signal.SIGTERM)                                       # come systemd quando ferma il servizio
        check(await wait_for(lambda: api("/api/music").get("paused_by") == "restart", 5) and "non riproducibile" not in blog(),
              "ffmpeg fermato dal sistema: in pausa, nessun errore")
        api("/api/music", {"action": "stop"})
        s.stop("bridge"); open(s.bridge_log, "w").close(); s.start_bridge(**br); await wait_for(lambda: "Sendspin collegato" in blog(), 25)
        st = api("/api/music"); check(st["state"] == "idle" and st["reason"] is None, f"fermata dal tool: dopo il riavvio niente: {st}")

        s.stop("fakes"); s.start_fakes(FAKE_HEARD="Alexa, stop."); await asyncio.sleep(1)      # l'Echo non riconosce "stop" da solo
        api("/api/music", {"url": "http://127.0.0.1:18320/song.webm", "title": "Canzone"}); await asyncio.sleep(3)
        n = read(s.fakes_log).count("llm: messages"); s.wake()
        check(await wait_for(lambda: api("/api/music")["state"] == "paused", 20), "\"stop\" capito solo dalla trascrizione: musica in pausa")
        await asyncio.sleep(2); check(read(s.fakes_log).count("llm: messages") == n, "e l'agente non riceve \"stop\"")
    finally:
        s.close(); httpd.shutdown()
        if FAILED:
            print("--- bridge.log ---\n" + read(s.bridge_log)[-4000:]); print("--- echo ---\n" + read(s.echo_log)[-4000:])
        shutil.rmtree(s.dir, ignore_errors=True); shutil.rmtree(www, ignore_errors=True)


async def phase_g():
    print("== G. sveglie, promemoria, salvataggio su disco, notifiche, \"tutti\", sleep della musica, modalità notte")
    import datetime as dtm, functools, http.server, json as js, threading, urllib.request
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Europe/Rome")
    www = tempfile.mkdtemp()
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=330:duration=60",
                    "-ac", "2", "-c:a", "libopus", "-b:a", "96k", os.path.join(www, "song.webm")], check=True)
    class H(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **k): super().__init__(*a, directory=www, **k)
        def log_message(self, *a): pass
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 18330), H)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    s = Setup(16979, 18194, False)
    def api(path, body=None, method=None):
        req = urllib.request.Request(f"http://127.0.0.1:{s.http_port}{path}", data=js.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json"}, method=method)
        try:
            return js.loads(urllib.request.urlopen(req, timeout=90).read())
        except urllib.error.HTTPError as e:
            return {"http": e.code, **js.loads(e.read() or b"{}")}
    blog, elog = (lambda: read(s.bridge_log)), (lambda: read(s.echo_log))
    br = dict(FOLLOWUP="0", SENDSPIN="0")
    def ent(oid):
        st = api("/api/echos?entities=1")[0]
        return next((e.get("state", {}).get("state") for e in st["entities"] if e["id"] == oid), None)
    try:
        s.start_fakes(); s.start_echo(); await asyncio.sleep(1.5); s.start_bridge(**br)
        check(await wait_for(lambda: "collegato a" in blog()), "collegato")

        # sveglia al prossimo minuto, giorno preciso
        nxt = (dtm.datetime.now(TZ) + dtm.timedelta(minutes=1)).replace(second=0, microsecond=0)
        r = api("/api/alarms", {"action": "set", "time": nxt.strftime("%H:%M"), "date": nxt.date().isoformat(), "name": "Sveglia test"})
        check(r.get("alarms") and r["alarms"][0]["next"] == nxt.strftime("%Y-%m-%d %H:%M"), f"sveglia impostata: {r}")
        r = api("/api/alarms", {"action": "set", "time": "07:00", "days": "feriali", "name": "Lavoro"})
        nday = dtm.date.fromisoformat(r["alarms"][0]["next"][:10]) if r.get("alarms") else None
        check(nday is not None and nday.weekday() < 5 and r["alarms"][0]["days"] == [0, 1, 2, 3, 4], f"sveglia ricorrente nei feriali: {r}")
        check(api("/api/alarms", {"action": "set", "time": "25:00"}).get("http") == 400, "orario non valido: errore 400")

        # promemoria in 3 s, e uno durante "non disturbare"
        before = os.path.getsize(s.play)
        r = api("/api/reminders", {"text": "chiamare Marco", "in_minutes": 0.05})
        check(r.get("reminders"), f"promemoria impostato: {r}")
        check(await wait_for(lambda: "promemoria detto: chiamare Marco" in blog(), 15) and os.path.getsize(s.play) > before,
              "promemoria detto dall'Echo all'ora giusta")
        check(api("/api/reminders?action=list")["reminders"] == [], "promemoria singolo: tolto dopo averlo detto")
        await mcp_call(s.http_port, "set_entity", {"entity": "do_not_disturb", "value": "on"}); await asyncio.sleep(0.5)
        await mcp_call(s.http_port, "set_reminder", {"text": "bere acqua", "in_minutes": 0.05})
        await asyncio.sleep(6)
        check("promemoria detto: bere acqua" not in blog(), "con \"non disturbare\" il promemoria aspetta")
        await mcp_call(s.http_port, "set_entity", {"entity": "do_not_disturb", "value": "off"})
        check(await wait_for(lambda: "promemoria detto: bere acqua" in blog(), 15), "finito \"non disturbare\", il promemoria viene detto")

        # notifiche
        r = api("/api/notify", {"text": "Il backup è finito", "source": "backup"})
        check(len(r.get("notifications", [])) == 1, f"notifica lasciata: {r}")
        check(api("/api/echos")[0]["notifications"] == 1, "l'Echo ha 1 notifica in attesa")
        r = await mcp_call(s.http_port, "read_notifications")
        check(r.get("notifications") and r["notifications"][0]["text"] == "Il backup è finito" and r.get("cleared"),
              f"l'agente legge le notifiche: {r}")
        check(api("/api/notify?action=list")["notifications"] == [], "lette: nessuna notifica in attesa")

        # tutti
        r = api("/api/announce", {"text": "La cena è pronta", "echo": "all"})
        check(r.get("all") and r["results"][0]["played"] is True, f"annuncio a tutti: {r}")
        r = api("/api/timers", {"action": "start", "seconds": 600, "name": "pasta", "echo": "tutti"})
        check(r.get("all") and r["results"][0]["timers"][0]["name"] == "pasta", f"timer su tutti: {r}")

        # sveglia al minuto (impostata all'inizio)
        check(await wait_for(lambda: "timer finished: Sveglia test" in elog(), 75), "la sveglia suona all'ora impostata")
        check(all(a["name"] != "Sveglia test" for a in api("/api/alarms?action=list")["alarms"]), "sveglia singola: tolta dopo aver suonato")

        # salvataggio su disco: riavvio del bridge
        api("/api/reminders", {"text": "riunione", "in_minutes": 120})
        s.stop("bridge"); open(s.bridge_log, "w").close(); s.start_bridge(**br)
        check(await wait_for(lambda: "collegato a" in blog()), "riavvio del bridge")
        st = api("/api/echos")[0]
        check([t["name"] for t in st["timers"]] == ["pasta"] and [a["name"] for a in st["alarms"]] == ["Lavoro"]
              and [r["text"] for r in st["reminders"]] == ["riunione"], f"dopo il riavvio: timer, sveglie e promemoria ci sono ancora")
        n = elog().count("timer started: pasta")
        check(n >= 2, "il timer è di nuovo sull'Echo dopo il riavvio")
        api("/api/timers", {"action": "start", "seconds": 3, "name": "breve"})
        s.stop("bridge"); await asyncio.sleep(5); open(s.bridge_log, "w").close(); s.start_bridge(**br)
        check(await wait_for(lambda: "timer finished: breve" in elog(), 20), "timer scaduto a bridge spento: suona appena torna")
        api("/api/timers", {"action": "cancel", "all": True}); api("/api/alarms", {"action": "cancel", "all": True})
        api("/api/reminders", {"action": "cancel", "all": True})

        # sleep della musica (dal media player: SENDSPIN=0 qui)
        check(api("/api/volume", {"level": 50})["volume"] == 50 and await wait_for(lambda: api("/api/volume")["volume"] == 50, 5),
              "REST volume: impostato e letto")
        check(api("/api/volume", {"step": 10})["volume"] == 60 and await wait_for(lambda: api("/api/volume")["volume"] == 60, 5),
              "REST volume: alzato di 10")
        r = api("/api/volume", {"level": 150})
        check("0 a 100" in r.get("error", ""), f"REST volume: 150 rifiutato: {r}")
        api("/api/music", {"url": "http://127.0.0.1:18330/song.webm", "title": "Ninna nanna"})
        await asyncio.sleep(2)
        r = await mcp_call(s.http_port, "music_sleep", {"minutes": 0.1, "fade": 3})
        check(r.get("sleep") and r["sleep"]["seconds_left"] <= 6, f"sleep impostato: {r.get('sleep')}")
        check(await wait_for(lambda: "sleep: musica fermata" in blog(), 15), "allo scadere la musica si abbassa e si ferma")
        check("sleep: la musica si abbassa" in blog(), "prima si abbassa piano")
        await asyncio.sleep(1)
        e0 = api("/api/echos")[0]
        check(e0["music"]["state"] == "idle" and abs((e0.get("volume") or 0) - 0.6) < 0.02, f"musica ferma, volume di nuovo a 60: {e0.get('volume')}")

        # modalità notte: fascia che contiene adesso
        s.stop("bridge"); open(s.bridge_log, "w").close()
        now = dtm.datetime.now(TZ)
        s.start_bridge(**br, NIGHT_START=(now - dtm.timedelta(minutes=5)).strftime("%H:%M"),
                       NIGHT_END=(now + dtm.timedelta(minutes=30)).strftime("%H:%M"), NIGHT_VOLUME="15")
        check(await wait_for(lambda: "modalità notte attiva" in blog(), 15), "modalità notte attiva nella fascia")
        await asyncio.sleep(1)
        check(ent("do_not_disturb") is True and abs((api("/api/echos")[0].get("volume") or 0) - 0.15) < 0.02,
              "di notte: non disturbare acceso e volume a 15")
        r = api("/api/night", {"action": "off"})
        check(r.get("mode") == "off" and await wait_for(lambda: "modalità notte finita" in blog(), 5), f"spenta a mano: {r}")
        await asyncio.sleep(1)
        check(ent("do_not_disturb") is False and abs((api("/api/echos")[0].get("volume") or 0) - 0.6) < 0.02,
              "non disturbare spento e volume di nuovo a 60")
    finally:
        s.close(); httpd.shutdown()
        if FAILED:
            print("--- bridge.log ---\n" + read(s.bridge_log)[-4000:]); print("--- echo ---\n" + read(s.echo_log)[-3000:])
        shutil.rmtree(s.dir, ignore_errors=True); shutil.rmtree(www, ignore_errors=True)


async def phase_h():
    print("== H. \"Alexa, stop\" ferma l'agente: generazione e tool in corso")
    import json as js
    s = Setup(16980, 18204, False)
    hooks = []
    async def hook(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        n = next((int(l.split(b":")[1]) for l in head.split(b"\r\n") if l.lower().startswith(b"content-length")), 0)
        hooks.append(js.loads(await reader.readexactly(n)))
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"); await writer.drain(); writer.close()
    hook_srv = await asyncio.start_server(hook, "127.0.0.1", 18312)
    blog, flog = (lambda: read(s.bridge_log)), (lambda: read(s.fakes_log))
    asked, cut = (lambda: flog().count("llm: messages")), (lambda: flog().count("llm: interrotta"))
    cancelled = lambda: [h for h in hooks if h.get("event") == "cancelled"]
    try:
        s.start_fakes(slow=25); s.start_echo(); await asyncio.sleep(1.5)
        s.start_bridge(FOLLOWUP="0", SENDSPIN="0", KEEPALIVE_S="3", LLM_CHAT_HEADER="X-Conversation-Id",
                       EVENT_WEBHOOK="http://127.0.0.1:18312/hook")
        check(await wait_for(lambda: "collegato a" in blog()), "collegato")
        s.wake(); check(await wait_for(lambda: asked() == 1, 20), "l'agente lavora")
        await asyncio.sleep(1); s.wake(); await asyncio.sleep(0.5); s.procs["echo"].send_signal(signal.SIGHUP)
        check(await wait_for(lambda: cut() == 1, 4), "\"Alexa, stop\" mentre pensa: connessione all'agente chiusa")
        check(await wait_for(lambda: "llm: DELETE /v1/stream?conv_id=" in flog(), 3), "e DELETE /v1/stream con X-Conversation-Id")
        check(await wait_for(lambda: len(cancelled()) == 1, 3) and "che tempo fa" in cancelled()[0]["text"], f"webhook: {cancelled()}")
        await asyncio.sleep(3); check(asked() == 1, "\"stop\" non diventa una nuova richiesta")

        s.wake(); check(await wait_for(lambda: blog().count("tengo viva la richiesta") == 1, 25), "agente lento: l'Echo è già in risposta")
        await asyncio.sleep(1.5); s.procs["echo"].send_signal(signal.SIGHUP)              # solo "stop", senza una nuova richiesta
        check(await wait_for(lambda: cut() == 2, 6), "\"stop\" mentre l'Echo riproduce la risposta: agente fermato")
        check("risposta tagliata sull'Echo" in blog(), "riconosciuto dall'audio chiuso")
        await asyncio.sleep(1); s.wake(); check(await wait_for(lambda: asked() == 3, 20), "e la richiesta dopo funziona")
    finally:
        s.close(); hook_srv.close()
        if FAILED:
            print("--- bridge.log ---\n" + blog()[-3500:]); print("--- fakes ---\n" + flog()[-1500:]); print("--- echo ---\n" + read(s.echo_log)[-3500:])
        shutil.rmtree(s.dir, ignore_errors=True)


async def phase_i():
    print("== I. lo schermo: titolo, copertina, barra del tempo e spostamento, con hassmic che ha lo schermo")
    import http.server, io, json as js, re, threading, urllib.request
    from PIL import Image
    colors = {"rossa": (200, 30, 30), "verde": (30, 170, 40), "blu": (30, 40, 200)}
    www = tempfile.mkdtemp()
    for name, secs in (("song.webm", 60), ("short.webm", 3)):
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"sine=frequency=330:duration={secs}",
                        "-ac", "2", "-c:a", "libopus", "-b:a", "96k", os.path.join(www, name)], check=True)
    class H(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **k): super().__init__(*a, directory=www, **k)
        def log_message(self, *a): pass
        def do_GET(self):
            name = self.path.strip("/").split(".")[0]
            if name.startswith("tardi-"):
                time.sleep(4); name = name[6:]
            if name in colors:                           # 16:9 come le miniature di YouTube, con i bordi gialli da tagliare
                im = Image.new("RGB", (640, 360), (240, 220, 0)); im.paste(colors[name], (140, 0, 500, 360))
                b = io.BytesIO(); im.save(b, "PNG"); b = b.getvalue()
            elif name == "enorme":
                b = b"x" * 6_000_000
            else:
                return super().do_GET()
            try:
                self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
            except OSError:
                pass
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 18330), H)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    s = Setup(16987, 18194, False)
    ui, fifo = os.path.join(s.dir, "ui.log"), os.path.join(s.dir, "ui.fifo"); os.mkfifo(fifo)
    runner = os.path.join(s.dir, "ui.sh")
    open(runner, "w").write(f"#!/bin/sh\nexec {sys.executable} {HERE}/fake_ui.py {ui} {fifo}\n"); os.chmod(runner, 0o755)
    def api(path, body=None):
        req = urllib.request.Request(f"http://127.0.0.1:{s.http_port}{path}", data=js.dumps(body).encode() if body else None,
                                     headers={"Content-Type": "application/json"})
        return js.loads(urllib.request.urlopen(req, timeout=60).read())
    def said():                                          # quello che hassmic ha detto all'interfaccia dello schermo
        b, out, i = open(ui, "rb").read() if os.path.exists(ui) else b"", [], 0
        while (j := b.find(b"\n", i)) >= 0:
            line = b[i:j].decode("utf-8", "replace"); i = j + 1
            if m := re.fullmatch(r"(art|band) (\d+)", line):
                n = int(m[2]) * (4 if m[1] == "band" else 1)
                line = (m[1], b[i:i + n]); i += n
            out.append(line)
        return out
    def last(kind):
        return next((l for l in reversed(said()) if (l[0] if isinstance(l, tuple) else l.split(" ")[0]) == kind), None)
    title = lambda: (last("mt") or "mt ")[3:].split("\t")
    bar = lambda: [int(x) for x in (last("mp") or "mp 0 0 0 0").split(" ")[1:]]        # stato, posizione, durata, velocità
    def cover():                                         # il colore al centro e quello in alto a sinistra, None se non c'è
        a = last("art")
        if not a or not a[1]:
            return None
        im = Image.open(io.BytesIO(a[1])).convert("RGB"); near = lambda p: next((n for n, c in colors.items() if max(abs(x - y) for x, y in zip(p, c)) < 25), p)
        return im.size, near(im.getpixel((200, 200))), near(im.getpixel((5, 5)))
    def touch(cmd):
        with open(fifo, "w") as q: q.write(f"cmd {cmd}\n")
    whole = lambda name: ((400, 400), name, name)
    src = "http://127.0.0.1:18330/"
    song = {"url": src + "song.webm", "title": "Canzone", "artist": "Artista", "album": "Disco", "duration": 60}
    blog = lambda: read(s.bridge_log)
    local = "import runpy, echobridge.cover as k; f = k.public; k.public = lambda ip: ip == '127.0.0.1' or f(ip); runpy.run_module('echobridge', run_name='__main__')"
    br = dict(run=("-c", local), FOLLOWUP="0", SENDSPIN_ECHO_PORT="16988", SENDSPIN_SERVER_PORT="18937")      # le copertine del test sono su 127.0.0.1
    try:
        s.start_fakes()
        s.start_echo("Echo Show", ("-z", "16988"), {"HASSMIC_MUSIC": os.path.join(s.dir, "music.raw"), "HASSMIC_OUTPUT_LATENCY_MS": "0",
                                                    "HASSMIC_SCREEN": runner}, HOST_BIN + "-screen")
        await asyncio.sleep(1.5); s.start_bridge(**br)
        check(await wait_for(lambda: "lettore Sendspin abbinato" in blog(), 25), "Echo con lo schermo abbinato")
        st = api("/api/music", {**song, "image": src + "rossa.png"})
        check(all(st.get(k) == v for k, v in (("artist", "Artista"), ("album", "Disco"), ("duration", 60), ("image", src + "rossa.png"))), f"lo stato ha i campi nuovi: {st}")
        check(await wait_for(lambda: title() == ["Canzone", "Artista", "Disco"], 10), f"titolo, artista, album: {title()}")
        check(await wait_for(lambda: bar()[0] == 1 and bar()[2:] == [60000, 1000] and bar()[1] < 1500, 5), f"la barra parte dall'inizio: {bar()}")
        check(await wait_for(lambda: cover() == whole("rossa"), 8), f"copertina 400x400 dal centro, senza bordi: {cover()}")
        check("seek" in last("mc") and "next" not in last("mc") and "previous" not in last("mc"), f"comandi: {last('mc')}")

        await asyncio.sleep(3); touch("pause")
        check(await wait_for(lambda: api("/api/music")["state"] == "paused", 5), "pausa dallo schermo")
        await asyncio.sleep(1.5); p = api("/api/music")["position"]
        check(bar()[0] == 2 and abs(bar()[1] / 1000 - p) < 1.1 and p >= 2, f"in pausa la barra resta dov'è, e per l'Echo non è finita: {bar()}, {p} s")
        touch("seek 30000")
        check(await wait_for(lambda: bar()[:2] == [2, 30000], 5) and api("/api/music")["position"] == 30 and api("/api/music")["state"] == "paused",
              f"spostata in pausa: resta in pausa a 30 s: {bar()}")
        touch("play")
        check(await wait_for(lambda: bar()[0] == 1 and 29000 <= bar()[1] <= 32000, 10), f"riprende da lì: {bar()}")
        await asyncio.sleep(1); n = len(said()); touch("seek 45000")
        check(await wait_for(lambda: bar()[0] == 1 and 44000 <= bar()[1] <= 47000, 10), f"spostata mentre suona: {bar()}")
        jumped = [l for l in said()[n:] if isinstance(l, str) and l.startswith("mp ") and not 29000 <= int(l.split(" ")[2]) <= 47000]
        check(not jumped, f"senza tornare a zero: {jumped}")
        check(44 <= api("/api/music")["position"] <= 48 and cover() == whole("rossa"), "posizione giusta nello stato, copertina ancora lì")
        for ms in (10000, 20000, 15000): touch(f"seek {ms}"); await asyncio.sleep(0.15)
        check(await wait_for(lambda: bar()[0] == 1 and 14000 <= bar()[1] <= 17000, 10), f"più spostamenti di fila: vale l'ultimo: {bar()}")

        touch("volume 35")
        check(await wait_for(lambda: api("/api/volume")["volume"] == 35, 5), f"volume dallo schermo uguale a /api/volume: {api('/api/volume')}")
        api("/api/volume", {"level": 60})
        check(await wait_for(lambda: last("mc").split(" ")[1] == "60", 5), f"e viceversa: {last('mc')}")

        api("/api/music", {**song, "title": "Lenta", "image": src + "tardi-verde.png"})                  # arriva dopo 4 s
        check(await wait_for(lambda: title()[0] == "Lenta" and bar()[0] == 1, 10), "brano nuovo: suona senza aspettare la copertina")
        check(await wait_for(lambda: cover() is None, 3), "e quella di prima non resta")
        n = len(said()); api("/api/music", {**song, "title": "Terza", "image": src + "blu.png"})
        check(await wait_for(lambda: title()[0] == "Terza" and cover() == whole("blu"), 10), "la copertina del brano dopo")
        await asyncio.sleep(5)
        greens = [l for l in said()[n:] if l[0] == "art" and l[1] and Image.open(io.BytesIO(l[1])).convert("RGB").getpixel((200, 200))[1] > 120]
        check(cover() == whole("blu") and not greens, "quella arrivata tardi è scartata")

        for name, image, why in (("Manca", src + "manca.png", "HTTP 404"), ("Enorme", src + "enorme.png", "più di 5 MB"),
                                 ("Privata", "http://192.168.1.1/x.png", "indirizzo non pubblico")):
            api("/api/music", {**song, "title": name, "image": image})
            check(await wait_for(lambda: title()[0] == name and why in blog(), 10) and cover() is None and api("/api/music")["state"] == "playing",
                  f"copertina rifiutata ({why}): suona lo stesso")

        api("/api/music", {"url": src + "song.webm", "title": "Radio", "live": True, "image": src + "rossa.png", "duration": 60})
        check(await wait_for(lambda: title() == ["Radio", "", ""] and bar()[0] == 1 and bar()[1] < 500 and bar()[2] == 0, 10), f"radio: niente barra: {title()} {bar()}")
        check(await wait_for(lambda: "seek" not in last("mc"), 5), "né spostamento")
        check(await wait_for(lambda: cover() is not None, 8) and cover()[1] == "rossa" and cover()[2] not in colors, f"logo intero su sfondo neutro: {cover()}")
        api("/api/music", {"action": "pause"}); await asyncio.sleep(1.5)
        check(bar()[0] == 2, f"radio in pausa: non è finita: {bar()}")

        api("/api/music", {"url": src + "song.webm", "title": "Vecchia richiesta"})
        check(await wait_for(lambda: title() == ["Vecchia richiesta", "", ""] and bar()[0] == 1 and bar()[2] == 0, 10) and cover() is None,
              f"solo url e title: {title()} {bar()}")
        api("/api/music", {"action": "stop"})
        check(await wait_for(lambda: title() == ["", "", ""], 2), "stop: schermo vuoto subito")

        api("/api/music", {"url": src + "short.webm", "title": "Breve", "duration": 3, "image": src + "verde.png"})
        check(await wait_for(lambda: "brano finito: Breve" in blog(), 15) and title()[0] == "Breve" and cover() == whole("verde"), "brano finito: per ora resta")
        api("/api/music", {**song, "image": src + "blu.png"}); n = len(said()); await asyncio.sleep(3)
        check(["", "", ""] not in [l[3:].split("\t") for l in said()[n:] if isinstance(l, str) and l.startswith("mt ")] and title()[0] == "Canzone",
              "il brano dopo arriva senza schermo vuoto in mezzo")
        touch("seek 60000")
        check(await wait_for(lambda: api("/api/music")["state"] == "idle", 10) and api("/api/music")["reason"] == "finished", f"trascinata fino in fondo: finita, non errore: {api('/api/music')}")
        await asyncio.sleep(6); held = title()[0]
        check(held == "Canzone" and await wait_for(lambda: title() == ["", "", ""] and cover() is None, 7), "senza altri brani lo schermo si svuota dopo 10 s")

        api("/api/music", {**song, "seek": 20, "image": src + "rossa.png"})
        check(await wait_for(lambda: bar()[0] == 1 and 19000 <= bar()[1] <= 22000, 10), f"play con seek: {bar()}")
        api("/api/music", {"action": "pause"}); await asyncio.sleep(1); p = api("/api/music")["position"]
        s.stop("bridge"); open(s.bridge_log, "w").close(); n = len(said()); s.start_bridge(**br)
        check(await wait_for(lambda: "lettore Sendspin collegato" in blog(), 25), "riavvio del bridge")
        new = lambda k: [l for l in said()[n:] if (l[0] if isinstance(l, tuple) else l.split(" ")[0]) == k]
        check(await wait_for(lambda: new("mt") and title()[0] == "Canzone" and bar()[0] == 2 and abs(bar()[1] / 1000 - p) < 1.1 and new("art") and cover() == whole("rossa"), 8),
              f"il brano in pausa torna sullo schermo: {title()} {bar()}")
        touch("play")
        check(await wait_for(lambda: api("/api/music")["state"] == "playing" and bar()[0] == 1, 10), "e si riprende dal touch")
        check("Traceback" not in blog() and "ERROR" not in blog(), "nessun errore nel log")
    finally:
        s.close(); httpd.shutdown()
        if FAILED:
            print("--- bridge.log ---\n" + read(s.bridge_log)[-5000:]); print("--- echo ---\n" + read(s.echo_log)[-1500:])
            print("--- schermo ---\n" + "\n".join(l for l in said()[-60:] if isinstance(l, str)))
        shutil.rmtree(s.dir, ignore_errors=True); shutil.rmtree(www, ignore_errors=True)


class MuteSource:
    """Sorgente che dopo i primi secondi ammutolisce senza chiudere la connessione. Percorsi:
    /una/song.webm: file con Range, al ricollegamento va avanti; /una/live.mp3: diretta senza lunghezza, idem;
    /muta/...: al ricollegamento risponde, ma non manda più niente; /breve/...: senza intoppi;
    /lenta/...: dopo i primi secondi manda l'audio a metà della velocità di ascolto."""

    def __init__(self, port):
        import http.server, threading
        self.www, self.asked = tempfile.mkdtemp(), []
        for name, secs, codec in (("song.webm", 120, ["-c:a", "libopus", "-b:a", "96k"]), ("live.mp3", 120, ["-b:a", "128k"]), ("short.mp3", 3, [])):
            subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"sine=frequency=330:duration={secs}", "-ac", "2",
                            *codec, os.path.join(self.www, name)], check=True)
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "anoisesrc=color=pink:amplitude=0.6:duration=60:sample_rate=48000",
                        "-ac", "2", "-c:a", "libopus", "-b:a", "96k", os.path.join(self.www, "rumore.webm")], check=True)
        me = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a): pass

            def do_GET(self):
                mode, name = self.path.split("?")[0].strip("/").split("/")
                data = open(os.path.join(me.www, name), "rb").read()
                at = int((self.headers.get("Range") or "bytes=0-").split("=")[1].split("-")[0])
                me.asked.append((mode, name, at)); again = sum(a[:2] == (mode, name) for a in me.asked) > 1
                few = len(data) // 120 * 6                               # 6 s di audio
                if name.startswith("live"):
                    self.send_response(200)
                    data, at = data[few if again else 0:], 0             # una diretta va avanti, non ricomincia
                else:
                    self.send_response(206); self.send_header("Content-Length", str(len(data) - at))
                    self.send_header("Content-Range", f"bytes {at}-{len(data) - 1}/{len(data)}")
                self.end_headers()
                stop = len(data) if mode == "breve" or again and mode == "una" else at if again else at + few
                try:
                    self.wfile.write(data[at:stop]); self.wfile.flush()
                    while mode == "lenta" and stop < len(data):
                        time.sleep(0.2)
                        at, stop = stop, stop + len(data) // 120 // 10
                        self.wfile.write(data[at:stop]); self.wfile.flush()
                    if stop < len(data):
                        time.sleep(300)
                except OSError:
                    pass
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", port), H); self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{port}/"

    def close(self):
        self.httpd.shutdown(); shutil.rmtree(self.www, ignore_errors=True)


async def mute_hook(port, hooks):
    import json as js
    async def hook(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        n = next((int(l.split(b":")[1]) for l in head.split(b"\r\n") if l.lower().startswith(b"content-length")), 0)
        hooks.append(js.loads(await reader.readexactly(n)))
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"); await writer.drain(); writer.close()
    return await asyncio.start_server(hook, "127.0.0.1", port)


def http_json(port, path, body=None, **headers):
    import json as js, urllib.error, urllib.request
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=js.dumps(body).encode() if body else None,
                                 headers={"Content-Type": "application/json", **headers})
    try:
        return js.loads(urllib.request.urlopen(req, timeout=60).read())
    except urllib.error.HTTPError as e:
        return js.loads(e.read())


async def narrow_link(port, to, kbps):
    """Verso l'Echo passano solo kbps, come con un Wi-Fi scarso."""
    import socket
    async def serve(r, w):
        r2, w2 = await asyncio.open_connection("127.0.0.1", to)
        async def pump(a, b, rate=0):
            while d := await a.read(2048):
                await asyncio.sleep(len(d) * 8 / 1000 / rate if rate else 0)
                b.write(d); await b.drain()
        tasks = [asyncio.create_task(pump(r, w2, kbps)), asyncio.create_task(pump(r2, w))]
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for x in (*tasks, w, w2): x.cancel() if x in tasks else x.close()
    sock = socket.socket(); sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 16384); sock.bind(("127.0.0.1", port))
    return await asyncio.start_server(serve, sock=sock, limit=4096)


async def mute_setup(port, http_port, echo_port=None, **bridge):
    """Echo (con lo schermo, se Sendspin), bridge e webhook per le fasi J e K."""
    import json as js, urllib.request
    s, hooks = Setup(port, http_port, False), []
    srv = await mute_hook(http_port + 1, hooks)
    def api(body=None):
        req = urllib.request.Request(f"http://127.0.0.1:{s.http_port}/api/music", data=js.dumps(body).encode() if body else None,
                                     headers={"Content-Type": "application/json"})
        return js.loads(urllib.request.urlopen(req, timeout=30).read())
    s.start_fakes()
    if bridge.get("SENDSPIN") == "0":
        s.start_echo()
    else:
        ui, fifo, runner = (os.path.join(s.dir, n) for n in ("ui.log", "ui.fifo", "ui.sh")); os.mkfifo(fifo)
        open(runner, "w").write(f"#!/bin/sh\nexec {sys.executable} {HERE}/fake_ui.py {ui} {fifo}\n"); os.chmod(runner, 0o755)
        s.start_echo("Echo Show", ("-z", str(port + 1)), {"HASSMIC_MUSIC": os.path.join(s.dir, "music.raw"), "HASSMIC_OUTPUT_LATENCY_MS": "0",
                                                          "HASSMIC_SCREEN": runner}, HOST_BIN + "-screen")
        bridge = {**bridge, "SENDSPIN_ECHO_PORT": str(echo_port or port + 1), "SENDSPIN_SERVER_PORT": str(http_port + 2)}
    await asyncio.sleep(1.5); s.start_bridge(FOLLOWUP="0", EVENT_WEBHOOK=f"http://127.0.0.1:{http_port + 1}/hook", **bridge)
    ok = await wait_for(lambda: ("collegato a" if bridge.get("SENDSPIN") == "0" else "lettore Sendspin abbinato") in read(s.bridge_log), 25)
    check(ok, "collegato")
    return s, api, hooks, srv


async def phase_j():
    print("== J. la sorgente smette di mandare audio senza chiudere, una volta: la musica riprende da sola")
    src = MuteSource(18410); s, api, hooks, srv = await mute_setup(16991, 18420)
    blog, music = (lambda: read(s.bridge_log)), os.path.join(s.dir, "music.raw")
    msize = lambda: os.path.getsize(music) if os.path.exists(music) else 0
    def bar():                                           # stato, posizione, durata, velocità
        b = open(os.path.join(s.dir, "ui.log"), "rb").read()
        m = [l for l in b.split(b"\n") if l.startswith(b"mp ")]
        return [int(x) for x in m[-1].split(b" ")[1:]] if m else [0, 0, 0, 0]
    try:
        for name, title, more in (("song.webm", "Lunga", {"duration": 120}), ("live.mp3", "Radio", {"live": True})):
            open(s.bridge_log, "a").write(f"--- {title}\n"); part = lambda: blog().split(f"--- {title}\n")[1]
            api({"url": src.url + f"una/{name}?chiave=SEGRETA", "title": title, **more})
            check(await wait_for(lambda: "nessun audio dalla sorgente" in part(), 25), f"{title}: avviso nel log")
            await asyncio.sleep(1); st, m0 = api(), msize()
            check(st["state"] == "playing", f"{title}: lo stato resta playing: {st['state']}")
            if title == "Lunga":
                frozen = bar()
                check(frozen[3] == 0 and 4500 <= frozen[1] <= 8000 and 4 <= st["position"] <= 8, f"la barra aspetta: {frozen}, {st['position']} s")
            check(await wait_for(lambda: "l'audio è ripreso dopo" in part() and msize() > m0 + 96000, 15), f"{title}: riprende da sola")
            await asyncio.sleep(2); st = api()
            check(st["state"] == "playing" and "non riproducibile" not in part() and "finito" not in part(), f"{title}: nessun errore")
            if title == "Lunga":
                now = bar()
                check(now[0] == 1 and now[3] == 1000 and frozen[1] - 500 <= now[1] <= frozen[1] + 4000 and 6 <= st["position"] <= 12,
                      f"e la barra riparte da dov'era, senza contare il silenzio: {now}, {st['position']} s")
                check([a[2] for a in src.asked if a[1] == name][1] > 0, "ricollegata dal byte dov'era arrivata")
                api({"action": "pause"}); p = api()["position"]; n = len(src.asked)
                await asyncio.sleep(12); st = api()
                check(st["state"] == "paused" and st["position"] == p and len(src.asked) == n and part().count("nessun audio") == 1,
                      f"in pausa più a lungo del limite: niente avvisi né ricollegamenti: {st['state']}")
                api({"action": "resume"}); m0 = msize()
                check(await wait_for(lambda: msize() > m0 + 96000, 10) and api()["state"] == "playing", "e si riprende")
        api({"action": "stop"})
        check(not [h for h in hooks if h.get("event") in ("finished", "error")], f"nessun evento di fine o errore: {hooks}")
        check("SEGRETA" not in blog() and "Traceback" not in blog(), "nel log mai l'URL intero")
    finally:
        s.close(); srv.close(); src.close()
        if FAILED:
            print("--- bridge.log ---\n" + blog()[-4000:]); print("--- echo ---\n" + read(s.echo_log)[-2000:]); print(src.asked)
        shutil.rmtree(s.dir, ignore_errors=True)


async def phase_k():
    print("== K. la sorgente resta muta anche ricollegandosi: errore, né playing né finished. E dal media player")
    src = MuteSource(18430)
    (a, api, hooks, srv), (b, api2, hooks2, srv2) = await mute_setup(16993, 18440), await mute_setup(16995, 18450, SENDSPIN="0")
    ends = lambda h: [(x["event"], x["title"]) for x in h if x.get("type") == "music"]
    try:
        for x in (api, api2):
            x({"url": src.url + ("muta" if x is api else "una") + "/song.webm?chiave=SEGRETA", "title": "Lunga", "duration": 120})
        check(await wait_for(lambda: "l'audio è ripreso dopo" in read(b.bridge_log), 30), "media player: riprende da sola")
        await asyncio.sleep(4); st = api2()
        check(st["state"] == "playing" and 8 <= st["position"] <= 12, f"media player: ancora playing, senza contare il silenzio: {st['state']}, {st['position']} s")
        api2({"action": "stop"}); await asyncio.sleep(2)
        api2({"url": src.url + "muta/live.mp3?chiave=SEGRETA", "title": "Muta", "live": True})
        check(await wait_for(lambda: api2()["state"] == "idle", 35) and api2()["reason"] == "error", f"media player, muta per sempre: {api2()}")
        check(await wait_for(lambda: ends(hooks2) == [("error", "Muta")], 3), f"e un solo evento: {ends(hooks2)}")
        check(api()["state"] in ("playing", "idle") and await wait_for(lambda: api()["state"] == "idle", 60) and api()["reason"] == "error",
              f"file muto per sempre: {api()}")
        await wait_for(lambda: ends(hooks), 3)
        check(ends(hooks) == [("error", "Lunga")] and "nessun audio dalla sorgente per 60 s" in read(a.bridge_log), f"un solo evento, error: {ends(hooks)}")
        at = next(h for h in hooks if h.get("event") == "error").get("position")
        check(isinstance(at, int) and 4 <= at <= 8, f"l'evento dice a che punto era: {at} s")
        src.asked.clear(); api({"url": src.url + "muta/live.mp3?chiave=SEGRETA", "title": "Radio", "live": True})
        check(await wait_for(lambda: api()["state"] == "idle", 75) and api()["reason"] == "error" and await wait_for(lambda: len(ends(hooks)) > 1, 3) and ends(hooks)[1:] == [("error", "Radio")],
              f"diretta muta (ffmpeg si arrende ed esce con 0): {api()} {ends(hooks)}")
        check(len(src.asked) > 1, f"dopo aver riprovato: {len(src.asked)} collegamenti")
        logs = read(a.bridge_log) + read(b.bridge_log)
        check("SEGRETA" not in logs and "Traceback" not in logs, "nel log mai l'URL intero")
        check(all("position" not in h for h in hooks + hooks2 if h.get("title") in ("Radio", "Muta")), "in una diretta la posizione non c'è")
        check("/hook" not in logs and "HTTP Request" not in logs, "né l'indirizzo del webhook")
        api({"url": src.url + "una/song.webm", "title": "Dopo"}); await asyncio.sleep(3)
        check(api()["state"] == "playing", "e il brano dopo suona")
    finally:
        a.close(); b.close(); srv.close(); srv2.close(); src.close()
        if FAILED:
            print("--- Sendspin ---\n" + read(a.bridge_log)[-3000:]); print("--- media player ---\n" + read(b.bridge_log)[-3000:]); print(src.asked)
        shutil.rmtree(a.dir, ignore_errors=True); shutil.rmtree(b.dir, ignore_errors=True)


async def phase_l():
    print("== L. STT, TTS o agente che non vanno: si sente sempre qualcosa e il log dice perché")
    s = Setup(17001, 18460, False)
    blog, elog = lambda: read(s.bridge_log), lambda: read(s.echo_log)
    ready = lambda: len(glob.glob(os.path.join(s.dir, "bridge-state", "frasi", "*.wav")))
    try:
        s.start_fakes(); s.start_echo(); await asyncio.sleep(1.5); s.start_bridge(FOLLOWUP="0", SENDSPIN="0")
        check(await wait_for(lambda: "collegato a" in blog() and ready() == 4, 25), "frasi d'errore preparate all'avvio e salvate")
        h = await asyncio.to_thread(http_json, s.http_port, "/healthz")
        check(h["ok"] and all(h["services"][k]["ok"] for k in ("stt", "tts", "agent")), f"/healthz: tutto a posto: {h}")
        for wrong, phrase, reason in (("llm-400", "l'agente ha dato un errore", "exceeds the available context size"),
                                      ("llm-sse", "l'agente ha dato un errore", "tool andato male"),
                                      ("tts-die", "problema con la voce", "chiusa senza audio"),
                                      ("stt-die", "riconoscimento vocale non risponde", "STT ha chiuso la connessione")):
            s.stop("fakes"); s.start_fakes(FAKE_WRONG=wrong); await asyncio.sleep(1.5)
            n, m = len(blog()), len(elog()); s.wake()
            ok = await wait_for(lambda: phrase in elog()[m:] and "speaking -> idle" in elog()[m:], 20)
            check(ok and "media: WAV" in elog()[m:] and "empty response" not in elog()[m:], f"{wrong}: l'Echo dice \"...{phrase}\"")
            check(reason in blog()[n:] and "Traceback" not in blog()[n:], f"{wrong}: e il log dice perché")
        s.stop("fakes"); await asyncio.sleep(10.5)
        h = await asyncio.to_thread(http_json, s.http_port, "/healthz")
        check(not h["ok"] and not any(x["ok"] for x in h["services"].values()) and h["echos"][0]["connected"], f"/healthz: servizi spenti: {h}")
        s.stop("bridge"); open(s.bridge_log, "w").close(); s.start_bridge(FOLLOWUP="0", SENDSPIN="0", API_TOKEN="prova")
        await wait_for(lambda: "collegato a" in blog(), 25)
        ask = lambda path, body=None, **h: asyncio.to_thread(http_json, s.http_port, path, body, **h)
        no, wrong, yes = await ask("/api/echos"), await ask("/api/volume", {"level": 10}, Authorization="Bearer altro"), await ask("/api/echos", Authorization="Bearer prova")
        check(no == wrong == {"error": "unauthorized"} and yes[0]["connected"] and "ok" in await ask("/healthz"), "con API_TOKEN serve il token, tranne per /healthz")
        m = len(elog()); s.wake()
        check(await wait_for(lambda: "riconoscimento vocale non risponde" in elog()[m:], 20), "le frasi salvate bastano anche se la voce non è mai partita")
    finally:
        s.close()
        if FAILED:
            print("--- bridge.log ---\n" + blog()[-3000:]); print("--- echo ---\n" + elog()[-1500:])
        shutil.rmtree(s.dir, ignore_errors=True)


async def phase_m():
    print("== M. Echo irraggiungibile o spento, annunci insieme, comandi sbagliati, webhook spento")
    import signal as sig
    src = MuteSource(18470); s, api, hooks, srv = await mute_setup(17003, 18480)
    blog = lambda: read(s.bridge_log); port = s.http_port
    async def post(path, body): return await asyncio.to_thread(http_json, port, path, body)
    def restart_echo():
        s.start_echo("Echo Show", ("-z", "17004"), {"HASSMIC_MUSIC": os.path.join(s.dir, "music.raw"), "HASSMIC_OUTPUT_LATENCY_MS": "0",
                                                    "HASSMIC_SCREEN": os.path.join(s.dir, "ui.sh")}, HOST_BIN + "-screen")
    try:
        a, b = await asyncio.gather(post("/api/announce", {"text": "Hanno suonato alla porta"}), post("/api/announce", {"text": "La lavatrice ha finito"}))
        check(a["played"] and b["played"] and read(s.echo_log).count("media: announce") == 2, f"due annunci insieme: detti tutti e due: {a} {b}")

        for body in ({"seconds": -5}, {"seconds": 9999999999}, {"seconds": "nan"}, {"seconds": "tra poco"}):
            r = await post("/api/timers", body)
            check("error" in r and not (await post("/api/timers", {"action": "list"}))["timers"], f"timer rifiutato e non salvato: {r}")
        await post("/api/timers", {"seconds": 900, "name": "pasta"}); await post("/api/timers", {"seconds": 800, "name": "forno"})
        r = await mcp_call(port, "cancel_timer", {})
        check("quale?" in str(r) and "pasta" in str(r) and "forno" in str(r), f"l'agente legge quali timer ci sono: {r}")
        r = await mcp_call(port, "cancel_timer", {"name": "il timer della pasta"})
        check(r["timers"][0]["name"] == "pasta", "e basta il nome detto a parole")
        r = await asyncio.to_thread(http_json, port, "/api/timers?action=cancel&all=false&name=bucato")
        check("error" in r and len((await post("/api/timers", {"action": "list"}))["timers"]) == 1, f"all=false in una GET vuol dire no: {r}")
        check("error" in await post("/api/music", {"url": "/etc/hostname"}), "musica: niente file del container")

        # la musica, poi l'Echo sparisce
        await post("/api/music", {"url": src.url + "una/live.mp3", "title": "Radio"})
        await asyncio.sleep(1); await post("/api/timers", {"seconds": 3, "name": "uova"})
        s.procs["echo"].send_signal(sig.SIGSTOP)                 # come il Wi-Fi che cade: la connessione sembra ancora aperta
        check(await wait_for(lambda: "l'Echo non risponde" in blog(), 15), "timer scaduto senza rete: il bridge se ne accorge")
        s.stop("echo")
        check(await wait_for(lambda: "Echo scollegato: musica in pausa" in blog(), 25), "musica: in pausa, non va avanti a vuoto")
        st = await post("/api/music", {"action": "status"})
        check(st.get("state") == "paused" and st.get("paused_by") == "restart", f"lo stato si legge anche a Echo spento: {st}")
        check(await wait_for(lambda: [h["event"] for h in hooks if h.get("type") == "music"] == ["paused"], 5), f"nessun \"finished\": {hooks}")
        restart_echo()
        check(await wait_for(lambda: "timer finito: uova" in blog(), 30) and await wait_for(lambda: "alarm: uova rings" in read(s.echo_log), 3), "e suona appena l'Echo torna")
        ringing = {e["id"]: (e.get("state") or {}).get("state") for e in (await asyncio.to_thread(http_json, port, "/api/echos?entities=1"))[0]["entities"]}
        check(ringing["timer_ringing"] is True, "l'Echo conferma")
        await post("/api/music", {"action": "stop"})

        # il server del webhook spento quando finisce un brano
        srv.close(); hooks.clear()
        await post("/api/music", {"url": src.url + "breve/short.mp3", "title": "Breve"})
        check(await wait_for(lambda: "brano finito: Breve" in blog() and "non risponde" in blog(), 20), "brano finito a webhook spento")
        srv = await mute_hook(18481, hooks)
        check(await wait_for(lambda: [h.get("event") for h in hooks] == ["finished"], 20), f"l'evento arriva quando torna, una volta: {hooks}")
        srv.close(); hooks.clear(); n = len(blog())
        await post("/api/music", {"url": src.url + "breve/short.mp3", "title": "Breve"})
        await wait_for(lambda: "non risponde" in blog()[n:], 20)
        await post("/api/music", {"url": src.url + "una/song.webm", "title": "Altra"})
        srv = await mute_hook(18481, hooks); await wait_for(lambda: "non più attuale" in blog()[n:], 20)
        check(not hooks, f"se intanto è partito un altro brano quello vecchio non arriva: {hooks}")
        check("Traceback" not in blog(), "nessun errore nel log")
    finally:
        s.close(); srv.close(); src.close()
        if FAILED:
            print("--- bridge.log ---\n" + blog()[-5000:]); print("--- echo ---\n" + read(s.echo_log)[-1500:])
        shutil.rmtree(s.dir, ignore_errors=True)


async def phase_n():
    print("== N. musica senza scatti: bridge fermo per poco, sorgente lenta, Wi-Fi scarso")
    import signal as sig
    src = MuteSource(18490); s, api, hooks, srv = await mute_setup(17011, 18500)
    link = await narrow_link(17023, 17022, 400); s2, api2, _, srv2 = await mute_setup(17021, 18510, echo_port=17023)
    def silences(x, start):                                       # secondi muti nella musica scritta dall'Echo
        d = np.fromfile(os.path.join(x.dir, "music.raw"), dtype="<i2")[start // 2:].astype(float); n = len(d) // 1920
        return round(float((np.sqrt((d[:n * 1920].reshape(n, 1920) ** 2).mean(axis=1)) < 80).sum()) * 0.02, 2)
    size = lambda x: os.path.getsize(p) if os.path.exists(p := os.path.join(x.dir, "music.raw")) else 0
    blog, blog2 = (lambda: read(s.bridge_log)), (lambda: read(s2.bridge_log))
    try:
        api({"url": src.url + "breve/song.webm", "title": "Lunga"}); api2({"url": src.url + "breve/rumore.webm", "title": "Rumore"})
        await wait_for(lambda: size(s) > 192000, 15); await asyncio.sleep(3); start = size(s)
        s.procs["bridge"].send_signal(sig.SIGSTOP); await asyncio.sleep(3); s.procs["bridge"].send_signal(sig.SIGCONT)
        await asyncio.sleep(3)
        check(size(s) - start > 5 * 192000 and silences(s, start) == 0, f"bridge fermo per 3 s: non si sente ({silences(s, start)} s muti)")

        check(await wait_for(lambda: "il Wi-Fi non regge" in blog2(), 10) and await wait_for(lambda: "stream start (opus)" in read(s2.echo_log), 10),
              "Wi-Fi scarso: passa a Opus")
        await asyncio.sleep(5); start2 = size(s2)

        api({"url": src.url + "lenta/song.webm", "title": "Lenta"})
        check(await wait_for(lambda: "troppo piano" in blog(), 30), "sorgente lenta: avviso nel log")
        await asyncio.sleep(1); p, start = api()["position"], size(s)
        check(size(s2) - start2 > 5 * 192000 and silences(s2, start2) == 0, f"e con Opus la musica torna pulita ({silences(s2, start2)} s muti)")
        await asyncio.sleep(3); st = api()
        check(st["state"] == "playing" and st["position"] == p and size(s) == start, f"la barra aspetta con la musica: {st['position']} s")
        check(await wait_for(lambda: size(s) > start + 4 * 192000, 20) and silences(s, start + 96000) == 0,
              f"poi riparte senza scatti ({silences(s, start + 96000)} s muti)")
        check(p + 3 <= api()["position"] <= p + 6, f"e la barra da dov'era: {p} -> {api()['position']} s")
        check(size(s) and blog().count("troppo piano") == 1, "un avviso solo")
        api({"action": "stop"}); check("Traceback" not in blog() + blog2(), "nessun errore nel log")
    finally:
        s.close(); s2.close(); srv.close(); srv2.close(); link.close(); src.close()
        if FAILED:
            print("--- bridge ---\n" + blog()[-2500:] + "\n--- bridge 2 ---\n" + blog2()[-2500:])
        shutil.rmtree(s.dir, ignore_errors=True); shutil.rmtree(s2.dir, ignore_errors=True)


async def phase_o():
    print("== O. non è sicuro di aver capito: chiede conferma e riascolta da solo")
    s = Setup(17031, 18520, False); blog, flog = (lambda: read(s.bridge_log)), (lambda: read(s.fakes_log))
    try:
        s.start_fakes(FAKE_HEARD="Alexa, metti col play.~0.75|Sì.~0.95"); s.start_echo(); await asyncio.sleep(1.5); s.start_bridge(STT_EARLY="0")
        check(await wait_for(lambda: "collegato a" in blog(), 25), "collegato"); await asyncio.sleep(1); s.wake()
        check(await wait_for(lambda: "Non ho capito bene. Hai detto: metti col play?" in flog(), 25), "lo chiede a voce")
        check("llm: messages" not in flog(), "e intanto all'agente non arriva niente")
        check(await wait_for(lambda: "confermato: 'metti col play.'" in blog(), 30), "riascolta senza \"Alexa\" e sente il sì")
        check(await wait_for(lambda: '"content": "metti col play."' in flog(), 5) and '"Sì' not in flog(), "all'agente arriva la richiesta, non il sì")
        check("Traceback" not in blog(), "nessun errore nel log")
    finally:
        s.close()
        if FAILED:
            print("--- bridge ---\n" + blog()[-2500:] + "\n--- echo ---\n" + read(s.echo_log)[-2000:] + "\n--- fakes ---\n" + flog()[-1500:])
        shutil.rmtree(s.dir, ignore_errors=True)


async def phase_s():
    print("== S. impara le frasi di casa e le usa per capire quella detta male")
    s = Setup(17051, 18560, False); blog, flog = (lambda: read(s.bridge_log)), (lambda: read(s.fakes_log))
    async def ask(n):
        await asyncio.sleep(4); s.wake()
        check(await wait_for(lambda: blog().count("hai detto") >= n, 25), f"richiesta {n}")
    try:
        s.start_fakes(FAKE_HEARD="Alexa, riproduci Ninna Nanna.~1|No, grazie.~1|Alexa, riproduci ninna nanna!~1|Alexa, riproducimi in anatema.~0.75~riproduci ninna nanna!|Sì.~0.95")
        s.start_echo(); await asyncio.sleep(1.5); s.start_bridge(STT_EARLY="0")
        check(await wait_for(lambda: "collegato a" in blog(), 25), "collegato")
        await ask(1); check(await wait_for(lambda: blog().count("hai detto") == 2, 15), "l'agente finto chiede \"Ti serve altro?\"")
        check("frase di casa imparata" not in blog(), "una volta non basta")
        await ask(3); check(await wait_for(lambda: "frase di casa imparata: 'riproduci ninna nanna!'" in blog(), 5), "la seconda volta la impara")
        await ask(4); check("stt: frasi di casa ['riproduci ninna nanna!']" in flog(), "il riconoscimento riceve le frasi di casa")
        check(await wait_for(lambda: "Hai detto: riproduci ninna nanna?" in flog(), 15) and "anatema" not in flog(), "propone la frase di casa")
        check(await wait_for(lambda: "confermato: 'riproduci ninna nanna!'" in blog(), 30), "sente il sì")
        check(await wait_for(lambda: flog().count('"content": "riproduci ninna nanna!"') == 2, 5) and "anatema" not in flog(), "e all'agente arriva quella")
        check("Traceback" not in blog(), "nessun errore nel log")
    finally:
        s.close()
        if FAILED:
            print("--- bridge ---\n" + blog()[-2500:] + "\n--- fakes ---\n" + flog()[-2000:])
        shutil.rmtree(s.dir, ignore_errors=True)


async def phase_v():
    print("== V. un dialogo: la risposta a una domanda resta legata alla prima richiesta")
    src = MuteSource(18590); s = Setup(17071, 18600, False); blog, flog = (lambda: read(s.bridge_log)), (lambda: read(s.fakes_log))
    calls = lambda: [json.loads(l.split("messages=", 1)[1].rsplit(" stream=", 1)[0]) for l in flog().splitlines() if l.startswith("llm: messages=")]
    said = lambda n: [x.split("«")[-1].rstrip("»") for x in calls()[n][-1]["content"].split("\n")] if len(calls()) > n else None
    try:
        s.start_fakes(slow=2, FAKE_HEARD="Alexa, riproduci Anastasia.~1|Grazie.~0.95|Quella del film.~1|Principessa Anastasia.~1|Alexa, riproduci l'anestesia.~0.75|Principessa Anastasia.~0.95",
                      FAKE_SAYS="Preferisci Anastasia o principessa Anastasia?|Del film o della serie?|Va bene.|Ok.")
        s.start_echo(); await asyncio.sleep(1.5); s.start_bridge(STT_EARLY="0")
        check(await wait_for(lambda: "collegato a \"Echo Dot\"" in blog()), "collegato")
        s.wake()
        check(await wait_for(lambda: "'Grazie.' dopo una domanda: non conta" in blog(), 40), "un \"Grazie.\" inventato non è una risposta")
        check(await wait_for(lambda: len(calls()) == 2, 40) and said(1) == ["riproduci Anastasia.", "Preferisci Anastasia o principessa Anastasia?", "Quella del film."],
              f"la risposta arriva con la domanda: {said(1)}")
        check(await wait_for(lambda: len(calls()) == 3, 40) and said(2)[0] == "riproduci Anastasia." and len(said(2)) == 5 and said(2)[-1] == "Principessa Anastasia.",
              f"alla seconda domanda c'è ancora la prima richiesta: {said(2)}")
        await asyncio.to_thread(http_json, s.http_port, "/api/music", {"url": src.url + "breve/song.webm", "title": "Principessa Anastasia", "artist": "Coro"})
        check(await wait_for(lambda: "risposta: Va bene." in blog(), 20), "fine del dialogo"); await asyncio.sleep(4)
        s.wake()
        check(await wait_for(lambda: "stt: titoli ['principessa anastasia']" in flog(), 20), "il titolo partito aiuta il riconoscimento")
        check(await wait_for(lambda: len(calls()) == 4, 40) and said(3) == ["riproduci l'anestesia.", "Non ho capito bene. Hai detto: riproduci l'anestesia?", "Principessa Anastasia."],
              f"anche alla domanda del bridge si risponde con la sola parte giusta: {said(3)}")
        check("Traceback" not in blog(), "nessun errore nel log")
    finally:
        s.close(); src.close()
        if FAILED:
            print("--- bridge ---\n" + blog()[-3500:] + "\n--- fakes ---\n" + flog()[-2500:])
        shutil.rmtree(s.dir, ignore_errors=True)


async def phase_t():
    print("== T. canzoni solite, avanti e indietro: il bridge chiama il tool, senza l'agente")
    import uvicorn
    from mcp.server.mcpserver import MCPServer
    src = MuteSource(18570); s = Setup(17061, 18580, False); music, calls = os.path.join(s.dir, "music.raw"), []
    blog, fakes = (lambda: read(s.bridge_log)), (lambda: read(s.fakes_log))
    post = lambda path, body=None: asyncio.to_thread(http_json, s.http_port, path, body)
    play = lambda title: post("/api/music", {"url": src.url + "breve/song.webm", "title": title, "artist": "Coro"})
    tools, agent = MCPServer("finto"), lambda: fakes().count("llm: messages")

    @tools.tool()
    async def musica_riproduci(richiesta: str, echo: str = "") -> str:
        calls.append((richiesta, echo)); await play("Ninna Nanna")
        return "Avviata\nRisposta per l'utente (dilla così, senza aggiungere altro): Ecco Ninna Nanna di Coro."

    @tools.tool()
    async def musica_controlla(azione: str) -> str:
        calls.append(azione)
        if azione == "precedente":
            return "Non c'è un brano precedente."
        await play("Volare")
        return "Ora: Volare\nRisposta per l'utente (dilla così, senza aggiungere altro): Passo al prossimo brano: Volare."
    web = uvicorn.Server(uvicorn.Config(tools.streamable_http_app(streamable_http_path="/"), port=18590, log_level="error"))
    serving = asyncio.create_task(web.serve())

    async def ask(text, agent_plays=""):
        """(cosa ha detto, quante volte ha chiesto all'agente)"""
        n, m, a = blog().count("hai detto"), fakes().count("tts:"), agent()
        s.wake(); check(await wait_for(lambda: blog().count("hai detto") > n, 25), f"\"{text}\"")
        if agent_plays:
            await wait_for(lambda: agent() > a, 10); await play(agent_plays)
        await asyncio.sleep(6)
        return " ".join(x for x in fakes().splitlines() if x.startswith("tts:") and "tts: 'Ecco" in x or "prossimo brano" in x), agent() - a
    said = ("metti Ninna Nanna.", "Riproduci ninna nanna!", "Musica ninna nanna.", "Avanti!", "Vai indietro.")
    try:
        s.start_fakes(slow=2, FAKE_HEARD="|".join("Alexa, " + x for x in said))
        s.start_echo(extra=("-z", "17062"), env={"HASSMIC_MUSIC": music, "HASSMIC_OUTPUT_LATENCY_MS": "0"}); await asyncio.sleep(1.5)
        s.start_bridge(FOLLOWUP="0", STT_EARLY="0", SENDSPIN_ECHO_PORT="17062", SENDSPIN_SERVER_PORT="18943", TOOLS_MCP_URL="http://127.0.0.1:18590/")
        check(await wait_for(lambda: "lettore Sendspin abbinato" in blog(), 25), "collegato"); await asyncio.sleep(3)
        check((await ask(said[0], "Ninna Nanna"))[1] == 1 and "canzone imparata" not in blog(), "la prima volta ci pensa l'agente")
        check((await ask(said[1], "Ninna Nanna"))[1] == 1 and "canzone imparata: 'ninna nanna'" in blog(), "la seconda anche, e il bridge la impara")
        r = await ask(said[2])
        check(calls == [("Ninna Nanna Coro", (await post("/api/music"))["echo"])] and r[1] == 0 and "Ecco Ninna Nanna di Coro." in r[0], f"la terza la fa partire il bridge: {calls} {r}")
        check((await post("/api/music"))["state"] == "playing", "e suona")
        r = await ask(said[3])
        check(calls[1:] == ["successivo"] and r[1] == 0 and "prossimo brano" not in r[0], f"avanti, senza parlare: {calls[1:]} {r}")
        check((m := await post("/api/music"))["title"] == "Volare" and m["state"] == "playing", "suona il brano dopo")
        r = await ask(said[4]); check(calls[2:] == ["precedente"] and r[1] == 1, f"il tool dice di no: ci pensa l'agente {calls[2:]} {r}")
        check("Traceback" not in blog() and "errore in sottofondo" not in blog(), "nessun errore nel log")
        check(":18590" not in blog(), "nel log non c'è l'indirizzo del server MCP")
    finally:
        s.close(); src.close(); web.should_exit = True; await serving
        if FAILED:
            print("--- bridge ---\n" + blog()[-4500:] + "\n--- fakes ---\n" + fakes()[-2000:])
        shutil.rmtree(s.dir, ignore_errors=True)


async def phase_u():
    print("== U. un'azione di casa sempre uguale: la impara dai tool usati dall'agente e poi la esegue il bridge")
    import uvicorn
    from mcp.server.mcpserver import MCPServer
    s, calls = Setup(17071, 18600, False), []; blog, fakes = (lambda: read(s.bridge_log)), (lambda: read(s.fakes_log))
    tools, agent, DONE = MCPServer("finto"), (lambda: fakes().count("llm: messages")), "Eseguito light.turn_on su light.cucina\nStato attuale:\n- light.cucina: on"

    @tools.tool()
    async def hass_esegui_servizio(dominio: str = "", servizio: str = "", entity_id: str = "") -> str:
        calls.append(f"{dominio}.{servizio} {entity_id}")
        return DONE
    web = uvicorn.Server(uvicorn.Config(tools.streamable_http_app(streamable_http_path="/"), port=18610, log_level="error"))
    serving = asyncio.create_task(web.serve())
    used = [{"tool": "hass_cerca_entita", "ok": True, "read_only": True},
            {"tool": "hass_esegui_servizio", "ok": True, "read_only": False, "args": {"dominio": "light", "servizio": "turn_on", "entity_id": "light.cucina"}, "result": DONE}]
    try:
        s.start_fakes(slow=2, FAKE_HEARD="Alexa, accendi la luce in cucina."); s.start_echo(); await asyncio.sleep(1.5)
        s.start_bridge(FOLLOWUP="0", STT_EARLY="0", TOOLS_MCP_URL="http://127.0.0.1:18610/")
        check(await wait_for(lambda: "collegato a" in blog(), 25), "collegato"); await asyncio.sleep(1)
        for n in range(1, 5):
            a = agent(); s.wake()
            check(await wait_for(lambda: blog().count("hai detto") == n, 25), f"richiesta {n}")
            if n < 4:
                await wait_for(lambda: agent() > a, 10)
                got = [await asyncio.to_thread(http_json, s.http_port, "/api/tools", u) for u in used]
                check(got == [{"noted": True}] * 2, f"il server MCP racconta i tool usati: {got}")
            await asyncio.sleep(5)
            check(("azione imparata" in blog()) == (n >= 3), "imparata alla terza" if n >= 3 else "non ancora imparata")
        check(calls == ["light.turn_on light.cucina"] and agent() == 3, f"la quarta la esegue il bridge, senza l'agente: {calls}, {agent()}")
        check("tts: 'Ok.'" in fakes(), "e dice ok")
        check((await asyncio.to_thread(http_json, s.http_port, "/api/tools", used[1])) == {"noted": False}, "senza una richiesta in corso non annota niente")
        check("Traceback" not in blog(), "nessun errore nel log")
    finally:
        s.close(); web.should_exit = True; await serving
        if FAILED:
            print("--- bridge ---\n" + blog()[-4500:] + "\n--- fakes ---\n" + fakes()[-2000:])
        shutil.rmtree(s.dir, ignore_errors=True)


async def phase_p():
    print("== P. un timer suona sopra la musica: si abbassa subito, e risale quando smette")
    src = MuteSource(18328); s = Setup(17005, 18206, False); music = os.path.join(s.dir, "music.raw")
    blog, elog = (lambda: read(s.bridge_log)), (lambda: read(s.echo_log))
    post = lambda path, body=None: asyncio.to_thread(http_json, s.http_port, path, body)
    msize = lambda: os.path.getsize(music) if os.path.exists(music) else 0
    def level(start, secs=1.0):                          # RMS della musica scritta dall'Echo per secs secondi da start
        d = np.fromfile(music, dtype="<i2", offset=start // 4 * 4, count=int(96000 * secs)).astype(float)
        return float(np.sqrt((d ** 2).mean())) if len(d) else 0.0
    def smooth(start):                                   # livello ogni 9 ms (3 periodi): un buco da 5 ms o uno scalino lo cambia di colpo
        x = np.fromfile(music, dtype="<i2", offset=start // 4 * 4).astype(float)[::2]
        lv = np.sqrt((x[:len(x) // 436 * 436].reshape(-1, 436) ** 2).mean(axis=1))
        step = np.maximum(lv[1:], lv[:-1]) / np.maximum(np.minimum(lv[1:], lv[:-1]), 1)
        return round(float(step.max()), 2)
    async def now(secs=1.0):
        m = msize(); await asyncio.sleep(secs + 0.3)
        return level(m, secs)
    async def ringing():
        es = await post("/api/echos?entities=1")
        return next((e.get("state") or {}).get("state") for e in es[0]["entities"] if e["id"] == "timer_ringing")
    async def rings():
        n = elog().count("rings")
        await post("/api/timers", {"seconds": 1, "name": "uova"})
        return await wait_for(lambda: elog().count("rings") > n, 6)
    try:
        s.start_fakes(FAKE_HEARD="Alexa, che tempo fa domani?|Alexa, ferma il timer.")
        s.start_echo(extra=("-z", "17006"), env={"HASSMIC_MUSIC": music, "HASSMIC_OUTPUT_LATENCY_MS": "0"})
        await asyncio.sleep(1.5); s.start_bridge(FOLLOWUP="0", SENDSPIN_ECHO_PORT="17006", SENDSPIN_SERVER_PORT="18929", STT_EARLY="0")
        check(await wait_for(lambda: "lettore Sendspin abbinato" in blog(), 25), "collegato")
        await post("/api/music", {"url": src.url + "breve/song.webm", "title": "Canzone"})
        await wait_for(lambda: msize() > 96000, 15); await asyncio.sleep(2); full = await now()

        m0 = msize(); check(await rings(), "il timer suona"); await asyncio.sleep(0.7); low = await now()
        check(0.05 * full < low < 0.3 * full, f"la musica si abbassa ma non sparisce: livello {low:.0f} contro {full:.0f}")
        check(await ringing() is True and (await post("/api/music"))["state"] == "playing", "il timer suona ancora, la musica continua")
        check((j := smooth(m0)) < 1.6, f"senza buchi né scalini: {j}")
        check("earcon: cut" not in elog(), "e la suoneria non viene tagliata")
        r = await post("/api/announce", {"text": "La lavatrice ha finito."})
        check(r.get("played") is True, f"un annuncio passa lo stesso: {r}")
        await asyncio.sleep(1.5); low = await now()
        check(await ringing() is True and low < 0.3 * full, f"dopo l'annuncio il timer suona e la musica è di nuovo bassa: {low:.0f}")
        n = blog().count("fine risposta"); s.wake()
        check(await wait_for(lambda: blog().count("fine risposta") > n, 25), "\"Alexa\" mentre suona: risponde")
        await asyncio.sleep(1.5); low = await now()
        check(await ringing() is True and low < 0.3 * full, f"poi il timer riprende e la musica resta bassa: {low:.0f}")
        s.wake(); await asyncio.sleep(0.5); s.procs["echo"].send_signal(signal.SIGHUP)                        # "Alexa, stop"
        check(await wait_for(lambda: "alarm: off" in elog(), 5), "\"Alexa, stop\": il timer smette")
        await asyncio.sleep(1.5); up = await now()
        check(up > 0.9 * full and (await post("/api/music"))["state"] == "playing", f"la musica continua e torna com'era: {up:.0f}")
        check(await rings(), "un altro timer"); await asyncio.sleep(1.5); m0 = msize()
        n = elog().count("alarm: off"); await mcp_call(s.http_port, "set_entity", {"entity": "stop_ringing"})
        check(await wait_for(lambda: elog().count("alarm: off") > n, 5), "fermato con \"Stop ringing\""); await asyncio.sleep(1.5); up = await now()
        check(up > 0.9 * full and (await post("/api/music"))["state"] == "playing", f"e la musica risale: {up:.0f}")
        check((j := smooth(m0)) < 1.6, f"senza buchi né scalini: {j}")

        check(await rings(), "ancora un timer"); await asyncio.sleep(1)
        n, asked = elog().count("alarm: off"), read(s.fakes_log).count("llm: messages"); s.wake()
        check(await wait_for(lambda: elog().count("alarm: off") > n, 25), "\"Alexa, ferma il timer\": smette"); await asyncio.sleep(1.5); up = await now()
        check(up > 0.9 * full and (await post("/api/music"))["state"] == "playing", f"la musica continua e risale: {up:.0f}")
        check(read(s.fakes_log).count("llm: messages") == asked, "senza chiedere all'agente")
        s.wake()
        check(await wait_for(lambda: "Non c'è nessun timer in corso." in read(s.fakes_log), 25), "se non suona niente la stessa frase lo dice")
        await asyncio.sleep(2)

        await post("/api/music", {"url": src.url + "breve/short.mp3", "title": "Breve"}); await asyncio.sleep(1)
        check(await rings() and await wait_for(lambda: "brano finito: Breve" in blog(), 8), "un brano che finisce mentre suona")
        check("Traceback" not in blog() and "errore in sottofondo" not in blog(), "nessun errore nel log")
    finally:
        s.close(); src.close()
        if FAILED:
            print("--- bridge ---\n" + blog()[-3500:] + "\n--- echo ---\n" + elog()[-3500:])
        shutil.rmtree(s.dir, ignore_errors=True)


async def phase_q():
    print("== Q. il modello italiano di \"Alexa\": scaricato sull'Echo, lo attiva il bridge")
    s = Setup(17007, 18208, False); saved = os.path.join(s.echo_state, "wake_word")
    blog, elog = (lambda: read(s.bridge_log)), (lambda: read(s.echo_log))
    async def bridge(want, **env):
        s.stop("bridge"); open(s.bridge_log, "w").close(); s.start_bridge(FOLLOWUP="0", SENDSPIN="0", **env)
        return await wait_for(lambda: want in blog(), 25)
    try:
        s.start_fakes(); s.start_echo(); await asyncio.sleep(1.5)
        check(await bridge("wake word: Alexa, modello alexa (en)") and not os.path.exists(saved), "solo quello del firmware: resta com'è")
        s.stop("echo")
        for name in ("alexa-de-DE", "alexa-it-IT", "computer-it-IT"):
            d = os.path.join(s.echo_state, "models", name); os.makedirs(d); open(os.path.join(d, "pryon.manifest"), "w").close()
        s.start_echo()
        check(await wait_for(lambda: "modello alexa-it-IT (it), prima alexa" in blog(), 40), "scaricato l'italiano: attivato al collegamento")
        check(await wait_for(lambda: read(saved).split() == ["alexa-it-IT"], 5), "e l'Echo se lo ricorda")
        check(await bridge("modello alexa-it-IT (it)") and "prima" not in blog(), "riavvio del bridge: già attivo, non cambia niente")
        n = blog().count("fine risposta"); s.wake()
        check(await wait_for(lambda: blog().count("fine risposta") > n, 25), "\"Alexa\": risponde come prima")
        check(await bridge("modello computer-it-IT (it), prima alexa-it-IT", WAKE_WORD="Computer"), "WAKE_WORD=Computer: un'altra parola")
        check(await bridge("WAKE_WORD=ziggy non c'è sull'Echo", WAKE_WORD="ziggy") and "alexa-it-IT" in blog() and read(saved).split() == ["computer-it-IT"],
              "una che non c'è: lo dice, con quelle che ci sono, e non cambia")
        check(await bridge("modello alexa (en), prima computer-it-IT", WAKE_WORD="alexa"), "WAKE_WORD=alexa: quello del firmware")
        check("Traceback" not in blog(), "nessun errore nel log")
    finally:
        s.close()
        if FAILED:
            print("--- bridge ---\n" + blog()[-2500:] + "\n--- echo ---\n" + elog()[-3000:])
        shutil.rmtree(s.dir, ignore_errors=True)


async def phase_r():
    print("== R. comandi semplici: risponde il bridge, senza l'agente")
    src = MuteSource(18540); s = Setup(17041, 18550, False); music = os.path.join(s.dir, "music.raw")
    blog, fakes = (lambda: read(s.bridge_log)), (lambda: read(s.fakes_log))
    post = lambda path, body=None: asyncio.to_thread(http_json, s.http_port, path, body)
    said = ("Che ore sono?", "Metti un timer di 10 minuti per la pasta.", "Quanto manca?", "Volume a 7.", "Pausa.", "Riprendi.", "Che ore sono a Tokyo?")
    async def ask():
        """Quanto passa fra il testo e la voce, e cosa ha detto."""
        n, m = blog().count("hai detto"), fakes().count("tts:")
        s.wake()
        check(await wait_for(lambda: blog().count("hai detto") > n, 25), f"\"{said[n]}\""); await asyncio.sleep(3)
        spoken = [x for x in fakes().splitlines() if x.startswith("tts:")][m:]
        return spoken[0] if spoken else ""
    async def state():
        return (await post("/api/music"))["state"]
    try:
        s.start_fakes(FAKE_HEARD="|".join("Alexa, " + x for x in said))
        s.start_echo(extra=("-z", "17042"), env={"HASSMIC_MUSIC": music, "HASSMIC_OUTPUT_LATENCY_MS": "0"})
        await asyncio.sleep(1.5); s.start_bridge(FOLLOWUP="0", SENDSPIN_ECHO_PORT="17042", SENDSPIN_SERVER_PORT="18941", STT_EARLY="0")
        check(await wait_for(lambda: "lettore Sendspin abbinato" in blog(), 25), "collegato"); await asyncio.sleep(3)      # le frasi d'errore pronte
        await post("/api/music", {"url": src.url + "breve/song.webm", "title": "Canzone"}); await wait_for(lambda: os.path.exists(music), 15)
        check(re.search(r"Sono le \d+:\d\d|È l'una|È mezzanotte", r := await ask()), f"dice l'ora: {r}")
        check("Timer per la pasta di 10 minuti, da adesso." in (r := await ask()), f"timer: {r}")
        t = (await post("/api/timers?action=list"))["timers"]
        check([(x["name"], x["total_seconds"]) for x in t] == [("pasta", 600)], f"il tool dell'agente lo vede: {t}")
        check("Al timer pasta mancano 9 minuti" in (r := await ask()) or "mancano 10 minuti" in r, f"quanto manca: {r}")
        check("Volume a 7." in (r := await ask()) and (await post("/api/volume"))["volume"] == 70, f"volume: {r}")
        check(await ask() == "" and await state() == "paused", "pausa, senza parlare")
        check(await ask() == "" and await state() == "playing", "riprende, senza parlare")
        check("llm: messages" not in fakes(), "l'agente non è mai stato interpellato")
        await ask(); check("a Tokyo" in fakes(), "\"Che ore sono a Tokyo\" va all'agente")
        check("Traceback" not in blog() and "errore in sottofondo" not in blog(), "nessun errore nel log")
    finally:
        s.close(); src.close()
        if FAILED:
            print("--- bridge ---\n" + blog()[-3500:] + "\n--- fakes ---\n" + fakes()[-2000:])
        shutil.rmtree(s.dir, ignore_errors=True)


async def phase_w():
    print("== W. \"vai avanti\" senza TOOLS_MCP_URL, due richieste attaccate, un Echo che sparisce")
    src = MuteSource(18610); s = Setup(17081, 18620, False); blog, flog = (lambda: read(s.bridge_log)), (lambda: read(s.fakes_log))
    calls = lambda: [json.loads(l.split("messages=", 1)[1].rsplit(" stream=", 1)[0])[-1]["content"] for l in flog().splitlines() if l.startswith("llm: messages=")]
    try:
        s.start_fakes(slow=3, FAKE_HEARD="Alexa, vai avanti.|Alexa, raccontami una storia.|Alexa, chi ha scritto i promessi sposi?", FAKE_SAYS="Certo! Ecco la prossima. Buon ascolto a tutti.|Ok.")
        s.start_echo(extra=("-z", "17082"), env={"HASSMIC_MUSIC": os.path.join(s.dir, "music.raw"), "HASSMIC_OUTPUT_LATENCY_MS": "0"}); await asyncio.sleep(1.5)
        s.start_bridge(FOLLOWUP="0", STT_EARLY="0", SENDSPIN_ECHO_PORT="17082", SENDSPIN_SERVER_PORT="18945", TOOLS_MCP_URL="")
        check(await wait_for(lambda: "lettore Sendspin abbinato" in blog(), 25), "collegato"); await asyncio.sleep(3)
        await asyncio.to_thread(http_json, s.http_port, "/api/music", {"url": src.url + "breve/song.webm", "title": "Volare", "artist": "Coro"}); await asyncio.sleep(2)
        s.wake()
        check(await wait_for(lambda: len(calls()) == 1, 25) and calls()[0].startswith("Passa alla prossima canzone. (Sta suonando: Volare di Coro."), f"\"vai avanti\" arriva chiaro all'agente: {calls()}")
        check(await wait_for(lambda: "fine risposta (2 frasi)" in blog(), 20), "\"Certo!\" va con la frase dopo")
        check(re.search(r"tempi: pausa \d\.\d+, testo \d\.\d+, agente [34]\.\d+, frase \d\.\d+, voce \d\.\d+: in tutto \d", blog()), "nel log i tempi della richiesta")
        await asyncio.sleep(3); s.wake()
        check(await wait_for(lambda: len(calls()) == 2, 25), "un'altra richiesta"); s.wake()
        check(await wait_for(lambda: len(calls()) == 3, 25) and "promessi sposi" in calls()[2], "\"Alexa\" mentre pensa: sente la richiesta nuova")
        check(await wait_for(lambda: "risposta: Ok." in blog(), 20), "e risponde a quella")
        s.procs["echo"].send_signal(signal.SIGSTOP); began = time.monotonic()
        check(await wait_for(lambda: "collegamento chiuso" in blog(), 40), f"un Echo che sparisce senza chiudere: lo sa dopo {time.monotonic() - began:.0f} s")
        check(time.monotonic() - began < 38, "non dopo un minuto e mezzo")
        s.procs["echo"].send_signal(signal.SIGCONT)
        check(await wait_for(lambda: blog().count("collegato a \"Echo Dot\"") == 2, 40), "quando torna lo ricollega")
        check("Traceback" not in blog() and "errore in sottofondo" not in blog(), "nessun errore nel log")
    finally:
        s.close(); src.close()
        if FAILED:
            print("--- bridge ---\n" + blog()[-4500:] + "\n--- fakes ---\n" + flog()[-2500:])
        shutil.rmtree(s.dir, ignore_errors=True)


async def main():
    if os.environ.get("ONLY"):
        await globals()["phase_" + os.environ["ONLY"]]()
        print("TUTTI I TEST ESPHOME OK" if not FAILED else f"FALLITI: {len(FAILED)}")
        sys.exit(1 if FAILED else 0)
    check_expects_answer()
    a_peak = await phase_a()
    await phase_a2()
    await phase_b(a_peak)
    await phase_c()
    await phase_d()
    await phase_d2()
    await phase_e()
    await phase_f()
    await phase_g()
    await phase_h()
    await phase_i()
    await phase_j()
    await phase_k()
    await phase_l()
    await phase_m()
    await phase_n()
    await phase_o()
    await phase_p()
    await phase_q()
    await phase_r()
    await phase_s()
    await phase_t()
    await phase_u()
    await phase_v()
    await phase_w()
    print("TUTTI I TEST ESPHOME OK" if not FAILED else f"FALLITI: {len(FAILED)}")
    sys.exit(1 if FAILED else 0)

asyncio.run(main())
