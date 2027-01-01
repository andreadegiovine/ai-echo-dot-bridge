"""Cohere Transcribe 2 (ONNX, su CPU) dietro il protocollo Wyoming, con una preferenza per le frasi e i nomi di casa:
    python -m echobridge.stt_cohere --uri tcp://127.0.0.1:10300 --data-dir <cartella> --phrases frasi.txt

Il modello dà un punteggio (logaritmo della probabilità) a ogni frase possibile. Con una frase detta in fretta o da lontano
quella giusta è spesso seconda o terza per un soffio: "che ho risolto?" -3,4 e "che ore sono?" -3,5. Quando la prima
risposta non è sicura se ne cercano altre, e quelle in frasi.txt o con un nome di STT_VOCABULARY partono con un piccolo
vantaggio. Una frase che non c'entra è molto più lontana (-10 e oltre), quindi non viene mai scelta."""
import argparse
import asyncio
import bisect
import contextlib
import functools
import hashlib
import heapq
import logging
import os
import re
import shutil
import time
import unicodedata
import urllib.request

import numpy as np
import onnxruntime as ort
from num2words import num2words
from tokenizers import Tokenizer
from wyoming.asr import Transcribe, Transcript
from wyoming.audio import AudioChunk, AudioChunkConverter, AudioStart, AudioStop
from wyoming.error import Error
from wyoming.event import Event
from wyoming.info import AsrModel, AsrProgram, Attribution, Describe, Info
from wyoming.server import AsyncEventHandler, AsyncServer

from . import watchdog

log = logging.getLogger("stt")
URL = "https://huggingface.co/onnx-community/cohere-transcribe-2.0-ONNX/resolve/03597dd031704c6ca168d70cfe7026176dd952b5/"
FILES = {                                                        # versione fissata, con controllo sha256
    "tokenizer.json": "e1d0e811976d86979b8d4320d26b52c626b45588b1d9bb39846613bdb054fee5",
    "onnx/decoder_model_merged_q4.onnx": "3feaf38843453f8d214ebfa74fe71fae1f2e34bdbc1a42a4568f53ff6599fb7d",
    "onnx/decoder_model_merged_q4.onnx_data": "02df5f34e56c9df9731cb07df306f28893d20eeb0f6a605296be9084b0792e3c",
    "onnx/encoder_model_q4.onnx": "34dbbc4dff74a1cf1e419f65494bad993953e125fa385cf9f32cf12a008773bf",
    "onnx/encoder_model_q4.onnx_data": "6e94aa110c11a693595ddbd338454807fb67af1b7c7d4f3113008b278bd3422f",
    "onnx/encoder_model_q4.onnx_data_1": "8b083a54bbb5f4acdb043a2465b09b1c3a9fa11807f6bf5d629ba82eeb06f5e7",
}
NAME = "cohere-transcribe-2.0-q4"
EOS = 3
# <|startofcontext|> <|startoftranscript|> … trascrizione letterale, lingua
PROMPT = {"it": [13764, 7, 4, 5, 221, 97]}
MAX_S = 30

SURE, SURE_TOKEN = -0.7, -0.05   # prima risposta con almeno questo punteggio (più un tanto a token): è quella, senza cercarne altre
PHRASE = 4.0         # vantaggio di una frase di frasi.txt
WORD = 3.0           # vantaggio di un nome di STT_VOCABULARY
BEAM, PRUNE = 5, 5.0  # quante ipotesi insieme, e quanto possono stare sotto la migliore
KNOWN = 0.05, 0.4    # quanto è più credibile di quello che dice il modello una frase di frasi.txt, di una parola e di più: "che ore
                     # sono" detto in fretta ha un punteggio basso perché ce ne sono altre simili, ma per caso non esce
# una frase detta di solito o una canzone già chiesta, quanto può stare sotto la risposta del modello: così vicina è quella; fino a FAR si
# chiede "Hai detto …?". Per un titolo dopo "riproduci" si arriva più lontano: sono nomi, e il modello scrive parole che conosce
CLOSE, FAR, FAR_SONG = 4.5, 8.5, 13.0
COMMON = 700         # le righe di frasi.txt con più frasi di così (timer, luci per stanza) non si cercano: basta il vantaggio
FAR_TOKEN = -1.8     # e il minimo in media a token
STEPS = 40           # dopo tanti passi del modello si lascia stare: non deve far aspettare
AHEAD = 1.0          # il vantaggio a token di chi è più avanti
DOUBT = 0.97         # si cerca solo sotto questa sicurezza
SECOND = 0.93        # con due microfoni: sotto questa sicurezza, se non è una frase di casa, si ascolta anche il secondo
NOTHING = {"", "grazie", "graziemille", "grazieatutti"}          # quello che scrive quando sente solo la stanza
PLAY = re.compile(r"(?:(?:ri|re|ti |vi )?prod|metti|musica|suona|fammi sentire)")
NUMBERS = {num2words(n, lang="it") for n in range(2, 1000)}
LETTERS = "abcdefghijklmnopqrstuvwxyz"
WAKE = re.compile(r"^(?:alexa|alexia|alessa|alessia|alex|excellent)(?=[^a-z]|$)[^a-z0-9]*")


# --- audio -> spettrogramma mel, come nell'addestramento ---------------------------------------------------------------
def _mel(n=128, sr=16000, nfft=512):
    k = 27 / np.log(6.4)
    top = 15 + np.log(sr / 2 / 1000) * k
    m = np.linspace(0, top, n + 2)
    p = np.where(m < 15, m * 200 / 3, 1000 * np.exp((m - 15) / k))
    f = np.arange(nfft // 2 + 1) * sr / nfft
    up = (f[None] - p[:-2, None]) / (p[1:-1] - p[:-2])[:, None]
    down = (p[2:, None] - f[None]) / (p[2:] - p[1:-1])[:, None]
    return np.maximum(0, np.minimum(up, down)) * (2 / (p[2:] - p[:-2]))[:, None]


MEL = _mel()
WINDOW = np.pad(np.hanning(400), 56)


def features(x: np.ndarray) -> np.ndarray:
    n = len(x) // 160
    x = x + 1e-5 * np.random.default_rng(len(x)).normal(size=len(x))
    x = np.pad(np.concatenate((x[:1], x[1:] - 0.97 * x[:-1])), 256)
    frames = np.lib.stride_tricks.sliding_window_view(x, 512)[::160] * WINDOW
    v = np.log((np.abs(np.fft.rfft(frames, axis=1)) ** 2) @ MEL.T + 2 ** -24)[:n]
    return ((v - v.mean(0)) / (v.std(0, ddof=1) + 1e-5)).astype(np.float32)[None]


# --- frasi e nomi di casa ----------------------------------------------------------------------------------------------
def key(text: str) -> str:
    """Solo lettere, senza accenti e spazi, numeri in parole, senza "Alexa" davanti: "Alexa, 10 minuti" -> "dieciminuti"."""
    t = unicodedata.normalize("NFKD", text.lower().strip())
    t = "".join(ch for ch in t if not unicodedata.combining(ch))
    t = WAKE.sub("", re.sub(r"^[^a-z0-9]+", "", t))
    t = re.sub(r"\d{1,9}", lambda m: num2words(int(m.group()), lang="it"), t)
    return re.sub(r"[^a-z]", "", "".join(ch for ch in unicodedata.normalize("NFKD", t) if not unicodedata.combining(ch)))


_key = functools.lru_cache(10000)(key)


def starts(text: str) -> set[str]:
    """Gli inizi di una frase, parola per parola: "che tempo fa" -> {"che", "chetempo"}."""
    words, out, k = text.split(), set(), ""
    for w in words[:-1]:
        k += _key(w)
        out.add(k)
    return out


def numbers(text: str) -> list[str]:
    """I numeri di una frase, in parole: "timer di 9 minuti" -> ["nove"]."""
    words = re.sub(r"\d{1,9}", lambda m: num2words(int(m.group()), lang="it"), text.lower())
    return [w for w in re.findall(r"\w+", words) if w in NUMBERS]


def expand(line: str, lists: dict[str, list[str]]) -> list[str]:
    """Tutte le frasi di una riga di frasi.txt. (a|b) alternative, [a|b] facoltativo, {elenco}."""
    def seq(i, stop):                                             # fino a uno dei caratteri di stop
        alts, cur = [], [""]
        while i < len(line) and line[i] not in stop:
            ch = line[i]
            if ch in "([":
                sub, i = seq(i + 1, ")" if ch == "(" else "]")
                if i >= len(line):
                    raise ValueError(f"manca una parentesi in {line!r}")
                cur = [a + b for a in cur for b in (sub if ch == "(" else ["", *sub])]
            elif ch == "{":
                j = line.find("}", i)
                name = line[i + 1:j].strip() if j > 0 else ""
                if name not in lists:
                    raise ValueError(f"elenco {name!r} non definito in {line!r}")
                cur, i = [a + b for a in cur for b in lists[name]], j
            elif ch == "|":
                alts, cur = alts + cur, [""]
            else:
                cur = [a + ch for a in cur]
            if len(cur) > 20000:
                raise ValueError(f"troppe combinazioni in {line!r}")
            i += 1
        return alts + cur, i
    out, end = seq(0, "")
    return [" ".join(p.split()) for p in out]


def read_lines(path: str) -> tuple[dict[str, list[str]], list[str]]:
    """Gli elenchi e le righe di frasi.txt."""
    lists, out = {"numero": [num2words(n, lang="it") for n in range(1, 101)]}, []
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError as e:
        log.warning("frasi non lette: %s", e)
        return lists, out
    for line in (ln.split("#")[0].strip() for ln in lines):
        name, eq, items = line.partition("=")
        if eq:
            lists[name.strip()] = [i.strip() for i in items.split("|") if i.strip()]
        elif line:
            out.append(line)
    return lists, out


def read_phrases(path: str, most=20000) -> list[str]:
    """Tutte le frasi di frasi.txt; con most solo quelle da cercare: senza le righe che ne fanno di più, e quelle con ~ davanti."""
    (lists, lines), out = read_lines(path), []
    for line in lines:
        if line.startswith("~"):
            if most < 20000:
                continue
            line = line[1:].lstrip()
        try:
            some = expand(line, lists)
            out += some if len(some) <= most else []
        except ValueError as e:                                   # una riga sbagliata non deve fermare tutto
            log.warning("riga ignorata: %s", e)
    return out


def read_songs(path: str) -> tuple[list[str], list[str]]:
    """(i titoli, come si chiede una canzone: le righe con {musica}, con \\0 al posto del titolo)."""
    lists, lines = read_lines(path)
    ways = []
    for line in lines:
        if "{musica}" in line:
            with contextlib.suppress(ValueError):                 # lo dice già read_phrases
                ways += expand(line, {**lists, "musica": ["\0"]})
    return lists.get("musica", []), [w for w in ways if w != "\0"]


class Bias:
    """Vantaggio di un testo, anche incompleto: cresce con la parte già scritta e sparisce se poi il testo cambia strada."""

    def __init__(self, phrases, words):
        self.phrases = sorted({key(p) for p in phrases} - {""})
        self.all = set(self.phrases)
        self.starts = set().union(*map(starts, phrases))
        self.words = sorted({k for k in map(key, words) if len(k) >= 4}, key=len, reverse=True)

    def near(self, text: str) -> bool:
        """Manca, avanza o cambia una lettera rispetto a una frase di frasi.txt: "imposto un timer di cinque minuti"."""
        k = key(text)
        if len(k) < 6 or k in self.all:
            return False
        cuts = [(k[:i], k[i:]) for i in range(len(k) + 1)]
        return any(b and a + b[1:] in self.all or any(a + ch + b in self.all or a + ch + b[1:] in self.all for ch in LETTERS) for a, b in cuts)

    def known(self, text: str) -> tuple[bool, bool]:
        """(è una frase di frasi.txt, non ce n'è una che comincia così e va avanti)"""
        k = key(text)
        return k in self.all, k in self.all and k not in self.starts

    def __call__(self, text: str, final: bool) -> float:
        k = key(text)
        if not k:
            return 0.0
        i = bisect.bisect_left(self.phrases, k)
        best, near = 0.0, self.phrases[i] if i < len(self.phrases) else ""
        if near == k:
            best = PHRASE
        elif not final and near.startswith(k):
            best = PHRASE * len(k) / len(near)
        words, rest = 0.0, k
        for w in self.words:
            if w in rest:
                words += WORD
                rest = rest.replace(w, "#")
        if not final:
            words += WORD * max((n / len(w) for w in self.words for n in range(min(len(w) - 1, len(rest)), 2, -1)
                                 if rest.endswith(w[:n])), default=0)
        return max(best, words)


# --- modello -----------------------------------------------------------------------------------------------------------
def ensure(data_dir: str) -> str:
    path = os.path.join(data_dir, NAME)
    for name, sha in FILES.items():
        file = os.path.join(path, os.path.basename(name))
        if os.path.exists(file):
            continue
        os.makedirs(path, exist_ok=True)
        log.info("scarico %s", name)
        tmp = file + ".parziale"
        try:
            with urllib.request.urlopen(URL + name, timeout=60) as r, open(tmp, "wb") as f:
                shutil.copyfileobj(r, f, 1 << 20)
            with open(tmp, "rb") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() != sha:
                    raise RuntimeError(f"{name}: scaricato male (sha256 diverso)")
            os.replace(tmp, file)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
    return path


def int8(model: bytes) -> tuple[bytes, int]:
    """Il modello con accuracy_level=4 in ogni MatMulNBits, e quanti sono. Quello pubblicato non lo indica, e senza
    onnxruntime moltiplica in virgola mobile invece che a 8 bit: un terzo di tempo in più. È protobuf, letto a mano per
    non installare anche il pacchetto onnx."""
    def number(b, i):
        n = shift = 0
        while True:
            n, shift, i = n | (b[i] & 127) << shift, shift + 7, i + 1
            if b[i - 1] < 128:
                return n, i

    def encode(n):
        out = bytearray()
        while n > 127:
            out.append(n & 127 | 128)
            n >>= 7
        return bytes([*out, n])

    def fields(b):                                                # (numero, contenuto se è un blocco, byte originali)
        i = 0
        while i < len(b):
            at, value = i, None
            tag, i = number(b, i)
            kind = tag & 7
            if kind == 0:
                _, i = number(b, i)
            elif kind == 2:
                n, i = number(b, i)
                value, i = b[i:i + n], i + n
            else:
                i += 8 if kind == 1 else 4
            yield tag >> 3, value, b[at:i]

    def block(field, b):
        return encode(field << 3 | 2) + encode(len(b)) + b

    count = 0
    attribute = block(5, block(1, b"accuracy_level") + bytes([3 << 3, 4]) + encode(20 << 3) + bytes([2]))    # NodeProto.attribute, INT

    def node(b):
        nonlocal count
        ours = [v for f, v, _ in fields(b) if f in (4, 5)]        # op_type e attributi
        if b"MatMulNBits" not in ours or any(b"accuracy_level" in v for v in ours):
            return b
        count += 1
        return b + attribute

    def graph(b):
        return b"".join(block(1, node(v)) if f == 1 else raw for f, v, raw in fields(b))
    return b"".join(block(7, graph(v)) if f == 7 else raw for f, v, raw in fields(model)), count


class Model:
    def __init__(self, path, threads, language="it"):
        def load(name):
            with open(os.path.join(path, name), "rb") as f:
                model, count = int8(f.read())
            o = ort.SessionOptions()
            o.intra_op_num_threads = threads
            o.add_session_config_entry("session.model_external_initializers_file_folder_path", os.path.abspath(path))
            log.debug("%s: %d moltiplicazioni a 8 bit", name, count)
            return ort.InferenceSession(model, o, providers=["CPUExecutionProvider"])
        self.enc, self.dec = load("encoder_model_q4.onnx"), load("decoder_model_merged_q4.onnx")
        self.job = None                                           # RunOptions della trascrizione in corso, per interromperla
        self.tok = Tokenizer.from_file(os.path.join(path, "tokenizer.json"))
        self.prompt = PROMPT[language]
        self.outs = [i.name for i in self.dec.get_outputs()]
        self.empty = {i.name: np.zeros([d if isinstance(d, int) else 0 for d in i.shape], np.float32)
                      for i in self.dec.get_inputs() if i.name.startswith("past_key_values.")}

    def step(self, hidden, ids, past=None):
        """(logaritmi delle probabilità del prossimo token, memoria del decoder)"""
        past = past or self.empty
        r = dict(zip(self.outs, self.dec.run(None, {"input_ids": np.array([ids], np.int64), "encoder_hidden_states": hidden, **past}, self.job)))
        z = r["logits"][0, -1].astype(np.float64)
        z -= z.max()
        new = {}
        for name, v in r.items():
            if name.startswith("present."):
                old = "past_key_values." + name[8:]
                new[old] = v if v.shape[2] else past[old]         # la parte dell'encoder viene restituita solo la prima volta
        return z - np.log(np.exp(z).sum()), new

    def greedy(self, hidden, start, limit):
        lp, past = start
        ids, score = [], 0.0
        while True:
            t = int(lp.argmax())
            score += float(lp[t])
            if t == EOS or len(ids) >= limit:
                return self.tok.decode(ids), score, ids
            ids.append(t)
            lp, past = self.step(hidden, [t], past)

    def score(self, hidden, start, ids):
        """Il punteggio di una risposta già scritta, su questo audio."""
        (lp, past), total = start, 0.0
        for t in ids:
            total += float(lp[t])
            lp, past = self.step(hidden, [t], past)
        return total + float(lp[EOS])

    def closest(self, hidden, start, trees, score):
        """(la frase più vicina all'audio, di quanto sta sotto la risposta del modello), ("", 0) se sono tutte lontane. trees: [(frasi, vedi
        tree(), quanto possono stare sotto)]; score: il punteggio della risposta. Segue per prime le strade meno improbabili, con un po' di
        vantaggio a quelle più avanti: sono già costate."""
        todo, n, best = [], 0, (float("inf"), "")

        def more(cost, lp, past, node, words, far):
            nonlocal n, best
            for t, rest in node.items():
                c = cost - float(lp[t])
                if c > far - score or c >= best[0]:               # può solo salire
                    continue
                if t != EOS:
                    n += 1
                    heapq.heappush(todo, (c - AHEAD * words, n, c, past, t, rest, words + 1, far))
                elif -c >= FAR_TOKEN * (words + 1):
                    best = c, rest
        for node, far in trees:
            more(0.0, *start, node, 0, far)
        for _ in range(STEPS):
            while todo and todo[0][2] >= best[0]:
                heapq.heappop(todo)
            if not todo:
                break
            _, _, cost, past, t, rest, words, far = heapq.heappop(todo)
            more(cost, *self.step(hidden, [t], past), rest, words, far)
        return (best[1], score + best[0]) if best[1] else ("", 0.0)

    def tree(self, phrases, wake):
        """Le grafie delle frasi, token per token: quelle che cominciano uguale si calcolano una volta sola."""
        root = {}
        every = [(p, f) for p in phrases for f in forms(p, wake)]
        for (phrase, _), ids in zip(every, self.encode([f for _, f in every])):
            node = root
            for t in ids:
                node = node.setdefault(t, {})
            node.setdefault(EOS, phrase)
        return root

    def encode(self, texts):
        return [e.ids for e in self.tok.encode_batch(texts, add_special_tokens=False)]

    def search(self, hidden, start, limit, bias):
        """Le ipotesi migliori con il vantaggio di bias: [(totale, punteggio del modello, testo, token)]"""
        live, done = [(0.0, [], *start)], []
        for _ in range(limit):
            cand = []
            for score, ids, lp, past in live:
                top = np.argpartition(lp, -40)[-40:]
                for t in top[lp[top] > lp[top].max() - 9]:
                    s = score + float(lp[t])
                    if t == EOS:
                        text = self.tok.decode(ids)
                        done.append((s + bias(text, True), s, text, ids))
                    else:
                        cand.append((s + bias(self.tok.decode([*ids, int(t)]), False), s, ids, int(t), past))
            done.sort(reverse=True)
            cand.sort(key=lambda x: -x[0])
            # chi sta sotto la migliore già finita può solo scendere, a parte il vantaggio che gli manca ancora
            floor = max(done[0][0] - max(PHRASE, WORD) if done else -1e9, cand[0][0] - PRUNE if cand else 0)
            live = [(s, [*ids, t], *self.step(hidden, [t], past)) for total, s, ids, t, past in cand[:BEAM] if total > floor]
            if not live:
                break
        return done


def forms(phrase, wake):
    """Come può scriverla il modello, che dà punteggi diversi a "riproduci ninna nanna." e "Riproduci Ninna Nanna."; dopo "Alexa" se
    l'hai detto. Il punto interrogativo lo mette anche dove non serve."""
    words = phrase.rstrip(" .!?").split(" ")
    low, title = " ".join(words).lower(), " ".join([words[0], *(w if len(w) < 4 else w[:1].upper() + w[1:] for w in words[1:])])
    out = [x + end for end in ".?" for t in dict.fromkeys((" ".join(words), low, title)) for x in (t[:1].lower() + t[1:], t[:1].upper() + t[1:])]
    return list(dict.fromkeys("Alexa" + (", " if x[:1].islower() else "! ") + x if wake else x for x in out))


class Recognizer:
    def __init__(self, model, bias, common=(), songs=((), ())):
        self.model, self.bias = model, bias
        self.titles, self.ways = songs                            # vedi read_songs
        # le frasi di frasi.txt da cercare se non è sicuro; quelle corte no: a "no" o "va bene" somiglia qualsiasi rumore
        self.common = tuple(p for p in common if " " in p and len(key(p)) >= 8 and p not in self.titles)
        self.tree = functools.lru_cache(8)(model.tree)
        self.lock = asyncio.Lock()                                # una frase alla volta: usa già tutti i core

    def _hear(self, pcm, job):
        """Un audio: (ipotesi [(totale, punteggio, testo, token)] con la scelta per prima, punteggio della risposta del modello,
        (encoder, inizio)). None se non c'è niente da sentire."""
        x = np.frombuffer(pcm[:len(pcm) // 2 * 2], "<i2").astype(np.float32) / 32768
        loud = np.flatnonzero(x)                                  # via il silenzio digitale (hassmic comincia con 0,8 s): con la TV
                                                                  # accesa dimezzava le frasi capite
        x = x[loud[0]:loud[-1] + 1][:MAX_S * 16000] if len(loud) else x[:0]
        if len(x) < 4800:                                         # meno di 0,3 s
            return None
        hidden = self.model.enc.run(["last_hidden_state"], {"input_features": features(x)}, job)[0]
        start = self.model.step(hidden, self.model.prompt)
        limit = 12 + int(len(x) / 16000 * 8)
        text, score, ids = self.model.greedy(hidden, start, limit)
        found = [(score + self.bias(text, True), score, text, ids)]
        if text.strip() and (score <= SURE + SURE_TOKEN * len(ids) or self.bias.near(text)):
            found = sorted(self.model.search(hidden, start, limit, self.bias), key=lambda x: x[:3], reverse=True)[:5] or found
            if key(found[0][2]) != key(text):
                log.info("scelto %r (%.1f) invece di %r (%.1f)", found[0][2].strip(), found[0][1], text.strip(), score)
        return found, score, (hidden, start)

    @staticmethod
    def _sure(score, ids):
        return min(1.0, float(np.exp(score / (len(ids) + 1))))

    def _both(self, one, two):
        """La stessa richiesta sentita da due microfoni: tra le ipotesi dell'uno e dell'altro quella che va meglio su tutti e due
        gli audio. Torna (testo, sicurezza, punteggio sul primo, token)."""
        said = {}
        for found, _, _ in (one, two):
            for _, _, text, ids in found:
                if key(text) not in NOTHING:
                    said.setdefault(key(text), (text, ids))
        best = None
        for text, ids in said.values():
            a, b = (self.model.score(*audio, ids) for _, _, audio in (one, two))
            total = a + b + self.bias(text, True)
            if best is None or total > best[0]:
                best = total, text, ids, a, b
        _, text, ids, a, b = best
        return text, self._sure((a + b) / 2, ids), a, ids

    def near(self, text, audio, usual, titles, score):
        """La frase che si dice di solito, o la canzone già chiesta, più vicina all'audio: (frase, di quanto sta sotto), ("", 0) se è
        già quella o se non ce n'è."""
        said = text.strip().lower()
        wake, play = bool(WAKE.match(said)), bool(PLAY.match(WAKE.sub("", said)))
        # il titolo da solo no dopo un verbo: "riproduci aggiungi un posto a tavola"
        songs = tuple(w.replace("\0", t) for w in self.ways for t in sorted(titles)) + (() if play else (*self.titles, *sorted(titles)))
        trees = [(self.tree(some, wake), FAR_SONG if play else FAR) for some in (songs, self.common, tuple(sorted(usual))) if some]
        found, gap = self.model.closest(*audio, trees, score)
        other = numbers(text) and numbers(found) != numbers(text)  # "timer di 9 minuti" non è quello solito da 5
        return ("", 0.0) if key(found) == key(text) or other else (found, gap)

    def run(self, pcm: bytes, job=None, usual=(), below=0.0, other=b"", titles=()) -> tuple[str, float, bool, str]:
        """(testo, sicurezza da 0 a 1, è una frase di frasi.txt già completa, "" o la frase a cui somiglia). L'ultima è fra le frasi
        usual e le canzoni titles, e si cerca solo con below, la sicurezza sotto cui si chiede conferma. other: la stessa richiesta da un
        altro microfono, ascoltata solo se il primo non basta (SECOND)."""
        self.model.job = job
        one = self._hear(pcm, job)
        if one is None:
            return "", 1.0, False, ""
        found, first, audio = one
        _, score, text, ids = found[0]

        def bonus(text):
            return self.bias.known(text)[0] * KNOWN[" " in WAKE.sub("", text.strip().lower())]
        sure = min(1.0, self._sure(score, ids) + bonus(text))
        house = self.bias.all.union(map(key, usual))
        enough = sure >= (min(below or SECOND, SECOND) if key(text) in house else SECOND) and \
            (key(text) not in NOTHING or not key(text) and text.strip())                   # anche solo "Alexa", se lo sente bene
        if other and not enough and (two := self._hear(other, job)):
            was, (_, score2, text2, ids2) = (text, sure), two[0][0]
            sure2 = min(1.0, self._sure(score2, ids2) + bonus(text2))
            if key(text) not in NOTHING and key(text2) not in NOTHING:
                text, sure, score, ids = self._both(one, two)
                sure = min(1.0, sure + bonus(text))
            elif key(text2) not in NOTHING and key(text2) in house:       # il primo non ha sentito niente: il secondo può aver
                text, sure, first, score, audio = text2, sure2, two[1], score2, two[2]     # sentito la TV, vale solo una frase di casa
            log.info("due microfoni: %r (%.2f) | %r (%.2f) -> %r (%.2f)", was[0].strip(), was[1], text2.strip(), sure2, text.strip(), sure)
        maybe = ""
        if key(text) and (sure < below or below and sure < DOUBT and key(text) not in house):       # non solo "Alexa"
            near, gap = self.near(text, audio, usual, titles, max(first, score))
            # se non ha capito quasi niente ("fermentare") non si fa niente senza chiedere
            if near and gap <= CLOSE and sure >= below - 0.2 and numbers(near) == numbers(text):
                log.info("è %r (%.1f) invece di %r (%.2f)", near, gap, text.strip(), sure)
                text, sure = near, max(sure, below)
            else:
                maybe = near
        return text.strip(), sure, self.complete(text, usual), maybe

    def complete(self, text, usual=()):
        """Una frase di frasi.txt, o che dici spesso, e nessuna comincia così e va avanti: il microfono si può chiudere prima."""
        k = key(text)
        return (k in self.bias.all or k in set(map(key, usual))) and k not in self.bias.starts and not any(k in starts(u) for u in usual)

    async def transcribe(self, pcm: bytes, usual=(), below=0.0, other=b"", titles=()) -> tuple[str, float, bool, str]:
        async with self.lock:
            job = ort.RunOptions()
            work = asyncio.get_running_loop().run_in_executor(None, self.run, pcm, job, usual, below, other, titles)
            try:
                with watchdog.working():
                    return await asyncio.shield(work)
            except asyncio.CancelledError:                        # non serve più: il motore si libera subito per la prossima
                job.terminate = True
                await asyncio.gather(work, return_exceptions=True)
                raise


class Handler(AsyncEventHandler):
    def __init__(self, rec, *a, **k):
        super().__init__(*a, **k)
        self.rec, self.pcm, self.work, self.usual, self.titles, self.below = rec, bytearray(), None, [], [], 0.0
        self.other, self.two = bytearray(), False                 # la stessa richiesta dal secondo microfono
        self.conv = AudioChunkConverter(rate=16000, width=2, channels=1)

    async def handle_event(self, ev: Event) -> bool:
        if Describe.is_type(ev.type):
            by = Attribution(name="Cohere", url="https://huggingface.co/CohereLabs/cohere-transcribe-2.0")
            m = AsrModel(name=NAME, attribution=by, installed=True, description="Cohere Transcribe 2", version=None, languages=["it"])
            await self.write_event(Info(asr=[AsrProgram(name="echo-bridge-stt", attribution=by, installed=True,
                                                        description="Cohere Transcribe", version=None, models=[m])]).event())
        elif Transcribe.is_type(ev.type) or AudioStart.is_type(ev.type):
            self.pcm.clear()
            self.other.clear()
            if Transcribe.is_type(ev.type):                       # dal bridge: le frasi che dici di solito
                ctx = Transcribe.from_event(ev).context or {}
                self.usual, self.titles = ([str(p) for p in ctx.get(k) or []] for k in ("usual", "titles"))
                self.below = float(ctx.get("below") or 0)
                self.two = bool(ctx.get("two"))                   # un microfono per canale, non uno stereo da mescolare
        elif AudioChunk.is_type(ev.type):
            chunk = AudioChunk.from_event(ev)
            if self.two and chunk.channels == 2:
                x = np.frombuffer(chunk.audio, "<i2").reshape(-1, 2)
                self.pcm += x[:, 0].tobytes()
                self.other += x[:, 1].tobytes()
            else:
                self.pcm += self.conv.convert(chunk).audio
        elif AudioStop.is_type(ev.type):
            self.work = asyncio.get_running_loop().create_task(self.answer(bytes(self.pcm), bytes(self.other)))
        return True

    async def answer(self, pcm, other=b""):
        t = time.monotonic()
        try:
            text, sure, complete, maybe = await self.rec.transcribe(pcm, self.usual, self.below, other, self.titles)
            log.info("%.1f s di audio in %.2f s: %s (%.2f)%s", len(pcm) / 32000, time.monotonic() - t, text, sure, f", forse: {maybe}" if maybe else "")
            ev = Transcript(text=text, language="it").event()
            ev.data.update(confidence=round(sure, 3), complete=complete, maybe=maybe)      # in più rispetto a Wyoming: chi non li usa li ignora
            await self.write_event(ev)
        except OSError:                                           # chi ha chiesto è andato via
            pass
        except Exception as e:                                    # noqa: BLE001
            log.exception("trascrizione non riuscita")
            await self.write_event(Error(text=str(e)).event())

    async def disconnect(self):
        if self.work is not None and not self.work.done():        # hai ripreso a parlare: la trascrizione anticipata non serve
            self.work.cancel()
            log.info("%.1f s di audio: interrotta", len(self.pcm) / 32000)


async def main():
    p = argparse.ArgumentParser()
    p.add_argument("--uri", default="tcp://127.0.0.1:10300")
    p.add_argument("--data-dir", required=True)
    p.add_argument("--phrases", default="/etc/echo-bridge/frasi.txt")
    p.add_argument("--language", choices=sorted(PROMPT), default="it")
    p.add_argument("--cpu-threads", type=int, default=4)
    a = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    bias = Bias(read_phrases(a.phrases), ["Alexa", *os.environ.get("STT_VOCABULARY", "").split(",")])
    rec = Recognizer(Model(ensure(a.data_dir), a.cpu_threads, a.language), bias, read_phrases(a.phrases, COMMON), read_songs(a.phrases))
    for wake in (False, True):
        rec.tree(rec.common, wake)
    await rec.transcribe((np.random.default_rng(0).normal(size=32000) * 200).astype("<i2").tobytes())   # la prima frase vera parte subito
    log.info("Cohere Transcribe pronto su %s: %d frasi, %d nomi", a.uri, len(bias.phrases), len(bias.words))
    watchdog.start()
    await AsyncServer.from_uri(a.uri).run(functools.partial(Handler, rec))


if __name__ == "__main__":
    asyncio.run(main())
