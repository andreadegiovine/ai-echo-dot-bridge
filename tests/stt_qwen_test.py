"""Qwen3-ASR: vocabolario e rumore riconosciuto, senza scaricare il modello."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from echobridge.stt_qwen import BASE, recited, vocabulary  # noqa: E402

V = vocabulary(" Reggio nell'Emilia, Verona,, verona, Coldplay ")
RECITED = {
    "Reggio nell'Emilia Verona Coldplay tapparella Zecchino d'Oro asciugatrice": True,
    "Tapparella, asciugatrice.": True,
    "tapparella": False,
    "Coldplay.": False,
    "sì.": False,
    "": False,
    "Quanti abitanti fa Reggio nell'Emilia?": False,
    "Verona, che tempo fa a Verona": False,
    "apri la tapparella e avvia l'asciugatrice": False,
}
bad = [(a, recited(a, V), b) for a, b in RECITED.items() if recited(a, V) != b]
if V != ["Reggio nell'Emilia", "Verona", "Coldplay", *BASE]:
    bad.append(("vocabolario", V, ""))
if vocabulary("") != BASE:
    bad.append(("vocabolario vuoto", vocabulary(""), BASE))
for a, got, want in bad:
    print(f"FAIL {a!r}: {got!r}, atteso {want!r}")
print(f"qwen: {len(RECITED) + 2 - len(bad)}/{len(RECITED) + 2}")
sys.exit(bool(bad))
