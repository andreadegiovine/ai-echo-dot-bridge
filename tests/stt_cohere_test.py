"""Cohere Transcribe: frasi.txt, vantaggio delle frasi e dei nomi di casa, spettrogramma. Senza scaricare il modello."""
import os
import sys

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from echobridge.stt_cohere import EOS, FAR, PHRASE, WORD, Bias, Model, expand, features, forms, int8, key, read_phrases  # noqa: E402

ALL = read_phrases(os.path.join(ROOT, "frasi.txt"))
B = Bias(ALL, ["Alexa", "Reggio nell'Emilia", " Coldplay", ""])
L = {"stanza": ["cucina", "bagno"]}


def error(line):
    try:
        expand(line, L)
    except ValueError:
        return True


def pb(field, b):
    return bytes([field << 3 | 2, len(b)]) + b


def tiny(attribute=b""):                                          # ModelProto: ir_version, graph con due nodi e un nome
    return bytes([8, 8]) + pb(7, pb(1, pb(1, b"x") + pb(4, b"MatMulNBits") + attribute) + pb(1, pb(4, b"Add")) + pb(2, b"grafo"))


LEVEL = pb(5, pb(1, b"accuracy_level") + bytes([24, 4, 160, 1, 2]))
class Letters(Model):
    """Al posto del modello: un token a lettera, e ogni lettera diversa da quella "sentita" costa 4."""

    def __init__(self, heard):
        self.heard, self.tok, self.steps = heard, self, 0

    def encode(self, text, add_special_tokens):
        return type("", (), {"ids": [ord(ch) + 1000 for ch in text]})

    def step(self, hidden, ids, past=None):
        self.steps, n = self.steps + 1, 0 if past is None else past + 1
        lp = np.full(max(EOS, 2000) + 1, -4.0)
        lp[ord(self.heard[n]) + 1000 if n < len(self.heard) else EOS] = 0
        return lp, n


def closest(heard, *usual, score=0.0):
    m = Letters(heard)
    return m.closest(None, m.step(None, []), [(p, forms(p, False)) for p in usual], score), m.steps


CHECKS = {
    "grafie": {"riproduci ninna nanna.", "Riproduci ninna nanna.", "Riproduci Ninna Nanna."} <= set(forms("riproduci Ninna Nanna?", False)),
    "grafie dopo Alexa": {"Alexa, che ore sono?", "Alexa! Che ore sono?"} <= set(forms("Che ore sono?", True)),
    "frase di casa vicina": closest("vai avonti.", "ferma il timer", "vai avanti", "vai indietro")[0] == "vai avanti",
    "frasi di casa lontane": closest("che bella giornata.", "ferma il timer", "vai avanti")[0] == closest("vai avanti.")[0] == "",
    "frase di casa molto sotto la risposta": closest("vai avonti.", "vai avanti", score=FAR)[0] == "",
    "le frasi lontane costano poco": closest("vai avanti.", *(f"spegni la luce {i}" for i in range(40)))[1] < 40,
    "8 bit: solo MatMulNBits": int8(tiny()) == (tiny(LEVEL), 1),
    "8 bit: già indicato": int8(tiny(LEVEL)) == (tiny(LEVEL), 0),
    "chiave": key("Alexa, metti un timer di 10 minuti!") == "mettiuntimerdidieciminuti",
    "accenti": key("Che giorno è?") == key("che giorno e") == "chegiornoe",
    "alexandra non è alexa": key("Alexandra") == "alexandra",
    "alternative": expand("(accendi|spegni) [tutto]", {}) == ["accendi", "accendi tutto", "spegni", "spegni tutto"],
    "facoltative": expand("che tempo fa [oggi|domani]", {}) == ["che tempo fa", "che tempo fa oggi", "che tempo fa domani"],
    "elenco": expand("luce {stanza}", L) == ["luce cucina", "luce bagno"],
    "errori": all(map(error, ["(a|b", "luce {boh}", "luce {stanza"])),
    "frasi.txt": 5000 < len(ALL) < 60000 and "accendi la luce in cucina" in ALL and not any(set("()[]{}|") & set(p) for p in ALL),
    "frase completa": B("Alexa, che ore sono?", True) == PHRASE,
    "frase a metà": 0 < B("Che ore", False) < PHRASE and B("Che ore", True) == 0,
    "altra frase": B("Che ho risolto?", True) == 0,
    "nome": B("Quanti abitanti ha Reggio nell'Emilia?", True) == WORD,
    "nome a metà": 0 < B("Quanti abitanti ha Reggio nell'", False) < WORD,
    "nome staccato": B("Fammi sentire i Cold Play", True) == WORD,
    "numeri": B("Timer di 15 minuti", True) == PHRASE,
    "completa": B.known("Alexa, che ore sono?") == (True, True),
    "completa, ma può andare avanti": B.known("Che tempo fa?") == (True, False),
    "una lettera diversa": B.near("Alexa, imposto un timer di 5 minuti.") and B.near("Riproduci Ninna Manna") and not B.near("Che ore sono?"),
    "troppo diversa": not B.near("Quanti anni hai?") and not B.near("Sto.") and not B.near(""),
    "non è di casa": B.known("Che ho risolto?") == B.known("Alexa.") == (False, False),
    "vuoto": B("", True) == 0 and B("Alexa.", True) == 0,
    "spettrogramma": features(np.random.default_rng(0).normal(size=16000).astype(np.float32)).shape == (1, 100, 128),
}
for name, ok in CHECKS.items():
    if not ok:
        print("FAIL", name)
print(f"cohere: {sum(CHECKS.values())}/{len(CHECKS)}, {len(ALL)} frasi")
sys.exit(not all(CHECKS.values()))
