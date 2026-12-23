"""Qwen3-ASR: vocabolario e rumore riconosciuto, senza scaricare il modello."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from echobridge.stt_qwen import BASE, recited, vocabulary  # noqa: E402

V = vocabulary(" San Giovanni la Punta, Catania,, catania, Coldplay ")
RECITED = {
    "San Giovanni la Punta Catania Coldplay tapparella Zecchino d'Oro asciugatrice": True,
    "Tapparella, asciugatrice.": True,
    "tapparella": False,
    "Coldplay.": False,
    "sì.": False,
    "": False,
    "Quanti abitanti fa San Giovanni la Punta?": False,
    "Catania, che tempo fa a Catania": False,
    "apri la tapparella e avvia l'asciugatrice": False,
}
bad = [(a, recited(a, V), b) for a, b in RECITED.items() if recited(a, V) != b]
if V != ["San Giovanni la Punta", "Catania", "Coldplay", *BASE]:
    bad.append(("vocabolario", V, ""))
if vocabulary("") != BASE:
    bad.append(("vocabolario vuoto", vocabulary(""), BASE))
for a, got, want in bad:
    print(f"FAIL {a!r}: {got!r}, atteso {want!r}")
print(f"qwen: {len(RECITED) + 2 - len(bad)}/{len(RECITED) + 2}")
sys.exit(bool(bad))
