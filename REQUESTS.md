# Richieste accettate dal bridge

Tutto quello che il bridge accetta in ingresso: l'API REST, per i tuoi tool MCP, le automazioni e gli script, e gli
strumenti MCP, per l'agente. Le due strade fanno le stesse cose: ogni strumento MCP corrisponde a una richiesta REST.
Per l'installazione e il funzionamento generale vedi il [README](README.md).

- [Regole comuni](#regole-comuni)
- [Stato: `GET /healthz`, `GET /api/echos`](#stato)
- [Annunci: `POST /api/announce`](#annunci)
- [Timer: `/api/timers`](#timer)
- [Sveglie: `/api/alarms`](#sveglie)
- [Promemoria: `/api/reminders`](#promemoria)
- [Notifiche (anello giallo): `/api/notify`](#notifiche)
- [Musica: `/api/music`](#musica)
- [Volume: `/api/volume`](#volume)
- [Modalità notte: `/api/night`](#modalità-notte)
- [Tool usati dall'agente: `POST /api/tools`](#tool-usati)
- [Strumenti MCP: `POST /mcp`](#strumenti-mcp)
- [Audio per l'Echo: `GET /audio/…`](#audio-per-lecho)
- [Eventi che il bridge manda al webhook](#eventi-che-il-bridge-manda-al-webhook)

Le richieste valgono per gli Echo in modalità ESPHome, quella predefinita. In modalità Wyoming il bridge gestisce solo
la voce.

---

## Regole comuni

| | |
|---|---|
| **Indirizzo** | `http://<ip-echo-bridge>:8124` (`HTTP_PORT` in `echo-bridge.env`) |
| **Formato** | JSON in ingresso (`Content-Type: application/json`) e in uscita |
| **Autenticazione** | solo se nel bridge è impostato `API_TOKEN`: `Authorization: Bearer <token>` su `/api/…` e `/mcp`, altrimenti HTTP 401. Senza `API_TOKEN` è tutto aperto a chi è nella rete di casa |
| **Errori** | HTTP 400 con `{"error": "…"}`: campo mancante, valore non valido, Echo sconosciuto o scollegato, timer, sveglia o promemoria che non c'è o che non è chiaro quale sia (il messaggio elenca quelli presenti, con gli `id`). Anche gli strumenti MCP danno lo stesso messaggio all'agente |
| **GET** | le richieste che accettano `GET` leggono gli stessi campi dalla query string, per esempio `GET /api/timers?echo=Echo%20Cucina` |

**Il campo `echo`**, presente in tutte le richieste, sceglie l'Echo:

- nome dell'Echo (quello di `GET /api/echos`), nome del nodo o indirizzo IP;
- **vuoto:** l'Echo che ha una richiesta in corso, o l'ultimo che ne ha ricevuta una. Di solito è giusto, perché un tool viene avviato proprio
  da una richiesta fatta a quell'Echo. Se il tool lavora a lungo e in casa ci sono più Echo, conviene che l'agente gli
  passi il nome (lo trova con `list_echos`) e che il tool lo ricordi;
- **`"all"` (o `"tutti"`):** tutti gli Echo collegati.

Con l'Echo scollegato si può comunque leggere lo stato della musica, elencare e cancellare timer, sveglie e promemoria, e
lasciare o leggere notifiche.

**Forma della risposta:** con un solo Echo `{"echo": "<nome>", …}`; con `"all"`
`{"all": true, "results": [{"echo": "<nome>", …}, …]}`, un elemento per Echo.

**Orari:** sono nel fuso `TIMEZONE` di `echo-bridge.env` (o in quello del container). Timer, sveglie, promemoria e
notifiche vengono salvati su disco (`STATE_DIR/planner.json`) e sopravvivono a un riavvio del bridge. Se qualcosa
scade mentre l'Echo o il bridge sono spenti, viene consegnato appena tornano, entro 30 minuti; dopo viene saltato,
con una riga nel log.

Negli esempi in Python:

```python
import asyncio, httpx

BRIDGE = "http://192.168.1.30:8124"                      # container echo-bridge
TOKEN = ""                                               # API_TOKEN del bridge, se impostato
AUTH = {"Authorization": f"Bearer {TOKEN}"} if TOKEN else {}

async def bridge(path: str, body: dict, timeout: float = 15) -> dict:
    async with httpx.AsyncClient(timeout=timeout) as http:
        r = await http.post(f"{BRIDGE}{path}", json=body, headers=AUTH)
        r.raise_for_status()
        return r.json()
```

---

## Stato

**Descrizione.** Gli Echo configurati, se sono collegati e cosa stanno facendo.

| Endpoint | Risposta |
|---|---|
| `GET /healthz` | `{"ok", "echos": [{"name", "connected"}], "services": {"stt": {"ok", "error"}, "tts": …, "agent": …}}`; `ok` è `true` solo se ogni Echo è collegato e ogni servizio risponde (controllati al massimo ogni 10 s; dell'agente solo se è raggiungibile). HTTP 200 in ogni caso, senza autenticazione |
| `GET /api/echos` | una lista con un elemento per Echo: `name`, `node`, `protocol`, `address`, `connected`, `volume`, `media_state`, `music`, `timers`, `alarms`, `reminders`, `notifications` (quante in attesa), `night` |
| `GET /api/echos?entities=1` | come sopra, più `entities` (tutte le impostazioni e i sensori dell'Echo, con il valore attuale) e `actions` |

---

## Annunci

**Descrizione.** L'Echo dice una frase. Serve per avvisare quando un tool ha finito, per esempio "Il backup è finito".

**Endpoint.** `POST /api/announce`

| Campo | | Significato |
|---|---|---|
| `text` | obbligatorio | la frase da dire |
| `echo` | | quale Echo, o `"all"` |
| `listen` | `false` | `true`: dopo l'annuncio l'Echo ascolta la risposta e la manda all'agente come una normale richiesta, senza "Alexa" |

**Risposta.** `{"echo": "…", "played": true}`. `played: false` se l'Echo non l'ha riprodotto, per esempio con "non
disturbare" attivo.

```python
await bridge("/api/announce", {"text": "Il bucato è pronto, vuoi che te lo ricordi tra mezz'ora?", "listen": True}, timeout=150)
```

**Note sull'interazione**

- La chiamata ritorna quando l'Echo ha finito di parlare, al massimo dopo `ANNOUNCE_TIMEOUT` (120 s): usa un timeout
  più lungo.
- **Più annunci insieme** vanno in coda, uno dopo l'altro. Se l'Echo sta rispondendo, l'annuncio aspetta fino a 20 s.
- Se non è stato detto la risposta ha `"played": false`, e `error` quando il motivo è noto (per esempio la voce spenta).
- La musica si abbassa sotto l'annuncio (Sendspin) oppure va in pausa e poi riprende (media player).
- "Non disturbare" scarta gli annunci, come su Alexa. Per qualcosa da dire più tardi usa un
  [promemoria](#promemoria), che aspetta la fine di "non disturbare"; per qualcosa che può aspettare, una
  [notifica](#notifiche).
- Un tool che lavora a lungo risponde subito all'agente ("ok, ti avviso io") e chiama l'annuncio alla fine,
  in background:

```python
_lavori = set()                                          # tiene vivi i task in background

@mcp.tool()                                              # il tuo server MCP
async def scarica_backup(echo: str = "") -> str:
    async def lavoro():
        ...                                              # il lavoro vero e proprio
        await bridge("/api/announce", {"text": "Il backup è finito.", "echo": echo}, timeout=150)
    t = asyncio.create_task(lavoro()); _lavori.add(t); t.add_done_callback(_lavori.discard)
    return "Backup avviato: ti avviso sull'Echo quando ha finito."
```

---

## Timer

**Descrizione.** Conto alla rovescia sull'Echo, come i timer di Alexa: l'anello mostra il tempo che resta e alla fine
l'Echo suona finché non dici "Alexa, stop" o premi il tasto. Se un tuo tool gestisce dei timer, conviene registrarli
anche qui con la stessa durata, così si sente la suoneria nativa.

**Endpoint.** `POST /api/timers` (`GET /api/timers` = elenco)

| `action` | Altri campi | Effetto |
|---|---|---|
| `start` (default) | `seconds` (obbligatorio), `name` | avvia un timer |
| `cancel` | `name` (nome o id) oppure `all: true` | annulla |
| `pause` / `resume` | `name` | mette in pausa / riprende |
| `add` | `name`, `seconds` (negativo per togliere) | più o meno tempo |
| `list` | | elenco |

**Risposta.** `{"echo": "…", "timers": [{"id", "name", "total_seconds", "seconds_left", "active"}]}`: i timer
avviati, cambiati o annullati, o l'elenco.

```python
await bridge("/api/timers", {"action": "start", "seconds": 600, "name": "pasta"})
```

**Note.** Un timer va da 1 secondo a 30 giorni. `name` può essere detto a parole ("il timer della pasta"). Senza `name`,
`cancel`, `pause`, `resume` e `add` agiscono sull'unico timer in corso; se ce n'è più di uno, o il nome non corrisponde,
errore 400 con l'elenco. Con `"echo": "all"` il
timer parte su ogni Echo.

---

## Sveglie

**Descrizione.** Sveglie a un orario, anche ricorrenti. Suonano con la suoneria dei timer, finché non dici "Alexa,
stop" o premi il tasto. Suonano anche con "non disturbare" attivo, come su Alexa.

**Endpoint.** `POST /api/alarms` (`GET /api/alarms` = elenco)

| `action` | Altri campi | Effetto |
|---|---|---|
| `set` (default) | `time` (obbligatorio, `"07:00"`), `days`, `date`, `name` | imposta una sveglia |
| `cancel` | `name` (nome, orario `"07:00"` o id) oppure `all: true` | cancella |
| `list` | | elenco |

- `days`: per ripeterla. `"feriali"`, `"weekend"`, `"tutti"`, oppure giorni (`"lun,mer,ven"` o
  `["lun", "mer"]`; vanno bene anche i nomi inglesi e i numeri, 0 = lunedì).
- `date`: `"AAAA-MM-GG"` per un giorno preciso.
- Senza `days` né `date`: la prossima volta che è quell'ora, cioè oggi o domani.
- `name`: di default "Sveglia".

**Risposta.** `{"echo": "…", "alarms": [{"id", "name", "time", "days", "date", "next"}]}`. `next` è la prossima
volta che suona (`"2026-11-26 07:00"`).

```python
await bridge("/api/alarms", {"time": "07:00", "days": "feriali", "name": "Lavoro"})
```

**Note.** Una sveglia senza ripetizione viene tolta dopo aver suonato. Un orario non valido o una data già passata
danno errore 400, e così cancellare una sveglia che non c'è, o quando più di una corrisponde ("07:00" feriale e festiva).

---

## Promemoria

**Descrizione.** All'ora stabilita l'Echo dice "Promemoria: <testo>". Possono ripetersi.

**Endpoint.** `POST /api/reminders` (`GET /api/reminders` = elenco)

| `action` | Altri campi | Effetto |
|---|---|---|
| `set` (default) | `text` (obbligatorio) e uno tra `time`, `at`, `in_minutes`; poi `days`, `date`, `listen` | imposta |
| `cancel` | `id`, oppure `text` (parole del testo), oppure `all: true` | cancella; se ne corrisponde più di uno, errore 400 con l'elenco |
| `list` | | elenco |

- `time`: `"18:00"`, con `days` (come le sveglie) per ripeterlo, o `date`.
- `at`: data e ora ISO, `"2026-11-26T18:00"`.
- `in_minutes`: tra quanti minuti.
- `listen`: `true` per far ascoltare all'Echo la risposta dopo il promemoria.

**Risposta.** `{"echo": "…", "reminders": [{"id", "text", "next", "time", "days", "listen"}]}`

```python
await bridge("/api/reminders", {"text": "chiamare Marco", "time": "18:00"})
await bridge("/api/reminders", {"text": "buttare la plastica", "time": "21:00", "days": "mar"})
```

**Note sull'interazione**

- **"Non disturbare":** con "non disturbare" attivo, anche quello della [modalità notte](#modalità-notte), il
  promemoria aspetta che finisca, come su Alexa.
- **Echo impegnato:** se l'Echo non riesce a riprodurlo, per esempio perché sta parlando, il bridge riprova ogni
  minuto. Dopo 10 tentativi lo lascia come [notifica](#notifiche), e nel log c'è un errore.
- Un promemoria senza ripetizione viene tolto dopo essere stato detto.

---

## Notifiche

**Descrizione.** Come le notifiche di Alexa: un tool lascia un messaggio senza interrompere, l'anello dell'Echo pulsa
giallo, e quando chiedi "Alexa, che notifiche ho?" l'agente le legge con lo strumento MCP `read_notifications`, che
spegne anche l'anello. Sono adatte a cose non urgenti: un pacco consegnato, un download finito durante la notte.

**Endpoint.** `POST /api/notify` (`GET /api/notify` = elenco)

| `action` | Altri campi | Effetto |
|---|---|---|
| `add` (default) | `text` (obbligatorio), `source` (chi la manda, per esempio `"backup"`) | lascia una notifica, anello giallo |
| `list` | | elenco, senza segnarle come lette |
| `read` / `clear` | `id` (facoltativo: una sola) | restituisce le notifiche e le segna come lette; spento l'anello se non ne restano |

**Risposta.** `{"echo": "…", "notifications": [{"id", "text", "source", "at"}]}`, più `"cleared": true` con
`read` e `clear`.

```python
await bridge("/api/notify", {"text": "Il pacco è stato consegnato", "source": "corriere", "echo": "all"})
```

**Note sull'interazione**

- **L'anello giallo** usa la luce "Light ring" di hassmic, che esiste se l'Echo ha installato le sue animazioni
  dell'anello (succede al primo avvio). Le luci proprie dell'Echo, come ascolto, risposta e volume, vengono prima, e
  il giallo torna dopo.
- Senza la luce dell'anello le notifiche funzionano lo stesso: restano in attesa finché l'agente non le legge.
  Questo caso è l'unico provato sul simulatore, dove la luce manca.
- Le notifiche restano salvate anche se il bridge si riavvia, e l'anello si riaccende quando l'Echo si ricollega.
- Perché l'agente risponda a "che notifiche ho?", deve avere a disposizione lo strumento MCP `read_notifications`
  del bridge.

---

## Musica

**Descrizione.** Musica sull'Echo da un URL, anche da YouTube. Il bridge decodifica la sorgente con ffmpeg e la manda
al lettore Sendspin dell'Echo: come su Alexa, quando dici "Alexa" o arriva un annuncio la musica si abbassa senza
fermarsi. Senza Sendspin (`SENDSPIN=0`) passa dal media player: il bridge la mette in pausa quando parli e poi la
riprende.

**Endpoint.** `POST /api/music` (`GET /api/music` = stato)

| `action` | Altri campi | Effetto |
|---|---|---|
| `play` (default se c'è `url`) | `url` (obbligatorio), `headers`, `title`, `artist`, `album`, `duration`, `image`, `seek`, `live` | riproduce; sostituisce il brano in corso |
| `pause` / `resume` / `stop` | | pausa, ripresa dal punto in cui era, stop |
| `sleep` | `minutes` (0 annulla), `fade` (secondi, default 30) | si ferma tra N minuti, abbassandosi piano negli ultimi `fade` secondi, poi il volume torna com'era |
| `status` | | stato |

- `url`: l'URL diretto dell'audio (con yt-dlp `info["url"]`, non il link della pagina).
- `headers`: le intestazioni HTTP che la sorgente vuole (con yt-dlp `info["http_headers"]`).
- `seek`: da quale secondo partire.
- `live: true`: radio e dirette, che non si possono riavvolgere.

Per gli Echo con lo schermo, tutti facoltativi. Un valore non valido viene ignorato e la musica parte lo stesso.

- `title`: solo il titolo, senza l'artista.
- `artist`, `album`: testo.
- `duration`: secondi. Senza, o con `live`, non ci sono barra del tempo e spostamento.
- `image`: URL http o https della copertina, o del logo della radio. JPEG, PNG, WebP, AVIF, GIF, BMP o ICO (non SVG), fino
  a 5 MB, solo da indirizzi pubblici di internet. Delle copertine si vede il quadrato centrale; con `live` l'immagine è un
  logo e resta intera, su uno sfondo neutro.

```json
{"url": "https://…", "title": "Canzone", "artist": "Artista", "album": "Disco", "duration": 215, "image": "https://…/cover.jpg"}
```

**Risposta.** `{"echo": "…", "state", "title", "url", "artist", "album", "duration", "image", "position", "live", "backend", "sleep"}`

- `state`: `playing`, `paused` o `idle`. Nel ripiego dal media player anche `interrupted`, cioè in pausa per voce o
  annuncio, e riprende da sola.
- `paused_by`, quando è in pausa: `echo` ("Alexa, stop" o tasto), `tool`, oppure `restart` (si è riavviato
  il bridge, o l'Echo è rimasto scollegato per più di 10 s mentre suonava).
- `reason`, quando è `idle`: `finished`, `error`, `stopped`, oppure `null` se non ha suonato nulla da quando il bridge
  è partito.
- `artist`, `album`, `duration`, `image`: solo se li hai mandati.
- `position`: secondi. Cambia anche quando qualcuno trascina la barra sullo schermo.
- `backend`: `sendspin` o `url`.
- `sleep`: `null`, oppure `{"stops_at", "seconds_left", "fade_seconds"}`.

Esempio per il tuo server MCP: cerca su YouTube, tiene la **coda** e passa i brani al bridge. Il bridge suona un solo
URL alla volta, quindi "avanti" e "indietro" possono esistere solo qui.

```python
import asyncio
from typing import Literal
import yt_dlp

CODE = {}                                                # Echo -> {"brani": [...], "i": brano attuale}

def cerca(ricerca: str, n: int = 15) -> list[dict]:
    with yt_dlp.YoutubeDL({"extract_flat": True, "quiet": True}) as ydl:
        trovati = ydl.extract_info(f"ytsearch{n}:{ricerca}", download=False)["entries"]
    return [{"id": e["id"], "title": e.get("title") or ricerca} for e in trovati]

def audio_url(video: str) -> dict:                       # al momento di suonarlo: gli URL di YouTube scadono
    with yt_dlp.YoutubeDL({"format": "bestaudio/best", "quiet": True, "noplaylist": True}) as ydl:
        info = ydl.extract_info(f"https://www.youtube.com/watch?v={video}", download=False)
    return {"url": info["url"], "headers": info.get("http_headers", {}), "duration": info.get("duration"),
            "artist": info.get("artist") or info.get("uploader"), "album": info.get("album"), "image": info.get("thumbnail")}

async def quale_echo(echo: str) -> str:                  # vuoto: l'Echo da cui stai parlando
    return (await bridge("/api/music", {"action": "status", "echo": echo}))["echo"]

async def suona(echo: str, passo: int = 0) -> str:
    coda = CODE.get(echo)
    if not coda:
        return "Non c'è una coda: usa musica_riproduci."
    i = coda["i"] + passo
    if not 0 <= i < len(coda["brani"]):
        return "La coda è finita." if passo > 0 else "È già il primo brano."
    coda["i"], brano = i, coda["brani"][i]
    audio = await asyncio.to_thread(audio_url, brano["id"])
    await bridge("/api/music", {"action": "play", "title": brano["title"], "echo": echo, **audio})
    return f"In riproduzione: {brano['title']}"

@mcp.tool(description="Cerca e riproduce musica sull'Echo. Usalo per \"riproduci X\", \"metti X\", \"fammi sentire X\": X è "
                      "un artista, un brano, un genere o un gruppo (es. \"zecchino d'oro\"). Non chiedere conferma.")
async def musica_riproduci(ricerca: str, echo: str = "") -> str:
    echo = await quale_echo(echo)
    brani = await asyncio.to_thread(cerca, ricerca)
    if not brani:
        return f"Non ho trovato {ricerca}."
    CODE[echo] = {"brani": brani, "i": 0}
    return await suona(echo)

@mcp.tool(description="Comanda la musica in corso. avanti: brano successivo (\"avanti\", \"prossima\", \"salta\"); indietro: "
                      "precedente (\"indietro\", \"quella di prima\"); pausa; riprendi (\"continua\"); ferma (\"stop\", \"basta\").")
async def musica_comando(comando: Literal["avanti", "indietro", "pausa", "riprendi", "ferma"], echo: str = "") -> str:
    echo = await quale_echo(echo)
    if comando in ("avanti", "indietro"):
        return await suona(echo, 1 if comando == "avanti" else -1)
    azione = {"pausa": "pause", "riprendi": "resume", "ferma": "stop"}[comando]
    await bridge("/api/music", {"action": azione, "echo": echo})
    return "Fatto."

async def evento_bridge(evento: dict):                   # da chiamare nel POST ricevuto su EVENT_WEBHOOK
    if evento.get("type") == "music" and evento.get("event") == "finished":
        await suona(evento["echo"], 1)                   # brano finito: parte il successivo
```

Nel **system prompt** dell'agente bastano poche righe, perché da sola la parola "avanti" è ambigua:

```text
Le richieste arrivano a voce da un Echo, trascritte: possono essere di una sola parola o con piccoli errori.
- "stop", "basta", "avanti", "indietro", "pausa", "riprendi" da soli riguardano la musica: usa musica_comando.
- "riproduci/metti/fammi sentire X": usa subito musica_riproduci con X, senza chiedere conferma.
- Dopo un comando di musica rispondi al massimo con due o tre parole.
- Se arriva: La richiesta è "A" o "B", sono due trascrizioni della stessa frase. Scegli la più probabile, o ricostruisci la
  frase dalle parti giuste di entrambe, ed esegui solo quella, una volta. Non parlare delle trascrizioni. Se restano due azioni
  diverse ugualmente probabili, chiedi quale prima di agire.
```

L'ultima riga serve solo con due motori di riconoscimento (`STT2`, vedi il README).

Se l'agente vede anche lo strumento `media` del bridge, che vuole un URL, per la musica nascondiglielo se il client MCP
lo permette: due strumenti simili lo confondono.

**Note sull'interazione**

| Succede | Con Sendspin (default) | Nel ripiego dal media player |
|---|---|---|
| Dici "Alexa" | la musica si abbassa, l'Echo risponde sopra, poi torna al volume di prima | pausa, risposta, ripresa dal punto in cui era |
| Arriva un annuncio | la musica si abbassa sotto l'annuncio | pausa, annuncio, ripresa |
| L'agente avvia la musica mentre sta ancora rispondendo | parte subito, abbassata finché la risposta non è finita | parte a risposta finita |
| "Alexa, stop" | pausa, non riprende da sola | pausa, non riprende da sola |
| Tasto azione | pausa; premuto di nuovo, riprende | nuova richiesta, come "Alexa" |
| Trascini la barra sullo schermo | riparte da lì; in pausa resta in pausa; fino in fondo, il brano finisce | – |
| Il brano finisce | `idle`, e al webhook l'evento `finished` | uguale |
| La sorgente non si apre (URL scaduto, 403) | `idle`, e al webhook l'evento `error` | uguale |
| La sorgente smette di mandare audio senza chiudere | resta `playing`; dopo 10 s il bridge si ricollega e la musica continua da dov'era | uguale |
| Resta muta anche ricollegandosi | entro 60 s `idle` con `reason: error`, e al webhook l'evento `error` | uguale, dopo 15 s |

- **Dopo "Alexa, stop" il tool non deve mandare altri brani.** Passa al successivo solo con l'evento `finished`, oppure,
  se controlli lo stato, solo con `state: idle` **e** `reason: finished`. Con `paused`, con `idle` per altri motivi o se
  il bridge non risponde, non fare nulla. Il brano in pausa resta in pausa anche se il bridge si riavvia.
- **"Alexa, stop" da solo** (anche "Alexa, basta") lo gestisce l'Echo: non arriva all'agente. "Ferma la musica" sì.
- **`url`** deve cominciare con `http://` o `https://`.
- **Coda e playlist:** le gestisce il tool, come nell'esempio. Quando arriva l'evento `finished` al webhook (`EVENT_WEBHOOK`), oppure
  controllando `GET /api/music` ogni tanto, il tool manda il `play` del brano successivo.
- **URL di YouTube:** scadono dopo qualche ora e valgono solo per l'IP pubblico che li ha ricavati. Il tool e il
  bridge dietro lo stesso router vanno bene. Se il tool esce da un'altra connessione, per esempio una VPN, deve
  scaricare il file e servirlo sulla rete locale.
- **Sullo schermo**, a brano finito titolo e copertina restano 10 secondi, così tra un brano e l'altro non si svuota. Con
  `stop` spariscono subito. "Avanti" e "indietro" sullo schermo non ci sono ancora: la coda è nel tool.
- **Lo strumento MCP `media`** non ha i campi per lo schermo: si mandano solo con `/api/music`.
- **Music Assistant:** il lettore Sendspin dell'Echo accetta un solo server alla volta, il bridge o Music Assistant.
- **Volume:** strumento MCP `set_volume`, oppure i tasti dell'Echo. Lo `sleep` riporta il volume com'era.

---

## Volume

**Descrizione.** Legge o cambia il volume dell'Echo, da 0 a 100.

**Endpoint.** `GET /api/volume` lo legge, `POST /api/volume` lo cambia.

| Campo | Significato |
|---|---|
| `level` | il volume da impostare, 0-100 |
| `step` | in alternativa: di quanto alzarlo, o abbassarlo se negativo |
| `echo` | quale Echo, o `"all"` |

**Risposta.** `{"echo": "…", "volume": 40}`; `null` se l'Echo non l'ha ancora comunicato.

```python
await bridge("/api/volume", {"level": 40})
await bridge("/api/volume", {"step": -10})
```

**Note sull'interazione**

- È lo stesso volume dei tasti dell'Echo, quindi segue anche le modifiche fatte a mano.
- Con [`NIGHT_VOLUME`](#modalità-notte) impostato, la modalità notte lo cambia da sola.

---

## Modalità notte

**Descrizione.** Come la modalità notte di Alexa: in una fascia oraria l'Echo è in "non disturbare" (niente annunci,
i promemoria aspettano; timer e sveglie suonano comunque) e il volume è più basso. La fascia si imposta in
`echo-bridge.env` con `NIGHT_START`, `NIGHT_END`, `NIGHT_DND` e `NIGHT_VOLUME`.

**Endpoint.** `POST /api/night` (`GET /api/night` = stato)

| `action` | Effetto |
|---|---|
| `status` (default) | stato |
| `on` | modalità notte adesso, fino al prossimo cambio di fascia |
| `off` | spenta adesso, fino al prossimo cambio di fascia |
| `auto` | torna a seguire la fascia oraria |

**Risposta.** `{"echo": "…", "active", "mode", "window", "dnd", "volume"}`

```python
await bridge("/api/night", {"action": "off", "echo": "Echo Cucina"})     # stasera niente modalità notte in cucina
```

**Note sull'interazione**

- **Fine della modalità:** "non disturbare" si spegne e il volume torna a quello di prima.
- **Override:** `on` e `off` valgono fino al prossimo cambio di fascia, poi torna automatica. Un riavvio del bridge
  annulla l'override.

---

## Tool usati

**Descrizione.** Il server MCP dell'agente racconta al bridge quali tool ha appena usato, così il bridge impara le azioni di casa ripetute
([README](README.md#risposte-immediate-senza-lagente)). Si manda una richiesta per ogni tool, appena finisce, senza aspettare la risposta e
ignorando gli errori: se il bridge è spento il tool non deve accorgersene.

**Endpoint.** `POST /api/tools`

| Campo | Tipo | |
|---|---|---|
| `tool` | testo | nome del tool, obbligatorio |
| `ok` | sì/no | `false` se è finito con un errore, anche previsto |
| `read_only` | sì/no | `true` se legge soltanto: non impedisce di imparare |
| `args` | oggetto | solo per `hass_esegui_servizio`: `dominio`, `servizio`, `entity_id`, `dati`, `codice_conferma` |
| `result` | testo | solo per `hass_esegui_servizio`: l'inizio della risposta (`Eseguito light.turn_on su …`) |

Degli altri tool **non** vanno mandati argomenti e risultato: basta il nome, perché una richiesta che ha fatto anche altro non si impara.

**Risposta.** `{"noted": true}`, oppure `false` se nessun Echo aspetta l'agente (o più di uno: non si sa di chi è).

```python
await bridge("/api/tools", {"tool": "hass_esegui_servizio", "ok": True, "read_only": False, "result": "Eseguito light.turn_on su light.cucina",
                            "args": {"dominio": "light", "servizio": "turn_on", "entity_id": "light.cucina"}})
```

---

## Strumenti MCP

**Descrizione.** Il bridge è anche un server MCP: l'agente comanda gli Echo con questi strumenti. Si aggiunge ai
server MCP dell'agente con l'indirizzo qui sotto.

**Endpoint.** `POST /mcp` (MCP streamable HTTP), cioè `http://<ip-echo-bridge>:8124/mcp`

Tutti accettano `echo`, con le stesse regole delle richieste REST, compreso `"all"`.

| Strumento | Parametri | Richiesta REST equivalente |
|---|---|---|
| `list_echos` | | `GET /api/echos` |
| `echo_status` | `echo` | `GET /api/echos?entities=1` |
| `announce` | `text`, `listen` | [`POST /api/announce`](#annunci) |
| `set_timer`, `list_timers`, `cancel_timer`, `pause_timer`, `change_timer` | `seconds`, `name`, `all`, `pause` | [`/api/timers`](#timer) |
| `set_alarm`, `list_alarms`, `cancel_alarm` | `time`, `days`, `date`, `name`, `all` | [`/api/alarms`](#sveglie) |
| `set_reminder`, `list_reminders`, `cancel_reminder` | `text`, `time`, `at`, `in_minutes`, `days`, `date`, `listen`, `text_or_id`, `all` | [`/api/reminders`](#promemoria) |
| `notify`, `read_notifications` | `text`, `source`, `clear` | [`/api/notify`](#notifiche) |
| `media` | `url`, `title`, `headers`, `seek`, `live`, oppure `command` (`pause`, `resume`, `stop`, `status`, `mute`, `unmute`, `volume_up`, `volume_down`) | [`/api/music`](#musica) |
| `music_sleep` | `minutes`, `fade` | [`/api/music`](#musica) con `sleep` |
| `set_volume` | `level` (0-100) | [`/api/volume`](#volume) |
| `night_mode` | `mode` (`on`, `off`, `auto`, `status`) | [`/api/night`](#modalità-notte) |
| `set_entity` | `entity`, `value`, `brightness`, `rgb`, `effect` | impostazioni dell'Echo: non disturbare, suoni, luce dell'anello, equalizzatore, aggiornamento (`value: install`)… |
| `run_action` | `action`, `data` | azioni dell'Echo, per esempio `drop_in` con `{"target": "Echo Cucina"}` |

**Note sull'interazione**

- **Echo di default:** senza `echo` gli strumenti agiscono sull'Echo da cui l'utente sta parlando, quindi "metti un
  timer di 10 minuti" va sull'Echo giusto senza che l'agente debba indicarlo.
- **Autenticazione:** con `API_TOKEN` impostato, il client MCP dell'agente deve mandare
  `Authorization: Bearer <token>`.

---

## Audio per l'Echo

**Descrizione.** Uso interno: da qui l'Echo scarica le risposte vocali, gli annunci e, nel ripiego dal media player,
la musica. Gli URL li genera il bridge, quindi un tool non deve chiamarli.

**Endpoint.** `GET /audio/<id>.wav` (voce) e `GET /audio/<id>.mp3` (musica)

**Note.**

- **Raggiungibilità:** l'Echo deve raggiungere il container su questa porta. Con più schede di rete imposta
  `PUBLIC_HOST`.
- **Accesso:** questo percorso non chiede il token, perché l'Echo non saprebbe mandarlo. Gli id sono casuali e
  scadono dopo 10 minuti.

---

## Come si interrompe un tool

"Alexa, stop" (o il tasto, o una nuova "Alexa") mentre l'agente lavora chiude subito la richiesta HTTP verso `LLM_URL`.
Non serve altro: llama.cpp smette di generare e, se sta eseguendo un tool MCP, manda al server MCP
`notifications/cancelled`. Se in mezzo c'è un altro agente, deve fare lo stesso quando il client chiude la connessione.

- Un tool `async` dell'SDK MCP Python viene interrotto al primo `await`. Quindi il lavoro lungo va in
  `await asyncio.to_thread(...)`: il thread finisce da solo, ma le righe dopo, per esempio il `play`, non partono.
- Un tool sincrono, o un lavoro messo in background con `create_task`, non si ferma da solo. Usa l'evento `cancelled`
  del webhook per annullarlo:

```python
async def evento_bridge(evento: dict):                   # nel POST ricevuto su EVENT_WEBHOOK
    if evento.get("type") == "request" and evento.get("event") == "cancelled":
        for t in list(_lavori):                          # i task in background, come negli annunci
            t.cancel()
```

Quello che un tool ha già fatto (una luce accesa, un messaggio mandato) resta fatto.

---

## Eventi che il bridge manda al webhook

Non sono richieste in ingresso, ma completano l'interazione con i tool. Se `EVENT_WEBHOOK` è impostato, il bridge
manda un `POST` JSON a quell'indirizzo per ogni evento. Un tool può riceverli per reagire, per esempio per far partire
il brano successivo.

Gli eventi della musica arrivano in ordine. Se il tuo server non risponde o dà un errore 5xx, il bridge riprova per 5 minuti,
ma solo finché l'evento è ancora vero: un `finished` non parte più se intanto suona un altro brano. Lo stesso evento può
arrivare due volte, se il server lo riceve ma non risponde. Tasti e altri eventi partono una volta sola.

| Evento | Corpo |
|---|---|
| tasto premuto o tenuto 1 s | `{"echo", "type": "event", "entity": "button", "event": "action"}`; gli eventi sono `action`, `action_hold`, `volume_up`, `volume_up_hold`, `volume_down`, `volume_down_hold` |
| wake word | `{"echo", "type": "event", "entity": "wake_word", "event": "detected"}`; gli eventi sono `detected`, `near_miss`, `answered_elsewhere` (ha risposto un altro Echo), `no_speech` |
| esito di un Drop In | `{"echo", "type": "event", "entity": "drop_in_result", "event": "…"}` |
| musica: brano finito | `{"echo", "type": "music", "event": "finished", "title"}` |
| musica: sorgente non riproducibile | `{"echo", "type": "music", "event": "error", "title", "error", "position"}`: `position` sono i secondi a cui era arrivato, da ridare a `play` come `seek` con un URL nuovo per riprendere da lì; manca nelle dirette |
| musica: pausa | `{"echo", "type": "music", "event": "paused", "title", "by"}`; `by` è `echo` ("Alexa, stop", tasto), `tool` o `restart` (Echo scollegato mentre suonava) |
| richiesta interrotta mentre l'agente lavorava ("Alexa, stop", tasto, una nuova "Alexa") | `{"echo", "type": "request", "event": "cancelled", "text"}`; `text` è la richiesta interrotta |
| azioni che l'Echo chiede e il bridge non gestisce | `{"echo", "type": "action", "service", "data"}` |
