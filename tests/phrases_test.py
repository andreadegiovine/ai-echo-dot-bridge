"""Le frasi di casa: quali impara, quando contano, quando le dimentica, e il file su disco."""
import json
import os
import stat
import sys
import tempfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from echobridge import config as c, phrases  # noqa: E402

c.STATE_DIR = tempfile.mkdtemp()
PATH, DAY = os.path.join(c.STATE_DIR, "frasi-imparate.json"), 86400
bad = []


def check(ok, what):
    print("ok  " if ok else "FAIL", what)
    ok or bad.append(what)


p = phrases.Phrases()
p.heard("Riproduci Ninna Nanna.")
check(p.usual() == [], "una volta non basta")
p.heard("riproduci  ninna nanna")
check(p.usual() == ["riproduci ninna nanna"], "due volte sì, anche scritta diversa")
for t in ("Stop.", "Stop.", "Grazie.", "Grazie.", "una frase lunga come quelle che si sentono in tutti i film", "", " "):
    p.heard(t)
for _ in range(3):
    p.heard("Timer di 10 minuti.")
p.heard("timer di dieci minuti")
check(p.usual() == ["timer di dieci minuti", "riproduci ninna nanna"], "prima le più dette; né parole singole né frasi lunghe")
check(phrases.Phrases().usual() == p.usual(), "resta dopo un riavvio")
check(stat.S_IMODE(os.stat(PATH).st_mode) == 0o600, "il file lo legge solo il bridge")
with mock.patch.object(phrases.time, "time", lambda now=phrases.time.time(): now + 61 * DAY):
    check(p.usual() == [], "dopo due mesi non contano più")
    p.heard("che ore sono?")
    check(len(p.items) == 1, "e spariscono dal file")
q = phrases.Phrases.__new__(phrases.Phrases)
q.path, q.items = PATH, {}
with mock.patch.object(phrases, "save"):
    for i in range(50):
        q.heard(f"accendi la luce {i}"), q.heard(f"accendi la luce {i}")
    for i in range(400):
        q.heard(f"frase della televisione {i}")
check(len(q.items) == phrases.MOST and len(q.usual()) == phrases.SENT, "la TV non le caccia via e non crescono all'infinito")
for text in ("{", "[]", '{"a": 1}', '{"a": {"text": 3, "times": 1, "last": 1}}', '{"a": {"text": "x y", "times": "2", "last": 1}}'):
    open(PATH, "w").write(text)
    r = phrases.Phrases()
    r.heard("che ore sono?"), r.heard("che ore sono?")
    check(r.usual() == ["che ore sono?"] and json.load(open(PATH)), f"file rovinato, ricomincia: {text}")
c.LEARN_PHRASES = False
check(r.usual() == [], "LEARN_PHRASES=0: spento")
c.LEARN_PHRASES, c.STATE_DIR = True, "/proc/no"
r = phrases.Phrases()
r.heard("che ore sono?"), r.heard("che ore sono?")
check(r.usual() == ["che ore sono?"], "se il disco non va funziona lo stesso, in memoria")
sys.exit(bool(bad))
