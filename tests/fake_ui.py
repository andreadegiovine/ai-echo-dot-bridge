"""Interfaccia finta dello schermo, avviata da hassmic-host-screen (HASSMIC_SCREEN): scrive in un file quello che hassmic
le manda e gli passa i tocchi che il test mette nella fifo. Uso: fake_ui.py <log> <fifo>"""
import re
import sys
import threading

lock = threading.Lock()


def tell(b):
    with lock:
        sys.stdout.buffer.write(b); sys.stdout.buffer.flush()


def touches():
    while True:
        with open(sys.argv[2], "rb") as q:
            for line in q:
                tell(line)


threading.Thread(target=touches, daemon=True).start()
tell(b"ready 960 470\n")
tail = b""
with open(sys.argv[1], "ab", buffering=0) as log:
    while b := sys.stdin.buffer.read1(65536):
        log.write(b)
        buf = tail + b
        for m in re.finditer(rb"ping (\d+)\n", buf):
            tell(b"pong " + m[1] + b"\n")
        tail = buf[-24:]
