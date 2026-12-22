# Sbloccare un Echo Show 8 1ª gen (crown) con firmware 2026 — metodo hardware TP30

L'**Echo Show 8 di 1ª generazione** (2019, modello **C7H6N3**, nome in codice `crown`) è supportato da
[echo-dot-assist](https://github.com/Gamer92000/echo-dot-assist), e con il firmware vecchio si sblocca dalla sola
porta micro-USB, senza aprire niente. **Sui firmware dal 2026 in poi** (Fire OS 6575.1, build 8848+, bootloader
`fbacd25-20260415_110052`) il metodo software è stato chiuso: lo strumento di sblocco rileva la versione e `fastbrick`
**rifiuta**.

Esiste però un secondo percorso, **hardware**, che scavalca il preloader corretto entrando direttamente nel bootrom
del MediaTek (modalità di download USB di fabbrica, USBDL). Su questi esemplari Amazon **non l'ha disattivata**, quindi
la patch del preloader non conta.

> **Fonte e stato.** Questo documento riassume **due segnalazioni della comunità** su XDA, entrambe su crown C7H6N3
> con firmware **NS65751 / build 8848** (lo stesso bootloader `fbacd25-20260415`), in cui il metodo TP30 ha funzionato.
> **Non l'ho provato io.** Prima di saldare, confronta la **posizione di TP30 e dei punti di massa** con le foto e le
> istruzioni "Option 2" del
> [thread XDA dello Show 8](https://xdaforums.com/t/unlock-root-twrp-unbrick-amazon-echo-show-8-1st-gen-2019-crown.4766687/):
> un test point sbagliato o un corto nel punto sbagliato può danneggiare la scheda.

## Prerequisiti

- Echo Show 8 1ª gen (C7H6N3), **tenuto offline**: non configurarlo con l'app Alexa e non collegarlo al Wi-Fi, così
  non si aggiorna ulteriormente.
- Un **PC Linux** (va bene anche un vecchio portatile con Ubuntu Server) con i file `amonet-crown` del thread XDA.
- Saldatore a punta fine, un filo sottile, una **clip a coccodrillo**, un **multimetro**, nastro isolante.
- Attrezzi per aprire lo Show (cacciavite piccolo, plettri).
- Un dispositivo USB noto funzionante (es. un vecchio Kindle) per provare cavo e porta.

## Rischi

- **Non scrivere mai** lk, preloader, tee1/tee2 o altre partizioni di avvio: un errore lì è permanente.
- Lo smontaggio è delicato: i flex sono incollati e si strappano facilmente.
- **Una delle viti vicino a TP30 NON è massa.** Verifica il punto di massa col multimetro prima di usarlo.
- La modalità bootrom USBDL era attiva su questi due esemplari; non è garantito su tutti, ma questi casi dimostrano
  che sullo stesso bootloader si può.

## 1. Smontaggio (fino a scheda madre + scheda alimentazione/USB)

Servono solo la **scheda madre** e la **scheda alimentazione/USB**. La sequenza segnalata:

1. Fai leva sulla base, poi togli **5 viti**.
2. Tenendo lo schermo, stacca la scocca di poco, finché non vedi la **scheda del microfono**.
3. Separa la scheda del microfono dalla scocca esterna (**4 viti**): lasciala collegata e metti la scocca da parte.
4. Separa la scheda alimentazione/USB dal modulo altoparlante (**5 viti**): tira avanti piano per staccare la colla del
   flex, ma **lasciala collegata**.
5. Separa il modulo altoparlante dalla scocca dello schermo (**6 viti**).
6. Fai leva verso la scheda del microfono e scollega l'altoparlante dalla scheda madre; mettilo da parte.
7. Togli il dissipatore/schermatura (**10 viti**).
8. Togli il nastro in spugna e scollega i flex della scheda madre.
9. Togli la scheda madre (**3 viti**) e girala su una superficie antistatica.
10. Togli con cautela la scheda alimentazione/USB e il suo flex dalla scocca dello schermo.
11. **Collega tra loro scheda madre e scheda alimentazione/USB** per lo sblocco. È il flex lungo che gira attorno a
    portare alimentazione e USB; se devi scollegarlo, **scollegalo per primo e ricollegalo per ultimo**.

Quasi tutti i connettori flex sono a **levetta** (flip-lock): alza la linguetta prima di tirare. Solo due sono a
pressione.

## 2. Preparazione elettrica

- **Salda un filo sottile a TP30** e all'altro capo metti una **clip a coccodrillo**: così il contatto con la massa è
  affidabile e non rischi di strappare il test point dalla scheda.
- Individua un punto di **massa verificato col multimetro** (ricorda: una vite vicino a TP30 non è massa).
- Fissa la scheda alla scocca con nastro isolante, così non scivola mentre colleghi il cavo e flashi.
- Prova prima cavo e porta USB: `dmesg -wH` sul PC e collega un dispositivo USB noto (es. un Kindle); devi vedere che
  viene riconosciuto.
- Serve **sia il cavo USB sia l'alimentatore** dello Show per far avviare la scheda.

## 3. Sblocco (dal PC, nella cartella dei file amonet-crown)

Sequenza: **corto TP30 → lancia il comando → collega USB → collega alimentazione.**

```sh
# tieni TP30 in corto con la massa, poi:
sudo ./bootrom-step.sh
# collega USB e alimentazione; dopo pochi secondi lo script dice di TOGLIERE il corto. Il reflash dura pochi minuti.
```

- A fine comando **scollega alimentazione e USB** e **ricollega la scheda madre allo schermo**.
- Accendi tenendo premuto **Volume giù** per entrare in **Hacked Fastboot**.
- Poi:

```sh
sudo ./fastboot-step.sh
# lo Show si riavvia in TWRP 3.7.0_9-0
```

- In TWRP, alla domanda "Keep System Read only?" tocca **Keep Read Only**.
- A questo punto hai `unlock_status: true` (kaeru 2.0.0).

## 4. Da qui: hassmic, non LineageOS

Le segnalazioni della comunità a questo punto installano LineageOS; **per il nostro scopo no**. Lo sblocco e TWRP sono
identici; cambia solo cosa installi dopo.

Con lo Show in **TWRP** e collegato al PC via USB, lascia che faccia il resto **echo-dot-assist**:

```sh
scripts/setup.sh crown
```

Rileva TWRP, scrive il firmware NS6570 "pinned" (va bene anche se lo Show era su una build 2026: dopo lo sblocco si
può scrivere il sistema più vecchio), fa root e installa hassmic. Da lì segui la procedura normale e colleghi lo Show
al bridge con `ECHO_HOSTS=<ip-dello-show>`.

> Nota: lo smontaggio va rifatto solo per lo sblocco. Una volta installato hassmic, lo Show si richiude e funziona via
> Wi-Fi come gli altri Echo.

> Se dopo il rimontaggio risponde sullo schermo ma è **muto**, anche con i suoni di prova della pagina impostazioni,
> controlla il cavo dell'altoparlante: si stacca facilmente. Togli l'alimentazione prima di riaprirlo.

## 5. Plancia di Home Assistant sullo schermo (facoltativo)

Il volto di hassmic non mostra pagine web: serve un'app. **Kiosk Satellite** si aggiunge anche a installazione fatta,
senza rifare lo sblocco. Dal PC, nella cartella di echo-dot-assist usata per l'installazione:

```sh
scripts/kiosk-install.sh <ip-dello-show>
```

1. Apri `http://<ip-dello-show>:2324` dal PC, imposta la password di amministrazione, poi indirizzo di Home Assistant,
   token e plancia.
2. Lascia **spento** l'assistente vocale dell'app: il microfono serve a hassmic, che continua a parlare con il bridge.
3. Se non parte da sola entro un minuto: pagina impostazioni dello Show, **Screen › Home app**.

Home Assistant qui serve solo da pagina da mostrare: non aggiungere lo Show alla sua integrazione ESPHome.
Per toglierla: `scripts/kiosk-install.sh --uninstall <ip-dello-show>`.
