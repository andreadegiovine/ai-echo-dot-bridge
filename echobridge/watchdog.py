"""Il segnale di vita per systemd: se il programma resta bloccato, senza cadere, systemd lo riavvia.

Nel servizio serve solo NotifyAccess=main: il controllo lo chiede il programma quando è pronto (WATCHDOG_USEC), così scaricare e
caricare i modelli può durare quanto serve. Senza systemd non fa niente."""
import asyncio
import contextlib
import faulthandler
import itertools
import logging
import os
import socket
import time

log = logging.getLogger("watchdog")
LIMIT_S = 60                                                      # senza segnali per tanto: riavvio
EVERY_S = 15
STUCK_S = 180                                                     # un lavoro (una frase da trascrivere o da dire) non dura così tanto

_jobs, _ids, _beating = {}, itertools.count(), None


@contextlib.contextmanager
def working():
    """Un lavoro fuori dal ciclo degli eventi, che può bloccarsi senza fermare il resto: se dura troppo il segnale smette."""
    job = next(_ids)
    _jobs[job] = time.monotonic()
    try:
        yield
    finally:
        del _jobs[job]


def stuck():
    return any(time.monotonic() - began > STUCK_S for began in _jobs.values())


def _tell(path, message):
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
        s.connect("\0" + path[1:] if path.startswith("@") else path)
        s.sendall(message.encode())


async def _beat(path):
    _tell(path, f"WATCHDOG_USEC={LIMIT_S * 1_000_000}\nWATCHDOG=1")
    while True:
        await asyncio.sleep(EVERY_S)
        if stuck():
            log.error("bloccato da più di %d s: systemd mi riavvia", STUCK_S)
            return
        with contextlib.suppress(OSError):                        # systemd che si riavvia
            _tell(path, "WATCHDOG=1")


def start():
    """Da chiamare quando il programma è pronto, dentro il ciclo degli eventi."""
    global _beating
    path = os.environ.get("NOTIFY_SOCKET")
    if path and _beating is None:
        faulthandler.enable()                                     # systemd lo ferma con SIGABRT: nel log resta dov'era bloccato
        _beating = asyncio.get_running_loop().create_task(_beat(path))
