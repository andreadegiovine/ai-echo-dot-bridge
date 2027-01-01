"""La risposta dell'agente, a pezzi, divisa in frasi da dire (speech.sentences), e i nuovi tentativi se llama.cpp si sta riavviando."""
import asyncio
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from echobridge import config as c, speech  # noqa: E402

bad = []


def check(ok, what, info=""):
    print("ok  " if ok else "FAIL", what, info)
    if not ok:
        bad.append(what)


async def stream(*pieces, closed=None):
    """I pezzi dell'agente; un numero è una pausa in secondi."""
    try:
        for p in pieces:
            if isinstance(p, Exception):
                raise p
            await asyncio.sleep(p if isinstance(p, float) else 0)
            if isinstance(p, str):
                yield p
    finally:
        if closed is not None:
            closed.append(True)


async def said(*pieces):
    return [s async for s in speech.sentences(stream(*pieces))]


def letters(text):
    return list(text)


async def splitting():
    for text, want in (
        ("La temperatura in salotto è di 19.5 gradi. Fuori fa più freddo.", ["La temperatura in salotto è di 19.5 gradi.", "Fuori fa più freddo."]),
        ("Il film comincia alle 21:30 su Rai 1.", ["Il film comincia alle 21:30 su Rai 1."]),
        ("Costa circa 1.200 euro. Te lo ordino?", ["Costa circa 1.200 euro.", "Te lo ordino?"]),
        ("Certo! Ecco il meteo di domani. Porta l'ombrello.", ["Certo! Ecco il meteo di domani.", "Porta l'ombrello."]),
        ("Ok.", ["Ok."]), ("Sì. No.", ["Sì. No."]), ("", []), ("  \n ", []), ("Senza punto finale", ["Senza punto finale"]),
        ("Domani piove e poi torna il sole, con venti gradi a Roma e dintorni, e un po' di vento sulla costa.",
         ["Domani piove e poi torna il sole,", "con venti gradi a Roma e dintorni, e un po' di vento sulla costa."]),
        ("<think>vediamo. forse. sì.</think>Ho acceso la luce. Serve altro?", ["Ho acceso la luce.", "Serve altro?"]),
        ("<think>mai finito. di pensare.", []),
        ("Ti serve questo:\n- latte\n- pane\n- uova\nTutto qui.", ["Ti serve questo:", "latte, pane", "uova, Tutto qui."]),
    ):
        for how, pieces in (("lettera per lettera", letters(text)), ("tutto insieme", [text])):
            got = await said(*pieces)
            check(got == want, f"{text[:45]!r} {how}", "" if got == want else got)


async def timing():
    began, when = time.monotonic(), []
    async for s in speech.sentences(stream("Certo!", " Ecco", " il", " meteo.", 0.02, " Domani", 0.5, " piove.")):
        when.append((s, time.monotonic() - began))
    check(when[0][0] == "Certo! Ecco il meteo." and when[0][1] < 0.3, "\"Certo!\" non blocca la voce fino in fondo", when)
    began, when = time.monotonic(), []
    async for s in speech.sentences(stream("Cerco sul web.", 1.5, "Trovato:", " 12", " gradi.")):
        when.append((s, time.monotonic() - began))
    check([s for s, _ in when] == ["Cerco sul web.", "Trovato: 12 gradi."] and when[0][1] < 1, "un tool lungo: quello che c'è già si dice subito", when)
    got = await said("Sono le 21:", 0.1, "30 in punto, ora di casa.")
    check(got == ["Sono le 21:30 in punto, ora di casa."], "l'orario arriva in due pezzi vicini", got)


async def ending():
    got = []
    try:
        async for s in speech.sentences(stream("Prima frase intera. ", "Seconda.", speech.AgentError("boom"))):
            got.append(s)
    except speech.AgentError:
        got.append("errore")
    check(got == ["Prima frase intera.", "Seconda.", "errore"], "un errore a metà arriva dopo le frasi già dette", got)
    closed = []
    async for _ in (g := speech.sentences(stream("Prima frase intera. ", "Seconda", 30.0, closed=closed))):
        break
    await g.aclose()
    check(closed == [True], "chi smette di ascoltare ferma l'agente")
    closed = []

    async def listen():
        async for _ in speech.sentences(stream("Ciao", 30.0, closed=closed)):
            pass
    t = asyncio.create_task(listen())
    await asyncio.sleep(0.1)
    t.cancel()
    await asyncio.gather(t, return_exceptions=True)
    check(closed == [True], "anche \"Alexa, stop\" prima della prima frase")


async def restarting():
    calls = []

    async def llama(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        await reader.readexactly(int(head.lower().split(b"content-length: ")[1].split(b"\r\n")[0]))
        calls.append(answers.pop(0) if answers else 200)
        if calls[-1] != 200:
            b = json.dumps({"error": {"message": "Loading model"}}).encode()
            writer.write(b"HTTP/1.1 %d X\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % (calls[-1], len(b)) + b)
        else:
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n"
                         b'data: {"choices":[{"delta":{"content":"Eccomi qui."}}]}\n\n')
            if cut:
                writer.write(b'data: {"error":{"code":500,"message":"rotto"}}\n\n')
            writer.write(b"data: [DONE]\n\n")
        await writer.drain()
        writer.close()

    async def ask():
        calls.clear()
        out, began = [], time.monotonic()
        try:
            async for s in speech.sentences(speech.ask_agent([{"role": "user", "content": "ciao"}])):
                out.append(s)
        except Exception as e:                                    # noqa: BLE001
            out.append(type(e).__name__)
        return out, list(calls), time.monotonic() - began
    port, answers, cut = 18977, [], False
    c.LLM_URL = f"http://127.0.0.1:{port}/v1/chat/completions"
    asking = asyncio.create_task(ask())
    await asyncio.sleep(0.5)                                      # intanto la porta è chiusa
    server = await asyncio.start_server(llama, "127.0.0.1", port)
    r = await asking
    check(r[0] == ["Eccomi qui."] and r[1] == [200], "connessione rifiutata: riprova e risponde", r)
    answers[:] = [503, 503]
    r = await ask()
    check(r[0] == ["Eccomi qui."] and r[1] == [503, 503, 200], "modello in caricamento: aspetta", r)
    answers[:] = [500, 200]
    r = await ask()
    check(r[1] == [500] and len(r[0]) == 1, "gli altri errori non si ripetono", r)
    cut = True
    r = await ask()
    check(r[1] == [200] and r[0][0] == "Eccomi qui." and len(r[0]) == 2, "un errore a risposta cominciata nemmeno: il tool potrebbe aver già agito", r)
    server.close()
    speech.RETRY_S = 0.5
    r = await ask()
    check(r[1] == [] and len(r[0]) == 1 and r[2] < 2, "se non torna lo dice", r)


async def main():
    await splitting()
    await asyncio.gather(timing(), ending())
    await restarting()

asyncio.run(main())
sys.exit(bool(bad))
