"""Audio servito via HTTP all'Echo (modalità ESPHome): risposte e annunci come WAV in streaming.

L'Echo scarica la risposta da un URL (come fa con Home Assistant) e la suona mentre arriva. Il WAV parte appena c'è
la prima frase; la lunghezza nell'intestazione è "sconosciuta" (hassmic legge fino alla fine della connessione)."""
import asyncio
import collections
import logging
import re
import struct
import time
import uuid
from urllib.parse import urlsplit

from . import speech

log = logging.getLogger("echo-bridge")

_streams: dict[str, "AudioStream"] = {}
MAX_AGE_S = 600


def check_url(url):
    """Solo http e https: ffmpeg aprirebbe anche i file del container."""
    if not isinstance(url, str) or not re.match(r"https?://[^\s/]", url, re.I):
        raise ValueError("serve un URL http o https")
    return url


def wav_header(rate, width=2, channels=1):
    size = 0xFFFFFFFF - 36
    return (b"RIFF" + struct.pack("<I", 0xFFFFFFFF) + b"WAVE" +
            b"fmt " + struct.pack("<IHHIIHH", 16, 1, channels, rate, rate * channels * width, channels * width, width * 8) +
            b"data" + struct.pack("<I", size))


class AudioStream:
    """Un flusso audio: chi produce chiama start()/chunk()/finish(), il server HTTP lo legge (anche più volte)."""

    def __init__(self, gain=1.0):
        self.id = uuid.uuid4().hex
        self.gain = gain
        self.fmt = None
        self.parts: list[bytes] = []
        self.done = False
        self.changed = asyncio.Event()
        self.created = time.monotonic()
        self.voice_until = 0.0                    # quando finisce di suonare la voce mandata finora (il silenzio non conta)
        self.first_voice = 0.0                    # quando è arrivato il primo pezzo di voce
        self.whisper = None                       # Future: True se hai sussurrato. Si aspetta solo prima di parlare
        self.readers = 0
        self.on_abandoned = None                  # l'Echo ha smesso di ascoltare prima della fine
        _streams[self.id] = self
        _gc()

    @property
    def path(self):
        return f"/audio/{self.id}.wav"

    @property
    def started(self):
        return self.fmt is not None

    def _notify(self):
        self.changed.set()
        self.changed = asyncio.Event()

    def start(self, rate, width=2, channels=1):
        if self.fmt is None:
            self.fmt = (rate, width, channels)
            self.parts.append(wav_header(rate, width, channels))
            self._notify()

    def chunk(self, pcm: bytes, raw=False):
        if not pcm or self.done:
            return
        if not raw:
            rate, width, ch = self.fmt
            self.voice_until = max(time.monotonic(), self.voice_until) + len(pcm) / (rate * width * ch)
            self.first_voice = self.first_voice or time.monotonic()
        self.parts.append(pcm if raw else speech.attenuate(pcm, self.gain))
        self._notify()

    def silence(self, seconds):
        rate, width, ch = self.fmt
        self.chunk(b"\0" * int(rate * seconds) * width * ch, raw=True)

    def finish(self):
        if not self.done:
            self.done = True
            self._notify()

    async def read(self):
        i, self.readers = 0, self.readers + 1
        try:
            while True:
                while i < len(self.parts):
                    yield self.parts[i]
                    i += 1
                if self.done:
                    return
                ev = self.changed
                await ev.wait()
        finally:
            self.readers, self.created = self.readers - 1, time.monotonic()
            if not self.done:
                asyncio.get_running_loop().call_later(1, self._check_abandoned)     # l'Echo può anche riaprirlo

    def _check_abandoned(self):
        if not self.done and not self.readers and self.on_abandoned:
            self.on_abandoned()

    def say_ready(self, text):
        """Una delle frasi d'errore già pronte: non passa dal servizio della voce, che può essere quello che non va."""
        fmt, pcm = speech.ready(text, self.fmt)
        self.start(*fmt)
        self.chunk(pcm)

    async def feed_sentence(self, text):
        """Sintetizza una frase con Piper dentro questo flusso."""
        async for kind, value in speech.synthesize(text):
            if self.whisper:
                self.gain, self.whisper = speech.whisper_gain() if await self.whisper else 1.0, None
            if kind == "start":
                self.start(*value)
            else:
                self.chunk(value)


RW_TIMEOUT_S = 10                                 # sorgente che non manda niente: ffmpeg si ricollega
BITRATE = 24000                                   # byte al secondo dell'MP3 per l'Echo
MUTE_LOG_S = 5                                    # senza audio da ffmpeg: avviso nel log
MUTE_MAX_S = 60                                   # e dopo altri tentativi andati a vuoto: errore
ECHO_WAIT_S = 14                                  # hassmic chiude un URL che non manda niente per 15 s


def site(url):
    """Il nome del sito: nel log non va mai l'URL intero, può contenere chiavi."""
    try:
        return urlsplit(url or "").hostname or "?"
    except ValueError:
        return "?"


def shown(title, url):
    """Il titolo per il log. Senza titolo un brano ha per titolo il suo URL."""
    return title if title != url else site(url)


def http_options(url):
    """Una sorgente che chiude o ammutolisce: ffmpeg si ricollega e continua da dov'era. -rw_timeout (microsecondi) conta
    solo mentre ffmpeg aspetta la rete, non quando è il bridge a leggere piano."""
    if not url.lower().startswith(("http://", "https://")):
        return []
    return ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5", "-rw_timeout", str(RW_TIMEOUT_S * 1_000_000)]


class Mute(Exception):
    """La sorgente non manda più audio, nemmeno ricollegandosi."""


class Source:
    """L'audio che esce da ffmpeg, con il conto di quanto lo si aspetta: una sorgente può ammutolire senza chiudere.
    rate: byte al secondo."""

    def __init__(self, proc, label, rate):
        self.stdout, self.label, self.rate = proc.stdout, label, rate
        self._stderr = asyncio.get_running_loop().create_task(self._last_errors(proc.stderr))
        self.waited = 0.0                         # quanto è durata l'ultima attesa
        self._ends = None                         # quando finisce di suonare l'audio arrivato finora
        self._silence = 0.0                       # i silenzi che si sono sentiti, in tutto
        self._mute = False
        self._gap = None                          # dopo un'attesa: (quanto è durata, il silenzio sentito)
        self._after = 0                           # byte arrivati da allora

    async def read(self, n):
        began = time.monotonic()
        try:
            data = await self._read(n, began)
        finally:
            self.waited, self._mute = time.monotonic() - began, False
        now = time.monotonic()
        if data:
            if self.waited >= MUTE_LOG_S:
                heard = max(0.0, now - (self._ends or began))
                self._silence += heard
                self._gap, self._after = (self.waited, heard), 0
            self._ends = max(now, self._ends or now) + len(data) / self.rate
            if self._gap and self._after < self.rate <= self._after + len(data):         # non solo la coda di gave_up()
                log.info("%s: l'audio è ripreso dopo %.0f s di silenzio", self.label, self._gap[1])
            self._after += len(data)
        return data

    async def _read(self, n, began):
        try:
            return await asyncio.wait_for(self.stdout.read(n), MUTE_LOG_S)
        except asyncio.TimeoutError:
            log.warning("%s: nessun audio dalla sorgente da %d s", self.label, MUTE_LOG_S)
        self._mute = True
        try:
            return await asyncio.wait_for(self.stdout.read(n), MUTE_MAX_S - MUTE_LOG_S)
        except asyncio.TimeoutError:
            raise Mute(f"nessun audio dalla sorgente per {MUTE_MAX_S} s") from None

    def silence(self):
        """Secondi di silenzio sentiti finora, compreso quello in corso."""
        return self._silence + (max(0.0, time.monotonic() - self._ends) if self._mute and self._ends else 0.0)

    def gave_up(self):
        """A fine audio: ffmpeg esce con 0 anche quando si arrende con una sorgente muta, e prima manda la coda che aveva in
        pancia (meno di 1 s). Un brano finito davvero non si fa aspettare."""
        return self.waited >= RW_TIMEOUT_S or bool(self._gap and self._gap[0] >= RW_TIMEOUT_S and self._after < self.rate)

    @staticmethod
    async def _last_errors(stderr):
        """Va letto sempre: con la pipe piena (una radio con tanti piccoli errori) ffmpeg si fermerebbe, muto."""
        tail = b""
        while data := await stderr.read(4096):
            tail = (tail + data)[-20000:]
        return tail

    async def error(self):
        """Gli ultimi messaggi di ffmpeg, quando è finito. Il nome del sito al posto degli URL, e prima di tagliare: mai un
        pezzo di URL."""
        text = re.sub(r"https?://[^\s'\"]*[^\s'\".:,;]", lambda m: site(m[0]), (await self._stderr).decode(errors="replace"))
        return text.strip()[-300:]


class ReadAhead:
    """Legge una Source in anticipo, fino a max_s secondi, così i suoi rallentamenti non si sentono."""
    WINDOW_S = 10                                 # su quanto si misura la velocità della sorgente

    def __init__(self, source, max_s):
        self.source, self.limit = source, int(max_s * source.rate)
        self.data, self.error, self.done = bytearray(), None, False
        self._news, self._room = asyncio.Event(), asyncio.Event()
        self._got = collections.deque()           # (quando, byte arrivati)
        self.task = asyncio.get_running_loop().create_task(self._run())

    async def _run(self):
        try:
            while data := await self.source.read(65536):
                self.data += data
                self._got.append((time.monotonic(), len(data)))
                while self._got[0][0] < time.monotonic() - self.WINDOW_S:
                    self._got.popleft()
                self._news.set()
                while len(self.data) >= self.limit:
                    self._room.clear()
                    await self._room.wait()
        except Exception as e:                    # noqa: BLE001 - la rilancia take(), dopo l'audio già arrivato
            self.error = e
        finally:
            self.done = True
            self._news.set()

    async def take(self, n, ready=0, timeout=None) -> bytes:
        """n byte, appena ce ne sono almeno ready: meno solo a fine audio, poi b"". TimeoutError se non arrivano in tempo."""
        async with asyncio.timeout(timeout):
            while len(self.data) < max(n, ready) and not self.done:
                self._news.clear()
                await self._news.wait()
        if self.error and not self.data:
            raise self.error
        data = bytes(self.data[:n])
        del self.data[:n]
        self._room.set()
        return data

    def speed(self) -> float:
        """Secondi di audio arrivati per ogni secondo, negli ultimi WINDOW_S. Ha senso solo quando la scorta è vuota."""
        since = time.monotonic() - self.WINDOW_S
        return sum(n for t, n in self._got if t >= since) / self.source.rate / self.WINDOW_S

    def close(self):
        self.task.cancel()


class ProcStream:
    """Musica: ffmpeg legge la sorgente (es. l'URL audio di YouTube) e la converte in MP3, che l'Echo sa suonare.
    ffmpeg parte quando l'Echo apre l'URL e si ferma quando l'Echo chiude o con close()."""
    media_type = "audio/mpeg"

    def __init__(self, url, headers=None, seek=0.0, live=False, label="musica", duration=None):
        self.id = uuid.uuid4().hex
        self.label, self.duration = label, duration
        self.source = None
        self.url, self.headers, self.seek, self.live = url, headers or {}, seek, live
        self.created, self.readers = time.monotonic(), 0
        self.proc = None
        self.finished = False                     # la sorgente è finita (fine del brano), non interrotta
        self.error = ""
        _streams[self.id] = self
        _gc()

    @property
    def path(self):
        return f"/audio/{self.id}.mp3"

    def command(self):
        cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error"]
        if self.headers:
            cmd += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in self.headers.items())]
        cmd += http_options(self.url)
        if self.seek > 0 and not self.live:
            cmd += ["-ss", f"{self.seek:.1f}"]
        return cmd + ["-i", self.url, "-vn", "-ac", "2", "-ar", "44100", "-c:a", "libmp3lame", "-b:a", f"{BITRATE * 8 // 1000}k",
                      "-f", "mp3", "pipe:1"]

    async def read(self):
        self.close()
        self.readers += 1
        try:
            async for data in self._read():
                yield data
        finally:
            self.readers, self.created = self.readers - 1, time.monotonic()

    async def _read(self):
        self.proc = proc = await asyncio.create_subprocess_exec(
            *self.command(), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        self.source = source = Source(proc, self.label, BITRATE)
        sent = 0
        try:
            while data := await source.read(16384):
                sent += len(data)
                yield data
            await proc.wait()
            at_end = self.duration and not self.live and self.seek + sent / BITRATE >= self.duration - 2
            if proc.returncode == 0 and (at_end or not source.gave_up()):
                self.finished = True
            else:
                self.error = await source.error() or "la sorgente non manda più audio"
        except Mute as e:
            self.error = str(e)
        finally:
            if not self.finished and not self.error and source.waited >= ECHO_WAIT_S:      # l'ha chiuso l'Echo, stanco di aspettare
                self.error = f"nessun audio dalla sorgente per {source.waited:.0f} s"
            if proc.returncode is None:
                proc.kill()

    def close(self):
        if self.proc and self.proc.returncode is None:
            self.proc.kill()


def get(stream_id) -> "AudioStream | ProcStream | None":
    return _streams.get(stream_id)


def _gc():
    """Via quelli che nessuno ascolta da MAX_AGE_S: una canzone lunga o una radio in corso restano."""
    now = time.monotonic()
    for k in [k for k, s in _streams.items() if not s.readers and now - s.created > MAX_AGE_S]:
        _streams.pop(k, None)
