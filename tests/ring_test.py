"""Frasi che fermano la suoneria di un timer o di una sveglia senza passare dall'agente, e quelle che devono arrivargli."""
import os, sys
from types import SimpleNamespace as N
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from echobridge.esphome_echo import EsphomeEcho

YES = ("Ferma il timer.", "ferma il timer della pasta", "Spegni la sveglia", "spegnila", "Fermalo!", "Basta così", "Basta, grazie.", "stop",
       "Stop timer", "ok basta", "basta con questa sveglia", "Disattiva l'allarme", "fermati", "annulla il timer", "Ferma la sveglia delle 7")
NO = ("ferma la musica", "spegni la luce", "quanto manca al timer?", "metti un timer di 5 minuti", "chiudi le tapparelle", "basta che mi dici l'ora",
      "annulla il timer del forno e accendi la luce", "annulla la sveglia di domani", "cancella la sveglia di lunedì", "annulla il timer del forno",
      "ferma il timer tra 5 minuti", "che ore sono?", "annulla tutti i timer", "")
bad = []


def echo(ringing=True, button=True):
    return N(by_id={"timer_ringing": N(key=1), **({"stop_ringing": N(key=2)} if button else {})}, states={1: N(state=ringing)},
             planner=N(timers_list=lambda: [{"name": "forno"}, {"name": ""}]))          # quello del forno è ancora in corso


for e, texts, want in ((echo(), YES, True), (echo(), NO, False), (echo(False), YES, False), (echo(button=False), YES, False)):
    bad += [f"{t!r}: atteso {want}" for t in texts if EsphomeEcho.rings_for(e, t) is not want]
print("\n".join("FAIL " + b for b in bad) or "ok: suoneria")
sys.exit(bool(bad))
