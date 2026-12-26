"""Tutto ciò che ha un orario, per ogni Echo (modalità ESPHome), salvato su disco in STATE_DIR/planner.json:

  timer        conto alla rovescia; l'anello lo mostra, alla fine l'Echo suona (eventi timer, come Home Assistant)
  sveglie      a un orario, anche ricorrenti; suonano con la suoneria dei timer, "Alexa, stop" le ferma
  promemoria   a un orario, anche ricorrenti; l'Echo dice il testo (annuncio). Con "non disturbare" attivo
               aspettano che finisca, come su Alexa
  notifiche    lasciate dai tool: l'anello pulsa giallo finché l'agente non le legge (read_notifications)
  modalità notte  "non disturbare" e volume più basso in una fascia oraria (NIGHT_START, NIGHT_END)
  sleep musica    la musica si abbassa piano e si ferma dopo N minuti

Un ciclo al secondo controlla le scadenze. Se l'Echo è scollegato quando qualcosa scade, viene consegnato appena si
ricollega (entro MISSED_GRACE_S); più tardi viene saltato, con una riga nel log. Un timer o una sveglia si toglie solo quando
l'Echo ha risposto: una connessione caduta senza chiudersi sembra ancora buona per più di un minuto.
"""
import asyncio
import datetime as dt
import json
import logging
import math
import os
import re
import time
import uuid
from zoneinfo import ZoneInfo

from aioesphomeapi import VoiceAssistantTimerEventType as Tm

from . import config as c

log = logging.getLogger("echo-bridge")
MISSED_GRACE_S = 30 * 60
REMINDER_TRIES = 10                              # una al minuto; poi il promemoria diventa una notifica
MAX_TIMER_S = 30 * 86400
MAX_SLEEP_MIN = 24 * 60
DAY_NAMES = {"lun": 0, "mon": 0, "lunedi": 0, "lunedì": 0, "mar": 1, "tue": 1, "martedi": 1, "martedì": 1,
             "mer": 2, "wed": 2, "mercoledi": 2, "mercoledì": 2, "gio": 3, "thu": 3, "giovedi": 3, "giovedì": 3,
             "ven": 4, "fri": 4, "venerdi": 4, "venerdì": 4, "sab": 5, "sat": 5, "sabato": 5,
             "dom": 6, "sun": 6, "domenica": 6}
DAY_GROUPS = {"feriali": [0, 1, 2, 3, 4], "weekdays": [0, 1, 2, 3, 4], "weekend": [5, 6], "fine settimana": [5, 6],
              "tutti": list(range(7)), "ogni giorno": list(range(7)), "daily": list(range(7)), "everyday": list(range(7))}


class NotFound(ValueError):
    """Nessun timer, sveglia o promemoria corrisponde, o più di uno: il messaggio dice quali ci sono."""


# parole che da sole non dicono quale: "il timer della pasta" -> pasta
FILLER = set("""il lo la i gli le un uno una di del dello della dei degli delle da a al allo alla ai alle in nel nella per con su e che mi quello quella quelli quelle
timer sveglia sveglie promemoria chiamato chiamata""".split())


def words(s):
    return {w for w in re.findall(r"\w+", str(s).lower()) if w not in FILLER}


def find(items, ref, text, describe, none, many):
    """L'elemento indicato da ref: id, nome uguale, o le sue parole ("il timer della pasta" trova "pasta"). Senza ref l'unico."""
    listed = lambda xs: ", ".join(f"{describe(x)} (id {x['id']})" for x in xs)
    if not items:
        raise NotFound(none)
    exact = [x for x in items if ref and (x["id"] == ref or text(x).lower() == str(ref).strip().lower())]
    if not exact and not words(ref or ""):                        # "il timer": come senza ref
        ref = None
    if not ref:
        if len(items) == 1:
            return list(items)
        raise NotFound(f"{many}, quale? {listed(items)}")
    want = words(ref)
    out = exact or [x for x in items if want <= words(text(x)) or (words(text(x)) and words(text(x)) <= want)]
    out = out or [x for x in items if str(ref).strip().lower() in text(x).lower()]
    if len(out) > 1:
        raise NotFound(f"{many} per \"{ref}\", quale? {listed(out)}")
    if not out:
        raise NotFound(f"niente che corrisponda a \"{ref}\". Ci sono: {listed(items)}")
    return out


def number(value, what, low, high):
    """Un numero dal tool, controllato prima di salvare: un valore assurdo l'Echo lo rifiuta a ogni collegamento."""
    try:
        n = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{what}: serve un numero, non {value!r}") from None
    if not (math.isfinite(n) and low <= n <= high):
        raise ValueError(f"{what}: da {low:g} a {high:g}, non {value}")
    return n


_tz = {}


def tz():
    """Il fuso di TIMEZONE, o quello del container. Un fuso vero, non la differenza di oggi: al cambio dell'ora una sveglia
    messa la sera prima suonerebbe un'ora dopo."""
    if c.TIMEZONE not in _tz:
        zone = None
        if c.TIMEZONE:
            try:
                zone = ZoneInfo(c.TIMEZONE)
            except Exception:                                     # noqa: BLE001
                log.error("TIMEZONE=%s non esiste (es. Europe/Rome): uso il fuso del container", c.TIMEZONE)
        try:
            if zone is None:
                with open("/etc/localtime", "rb") as f:
                    zone = ZoneInfo.from_file(f)
        except (OSError, ValueError):
            pass
        _tz[c.TIMEZONE] = zone
    return _tz[c.TIMEZONE]


def now_local():
    return dt.datetime.now(tz()) if tz() else dt.datetime.now().astimezone()


def parse_days(days):
    """["lun", "mer"], "feriali", [0, 2], "lun,mer" -> [0, 2]. Vuoto: nessuna ripetizione."""
    if not days:
        return []
    if isinstance(days, str):
        key = days.strip().lower()
        if key in DAY_GROUPS:
            return DAY_GROUPS[key]
        days = [d for d in key.replace(";", ",").split(",") if d.strip()]
    out = set()
    for d in days:
        if isinstance(d, int) or str(d).strip().isdigit():
            out.add(int(d) % 7)
        else:
            k = str(d).strip().lower()
            if k in DAY_GROUPS:
                out.update(DAY_GROUPS[k])
            elif k in DAY_NAMES or k[:3] in DAY_NAMES:
                out.add(DAY_NAMES.get(k, DAY_NAMES.get(k[:3])))
            else:
                raise ValueError(f"giorno sconosciuto: {d}")
    return sorted(out)


def parse_hhmm(s):
    h, _, m = str(s).strip().replace(".", ":").partition(":")
    h, m = int(h), int(m or 0)
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError(f"orario non valido: {s}")
    return h, m


def next_at(hhmm, days=None, date=None, after=None):
    """Prossimo istante (timestamp) per l'orario hhmm: nella data, nei giorni indicati, oppure oggi/domani."""
    h, m = parse_hhmm(hhmm)
    base = now_local() if after is None else dt.datetime.fromtimestamp(after, now_local().tzinfo)
    if date:
        d = dt.date.fromisoformat(date)
        t = dt.datetime(d.year, d.month, d.day, h, m, tzinfo=base.tzinfo)
        return t.timestamp()
    for i in range(0, 8):
        day = base.date() + dt.timedelta(days=i)
        t = dt.datetime(day.year, day.month, day.day, h, m, tzinfo=base.tzinfo)
        if t.timestamp() > base.timestamp() + 0.5 and (not days or day.weekday() in days):
            return t.timestamp()
    raise ValueError("nessun giorno valido")


def parse_at(at=None, time_=None, in_minutes=None, days=None, date=None):
    """Quando: "at" ISO ("2026-11-26T18:00"), "time" ("18:00", con days/date), oppure "in_minutes"."""
    if in_minutes not in (None, ""):
        return time.time() + number(in_minutes, "in_minutes", 0, 366 * 24 * 60) * 60
    if at:
        t = dt.datetime.fromisoformat(str(at))
        if t.tzinfo is None:
            t = t.replace(tzinfo=now_local().tzinfo)
        return t.timestamp()
    if time_:
        return next_at(time_, days, date)
    raise ValueError("serve 'time', 'at' o 'in_minutes'")


def fmt(ts):
    return dt.datetime.fromtimestamp(ts, now_local().tzinfo).strftime("%Y-%m-%d %H:%M")


class Store:
    """planner.json: per ogni Echo (indirizzo) timer, sveglie, promemoria, notifiche, stato della notte."""

    NEEDS = {"timers": {"id", "name", "total", "ends_at", "left", "active"}, "alarms": {"id", "name", "time", "days", "next_at"},
             "reminders": {"id", "text", "at"}, "notifications": {"id", "text", "at"}}

    def __init__(self):
        self.path = os.path.join(c.STATE_DIR, "planner.json")
        self.data = self._load()

    @staticmethod
    def _read(path):
        with open(path) as f:
            data = json.load(f)
        if not isinstance(data, dict) or not all(isinstance(s, dict) for s in data.values()):
            raise ValueError("contenuto non valido")
        return data

    def _load(self):
        """planner.json, o se è rovinato la copia di prima (planner.json.bak): sveglie e promemoria non spariscono in silenzio."""
        bak = self.path + ".bak"
        try:
            return self._read(self.path)
        except FileNotFoundError:
            if not os.path.exists(bak):
                return {}                                         # la prima volta
            log.error("%s non c'è più", self.path)
        except (OSError, ValueError) as e:
            log.error("%s non si legge (%s): lo metto da parte come planner.json.rovinato", self.path, e)
            try:
                os.replace(self.path, self.path + ".rovinato")
            except OSError:
                pass
        try:
            data = self._read(bak)
            log.warning("sveglie, timer e promemoria ripresi dalla copia di riserva: può mancare l'ultima modifica, controllali")
            return data
        except (OSError, ValueError):
            log.error("nemmeno la copia di riserva si legge: sveglie, timer e promemoria sono da rimettere")
            return {}

    def section(self, label):
        s = self.data.setdefault(label, {})
        for k, needs in self.NEEDS.items():
            items = s.get(k) if isinstance(s.get(k), list) else []
            good = [x for x in items if isinstance(x, dict) and needs <= x.keys() and (k != "timers" or self._sane(x))]
            if len(good) < len(items):
                log.warning("%s: %d elementi non validi tolti da %s", label, len(items) - len(good), k)
            s[k] = good
        if not isinstance(s.get("night"), dict):
            s["night"] = {}
        return s

    @staticmethod
    def _sane(t):
        try:
            return 0 <= t["total"] <= MAX_TIMER_S and 0 <= t["left"] <= MAX_TIMER_S and t["ends_at"] <= time.time() + MAX_TIMER_S + 60
        except TypeError:
            return False

    def save(self):
        """Prima il file nuovo sul disco, poi quello di prima diventa la copia: in ogni momento ce n'è uno intero."""
        try:
            os.makedirs(c.STATE_DIR, mode=0o700, exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=1)
                f.flush()
                os.fsync(f.fileno())
            if os.path.exists(self.path):
                os.replace(self.path, self.path + ".bak")
            os.replace(tmp, self.path)
        except OSError as e:
            log.error("sveglie, timer e promemoria NON salvati su disco (%s): al riavvio del bridge si perdono", e)


DAYS = ("lun", "mar", "mer", "gio", "ven", "sab", "dom")


def _id():
    return uuid.uuid4().hex[:8]


class Planner:
    def __init__(self, echo, store: Store):
        self.echo, self.store = echo, store
        self.s = store.section(echo.label)
        sl = self.s.get("sleep")
        self._sleep = sl if isinstance(sl, dict) and {"at", "fade", "volume"} <= sl.keys() else None
        self._faded = self._sleep is not None and self._sleep["volume"] is not None    # riavviato mentre abbassava il volume
        self.night_override = None              # "on" / "off" fino al prossimo cambio di fascia
        self._task = None
        self._busy = {}                         # chiave -> task in corso

    @property
    def name(self):
        return self.echo.name

    def save(self):
        self.store.save()

    def start(self):
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._loop())

    @property
    def sleep(self):
        """{"at": quando si ferma, "fade": secondi, "volume": quello da rimettere, None finché non si abbassa}, o None."""
        return self._sleep

    @sleep.setter
    def sleep(self, value):
        self._sleep = value
        self.s.pop("sleep", None)
        if value:
            self.s["sleep"] = value
        self.save()

    # ------------------------------------------------------------ collegamento

    def on_connect(self):
        """L'Echo si è (ri)collegato: timer di nuovo sull'anello, notifiche sull'anello, notte."""
        now = time.time()
        for t in self.s["timers"]:
            if not t["active"] or t["ends_at"] > now:             # quelli già finiti li fa suonare tick()
                self._timer_event(Tm.VOICE_ASSISTANT_TIMER_STARTED, t, now)
        self._ring_notifications()

    def _send_timer(self, kind, tid, name, total, left, active):
        if self.echo.cli and self.echo.connected:
            self.echo.cli.send_voice_assistant_timer_event(kind, tid, name or "", int(total), int(max(0, left)), active)
            return True
        return False

    # ------------------------------------------------------------ timer

    def _left(self, t, now=None):
        now = now or time.time()
        return max(0.0, t["ends_at"] - now) if t["active"] else t["left"]

    def _timer_event(self, kind, t, now=None):
        return self._send_timer(kind, t["id"], t["name"], t["total"], self._left(t, now), t["active"])

    def timer_describe(self, t):
        return {"id": t["id"], "name": t["name"], "total_seconds": t["total"], "seconds_left": round(self._left(t)),
                "active": t["active"]}

    def timers_find(self, ref):
        return find(self.s["timers"], ref, lambda t: t["name"], lambda t: f"{t['name'] or 'senza nome'}, mancano {round(self._left(t))} s",
                    "nessun timer in corso", "ci sono più timer")

    def timer_start(self, seconds, name=""):
        seconds = int(number(seconds, "seconds", 1, MAX_TIMER_S))
        t = {"id": _id(), "name": name or "", "total": seconds, "ends_at": time.time() + seconds,
             "left": 0.0, "active": True}
        self.s["timers"].append(t)
        self.save()
        self._timer_event(Tm.VOICE_ASSISTANT_TIMER_STARTED, t)
        log.info("%s: timer avviato: %s (%d s)", self.name, name or "senza nome", seconds)
        return t

    def timer_cancel(self, ref=None, all_=False):
        out = list(self.s["timers"]) if all_ else self.timers_find(ref)
        for t in out:
            self.s["timers"].remove(t)
            self._timer_event(Tm.VOICE_ASSISTANT_TIMER_CANCELLED, t)
        if out:
            self.save()
        return out

    def timer_pause(self, ref=None):
        out = []
        for t in self.timers_find(ref):
            if t["active"]:
                t["left"], t["active"] = self._left(t), False
                self._timer_event(Tm.VOICE_ASSISTANT_TIMER_UPDATED, t)
                out.append(t)
        self.save()
        return out

    def timer_resume(self, ref=None):
        out = []
        for t in self.timers_find(ref):
            if not t["active"]:
                t["ends_at"], t["active"] = time.time() + t["left"], True
                self._timer_event(Tm.VOICE_ASSISTANT_TIMER_UPDATED, t)
                out.append(t)
        self.save()
        return out

    def timer_add(self, ref, seconds):
        out, seconds = [], int(number(seconds, "seconds", -MAX_TIMER_S, MAX_TIMER_S))
        for t in self.timers_find(ref):
            number(self._left(t) + seconds, "durata del timer in secondi", -MAX_TIMER_S, MAX_TIMER_S)
            if t["active"]:
                t["ends_at"] = max(time.time(), t["ends_at"] + seconds)
            else:
                t["left"] = max(0.0, t["left"] + seconds)
            t["total"] = min(MAX_TIMER_S, max(1, t["total"] + seconds))
            self._timer_event(Tm.VOICE_ASSISTANT_TIMER_UPDATED, t)
            out.append(t)
        self.save()
        return out

    def timers_list(self):
        return [self.timer_describe(t) for t in sorted(self.s["timers"], key=self._left)]

    # ------------------------------------------------------------ sveglie

    def alarm_describe(self, a):
        return {"id": a["id"], "name": a["name"], "time": a["time"], "days": a["days"], "date": a.get("date"),
                "next": fmt(a["next_at"])}

    def alarm_add(self, time_, days=None, name="", date=None):
        d = parse_days(days)
        a = {"id": _id(), "name": name or "Sveglia", "time": "%02d:%02d" % parse_hhmm(time_), "days": d, "date": date,
             "next_at": next_at(time_, d, date)}
        if a["next_at"] < time.time():
            raise ValueError("la data è già passata")
        self.s["alarms"].append(a)
        self.save()
        log.info("%s: sveglia \"%s\" alle %s (prossima: %s)", self.name, a["name"], a["time"], fmt(a["next_at"]))
        return a

    def alarms_find(self, ref):
        al, when = self.s["alarms"], re.search(r"\b(\d{1,2})[:.](\d{2})\b", str(ref or ""))
        if when and (at := [a for a in al if a["time"] == "%02d:%02d" % (int(when[1]), int(when[2]))]):
            al, ref = at, ref.replace(when[0], "").strip() if len(at) > 1 else None
        return find(al, ref, lambda a: a["name"],
                    lambda a: f"{a['name']} alle {a['time']}{' ' + ','.join(DAYS[d] for d in a['days']) if a['days'] else ''}",
                    "nessuna sveglia", "ci sono più sveglie")

    def alarm_cancel(self, ref=None, all_=False):
        out = list(self.s["alarms"]) if all_ else self.alarms_find(ref)
        for a in out:
            self.s["alarms"].remove(a)
        if out:
            self.save()
        return out

    def alarms_list(self):
        return [self.alarm_describe(a) for a in sorted(self.s["alarms"], key=lambda a: a["next_at"])]

    def _ring_alarm(self, a):
        """Suoneria dei timer, come Alexa: suona finché non la fermi ("Alexa, stop" o tasto)."""
        return self._send_timer(Tm.VOICE_ASSISTANT_TIMER_FINISHED, "alarm-" + a["id"], a["name"], 0, 0, False)

    # ------------------------------------------------------------ promemoria

    def reminder_describe(self, r):
        return {"id": r["id"], "text": r["text"], "next": fmt(r["at"]), "time": r.get("time"), "days": r.get("days", []),
                "listen": r.get("listen", False)}

    def reminder_add(self, text, at=None, time_=None, in_minutes=None, days=None, date=None, listen=False):
        if not text:
            raise ValueError("serve il testo del promemoria")
        d = parse_days(days)
        when = parse_at(at, time_, in_minutes, d, date)
        if when < time.time() - 1:
            raise ValueError("l'orario è già passato")
        r = {"id": _id(), "text": text, "at": when, "time": "%02d:%02d" % parse_hhmm(time_) if time_ and d else None,
             "days": d if time_ else [], "listen": bool(listen)}
        self.s["reminders"].append(r)
        self.save()
        log.info("%s: promemoria per %s: %s", self.name, fmt(when), text)
        return r

    def reminders_find(self, ref):
        return find(self.s["reminders"], ref, lambda r: r["text"], lambda r: f"\"{r['text']}\" {fmt(r['at'])}",
                    "nessun promemoria", "ci sono più promemoria")

    def reminder_cancel(self, ref=None, all_=False):
        out = list(self.s["reminders"]) if all_ else self.reminders_find(ref)
        for r in out:
            self.s["reminders"].remove(r)
        if out:
            self.save()
        return out

    def reminders_list(self):
        return [self.reminder_describe(r) for r in sorted(self.s["reminders"], key=lambda r: r["at"])]

    async def _deliver_reminder(self, r):
        try:
            ok = await self.echo.announce(f"Promemoria: {r['text']}", listen=r.get("listen", False))
        except Exception as e:                                    # noqa: BLE001
            log.warning("%s: promemoria non consegnato (%s), riprovo", self.name, e)
            ok = False
        if r not in self.s["reminders"]:                          # cancellato mentre lo diceva
            return
        if not ok:
            r["tries"] = r.get("tries", 0) + 1
            if r["tries"] < REMINDER_TRIES:
                r["retry_at"] = time.time() + 60
                self.save()
                return
            log.error("%s: promemoria non detto dopo %d tentativi, resta come notifica: %s", self.name, r["tries"], r["text"])
            self.notify(f"Promemoria delle {fmt(r['at'])[11:]}: {r['text']}", "promemoria non detto")
            self._reschedule_reminder(r)
            return
        log.info("%s: promemoria detto: %s", self.name, r["text"])
        self._reschedule_reminder(r)

    def _reschedule_reminder(self, r):
        r.pop("retry_at", None)
        r.pop("tries", None)
        if r.get("time") and r.get("days"):
            r["at"] = next_at(r["time"], r["days"])
        elif r in self.s["reminders"]:
            self.s["reminders"].remove(r)
        self.save()

    # ------------------------------------------------------------ notifiche (anello giallo)

    def notify(self, text, source=""):
        n = {"id": _id(), "text": text, "source": source, "at": time.time()}
        self.s["notifications"].append(n)
        self.save()
        log.info("%s: notifica%s: %s", self.name, f" da {source}" if source else "", text)
        self._ring_notifications()
        return n

    def notifications_list(self):
        return [{"id": n["id"], "text": n["text"], "source": n.get("source", ""), "at": fmt(n["at"])}
                for n in self.s["notifications"]]

    def notifications_clear(self, ref=None):
        ns = self.s["notifications"]
        out = list(ns) if not ref else [n for n in ns if n["id"] == ref]
        for n in out:
            ns.remove(n)
        self.save()
        self._ring_notifications()
        return out

    def _ring_notifications(self):
        ring = self.echo.by_id.get("light_ring") if self.echo.connected else None
        if ring is None or not self.echo.cli:
            return
        if self.s["notifications"]:
            effect = next((e for e in getattr(ring, "effects", []) or [] if e.lower() == "pulse"), None)
            args = {"state": True, "rgb": (1.0, 0.65, 0.0), "brightness": 0.8}
            if effect:
                args["effect"] = effect
            self.echo.cli.light_command(ring.key, **args)
        else:
            self.echo.cli.light_command(ring.key, state=False)

    # ------------------------------------------------------------ modalità notte

    def night_window(self):
        if not (c.NIGHT_START and c.NIGHT_END):
            return False
        n = now_local()
        cur = n.hour * 60 + n.minute
        a, b = (h * 60 + m for h, m in (parse_hhmm(c.NIGHT_START), parse_hhmm(c.NIGHT_END)))
        return (a <= cur < b) if a < b else (cur >= a or cur < b)

    def night_wanted(self):
        return self.night_override == "on" if self.night_override else self.night_window()

    def night_set(self, mode):
        """mode: on / off (fino al prossimo cambio di fascia) / auto."""
        if mode not in ("on", "off", "auto"):
            raise ValueError("modalità: on, off o auto")
        self.night_override = None if mode == "auto" else mode
        self.s["night"]["window_was"] = self.night_window()
        self._apply_night()
        return self.night_status()

    def night_status(self):
        return {"active": bool(self.s["night"].get("active")), "mode": self.night_override or "auto",
                "window": f"{c.NIGHT_START}-{c.NIGHT_END}" if c.NIGHT_START and c.NIGHT_END else None,
                "dnd": c.NIGHT_DND, "volume": c.NIGHT_VOLUME}

    def _apply_night(self):
        night = self.s["night"]
        want = self.night_wanted()
        if not self.echo.connected or bool(night.get("active")) == want:
            return
        dnd = self.echo.by_id.get("do_not_disturb")
        if want:
            if c.NIGHT_DND and dnd is not None:
                self.echo.cli.switch_command(dnd.key, True)
            if c.NIGHT_VOLUME is not None:
                night["saved_volume"] = self.echo.volume()
                self.echo.set_volume(c.NIGHT_VOLUME / 100)
            log.info("%s: modalità notte attiva", self.name)
        else:
            if c.NIGHT_DND and dnd is not None:
                self.echo.cli.switch_command(dnd.key, False)
            if c.NIGHT_VOLUME is not None and night.get("saved_volume") is not None:
                self.echo.set_volume(night["saved_volume"])
            log.info("%s: modalità notte finita", self.name)
        night["active"] = want
        self.save()

    # ------------------------------------------------------------ sleep della musica

    def music_sleep(self, minutes, fade=30):
        minutes = number(minutes or 0, "minutes", 0, MAX_SLEEP_MIN)
        fade = number(fade or 0, "fade", 0, 3600)
        self._faded = False
        if self.sleep and self.sleep["volume"] is not None and self.echo.connected:
            self.echo.set_volume(self.sleep["volume"])            # si stava già abbassando
        if not minutes:
            self.sleep = None
            log.info("%s: sleep della musica annullato", self.name)
            return None
        self.sleep = {"at": time.time() + minutes * 60, "fade": fade, "volume": None}
        log.info("%s: la musica si ferma alle %s", self.name, fmt(self.sleep["at"]))
        return self.sleep_status()

    def sleep_status(self):
        if not self.sleep:
            return None
        return {"stops_at": fmt(self.sleep["at"]), "seconds_left": round(max(0, self.sleep["at"] - time.time())),
                "fade_seconds": self.sleep["fade"]}

    def _tick_sleep(self, now):
        sl = self.sleep
        if not sl:
            return
        if self._faded:                                           # dopo il riavvio la musica è in pausa: il volume torna su
            self._faded = False
            self.echo.set_volume(sl["volume"])
            log.info("%s: sleep: volume di nuovo a %d dopo il riavvio", self.name, round(sl["volume"] * 100))
            self.sleep = None if now >= sl["at"] else {**sl, "volume": None}
            return
        if self.echo.music.status().get("state") != "playing" and sl["volume"] is None:
            if now >= sl["at"]:
                self.sleep = None                                 # già ferma: niente da fare
            return
        start_fade = sl["at"] - sl["fade"]
        if now < start_fade:
            return
        if sl["volume"] is None:
            sl["volume"] = self.echo.volume()
            if sl["volume"] is None:                              # l'Echo non l'ha ancora detto: si ferma e basta
                if now >= sl["at"]:
                    self.echo.media(command="stop")
                    self.sleep = None
                return
            self.save()
            log.info("%s: sleep: la musica si abbassa", self.name)
        if now < sl["at"] and sl["fade"] > 0:
            self.echo.set_volume(sl["volume"] * max(0.0, (sl["at"] - now) / sl["fade"]))
            return
        self.echo.media(command="stop")
        self.echo.set_volume(sl["volume"])
        log.info("%s: sleep: musica fermata, volume di nuovo a %d", self.name, round(sl["volume"] * 100))
        self.sleep = None

    # ------------------------------------------------------------ ciclo

    def _spawn(self, key, coro):
        if key in self._busy:
            coro.close()
            return
        self._busy[key] = t = asyncio.get_running_loop().create_task(coro)
        t.add_done_callback(lambda _t: self._busy.pop(key, None))

    async def _ring(self, item, items, send, done):
        """Fa suonare un timer finito o una sveglia, e lo toglie con done() solo quando l'Echo ha risposto. Altrimenti resta
        nell'elenco: tick() ci riprova appena l'Echo si ricollega."""
        send()
        if not await self.echo.alive():
            log.warning("%s: \"%s\" non è arrivato all'Echo, riprovo quando si ricollega", self.name, item["name"] or "timer")
        elif item in items:                                       # non cancellato intanto
            done()
            self.save()

    def _timer_done(self, t):
        t["active"] = False
        self.s["timers"].remove(t)
        log.info("%s: timer finito: %s", self.name, t["name"] or f"{t['total']} s")

    def _alarm_done(self, a):
        log.info("%s: sveglia \"%s\" (%s)", self.name, a["name"], a["time"])
        self._alarm_next(a, time.time())

    def _alarm_next(self, a, now):
        if a["days"]:
            a["next_at"] = next_at(a["time"], a["days"], after=max(now, a["next_at"]))
        else:
            self.s["alarms"].remove(a)

    def dnd_on(self):
        dnd = self.echo.by_id.get("do_not_disturb")
        st = self.echo.states.get(dnd.key) if dnd is not None else None
        return bool(getattr(st, "state", False))

    async def _loop(self):
        while True:
            try:
                self.tick()
            except Exception:                                     # noqa: BLE001
                log.exception("%s: errore nel pianificatore", self.name)
            await asyncio.sleep(1)

    def tick(self, now=None):
        now = now or time.time()
        connected = self.echo.connected and self.echo.cli is not None
        changed = False
        # timer
        for t in list(self.s["timers"]):
            if t["active"] and t["ends_at"] <= now:
                if connected:
                    self._spawn("ring-" + t["id"], self._ring(t, self.s["timers"], lambda t=t: self._send_timer(
                        Tm.VOICE_ASSISTANT_TIMER_FINISHED, t["id"], t["name"], t["total"], 0, False), lambda t=t: self._timer_done(t)))
                elif now - t["ends_at"] > MISSED_GRACE_S:
                    self.s["timers"].remove(t)
                    log.warning("%s: timer %s finito mentre l'Echo era scollegato: saltato", self.name, t["name"])
                    changed = True
        # sveglie
        for a in list(self.s["alarms"]):
            if a["next_at"] > now:
                continue
            if connected:
                self._spawn("ring-" + a["id"], self._ring(a, self.s["alarms"], lambda a=a: self._ring_alarm(a), lambda a=a: self._alarm_done(a)))
                continue
            elif now - a["next_at"] <= MISSED_GRACE_S:
                continue                                          # aspetta che l'Echo torni
            else:
                log.warning("%s: sveglia \"%s\" delle %s persa: Echo scollegato", self.name, a["name"], a["time"])
            self._alarm_next(a, now)
            changed = True
        # promemoria
        for r in list(self.s["reminders"]):
            due = r.get("retry_at", r["at"])
            if due > now:
                continue
            if now - r["at"] > MISSED_GRACE_S and not connected:
                log.warning("%s: promemoria perso (Echo scollegato): %s", self.name, r["text"])
                self._reschedule_reminder(r)
                continue
            if not connected:
                continue
            if self.dnd_on():
                continue                                          # come Alexa: dopo "non disturbare"
            self._spawn("rem-" + r["id"], self._deliver_reminder(r))
        # notte e sleep
        if connected:
            night = self.s["night"]
            win = self.night_window()
            if self.night_override and night.get("window_was") is not None and night["window_was"] != win:
                self.night_override = None                        # la fascia è cambiata: torna automatica
            night["window_was"] = win
            self._apply_night()
            self._tick_sleep(now)
        if changed:
            self.save()
