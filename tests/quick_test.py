"""Risposte immediate senza agente (echobridge/quick.py): cosa fanno, cosa dicono, e le frasi che devono restare all'agente."""
import datetime as dt, os, sys
from types import SimpleNamespace as N
os.environ.setdefault("STATE_DIR", "/nonexistent")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from echobridge import planner, quick

bad = []


def check(got, want, what):
    if got != want:
        bad.append(f"{what}: {got!r}, atteso {want!r}")


class Echo(N):
    """Timer veri del pianificatore, volume e musica finti."""
    def __init__(self, timers=(), volume=0.4, music="idle"):
        p = planner.Planner.__new__(planner.Planner)
        p.echo, p.s = N(name="Echo"), {"timers": []}
        p.save = p._send_timer = p._timer_event = lambda *a, **k: None
        super().__init__(name="Echo", planner=p, vol=volume, did=[], music=N(status=lambda: {"state": music}))
        for s, n in timers:
            p.timer_start(s, n)

    def volume(self): return self.vol
    def set_volume(self, v): self.did.append(round(v * 100))
    def media(self, command): self.did.append(command)


NOW = dt.datetime(2026, 12, 31, 15, 7)
for text, want in {
    "Che ore sono?": "Sono le 15:07.", "che ora è": "Sono le 15:07.", "Mi dici l'ora per favore?": "Sono le 15:07.",
    "Scusa, sai dirmi che ore sono?": "Sono le 15:07.", "Che giorno è oggi?": "Oggi è giovedì 31 dicembre.", "che giorno è": "Oggi è giovedì 31 dicembre.",
    "Che giorno è domani?": "Domani è venerdì 1 gennaio.", "che giorno era ieri": "Ieri era mercoledì 30 dicembre.",
    **dict.fromkeys(("Che giorno siamo oggi?", "In che giorno siamo?", "Che data abbiamo oggi?", "Qual è la data di oggi?", "Oggi che giorno abbiamo?", "E che giorno è oggi?", "Giorno di oggi"), "Oggi è giovedì 31 dicembre."),
    "Domani che giorno è?": "Domani è venerdì 1 gennaio.", "Che mese è?": "Siamo a dicembre.", "che giorno è oggi a Tokyo": None, "che giorno abbiamo la visita": None, "che giorno è la partita": None, "Giorno!": None,
    "Orario": "Sono le 15:07.", "Data.": "Oggi è giovedì 31 dicembre.", "Quanti ne abbiamo oggi?": "Oggi è giovedì 31 dicembre.", "In che anno siamo?": "Siamo nel 2026.",
    "Che ore sono a Tokyo?": None, "che giorno è Natale?": None, "a che ora tramonta il sole": None, "che ore sono e che tempo fa": None,
}.items():
    check(quick.clock(quick.command(text), NOW), want, text)
for h, m, want in ((0, 0, "È mezzanotte."), (0, 5, "È mezzanotte e 5."), (1, 0, "È l'una."), (1, 20, "È l'una e 20."), (13, 0, "Sono le 13:00.")):
    check(quick.say_time(dt.datetime(2026, 1, 1, h, m)), want, f"{h}:{m}")

for text, want in {
    "10 minuti": 600, "dieci minuti": 600, "un minuto": 60, "un minuto e mezzo": 90, "un'ora": 3600, "un'ora e mezza": 5400, "mezz'ora": 1800, "mezzora": 1800,
    "un quarto d'ora": 900, "tre quarti d'ora": 2700, "1 ora e 20": 4800, "due ore e un quarto": 8100, "1 ora, 20 minuti e 5 secondi": 4805,
    "ventitré minuti": 1380, "90 secondi": 90, "10 minuti e 30": 630, "un'ora e dieci minuti": 4200,
    "10": None, "10 secondi e 5": None, "1,5 ore": None, "zero minuti": None, "0 minuti": None, "minuti": None, "": None,
}.items():
    s = quick.command(text)
    check(quick.seconds(s) if s else None, want, text)
for s, want in ((5, "5 secondi"), (60, "un minuto"), (61, "un minuto e un secondo"), (600, "10 minuti"), (3600, "un'ora"), (3725, "un'ora e 2 minuti"), (0, "meno di un secondo")):
    check(quick.spell(s), want, f"{s} s")

START = {
    "Metti un timer di 10 minuti.": (600, "", "Timer di 10 minuti, da adesso."),
    "Alexa imposta un timer da dieci minuti per la pasta": None,                    # "Alexa" lo toglie chi trascrive
    "Imposta un timer da dieci minuti per la pasta": (600, "pasta", "Timer per la pasta di 10 minuti, da adesso."),
    "Metti un timer per il caffè di 3 minuti": (180, "caffè", "Timer per il caffè di 3 minuti, da adesso."),
    "timer 5 minuti": (300, "", "Timer di 5 minuti, da adesso."), "Timer di mezz'ora, grazie": (1800, "", "Timer di 30 minuti, da adesso."),
    "Puoi mettere un timer di un'ora e mezza?": (5400, "", "Timer di un'ora e 30 minuti, da adesso."),
    "metti un altro timer di 2 minuti per l'uovo": (120, "uovo", "Timer per l'uovo di 2 minuti, da adesso."),
    "metti un timer per la torta di mele di 40 minuti": (2400, "torta di mele", "Timer per la torta di mele di 40 minuti, da adesso."),
    **dict.fromkeys(("Metti un timer", "metti un timer di 10 minuti e spegni la luce", "metti un timer di 10 minuti per spegnere la luce",
                     "metti un timer di 10 minuti per la pasta e accendi la luce", "timer di 10 minuti per la pasta in cucina", "non mettere un timer di 10 minuti",
                     "metti un timer di 1,5 ore", "metti un timer alle 7:30", "metti un timer di 40 giorni", "aggiungi 5 minuti al timer", "metti un timer di 2000 ore",
                     "svegliami tra 10 minuti", "metti la sveglia alle 7", 'La richiesta è "timer di 10 minuti" o "timer di 2 minuti"')),
}
for text, want in START.items():
    e = Echo(); said = quick.answer(e, text)
    check([(t["total"], t["name"], said) for t in e.planner.s["timers"]], [want] if want else [], text)
    if not want: check(said, None, text)

ONE, TWO = [(600, "")], [(600, "pasta"), (1800, "")]
for timers, text, want, stay in (
    (ONE, "quanto manca?", "Mancano 10 minuti.", 1), (ONE, "Quanto manca al timer?", "Mancano 10 minuti.", 1), ([(60, "")], "quanto tempo rimane", "Manca un minuto.", 1),
    (TWO, "quanto manca al timer della pasta", "Al timer pasta mancano 10 minuti.", 2), (TWO, "quanto manca alla pasta", "Al timer pasta mancano 10 minuti.", 2),
    (TWO, "quanto manca", "Hai 2 timer: timer pasta, mancano 10 minuti; timer di 30 minuti, mancano 30 minuti.", 2),
    ([(180, "caffè")], "quanto manca al caffè", "Al timer caffè mancano 3 minuti.", 1),
    ([], "quanto manca al timer", "Non c'è nessun timer in corso.", 0), ([], "quanto manca", None, 0), (ONE, "quanto manca alla lavatrice", None, 1),
    (TWO, "quanto manca alla lavatrice", None, 2), (ONE, "quanto manca a Natale", None, 1),
    (ONE, "Annulla il timer.", "Timer annullato.", 0), (ONE, "ferma il timer", "Timer annullato.", 0), (ONE, "Timer, stop!", "Timer annullato.", 0), (TWO, "timer stop", None, 2), ([], "annulla il timer", "Non c'è nessun timer in corso.", 0),
    (TWO, "annulla il timer", None, 2), (TWO, "annulla il timer della pasta", "Timer pasta annullato.", 1), (TWO, "cancella il timer da 30 minuti", "Timer annullato.", 1),
    (TWO, "annulla tutti i timer", "Ho annullato 2 timer.", 0), (TWO, "annulla il timer del forno", None, 2), (TWO, "annulla tutto", None, 2),
    ([(4800, ""), (600, "")], "annulla il timer da un'ora e venti", "Timer annullato.", 1), (TWO, "annulla il timer della pasta e metti la radio", None, 2), (ONE, "annulla la sveglia", None, 1), (ONE, "non annullare il timer", None, 1),
):
    e = Echo(timers); check((quick.answer(e, text), len(e.planner.s["timers"])), (want, stay), f"{text} con {len(timers)} timer")
e = Echo(ONE); e.planner.timer_pause(); check(quick.answer(e, "quanto manca"), "Mancano 10 minuti, ma è in pausa.", "in pausa")

for text, want, did in (
    ("Volume a 5", "Volume a 5.", 50), ("metti il volume al cinque", "Volume a 5.", 50), ("alza il volume a 7", "Volume a 7.", 70), ("volume 10", "Volume a 10.", 100),
    ("volume al 35%", "Volume al 35 per cento.", 35), ("volume al 5 per cento", "Volume al 5 per cento.", 5), ("volume a zero", "Volume a 0.", 0), ("volume a uno", "Volume a 1.", 10), ("volume al massimo", "Volume a 10.", 100),
    ("Alza il volume", "Volume a 5.", 50), ("Aumenta il volume", "Volume a 5.", 50), ("abbassa un po' il volume", "Volume a 3.", 30), ("alza il volume di 2", "Volume a 6.", 60), ("abbassa la musica", "Volume a 3.", 30),
    ("Più forte!", "Volume a 5.", 50), ("più piano", "Volume a 3.", 30), ("meno forte", "Volume a 3.", 30), ("A quanto è il volume?", "Il volume è a 4.", None),
    ("volume a 500", None, None), ("alza il volume della tv", None, None), ("abbassa le tapparelle", None, None), ("alza", None, None),
    ("volume a 5 e spegni la luce", None, None), ("metti il volume a 5 in camera", None, None), ("alza la luce", None, None),
):
    e = Echo(); check((quick.answer(e, text), e.did), (want, [did] if did is not None else []), text)
e = Echo(volume=None); check((quick.answer(e, "alza il volume"), quick.answer(e, "volume a 3"), e.did), (None, "Volume a 3.", [30]), "volume non noto")

for state, text, did in (("playing", "Pausa.", "pause"), ("interrupted", "metti in pausa la musica", "pause"), ("paused", "Riprendi", "resume"), ("paused", "continua la musica", "resume"),
                         ("idle", "pausa", None), ("idle", "riprendi", None), ("playing", "riprendi", None), ("playing", "metti in pausa il robot", None),
                         ("playing", "canzone successiva", None), ("playing", "metti Volare", None), ("paused", "continua la storia", None)):
    e = Echo(music=state); check((quick.answer(e, text), e.did), ("" if did else None, [did] if did else []), f"{text} ({state})")
for text in ("", "...", "sì", "che tempo fa domani", "spegni la luce", "stop", "grazie", "accendi la tv"):
    check(quick.answer(Echo(ONE), text), None, text)
e = Echo(ONE); e.planner = None; quick.log.disabled = True
check(quick.answer(e, "quanto manca"), None, "un errore imprevisto: ci pensa l'agente")
print("\n".join("FAIL " + b for b in bad) or "ok: risposte immediate")
sys.exit(bool(bad))
