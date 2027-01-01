"""Scorciatoie per la musica: "avanti", "indietro" e le canzoni che chiedete spesso, chiamando il tool dell'agente senza passare da lui.

Funziona se TOOLS_MCP_URL è l'indirizzo del server MCP che usa l'agente, con i tool musica_controlla e musica_riproduci. Una canzone la prima
volta la cerca sempre l'agente: quando la stessa richiesta ha fatto partire lo stesso brano due volte, dalla terza ci pensa il bridge. Se il
tool non risponde o dà errore, la richiesta va all'agente come sempre."""
import asyncio
import dataclasses
import difflib
import logging
import os
import re
import time
from collections.abc import Callable

import httpx2
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client

from . import audio, config as c, phrases, quick

log = logging.getLogger("bridge")
CONNECT_S, CALL_S = 3, 60                                         # un server spento non deve far aspettare; cercare un brano può richiedere tempo
SAME = 2                                                          # quante volte lo stesso brano prima di fare da soli
KEEP_S, MOST = 60 * 86400, 200
TITLES = 40                                                       # quanti titoli già chiesti mandare al riconoscimento vocale
REGRET_S = 30                                                     # "no", "stop" o un'altra canzone entro questo tempo: non era quella

SONG = r"(?:canzone|brano|traccia|pezzo)"
GO = r"(?:(?:vai|passa|manda|metti|riproduci|suona|andiamo|fammi sentire) )?(?:(?:un po'|ancora) )?"
NEXT = re.compile(rf"(?:{GO}(?:avanti(?: (?:di |con )?(?:una|la|le)? ?{SONG})?|(?:alla |al |la |il )?(?:prossim[ao]|successiv[ao])(?: {SONG})?"
                  rf"|(?:alla |al |la |il |l' )?{SONG} (?:prossim[ao]|successiv[ao]|dopo)|un' ?altr[ao] {SONG}|un altr[ao] {SONG})"
                  rf"|(?:salta|cambia|skippa|skip|next)(?: (?:la |il |questa |questo )?{SONG})?|(?:questa|questo)(?: {SONG})? non mi piace)")
BACK = re.compile(rf"(?:(?:(?:vai|torna|manda|metti|rimetti|riproduci|fammi sentire) )?(?:indietro(?: (?:di )?una {SONG})?|(?:alla |al |la |il )?precedente(?: {SONG})?"
                  rf"|(?:alla |al |la |il )?{SONG} (?:precedente|di prima)|(?:a )?quell[ao] (?:di prima|precedente)))")
PLAY = re.compile(rf"(?:(?:metti|riproduci|suona|avvia|fai partire)(?:mi)?|(?:fammi|fai|facci) (?:sentire|ascoltare)|musica|canzone|voglio (?:sentire|ascoltare))"
                  rf" (?:(?:la|il|una|un) (?:{SONG}|musica) )?(?P<what>.+)")
# non è solo un titolo: c'è dell'altro da fare, o dipende da cosa si è detto prima
MORE = re.compile(r"\b(?:e|ed|poi|ma|tra|fra|dopo|prima|quando|finche|alle|solo|soltanto|volta|volte|ripeti|continuo|altr[aoie]|stess[aoie]|quest[aoie]|quell[aoie]"
                  r"|radio|podcast|volume|timer|minut[oi]|or[ae]|second[oi])\b")


class ToolError(Exception):
    pass


def spoken(result):
    """La frase da dire che c'è nella risposta del tool ("Risposta per l'utente (…): Ecco Volare."). Se non c'è non è andata bene: il server
    MCP restituisce gli errori come testo normale ("Nessun brano trovato…"), scritti per l'agente."""
    m = re.search(r"Risposta per l'utente(?: \([^)]*\))?: *(\S.*)", result, re.S)
    if not m:
        raise ToolError(" ".join(result.split())[:200] or "risposta vuota")
    return " ".join(m[1].split())


@dataclasses.dataclass
class Direct:
    """Un tool che il bridge chiama da solo. said: dalla risposta alla frase da dire, o ToolError; forget: se non riesce, dimentica;
    quiet: non dice niente se è partito un brano nuovo (a "avanti" risponde la musica, come fa Alexa)."""
    tool: str
    args: dict
    said: Callable = spoken
    forget: Callable = lambda: None
    quiet: bool = False


async def call(tool, args, said=spoken):
    """La frase da dire, dalla risposta del tool."""
    headers = {"Authorization": f"Bearer {c.TOOLS_MCP_KEY}"} if c.TOOLS_MCP_KEY else {}
    try:
        async with asyncio.timeout(CALL_S), httpx2.AsyncClient(headers=headers, trust_env=False, timeout=httpx2.Timeout(CALL_S, connect=CONNECT_S)) as http, \
                Client(streamable_http_client(c.TOOLS_MCP_URL, http_client=http)) as mcp:
            r = await mcp.call_tool(tool, args)
    except Exception as e:                                        # noqa: BLE001 - qualunque cosa sia, ci pensa l'agente
        while isinstance(e, ExceptionGroup):
            e = e.exceptions[0]
        raise ToolError(f"{audio.site(c.TOOLS_MCP_URL)}: {type(e).__name__}") from e
    text = "\n".join(getattr(x, "text", "") for x in r.content)
    if r.is_error:
        raise ToolError(" ".join(text.split())[:200] or "errore senza spiegazione")
    return said(text)


def wanted(text):
    """Il titolo chiesto: "Metti Ninna Nanna" -> "ninna nanna"; "" se non è (solo) la richiesta di una canzone."""
    s = quick.command(text) or ""
    m = not NEXT.fullmatch(s) and not BACK.fullmatch(s) and PLAY.fullmatch(s)
    return m["what"] if m and not MORE.search(m["what"]) else ""


def name(what, title, artist):
    """Il titolo o l'artista chiesto, se è quello partito: "fred the palmer" -> "Fred De Palma". "" se è partito altro: o non era un titolo
    ("musica allegra"), o era capito male."""
    k = phrases.key(what)
    if len(k) >= 4 and (k in phrases.key(f"{title} {artist}") or k in phrases.key(f"{artist} {title}")):
        return what
    parts = [p.strip() for p in (artist, *re.split(r" [-–|] |[(\[]", title)) if 0 < len(p.split()) <= 6]
    best = max(parts, key=lambda p: difflib.SequenceMatcher(None, k, phrases.key(p)).ratio(), default="")
    return best if best and difflib.SequenceMatcher(None, k, phrases.key(best)).ratio() >= 0.75 else ""


class Songs:
    """Titolo chiesto -> brano partito, in STATE_DIR/canzoni-imparate.json."""

    def __init__(self):
        self.path = os.path.join(c.STATE_DIR, "canzoni-imparate.json")
        self.items = phrases.load(self.path, lambda v: isinstance(v["title"], str) and isinstance(v["artist"], str) and v["times"] + v["last"] > 0)

    def started(self, what, title, artist):
        k, now, old = phrases.key(what), int(time.time()), self.items.get(phrases.key(what))
        same = old and (old["title"], old["artist"]) == (title, artist)
        self.items[k] = {"said": name(what, title, artist), "title": title, "artist": artist, "times": old["times"] + 1 if same else 1, "last": now}
        if self.items[k]["times"] == SAME:
            log.info("canzone imparata: %r è \"%s\"", what, title)
        kept = sorted((x for x in self.items.items() if x[1]["last"] > now - KEEP_S), key=lambda x: x[1]["last"])
        self.items = dict(kept[-MOST:])
        phrases.save(self.path, self.items)

    def titles(self):
        """Le canzoni e gli artisti già chiesti, dai più recenti: se il riconoscimento vocale è incerto li confronta con l'audio."""
        if not c.LEARN_PHRASES:
            return []
        kept = sorted((v for v in self.items.values() if v.get("said") and v["last"] > time.time() - KEEP_S), key=lambda v: -v["last"])
        return list(dict.fromkeys(v["said"] for v in kept))[:TITLES]

    def known(self, what):
        v = self.items.get(phrases.key(what)) if what else None
        return v if v and v["times"] >= SAME and v["last"] > time.time() - KEEP_S else None

    def forget(self, what):
        if self.items.pop(phrases.key(what), None):
            log.info("canzone dimenticata: %r, la prossima volta la cerca l'agente", what)
            phrases.save(self.path, self.items)


_songs = None


def songs():
    global _songs
    _songs = _songs or Songs()
    return _songs


def find(echo, text):
    """Il tool che il bridge può chiamare da solo, None se deve pensarci l'agente."""
    s = quick.command(text) if c.TOOLS_MCP_URL else None
    if not s:
        return None
    way = "successivo" if NEXT.fullmatch(s) else "precedente" if BACK.fullmatch(s) else ""
    if way:
        now = echo.music.status()                                 # senza musica "avanti" può voler dire altro
        return Direct("musica_controlla", {"azione": way}, quiet=True) if now["state"] != "idle" and not now.get("live") else None
    what = wanted(text)
    song = songs().known(what)
    if not song:
        return None
    return Direct("musica_riproduci", {"richiesta": f"{song['title']} {song['artist']}".strip(), "echo": echo.name},
                  forget=lambda: songs().forget(what))


def clear(echo, text):
    """"Vai avanti" per l'agente, che riceve solo queste parole: senza sapere che c'è della musica risponde che non c'è niente da continuare.
    "" se la frase va bene così."""
    s = quick.command(text) or ""
    if not NEXT.fullmatch(s) and not BACK.fullmatch(s):
        return ""
    song = echo.music.session
    if not song or echo.music.status()["state"] == "idle":
        return ""
    title = f"{song['title']} di {song['artist']}" if song.get("artist") else song["title"]
    title = title if title != song.get("url") else "musica"
    if song.get("live"):
        return f"{text.rstrip(' .!')}. (Sta suonando la radio: {title}.)"
    if BACK.fullmatch(s):
        return f"Torna alla canzone precedente. (Sta suonando: {title}.)"
    return f"Passa alla prossima canzone. (Sta suonando: {title}. Se non c'è una coda, metti un brano simile.)"


def after(echo, text, before, shortcut):
    """Dopo una richiesta: impara che brano è partito. before: la sessione della musica di prima; shortcut: se ha fatto da solo."""
    what, s = wanted(text), echo.music.session
    if not what:
        return
    if s is None or s is before:                                  # non è partito niente, non su questo Echo
        if shortcut:
            songs().forget(what)
        return
    if s.get("live"):                                             # una radio: non è un brano
        return
    song = songs().known(what)
    if shortcut and song and song["title"] != s["title"]:         # la ricerca ora trova altro
        songs().forget(what)
        return
    songs().started(what, s["title"], s.get("artist") or "")
    echo.just_played = (what, time.monotonic()) if shortcut else None


def played(echo, text, before, talk):
    """Dopo la risposta a una domanda ("Preferisci Anastasia o principessa Anastasia?" "Principessa Anastasia"): se è partita, è un titolo."""
    what, s = quick.command(text) or "", echo.music.session
    if s and s is not before and not s.get("live") and any(wanted(m["content"]) for m in talk if m["role"] == "user") \
            and name(wanted(text) or what, s["title"], s.get("artist") or ""):
        songs().started(wanted(text) or what, s["title"], s.get("artist") or "")


def regret(echo, text, stop):
    """Subito dopo una canzone partita da sola dici "no", "stop" o ne chiedi un'altra: non era quella."""
    just, echo.just_played = echo.just_played, None
    if just and time.monotonic() - just[1] < REGRET_S:
        other = wanted(text)
        if stop or re.match(r"(?:no|non)\b", text.strip().lower()) or other and phrases.key(other) != phrases.key(just[0]):
            songs().forget(just[0])
