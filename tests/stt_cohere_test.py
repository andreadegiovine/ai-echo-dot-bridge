"""Cohere Transcribe: frasi.txt, vantaggio delle frasi e dei nomi di casa, spettrogramma. Senza scaricare il modello."""
import os
import sys

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from echobridge.stt_cohere import (COMMON, EOS, FAR, PHRASE, WORD, Bias, Model, Recognizer, expand, features, forms, int8, key,  # noqa: E402
                                    read_phrases, read_songs)

TXT = os.path.join(ROOT, "frasi.txt")
ALL, NEAR, SONGS = read_phrases(TXT), read_phrases(TXT, COMMON), read_songs(TXT)
B = Bias(ALL, ["Alexa", "Reggio nell'Emilia", " Coldplay", ""])

QUICK = ("vai avanti", "avanti", "indietro", "vai indietro", "pausa", "riprendi", "continua", "stop", "basta", "sì", "no", "ok", "va bene", "che ore sono", "che ora è", "timer di 10 minuti",
         "metti un timer di 5 minuti", "più forte", "più piano", "volume a 5", "spegni la musica", "accendi la luce in cucina", "buonanotte", "quanti gradi ci sono in cucina", "prossima canzone")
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

    def encode(self, texts):
        return [[ord(ch) + 1000 for ch in text] for text in texts]

    def step(self, hidden, ids, past=None):
        self.steps, n = self.steps + 1, 0 if past is None else past + 1
        lp = np.full(max(EOS, 2000) + 1, -4.0)
        lp[ord(self.heard[n]) + 1000 if n < len(self.heard) else EOS] = 0
        return lp, n


R = Recognizer(Letters(""), B)


def closest(heard, *usual, score=0.0, far=FAR):
    m = Letters(heard)
    return m.closest(None, m.step(None, []), [(m.tree(usual, False), far)], score), m.steps


class Hears(Recognizer):
    """Il motore che ha scritto text con un certo punteggio, su un audio che in realtà dice heard."""

    def __init__(self, heard, text, score, **k):
        super().__init__(Letters(heard), Bias([], []), **k)
        self.found = [(score, score, text, tuple(text))]

    def _hear(self, pcm, job):
        return self.found, self.found[0][1], (None, self.model.step(None, []))


def near(heard, text, score, usual=(), below=0.82, **k):
    words, sure, _, maybe = Hears(heard, text, score, common=["abbassa di due", "abbassa di tre"], songs=(["bella ciao"], ["riproduci \0"])).run(
        b"", usual=usual, below=below, **k)
    return words, sure >= 0.82, maybe




CHECKS = {
    "grafie": {"riproduci ninna nanna.", "Riproduci ninna nanna.", "Riproduci Ninna Nanna."} <= set(forms("riproduci Ninna Nanna?", False)),
    "grafie dopo Alexa": {"Alexa, che ore sono?", "Alexa! Che ore sono?"} <= set(forms("Che ore sono?", True)),
    "frase di casa vicina": closest("vai avonti.", "ferma il timer", "vai avanti", "vai indietro")[0] == ("vai avanti", 4.0),
    "frasi di casa lontane": closest("che bella giornata.", "ferma il timer", "vai avanti")[0] == closest("vai avanti.")[0] == ("", 0.0),
    "frase di casa molto sotto la risposta": closest("vai avonti.", "vai avanti", score=FAR)[0] == ("", 0.0),
    "fra due vicine la più vicina": closest("vai avanto.", "vai avunta", "vai avanti")[0] == ("vai avanti", 4.0),
    "vicinissima: è quella": near("abbassa di dua.", "ma passa di due.", -1) == ("abbassa di due", True, ""),
    "vicina: la propone, anche se il motore è abbastanza sicuro": near("abbossa di dua.", "ma passa di due.", -1) == ("ma passa di due.", True, "abbassa di due"),
    "il motore è sicuro: non si cerca": near("abbassa di due.", "ma passa di due.", -0.1) == ("ma passa di due.", True, ""),
    "con un altro numero no": near("abbassa di due.", "ma passa di sei.", -1) == ("ma passa di sei.", True, ""),
    "un titolo già chiesto": near("riproduci volare.", "riproduci il bollore.", -1, titles=["Volare"]) == ("riproduci Volare", True, ""),
    "un titolo più lontano, dopo il verbo": near("riproduci vulere.", "riproduci il bollore.", -1, titles=["volare"])[2] == "riproduci volare",
    "non mangia il verbo": near("bella ciao.", "riproduci un po' bella ciao.", -1) == ("riproduci un po' bella ciao.", True, ""),
    "non ha capito quasi niente: chiede": near("abbassa di due.", "ma passa di due.", -12) == ("ma passa di due.", False, "abbassa di due"),
    "il titolo da solo": near("bella ciao.", "bello ciao.", -1)[0] == "bella ciao",
    "STT_CONFIDENCE=0: resta quello che ha scritto": near("abbassa di due.", "ma passa di due.", -5, below=0)[0::2] == ("ma passa di due.", ""),
    "canzoni di frasi.txt": "riproduci \0" in SONGS[1] and "\0" not in SONGS[1] and "ninna nanna" in SONGS[0],
    "righe troppo grandi": 1000 < len(NEAR) < 5000,
    "con ~ davanti: vantaggio sì, proposta mai": B.known("buon natale") == (True, True) and "vai avanti" in NEAR and "torna indietro" in NEAR
        and not {"buon natale", "~ buon natale", "metti una ninna nanna"} & set(NEAR) and not any("~" in p for p in ALL),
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
    "finiscono un'altra parola, non vanno avanti": B.known("esco di casa") == B.known("no") == (True, True) and B.known("esco") == (True, False),
    "una frase che dici spesso è completa": R.complete("Quanto è alto il Monte Bianco?", ["quanto è alto il monte bianco"]) and not R.complete("Quanto è alto il Monte Bianco?"),
    "ma non se ne dici una più lunga": not R.complete("riproduci volare", ["riproduci volare", "riproduci volare di modugno"]) and R.complete("riproduci volare", ["riproduci volare", "riproduci volarezza"]),
    "né se è in frasi.txt più lunga": not R.complete("accendi la luce", ["accendi la luce"]),
    "comandi che non devono aspettare": [p for p in QUICK if not R.complete(p)] == [],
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
