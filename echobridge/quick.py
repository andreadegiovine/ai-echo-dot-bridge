"""Risposte immediate: i comandi semplici che il bridge sa eseguire da solo (ora, data, timer, volume, pausa), senza l'agente.

Vale solo se TUTTA la frase è uno di questi comandi: "che ore sono a Tokyo" o "metti un timer e spegni la luce" vanno all'agente,
come tutto quello che non è chiaro ("annulla il timer" con due timer in corso). Timer, volume e musica sono quelli del bridge: i tool
dell'agente li rileggono da qui e li trovano aggiornati."""
import datetime as dt
import logging
import re
import unicodedata

from num2words import num2words

from .planner import NotFound, now_local

log = logging.getLogger("bridge")

SILENT = ""                                                       # fatto, ma senza dire niente: si sente già dalla musica
DAYS = ("lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica")
MONTHS = ("gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio", "agosto", "settembre", "ottobre", "novembre", "dicembre")


def plain(text):
    """Minuscole, senza accenti né punteggiatura: "Più forte!" -> "piu forte", "un'ora" -> "un' ora"."""
    text = unicodedata.normalize("NFD", text.lower().replace("’", "'").replace("%", " per cento "))
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).replace("percento", "per cento")
    return " ".join(re.sub(r"[^\w' ]", " ", text).replace("'", "' ").split())


NUMBERS = {plain(num2words(n, lang="it")): str(n) for n in (0, *range(2, 1000))}          # uno e un sono anche articoli
KIND = r"(?:per favore|per piacere|per cortesia|grazie|scusa|scusami)"
BEFORE = re.compile(rf"(?:(?:{KIND}|ok|okay|senti|allora|ehi|puoi|potresti|riesci a|mi puoi|mi potresti)\s+)+")
AFTER = re.compile(rf"(?:\s+(?:{KIND}|adesso|dai))+$")


def numbers(text):
    """I numeri della frase, in cifre: "timer di dieci minuti" -> ["10"]."""
    return [n for w in plain(text).split() if (n := NUMBERS.get(w, w)).isdigit()]


def command(text):
    """La frase senza cortesie e con i numeri in cifre; None se contiene un numero con la virgola o un orario ("1,5 ore", "7:30")."""
    if re.search(r"\d[.,:]\d", text):
        return None
    s = AFTER.sub("", BEFORE.sub("", plain(text) + " ", 1).strip())
    return " ".join(NUMBERS.get(w, w) for w in s.split()).replace("per 100", "per cento")


# ---------------------------------------------------------------- durate

ONE = r"\d{1,4}|un'|uno|una|un"
LENGTH = re.compile(rf"(?:({ONE}) or[ae])?(?:(?: e)? ?({ONE}) (?:minut[oi]|min))?(?:(?: e)? ?({ONE}) (?:second[oi]|sec))?"
                    r"(?:(?: e)? (mezz[ao]|un quarto|3 quarti|\d{1,2}))?")
ALONE = {"mezz' ora": 1800, "mezzora": 1800, "mezza ora": 1800, "un quarto d' ora": 900, "quarto d' ora": 900, "3 quarti d' ora": 2700}


def seconds(s):
    """"10 minuti", "un'ora e mezza", "1 ora e 20" (già passate da command) in secondi; None se non è una durata."""
    if s in ALONE:
        return ALONE[s]
    m = LENGTH.fullmatch(s)
    if not m or not any(m.groups()[:3]):
        return None
    total = sum((int(n) if n.isdigit() else 1) * unit for n, unit in zip(m.groups(), (3600, 60, 1)) if n)
    if m[4]:                                                      # riguarda l'ultima unità detta
        unit = 0 if m[3] else 60 if m[2] else 3600
        if not unit:
            return None
        total += {"mezz": unit // 2, "un q": unit // 4, "3 qu": unit * 3 // 4}.get(m[4][:4]) or int(m[4]) * unit // 60
    return total or None


def spell(secs):
    """3725 -> "un'ora e 2 minuti"; i secondi solo sotto i 10 minuti."""
    secs = int(round(secs))
    if secs >= 600 and secs % 60:
        secs = (secs + 30) // 60 * 60
    h, m, s = secs // 3600, secs % 3600 // 60, secs % 60
    parts = [one if n == 1 else f"{n} {many}" for n, one, many in ((h, "un'ora", "ore"), (m, "un minuto", "minuti"), (s, "un secondo", "secondi")) if n]
    return " e ".join([", ".join(parts[:-1]), parts[-1]] if len(parts) > 1 else parts) or "meno di un secondo"


# ---------------------------------------------------------------- ora e data

ASK = r"(?:(?:e|ma|quindi) )?(?:(?:mi )?(?:sai|sapresti)(?: dire| dirmi)? |(?:mi )?(?:dici|dire|dirmi|dimmi) )?"
TIME = re.compile(ASK + r"(?:che or[ae] (?:e|sono|si e fatta|abbiamo)|l' ora(?: esatta)?|(?:l' )?orario)")
DAY = r"(?:oggi|domani|dopodomani|ieri)"
DATE = re.compile(ASK + rf"(?:(?:{DAY} )?(?:in )?(?:che|quale|qual) (?:giorno|data)(?: della settimana)? (?:e|sara|era|siamo|abbiamo)(?: {DAY})?"
                        r"|(?:oggi )?quanti ne abbiamo(?: oggi)?|(?:qual e )?(?:(?:la )?data(?: di oggi)?|(?:il )?giorno di oggi))")
MONTH = re.compile(ASK + r"(?:in )?che mese (?:siamo|e)")
YEAR = re.compile(ASK + r"(?:in )?che anno (?:siamo|e)")


def say_time(now):
    if now.hour in (0, 1):
        return ("È mezzanotte" if now.hour == 0 else "È l'una") + (f" e {now.minute}." if now.minute else ".")
    return f"Sono le {now.hour}:{now.minute:02d}."


def say_date(now, day):
    d = now.date() + dt.timedelta({"domani": 1, "dopodomani": 2, "ieri": -1}.get(day, 0))
    return f"{(day or 'oggi').capitalize()} {'era' if day == 'ieri' else 'è'} {DAYS[d.weekday()]} {d.day} {MONTHS[d.month - 1]}."


def clock(s, now=None):
    now = now or now_local()
    if TIME.fullmatch(s):
        return say_time(now)
    if m := DATE.fullmatch(s):
        return say_date(now, next(iter(re.findall(rf"\b{DAY}\b", m[0])), None))
    if MONTH.fullmatch(s):
        return f"Siamo a {MONTHS[now.month - 1]}."
    if YEAR.fullmatch(s):
        return f"Siamo nel {now.year}."
    return None


# ---------------------------------------------------------------- timer

MAKE = (r"(?:(?:metti|imposta|avvia|crea|prepara)(?:mi)?|mettere|impostare|avviare|creare|fai(?: partire)?|fammi|attiva|aggiungi|programma|inizia"
        r"|vorrei|voglio|mi serve|dammi) ")
A_TIMER = rf"(?:{MAKE})?(?:(?:un|il|altro|nuovo|1) )*timer"
# il nome vuole l'articolo ("per la pasta") ed è corto: "per spegnere la luce" è un'azione, "per la pasta in cucina" un altro Echo
WHAT = r"per (?P<art>il|lo|la|i|gli|le|l') (?P<name>(?!\S*\d)\S+(?: (?:al|alla|allo|ai|alle|di|del|della|delle|dei) (?!\S*\d)\S+| (?!\S*\d)\S+)?)"
START = (re.compile(rf"{A_TIMER} (?:(?:di|da|per|a) )?(?P<len>.+?)(?: {WHAT})?"), re.compile(rf"{A_TIMER} {WHAT} (?:di|da) (?P<len>.+)"))
NOT_A_NAME = re.compile(r"\b(?:e|o|poi|che|quando|se|in|su|non|domani|dopodomani|stasera|stanotte|sveglia|\w{2,}(?:are|ere|ire|arla|arlo|erla|erlo))\b")
LEFT = re.compile(r"(?:quanto(?: tempo)? (?:manca|rimane|resta)(?: ancora)?|a che punto (?:e|sono))"
                  r"(?: (?:al|ai|alla|allo|alle|agli|all'|a|il|i|per|la|le)(?: fine del)? (?P<ref>.+))?")
CANCEL = re.compile(r"(?:annulla(?:re)?|cancella(?:re)?|elimina(?:re)?|togli(?:ere)?|ferma(?:re)?|stoppa|interrompi|disattiva|spegni) "
                    r"(?P<all>tutti )?(?:(?P<many>i)|il|quel|questo) timer(?: (?P<ref>.+))?")
OF = re.compile(r"(?:timer )?(?:(?:di|da|del|della|dello|dei|delle|degli|dell'|per|il|lo|la|i|gli|le|l') )*")


def timer_name(t):
    return f"timer {t['name']}" if t["name"] else f"timer di {spell(t['total'])}"


def pick(p, ref):
    """I timer indicati da ref ("della pasta", "da 10 minuti"); tutti se ref è vuoto."""
    ref = OF.sub("", ref or "", 1).strip()
    if ref in ("", "timer"):
        return list(p.s["timers"])
    length = seconds(ref)
    if length:
        return [t for t in p.s["timers"] if t["total"] == length]
    if NOT_A_NAME.search(ref):                                    # "della pasta e metti la radio"
        raise NotFound(f"timer non chiaro: {ref}")
    return p.timers_find(ref)


def left(p, t):
    n = spell(p.timer_describe(t)["seconds_left"])
    verb = "manca" if n.startswith(("un", "meno")) else "mancano"
    return f"{verb} {n}" + ("" if t["active"] else ", ma è in pausa")


def timers(s, p, said=None):
    """said: {parola senza accenti: parola come l'hai detta}, per i nomi: "caffe" -> "caffè"."""
    spoken = lambda x: " ".join((said or {}).get(w, w) for w in (x or "").split())
    for rx in START:
        if m := rx.fullmatch(s):
            length, name = seconds(m["len"]), m["name"] or ""
            name = "" if NOT_A_NAME.search(name) else spoken(name) if name else name
            if length and bool(name) == bool(m["name"]):
                p.timer_start(length, name)
                what = f" per {m['art']}{'' if m['art'].endswith(chr(39)) else ' '}{name}" if name else ""
                return f"Timer{what} di {spell(length)}, da adesso."
    if m := LEFT.fullmatch(s):
        named = "timer" in (m["ref"] or "")
        if not p.s["timers"]:
            return "Non c'è nessun timer in corso." if named and m["ref"] in ("timer", "tutti i timer") else None
        found = sorted(pick(p, spoken(m["ref"])), key=lambda t: p.timer_describe(t)["seconds_left"])
        if len(found) == 1:
            out = left(p, found[0])
            return (f"Al {timer_name(found[0])} {out}." if found[0]["name"] else f"{out[0].upper()}{out[1:]}.")
        return f"Hai {len(found)} timer: " + "; ".join(f"{timer_name(t)}, {left(p, t)}" for t in found) + "." if found else None
    if m := CANCEL.fullmatch("ferma il timer" if s in ("timer stop", "stop timer", "stop al timer") else s):
        if not p.s["timers"]:
            return "Non c'è nessun timer in corso." if not m["ref"] else None
        if (m["all"] or m["many"]) and not m["ref"]:
            n = len(p.timer_cancel(all_=True))
            return "Timer annullato." if n == 1 else f"Ho annullato {n} timer."
        found = pick(p, spoken(m["ref"]))
        if len(found) != 1:                                       # quale? Lo chiede l'agente
            return None
        p.timer_cancel(found[0]["id"])
        return f"{timer_name(found[0]).capitalize() if found[0]['name'] else 'Timer'} annullato."
    return None


# ---------------------------------------------------------------- volume (0-10 come sugli Echo; oltre il 10 è una percentuale)

BIT = r"(?: (?:un po'|un poco|ancora|di piu))*"
SET = re.compile(r"(?:(?:metti|mettere|imposta|impostare|porta|portare|regola|alza|alzare|abbassa|abbassare) )?(?:il )?volume "
                 r"(?:(?:a|al|ad|all') )?(?:livello )?(?P<n>\d{1,3}|uno|massimo|minimo)(?P<pc> per cento)?")
STEP = re.compile(rf"(?:(?P<up>alza|alzare|aumenta|aumentare)|abbassa|abbassare|diminuisci|riduci){BIT} (?:il volume|la musica){BIT}"
                  r"(?: di (?P<n>\d{1,2}|uno))?(?P<pc> per cento)?(?: livell[oi]| punt[oi])?")
MORE = re.compile(rf"(?:metti |fai |parla |alza |abbassa )?(?:un po' )?(?:(?P<up>piu (?:forte|alto)|volume su)|piu (?:piano|basso)|meno forte|volume giu){BIT}")
READ = re.compile(r"(?:a (?:quanto|che livello) (?:e|sta)|com' e|quant' e|quanto e)(?: impostato)? il volume|che volume (?:hai|c' e)|(?:il )?volume")


def volume(s, echo):
    m = SET.fullmatch(s)
    step = None if m else STEP.fullmatch(s) or MORE.fullmatch(s)
    if not m and not step and not READ.fullmatch(s):
        return None
    now = echo.volume()
    if m:
        n = {"massimo": 100, "minimo": 10, "uno": 1}.get(m["n"]) or int(m["n"])
        new = n if m["pc"] or n > 10 else n * 10
        if new > 100:
            return None
    elif now is None:
        return None
    elif step:
        d = step.groupdict()
        n = 1 if d.get("n") in (None, "uno") else int(d["n"])
        n = n if d.get("pc") or n >= 10 else n * 10
        new = max(0, min(100, round(now * 100) + (n if d["up"] else -n)))
    else:
        return f"Il volume è {level(round(now * 100))}."
    echo.set_volume(new / 100)
    return f"Volume {level(new)}."


def level(pc):
    return f"al {pc} per cento" if pc % 10 else f"a {pc // 10}"


# ---------------------------------------------------------------- pausa e ripresa della musica del bridge

SONG = r"(?: (?:la )?(?:musica|canzone|riproduzione|radio))"
PAUSE = re.compile(rf"(?:pausa|metti(?:la)? in pausa|mettere in pausa|sospendi){SONG}?")
RESUME = re.compile(rf"(?:riprendi|continua|fai ripartire|togli la pausa(?: alla musica)?){SONG}?")


def music(s, echo):
    want = "pause" if PAUSE.fullmatch(s) else "resume" if RESUME.fullmatch(s) else None
    # la musica può essere ferma solo perché stai parlando ("interrupted"): per te sta suonando
    if not want or echo.music.status()["state"] not in (("playing", "interrupted") if want == "pause" else ("paused",)):
        return None
    echo.media(command=want)
    return SILENT


def answer(echo, text):
    """Esegue il comando e ritorna cosa dire (SILENT: niente), oppure None se deve pensarci l'agente."""
    try:
        s = command(text)
        if not s:
            return None
        words = {plain(w): w for w in re.findall(r"\w+", text.lower())}
        for try_ in (clock, lambda x: timers(x, echo.planner, words), lambda x: volume(x, echo), lambda x: music(x, echo)):
            said = try_(s)
            if said is not None:
                return said
    except (NotFound, ValueError) as e:                           # quale timer? troppo lungo? Lo spiega l'agente
        log.info("%s: niente risposta immediata: %s", echo.name, e)
    except Exception:                                             # noqa: BLE001 - un difetto qui non deve far perdere la richiesta
        log.exception("%s: risposta immediata non riuscita, chiedo all'agente", echo.name)
    return None


def replies():
    """Le risposte che si ripetono sempre uguali, per la voce che può prepararle prima. L'ora no: cambia ogni minuto."""
    minutes = (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 18, 20, 25, 30, 35, 40, 45, 50, 60, 90, 120)
    return ["Ok.", "Fatto.", "Timer annullato.", "Non c'è nessun timer in corso.", *(f"Volume {level(n)}." for n in range(0, 101, 10)),
            *(f"Timer di {spell(m * 60)}, da adesso." for m in minutes), *(f"Il volume è {level(n)}." for n in range(10, 101, 10))]
