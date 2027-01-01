"""Scorciatoie per la musica (echobridge/shortcuts.py): quali frasi, cosa impara, cosa dimentica, e la chiamata a un server MCP vero."""
import asyncio
import os
import socket
import sys
import tempfile
import threading
import time
from types import SimpleNamespace as N
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from echobridge import config as c, shortcuts as sc  # noqa: E402

c.STATE_DIR, c.TOOLS_MCP_URL = tempfile.mkdtemp(), "http://127.0.0.1:1/"
bad = []


def check(got, want, what):
    if got != want:
        bad.append(f"{what}: {got!r}, atteso {want!r}")


class Echo(N):
    def __init__(self, state="playing", live=False):
        super().__init__(name="Cucina", just_played=None, music=N(session=None, status=lambda: {"state": state, "live": live}))

    def play(self, title, artist="", live=False):
        self.music.session = {"title": title, "artist": artist, "live": live}


def ask(e, text, plays=None, artist="Coro", live=False):
    """Una richiesta: chi la gestisce, e cosa parte."""
    sc.regret(e, text, text.lower().strip(".!") == "stop")
    before, found = e.music.session, sc.find(e, text)
    if plays:
        e.play(plays, artist, live)
    sc.after(e, text, before, bool(found))
    return plain(found)


def plain(d):
    return d and (d.tool, d.args, d.quiet)


NEXT, BACK = ("musica_controlla", {"azione": "successivo"}, True), ("musica_controlla", {"azione": "precedente"}, True)
for text in ("avanti", "Prossima.", "vai avanti!", "prossima canzone", "canzone successiva", "vai alla prossima canzone", "salta", "salta questa canzone", "passa al prossimo brano", "avanti per favore",
             "Passa alla prossima.", "un'altra canzone", "Metti un'altra canzone.", "cambia canzone", "riproduci la prossima canzone", "manda avanti", "questa canzone non mi piace", "avanti di una canzone"):
    check(plain(sc.find(Echo(), text)), NEXT, text)
for text in ("indietro", "Vai indietro.", "canzone precedente", "torna indietro", "torna alla canzone precedente", "metti la canzone di prima", "torna a quella di prima"):
    check(plain(sc.find(Echo(), text)), BACK, text)
for text in ("vai avanti di 30 secondi", "avanti e alza il volume", "salta la cena", "stop", "", "accendi la luce", "che ore sono", "ninna nanna", "vai avanti con la storia", "cambia stazione", "un'altra storia", "questa luce non mi piace"):
    check(plain(sc.find(Echo(), text)), None, text)
check((sc.find(Echo("idle"), "avanti"), sc.find(Echo(live=True), "avanti"), plain(sc.find(Echo("paused"), "avanti"))), (None, None, NEXT), "avanti solo se c'è una coda")
for text, want in {
    "Metti Ninna Nanna.": "ninna nanna", "riproduci ninna nanna": "ninna nanna", "Musica ninna nanna": "ninna nanna", "metti la canzone Volare": "volare", "fammi sentire Volare per favore": "volare",
    **dict.fromkeys(("metti ninna nanna e spegni la luce", "metti un'altra", "metti quella di prima", "metti la radio", "metti radio subasio", "metti solo ninna nanna", "metti un timer di 5 minuti",
                     "metti il volume a 5", "musica", "metti", "non mettere Volare", "dopo metti Volare", "ripeti ninna nanna", "metti la prossima canzone", "riproduci la prossima"), ""),
}.items():
    check(sc.wanted(text), want, text)

for state, song, text, want in (
    ("playing", ("Volare", "Modugno"), "Vai avanti.", "Passa alla prossima canzone. (Sta suonando: Volare di Modugno. Se non c'è una coda, metti un brano simile.)"),
    ("paused", ("Volare",), "indietro", "Torna alla canzone precedente. (Sta suonando: Volare.)"),
    ("playing", ("Radio Uno", "", True), "avanti!", "avanti. (Sta suonando la radio: Radio Uno.)"),
    ("idle", ("Volare",), "avanti", ""), ("playing", None, "avanti", ""), ("playing", ("Volare",), "vai avanti con la storia", ""), ("playing", ("Volare",), "che ore sono", ""),
):
    e = Echo(state)
    if song: e.play(*song)
    for c.TOOLS_MCP_URL in ("", c.TOOLS_MCP_URL):
        check(sc.clear(e, text), want, f"{text!r} per l'agente ({state})")

e = Echo()
GO = ("musica_riproduci", {"richiesta": "Ninna Nanna Coro", "echo": "Cucina"}, False)
check([ask(e, "metti ninna nanna", "Ninna Nanna"), ask(e, "riproduci ninna nanna", "Ninna Nanna")], [None, None], "le prime due volte ci pensa l'agente")
check(ask(e, "Musica, ninna nanna!", "Ninna Nanna"), GO, "dalla terza no, comunque la chiedi")
sc._songs = None
check(ask(e, "metti ninna nanna", "Ninna Nanna"), GO, "resta dopo un riavvio")
ask(e, "No, non questa.")
check(sc.songs().known("ninna nanna"), None, "\"no\" subito dopo: la dimentica")
for undo in ("stop", "metti Volare"):
    [ask(e, "metti ninna nanna", "Ninna Nanna") for _ in range(3)]; ask(e, undo)
    check(sc.songs().known("ninna nanna"), None, f"\"{undo}\" subito dopo: la dimentica")
[ask(e, "metti ninna nanna", "Ninna Nanna") for _ in range(3)]
e.just_played = ("ninna nanna", time.monotonic() - sc.REGRET_S - 1); ask(e, "stop")
check(bool(sc.songs().known("ninna nanna")), True, "\"stop\" molto dopo è solo stop")
check((ask(e, "metti ninna nanna", "Altra canzone"), sc.songs().known("ninna nanna")), (GO, None), "ora il tool trova altro: la dimentica")
[ask(e, "metti ninna nanna", "Ninna Nanna") for _ in range(2)]; ask(e, "metti ninna nanna")
check(sc.songs().known("ninna nanna"), None, "il tool non ha fatto partire niente: la dimentica")
[ask(e, "metti jazz", f"Brano {i}") for i in range(4)]
check(sc.songs().known("jazz"), None, "ogni volta un brano diverso: sempre l'agente")
[ask(e, "metti deejay", "Deejay", live=True) for _ in range(3)]
check(sc.songs().known("deejay"), None, "una radio non è una canzone")
with mock.patch.object(c, "TOOLS_MCP_URL", ""):
    check((sc.find(Echo(), "avanti"), ask(e, "metti nuova", "Nuova"), "nuova" in sc.songs().items), (None, None, True), "senza TOOLS_MCP_URL fa tutto l'agente, ma i titoli li impara")

# i titoli per il riconoscimento vocale: solo se è partito quello chiesto
for (what, title, artist), want in {
    ("volare", "Volare (Nel blu dipinto di blu)", "Domenico Modugno"): "volare", ("volare modugno", "Volare", "Modugno"): "volare modugno",
    ("fred the palmer", "Una volta ancora", "Fred De Palma"): "Fred De Palma", ("trottorino amoroso", "Trottolino amoroso - Live", ""): "Trottolino amoroso",
    ("musica allegra", "Happy", "Pharrell Williams"): "", ("l'intervallo", "Ninna Nanna", "Coro"): "", ("ok", "Ok computer", ""): "", ("volare", "", ""): "",
}.items():
    check(sc.name(what, title, artist), want, f"{what} -> {title}, {artist}")
sc._songs = None; os.remove(sc.songs().path); sc._songs = None
ask(e, "metti Volare", "Volare"), ask(e, "metti musica allegra", "Happy"), ask(e, "metti ninna nanna", "Ninna Nanna")
ask(e, "metti la sigla", "Sigla", live=True)
check(sorted(sc.songs().titles()), ["ninna nanna", "volare"], "basta una volta; non le richieste generiche né le radio")
asked = [{"role": "user", "content": "Riproduci Anastasia."}, {"role": "assistant", "content": "Anastasia o principessa Anastasia?"}]
before = e.music.session; e.play("Principessa Anastasia", "Coro"); sc.played(e, "Principessa Anastasia.", before, asked)
check("principessa anastasia" in sc.songs().titles(), True, "anche la risposta a una domanda")
before = e.music.session; e.play("Ciao", "Coro"); sc.played(e, "La seconda.", before, asked); sc.played(e, "Ciao.", before, [{"role": "user", "content": "Chi sei?"}])
check(len(sc.songs().titles()), 3, "ma non \"la seconda\", né se non si parlava di canzoni")
with mock.patch.object(c, "LEARN_PHRASES", False):
    check(sc.songs().titles(), [], "LEARN_PHRASES=0: spento")


def serve():
    import uvicorn
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    m = MCPServer("finto")

    @m.tool()
    async def musica_controlla(azione: str) -> str:
        if azione == "precedente":
            return "Non c'è un brano precedente."                 # così il server MCP restituisce gli errori previsti
        if azione == "stop":
            raise ToolError("guasto")
        return "Ora in riproduzione: Volare\nRisposta per l'utente (dilla così, senza aggiungere altro): Passo al prossimo brano: Volare."

    @m.tool()
    async def muto() -> str:
        return "fatto"
    app = m.streamable_http_app(streamable_http_path="/")

    async def locked(scope, receive, send):
        if scope["type"] == "http" and dict(scope["headers"]).get(b"authorization") != b"Bearer chiave":
            await send({"type": "http.response.start", "status": 401, "headers": []}); await send({"type": "http.response.body", "body": b""})
            return
        await app(scope, receive, send)
    s = socket.socket(); s.bind(("127.0.0.1", 0)); s.listen()
    threading.Thread(target=lambda: uvicorn.Server(uvicorn.Config(locked, log_level="error")).run([s]), daemon=True).start()
    return f"http://127.0.0.1:{s.getsockname()[1]}/"


async def said(*a):
    try:
        return await sc.call(*a)
    except sc.ToolError as e:
        return f"errore: {e}"


async def main():
    check((await said("muto", {})).startswith("errore: 127.0.0.1: "), True, "server spento")
    c.TOOLS_MCP_URL, c.TOOLS_MCP_KEY = serve(), "chiave"
    await asyncio.sleep(1)
    t = time.monotonic()
    check(await said("musica_controlla", {"azione": "successivo"}), "Passo al prossimo brano: Volare.", "la frase per l'utente")
    print("una chiamata: %.2f s" % (time.monotonic() - t))
    check(await said("musica_controlla", {"azione": "precedente"}), "errore: Non c'è un brano precedente.", "errore restituito come testo")
    check((await said("musica_controlla", {"azione": "stop"})).endswith("guasto"), True, "errore del protocollo")
    check(await said("muto", {}), "errore: fatto", "nessuna frase da dire")
    check((await said("che_non_esiste", {})).startswith("errore: "), True, "tool che non c'è")
    c.TOOLS_MCP_KEY = "sbagliata"
    check((await said("muto", {})).startswith("errore: "), True, "chiave sbagliata")
    with mock.patch.object(sc, "CALL_S", 0.2), mock.patch.object(sc, "Client", side_effect=lambda *_: Slow()):
        check(await said("muto", {}), "errore: 127.0.0.1: TimeoutError", "troppo lento")


class Slow:
    async def __aenter__(self): await asyncio.sleep(9)
    async def __aexit__(self, *_): pass


asyncio.run(main())
print("\n".join("FAIL " + b for b in bad) or "ok: scorciatoie per la musica")
sys.exit(bool(bad))
