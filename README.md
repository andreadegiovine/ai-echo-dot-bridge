# ai-echo-dot-bridge

[![CI](https://github.com/andreadegiovine/ai-echo-dot-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/andreadegiovine/ai-echo-dot-bridge/actions/workflows/ci.yml)

**Echo Dot 3 → altoparlante del tuo agente locale, senza cloud e senza Home Assistant.**

L'Echo viene sbloccato con [echo-dot-assist (hassmic)](https://github.com/Gamer92000/echo-dot-assist). Questo
repository contiene il bridge che prende il posto di Home Assistant: parla con l'Echo con lo stesso protocollo
(ESPHome) e lo collega a Parakeet, Piper e al tuo agente (llama.cpp + server MCP), tutto in un container LXC
su Proxmox. Così restano tutte le funzioni native di hassmic (timer, annunci, domande di seguito, sussurro, più Echo
che non rispondono tutti insieme), e il bridge le offre all'agente come strumenti MCP.

| File | Cosa contiene |
|---|---|
| [`REQUESTS.md`](REQUESTS.md) | **tutte le richieste che il bridge accetta** (API REST e strumenti MCP), con payload ed esempi |
| [`echobridge/`](echobridge) | il bridge: [ESPHome](echobridge/esphome_echo.py) (default) e [Wyoming](echobridge/wyoming_echo.py), [voce e agente](echobridge/speech.py), [timer, sveglie, promemoria, notifiche, notte](echobridge/planner.py), [musica](echobridge/sendspin_music.py), [server HTTP e MCP](echobridge/server.py) |
| [`install.sh`](install.sh) | installazione nel container: librerie, utente e servizi systemd |
| [`echo-bridge.env`](echo-bridge.env) | configurazione di esempio (finisce in `/etc/echo-bridge/`) |
| [`selftest.py`](selftest.py) | autotest di STT, TTS e agente, senza Echo |
| [`tests/`](tests) | test end-to-end contro il simulatore di hassmic; li esegue la [CI](.github/workflows/ci.yml) |
| [`docs/echo-show-8-crown-sblocco.md`](docs/echo-show-8-crown-sblocco.md) | sbloccare un Echo Show 8 1ª gen (crown) con firmware 2026, metodo hardware TP30 |

> La parte B di questa guida (sblocco) è scritta per l'Echo Dot 3 del 2018 (`donut`). Per un **Echo Show 8 1ª gen**
> (C7H6N3, `crown`) con firmware recente del 2026, dove lo sblocco via cavo è ormai chiuso, vedi
> [docs/echo-show-8-crown-sblocco.md](docs/echo-show-8-crown-sblocco.md) (metodo hardware TP30). La parte del bridge
> non cambia: lo Show si collega come gli altri Echo.

## Come funziona

```
 Echo Dot 3 sbloccato (hassmic, ESPHome)                  LXC "echo-bridge" su Proxmox
 ┌──────────────────────────────────────────┐  ESPHome   ┌────────────────────────────────────────┐
 │ wake word "Alexa" (motore Amazon, locale)│  cifrato   │ echobridge (fa la parte di Home Ass.)  │
 │ microfoni + cancellazione eco Amazon     │  :26053    │  ├─ VAD (fine frase)                   │
 │ tasti, mute hardware, anello LED         │◀──────────▶│  ├─ Parakeet v3 :10300 (STT, it)       │
 │ timer, annunci, sussurro (modello Amazon)│            │  ├─ agente (API OpenAI) ───────────────┼──▶ llama.cpp
 │ arbitraggio tra più Echo, Drop In        │  HTTP      │  ├─ Piper :10200 (TTS, it)             │
 │ firewall: solo rete locale, mai Amazon   │──────────▶ │  └─ :8124 audio delle risposte, MCP ◀──┼─── agente (strumenti)
 └──────────────────────────────────────────┘  :8124     └────────────────────────────────────────┘
```

- **Sull'Echo** restano solo le parti che Amazon fa bene: wake word "Alexa", cancellazione dell'eco, tasti e LED.
  Il client Alexa è spento e un firewall impedisce qualsiasi contatto con Amazon.
- **Il container** fa quello che farebbe Home Assistant: capisce quando hai finito di parlare, trascrive, chiede
  all'agente e gli fa leggere la risposta. Le frasi vengono lette man mano che l'agente le scrive. In più tiene i timer,
  fa gli annunci, imposta la cifratura e l'ora e passa le chiavi tra più Echo.
- **L'agente** può comandare gli Echo con gli strumenti MCP del bridge: timer, annunci, volume, impostazioni, Drop In.
- **Nessun passthrough hardware:** l'Echo è in Wi-Fi e il container ci parla via rete. Basta un container non
  privilegiato.

Il bridge è provato end-to-end contro il simulatore di hassmic (`build/hassmic-host` del progetto upstream),
con STT, TTS e agente finti. La [CI](https://github.com/andreadegiovine/ai-echo-dot-bridge/actions/workflows/ci.yml)
ripete i test a ogni push. In modalità ESPHome coprono: cifratura impostata dal bridge e riusata dopo un riavvio, ora
data all'Echo, wake word, fine frase, risposta in streaming, domanda di seguito senza "Alexa", sussurro dal sensore
nativo dell'Echo, timer (avvio, pausa, annullo, suoneria, anche via REST), annunci, volume, "non disturbare", tasti
come eventi e webhook, sveglie (anche ricorrenti), promemoria (anche con "non disturbare"), salvataggio su disco e consegna dopo un
riavvio, notifiche, annunci e timer a tutti gli Echo, timer per spegnere la musica, modalità notte, due Echo che
entrano nella stessa rete di arbitraggio, agente lento oltre i 30 s, musica da una
sorgente Opus come quelle di YouTube via Sendspin (abbinamento automatico e salvato, musica abbassata e mai interrotta
durante "Alexa" e gli annunci, "Alexa, stop", tasto azione, fine del brano, errore; con lo schermo anche titolo, copertina,
barra del tempo, spostamento e volume dal touch) e nel ripiego dal media player
(pausa e ripresa), attraverso gli strumenti MCP e l'API REST. In modalità Wyoming: voce, sussurro stimato, agente lento. Su un Echo vero, uno
Show 8 di 1ª generazione, sono provate le richieste vocali e le risposte: il resto solo sul simulatore.

---

## 0. Prima di comprare il saldatore: leggi qui

1. **Modello.** Sotto l'Echo, sull'etichetta, deve esserci **D9N29T** (Echo Dot 3, 2018). Il **C78MP8** (2019–2020) e
   il **36EBT3** (quello con l'orologio) **non sono supportati**.
2. **Rischio di brick reale.** Su alcuni Echo aggiornati di recente lo sblocco termina senza errori, ma il dispositivo
   resta bloccato con l'anello verde e per ora non si può recuperare (issue #112). Controlla lo stato della issue su
   <https://github.com/Gamer92000/echo-dot-assist/issues/112>. Finché è aperta, usa un Echo che puoi permetterti di perdere.
3. **Non collegare più l'Echo ad Amazon**, nemmeno "per provare". Un aggiornamento automatico può chiudere la falla
   usata per lo sblocco. Se è ancora configurato nella tua app Alexa, **non** rimuoverlo mentre è online.
4. Il progetto si definisce *"vibecoded, unaudited, your risk"* (scritto con un'AI, non verificato, a tuo rischio).

## Cosa ti serve

| Cosa | Note |
|---|---|
| Echo Dot 3 D9N29T + il suo alimentatore | |
| Cavo USB **con spina USB-A** da sacrificare | Con USB-C serve una resistenza da 5,1 kΩ sul filo CC |
| Saldatore a punta fine, stagno, nastro isolante | In alternativa i supporti a pogo-pin stampabili in 3D ([link nella guida del modello](https://github.com/Gamer92000/echo-dot-assist/blob/main/devices/donut/README.md#usb-access)) |
| Attrezzi per aprire la scocca (plettri, Torx) | Guide di apertura nella discussione XDA |
| **PC con Linux installato direttamente** | Non una VM e non WSL. Va bene anche Ubuntu da chiavetta live, ma tieni il repository su un disco vero |
| Proxmox con spazio per un container da 4 core / 4 GB RAM / 16 GB disco | |
| llama.cpp (`llama-server`) raggiungibile dalla rete | |

---

## Parte A — Il container su Proxmox

### A1. Crea il container con il community script

Nella **shell del nodo Proxmox** (Datacenter → nodo → Shell):

```bash
var_hostname=echo-bridge var_cpu=4 var_ram=4096 var_disk=16 var_version=13 \
bash -c "$(curl -fsSL https://raw.githubusercontent.com/community-scripts/ProxmoxVE/main/ct/debian.sh)"
```

- Lo script crea un container Debian 13 **non privilegiato**. Le variabili `var_*` cambiano i valori predefiniti
  (1 core e 512 MB sono troppo pochi per il riconoscimento vocale).
- Se il menu chiede "Default" o "Advanced", scegli **Advanced** e controlla CPU 4, RAM 4096, disco 16 e hostname
  `echo-bridge`. Dagli un **IP statico** o una riserva DHCP.
- Risorse indicative: Parakeet (il riconoscimento vocale) occupa circa 650 MB di disco e 1,3 GB di RAM, e impiega
  circa 0,3 s per frase su 4 core. Piper è leggerissimo.

### A2. Scarica il bridge nel container

Entra nel container (`pct enter <CTID>`, dove `<CTID>` è il numero del container, per esempio 120) e clona il
repository:

```bash
apt-get update && apt-get install -y git
git clone https://github.com/andreadegiovine/ai-echo-dot-bridge.git /root/ai-echo-dot-bridge
cd /root/ai-echo-dot-bridge
```

**Aggiornare in seguito:** `cd /root/ai-echo-dot-bridge && git pull && bash install.sh`. La configurazione in
`/etc/echo-bridge/echo-bridge.env` non viene sovrascritta: le opzioni nuove vanno aggiunte a mano. I servizi già
attivi vengono riavviati da soli.

### A3. Installa STT, TTS e bridge

```bash
bash install.sh
# Opzioni: STT=turbo bash install.sh                       (riconoscimento più preciso ma più lento, vedi "Se capisce male"; consigliato: STT=cohere)
#          VOICE=serena bash install.sh                    (voce più naturale, vedi sotto)
```

Lo script:

- installa Python, crea l'utente `echobridge` e il venv in `/opt/echo-bridge` con le librerie sotto;
- crea tre servizi systemd: `wyoming-whisper`, `wyoming-piper` ed `echo-bridge` (più `wyoming-whisper2` con `STT2`);
- se uno dei servizi cade, o resta bloccato per più di un minuto, systemd lo riavvia da solo; con la CPU piena il bridge passa prima
  di STT e TTS, così la musica non si interrompe;
- al primo avvio scarica il modello Parakeet da GitHub (circa 500 MB) e la voce Piper da Hugging Face, quindi il container deve uscire su internet.

| Libreria | A cosa serve |
|---|---|
| `wyoming` 1.11.0 | protocollo per parlare con Whisper e Piper (e con l'Echo in modalità Wyoming) |
| `wyoming-faster-whisper` 3.9.1 | server STT: fa girare Parakeet (predefinito) o Whisper |
| `transcribe-cpp` 0.6.0 | solo con `STT=qwen`: motore di Qwen3-ASR |
| `sherpa-onnx` 1.13.8 | motore di Parakeet v3; riconosce chi parla |
| `voxlock` 1.4.0 | toglie le altre voci mentre parli |
| `wyoming-piper` 2.5.4 | server TTS (Piper) |
| `num2words` 0.5.14 | numeri in parole per le altre voci |
| `qemu-user` (pacchetto Debian) | solo con `VOICE=giulia`: esegue il suo motore, che è per ARM |
| `pysilero-vad` 3.4.1 | rileva quando hai smesso di parlare |
| `httpx` 0.28.1 | chiamate in streaming all'agente |
| `numpy` 2.5.5 | riconoscimento del sussurro e attenuazione dell'audio |
| `ffmpeg` (pacchetto Debian) | decodifica la musica (YouTube e altre sorgenti) |
| `aioesphomeapi` 46.25.0 | protocollo ESPHome: la libreria di Home Assistant, la stessa versione dei test di hassmic |
| `aiosendspin[server]` 10.2.1 | server di musica Sendspin (la libreria di Music Assistant) |
| `mcp` 2.3.0, `uvicorn`, `starlette` | server HTTP del bridge: audio per l'Echo e strumenti MCP per l'agente |

**Voci.** `VOICE=<nome> bash install.sh` cambia voce e la ricorda per gli aggiornamenti; `VOICE_SPEED=1.1` la velocizza.

| `VOICE` | Motore | Sintesi per frase, 4 core | Modello su disco |
|---|---|---|---|
| `it_IT-paola-medium` (predefinita) | Piper | circa 0,2 s | 79 MB |
| `serena` (consigliata) | Piper | 0,1–0,9 s | 109 MB |
| `ginevra` (la più naturale) | ZONOS3-Mini | 0,8–1,1 s | 1,1 GB |
| `giulia` (quella dell'Alexa originale) | Ivona, di Amazon | circa 0,1 s | 216 MB |
| `dii` | Piper | circa 0,2 s | 79 MB |
| `kokoro-sara` | Kokoro | 1–3 s | 384 MB |
| `supertonic-f1` … `supertonic-f5` | Supertonic 3 | 1–2 s | 139 MB |

Sono femminili e italiane. Tutte tranne Paola usano
[`echobridge/tts_server.py`](echobridge/tts_server.py), che prima della sintesi scrive in parole numeri, ore e simboli.
`serena` è di Marco Baccarani ([Hugging Face](https://huggingface.co/committa/it_IT-serena-high), CC BY 4.0), addestrata su
audio sintetico di Qwen3-TTS.

**Ginevra** è una voce di [ZONOS3-Mini](https://github.com/Zyphra/ZONOS3-Mini) di Zyphra (pesi Apache 2.0, motore MIT), qui più giovane,
calma e colloquiale dell'originale. Gira tutta sul processore:

- **Serve** un processore con AVX2 e circa 1,9 GB di RAM in più: con `STT=cohere` dai al container **6 GB** (su Proxmox
  `pct set <CTID> --memory 6144`).
- **Velocità.** Genera poco più in fretta di come parla (0,7 s di calcolo per ogni secondo di voce, su 4 core), quindi l'audio esce mentre
  viene generato. Alla fine `install.sh` scrive i valori del tuo processore; se è più lento della voce, le frasi lunghe partono più tardi ma senza interrompersi.
- **Frasi ripetute.** Quelle brevi ("Fatto.", "Ho acceso la luce del salotto.") dalla seconda volta partono subito: il loro audio resta in
  `/var/lib/echo-bridge/voci/ginevra-frasi`, al massimo 300 frasi. Si può cancellare quando si vuole.
  Le risposte fisse ("Ok.", "Volume a 5.", "Timer di 10 minuti, da adesso.") le prepara da sola nei primi minuti dopo l'installazione, quando
  nessuno parla: partono subito già dalla prima volta.
- **Riserva.** Se il motore non risponde, la frase la dice Serena. Nel log: `journalctl -u wyoming-piper | grep ginevra`.
- **Stile.** `TTS_STYLE` in `echo-bridge.env` ha gli stessi cursori di [Zonos Voice Studio](https://zyphra.com/zonos3-mini/localplayground),
  per esempio `TTS_STYLE="age=-1 intonation=1 chatty=1.5 calm=1.5"`. Poi `systemctl restart wyoming-piper echo-bridge`.
- **Motore.** Lo compila [`zonos3.yml`](.github/workflows/zonos3.yml) dai sorgenti di Zyphra e lo pubblica nelle release di questo repository.

**Giulia** è la voce italiana che Amazon prevede per gli Echo Show (Ivona, versione del 2018), con il motore che l'Echo Show 8 ha nel firmware:

- **Dove gira.** Nel container, non sull'Echo: `qemu-arm` esegue il motore, che è per ARM, e
  [`giulia/giulia.c`](giulia/giulia.c) fa le veci di Android. Occupa circa 210 MB di RAM e impiega 5–10 secondi a partire, poi resta pronta.
- **File di Amazon.** Non sono in questo repository e non vanno ridistribuiti. Al primo avvio il container li scarica dai server di
  Amazon: la voce (195 MB) e la prima parte del firmware (323 MB), da cui tiene 8 file. Restano in `/var/lib/echo-bridge/voci/giulia`.
- **Riserva.** Se il motore non parte o si ferma, le frasi le dice Serena, e il log ne dice il motivo:
  `journalctl -u wyoming-piper | grep giulia`.
- **Programma.** `giulia.c` lo compila [`giulia.yml`](.github/workflows/giulia.yml), che lo pubblica nelle release di questo repository.

### A4. Collega l'agente

Nel container di llama.cpp, `llama-server` deve ascoltare sulla rete (`--host 0.0.0.0 --port 8080`). Dal container
echo-bridge:

```bash
curl http://<ip-llama>:8080/v1/models
```

Poi modifica la configurazione:

```bash
nano /etc/echo-bridge/echo-bridge.env
```

- `LLM_URL`: punta all'endpoint OpenAI-compatibile.
  - **llama.cpp diretto**: `http://<ip-llama>:8080/v1/chat/completions`. Il modello risponde, ma **senza strumenti**.
  - **Il tuo agente con gli strumenti** (Home Assistant e il resto): metti qui il suo endpoint se espone
    `/v1/chat/completions` in streaming SSE. Se ha un'API diversa, basta riscrivere la funzione `ask_agent()` in
    [`echobridge/speech.py`](echobridge/speech.py): deve restituire il testo a pezzi. Tutto il resto non cambia.
- `LLM_EXTRA_JSON`: per i modelli "thinking" (Qwen3 e simili) conviene disattivare il ragionamento, altrimenti
  l'Echo resta in silenzio a lungo. Il bridge comunque scarta `<think>…</think>` e `reasoning_content`.
- Prompt di sistema, contesto e strumenti li gestisce llama.cpp: il bridge manda solo la domanda trascritta, come
  unico messaggio `user`, e nel campo `user` della richiesta il nome dell'Echo che ha chiesto. Dalla risposta toglie
  comunque `<think>`, `*`, `#`, URL ed emoji, perché viene letta ad alta voce.
- **Conversazione:** ogni richiesta porta l'header `X-OpenWebUI-Chat-Id` con `<id dell'Echo>-<data di oggi>`, per
  esempio `echo-show-8-5695c4-20261222`: ogni Echo ha la sua conversazione, nuova ogni giorno. L'id è il nome di rete
  dell'Echo (in Wyoming il suo indirizzo), la data segue `TIMEZONE`. Il nome dell'header si cambia con
  `LLM_CHAT_HEADER`, `off` lo toglie.
- **"Alexa, stop" mentre l'agente lavora** chiude la richiesta: llama.cpp smette di generare e annulla il tool in corso.
  Con `LLM_CHAT_HEADER=X-Conversation-Id` llama.cpp continuerebbe anche a connessione chiusa, quindi il bridge manda
  anche `DELETE /v1/stream`. Cosa deve fare un tool: [REQUESTS.md](REQUESTS.md#come-si-interrompe-un-tool).
- **Unica eccezione, le domande di seguito:** se la risposta si chiude con una domanda (anche seguita da una o
  due frasi brevi, oppure "Dimmi quale…") l'Echo riascolta senza "Alexa" per `FOLLOWUP_WAIT_S` secondi (10), e alla tua
  risposta il bridge unisce la richiesta da cui è partita e la domanda, fino a quando il dialogo finisce. Arriva tutto in un messaggio solo,
  perché molti server passano al modello solo l'ultimo:
  ```
  La mia richiesta: «Riproduci Anastasia.»
  Mi hai chiesto: «Preferisci Anastasia o principessa Anastasia?»
  La mia risposta: «Principessa Anastasia.»
  ```
  "Grazie." da solo non conta come risposta: è quello che il riconoscimento vocale scrive quando sente solo la stanza.
  Con `VOICE_ISOLATION=1` risponde solo la voce di chi ha chiesto, o una di casa che il bridge conosce già: così l'Echo non si mette a
  dialogare con la TV. "Stop" e le risposte sotto il secondo ("sì", "la seconda") passano sempre; se vuole rispondere qualcun altro basta
  "Alexa". Nel log: `non è la voce di chi ha chiesto`. Per far rispondere chiunque: `FOLLOWUP_VOICE=0`.
  Per mandare solo la risposta, per esempio se il server tiene già la conversazione: `FOLLOWUP_CONTEXT=0`. Per non riascoltare affatto: `FOLLOWUP=0`.

#### Risposte immediate, senza l'agente

I comandi più semplici li esegue il bridge da solo, così la risposta parte appena finita la trascrizione:

| Cosa | Esempi |
|---|---|
| ora e data | "che ore sono", "che giorno è domani", "quanti ne abbiamo oggi" |
| timer | "timer di 10 minuti per la pasta", "quanto manca?", "annulla il timer della pasta", "annulla tutti i timer" |
| volume | "volume a 5" (da 0 a 10, oltre è una percentuale), "alza il volume", "più piano", "a quanto è il volume" |
| musica | "pausa", "riprendi" (senza parlare) |
| con `TOOLS_MCP_URL` | "avanti", "indietro", "prossima canzone" (senza parlare); "metti ninna nanna", se la chiedete spesso |

- Vale solo se **tutta** la frase è uno di questi comandi. "Che ore sono a Tokyo", "timer di 10 minuti e spegni la luce" o "annulla
  il timer" quando ce ne sono due vanno all'agente, come sveglie, brani e tutto il resto. Ci va anche la risposta a una sua domanda.
- Timer, volume e musica sono gli stessi che l'agente legge con i suoi strumenti ([REQUESTS.md](REQUESTS.md)): li trova aggiornati.
  Non sa però che hai fatto la domanda, perché non gli arriva.
- L'ora è quella del container, nel fuso di `TIMEZONE`.
- Nel log: `risposta immediata, senza l'agente`. Per mandare tutto all'agente: `QUICK_REPLIES=0`. Solo in modalità ESPHome.

**Avanti, indietro e le canzoni solite.** La coda e la ricerca dei brani sono nei tool dell'agente. Se in `TOOLS_MCP_URL` metti
l'indirizzo del suo server MCP (e in `TOOLS_MCP_KEY` la chiave, se la vuole), il bridge chiama da solo `musica_controlla` e
`musica_riproduci`:

- **"Avanti" e "indietro"** ("vai avanti", "prossima canzone", "cambia canzone", "un'altra canzone") solo se c'è una coda: senza musica, o con
  una radio, vanno all'agente.
- **Senza `TOOLS_MCP_URL`** ci pensa l'agente, ma "vai avanti" da solo non gli dice che c'è della musica e può rispondere che non c'è niente
  da continuare. Se l'Echo sta suonando il bridge gli manda quindi: `Passa alla prossima canzone. (Sta suonando: Volare di Modugno. Se non c'è
  una coda, metti un brano simile.)`.
- **Una canzone** la prima volta la cerca sempre l'agente. Quando la stessa richiesta ha fatto partire lo stesso brano due volte, dalla
  terza ci pensa il bridge. Vale comunque la chiedi: "metti", "riproduci", "musica", "fammi sentire". Se ogni volta parte un brano
  diverso ("metti musica jazz"), o la frase dice altro ("metti quella di prima", "… e spegni la luce"), resta all'agente.
- **Se ha imparato male:** di' "no", "stop" o chiedi un'altra canzone entro 30 secondi, e la dimentica. La dimentica anche se il tool dà
  errore (e la richiesta va subito all'agente) o se trova un brano diverso, e dopo 60 giorni che non la chiedi.
- L'elenco è in `STATE_DIR/canzoni-imparate.json`. Nel log: `canzone imparata`, `musica_riproduci senza l'agente`, `canzone dimenticata`.
- Con altri server MCP i due tool devono avere questi nomi, gli argomenti `richiesta` ed `echo`, e `azione` (`successivo`, `precedente`). La
  risposta deve contenere `Risposta per l'utente:` seguito da cosa dire: senza, vale come un errore e ci pensa l'agente.

**Luci, prese, clima e scene.** Se il server MCP racconta al bridge quali tool usa l'agente
([`/api/tools`](REQUESTS.md#tool-usati)), il bridge impara anche le azioni di casa: quando la stessa frase, sullo stesso Echo, ha
portato **3 volte allo stesso identico comando** di `hass_esegui_servizio`, dalla quarta lo esegue lui e dice "Ok.".

- **Impara solo** `light`, `switch`, `input_boolean`, `fan`, `humidifier`, `climate` e `scene`, un dispositivo alla volta.
- **Mai** serrature, allarmi, porte, cancelli, garage, gas, caldaia (anche se sono un interruttore con quel nome), tapparelle, script,
  "inverti", e niente che chieda conferma.
- **Restano all'agente** le frasi che non vogliono dire sempre la stessa cosa: "alza", "di più", "spegni tutto", "le luci", "quella",
  "anche", "tra 10 minuti"; e le domande, perché la risposta cambia.
- **Se ha imparato male:** di' "no" entro 30 secondi. Dimentica anche se il tool dà errore, se il dispositivo non risponde (in tutti e
  due i casi la richiesta passa subito all'agente) e dopo 60 giorni che non lo chiedi.
- **Se cambi casa o nomi** in Home Assistant: cancella `STATE_DIR/azioni-imparate.json` e riavvia `echo-bridge`. Per spegnerlo:
  `LEARN_ACTIONS=0`. Nel log: `azione imparata`, `azione dimenticata`, `hass_esegui_servizio senza l'agente`.

### A5. Autotest del container (ancora senza Echo)

```bash
set -a; . /etc/echo-bridge/echo-bridge.env; set +a
/opt/echo-bridge/venv/bin/python /opt/echo-bridge/selftest.py
```

Atteso, più o meno:

```
TTS  ok: 2.6 s di audio a 22050 Hz in 0.4 s
STT  ok: 'Accendi la luce del soggiorno, per favore.' in 1.3 s
LLM  ok: 'Tutto funziona.' (prima frase dopo 0.8 s, totale 0.9 s)
```

Se tutte e tre le righe vanno, la parte server è pronta. **Non avviare ancora `echo-bridge`**: manca l'Echo.

### A6. Dai all'agente gli strumenti degli Echo (MCP)

Il bridge è anche un server MCP, all'indirizzo `http://<ip-echo-bridge>:8124/mcp` (streamable HTTP). Aggiungilo ai
server MCP del tuo agente accanto a quello che già usi. Se imposti `API_TOKEN` in `echo-bridge.env`, l'agente deve
mandare `Authorization: Bearer <token>`.

Con questi strumenti l'agente gestisce timer, sveglie, promemoria, notifiche, annunci, musica, volume, modalità notte
e impostazioni degli Echo. L'elenco completo, con i parametri, è in
[REQUESTS.md → Strumenti MCP](REQUESTS.md#strumenti-mcp). Senza il parametro `echo` gli strumenti agiscono sull'Echo
da cui l'utente sta parlando, e con `echo: "all"` su tutti.

Le stesse cose si fanno con l'API REST, da tool, automazioni e script: vedi [REQUESTS.md](REQUESTS.md).

---

## Parte B — Lo sblocco dell'Echo

Tutta questa parte si fa dal **PC Linux** con il cavo USB saldato, non da Proxmox.

> Proxmox è un Debian installato direttamente sulla macchina, quindi tecnicamente funzionerebbe. Lo sconsiglio: dovresti
> installare strumenti di sviluppo sull'hypervisor, e durante l'exploit l'Echo cambia identità USB più volte, cosa che
> non passa in un container. Un portatile con Ubuntu 24.04, anche da chiavetta live, è la scelta giusta.

### B1. Prepara il PC

```bash
sudo apt update
sudo apt install -y git adb fastboot python3 python3-venv python3-pip make unzip e2fsprogs curl
git clone https://github.com/Gamer92000/echo-dot-assist.git
cd echo-dot-assist
sudo cp scripts/51-echo-unlock.rules /etc/udev/rules.d/ && sudo udevadm control --reload
```

Le regole udev permettono l'accesso USB senza sudo e tengono ModemManager lontano dall'Echo. Su Ubuntu puoi anche
fermarlo del tutto: `sudo systemctl stop ModemManager`.

Scarica **esattamente** questo firmware da FTVDB (link in [`devices/donut/README.md`](https://github.com/Gamer92000/echo-dot-assist/blob/main/devices/donut/README.md#requirements)) e mettilo in `firmware/donut/`:

```
update-kindle-donut_puffin-NS65741_user_8138_0013222529668.bin
sha256: ac22b78cf94c2ebacfa90447b770b803d9f72f35858d5218975d97fea95a0245
```

```bash
mkdir -p firmware/donut && mv ~/Downloads/update-kindle-donut_puffin-NS65741_*.bin firmware/donut/
sha256sum firmware/donut/*.bin    # deve coincidere
```

Usa questa versione anche se l'Echo ne ha una più nuova: con un'altra versione la procedura si ferma.

### B2. Apri l'Echo e salda il cavo

**Echo scollegato dalla corrente.** Apri la scocca seguendo le guide linkate nella discussione XDA, poi:

| Filo del cavo USB | Pad sulla scheda |
|---|---|
| nero (GND) | **TM3** (oppure lo schermo metallico) |
| bianco (D−) | **TM4** |
| verde (D+) | **TM5** |
| rosso (+5 V) | **niente**: taglialo corto e isolalo |

L'Echo si alimenta dal **suo** alimentatore, mai dall'USB. Tienilo staccato da corrente e USB finché la procedura XDA
non dice di collegarlo.

### B3. Strada consigliata: installer guidato

```bash
scripts/setup.sh donut
```

- Su un commit già compilato da GitHub usa quei binari, verificati con la chiave del progetto, quindi niente NDK da 1 GB.
- Chiede di scrivere `yes` perché **cancella l'Echo**.
- Si ferma da solo nei passaggi manuali: download, saldatura, sblocco e password Wi-Fi.

Quello che succede, e dove intervieni tu:

1. **Sblocco a mano dalla discussione XDA**
   (<https://xdaforums.com/t/unlock-root-twrp-unbrick-amazon-echo-dot-3rd-gen-2018-donut.4801400/>). L'autore
   dell'exploit chiede che **non** venga mai lanciato da script, quindi l'installer ti manda lì e aspetta. Segui il
   primo post (exploit `kamakiri-donut`) e **fermati quando TWRP è attivo (anello bianco)**. Torna all'installer e
   premi Invio.
2. **Firmware 6574.1 su entrambi gli slot A/B.** Lo fa l'installer. **Non** usare il comando `bcbtool set_active`
   della discussione XDA: TWRP cambia slot da solo.
3. **Root:** installa `boot-root` da TWRP **a mano**, con il file della discussione XDA. L'installer controlla che
   `adb shell id -u` restituisca `0`.
4. Scarica i binari, esegue `probe.sh` (che verifica il firmware), poi deploy e **lockdown**. Il firewall viene attivato
   **prima** che l'Echo veda la tua rete.
5. Chiede SSID e password, collega l'Echo al Wi-Fi e mostra l'IP. **Crea subito una riserva DHCP sul router.**
6. `install-system.sh` scrive hassmic nella partizione di sistema e riavvia. Dopo circa un minuto l'Echo è un
   satellite (anello spento o arancione di attesa).

Se si interrompe: Ctrl-C, e rilanciandolo riprende da dove era. Il log completo è in `build/donut/setup.log`.

<details>
<summary>Stessa cosa a mano, comando per comando (dal README del modello)</summary>

```bash
# dopo lo sblocco XDA, con TWRP attivo (anello bianco):
F=firmware/donut/update-kindle-donut_puffin-NS65741_user_8138_0013222529668.bin
adb shell twrp wipe cache; adb shell twrp wipe data
adb push $F /sdcard/update.zip
adb shell twrp install /sdcard/update.zip      # "Flashing A/B zip to inactive slot: B" (o A)
adb reboot recovery                            # attendi l'anello bianco
adb shell twrp install /sdcard/update.zip      # deve indicare l'ALTRO slot
adb reboot recovery
# boot-root da TWRP, a mano, come dice XDA, poi:
adb shell id -u                                # 0

export PREBUILT=1
scripts/probe.sh                               # non deve segnalare librerie DIVERSE
scripts/deploy.sh
adb shell sh /data/local/hassmic/lockdown.sh   # firewall: solo indirizzi locali
mkdir -p secrets && printf '%s\n%s\n' 'Mio SSID' 'mia password' > secrets/wifi.conf
scripts/wifi-join.sh                           # stampa l'IP. NON riavviare prima del passo dopo
scripts/install-system.sh                      # installa e riavvia
```
</details>

### B4. Modalità ESPHome: non c'è niente da cambiare

hassmic parla ESPHome di default (porta 26053), ed è proprio quello che usa il bridge. Al primo collegamento il bridge
genera la chiave di cifratura e la imposta sull'Echo, come farebbe Home Assistant. Da lì in poi entra solo lui.

- **Se l'Echo era già in Home Assistant**, ha la chiave di Home Assistant e il bridge non può entrare (nel log:
  `l'Echo ha già una chiave che il bridge non conosce`). Elimina il dispositivo in Home Assistant, che cancella la
  chiave, oppure con il cavo: `adb shell rm /data/local/hassmic/state/api_key` e riavvia l'Echo.
- **Non collegare insieme** Home Assistant e il bridge allo stesso Echo: l'assistente vocale va a uno solo.
- Opzione utile in `ARGS` di `/data/local/hassmic/hassmic.conf` (poi riavvia): `-E`, nessun suono quando senti "Alexa".
- **Non** aggiungere `-w remote`: la wake word la riconosce l'Echo, ed è il motore originale di Amazon.

<details>
<summary>In alternativa: modalità Wyoming (meno funzioni)</summary>

Wyoming è un protocollo più semplice: restano voce, tasti, anello e sussurro stimato dal bridge. Mancano cifratura,
timer, annunci, domande di seguito, sussurro nativo, arbitraggio, Drop In e strumenti MCP. Si attiva con il cavo:

```bash
adb shell 'echo PROTO=wyoming >> /data/local/hassmic/hassmic.conf'
adb reboot
```

e nel bridge `ECHO_HOSTS=wyoming://<ip-echo>` (porta 16700).
</details>

### B5. Prima di staccare i fili

- **Fai il backup di `secrets/update.key`.** Firma gli aggiornamenti di hassmic ed è l'unico modo di avere adb via
  Wi-Fi senza Home Assistant (`scripts/adb-wifi.sh <ip-echo>`, aperto 30 minuti).
- Controlla dal container che la porta sia aperta: `nc -zv <ip-echo> 26053`.
- Solo dopo dissalda, richiudi e riavvia.

---

## Parte C — Accendi tutto

```bash
# nel container echo-bridge
nano /etc/echo-bridge/echo-bridge.env        # ECHO_HOSTS=<ip-echo>
systemctl enable --now echo-bridge
journalctl -fu echo-bridge
```

Al primo avvio il bridge imposta la chiave e si collega. Di' **"Alexa, che ore sono?"**. Nel log dovresti vedere:

```
INFO 192.168.1.50:26053: chiave di cifratura impostata e salvata
INFO 192.168.1.50:26053: collegato a "Echo Dot 3 5695c4" (…, cifrato: sì, … entità)
INFO server HTTP su 0.0.0.0:8124 (audio, MCP su /mcp, API su /api)
INFO Echo Dot 3 5695c4: richiesta (Alexa)
INFO Echo Dot 3 5695c4: hai detto: 'che ore sono?'
INFO Echo Dot 3 5695c4: risposta: Sono le 21 e 15.
INFO Echo Dot 3 5695c4: fine risposta (1 frasi)
```

- **L'Echo deve raggiungere il container sulla porta 8124**: scarica da lì le risposte. Il firewall dell'Echo lascia
  passare tutta la rete locale, quindi basta che il container non lo blocchi.
- **Più Echo:** `ECHO_HOSTS=192.168.1.50,192.168.1.51`. Si accordano da soli su chi risponde (vedi sotto).
- Le chiavi stanno in `/var/lib/echo-bridge/state/keys/`. **Fanne un backup:** senza, il bridge non rientra e devi
  cancellare la chiave sull'Echo con il cavo o con `scripts/adb-wifi.sh`.

### Le funzioni native, senza Home Assistant

| Funzione | Come funziona con il bridge |
|---|---|
| **Cifratura** | chiave generata dal bridge al primo collegamento, come fa Home Assistant |
| **Ora e fuso orario** | il bridge li dà all'Echo (`TIMEZONE`, ed eventualmente `HOME_LATITUDE`/`HOME_LONGITUDE`) |
| **Risposte in streaming** | l'Echo scarica la risposta dal bridge e la suona mentre l'agente scrive ancora |
| **Domande di seguito** | se la risposta finisce con "?", l'Echo riascolta da solo, senza "Alexa" |
| **"Hai detto …?"** | se il riconoscimento non è sicuro chiede conferma e riascolta, invece di fare la cosa sbagliata (solo con `STT=cohere`) |
| **Sussurro** | il sensore dell'Echo con il modello originale di Amazon, se è installato; altrimenti la stima del bridge |
| **Timer** | li chiede l'agente con `set_timer`; l'anello mostra il tempo, alla fine suona; "Alexa, stop", "ferma il timer", "spegnilo" o il tasto lo fermano, e la musica continua |
| **Sveglie** | a un orario, anche ricorrenti (feriali, weekend, giorni scelti); suonano anche con "non disturbare" |
| **Promemoria** | l'Echo li dice all'ora stabilita, anche ricorrenti; con "non disturbare" aspettano che finisca |
| **Notifiche** | l'anello pulsa giallo finché l'agente non le legge ("Alexa, che notifiche ho?") |
| **Modalità notte** | "non disturbare" e volume più basso in una fascia oraria |
| **Tutti gli Echo** | annunci, timer, sveglie, promemoria e notifiche con `echo: "all"` |
| **Annunci** | `announce` (MCP) o `POST /api/announce`; con `listen=true` l'Echo poi ascolta la risposta |
| **Musica** | da un URL, anche YouTube, nel lettore Sendspin dell'Echo: come Alexa si abbassa per voce, annunci, timer e sveglie, senza fermarsi; timer per spegnerla ([D2](#d2-musica-dal-tool-sullecho)) |
| **Più Echo: risponde solo il più vicino** | gli Echo si scambiano la chiave della loro rete attraverso il bridge, come attraverso Home Assistant |
| **Drop In** tra Echo | `run_action` con `drop_in`; la chiamata va da Echo a Echo |
| **Impostazioni e sensori** | `echo_status` e `set_entity`: non disturbare, suoni, luce dell'anello, equalizzatore, aggiornamenti. La wake word la sceglie il bridge: vedi [Se non ti sente da lontano](#se-non-ti-sente-da-lontano) |
| **Tasti, wake word, Drop In come eventi** | nel log del bridge e, con `EVENT_WEBHOOK`, inoltrati come POST JSON |
| **Annunci Bluetooth** ("Connesso a …") | l'Echo li chiede e il bridge li pronuncia |
| **Aggiornamenti di hassmic** | canale scelto nella pagina impostazioni dell'Echo; installazione con `set_entity` sull'entità di aggiornamento |

Resta fuori il proxy Bluetooth, che serve solo a Home Assistant. Per la musica il bridge fa già da server Sendspin al
posto di Music Assistant; se preferisci Music Assistant, imposta `SENDSPIN=0` e abbinalo a mano con il token dell'Echo
(l'abbinamento automatico passa da Home Assistant).

### Tasti e anello, una volta in funzione

| Comando | Cosa succede |
|---|---|
| "Alexa" | anello blu, ascolta (suono di attivazione, che si toglie con `-E`) |
| Tasto azione (puntino) | come "Alexa"; durante una risposta la interrompe e ascolta di nuovo |
| "Alexa, stop" mentre parla | interrompe la risposta |
| Volume +/− | volume dell'Echo, gestito in locale |
| Mute (microfono barrato) | **interruttore hardware**, anello rosso, nessun audio esce |
| Tasto azione tenuto 10 s | reset di hassmic: cancella impostazioni **e reti Wi-Fi salvate** (si riconfigura dal telefono, vedi la [guida del progetto](https://github.com/Gamer92000/echo-dot-assist/blob/main/docs/GUIDE.md)). Lo sblocco resta. **Mai oltre 20 s**: parte il reset di fabbrica di Amazon |
| Anello | blu = ascolta, ciano = parla, rosso = mute, breve animazione d'errore = agente o STT in errore |

### Sussurro → risposta a volume basso

Se sussurri, anche dopo un "Alexa" detto a voce normale, la risposta esce attenuata di `WHISPER_GAIN_DB` (−12 dB di
default). Il volume impostato sull'Echo non cambia. Nel log compare:

```
INFO Echo: hai detto: 'spegni la luce'
INFO Echo: sussurrato, sensore dell'Echo: risposta a -12 dB
```

- **Chi decide, in modalità ESPHome:** il sensore "Last request whispered" dell'Echo, con il modello originale di
  Amazon. Il modello si scarica una volta da Amazon dalla pagina impostazioni
  dell'Echo ("Download from Amazon"): vedi la [guida del progetto](https://github.com/Gamer92000/echo-dot-assist/blob/main/docs/GUIDE.md#whisper-detection).
  Senza quel modello, e in modalità Wyoming, decide la stima del bridge.
- **La stima del bridge:** misura quanta parte del parlato ha un tono, cioè quanto vibrano le corde vocali. Nel
  sussurro non vibrano. Non usa il volume, perché l'Echo alza da solo il guadagno di chi parla piano.
- **Provato su voce sintetica:** con espeak-ng la voce normale ha il 58–78% di parlato con tono, il sussurro lo 0–6%.
  La soglia è al 20% (`WHISPER_RATIO`). Su voci vere potresti doverla ritoccare guardando il valore nel log.
- **La risposta non è sussurrata:** Piper non sa sussurrare, quindi è la stessa voce a volume più basso.
- **Wake word nella richiesta:** se attivi "Wake word in the request" nella pagina impostazioni di hassmic, anche
  "Alexa" detto a voce normale entra nel calcolo e un sussurro potrebbe non essere riconosciuto. Di default è spento.

---

## Parte D — I tuoi tool MCP e l'Echo

I tuoi tool MCP girano altrove, nel loro server MCP, e non parlano con l'Echo direttamente. Quando un tool deve far
sentire qualcosa sull'Echo, chiama l'API REST del bridge (`http://<ip-echo-bridge>:8124/api/...`). Endpoint, payload,
risposte ed esempi in Python sono in **[REQUESTS.md](REQUESTS.md)**. Qui sotto quale richiesta usare per cosa.

| Il tool vuole… | Richiesta | Cosa succede sull'Echo |
|---|---|---|
| avvisare a voce che ha finito ("il backup è finito") | [`/api/announce`](REQUESTS.md#annunci) | lo dice subito; con `listen` poi ascolta la risposta |
| un timer che suona come quelli di Alexa | [`/api/timers`](REQUESTS.md#timer) | anello con il tempo che resta, suoneria alla fine |
| una sveglia a un orario, anche ricorrente | [`/api/alarms`](REQUESTS.md#sveglie) | suoneria all'ora stabilita, anche con "non disturbare" |
| ricordare qualcosa a un orario | [`/api/reminders`](REQUESTS.md#promemoria) | "Promemoria: …" all'ora stabilita, dopo "non disturbare" se è attivo |
| lasciare un messaggio non urgente | [`/api/notify`](REQUESTS.md#notifiche) | anello giallo finché l'agente non le legge ("Alexa, che notifiche ho?") |
| suonare musica (anche da YouTube) | [`/api/music`](REQUESTS.md#musica) | musica che si abbassa per voce, annunci, timer e sveglie, come Alexa |
| dirlo a tutta la casa | qualsiasi richiesta con `"echo": "all"` | su ogni Echo collegato |

### D1. Avvisi a fine lavoro

Il tool fa il suo lavoro in background, risponde subito all'agente ("ok, ti avviso io") e alla fine chiama
[`/api/announce`](REQUESTS.md#annunci). Se il tool gestisce un timer, conviene registrarlo anche su
[`/api/timers`](REQUESTS.md#timer) con la stessa durata: alla fine l'Echo suona come un timer di Alexa, e si ferma con
"Alexa, stop" o con il tasto. Se l'avviso può aspettare, una [notifica](REQUESTS.md#notifiche) non interrompe nessuno.

### D2. Musica dal tool sull'Echo

Il tool continua a fare quello che fa oggi: cerca su YouTube con la sua libreria e ricava l'audio. Cambia solo
l'ultimo passaggio: invece di suonarlo su un altro dispositivo, passa al bridge l'URL dell'audio con
[`/api/music`](REQUESTS.md#musica). L'esempio completo con yt-dlp, la coda ("avanti", "indietro") e le righe per il
system prompt è in REQUESTS.md.

Perché passare dal bridge e non dare l'URL all'Echo direttamente:

- **Il firewall dell'Echo** lo lascia parlare solo con la rete locale, quindi non può scaricare da YouTube.
- **I formati:** YouTube dà Opus o AAC. Il bridge decodifica con ffmpeg.
- **Le interruzioni:** se la sorgente chiude, o smette di mandare audio per 10 s senza chiudere, il bridge si ricollega e continua
  da dov'era (una radio, dal punto in cui è). Se resta muta per 60 s dà errore, così la coda può andare avanti.
- **Gli scatti:** il bridge legge fino a un minuto di brano in anticipo e ne tiene 5 secondi sull'Echo. Se la sorgente è più
  lenta dell'ascolto si ferma, con la barra, il tempo di farsi una scorta: nel log `la sorgente manda l'audio troppo piano`.
  Con YouTube di solito basta aggiornare `yt-dlp` sul server che trova gli indirizzi. Se è il Wi-Fi dell'Echo a non farcela, passa
  da FLAC a Opus, più leggero: nel log `il Wi-Fi non regge la musica in FLAC`.
- **Come Alexa, la musica si abbassa e non si ferma.** Il bridge fa da server di musica per il lettore Sendspin
  dell'Echo, il protocollo di Music Assistant (con la stessa libreria, `aiosendspin`). È il lettore nativo di hassmic:
  quando dici "Alexa" o arriva un annuncio l'Echo abbassa la musica da solo (16 dB, "Music ducking" nella sua pagina
  impostazioni), ti sente, risponde sopra la musica e poi la riporta al volume di prima. L'abbinamento lo fa il bridge
  da solo, con il token che l'Echo gli dà sul collegamento cifrato: nel log `lettore Sendspin abbinato`.
- **Anche mentre suona un timer o una sveglia la musica si abbassa** (sempre 16 dB) e torna al volume di prima appena
  smette. Qui l'Echo non lo fa da solo: ci pensa il bridge, nel log `suona un timer: musica abbassata`.
  Mentre suona, "ferma il timer", "spegni la sveglia" o "basta così" fermano la suoneria subito, senza passare dall'agente
  (per lui quel timer è già finito): nel log `fermo la suoneria`. Tutto il resto gli arriva come sempre.
- **Ripiego senza Sendspin** (`SENDSPIN=0`, o un Echo con Sendspin spento): la musica passa dal media player, che
  suona un URL alla volta. Lì il bridge non può abbassarla: la mette in pausa quando parli o c'è un annuncio e la
  riprende dal punto in cui era.
- **"Spegni la musica tra mezz'ora":** l'azione `sleep` la abbassa piano e la ferma, poi riporta il volume com'era.

**Sugli Echo con lo schermo** (Echo Show) la pagina musica può mostrare copertina, titolo, artista, album e la barra del
tempo, che si può trascinare. Servono due cose:

1. **Il tool manda i dati del brano** insieme all'URL: `artist`, `album`, `duration`, `image`
   ([campi](REQUESTS.md#musica)). Senza, si vede solo il titolo.
2. **La pagina si apre da sola solo se lo attivi**, perché di base è spenta: nella pagina impostazioni dell'Echo, **Screen ›
   Music on the screen while it plays › In place of the home app too**. Se la voce manca, aggiorna hassmic.

La copertina la scarica il bridge, solo da indirizzi pubblici di internet: quelle su server di casa (Plex, Navidrome, Home
Assistant) non compaiono. Se manca, il motivo è nel log: `niente copertina da …`. Gli Echo senza schermo non cambiano.

### D3. Sveglie, promemoria, notifiche, modalità notte

- **Sveglie** ("svegliami alle 7 nei giorni feriali") e **promemoria** ("ricordami alle 18 di chiamare Marco") li
  imposta l'agente con gli strumenti MCP (`set_alarm`, `set_reminder`), o un tool con l'API REST. Sono salvati su
  disco insieme ai timer: un riavvio del bridge non li perde.
- **Notifiche:** quando un tool lascia una notifica, l'anello pulsa giallo. Alla domanda "Alexa, che notifiche ho?"
  l'agente le legge con `read_notifications`, che spegne l'anello.
- **Modalità notte:** con `NIGHT_START` e `NIGHT_END` in `echo-bridge.env` l'Echo entra da solo in "non disturbare"
  e, se imposti `NIGHT_VOLUME`, abbassa il volume. Timer e sveglie suonano comunque, gli annunci no, i promemoria
  aspettano il mattino. A mano: "Alexa, stasera niente modalità notte" (`night_mode`).

---

## Limiti noti

- **Limite di 30 s di hassmic:** l'Echo abbandona una richiesta dopo 30 s in "pensando". Se l'agente non ha ancora
  detto la prima frase dopo `KEEPALIVE_S` (20 s), il bridge comincia a mandare silenzio e l'anello passa a "parla". Nei
  test un agente da 35 s ha risposto regolarmente, in entrambe le modalità.
- **Tool lunghi:** se l'agente dice "Cerco sul web." e poi tace mentre il tool lavora, il bridge tiene aperta la risposta con
  del silenzio (l'Echo la chiuderebbe dopo 15 s) e l'anello resta su "parla". Il limite è `LLM_TIMEOUT`: 300 s senza
  ricevere niente dall'agente. Nell'attesa "Alexa, stop" o una nuova richiesta fermano l'agente.
- **Scadenze a bridge o Echo spenti:** timer, sveglie e promemoria scaduti mentre il bridge o l'Echo erano spenti
  vengono consegnati appena tornano, entro 30 minuti; dopo vengono saltati. Vale anche se cade il Wi-Fi: un timer o una
  sveglia si toglie dall'elenco solo quando l'Echo ha risposto.
- **Salvataggio:** `planner.json` ha una copia di riserva (`planner.json.bak`). Se si rovina il bridge riparte da quella, con
  un errore nel log, e mette da parte l'originale come `planner.json.rovinato`.
- **Anello giallo delle notifiche:** serve la luce dell'anello di hassmic, che c'è quando l'Echo ha installato le sue
  animazioni (al primo avvio). Sul simulatore dei test manca, quindi lì è provato solo il resto delle notifiche.
- **Un solo "Home Assistant" per Echo:** non collegare insieme Home Assistant e il bridge allo stesso Echo.
- **Solo modalità Wyoming:** collegamento in chiaro, niente timer, annunci, domande di seguito, sussurro nativo,
  arbitraggio, Drop In e strumenti MCP. Il tasto azione premuto mentre l'agente elabora ferma subito l'audio, ma il
  nuovo ascolto parte solo quando l'agente ha finito.
- **Aggiornamenti di hassmic in Wyoming:** solo dal PC con `scripts/ota-push.sh`. In ESPHome anche online, dall'entità
  di aggiornamento.

## Se qualcosa non va

| Sintomo | Dove guardare |
|---|---|
| `non raggiungibile` nel log del bridge | IP dell'Echo, `nc -zv <ip-echo> 26053` (16700 in Wyoming) |
| `collegamento chiuso`, poi si ricollega | l'Echo non ha risposto per circa mezzo minuto: Wi-Fi debole, o si è riavviato |
| `l'Echo ha già una chiave che il bridge non conosce` | era in Home Assistant: vedi [B4](#b4-modalità-esphome-non-cè-niente-da-cambiare) |
| Qualcosa non risponde | `curl http://<ip-echo-bridge>:8124/healthz` dice quale tra Echo, STT, TTS e agente |
| "Scusa, l'agente ha dato un errore" | il motivo è nel log, per esempio `HTTP 400: the request exceeds the available context size` (contesto pieno) |
| "Scusa, il riconoscimento vocale non risponde" | `journalctl -u wyoming-whisper` |
| "Scusa, ho un problema con la voce" (o due toni) | `journalctl -u wyoming-piper` |
| Risponde ma non si sente niente | l'Echo deve raggiungere il container sulla porta 8124; con più schede di rete imposta `PUBLIC_HOST` |
| L'agente non vede gli strumenti | indirizzo `http://<ip-echo-bridge>:8124/mcp` nel client MCP dell'agente, e `API_TOKEN` se impostato |
| Si accende ma `non hai detto niente` | Volume della voce o `VAD_MODE=1` (0 = sente di più, 3 = di meno); aumenta `NO_SPEECH_S` |
| Taglia la frase a metà | Aumenta `SILENCE_MS` (1000–1200). Se succede solo con le frasi di `frasi.txt`, `SILENCE_DONE_MS=800` |
| Chiede troppo spesso "Hai detto …?" | Abbassa `STT_CONFIDENCE` (0.7), oppure aggiungi la frase a `frasi.txt` |
| Sbaglia con la TV o altre persone | vedi [Con TV, musica o altre persone](#con-tv-musica-o-altre-persone) |
| Trascrizioni sbagliate, inizio della frase tagliato, "avanti" ignorato | vedi [Se capisce male](#se-capisce-male) |
| La musica si ferma per qualche secondo | `journalctl -u echo-bridge \| grep "dalla sorgente\|ripreso"`: la sorgente ha smesso di mandare audio; la riga dice quale sito e per quanto |
| Risposta lenta | vedi [Dove va il tempo](#dove-va-il-tempo). Di solito è l'agente, quindi disattiva il "thinking" |
| `bloccato da più di 180 s`, o `Watchdog timeout` in `systemctl status` | un servizio era fermo e systemd lo ha riavviato; nel log, sotto `Fatal Python error`, c'è il punto in cui si era bloccato |
| Errore STT o TTS | `journalctl -u wyoming-whisper -u wyoming-piper` |
| Log dell'Echo | `adb shell cat /data/local/hassmic/boot.log` (USB, oppure `scripts/adb-wifi.sh <ip-echo>`) |
| Tornare ad Alexa originale | Vedi [Tornare ad Alexa originale](#tornare-ad-alexa-originale) |

### Dove va il tempo

Dopo ogni richiesta il log del bridge dice quanto è durata ogni fase, dall'ultima parola che hai detto alla prima che senti:

```
INFO Echo: tempi: pausa 0.42, testo 0.05, agente 0.80, frase 0.21, voce 0.62: in tutto 2.10 s
```

| Fase | Cos'è | Se è lunga |
|---|---|---|
| pausa | il silenzio aspettato per capire se hai finito | [Quando finisci di parlare](#quando-finisci-di-parlare) |
| testo | la trascrizione, oltre la pausa | un motore più veloce: [Altri motori](#altri-motori) |
| agente | dalla richiesta alla sua prima parola | modello, "thinking", tool lenti |
| frase | il resto della prima frase, che parte intera (o fino alla virgola, se è lunga) | velocità dell'agente |
| voce | dalla frase al primo audio | una voce più leggera: `VOICE=serena` |

Le [risposte immediate](#risposte-immediate-senza-lagente) non hanno "agente" e "frase".

`THREADS` è quanti core usano riconoscimento e voce. `install.sh` mette quelli fisici: con quelli logici, che sono due per core, i modelli
di solito non vanno più veloci e lasciano meno spazio al resto. Per confrontare: `THREADS=8 bash install.sh`, poi l'[autotest](#a5-autotest-del-container-ancora-senza-echo)
per il riconoscimento e, per Ginevra, la riga `s di calcolo per ogni secondo di voce` che stampa l'installazione.

### Se non ti sente da lontano

Se "Alexa" detto dall'altra stanza non lo sveglia, la causa più probabile è il modello: quello del firmware è in **inglese americano**.
Quello italiano lo dà Amazon, si scarica una volta e poi il riconoscimento resta sull'Echo.

1. Pagina impostazioni dell'Echo (`http://<ip-echo>:28931/`), **Models › Download from Amazon**: scegli `amazon.it`, inserisci il
   codice su `amazon.it/code`, scegli **it-IT** e spunta **Alexa (it-IT)**. Finito, dalla stessa scheda puoi scollegarlo da Amazon.
2. L'Echo si riavvia e il bridge attiva il modello da solo. Nel log: `wake word: Alexa (it-IT), modello alexa-it-IT (it), prima alexa`.
   Per un'altra parola, o per tornare a quello del firmware (`WAKE_WORD=alexa`), c'è `WAKE_WORD` in `echo-bridge.env`.

Per misurarlo accendi **Features › Wake word events**, di' "Alexa" dieci volte da lontano e guarda
`journalctl -u echo-bridge | grep "evento wake_word"`: `detected` è sentito, `near_miss` è sentito ma scartato. Se non compare
niente la voce gli arriva troppo debole, e il modello può non bastare: prova a spostare l'Echo.

### Se capisce male

1. **Manda la frase intera.** Pagina impostazioni dell'Echo (`http://<ip-echo>:28931/`), **Voice › Requests › Wake word in
   the request**: accendilo. Di fabbrica l'Echo taglia via "Alexa" indovinando dove finisce, e secondo la sua
   documentazione ci prende circa 3 volte su 4: altrimenti si perde l'inizio del comando. Anche i comandi di una parola
   ("avanti") si perdono meno. Il bridge toglie "Alexa" dal testo prima di mandarlo all'agente, e se dopo "Alexa" fai
   una pausa continua ad ascoltare (solo in modalità ESPHome).
2. **Suono di attivazione:** **Voice › Wake sound** su **Automatic**, così non copre le prime sillabe. **Noise reduction**
   lasciala spenta.
3. **Motore:** `STT=cohere bash install.sh`, il più preciso (sotto). La scelta resta per gli aggiornamenti.

#### Cohere Transcribe 2 con le frasi di casa (consigliato)

[`stt_cohere.py`](echobridge/stt_cohere.py), tutto locale su CPU: 2,3 GB da scaricare, 2,7 GB di RAM. Su 4 core AVX2 il testo è pronto
in media 1,1 s dopo che hai finito di parlare (0,8–1,7), compresi gli 0,8 s di silenzio che chiudono la frase.
Come fanno gli assistenti commerciali, non si ferma alla prima trascrizione: se non è sicura ne cerca altre, e quelle che
corrispondono a ciò che si dice in casa partono con un piccolo vantaggio. "Che ho reso?" diventa "Che ore sono?", mentre una
frase davvero diversa resta com'è.

- **Nomi** (luoghi, artisti, persone), in `/etc/echo-bridge/echo-bridge.env`: `STT_VOCABULARY="Verona, Coldplay, Zia Pina"`.
- **Frasi e stanze**, in `/etc/echo-bridge/frasi.txt`: adatta gli elenchi in cima (`stanza = …`) e aggiungi le tue. Non è un
  elenco di comandi permessi: il resto viene capito lo stesso.
- Quelle con `~` davanti aiutano il riconoscimento ma non vengono mai proposte ("Hai detto: …?"): va bene per le frasi rare o che si dicono
  anche fra voi.
- `install.sh` aggiorna `frasi.txt` solo se non l'hai modificato; se l'hai fatto te lo dice, e le novità sono in quello della repo.
- Dopo una modifica: `systemctl restart wyoming-whisper`. Le correzioni si vedono con `journalctl -u wyoming-whisper | grep scelto`.

| Frasi giuste, stessi audio | `cohere` | solo il modello | `large-v3` | `turbo` | `parakeet` |
|---|---|---|---|---|---|
| 8 registrazioni vere di un Echo Show 8 | **8** | 6 | 2 | 4 | 4 |
| 96 frasi brevi difficili (sintetiche, metà con la TV forte) | **60** | 55 | 50 | 38 | – |
| 60 frasi mai viste durante la messa a punto (sintetiche) | **52** | 52 | – | – | – |

Le 8 registrazioni sono servite anche a scegliere il metodo: con altre voci e altre stanze aspettati meno del 100%.

**E un LLM che ascolta l'audio da solo?** Provati con llama.cpp sulle stesse 8 registrazioni: Gemma 4 E4B 3, Gemma 4 12B 3 (e inventa
richieste mai fatte), Qwen3-Omni 30B-A3B 3. Conviene tenere separati riconoscimento e agente.

#### Con TV, musica o altre persone

Il bridge riconosce la voce di chi ha detto "Alexa" e da lì segue solo quella ([`isolate.py`](echobridge/isolate.py)). È
acceso di suo (`VOICE_ISOLATION=1`), tutto locale, e non c'è niente da registrare:

1. **Impara da solo.** Ogni richiesta senza altri suoni diventa un campione della voce di chi l'ha fatta. Il ronzio della
   stanza va bene; TV, musica e altre persone no, e quelle registrazioni vengono scartate. Al primo avvio usa anche le richieste già
   salvate con `SAVE_AUDIO`. Ogni persona è pronta dopo 3 campioni (3 secondi di voce in tutto).
2. **Riconosce chi parla** dopo circa un secondo di voce. Chi non conosce, per esempio un ospite, viene ascoltato come prima.
3. **Capisce quando hai finito tu**, anche se la TV continua a parlare: quello che dice dopo non finisce più nella richiesta.
4. **Toglie le altre voci** dall'audio da trascrivere, mentre parli, quindi senza farti aspettare. Con musica e rumori usa l'audio
   originale: lì le prove dicono che togliere peggiora.

Parole sbagliate, dal microfono al testo con `STT=cohere`, stessi audio prima e dopo (tra parentesi le frasi del tutto giuste):

| Sottofondo | Prima | Con l'isolamento |
|---|---|---|
| Un'altra persona, 5 dB più piano di te | 36% (6 su 16) | **16%** (6 su 16) |
| Un'altra persona, forte quanto te | 89% (1 su 16) | **60%** (3 su 16) |
| Un'altra persona, 10–15 dB più piano, su registrazioni vere di un Echo Show 8 | 47% (6 su 14) | **27%** (9 su 14) |
| Una canzone, 5 dB più piano | 18% (5 su 16) | 20% (5 su 16) |
| Silenzio | 10% (20 su 32) | **5%** (22 su 32) |

Sono poche frasi, con il sottofondo aggiunto al computer: brani di audiolibri in una stanza simulata, più difficili dei comandi di casa,
e la riga "vere" è di una persona sola. Il guadagno è con chi parla; con la musica non cambia niente o si perde qualche frase.

- **Per partire bene:** ogni persona di casa faccia 4 o 5 richieste a TV spenta. Dal log, `journalctl -u echo-bridge | grep "campion\|riconosco"`:

  ```text
  isolamento della voce: campione 3 di voce-1
  riconosco voce-1 (0.64), altre voci, -6 dB: isolata
  ```
- **I campioni** sono in `/var/lib/echo-bridge/state/voci`, una cartella per persona, al massimo 12 a testa. Sono registrazioni
  di voci: restano nel container. Puoi rinominare una cartella (`voce-1` in `marta`) o cancellarla; poi `systemctl restart echo-bridge`.
- **Costa** 105 MB da scaricare al primo avvio, circa 270 MB di RAM, e mezzo core solo mentre parli. Se il processore non sta al passo, la
  richiesta continua senza isolamento e il log lo dice.
- **Limiti:** con la TV forte quanto te si sbaglia ancora. Aiuta molto abbassarla all'ascolto: con `EVENT_WEBHOOK` il tuo server
  riceve la wake word e può farlo. Funziona meglio con "Wake word in the request" acceso (punto 1): c'è più voce da riconoscere.
- `VOICE_ISOLATION=0` lo spegne, e non impara più niente.

Usa [VoxLock](https://huggingface.co/arbazsiddiqui/voxlock) per isolare e
[CAM++](https://github.com/k2-fsa/sherpa-onnx/releases/tag/speaker-recongition-models) per riconoscere chi parla, entrambi Apache 2.0.

#### I due microfoni dell'Echo (sperimentale)

Il software Amazon ricava due segnali dagli stessi microfoni: **ASR**, puntato su chi parla e senza riduzione del rumore, e **Voice**,
quello delle telefonate, più pulito ma puntato su nessuno. Serve la versione di hassmic che li fa scegliere (per ora il ramo
[`hybrid-microphone`](https://github.com/andreadegiovine/echo-dot-assist/tree/hybrid-microphone)) e un Echo Show. Nella pagina dell'Echo,
**Voice › Microphone › Transcription input**:

| Valore | "Alexa" | Richiesta |
|---|---|---|
| **ASR** (di serie) | ASR | ASR |
| **Voice** | Voice | Voice |
| **Hybrid** | ASR | Voice |
| **Both** | ASR | tutti e due: serve `STT=cohere`, con gli altri motori vale solo Voice |

**Voice: Automatic gain** e **Voice: Noise reduction** tolgono da Voice il volume automatico e la riduzione del rumore di Amazon.

Con **Both** il bridge trascrive prima Voice. Se è sicuro finisce lì; se no ascolta anche ASR, raccoglie le frasi possibili
dell'uno e dell'altro e tiene quella che va meglio su tutti e due. Se il dubbio resta chiede "Hai detto …?". Un microfono che non ha sentito
niente non conta, e quando non ha sentito niente Voice vale solo una frase di casa, perché ASR può aver sentito la TV.

- Il secondo ascolto costa circa 0,7 s, solo quando serve. Nel log: `journalctl -u wyoming-whisper | grep "due microfoni"`.
- Con `SAVE_AUDIO` ogni richiesta diventa due file: `….wav` è Voice, `…-asr.wav` è ASR.
- Quando segue la voce di una persona riconosciuta (qui sopra) usa solo Voice.

Non c'è ancora una misura su un Echo: provalo con le tue richieste, con e senza.

#### Quando finisci di parlare

La fine della frase è riconosciuta da una rete neurale (Silero): il ronzio della stanza non allunga la richiesta, e
nemmeno chi parla più piano di te di almeno `VAD_RANGE_DB` (8 dB; la TV a volume normale). Se cali di voce a fine frase,
invece, sei ancora tu. Con la TV forte quanto te serve l'isolamento qui sopra, oppure prova **Voice › Requests › End of request** nella
pagina dell'Echo.

Con `STT=cohere` la trascrizione comincia già alla prima pausa, mentre il bridge aspetta di capire se hai finito: se riprendi a
parlare la interrompe e ricomincia. Così la pausa che chiude la richiesta dipende da cosa hai detto:

| Hai detto | Aspetta | In `echo-bridge.env` |
|---|---|---|
| una frase di `frasi.txt`, o che dici spesso, che non può andare avanti: "che ore sono" | 0,4 s, o appena il testo è pronto | `SILENCE_DONE_MS` |
| qualunque altra, anche "accendi la luce", che può continuare con "in cucina" | 0,8 s | `SILENCE_MS` |
| una frase a metà: "metti un timer di…" | 1,5 s | `SILENCE_MORE_MS` |

Aggiungere a `frasi.txt` quelle che dici più spesso quindi le rende anche più veloci; quelle che il bridge [ha imparato](#quando-non-è-sicuro)
lo sono già. Al contrario, "pausa pranzo" in `frasi.txt` farebbe aspettare dopo "pausa". Con gli altri motori la trascrizione
anticipata è spenta, perché non si possono interrompere e ti farebbero aspettare, e vale solo `SILENCE_MS`; `STT_EARLY=1` o `0` forza
la scelta.

#### Quando non è sicuro

Con `STT=cohere` il motore dice anche quanto è sicuro. Sotto `STT_CONFIDENCE` (0,82) la richiesta non arriva all'agente: l'Echo chiede
"Non ho capito bene. Hai detto: metti col play?" e riascolta da solo. Puoi rispondere "sì", "no", "no, metti i Coldplay", "lascia
stare" o ripetere la frase. Se non capisce nemmeno la seconda volta lascia perdere, così la TV non lo fa parlare all'infinito. Nelle prove, su frasi
con la TV accesa, si è fermato su circa metà di quelle capite male e su 2 di quelle giuste ogni 100. Nel log: `non sono sicuro di aver
capito`. Se chiede troppo abbassa il valore, `0` per non chiedere mai; con `FOLLOWUP=0` non può chiedere.

**Impara le frasi e le canzoni di casa.** Quando non è del tutto sicuro, il motore confronta l'audio con le frasi che dite spesso, le
canzoni e gli artisti che avete già chiesto e i comandi comuni di `frasi.txt`:

- se una è vicinissima usa quella: "riproduci la canzone di Alessandro" → "riproduci la canzone di Anastasia";
- se è abbastanza vicina la propone: "Hai detto: riproduci trottolino amoroso?" invece di "il dottorino amoroso". La esegue solo se
  rispondi sì, e se rispondi no e ripeti non insiste.

Cosa impara:

- **Canzoni e artisti:** basta una volta, ma solo se il brano partito è davvero quello chiesto, così non impara gli errori. Restano in
  `STATE_DIR/canzoni-imparate.json`. Per averli da subito aggiungili alla riga `musica = …` di `frasi.txt`.
- **Frasi:** contano dalla **seconda volta** che vengono capite bene, o confermate con un sì. Non impara le parole singole, le frasi oltre
  le 10 parole e le risposte alle domande dell'agente; dopo 60 giorni senza sentirla la dimentica. I numeri devono coincidere: "timer di 9
  minuti" non diventa quello solito da 5.
- L'elenco è in `STATE_DIR/frasi-imparate.json`, leggibile solo dal bridge, e resta nel container. Per ricominciare: cancella il file e
  riavvia `echo-bridge`. Per spegnerlo: `LEARN_PHRASES=0`.
- Nel log: `frase di casa imparata` e `somiglia a una frase di casa`; in quello di `wyoming-whisper`: `è '…' invece di '…'`.

#### Altri motori

`STT=turbo` (Whisper large-v3-turbo), `STT=parakeet` (il più rapido), `STT=large-v3` (3 GB da scaricare, circa 3,6 GB di RAM), `STT=qwen`.
Per i Whisper metti le parole che usi spesso in `WYO_WHISPER_INITIAL_PROMPT`.

Prove su comandi di casa, voci sintetiche in una stanza simulata, 4 core (Parakeet 60 frasi, turbo 20):

| | `parakeet` | `turbo` |
|---|---|---|
| Frasi giuste, stanza quieta | 85% | 90% |
| Frasi giuste, inizio tagliato di 0,12 s | 32% | 60% |
| Frasi giuste, TV accesa | 38% | 80% |
| Tempo per frase | 0,25 s | circa 1 s |
| RAM | circa 1,3 GB | circa 2 GB |

Il tempo di turbo è con [`stt_server.py`](echobridge/stt_server.py): Whisper di suo elabora sempre 30 secondi di audio,
qui solo 10 (`STT_WINDOW`, più se la frase è lunga). Su 40 frasi che iniziano con "Alexa", metà con la TV accesa: 1 s
invece di 4,9 s nella stessa prova, e 38 giuste in entrambi i casi. I nomi propri vengono scritti
meglio se li aggiungi a `WYO_WHISPER_INITIAL_PROMPT`.

Con 96 frasi brevi volutamente difficili ("che ore sono", rumore forte), stessi audio e 4 core: `large-v3` 50 giuste in
circa 1,7 s, `turbo` 38 in circa 0,7 s. Su un campione di 32: `large-v3` 20, `turbo` 16, `parakeet` 13, Qwen3-ASR 0.6B 11.

Con una GPU NVIDIA turbo è molto più veloce: si può far girare `wyoming-faster-whisper` su quella macchina e puntarci
`STT_URI`.

**Qwen3-ASR 1.7B:** `STT=qwen bash install.sh` ([`stt_qwen.py`](echobridge/stt_qwen.py), su CPU). Scarica 2,2 GB, usa circa 2,6 GB
di RAM e impiega 1–2,5 s per frase su 4 core AVX2. Il suo punto forte è `STT_VOCABULARY`: luoghi, stanze, artisti e persone
separati da virgole, per esempio `STT_VOCABULARY="Verona, Reggio nell'Emilia, Coldplay"`, poi
`systemctl restart wyoming-whisper`. Mettici nomi, non frasi. Su 8 registrazioni vere di un Echo Show 8: 5 giuste nella prova di
confronto e 5 con questo server, contro 4 di turbo e di Parakeet. Sono poche per dire che sia migliore in generale.

**Due motori insieme:** `STT=qwen STT2=parakeet bash install.sh` avvia un secondo servizio, `wyoming-whisper2`, che ascolta lo
stesso audio. Motori diversi sbagliano in modo diverso, e l'agente può scegliere dal senso. Se i testi sono uguali (a parte
maiuscole, punteggiatura e numeri in cifre o in parole) riceve la frase normale, altrimenti:

```text
La richiesta è "Chiore sono." o "Che ore sono?"
```

- Aggiungi al system prompt la riga che lo spiega: è in [REQUESTS.md](REQUESTS.md#musica).
- Se il primo non sente niente la richiesta è rumore, anche se il secondo ha capito qualcosa. Se uno dei due dice solo "stop" o
  "basta" vale quello. Se uno dei due non funziona basta l'altro; il secondo viene aspettato al massimo `STT2_WAIT_S` (2 s).
- Con Qwen e Parakeet su 4 core: 0,3–0,7 s in più per frase rispetto a Qwen da solo, e circa 4 GB di RAM in tutto per i due.
- Nel log: `journalctl -u echo-bridge | grep "trascrizioni diverse"`.
- `STT2=off bash install.sh` lo spegne. La scelta resta salvata per gli aggiornamenti.

4. **Ascolta cosa arriva:** metti `SAVE_AUDIO=20`, riavvia `echo-bridge` e ascolta i WAV in
   `/var/lib/echo-bridge/state/audio`. Se la voce è chiara sbaglia il motore; se è bassa alza **Voice › Microphone › Mic
   level**; se è ovattata o disturbata controlla i microfoni. Poi rimetti `SAVE_AUDIO=0`.

---

## Tornare ad Alexa originale

Sì, si torna ad Alexa originale, e la parte software è semplice. Ci sono però due punti da sapere prima:

- **Lo sblocco resta.** Questi passaggi ripristinano il software di Amazon, ma non annullano lo sblocco del bootloader
  fatto nella parte B. L'Echo funziona come un Alexa normale, ma non è identico a uno nuovo di fabbrica.
- **Gli aggiornamenti di Amazon sono il punto di non ritorno.** Un Echo originale e online si aggiorna da solo, e un
  aggiornamento può chiudere la falla usata per lo sblocco. Dopo potresti non riuscire più a reinstallare hassmic.
  Per questo conviene partire dal livello 1, che blocca gli aggiornamenti.

Tutti i comandi si danno dal PC con la cartella `echo-dot-assist` usata per l'installazione e con
`secrets/update.key`. Se i fili USB sono staccati, apri adb via Wi-Fi per 30 minuti (funziona finché hassmic è attivo):

```bash
cd echo-dot-assist
scripts/adb-wifi.sh <ip-echo>
adb connect <ip-echo>:5555
```

### Livello 1 — Prova Alexa originale e poi torna indietro (consigliato)

L'Echo usa Alexa originale con internet e il cloud Amazon, quindi tornano anche funzioni come Voice ID e il sussurro
di Amazon. hassmic resta installato ma spento, e gli aggiornamenti firmware restano bloccati.

```bash
adb shell 'printf "MODE=stock-online\nADB_WIFI=1\n" >> /data/local/hassmic/hassmic.conf'
adb reboot
```

1. Sul router consenti all'Echo di uscire su internet e configuralo con l'app Alexa come un Echo nuovo.
2. `systemctl stop echo-bridge` nel container, perché in questa modalità non c'è niente a cui collegarsi.

`ADB_WIFI=1` serve perché con hassmic spento è l'unico modo di rientrare senza i fili USB. Però lascia una shell root
senza password aperta a tutta la rete locale: va bene per una prova, non per sempre.

**Per tornare al bridge:**

1. **Prima** rimuovi l'Echo dal tuo account nell'app Alexa, mentre è ancora online. Un Echo originale tolto
   dall'account mentre è online si resetta: cancella impostazioni e Wi-Fi di hassmic, ma non l'installazione.
2. Togli le due righe e riavvia:
   ```bash
   adb connect <ip-echo>:5555
   adb shell "sed -i '/^MODE=/d;/^ADB_WIFI=/d' /data/local/hassmic/hassmic.conf"
   adb shell cat /data/local/hassmic/hassmic.conf     # deve restare la riga ARGS (e PROTO=wyoming se lo usavi)
   adb reboot
   ```
3. Blocca di nuovo l'uscita su internet dal router e riavvia il bridge con `systemctl start echo-bridge`.

Se il reset al punto 1 ha cancellato il Wi-Fi, l'Echo mostra l'anello di configurazione. Ricollegalo dal telefono come
spiega la [guida del progetto](https://github.com/Gamer92000/echo-dot-assist/blob/main/docs/GUIDE.md) ("Setting up from a phone").

### Livello 2 — Disinstalla hassmic

Toglie hassmic dalla partizione di sistema e ripristina la policy SELinux originale, poi riavvia. Il risultato è
Fire OS 6574.1 originale, non registrato.

```bash
scripts/install-system.sh --uninstall       # al termine riavvia da solo
```

Dopo il riavvio adb via Wi-Fi non c'è più, perché hassmic non gira. I file rimasti in `/data/local/hassmic`
(impostazioni e aggiornamenti spinti) non vengono più usati e si possono lasciare. Per toglierli serve il cavo USB:
`adb shell rm -rf /data/local/hassmic`.

Poi lo configuri con l'app Alexa. **Da qui in poi l'Echo si aggiorna da solo**: tornare a hassmic potrebbe richiedere di
rifare lo sblocco, che dopo un aggiornamento potrebbe non funzionare più.

Esiste anche una via rapida e temporanea, `adb shell rm /data/local/hassmic/hassmic.conf` più riavvio. Ottieni lo
stesso Alexa originale con gli aggiornamenti sbloccati, ma i file di hassmic restano sul sistema.

### Livello 3 — Reinstalla tutto il firmware di Amazon

Se vuoi cancellare ogni traccia dal software, o l'Echo non si avvia più: avvia TWRP (`adb reboot recovery`, oppure
tieni premuto Volume + mentre colleghi l'alimentazione, con l'anello bianco) e reinstalla il firmware su entrambi gli
slot, come nella parte B. Serve il cavo USB.

```bash
F=firmware/donut/update-kindle-donut_puffin-NS65741_user_8138_0013222529668.bin
adb shell twrp wipe cache; adb shell twrp wipe data
adb push $F /sdcard/update.zip
adb shell twrp install /sdcard/update.zip
adb reboot recovery
adb shell twrp install /sdcard/update.zip      # deve indicare l'ALTRO slot
adb reboot
```

Anche qui lo sblocco resta. Per qualsiasi dubbio su questo livello il riferimento è la discussione XDA dello sblocco.

### Il lato server

Nel container echo-bridge:

```bash
systemctl disable --now echo-bridge wyoming-whisper wyoming-piper
systemctl disable --now wyoming-whisper2      # solo con due motori (STT2)
```

In alternativa elimini il container da Proxmox. Non tocca nient'altro: llama.cpp e il server MCP restano come sono.

---

## Sviluppo e test

Il test end-to-end usa il simulatore PC di hassmic: compila `build/hassmic-host` dal progetto upstream, avvia
STT, TTS e agente finti ([`tests/fakes.py`](tests/fakes.py)) e simula "Alexa" e il tasto azione. La
[CI](.github/workflows/ci.yml) lo fa a ogni push. In locale, su Debian o Ubuntu:

```bash
sudo apt-get install -y build-essential libopus-dev zlib1g-dev espeak-ng python3-venv
git clone https://github.com/Gamer92000/echo-dot-assist.git /tmp/echo-dot-assist
make -C /tmp/echo-dot-assist build/hassmic-host build/hassmic-host-screen     # il secondo ha lo schermo
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
bash tests/ci.sh /tmp/echo-dot-assist/build/hassmic-host .venv            # modalità Wyoming
espeak-ng -v it -w voce.wav "Alexa, accendi la luce del soggiorno e dimmi che tempo fa domani"
.venv/bin/python tests/esphome_e2e.py /tmp/echo-dot-assist/build/hassmic-host voce.wav   # modalità ESPHome
```

`ONLY=<lettera>` davanti all'ultimo comando esegue una fase sola, per esempio `ONLY=w`.

## Crediti

- [echo-dot-assist / hassmic](https://github.com/Gamer92000/echo-dot-assist) di Gamer92000: sblocco guidato, firmware
  e protocolli ESPHome e Wyoming sull'Echo. Questo repository non contiene niente del loro codice e lo scarica solo per i test.
- [R0rt1z2](https://xdaforums.com/t/unlock-root-twrp-unbrick-amazon-echo-dot-3rd-gen-2018-donut.4801400/): exploit,
  TWRP e root dell'Echo Dot 3.
- [aioesphomeapi](https://github.com/esphome/aioesphomeapi) (il protocollo ESPHome, dalla libreria di Home Assistant),
  [aiosendspin](https://pypi.org/project/aiosendspin/) (Sendspin, la libreria di Music Assistant),
  [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk).
- [Wyoming](https://github.com/OHF-Voice/wyoming), [wyoming-faster-whisper](https://github.com/rhasspy/wyoming-faster-whisper),
  [wyoming-piper](https://github.com/rhasspy/wyoming-piper).

