"""Gli Echo collegati e ciò che hanno in comune: tag di arbitraggio, azioni tra Echo, webhook, scelta dell'Echo."""
import asyncio
import collections
import datetime
import logging
import time

import httpx

from . import config as c
from .audio import site

log = logging.getLogger("echo-bridge")
HOOK_RETRY_S = 300                               # per quanto si riprova a consegnare un evento della musica


class Hub:
    def __init__(self):
        self.echos = []
        self.last_echo = None
        self.tags: dict[str, str] = {}              # tag_id -> ultima scansione (come tag.<id> in Home Assistant)
        self._bg = set()
        self._hooks = collections.deque()           # eventi della musica da consegnare, in ordine
        self._hook_task = None
        from .planner import Store
        self.store = Store()
        self.sendspin = None
        if c.SENDSPIN:
            try:
                from .sendspin_music import SendspinHub
                self.sendspin = SendspinHub()
            except ImportError as e:                     # aiosendspin non installato
                log.warning("Sendspin non disponibile (%s): musica dal media player", e)

    def spawn(self, coro):
        """Un task in sottofondo: asyncio da solo ne tiene un riferimento debole, e un errore resterebbe muto."""
        t = asyncio.get_running_loop().create_task(coro)
        self._bg.add(t)

        def ended(t):
            self._bg.discard(t)
            if not t.cancelled() and t.exception():
                log.error("errore in sottofondo: %s", t.exception(), exc_info=t.exception())
        t.add_done_callback(ended)
        return t

    # ------------------------------------------------------------ scelta dell'Echo

    def pick(self, ref=None):
        """Per nome, nome del nodo o indirizzo; senza riferimento: quello che ha una richiesta in corso (chi chiama è di solito
        un tool dell'agente che sta rispondendo), o l'ultimo che ne ha ricevuta una."""
        if ref:
            r = str(ref).lower()
            for e in self.echos:
                if r in {str(e.name).lower(), str(getattr(e, "node", "") or "").lower(), e.label.lower(), e.target.host}:
                    return e
            raise ValueError(f"Echo sconosciuto: {ref}. Disponibili: {', '.join(e.name for e in self.echos)}")
        asking = [e for e in self.echos if e.run_task is not None and not e.run_task.done()]
        if len(asking) == 1:
            return asking[0]
        if self.last_echo is not None:
            return self.last_echo
        if self.echos:
            return self.echos[0]
        raise ValueError("nessun Echo configurato")

    @staticmethod
    def is_all(ref):
        return str(ref or "").strip().lower() in ("all", "tutti", "*")

    def pick_many(self, ref=None, offline=False):
        """Come pick_esphome; con "all" (o "tutti") tutti gli Echo ESPHome collegati. offline: anche quelli scollegati."""
        if self.is_all(ref):
            out = [e for e in self.echos if e.proto == "esphome" and (e.connected or offline)]
            if not out:
                raise ValueError("nessun Echo collegato")
            return out
        return [self.pick_esphome(ref, offline)]

    def pick_esphome(self, ref=None, offline=False):
        e = self.pick(ref)
        if e.proto != "esphome":
            raise ValueError(f"{e.name} è in modalità Wyoming: serve la modalità ESPHome per questa funzione")
        if not e.connected and not offline:
            raise ValueError(f"{e.name} non è collegato")
        return e

    # ------------------------------------------------------------ ciò che Home Assistant risponderebbe

    def ha_state(self, entity_id, attribute):
        if entity_id == "zone.home" and attribute == "latitude" and c.HOME_LATITUDE:
            return c.HOME_LATITUDE
        if entity_id == "zone.home" and attribute == "longitude" and c.HOME_LONGITUDE:
            return c.HOME_LONGITUDE
        if entity_id.startswith("tag.") and not attribute:
            return self.tags.get(entity_id[4:])
        return None

    def tag_scanned(self, tag_id):
        if not tag_id:
            return
        when = datetime.datetime.now(datetime.timezone.utc).isoformat()
        self.tags[tag_id] = when
        log.debug("tag %s scansionato", tag_id)
        for e in self.echos:
            if e.proto == "esphome":
                e.push_state(f"tag.{tag_id}", None, when)

    async def relay_action(self, source, name, data):
        """Un Echo chiede di eseguire l'azione "esphome.<nodo>_<azione>" di un altro (es. arbitration_key)."""
        for e in self.echos:
            node = (getattr(e, "node", None) or "").replace("-", "_")
            if e.proto == "esphome" and node and name.startswith(node + "_"):
                action = name[len(node) + 1:]
                try:
                    ok = await e.execute_action(action, data)
                    log.info("%s -> %s: azione %s %s", source.name, e.name, action, "eseguita" if ok else "sconosciuta")
                except Exception as ex:                           # noqa: BLE001
                    log.warning("%s -> %s: azione %s fallita: %s", source.name, e.name, action, ex)
                return
        log.info("%s: azione esphome.%s per un dispositivo che il bridge non conosce", source.name, name)

    # ------------------------------------------------------------ webhook

    def webhook(self, payload, still_true=None):
        """still_true (eventi della musica): se il server non risponde si riprova, finché l'evento vale ancora. Senza "finished" la
        coda del tool si fermerebbe. Tasti e altri eventi no: arrivati tardi farebbero danni."""
        if not c.EVENT_WEBHOOK:
            return
        if still_true is None:
            self.spawn(self._post(payload))
            return
        self._hooks.append((payload, still_true, time.monotonic()))
        if self._hook_task is None or self._hook_task.done():
            self._hook_task = self.spawn(self._deliver())

    async def _deliver(self):
        while self._hooks:
            payload, still_true, born = self._hooks[0]
            wait = 1
            while not await self._post(payload):
                if time.monotonic() - born > HOOK_RETRY_S:
                    log.error("webhook: evento perso dopo %d s di tentativi: %s \"%s\"", HOOK_RETRY_S, payload["event"], payload["echo"])
                    break
                await asyncio.sleep(wait)
                wait = min(wait * 2, 15)
                if not still_true():
                    log.info("webhook: evento \"%s\" non più attuale, non lo mando", payload["event"])
                    break
            self._hooks.popleft()

    async def _post(self, payload):
        """False: da riprovare."""
        try:
            async with httpx.AsyncClient(timeout=5) as http:
                r = await http.post(c.EVENT_WEBHOOK, json=payload)
        except (httpx.HTTPError, httpx.InvalidURL) as e:
            log.warning("webhook: %s non risponde (%s)", site(c.EVENT_WEBHOOK), str(e) or type(e).__name__)
            return False
        if r.status_code >= 400:
            log.warning("webhook: evento rifiutato da %s (HTTP %d)", site(c.EVENT_WEBHOOK), r.status_code)
        return r.status_code < 500
