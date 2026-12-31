"""Le frasi che si dicono davvero in casa, imparate dalle richieste capite bene e tenute in STATE_DIR/frasi-imparate.json.

Quando il riconoscimento vocale non è sicuro (stt_cohere.py), fra queste cerca quella che somiglia di più all'audio, e il bridge
chiede "Hai detto: riproduci ninna nanna?" invece di "Hai detto: riproducimi in anatema?"."""
import json
import logging
import os
import re
import time

from num2words import num2words

from . import config as c

log = logging.getLogger("bridge")
USUAL = 2                                                         # quante volte detta prima di contare: la TV non si ripete
KEEP_S = 60 * 86400                                               # poi si dimentica
MOST, SENT = 300, 40                                              # quante tenerne, quante mandarne al riconoscimento


def key(text):
    """Uguale per frasi uguali a parte maiuscole, punteggiatura, spazi e numeri in cifre o in parole."""
    return re.sub(r"[\W_]", "", re.sub(r"\d{1,12}", lambda m: num2words(int(m.group()), lang="it"), text.lower()))


def load(path, good):
    """Quello che si è imparato; vuoto se il file non c'è o è rovinato."""
    try:
        with open(path) as f:
            return {k: v for k, v in json.load(f).items() if good(v)}
    except FileNotFoundError:
        pass
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as e:
        log.warning("%s non leggibile, ricomincio da capo: %s", os.path.basename(path), e)
    return {}


def save(path, items):
    try:
        os.makedirs(c.STATE_DIR, mode=0o700, exist_ok=True)
        with open(path + ".tmp", "w", opener=lambda p, flags: os.open(p, flags, 0o600)) as f:
            json.dump(items, f, ensure_ascii=False, indent=1)
        os.replace(path + ".tmp", path)
    except OSError as e:
        log.warning("%s non salvato: %s", os.path.basename(path), e)


class Phrases:
    def __init__(self):
        self.path = os.path.join(c.STATE_DIR, "frasi-imparate.json")
        self.items = load(self.path, lambda v: isinstance(v["text"], str) and v["times"] + v["last"] > 0)

    def heard(self, text):
        """Una richiesta capita bene. Le parole singole no ("stop", "grazie"): sono troppo facili da confondere."""
        text = " ".join(text.split())
        if not c.LEARN_PHRASES or not 2 <= len(text.split()) <= 10:
            return
        now, k = time.time(), key(text)
        times = self.items.get(k, {"times": 0})["times"] + 1
        self.items[k] = {"text": text, "times": times, "last": int(now)}
        if times == USUAL:
            log.info("frase di casa imparata: %r", text)
        kept = sorted((x for x in self.items.items() if x[1]["last"] > now - KEEP_S), key=lambda x: (x[1]["times"] >= USUAL, x[1]["last"]))
        self.items = dict(kept[-MOST:])
        save(self.path, self.items)

    def usual(self):
        """Quelle dette più spesso."""
        if not c.LEARN_PHRASES:
            return []
        good = [v for v in self.items.values() if v["times"] >= USUAL and v["last"] > time.time() - KEEP_S]
        return [v["text"] for v in sorted(good, key=lambda v: (-v["times"], -v["last"]))[:SENT]]


_house = None


def house():
    global _house
    _house = _house or Phrases()
    return _house
