"""Voce "ginevra": ZONOS3-Mini di Zyphra (pesi Apache 2.0, motore MIT), tutta sul processore. È più naturale di Piper ma genera solo
poco più in fretta di come parla, quindi l'audio esce mentre viene generato, appena ce n'è abbastanza per non interrompersi.
Il motore (servers/ggml, C++) è un processo a parte su 127.0.0.1: lo compila .github/workflows/zonos3.yml."""
import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import socket
import tarfile
import tempfile
import time
import urllib.request

import httpx
import numpy as np

log = logging.getLogger("tts")
ENGINE = "zonos3-9d9dfaa"                                         # lo stesso nome in .github/workflows/zonos3.yml
ENGINE_URL = f"https://github.com/andreadegiovine/ai-echo-dot-bridge/releases/download/{ENGINE}/{ENGINE}-x86_64.tar.gz"
MODEL_URL = "https://huggingface.co/Zyphra/ZONOS3-Mini/resolve/8843977b1f3340c2bd8d7082692809ad5189e33c/gguf/"
VOICE = "voices/Italian/Ginevra_it_F_1.embedding.npy"
MODELS = {"backbone-ptq.gguf": "66fceb6d73a8c30bde80249e4112bb308380ab7f3384fa11c8e4048115e4ceec",
          "zac-keep2.gguf": "834e5b70b88294afc3c702a478487e0664dcc6b574c16fc6167d72444aabeafd",
          "steer.gguf": "6e8e3f86e89a09801ce083b9286f43263ec696acfaff72e25aca537aa9efa90c",
          VOICE: "950ecf44f57fd053effd83c65f7f35059df0dcd1bb99dbc197b6649507171621"}
RATE = 44100
START_S, ANSWER_S = 180, 15                                       # caricamento del motore; attesa dell'audio
RESTART_S = 5
FRAMES = 5                                                        # blocchi d'audio da 1/3 di secondo: con quelli di base (15) comincia dopo
BLOCK_S = FRAMES / 15
PAD_S = 0.4                                                       # silenzio al massimo, per non aspettare il blocco dopo
TAIL_S, COMMA_S = 0.25, 0.08                                      # pausa dopo ogni frase, e dopo la parte detta fino a una virgola
CHARS_S = 14                                                      # caratteri letti in un secondo
QUIET = 0.004
SEED, SHORT_SEED = 7, 5                                           # la stessa frase esce sempre uguale; su quelle brevi 5 sbaglia meno
PAUSE_S = 0.2
STYLE = "age=-1 intonation=1 chatty=1.5 calm=1.5"
# I cursori di https://zyphra.com/zonos3-mini/localplayground: nome -> (direzione nel motore, minimo, massimo)
SLIDERS = {
    "gender": ("identity.gender", -3, 3), "age": ("identity.age", -3, 3), "pitch": ("pitch.pitch", -3, 3),
    "intonation": ("pitch.pitch_range", -3, 3), "deep": ("texture.deep", 0, 6), "bright": ("texture.shrill", 0, 6),
    "husky": ("texture.husky", 0, 6), "raspy": ("texture.raspy", 0, 6), "soft": ("texture.soft", 0, 6),
    "authority": ("texture.authoritative", 0, 6), "pace": ("delivery.tempo", -3, 3), "chatty": ("delivery.conversational", -5, 5),
    "hesitation": ("disfluency.disfluent", -8, 20), "liveliness": ("expressive.expressive", -16, 16),
    "valence": ("mood.valence", -6, 6), "arousal": ("mood.arousal", -6, 6), "happy": ("emotions.happy", 0, 6),
    "calm": ("emotions.serene", 0, 8), "sad": ("emotions.sad", 0, 8)}
PACE = (0.451, -2), (0.689, -1), (1, 0), (1.284, 1), (1.587, 2)   # velocità -> cursore "pace" (tabella "timing" di steer.gguf)


def controls(style: str, speed: float = 1.0) -> dict[str, float]:
    """"age=-1 chatty=1.5" nei nomi del motore. Quello che non si capisce è ignorato, con un avviso."""
    out = {}
    for item in re.split(r"[\s;]+", style.strip()):
        name, _, value = item.partition("=")
        try:
            direction, low, high = SLIDERS[name.lower()]
            value = float(value.replace(",", "."))
        except (KeyError, ValueError):
            if item:
                log.warning("TTS_STYLE: %r ignorato (cursori: %s)", item, ", ".join(SLIDERS))
            continue
        out[direction] = min(high, max(low, value))
    if speed != 1:
        pace = float(np.interp(speed, *zip(*PACE)))
        out["delivery.tempo"] = min(3, max(-3, out.get("delivery.tempo", 0) + pace))
    return {k: v for k, v in out.items() if v}


def _fetch(url, path, sha):
    with urllib.request.urlopen(url, timeout=60) as r, open(path, "wb") as f:
        shutil.copyfileobj(r, f, 1 << 20)
    with open(path, "rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != sha:
            raise RuntimeError(f"{os.path.basename(path)}: scaricato male (sha256 diverso)")


def ensure(data_dir: str) -> tuple[str, str]:
    """Scarica una volta motore e modello (1,1 GB). Un file resta solo se è completo."""
    engine, model = os.path.join(data_dir, ENGINE), os.path.join(data_dir, "ginevra")
    os.makedirs(os.path.join(model, os.path.dirname(VOICE)), exist_ok=True)
    if not os.path.isdir(engine):
        log.info("scarico il motore della voce")
        tmp = tempfile.mkdtemp(prefix=".parziale-", dir=data_dir)
        try:
            with urllib.request.urlopen(ENGINE_URL + ".sha256", timeout=60) as r:
                sha = r.read().decode().split()[0]
            _fetch(ENGINE_URL, tmp + "/motore.tar.gz", sha)
            with tarfile.open(tmp + "/motore.tar.gz") as tar:
                tar.extractall(tmp, filter="data")
            os.rename(os.path.join(tmp, ENGINE), engine)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    for name, sha in MODELS.items():
        path = os.path.join(model, name)
        if not os.path.exists(path):
            log.info("scarico %s", name)
            _fetch(MODEL_URL + name, path + ".parziale", sha)
            os.replace(path + ".parziale", path)
    return os.path.join(engine, "zonos3-server"), model


def supported() -> bool:
    try:
        with open("/proc/cpuinfo") as f:
            flags = set(next(line for line in f if line.startswith("flags")).split())
    except (OSError, StopIteration):
        return False
    return {"avx2", "fma", "f16c", "bmi2"} <= flags


def short(text: str) -> bool:
    """Fino a tre parole senza pause: il modello, abituato alle frasi, spesso ci aggiunge suoni inventati."""
    return len(text.split()) <= 3 and not re.search(r"[^\w\s'’-]\s*\w", text)


class Cut:
    """Chiude una frase breve alla prima pausa: quello che segue è inventato."""

    def __init__(self, text):
        self.least = 0.6 * len(text) / CHARS_S                    # prima è una pausa fra due parole
        self.rest, self.said, self.quiet, self.done = np.zeros(0, "<f4"), 0.0, 0.0, False

    def __call__(self, x):
        """x dall'inizio della voce in poi -> la parte da dire."""
        x, n = np.concatenate([self.rest, x]), RATE // 50
        whole = len(x) // n
        self.rest = x[whole * n:]
        for i, level in enumerate(np.sqrt((x[:whole * n].reshape(-1, n) ** 2).mean(1))):
            self.said += 0.02
            self.quiet = 0.0 if level > 0.006 else self.quiet + 0.02
            if self.quiet >= PAUSE_S and self.said - self.quiet >= self.least:
                self.done = True
                return x[:(i + 1) * n]
        return x[:whole * n]


class Ginevra:
    def __init__(self, data_dir: str, threads: int, speed: float = 1.0, style: str = STYLE):
        self.data_dir, self.threads = data_dir, threads
        with socket.socket() as s:                                # una porta libera
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.controls = controls(style, speed)
        self.up = asyncio.Event()                                 # il motore risponde
        self.cost, self.weight = 0.9, 1                           # secondi di calcolo per ogni secondo di voce; quanto conta l'ultima misura
        self.proc = self._keeper = None
        self.http = httpx.AsyncClient(base_url=f"http://127.0.0.1:{self.port}", timeout=httpx.Timeout(ANSWER_S, connect=2), trust_env=False)

    async def start(self):
        """Torna quando la voce è pronta. RuntimeError se qui non può funzionare."""
        if not supported():
            raise RuntimeError("il processore non ha le istruzioni AVX2")
        self.cmd = await asyncio.to_thread(ensure, self.data_dir)
        with open(os.path.join(self.cmd[1], VOICE), "rb") as f:
            self.voice = base64.b64encode(f.read()).decode()
        self._keeper = asyncio.create_task(self._keep())
        try:
            await asyncio.wait_for(self.up.wait(), START_S)
        except TimeoutError:
            raise RuntimeError(f"il motore non risponde dopo {START_S} s") from None
        await self._measure()

    async def _measure(self):
        for _ in range(2):                                        # la prima è più lenta
            began, first = time.monotonic(), None
            async for _ in self.stream("Va bene, ho spento le luci del salotto e della cucina."):
                first = first or time.monotonic() - began
        self.weight = 0.3
        log.info("ginevra: comincia a parlare dopo %.1f s, %.2f s di calcolo per ogni secondo di voce%s", first or 0, self.cost,
                 "" if self.cost < 1 else ": questo processore è lento, le risposte lunghe partiranno più tardi")

    async def _keep(self):
        """Tiene acceso il motore: se si ferma lo riavvia."""
        binary, model = self.cmd
        env = {"PATH": os.environ.get("PATH", ""), "ZAC_THREADS": str(self.threads), "OMP_NUM_THREADS": str(self.threads),
               "ZONOS3_PREFIX_STREAM_CHUNK_FRAMES": str(FRAMES)}
        while True:
            last = b""
            try:
                self.proc = await asyncio.create_subprocess_exec(
                    binary, os.path.join(model, "backbone-ptq.gguf"), "--cpu", "--host", "127.0.0.1", "--port", str(self.port),
                    "--batch", "2", env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
                ready = asyncio.create_task(self._ready())
                try:
                    async for line in self.proc.stdout:           # va letto, altrimenti il motore si blocca
                        last = line.strip() or last
                    await self.proc.wait()
                finally:
                    ready.cancel()
                    self.up.clear()
                    if self.proc.returncode is None:
                        self.proc.kill()
                        await self.proc.wait()
                log.error("ginevra: il motore si è fermato (%s): %s", self.proc.returncode, last.decode(errors="replace")[-200:])
            except OSError as e:
                log.error("ginevra: il motore non parte: %s", e)
            await asyncio.sleep(RESTART_S)

    async def _ready(self):
        while True:
            with contextlib.suppress(httpx.HTTPError):
                if (await self.http.get("/v2/capabilities")).status_code == 200:
                    self.up.set()
                    return
            await asyncio.sleep(0.3)

    async def stop(self):
        if self._keeper:
            self._keeper.cancel()
            await asyncio.gather(self._keeper, return_exceptions=True)
        await self.http.aclose()

    async def stream(self, text: str):
        """PCM a 16 bit a RATE. Il primo pezzo esce quando il resto arriverà in tempo; chiudendolo prima il motore smette."""
        if not self.up.is_set():
            raise RuntimeError("il motore non è pronto")
        guess = len(text) / CHARS_S + 0.5
        cut = Cut(text) if short(text) else None
        lead = BLOCK_S * self.cost + 0.1 + max(0.0, guess * (1 - 1 / self.cost))             # audio pronto prima di cominciare
        body = {"text": text, "language": "it", "stream": True, "seed": SHORT_SEED if cut else SEED, "speaker_embedding_base64": self.voice,
                "speaker_mode": "embedding", "max_tokens": int(15 * (guess * 2.5 + 4)),       # 15 al secondo: se si perde, si ferma
                "headroom_db": 3}
        if self.controls:
            body["controls"] = self.controls
        rest, held, going, spoken, total, mark = b"", b"", False, False, 0, None
        try:
            async with self.http.stream("POST", "/v2/generate", json=body) as r:
                if r.status_code != 200:
                    raise RuntimeError(f"HTTP {r.status_code}: {(await r.aread()).decode(errors='replace')[:200]}")
                async for data in r.aiter_raw():
                    data = rest + data
                    rest = data[len(data) // 4 * 4:]
                    x = np.frombuffer(data[:len(data) // 4 * 4], "<f4")
                    total += len(x) / RATE
                    if not mark and total > 0.9:
                        mark = time.monotonic(), total
                    if not spoken:                                # comincia con 0,2-0,5 s di silenzio: attesa inutile
                        loud = np.flatnonzero(np.abs(x) > QUIET)
                        if not len(loud):
                            continue
                        spoken, x = True, x[max(0, loud[0] - RATE // 50):]
                    if cut:
                        x = cut(x)
                    pcm = (np.clip(x, -1, 1) * 32767).astype("<i2").tobytes()
                    if going:
                        yield pcm
                    else:
                        held += pcm
                        missing = lead - len(held) / 2 / RATE
                        if missing <= PAD_S and not (cut and cut.done):
                            going = True
                            yield bytes(int(max(0.0, missing) * RATE) * 2) + held
                    if cut and cut.done:
                        break
        except httpx.HTTPError as e:
            if self.proc and self.proc.returncode is None and isinstance(e, httpx.TimeoutException):
                self.up.clear()
                self.proc.kill()                                  # bloccato: _keep lo riavvia
            raise RuntimeError(f"il motore non risponde: {type(e).__name__}") from e
        if not spoken:
            raise RuntimeError("nessun audio")
        if mark and total - mark[1] > 0.9:
            self.cost += self.weight * ((time.monotonic() - mark[0]) / (total - mark[1]) - self.cost)
        if not going:
            yield held
        yield bytes(int((TAIL_S if text[-1:] not in ",;:" else COMMA_S) * RATE) * 2)
