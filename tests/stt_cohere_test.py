"""Cohere Transcribe: frasi.txt, vantaggio delle frasi e dei nomi di casa, spettrogramma. Senza scaricare il modello."""
import os
import sys

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from echobridge.stt_cohere import int8, PHRASE, WORD, Bias, expand, features, key, read_phrases  # noqa: E402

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
CHECKS = {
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
