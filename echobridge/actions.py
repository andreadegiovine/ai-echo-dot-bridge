"""Azioni di casa imparate dall'agente: "accendi la luce in cucina" che per tre volte ha portato allo stesso identico comando di Home
Assistant, dalla quarta lo esegue il bridge chiamando lo stesso tool, e dice "Ok.".

Quali tool ha usato l'agente lo racconta il suo server MCP con POST /api/tools (vedi REQUESTS.md). Nel dubbio non impara: passare
dall'agente è solo più lento, un'azione sbagliata in casa no."""
import json
import logging
import os
import re
import time

from . import config as c, phrases, quick, shortcuts

log = logging.getLogger("bridge")
SAME, KEEP_S, MOST = 3, 60 * 86400, 200
TOOL = "hass_esegui_servizio"
ON_OFF = {"turn_on", "turn_off"}
SERVICES = {"light": ON_OFF, "switch": ON_OFF, "input_boolean": ON_OFF, "humidifier": ON_OFF, "fan": ON_OFF | {"set_percentage", "set_preset_mode"},
            "climate": ON_OFF | {"set_temperature", "set_hvac_mode", "set_preset_mode", "set_fan_mode"}, "scene": {"turn_on"}}
# un interruttore o una scena possono anche aprire un cancello
NEVER = re.compile(r"cancell|garage|gate|port[ae]|porton|door|serratur|lock|allarm|alarm|siren|antifurt|sicurezz|security|valvol|valve|caldaia|boiler|gas", re.I)
VERB = re.compile(r"(?:accendi|spegni|attiva|disattiva|imposta|metti|regola|avvia|accendere|spegnere)(?:mi)?\b")
# il comando giusto cambia da una volta all'altra: dipende da com'è adesso, da quello che si è detto prima o dall'ora
CHANGES = re.compile(r"\b(?:alza|abbassa|aumenta|diminuisci|riduci|piu|meno|ancora|un po|tutt[oiaei]|le luci|luci|anche|altr[aoei]|quell[aoei]|quest[aoei]|stess[aoei]|prima|dopo|poi|e|ma|se"
                     r"|quando|finche|tra|fra|alle|entro|domani|stasera|stanotte|non|tranne|eccetto|solo|inverti)\b")


def learnable(text, used):
    """Il comando da ripetere se la richiesta ha portato a una sola azione riuscita, fra quelle ammesse; altrimenti None."""
    did = [u for u in used if not u.get("read_only")]
    if len(did) != 1 or did[0].get("tool") != TOOL or not did[0].get("ok") or not isinstance(a := did[0].get("args"), dict):
        return None
    if a.get("codice_conferma"):                                  # ha chiesto conferma: la deve chiedere ogni volta
        return None
    domain, service = str(a.get("dominio") or "").strip().lower(), str(a.get("servizio") or "").strip().lower()
    if "." in service and not domain:
        domain, service = service.split(".", 1)
    data = a.get("dati") or {}
    entity = str(a.get("entity_id") or "").strip()
    if not isinstance(data, dict) or {"entity_id", "target"} & data.keys() or "," in entity or not entity.startswith(domain + "."):
        return None                                               # più dispositivi: magari solo quelli accesi in quel momento
    s = quick.command(text) or ""
    if service not in SERVICES.get(domain, ()) or NEVER.search(f"{entity} {s}") or CHANGES.search(s) or not s or not (VERB.match(s) or domain == "scene"):
        return None
    if not str(did[0].get("result") or "").startswith(f"Eseguito {domain}.{service}") or unavailable(did[0]["result"]):
        return None
    return {"dominio": domain, "servizio": service, "entity_id": entity, **({"dati": data} if data else {})}


def unavailable(result):
    return re.search(r"unavailable|non disponibile|non raggiungibile", result, re.I)


class Actions:
    """Echo e frase -> comando, in STATE_DIR/azioni-imparate.json. Per Echo: "accendi la luce" dipende da dove lo dici."""

    def __init__(self):
        self.path = os.path.join(c.STATE_DIR, "azioni-imparate.json")
        self.items = phrases.load(self.path, lambda v: isinstance(v["text"], str) and isinstance(v["args"], dict) and v["times"] + v["last"] > 0)

    @staticmethod
    def key(echo, text):
        return f"{echo.label}|{phrases.key(quick.command(text) or '')}"

    def known(self, echo, text):
        v = self.items.get(self.key(echo, text))
        return v if v and v["times"] >= SAME and v["last"] > time.time() - KEEP_S else None

    def done(self, echo, text, args):
        k, now = self.key(echo, text), int(time.time())
        old = self.items.get(k)
        same = old and json.dumps(old["args"], sort_keys=True) == json.dumps(args, sort_keys=True)
        self.items[k] = {"text": text, "args": args, "times": old["times"] + 1 if same else 1, "last": now}
        if self.items[k]["times"] == SAME:
            log.info("azione imparata: %r è %s.%s %s", text, args["dominio"], args["servizio"], args["entity_id"])
        kept = sorted((x for x in self.items.items() if x[1]["last"] > now - KEEP_S), key=lambda x: x[1]["last"])
        self.items = dict(kept[-MOST:])
        phrases.save(self.path, self.items)

    def forget(self, echo, text):
        if self.items.pop(self.key(echo, text), None):
            log.info("azione dimenticata: %r, ci pensa di nuovo l'agente", text)
            phrases.save(self.path, self.items)


_actions = None


def actions():
    global _actions
    _actions = _actions or Actions()
    return _actions


def find(echo, text):
    v = actions().known(echo, text) if c.LEARN_ACTIONS and c.TOOLS_MCP_URL else None
    if not v:
        return None
    a = v["args"]

    def said(result):
        if not result.startswith(f"Eseguito {a['dominio']}.{a['servizio']}") or unavailable(result):
            raise shortcuts.ToolError(" ".join(result.split())[:200] or "risposta vuota")
        return "Ok."
    return shortcuts.Direct(TOOL, a, said=said, forget=lambda: actions().forget(echo, text))


def after(echo, text, shortcut):
    """Dopo una richiesta: conta l'azione. Se la risposta era una domanda l'agente non aveva finito."""
    if not c.LEARN_ACTIONS or not c.TOOLS_MCP_URL:
        return
    if shortcut:
        if v := actions().known(echo, text):
            actions().done(echo, text, v["args"])
    elif echo.used and not echo.followup:
        args = learnable(text, echo.used)
        if args:
            actions().done(echo, text, args)
        elif any(not u.get("read_only") for u in echo.used):      # la stessa frase ora fa altro
            actions().forget(echo, text)
    if actions().items.get(actions().key(echo, text)):
        echo.just_did = text, time.monotonic()


def regret(echo, text):
    """"No, quella in camera" subito dopo: non era quella, che l'abbia fatta il bridge o l'agente."""
    just, echo.just_did = echo.just_did, None
    if just and time.monotonic() - just[1] < shortcuts.REGRET_S and re.match(r"(?:no|non|sbagliato|annulla)\b", text.strip().lower()):
        actions().forget(echo, just[0])


def report(hub, body):
    """POST /api/tools: il server MCP dell'agente ha appena usato un tool. Vale per l'Echo che aspetta l'agente, se è uno solo."""
    if not isinstance(body.get("tool"), str) or not body["tool"]:
        raise ValueError("serve il nome del tool")
    asking = [e for e in hub.echos if getattr(e, "used", None) is not None and e.run_task is not None and not e.run_task.done()]
    if len(asking) != 1:
        return {"noted": False}
    if len(asking[0].used) < 50:
        asking[0].used.append({k: body.get(k) for k in ("tool", "args", "ok", "read_only", "result")})
    return {"noted": True}
