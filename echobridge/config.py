"""Configurazione da variabili d'ambiente (vedi echo-bridge.env)."""
import json
import os
from dataclasses import dataclass


def env(name, default=None, cast=str):
    v = os.environ.get(name)
    return default if v in (None, "") else cast(v)


def flag(name, default):
    return env(name, "1" if default else "0") in ("1", "true", "yes", "on")


@dataclass
class EchoTarget:
    proto: str          # "esphome" | "wyoming"
    host: str
    port: int

    @property
    def label(self):
        return f"{self.host}:{self.port}"


def parse_echos(spec: str, default_proto: str):
    """"192.168.1.50, wyoming://192.168.1.51, esphome://192.168.1.52:26053" -> [EchoTarget]"""
    out = []
    for item in (x.strip() for x in spec.split(",")):
        if not item:
            continue
        proto = default_proto
        if "://" in item:
            proto, item = item.split("://", 1)
        host, _, port = item.partition(":")
        out.append(EchoTarget(proto, host, int(port or (26053 if proto == "esphome" else 16700))))
    return out


PROTO = env("PROTO", "esphome")
ECHOS = parse_echos(env("ECHO_HOSTS", ""), PROTO)

STT_URI = env("STT_URI", "tcp://127.0.0.1:10300")
STT2_URI = env("STT2_URI", "")                       # secondo riconoscimento: se i testi sono diversi vanno tutti e due all'agente
STT2_WAIT_S = env("STT2_WAIT_S", 2.0, float)         # quanto aspettarlo quando il primo ha già finito
# trascrive già alla prima pausa, mentre aspetta SILENCE_MS: solo con un motore che si può interrompere se riprendi a parlare
STT_MODEL = env("STT_MODEL", "")
STT_EARLY = flag("STT_EARLY", STT_MODEL == "cohere" and not STT2_URI)
STT_CONFIDENCE = env("STT_CONFIDENCE", 0.82, float)    # sotto questa sicurezza (0-1, solo STT=cohere) chiede conferma; 0: mai
STT_LANG = env("STT_LANG", "it")
TOOLS_MCP_URL = env("TOOLS_MCP_URL", "")             # server MCP dell'agente: "avanti", "indietro" e le canzoni solite senza passare da lui
TOOLS_MCP_KEY = env("TOOLS_MCP_KEY", "")
LEARN_ACTIONS = flag("LEARN_ACTIONS", True)          # impara anche luci, prese, clima e scene (con TOOLS_MCP_URL, vedi actions.py)
LEARN_PHRASES = flag("LEARN_PHRASES", True)          # impara le frasi dette spesso, per capire quelle dette male (solo STT=cohere)
TTS_URI = env("TTS_URI", "tcp://127.0.0.1:10200")
TTS_VOICE = env("TTS_VOICE", "it_IT-paola-medium")
TTS_SPEED = env("TTS_SPEED", "1.0")                   # la usa il servizio della voce; qui solo per le frasi pronte
TTS_STYLE = env("TTS_STYLE", "")                      # come sopra

LLM_URL = env("LLM_URL", "http://127.0.0.1:8080/v1/chat/completions")
LLM_MODEL = env("LLM_MODEL", "local")
LLM_API_KEY = env("LLM_API_KEY", "")
LLM_STREAM = flag("LLM_STREAM", True)
LLM_TIMEOUT = env("LLM_TIMEOUT", 300.0, float)          # senza ricevere niente dall'agente, non in tutto
LLM_CHAT_HEADER = env("LLM_CHAT_HEADER", "X-OpenWebUI-Chat-Id")   # "<id dell'Echo>-AAAAMMGG"; "off": non lo manda
LLM_EXTRA = json.loads(env("LLM_EXTRA_JSON", "{}"))

VAD_MODE = env("VAD_MODE", 2, int)
VAD_RANGE_DB = env("VAD_RANGE_DB", 8.0, float)      # chi parla più piano di te di così tanti dB non allunga la richiesta
VOICE_ISOLATION = flag("VOICE_ISOLATION", True)      # con TV, musica o altre persone segue la voce di chi ha chiesto
VOICE_MODELS = env("VOICE_MODELS", "/var/lib/echo-bridge/isolamento")
SILENCE_MS = env("SILENCE_MS", 800, int)
SILENCE_DONE_MS = env("SILENCE_DONE_MS", 400, int)    # se hai detto una frase già completa di frasi.txt
SILENCE_MORE_MS = env("SILENCE_MORE_MS", 1500, int)   # se la frase è a metà: "metti un timer di"
NO_SPEECH_S = env("NO_SPEECH_S", 6.0, float)
MAX_REQUEST_S = env("MAX_REQUEST_S", 15.0, float)
KEEPALIVE_S = env("KEEPALIVE_S", 20.0, float)
ERROR_PHRASE = env("ERROR_PHRASE", "Scusa, non riesco a raggiungere l'agente.")

WHISPER_DETECT = flag("WHISPER_DETECT", True)
WHISPER_RATIO = env("WHISPER_RATIO", 0.2, float)
WHISPER_GAIN_DB = env("WHISPER_GAIN_DB", -12.0, float)

# ESPHome
STATE_DIR = env("STATE_DIR", "/var/lib/echo-bridge/state")
HTTP_HOST = env("HTTP_HOST", "0.0.0.0")
HTTP_PORT = env("HTTP_PORT", 8124, int)
PUBLIC_HOST = env("PUBLIC_HOST", "")                 # vuoto: l'indirizzo con cui il container raggiunge l'Echo
API_TOKEN = env("API_TOKEN", "")                     # se impostato, richiesto da /api e /mcp (Authorization: Bearer)
QUICK_REPLIES = flag("QUICK_REPLIES", True)          # ora, data, timer, volume e pausa: risponde il bridge, senza l'agente
FOLLOWUP = flag("FOLLOWUP", True)                    # risposta con una domanda alla fine: l'Echo riascolta senza "Alexa"
FOLLOWUP_WAIT_S = env("FOLLOWUP_WAIT_S", 10.0, float)  # quanto aspetta che tu cominci a rispondere alla domanda
FOLLOWUP_VOICE = flag("FOLLOWUP_VOICE", True)        # alla domanda risponde solo chi ha chiesto o una voce di casa, non la TV
FOLLOWUP_CONTEXT = flag("FOLLOWUP_CONTEXT", True)    # nella domanda di seguito manda anche la domanda/risposta prima
TIMEZONE = env("TIMEZONE", "")                       # es. Europe/Rome; vuoto: quello del container
HOME_LATITUDE = env("HOME_LATITUDE", "")
HOME_LONGITUDE = env("HOME_LONGITUDE", "")
EVENT_WEBHOOK = env("EVENT_WEBHOOK", "")             # URL a cui inoltrare tasti, eventi e azioni dell'Echo (POST JSON)
ANNOUNCE_TIMEOUT = env("ANNOUNCE_TIMEOUT", 120.0, float)
NIGHT_START = env("NIGHT_START", "")                 # modalità notte, es. 23:00 (vuoto: spenta)
NIGHT_END = env("NIGHT_END", "")                     # es. 07:00
NIGHT_DND = flag("NIGHT_DND", True)                  # di notte "non disturbare" (annunci e promemoria aspettano)
WAKE_WORD = env("WAKE_WORD", "")                      # vuota: la stessa parola dell'Echo, nel modello di STT_LANG se c'è
NIGHT_VOLUME = env("NIGHT_VOLUME", None, int)        # volume di notte, 0-100 (vuoto: non cambia)
SENDSPIN = flag("SENDSPIN", True)                    # musica via Sendspin (abbassa per voce, annunci e timer) se l'Echo lo ha
SENDSPIN_SERVER_PORT = env("SENDSPIN_SERVER_PORT", 8927, int)
SENDSPIN_ECHO_PORT = env("SENDSPIN_ECHO_PORT", 28928, int)

SAVE_AUDIO = env("SAVE_AUDIO", 0, int)                # tiene le ultime N richieste come WAV in STATE_DIR/audio (0: nessuna)

LOG_LEVEL = env("LOG_LEVEL", "INFO")
