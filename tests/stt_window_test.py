"""Finestra breve di Whisper: durata scelta e copie tolte, senza scaricare modelli."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from echobridge.stt_server import once, window  # noqa: E402

ONCE = {
    "Riproduci Zecchino d'Oro. Riproduci Zecchino d'Oro.": "Riproduci Zecchino d'Oro.",
    "Spegni tutte le luci, spegni tutte le luci, spegni tut": "Spegni tutte le luci,",
    "Alexa, avanti.": "Alexa, avanti.",
    "avanti avanti": "avanti avanti",
    "Accendi la luce della cucina e la luce del bagno": "Accendi la luce della cucina e la luce del bagno",
    "... ... ...": "",
    "": "",
}
WINDOW = {100: 1000, 600: 1000, 950: 1250, 1500: 1800, 2900: 3000}
bad = [(a, once(a), b) for a, b in ONCE.items() if once(a) != b] + [(a, window(a), b) for a, b in WINDOW.items() if window(a) != b]
for a, got, want in bad:
    print(f"FAIL {a!r}: {got!r}, atteso {want!r}")
print(f"finestra breve: {len(ONCE) + len(WINDOW) - len(bad)}/{len(ONCE) + len(WINDOW)}")
sys.exit(bool(bad))
