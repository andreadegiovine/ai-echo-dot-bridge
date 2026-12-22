"""Numeri, ore e simboli in parole (echobridge/tts_server.py)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from echobridge.tts_server import spoken  # noqa: E402

CASES = {
    "In camera ci sono 19,5°C.": "In camera ci sono diciannove virgola cinque gradi.",
    "Domani 22° e il 30% di pioggia.": "Domani ventidue gradi e il trenta per cento di pioggia.",
    "Sveglia alle 7:30.": "Sveglia alle sette e trenta.",
    "Sveglia alle 7.30 di domani.": "Sveglia alle sette e trenta di domani.",
    "Sono le 18:00, -3 gradi.": "Sono le diciotto, meno tre gradi.",
    "Il 1 gennaio.": "Il primo gennaio.",
    "Costa 1.250,50 €.": "Costa milleduecentocinquanta virgola cinquanta euro.",
    "Pesa 12,05 chili.": "Pesa dodici virgola zero cinque chili.",
    "1°C": "un grado",
    "Tra 1 minuto, 21 gradi": "Tra un minuto, ventuno gradi",
    "Presa PT80 a 1500 W": "Presa PT80 a millecinquecento watt",
    "Ho acceso la luce.": "Ho acceso la luce.",
}
bad = [(t, spoken(t), want) for t, want in CASES.items() if spoken(t) != want]
for t, got, want in bad:
    print(f"FAIL {t!r}: {got!r}, atteso {want!r}")
print(f"numeri in parole: {len(CASES) - len(bad)}/{len(CASES)}")
sys.exit(bool(bad))
