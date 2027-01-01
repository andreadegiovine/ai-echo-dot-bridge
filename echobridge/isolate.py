"""Segue la tua voce quando ci sono TV, musica o altre persone (VOICE_ISOLATION).

1. Impara le voci di casa da solo, dalle richieste senza altri suoni: qualche secondo per persona, in STATE_DIR/voci.
2. Dopo circa un secondo di parlato riconosce chi ha detto "Alexa" (CAM++, 20 ms).
3. Da lì VoxLock toglie le altre voci mentre parli, quindi alla fine non c'è da aspettare. Serve a due cose: capire quando hai
   finito tu, anche se la TV continua, e dare al riconoscimento vocale un audio in cui la tua voce spicca.

Al riconoscimento vocale va l'audio isolato con sotto metà dell'originale, non quello isolato e basta: VoxLock mangia qualche
consonante, e così si capiva peggio. Se quello che ha tolto non è una voce (musica, ronzio) va l'originale: lì l'isolato non aiuta.
Voce sconosciuta, modelli non ancora scaricati, processore troppo lento o un errore: si ascolta come senza isolamento."""
import asyncio
import hashlib
import logging
import os
import re
import shutil
import threading
import time
import urllib.request
import wave
from concurrent.futures import ThreadPoolExecutor

# Silero VAD (OpenMP) usa 4 thread per 0,1 ms di lavoro ogni 32 ms, e chi aspetta tiene occupati i core: il motore vocale,
# che trascrive intanto, ci metteva il doppio. Va impostato prima di caricarlo.
os.environ.setdefault("OMP_THREAD_LIMIT", "1")

import numpy as np
from pysilero_vad import SileroVoiceActivityDetector

from . import config as c

log = logging.getLogger("echo-bridge")

RATE, BLOCK = 16000, 512
SAMPLE = 3 * RATE                                                # il campione che vuole VoxLock
VOXLOCK = "https://huggingface.co/arbazsiddiqui/voxlock/resolve/2413b292bc2c337bfc19a9802aaf3e011e68e9c4/onnx/v2/"
SPEAKER = "3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx"
FILES = {                                                        # tutti Apache 2.0, con controllo sha256
    "enroll.onnx": (VOXLOCK, "81f305c9b7a32f13d1401f53bb4c6301826a607c9e807e60912f36ef1b9fae29"),
    "chunk_int8.onnx": (VOXLOCK, "c50ffdc8d723fd4f91cb08889f3d0143491f95967b705f35c444a0b4afe88172"),
    SPEAKER: ("https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/",
              "53cab20ba8f2eb2f6e2d89ecc18e88ef3222169b61b4419cbc13666744a4574b"),
}
# Somiglianza con la media dei campioni di una persona: la stessa voce fa 0,55-0,75, un'altra al massimo 0,35.
MATCH = 0.42                                                     # per seguirla, anche con altri suoni sotto
MAYBE = 0.35                                                      # sotto è di sicuro qualcun altro
SAME = 0.48                                                      # per aggiungere un campione, o unire due voci
CLIPS, MAX_CLIPS, MAX_VOICES = 3, 12, 20                         # campioni che servono; quanti tenerne; quante voci
STEADY_DB, SNR_DB = 1.6, 10                                      # pulita: sottofondo costante (il ronzio lo è, la TV no) e lontano
SPEECH_S = 1.0                                                   # "sì", "la seconda": troppo poco per dire di chi è la voce
ALIKE, LONG_S, LONG_ALIKE = 0.25, 3.0, 0.32                       # sotto questa somiglianza non è chi ha chiesto; se parla a lungo si capisce meglio
QUIET_DB = 22                                                    # così lontano può anche variare: è la stanza che risuona, non la TV
KEEP = 0.5                                                       # quanto originale resta sotto la voce isolata
LITTLE_DB = -15                                                  # ha tolto meno di così: niente da isolare
CLEAN_DB = -8                                                     # se l'audio sembra pulito basta che sia sotto questo: era un po' della tua voce
TALK = 0.3                                                       # quanto di ciò che ha tolto dev'essere voce


def ensure(path: str) -> str:
    for name, (url, sha) in FILES.items():
        file = os.path.join(path, name)
        if os.path.exists(file):
            continue
        os.makedirs(path, exist_ok=True)
        log.info("isolamento della voce: scarico %s", name)
        tmp = file + ".parziale"
        try:
            with urllib.request.urlopen(url + name, timeout=60) as r, open(tmp, "wb") as f:
                shutil.copyfileobj(r, f, 1 << 20)
            with open(tmp, "rb") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() != sha:
                    raise RuntimeError(f"{name}: scaricato male (sha256 diverso)")
            os.replace(tmp, file)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
    return path


def floats(pcm: bytes) -> np.ndarray:
    return np.frombuffer(pcm[:len(pcm) // 2 * 2], "<i2").astype(np.float32) / 32768


def ints(x: np.ndarray) -> bytes:
    return np.clip(np.rint(x * 32768), -32768, 32767).astype("<i2").tobytes()


def unit(v):
    return v / (np.linalg.norm(v) + 1e-9)


def blend(raw: bytes, clean: bytes) -> tuple[bytes, str]:
    """(audio per il riconoscimento vocale, cosa c'era oltre alla tua voce)"""
    x, y = floats(raw), floats(clean)
    y = np.pad(y[:len(x)], (0, max(0, len(x) - len(y))))
    rest = x - y
    level = np.sqrt(np.mean(rest * rest)) + 1e-9
    db = 20 * np.log10(level / (np.sqrt(np.mean(y * y)) + 1e-9))
    if db < LITTLE_DB or db < CLEAN_DB and only_voice(x, SileroVoiceActivityDetector())[0] is not None:
        return raw, "nessun altro suono"
    vad, rest = SileroVoiceActivityDetector(), rest * (0.05 / level)
    talk = np.mean([vad(ints(rest[i:i + BLOCK])) > 0.5 for i in range(0, len(rest) - BLOCK + 1, BLOCK)] or [0])
    if talk < TALK:                                               # con musica e rumori capisce meglio l'originale
        return raw, f"rumore o musica, {db:+.0f} dB"
    return ints((y + KEEP * x) / (1 + KEEP)), f"altre voci, {db:+.0f} dB: isolata"


BAND = np.hanning(BLOCK).astype(np.float32), slice(round(300 * BLOCK / RATE), round(4000 * BLOCK / RATE))


def only_voice(x: np.ndarray, vad) -> tuple[np.ndarray | None, str]:
    """(solo il parlato, "") se la registrazione è pulita, altrimenti (None, perché no). Senza altri suoni quello che resta
    tra una parola e l'altra è costante, anche con un ronzio; TV, musica e persone vanno su e giù."""
    n = len(x) // BLOCK
    f = x[:n * BLOCK].reshape(n, BLOCK)
    p = np.array([vad(ints(b)) for b in f])
    power = (np.abs(np.fft.rfft(f * BAND[0], axis=1)[:, BAND[1]]) ** 2).sum(1)       # 300-4000 Hz: il ronzio a 100 Hz non conta
    voice = p > 0.5
    rest = (np.convolve(voice, np.ones(5), "same") == 0) & ((f * f).mean(1) > 1e-9)  # non la coda delle parole né il silenzio digitale
    if voice.sum() < 20:
        return None, "troppo breve"
    if rest.sum() < 8:
        return None, "nessuna pausa per sentire il sottofondo"
    db = 10 * np.log10(power[rest] + 1e-12)
    snr = 10 * np.log10(power[voice].mean() / (power[rest].mean() + 1e-12))
    if snr < SNR_DB or db.std() > STEADY_DB and snr < QUIET_DB:
        return None, f"altri suoni (sottofondo {snr:.0f} dB sotto la voce, varia di {db.std():.1f} dB)"
    return f[np.convolve(voice, np.ones(3), "same") > 0].ravel(), ""


class Voice:
    """I campioni di una persona: una cartella di STATE_DIR/voci, che si può rinominare con il suo nome."""

    def __init__(self, name, clips):
        self.name, self.clips = name, clips                       # {file: (impronta, audio)}
        self.print = unit(np.sum([e for e, _ in clips.values()], axis=0))
        parts, n = [], 0
        for _, x in sorted(clips.values(), key=lambda v: -float(v[0] @ self.print)):   # i più tipici, allo stesso volume
            parts.append(x * (0.05 / (np.sqrt(np.mean(x * x)) + 1e-9)))
            n += len(x)
            if n >= SAMPLE:
                break
        self.ready = len(clips) >= CLIPS and n >= SAMPLE
        self.sample = np.concatenate(parts)[:SAMPLE].astype(np.float32)


class Isolator:
    def __init__(self, models: str, voices: str):
        import sherpa_onnx
        import voxlock
        self.dir = voices
        self.vox = voxlock.VoxLock(ensure(models), threads=min(2, os.cpu_count() or 1))
        self.speaker = sherpa_onnx.SpeakerEmbeddingExtractor(sherpa_onnx.SpeakerEmbeddingExtractorConfig(
            model=os.path.join(models, SPEAKER), num_threads=1))
        self.vox.stream(np.zeros(SAMPLE, np.float32)).push(np.zeros(RATE, np.float32))   # la prima volta è più lenta
        self.pool = ThreadPoolExecutor(2, "voce")
        self.learning = ThreadPoolExecutor(1, "campioni")
        self.last = ""                                            # chi ha parlato l'ultima volta
        self.voices: tuple[Voice, ...] = ()                       # sostituita tutta insieme: la legge un altro thread
        self.load()

    def print_of(self, x):
        s = self.speaker.create_stream()
        s.accept_waveform(RATE, x)
        s.input_finished()
        return unit(np.array(self.speaker.compute(s), np.float32))

    def who(self, x) -> tuple[Voice | None, float]:
        """La persona più somigliante tra quelle con abbastanza campioni, e quanto."""
        ready = [v for v in self.voices if v.ready]
        if not ready:
            return None, 0.0
        e = self.print_of(x)
        return max(((v, float(e @ v.print)) for v in ready), key=lambda r: r[1])

    # --- campioni ---

    def load(self):
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        voices = []
        for name in sorted(os.listdir(self.dir)):
            d, clips = os.path.join(self.dir, name), {}
            if os.path.isdir(d):
                for f in sorted(f for f in os.listdir(d) if f.endswith(".wav")):
                    try:
                        x = read(os.path.join(d, f))
                        clips[f] = self.print_of(x), x
                    except (OSError, EOFError, ValueError, wave.Error) as e:
                        log.warning("campione %s/%s non letto: %s", name, f, e)
            if clips:
                voices.append(Voice(name, clips))
        self.voices = tuple(voices)

    def scan(self, audio_dir: str):
        """Le richieste già registrate con SAVE_AUDIO, una volta sola."""
        mark = os.path.join(self.dir, ".visti")
        try:
            with open(mark, encoding="utf-8") as f:
                last = f.read().strip()
        except OSError:
            last = ""
        try:
            files = sorted(f for f in os.listdir(audio_dir) if f.endswith(".wav") and not f.endswith("-asr.wav") and f > last)
        except OSError:
            return
        taken = 0
        for f in files:
            try:
                taken += self.learn(read(os.path.join(audio_dir, f)), f)
            except (OSError, EOFError, ValueError, wave.Error) as e:   # anche cancellata intanto da save_audio()
                log.debug("%s: %s", f, e)
        if files:
            self.seen(files[-1])
            log.info("isolamento della voce: %d campioni puliti da %d registrazioni", taken, len(files))

    def seen(self, name):
        with open(os.path.join(self.dir, ".visti"), "w", encoding="utf-8") as f:
            f.write(name)

    def learn(self, x: np.ndarray, name: str) -> bool:
        """Tiene la registrazione come campione se è pulita. Va chiamata da un thread alla volta."""
        voice, why = only_voice(x, SileroVoiceActivityDetector())
        if voice is None:
            log.debug("%s non è un campione: %s", name, why)
            return False
        e = self.print_of(voice)
        near, like = max(((v, float(e @ v.print)) for v in self.voices), key=lambda r: r[1], default=(None, 0.0))
        if near is not None and MATCH <= like < SAME and near.ready:
            log.debug("%s non è un campione: non si capisce se è %s (%.2f)", name, near.name, like)
            return False
        if near is None or like < SAME:
            used = {v.name for v in self.voices}
            near = Voice(next(n for n in (f"voce-{i}" for i in range(1, 10000)) if n not in used), {name: (e, voice)})
        else:
            near = Voice(near.name, {**near.clips, name: (e, voice)})
        os.makedirs(os.path.join(self.dir, near.name), mode=0o700, exist_ok=True)
        write(os.path.join(self.dir, near.name, name), voice)
        while len(near.clips) > MAX_CLIPS:                        # via il meno tipico, non il più vecchio
            worst = min(near.clips, key=lambda f: float(near.clips[f][0] @ near.print))
            self.remove(near.name, worst)
            near = Voice(near.name, {f: v for f, v in near.clips.items() if f != worst})
        self.settle([v for v in self.voices if v.name != near.name] + [near])
        now = next((v for v in self.voices if name in v.clips), None)
        if now:
            log.info("isolamento della voce: campione %d di %s%s", len(now.clips), now.name,
                     "" if now.ready else f" (ne servono almeno {CLIPS}, {SAMPLE // RATE} s in tutto)")
        return now is not None

    def settle(self, voices):
        """Unisce le voci che si rivelano della stessa persona e toglie quelle sentite di rado."""
        merged = True
        while merged:
            merged = False
            for a in voices:
                b = next((v for v in voices if v is not a and float(v.print @ a.print) >= SAME), None)
                if b is None:
                    continue
                if re.fullmatch(r"voce-\d+", a.name) and not re.fullmatch(r"voce-\d+", b.name) or len(b.clips) > len(a.clips) \
                        and not (re.fullmatch(r"voce-\d+", b.name) and not re.fullmatch(r"voce-\d+", a.name)):
                    a, b = b, a                                   # resta quella con un nome dato da te, o con più campioni
                for f in b.clips:
                    os.replace(os.path.join(self.dir, b.name, f), os.path.join(self.dir, a.name, f))
                self.remove(b.name)
                clips = {**a.clips, **b.clips}
                keep = sorted(clips, key=lambda f: -float(clips[f][0] @ a.print))
                for f in keep[MAX_CLIPS:]:
                    self.remove(a.name, f)
                voices = [v for v in voices if v is not a and v is not b] + [Voice(a.name, {f: clips[f] for f in keep[:MAX_CLIPS]})]
                merged = True
                break
        while len(voices) > MAX_VOICES:
            few = min(voices, key=lambda v: (v.ready, max(v.clips)))
            for f in few.clips:
                self.remove(few.name, f)
            self.remove(few.name)
            voices.remove(few)
        self.voices = tuple(voices)

    def remove(self, name, file=None):
        try:
            os.remove(os.path.join(self.dir, name, file)) if file else os.rmdir(os.path.join(self.dir, name))
        except OSError as e:
            log.debug("campione non tolto: %s", e)


def read(path) -> np.ndarray:
    with wave.open(path, "rb") as w:
        if (w.getframerate(), w.getsampwidth(), w.getnchannels()) != (RATE, 2, 1):
            raise ValueError("non è un WAV a 16 kHz, 16 bit, mono")
        return floats(w.readframes(w.getnframes()))


def write(path, x):
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(ints(x))


# --- per Listener ---------------------------------------------------------------------------------------------------------
engine: Isolator | None = None


def start():
    """Carica (la prima volta scarica, 105 MB) senza far aspettare il bridge."""
    if c.VOICE_ISOLATION:
        threading.Thread(target=_start, name="isolamento", daemon=True).start()


def _start():
    global engine
    wait = 30
    while engine is None:
        try:
            e = Isolator(c.VOICE_MODELS, os.path.join(c.STATE_DIR, "voci"))
            e.learning.submit(_scan, e)                           # prima delle richieste nuove
            engine = e
        except ImportError as err:
            log.warning("isolamento della voce spento, manca un pacchetto (riesegui install.sh): %s", err)
            return
        except Exception as err:                                  # noqa: BLE001
            log.warning("isolamento della voce non disponibile, riprovo tra %d s: %s", wait, err)
            time.sleep(wait)
            wait = min(wait * 2, 3600)


def _scan(e):
    try:
        e.scan(os.path.join(c.STATE_DIR, "audio"))
        log.info("isolamento della voce pronto: %s", ", ".join(f"{v.name} ({len(v.clips)} campioni{'' if v.ready else ', pochi'})"
                                                             for v in e.voices) or "nessuna voce ancora, le imparo dalle prossime richieste")
    except Exception:                                             # noqa: BLE001
        log.exception("isolamento della voce: registrazioni non lette")


def voiceprint(pcm: bytes):
    """Future con (impronta, secondi di parlato) di una frase, calcolata in un altro thread. None se l'isolamento è spento."""
    e = engine
    if e is None:
        return None

    def work():
        x, vad = floats(pcm), SileroVoiceActivityDetector()
        f = x[:len(x) // BLOCK * BLOCK].reshape(-1, BLOCK)
        voice = f[np.convolve([vad(ints(b)) > 0.5 for b in f], np.ones(3), "same") > 0].ravel() if len(f) else x[:0]
        return (e.print_of(voice) if len(voice) >= SPEECH_S * RATE else None), len(voice) / RATE
    return e.pool.submit(work)


async def stranger(answer, asked) -> str:
    """Perché chi ha risposto non è chi ha chiesto né una voce di casa, "" se lo è o non si può dire. Due Future di voiceprint()."""
    e = engine
    if e is None or answer is None or asked is None:
        return ""
    (one, long), (who, _) = await asyncio.wrap_future(answer), await asyncio.wrap_future(asked)
    prints = [v.print for v in e.voices if v.ready]
    if who is not None:
        prints.append(who)
    elif long < LONG_S:                                           # la domanda era troppo breve: si ignora solo chi parla a lungo, come la TV
        return ""
    if one is None or not prints:
        return ""
    like = max(float(one @ p) for p in prints)
    return f"{long:.1f} s, somiglianza {like:.2f}" if like < (LONG_ALIKE if long >= LONG_S else ALIKE) else ""


def learn(pcm: bytes, name: str):
    """Una richiesta appena capita: se è pulita diventa un campione. In un altro thread."""
    e = engine
    if e is None:
        return

    def work():
        try:
            e.learn(floats(pcm), name)
            e.seen(name)                                          # se SAVE_AUDIO l'ha salvata, non serve riguardarla
        except Exception as err:                                  # noqa: BLE001
            log.warning("campione della voce non salvato: %s", err)
    e.learning.submit(work)


class Track:
    """La voce seguita in una richiesta. bet() appena qualcuno parla e push() con tutto l'audio; lock() quando c'è un po' di
    parlato dice se è davvero lui. Isolare subito, scommettendo su chi è, evita di dover recuperare tutta la frase dopo."""
    EVERY_S, WINDOW_S = 0.5, 1.6                                  # quanto parlato nuovo per riprovare; quanto se ne ascolta

    def __init__(self):
        self.engine, self.voice, self.like = engine, None, 0.0
        self.guess = self.stream = None                          # la voce che stream sta isolando
        self.fresh = False                                       # stream non ha ancora sentito niente
        self.dead = self.engine is None
        self.next = 0.8                                          # secondi di parlato a cui provare a riconoscerla

    @property
    def on(self):
        return self.voice is not None

    def due(self, voiced_s, pause) -> bool:
        """È il momento di provare? Ogni mezzo secondo di parlato, e a una pausa: "Alexa, avanti" dura un secondo."""
        if self.dead or self.on or voiced_s < (self.next - 0.3 if pause else self.next):
            return False
        self.next = voiced_s + self.EVERY_S
        return True

    async def run(self, fn, *a):
        return await asyncio.get_running_loop().run_in_executor(self.engine.pool, fn, *a)

    def bet(self, voice=None):
        """Comincia a isolare voice, o la più probabile."""
        ready = [v for v in self.engine.voices if v.ready]
        if voice is None and ready:
            voice = max(ready, key=lambda v: (v.name == self.engine.last, len(v.clips)))
        if voice is None:
            self.dead = True                                      # non ci sono ancora abbastanza campioni di nessuno
        else:
            self.guess, self.stream, self.fresh = voice, self.engine.vox.stream(voice.sample), True

    def lock(self, speech: bytes) -> bool:
        """speech: da quando qualcuno parla. Può aver cominciato la TV, quindi si guardano sia l'inizio sia la fine."""
        x, n = floats(speech), int(self.WINDOW_S * RATE)
        voice, like = max((self.engine.who(w) for w in ([x[:n], x[-n:]] if len(x) > n else [x])), key=lambda r: r[1])
        if voice is None:
            self.dead = True
            return False
        if self.guess is None or voice.name != self.guess.name and like >= MAYBE:      # scommessa sbagliata, o probabilmente
            self.bet(voice)
        if like >= MATCH:
            self.voice, self.like, self.engine.last = voice, like, voice.name
        return self.on

    def push(self, pcm: bytes) -> bytes:
        return ints(self.stream.push(floats(pcm)))

    def off(self):
        self.voice = self.guess = self.stream = None
        self.dead = True
