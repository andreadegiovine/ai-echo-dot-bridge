"""Quando il riconoscimento non è sicuro: "Hai detto …?", la risposta, e cosa arriva all'agente."""
import os
import sys
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from echobridge import config as c, speech  # noqa: E402
from echobridge.esphome_echo import EsphomeEcho  # noqa: E402

MAYBE, REPEAT = "Non ho capito bene. Hai detto: {}?", "Scusa, non ho capito. Puoi ripetere?"
CASES = [  # (cosa hai detto, sicurezza)…, cosa arriva all'agente oppure (cosa dice l'Echo, se riascolta)
    ([("Che ore sono?", 0.95)], ["Che ore sono?"]),
    ([("Metti col play.", 0.75), ("Sì, grazie.", 0.9)], [(MAYBE.format("Metti col play"), True), "Metti col play."]),
    ([("Metti col play.", 0.75), ("C.", 0.7)], [(MAYBE.format("Metti col play"), True), "Metti col play."]),
    ([("Metti col play.", 0.75), ("No, ho detto metti i Coldplay.", 0.9)], [(MAYBE.format("Metti col play"), True), "metti i Coldplay."]),
    ([("Metti col play.", 0.75), ("Metti i Coldplay.", 0.9)], [(MAYBE.format("Metti col play"), True), "Metti i Coldplay."]),
    ([("Metti col play.", 0.75), ("Metti col play", 0.75)], [(MAYBE.format("Metti col play"), True), "Metti col play"]),      # lo ridici uguale: è quello
    ([("Metti col play.", 0.75), ("No.", 0.9), ("Metti i Coldplay.", 0.9)], [(MAYBE.format("Metti col play"), True), ("Ripeti pure.", True), "Metti i Coldplay."]),
    ([("Metti col play.", 0.75), ("Lascia stare.", 0.9)], [(MAYBE.format("Metti col play"), True), ("Va bene.", False)]),
    ([("Mata.", 0.75), ("Marta.", 0.95)], [(REPEAT, True), "Marta."]),                                  # una parola: ridirla non aiuta
    ([("E tutta questa gente", 0.5), ("mentre lava i piatti", 0.6)], [(REPEAT, True), ("Scusa, non ho capito.", False)]),
    ([("Riproducimi in anatema.", 0.75, "riproduci ninna nanna."), ("Sì.", 0.9)], [(MAYBE.format("riproduci ninna nanna"), True), "riproduci ninna nanna."]),
    ([("Fermentare.", 0.4, "ferma il timer!"), ("No, vai avanti.", 0.9)], [(MAYBE.format("ferma il timer"), True), "vai avanti."]),
    ([("Timer di 9 minuti.", 0.75, "timer di 5 minuti."), ("Sì.", 0.9)], [(MAYBE.format("Timer di 9 minuti"), True), "Timer di 9 minuti."]),
    ([("Posso un timer di nove minuti?", 0.75, "imposta un timer di 9 minuti.")], [(MAYBE.format("imposta un timer di 9 minuti"), True)]),
    # il motore era abbastanza sicuro, ma una canzone già chiesta è molto vicina: chiede, e non insiste
    ([("Riproduci il dottorino amoroso.", 0.9, "riproduci trottolino amoroso"), ("Sì.", 0.9)], [(MAYBE.format("riproduci trottolino amoroso"), True), "riproduci trottolino amoroso"]),
    ([("Riproduci il dottorino amoroso.", 0.9, "riproduci trottolino amoroso"), ("No, riproduci il dottorino amoroso.", 0.9, "riproduci trottolino amoroso")],
     [(MAYBE.format("riproduci trottolino amoroso"), True), "riproduci il dottorino amoroso."]),
    ([("Stop.", 0.4)], ["Stop."]),
    ([("No.", 0.9)], ["No."]),                                    # risposta a una domanda dell'agente, non del bridge
]


def run(said):
    e, out = object.__new__(EsphomeEcho), []
    with mock.patch.object(EsphomeEcho, "name", "Echo", create=True):
        for text, sure, *maybe in said:
            ask, question = e._sure(speech.Heard(text, sure, False, *maybe), text)
            out.append(question or ask)
    return out


bad = 0
for said, want in CASES:
    got = run(said)
    bad += got != want
    print("ok  " if got == want else "FAIL", said, "->", got)
c.STT_CONFIDENCE = 0
ok = run([("Metti col play.", 0.1)]) == ["Metti col play."] and run([("Mah", 0.0)]) == ["Mah"]
c.STT_CONFIDENCE, c.FOLLOWUP = 0.82, False
ok &= run([("Metti col play.", 0.1)]) == ["Metti col play."]      # senza riascolto non può chiedere
print("ok  " if ok else "FAIL", "STT_CONFIDENCE=0 o FOLLOWUP=0: mai domande")
for text in ("Metti un timer di.", "Accendi la luce di...", "Quanto fa 5 per?", "Spegni la luce della", "Ricordami che", "Chiama."):
    bad += not speech.unfinished(text) and not print("FAIL a metà:", text)
for text in ("Che ore sono?", "Sì.", "La seconda.", "Chi è?", "Spegnila.", "Metti Rai Uno.", "Metti i Coldplay.", "La porta è chiusa.", "Quella di prima.", ""):
    bad += speech.unfinished(text) and not print("FAIL finita:", text)
sys.exit(bool(bad or not ok))
