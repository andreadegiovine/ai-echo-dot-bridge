"""Azioni di casa imparate (echobridge/actions.py): cosa si può imparare, quando, e quando si dimentica."""
import json
import os
import sys
import tempfile
import time
from types import SimpleNamespace as N

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from echobridge import actions as ac, config as c, shortcuts as sc  # noqa: E402

c.STATE_DIR, c.TOOLS_MCP_URL = tempfile.mkdtemp(), "http://127.0.0.1:1/"
bad = []


def check(got, want, what):
    if got != want:
        bad.append(f"{what}: {got!r}, atteso {want!r}")


def use(service, entity, data=None, result=None, **more):
    domain, name = service.split(".")
    args = {"dominio": domain, "servizio": name, "entity_id": entity, **({"dati": data} if data else {}), **more}
    return {"tool": ac.TOOL, "args": args, "ok": True, "read_only": False, "result": result or f"Eseguito {service} su {entity}\nStato attuale:\n- on"}


FIND = {"tool": "hass_cerca_entita", "ok": True, "read_only": True}
ON = use("light.turn_on", "light.cucina")
for text, used, want in (
    ("Accendi la luce in cucina.", [FIND, ON], True), ("spegni il condizionatore", [use("climate.turn_off", "climate.sala")], True),
    ("imposta il condizionatore a 21 gradi", [use("climate.set_temperature", "climate.sala", {"temperature": 21})], True),
    ("metti la luce al 30 per cento", [use("light.turn_on", "light.sala", {"brightness_pct": 30})], True), ("Buonanotte!", [use("scene.turn_on", "scene.notte")], True),
    ("accendi la presa del ferro", [use("switch.turn_on", "switch.presa_ferro")], True),
    ("", [ON], False), ("accendi la luce in cucina", [], False), ("accendi la luce in cucina", [FIND], False), ("accendi la luce in cucina", [ON, ON], False),
    ("accendi la luce in cucina", [ON, {"tool": "email_invia", "ok": True, "read_only": False}], False), ("accendi la luce in cucina", [{**ON, "ok": False}], False),
    ("accendi la luce in cucina", [use("light.turn_on", "light.cucina", result="Confermi: accendo Cucina?")], False),
    ("accendi la luce in cucina", [use("light.turn_on", "light.cucina", result="Eseguito light.turn_on su light.cucina\n- Cucina: unavailable")], False),
    ("accendi la luce in cucina", [use("light.turn_on", "light.cucina", codice_conferma="abc")], False),
    ("accendi la luce in cucina", [use("light.toggle", "light.cucina")], False), ("accendi la luce in cucina", [use("light.turn_on", "light.cucina, light.sala")], False),
    ("accendi la luce in cucina", [use("light.turn_on", "light.cucina", {"entity_id": "light.x"})], False),
    ("accendi la luce in cucina", [use("homeassistant.turn_on", "light.cucina")], False),
    ("ho freddo", [use("climate.set_temperature", "climate.sala", {"temperature": 22})], False), ("alza il condizionatore", [use("climate.set_temperature", "climate.sala", {"temperature": 22})], False),
    ("spegni tutto", [use("light.turn_off", "light.sala")], False), ("spegni le luci in cucina", [use("light.turn_off", "light.cucina")], False),
    ("accendi quella in cucina", [ON], False), ("accendi la luce in cucina tra 10 minuti", [ON], False), ("accendi la luce e la tv", [ON], False),
    ("apri il cancello", [use("switch.turn_on", "switch.rele")], False), ("accendi il relè", [use("switch.turn_on", "switch.cancello")], False),
    ("attiva l'allarme", [use("scene.turn_on", "scene.uscita")], False), ("apri la porta", [use("lock.unlock", "lock.porta")], False),
    ("abbassa la tapparella", [use("cover.close_cover", "cover.sala")], False), ("avvia lo script", [use("script.turn_on", "script.x")], False),
    ("accendi la luce in cucina", [{**ON, "args": None}], False), ("accendi la luce in cucina", [{**ON, "args": {}}], False),
):
    check(bool(ac.learnable(text, used)), want, f"{text} {[u.get('args') or u['tool'] for u in used]}")


class Echo(N):
    def __init__(self, label="cucina"):
        super().__init__(name=label, label=label, used=None, followup=None, just_did=None, run_task=N(done=lambda: False))


def ask(e, text, *used, question=False):
    """Una richiesta: cosa chiama il bridge da solo (None: l'agente, che usa used)."""
    ac.regret(e, text)
    d = ac.find(e, text)
    e.used, e.followup = (None if d else list(used)), ("d", "r", 0) if question else None
    ac.after(e, text, bool(d))
    e.used = None
    return d and d.args


e, ARGS = Echo(), {"dominio": "light", "servizio": "turn_on", "entity_id": "light.cucina"}
check([ask(e, t, FIND, ON) for t in ("Accendi la luce in cucina", "accendi la luce in cucina.", "Accendi la luce in cucina, per favore")], [None] * 3, "tre volte l'agente")
check(ask(e, "accendi la luce in cucina"), ARGS, "dalla quarta il bridge")
check(ask(Echo("camera"), "accendi la luce in cucina"), None, "un altro Echo impara per conto suo")
ac._actions = None
check(ask(e, "accendi la luce in cucina"), ARGS, "resta dopo un riavvio")
ask(e, "No, quella in camera", use("light.turn_on", "light.camera"))
check(ask(e, "accendi la luce in cucina", ON), None, "\"no\" subito dopo: la dimentica")
[ask(e, "accendi la luce in cucina", ON) for _ in range(2)]
check(bool(ac.actions().known(e, "accendi la luce in cucina")), True, "e la reimpara")
d = ac.find(e, "accendi la luce in cucina")
check(d.said("Eseguito light.turn_on su light.cucina\nStato attuale:\n- on"), "Ok.", "dice ok")
for text in ("Confermi: accendo Cucina?", "Entità 'light.cucina' inesistente.", "Eseguito light.turn_on su light.cucina\n- Cucina: unavailable", ""):
    try:
        bad.append(f"doveva essere un errore: {text!r} -> {d.said(text)}")
    except sc.ToolError:
        pass
d.forget()
check(ac.find(e, "accendi la luce in cucina"), None, "se il tool non riesce la dimentica")
[ask(e, "accendi la luce", ON) for _ in range(2)]; ask(e, "accendi la luce", use("light.turn_on", "light.sala")); ask(e, "accendi la luce", ON)
check(ac.actions().known(e, "accendi la luce"), None, "ogni volta una luce diversa: riparte da capo")
[ask(e, "accendi la tv", use("switch.turn_on", "switch.tv"), question=True) for _ in range(4)]
check(ac.actions().known(e, "accendi la tv"), None, "l'agente ha risposto con una domanda: non conta")
[ask(e, "spegni la tv", use("switch.turn_off", "switch.tv")) for _ in range(3)]
c.LEARN_ACTIONS = False
check(ask(e, "spegni la tv"), None, "LEARN_ACTIONS=0")
c.LEARN_ACTIONS = True
with open(ac.actions().path) as f:
    check(all(k.startswith("cucina|") for k in json.load(f)), True, "il file")

a, b = Echo("a"), Echo("b")
hub = N(echos=[a, b, N(name="wyoming")])
check(ac.report(hub, ON), {"noted": False}, "nessuna richiesta in corso")
a.used = []
check((ac.report(hub, {**ON, "altro": 1}), a.used), ({"noted": True}, [ON]), "va all'Echo che aspetta")
b.used = []
check((ac.report(hub, ON), len(a.used)), ({"noted": False}, 1), "due Echo insieme: non si sa di chi è")
b.run_task = N(done=lambda: True)
check(ac.report(hub, ON), {"noted": True}, "la richiesta dell'altro è finita")
for body in ({}, {"tool": 3}, {"tool": ""}):
    try:
        bad.append(f"doveva rifiutare {body}: {ac.report(hub, body)}")
    except ValueError:
        pass
print("\n".join("FAIL " + x for x in bad) or "ok: azioni di casa")
sys.exit(bool(bad))
