"""Timer, sveglie, promemoria e sleep della musica (echobridge/planner.py) nei casi difficili, con un Echo finto."""
import asyncio, datetime as dt, glob, json, os, sys, tempfile, time
from zoneinfo import ZoneInfo
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from echobridge import config as c, planner as p

bad = []


def check(ok, what):
    print(("ok   " if ok else "FAIL ") + what)
    if not ok: bad.append(what)


def refused(fn, *words):
    try:
        fn()
    except ValueError as e:
        return all(w in str(e) for w in words) or print("     ", e)
    return False


class Echo:
    name, label, by_id, states = "Sala", "10.0.0.1:26053", {}, {}
    def __init__(self):
        self.connected, self.answers, self.says, self.sent, self.vol = True, True, True, [], 0.4
        self.cli = self; self.music = self; self.playing = True
    def send_voice_assistant_timer_event(self, kind, tid, *a): self.sent.append((kind.name.rsplit("_", 1)[1], tid))
    async def alive(self):
        self.connected = self.answers
        return self.answers
    async def announce(self, text, listen=False): return self.says
    def volume(self): return self.vol
    def set_volume(self, v): self.vol = v
    def media(self, command): self.playing = False
    def status(self): return {"state": "playing" if self.playing else "paused"}


def fresh(echo=None):
    e = echo or Echo()
    return e, p.Planner(e, p.Store())


async def settle(): await asyncio.sleep(0.01)


async def main():
    e, pl = fresh()
    for s in (0, -5, 9999999999, float("nan"), float("inf"), "boh"):
        check(refused(lambda: pl.timer_start(s), "seconds") and not pl.s["timers"], f"timer di {s} secondi rifiutato, non salvato")
    t = pl.timer_start("90", "pasta"); f = pl.timer_start(600, "forno")
    check(refused(lambda: pl.timer_cancel(), "quale?", "pasta", "forno"), "annulla, ma ce ne sono due: quale?")
    check(refused(lambda: pl.timer_pause("lavatrice"), "lavatrice", "pasta"), "nome sbagliato: dice quali ci sono")
    check(pl.timers_find("il timer della Pasta") == [t] and pl.timers_find(f["id"]) == [f], "a parole, o per id")
    check(refused(lambda: pl.timer_add("forno", 9e9), "seconds") and f["total"] == 600, "aggiungere troppo: rifiutato, il timer resta com'era")
    pl.timer_cancel(all_=True); check(pl.timer_cancel(all_=True) == [] and refused(lambda: pl.timer_cancel("pasta"), "nessun timer"), "nessun timer")

    pl.alarm_add("07:00", "feriali", "Lavoro"); pl.alarm_add("7:00", "weekend", "Mare"); pl.alarm_add("08:30", name="")
    check(refused(lambda: pl.alarm_cancel("07:00"), "Lavoro", "Mare", "lun,mar"), "due sveglie alla stessa ora: quale?")
    check([a["name"] for a in pl.alarms_find("quella del mare delle 7:00")] == ["Mare"] and pl.alarms_find("8:30")[0]["time"] == "08:30", "per ora e nome")
    check(refused(lambda: pl.alarm_cancel("la sveglia"), "quale?") or pl.alarms_find("sveglia")[0]["name"] == "Sveglia", "\"la sveglia\" non ne sceglie una a caso")
    pl.reminder_add("chiamare la mamma", in_minutes=50); pl.reminder_add("prendere la medicina", in_minutes=60)
    check(refused(lambda: pl.reminder_cancel("la"), "mamma", "medicina") and len(pl.s["reminders"]) == 2, "promemoria \"la\": non ne cancella due")
    check(pl.reminder_cancel("quello della medicina")[0]["text"] == "prendere la medicina", "\"quello della medicina\"")
    check(refused(lambda: pl.reminder_add("x", in_minutes=1e12), "in_minutes"), "promemoria tra un milione di anni: rifiutato")

    # il collegamento sembra buono ma l'Echo non risponde
    e.sent.clear(); t = pl.timer_start(60, "uova"); a = pl.s["alarms"][0]; now = time.time() + 61; a["next_at"] = now - 1
    e.answers = False; pl.tick(now); await settle()
    check(t in pl.s["timers"] and a in pl.s["alarms"] and a["next_at"] == now - 1, "l'Echo non risponde: timer e sveglia restano da suonare")
    e.answers = e.connected = True; pl.on_connect(); n = len(e.sent); pl.tick(now); await settle(); pl.tick(now); await settle()
    check(e.sent[n:] == [("FINISHED", t["id"]), ("FINISHED", "alarm-" + a["id"])] and t not in pl.s["timers"], f"al ritorno suonano, una volta sola: {e.sent[n:]}")
    check(a["next_at"] > now, "la sveglia ricorrente passa alla prossima")
    e.connected = False; t = pl.timer_start(60, "tardi"); pl.tick(time.time() + 61 + p.MISSED_GRACE_S)
    check(t not in pl.s["timers"], "dopo mezz'ora senza Echo un timer si salta"); e.connected = True

    # un promemoria che non riesce mai
    r = pl.s["reminders"][0]; e.says = False
    for i in range(p.REMINDER_TRIES):
        check(r in pl.s["reminders"], f"tentativo {i + 1}") if i in (0, p.REMINDER_TRIES - 1) else None
        await pl._deliver_reminder(r)
    check(r not in pl.s["reminders"] and "mamma" in pl.s["notifications"][-1]["text"], f"poi resta come notifica: {pl.s['notifications'][-1]['text']}")

    # sleep della musica
    for vol in (0.0, 0.4, None):
        e.vol, e.playing = vol, True; pl.music_sleep(1, 30); at = pl.sleep["at"]
        pl.tick(at - 10); low = e.vol; pl.tick(at + 1)
        check(e.vol == vol and not e.playing and pl.sleep is None and (not vol or low < vol), f"sleep con volume {vol}: alla fine è di nuovo {e.vol}")
    e.vol, e.playing = 0.4, True; pl.music_sleep(1, 30); at = pl.sleep["at"]; pl.tick(at - 10)
    e2, pl2 = fresh(); e2.vol, e2.playing = e.vol, False
    check(pl2.sleep and pl2.sleep_status(), "bridge riavviato mentre abbassava: lo sleep c'è ancora")
    pl2.tick(at - 5); check(e2.vol == 0.4, f"e il volume torna su: {e2.vol}"); pl2.tick(at + 1); pl2.tick(at + 2); check(pl2.sleep is None and not pl2.s.get("sleep"), "poi finisce")

    # planner.json rovinato
    path = os.path.join(c.STATE_DIR, "planner.json"); names = lambda pl: sorted(a["name"] for a in pl.s["alarms"]); before = names(pl2)
    pl2.save(); pl2.save()
    for broken in ('{"10.0.0.1:26', "", "[]", '{"10.0.0.1:26053": 3}'):
        open(path, "w").write(broken); _, pl3 = fresh()
        check(names(pl3) == before and os.path.exists(path + ".rovinato"), f"planner.json con {broken!r}: sveglie dalla copia"); pl3.save(); pl3.save()
    data = json.load(open(path)); sec = data[Echo.label]; sec["timers"] = [{"id": "x", "name": "", "total": 9999999999, "ends_at": time.time() + 9999999999, "left": 0, "active": True}, 7]
    sec["alarms"].append({"id": "y"}); json.dump(data, open(path, "w")); _, pl3 = fresh()
    check(pl3.s["timers"] == [] and names(pl3) == before, "elementi non validi già salvati: tolti, il resto rimane")
    c.STATE_DIR, keep = "/proc/no", c.STATE_DIR
    try: _, pl4 = fresh(); pl4.timer_start(60); check(True, "disco non scrivibile: il timer parte lo stesso")
    except OSError as x: check(False, f"disco non scrivibile: {x}")
    c.STATE_DIR = keep

    rome = ZoneInfo("Europe/Rome"); eve = dt.datetime(2027, 3, 27, 22, tzinfo=rome).timestamp()
    for zone in ("Europe/Rome", "Europa/Roma", ""):
        c.TIMEZONE = zone
        if zone != "Europe/Rome": p._tz[zone] = p.tz() and rome                   # il fuso del container, qui di prova
        check(dt.datetime.fromtimestamp(p.next_at("07:00", after=eve), rome).hour == 7, f"TIMEZONE={zone!r}: la sveglia messa prima del cambio dell'ora suona alle 7")
    p._tz.clear(); c.TIMEZONE = "Europa/Roma"; check(p.tz() is not None and p.now_local().tzinfo is not None, "fuso inesistente: quello del container, vero")


with tempfile.TemporaryDirectory() as c.STATE_DIR:
    asyncio.run(main())
print("pianificatore: " + ("ok" if not bad else f"{len(bad)} errori"))
sys.exit(1 if bad else 0)
