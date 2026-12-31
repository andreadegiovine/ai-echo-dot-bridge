"""Voce "giulia": la voce italiana dell'Alexa originale (Ivona, 2018), con il motore che l'Echo Show 8 ha nel firmware. È per ARM e
Android: gira con qemu-arm, senza Android, dentro giulia/giulia.c (lo compila .github/workflows/giulia.yml).
Voce e motore sono di Amazon e non stanno nel repository: al primo avvio si scaricano dai server di Amazon."""
import asyncio
import contextlib
import hashlib
import logging
import os
import re
import shutil
import struct
import tempfile
import time
import urllib.request
import zipfile
import zlib

log = logging.getLogger("tts")
HOST = "giulia-1"                                                 # lo stesso nome in .github/workflows/giulia.yml
HOST_URL = f"https://github.com/andreadegiovine/ai-echo-dot-bridge/releases/download/{HOST}/giulia"
VOICE_URL = ("https://s3.amazonaws.com/lss-tts-voices/ivona/1375/packs/arm/javaspec/d8345bc78e224aa49f6a20f9add2c7fb/"
             "ivona_ita.ita.giulia.jar")
VOICE_SHA = "4c0b69300a15052b133cdb4f3d787c81d37ef7b4eff95ae5ea639870807456d4"
VOICE_FILES = "lang_it_it.dat", "libtiver.so", "libttsivonavoice.so", "libvoice_it_giulia.so", "vox_it_giulia22i-xa"
# Firmware dell'Echo Show 8 di prima generazione, Fire OS 6.5.7.0 (NS6570). È uno zip: di system.new.dat, l'immagine di /system senza i
# blocchi vuoti, servono 8 file che stanno nel primo quarto. nome: (primo blocco, byte, sha256), nell'ordine in cui arrivano.
FIRMWARE_URL = ("https://d1s31zyz7dcc2d.cloudfront.net/2025/8/23/a4b315d6-00d4-4815-85c2-c36c01fa1ff2/"
                "update-kindle-crown-NS6570_user_6074_0012383140484.bin")
FIRMWARE_AT, BLOCK = 11605104, 4096                               # dove comincia system.new.dat, compresso
SYSTEM = {
    "bin/linker": (3764, 630460, "20360ebffd2affa3199ceb4395c3ac3ef932c0683f88444cc9c2b68b64c97893"),
    "lib/libc++_shared.so": (104889, 657000, "5b3d87471419b16e36ea0abafd9e68e02c7d5b6a308f9fa81bef2e9a10740450"),
    "lib/libttsivona.so": (105050, 120352, "bbaf5fde2fad18199d2800a363294331ad65763b7e6d946d0251223136df318b"),
    "lib/libc.so": (142386, 780356, "593a5f875201282fb1a7c44cc4b2c7462da3dad22f02c086f7153395e09154f2"),
    "lib/libdl.so": (144307, 13640, "efb8d634212b215b53f8c95f2b8372e9139ee13dc74717b7d25999de97d5b1cc"),
    "lib/liblog.so": (147534, 67460, "26070ec3ccb2e36e44240aad274672cbeed4166c9058c3754af4e3367f8ab478"),
    "lib/libm.so": (147592, 132820, "3703abfae55405f1ca876cfaf5c8e41b0dafdd30d4ecec88cbd1100c5b0341ed"),
    "lib/libstdc++.so": (159253, 22044, "c8d84050fa2bf983e5bb32e556db3f692c2fb7afb9d8c9fac1ab131953a40e66")}
VOICE_DIR = "/data/securedStorageLocation/com.amazon.providers.contentsupport/tts/ivona/ita.ita.giulia/"      # fisso nel motore
PACKAGES = f"1\ncom.ivona.tts.oem.voicebeta.ita.ita.giulia;0;2;2;IVONA Giulia;sdk;{VOICE_DIR};vox_it_giulia22i-xa\n"
RATE = 22050
START_S, ANSWER_S = 120, 15                                       # caricamento della voce; attesa dell'audio
RESTART_S = 5
TAIL_S = 0.2                                                      # pausa dopo ogni frase


def _check(name, data, sha):
    if hashlib.sha256(data).hexdigest() != sha:
        raise RuntimeError(f"{name}: scaricato male (sha256 diverso)")


def _host(folder):
    with urllib.request.urlopen(HOST_URL + ".sha256", timeout=60) as r:
        sha = r.read().decode().split()[0]
    with urllib.request.urlopen(HOST_URL, timeout=60) as r:
        data = r.read()
    _check("giulia", data, sha)
    with open(os.path.join(folder, "giulia"), "wb") as f:
        f.write(data)
    os.chmod(f.name, 0o755)


def _voice(folder):
    jar, sha = os.path.join(folder, "voce.jar"), hashlib.sha256()
    with urllib.request.urlopen(VOICE_URL, timeout=60) as r, open(jar, "wb") as f:
        while data := r.read(1 << 20):
            sha.update(data)
            f.write(data)
    if sha.hexdigest() != VOICE_SHA:
        raise RuntimeError("voce di Giulia: scaricata male (sha256 diverso)")
    with zipfile.ZipFile(jar) as z:
        for name in VOICE_FILES:
            z.extract(name, folder)
    os.remove(jar)


def _system(folder):
    """Legge il firmware mentre arriva e tiene solo i file che servono; dopo l'ultimo smette."""
    for sub in "bin", "lib":
        os.mkdir(os.path.join(folder, sub))
    unzip, have, at = zlib.decompressobj(-15), b"", 0             # have: i byte da "at" in poi
    with urllib.request.urlopen(urllib.request.Request(FIRMWARE_URL, headers={"Range": f"bytes={FIRMWARE_AT}-"}), timeout=60) as r:
        if r.status != 206:
            raise RuntimeError(f"firmware: risposta inattesa (HTTP {r.status})")
        for name, (block, size, sha) in SYSTEM.items():
            start = block * BLOCK
            while at + len(have) < start + size:
                if not (data := r.read(1 << 18)):
                    raise RuntimeError("firmware: scaricamento interrotto")
                have += unzip.decompress(data)
                if skip := min(len(have), max(0, start - at)):
                    have, at = have[skip:], at + skip
            data = have[start - at:start - at + size]
            _check(name, data, sha)
            with open(os.path.join(folder, name), "wb") as f:
                f.write(data)
    os.chmod(os.path.join(folder, "bin/linker"), 0o755)


def ensure(data_dir: str) -> str:
    """Prepara una volta la cartella che il motore vede come /: 230 MB (520 MB da scaricare). Ogni parte resta solo se è completa."""
    root = os.path.join(data_dir, "giulia")
    for name, what, get in ((HOST, "il programma che la fa parlare", _host), (VOICE_DIR.strip("/"), "la voce (195 MB)", _voice),
                            ("system", "il motore, dal firmware dell'Echo (323 MB)", _system)):
        path = os.path.join(root, name)
        if os.path.isdir(path):
            continue
        log.info("giulia: scarico %s", what)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = tempfile.mkdtemp(prefix=".parziale-", dir=root)
        try:
            get(tmp)
            os.rename(tmp, path)
        except zipfile.BadZipFile as e:
            raise RuntimeError(f"{what}: {e}") from e
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    files = os.path.join(root, "dati/com.ivona.tts.oem/files")
    os.makedirs(files, exist_ok=True)
    with open(os.path.join(files, "ivona_pkgs.csv"), "w") as f:
        f.write(PACKAGES)
    return os.path.abspath(root)


def clean(text: str) -> str:
    """Una riga senza segni di SSML, che il motore interpreterebbe."""
    text = re.sub(r"\s*&\s*", " e ", text)
    return re.sub(r"[\s<>\x00-\x1f\x7f]+", " ", text).strip()


class Giulia:
    def __init__(self, data_dir: str, speed: float = 1.0):
        self.data_dir, self.rate = data_dir, min(400, max(50, round(speed * 100)))
        self.up, self.down = asyncio.Event(), asyncio.Event()     # pronta a parlare; si è fermato almeno una volta
        self.proc = self._keeper = None
        self.error = ""

    async def start(self):
        """Torna quando la voce è pronta. RuntimeError se qui non può funzionare."""
        qemu = shutil.which("qemu-arm") or shutil.which("qemu-arm-static")
        if not qemu:
            raise RuntimeError("manca qemu-arm: installa il pacchetto qemu-user")
        root = await asyncio.to_thread(ensure, self.data_dir)
        self.cwd = root + VOICE_DIR                               # da qui il motore carica le librerie della voce
        self.cmd = [qemu, "-L", root, os.path.join(root, HOST, "giulia"), "/dati/", str(self.rate)]
        self._keeper = asyncio.create_task(self._keep())
        waits = [asyncio.create_task(e.wait()) for e in (self.up, self.down)]
        await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        for w in waits:
            w.cancel()
        if not self.up.is_set():
            await self.stop()
            raise RuntimeError(f"il motore non parte: {self.error}")
        began, first, size = time.monotonic(), None, 0
        async for pcm in self.stream("Va bene, ho spento le luci del salotto e della cucina."):
            first, size = first or time.monotonic() - began, size + len(pcm)
        took = time.monotonic() - began
        log.info("giulia: comincia a parlare dopo %.2f s, %.2f s di calcolo per ogni secondo di voce", first, took / (size / 2 / RATE))

    async def _block(self) -> bytes | None:
        """PCM, oppure None a frase finita."""
        size, = struct.unpack("<i", await self.proc.stdout.readexactly(4))
        if size < 0:
            raise RuntimeError("frase non riuscita")
        return await self.proc.stdout.readexactly(size) if size else None

    async def _keep(self):
        """Tiene acceso il motore: se si ferma lo riavvia."""
        while True:
            try:
                self.proc = await asyncio.create_subprocess_exec(*self.cmd, cwd=self.cwd, stdin=asyncio.subprocess.PIPE,
                                                                 stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                last = b""
                errors = asyncio.create_task(self._errors())
                try:
                    async with asyncio.timeout(START_S):
                        await self._block()
                    self.up.set()
                    await self.proc.wait()
                except (asyncio.IncompleteReadError, TimeoutError, RuntimeError):
                    pass
                finally:
                    self.up.clear()
                    if self.proc.returncode is None:
                        self.proc.kill()
                        await self.proc.wait()
                    last = await errors
                self.error = f"si è fermato ({self.proc.returncode}) {last.decode(errors='replace')[-200:]}"
            except OSError as e:
                self.error = str(e)
            log.error("giulia: %s", self.error)
            self.down.set()
            await asyncio.sleep(RESTART_S)

    async def _errors(self) -> bytes:
        last = b""
        while data := await self.proc.stderr.read(4096):          # va letto, altrimenti il motore si blocca
            last = (last + data)[-600:]
        lines = [x for x in last.splitlines() if x.strip() and b"unsupported flags" not in x]      # avviso innocuo, a ogni avvio
        return lines[-1] if lines else b""

    async def stop(self):
        if self._keeper:
            self._keeper.cancel()
            await asyncio.gather(self._keeper, return_exceptions=True)

    def _kill(self):
        self.up.clear()                                           # _keep lo riavvia
        if self.proc.returncode is None:
            self.proc.kill()

    async def stream(self, text: str):
        """PCM a 16 bit a RATE, mentre viene generato; chiudendolo prima il motore smette. Una frase alla volta."""
        if not self.up.is_set():
            raise RuntimeError("il motore non è pronto")
        done = False
        try:
            self.proc.stdin.write(clean(text).encode()[:16000] + b"\n")
            while pcm := await asyncio.wait_for(self._block(), ANSWER_S):
                yield pcm
            done = True
        except RuntimeError:
            done = True                                           # l'ha detto lui: è già pronto per la prossima
            raise
        except (OSError, asyncio.IncompleteReadError, TimeoutError) as e:
            self._kill()
            done = True
            raise RuntimeError(f"il motore non risponde: {type(e).__name__}") from e
        finally:
            if not done:                                          # interrotta: quello che resta non serve
                try:
                    self.proc.stdin.write(b"\n")
                    async with asyncio.timeout(ANSWER_S):
                        with contextlib.suppress(RuntimeError):
                            while await self._block():
                                pass
                except BaseException as e:                        # noqa: BLE001
                    self._kill()                                  # a metà di un blocco non si può più andare avanti
                    if not isinstance(e, (OSError, asyncio.IncompleteReadError, TimeoutError)):
                        raise
        yield bytes(int(TAIL_S * RATE) * 2)
