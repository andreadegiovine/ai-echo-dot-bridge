#!/bin/bash
# Installa echo-bridge + faster-whisper + Piper in un container Debian 13. Da eseguire come root nel container,
# dalla cartella del repository https://github.com/andreadegiovine/ai-echo-dot-bridge:  bash install.sh
# Variabili opzionali: STT (cohere, parakeet, turbo, qwen, oppure un modello faster-whisper; resta salvata in echo-bridge.env come STT_MODEL),
# STT2: secondo motore insieme al primo (stessi valori, diverso da STT; off lo toglie; resta salvato come STT2_MODEL),
# THREADS (default i core fisici; resta salvata),
# VOICE: serena, ginevra, giulia (quella dell'Alexa originale), kokoro-sara, supertonic-f1 … supertonic-f5, dii, oppure una voce Piper (default it_IT-paola-medium); VOICE_SPEED (es. 1.1).
# VOICE e VOICE_SPEED restano salvate in echo-bridge.env (TTS_VOICE, TTS_SPEED) per gli aggiornamenti.
set -euo pipefail
cd "$(dirname "$0")"
VOICE=${VOICE:-${PIPER_VOICE:-}}
ENV_FILE=/etc/echo-bridge/echo-bridge.env
saved() { [ ! -f $ENV_FILE ] || sed -n "s/^$1=//p" $ENV_FILE | tail -1 | tr -d "\"' \r"; }
STT=${STT:-${WHISPER_MODEL:-$(saved STT_MODEL)}}; STT=${STT:-parakeet}
[[ $STT =~ ^[A-Za-z0-9._/-]+$ ]] || { echo "STT=$STT non valido"; exit 1; }
STT2=${STT2:-$(saved STT2_MODEL)}; STT2=${STT2:-off}
[[ $STT2 =~ ^[A-Za-z0-9._/-]+$ ]] || { echo "STT2=$STT2 non valido"; exit 1; }
[ "$STT2" != "$STT" ] || { echo "STT2 deve essere un motore diverso da STT ($STT), oppure off"; exit 1; }
stt_cmd() {   # stt_cmd <motore>: modulo e parametri
  case $1 in
    cohere)   echo "echobridge.stt_cohere --phrases /etc/echo-bridge/frasi.txt" ;;
    qwen)     echo "echobridge.stt_qwen" ;;
    parakeet) echo "echobridge.stt_server --stt-library sherpa --model sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8" ;;
    turbo)    echo "echobridge.stt_server --stt-library faster-whisper --model deepdml/faster-whisper-large-v3-turbo-ct2 --compute-type int8 --beam-size 5" ;;
    *)        echo "echobridge.stt_server --stt-library faster-whisper --model $1 --compute-type int8 --beam-size 5" ;;
  esac
}
VOICE=${VOICE:-$(saved TTS_VOICE)}; VOICE=${VOICE:-it_IT-paola-medium}
VOICE_SPEED=${VOICE_SPEED:-$(saved TTS_SPEED)}; VOICE_SPEED=${VOICE_SPEED:-1.0}
[[ $VOICE =~ ^(serena|ginevra|giulia|kokoro-sara|supertonic-f[1-5]|dii|[a-z]{2}_[A-Z]{2}-[A-Za-z0-9_]+-[a-z_]+)$ ]] || { echo "VOICE=$VOICE non esiste"; exit 1; }
[[ $VOICE_SPEED =~ ^[0-9]+(\.[0-9]+)?$ ]] && [[ ! $VOICE_SPEED =~ ^0+(\.0+)?$ ]] || { echo "VOICE_SPEED: serve un numero maggiore di 0, es. 1.1"; exit 1; }
# I core fisici, fra quelli dati al container: con quelli logici (due per core) i modelli di solito non vanno più veloci e disturbano il resto
CORES=$(for c in $(taskset -cp $$ | sed 's/.*: //;s/,/ /g'); do seq "${c%-*}" "${c#*-}"; done | while read -r c; do
          cat /sys/devices/system/cpu/cpu"$c"/topology/{physical_package_id,core_id} 2>/dev/null | xargs; done | sort -u | grep -c . || true)
[ "$CORES" -ge 1 ] && [ "$CORES" -le "$(nproc)" ] || CORES=$(nproc)
THREADS=${THREADS:-$(saved THREADS)}; THREADS=${THREADS:-$CORES}
[[ $THREADS =~ ^[1-9][0-9]*$ ]] || { echo "THREADS=$THREADS non valido"; exit 1; }
APP=/opt/echo-bridge

if [ $VOICE = ginevra ]; then
  grep -qw avx2 /proc/cpuinfo || { echo "VOICE=ginevra ha bisogno di un processore con AVX2: usa VOICE=serena"; exit 1; }
  RAM=$(awk '/^MemTotal/{print int($2/1024)}' /proc/meminfo)
  NEED=$([[ "$STT $STT2" == *cohere* ]] && echo 5600 || echo 4600)
  [ "$RAM" -ge $NEED ] || echo "ATTENZIONE: $RAM MB di RAM sono pochi per ginevra con STT=$STT: portane almeno 6144 al container (su Proxmox: pct set <CTID> --memory 6144)"
fi

echo "==> Pacchetti di sistema"
apt-get update
apt-get install -y python3 python3-venv python3-dev build-essential ca-certificates curl netcat-openbsd ffmpeg
[ $VOICE != giulia ] || apt-get install -y --no-install-recommends qemu-user       # il suo motore è per ARM

echo "==> Utente di servizio"
id echobridge >/dev/null 2>&1 || useradd --system --home-dir $APP --shell /usr/sbin/nologin echobridge

echo "==> Ambiente Python"
mkdir -p $APP /var/lib/echo-bridge/{whisper,piper,voci,isolamento,state} /etc/echo-bridge
python3 -m venv $APP/venv
$APP/venv/bin/pip install --upgrade pip
$APP/venv/bin/pip install -r requirements.txt
[[ "$STT $STT2" != *qwen* ]] || $APP/venv/bin/pip install -r requirements-qwen.txt
rm -rf $APP/echobridge $APP/echo_bridge.py
cp -r echobridge $APP/
install -m 755 selftest.py $APP/
[ -f /etc/echo-bridge/echo-bridge.env ] || install -m 640 echo-bridge.env /etc/echo-bridge/echo-bridge.env
F=/etc/echo-bridge/frasi.txt                                 # si aggiorna da solo, se è ancora una versione della repo e non l'hai modificato
if [ ! -f $F ] || git log --format= --raw --no-abbrev -- frasi.txt 2>/dev/null | grep -q "$(git hash-object $F 2>/dev/null || echo no)"; then
    install -m 644 frasi.txt $F
elif ! cmp -s frasi.txt $F; then echo "    $F è modificato: lo lascio com'è. Le frasi nuove sono in $PWD/frasi.txt"; fi
chown -R echobridge:echobridge $APP /var/lib/echo-bridge
chgrp echobridge /etc/echo-bridge/echo-bridge.env

echo "==> Servizi systemd"
for kv in "TTS_VOICE=$VOICE" "TTS_SPEED=$VOICE_SPEED" "STT_MODEL=$STT" "STT2_MODEL=$STT2" "STT2_URI=$([ $STT2 = off ] || echo tcp://127.0.0.1:10301)"; do
  if grep -q "^${kv%%=*}=" $ENV_FILE; then sed -i "s|^${kv%%=*}=.*|$kv|" $ENV_FILE; else echo "$kv" >> $ENV_FILE; fi
done
[ "$THREADS" = "$CORES" ] && sed -i '/^THREADS=/d' $ENV_FILE || { sed -i '/^THREADS=/d' $ENV_FILE; echo "THREADS=$THREADS" >> $ENV_FILE; }
sed -i 's/^LLM_TIMEOUT=120$/LLM_TIMEOUT=300/' $ENV_FILE               # il valore di prima, troppo poco per i tool lunghi
for k in WYO_WHISPER_INITIAL_PROMPT STT_VOCABULARY VAD_RANGE_DB VOICE_ISOLATION TTS_STYLE TOOLS_MCP_URL TOOLS_MCP_KEY; do grep -q "^$k=" $ENV_FILE || grep "^$k=" echo-bridge.env >> $ENV_FILE; done
case $VOICE in
  serena|ginevra|giulia|kokoro-sara|supertonic-f[1-5]|dii)
    TTS_CMD="echobridge.tts_server --voice $VOICE --speed $VOICE_SPEED --threads $THREADS --data-dir /var/lib/echo-bridge/voci" ;;
  *)
    TTS_CMD="wyoming_piper --voice $VOICE --length-scale $(awk "BEGIN{print 1/$VOICE_SPEED}") --data-dir /var/lib/echo-bridge/piper" ;;
esac
# se un servizio resta bloccato systemd lo riavvia (echobridge/watchdog.py); STT e TTS lasciano passare il bridge, che ha musica e microfono
CALM="NotifyAccess=main
LimitCORE=0
Nice=5"
stt_service() {   # stt_service <servizio> <porta> <motore>
cat > /etc/systemd/system/$1.service <<EOF
[Unit]
Description=Wyoming STT ($3)
After=network-online.target
Wants=network-online.target

[Service]
User=echobridge
EnvironmentFile=/etc/echo-bridge/echo-bridge.env
WorkingDirectory=$APP
ExecStart=$APP/venv/bin/python -m $(stt_cmd $3) --language it \\
  --uri tcp://127.0.0.1:$2 --cpu-threads $THREADS --data-dir /var/lib/echo-bridge/whisper
$CALM
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
}
stt_service wyoming-whisper 10300 $STT
SERVICES="wyoming-whisper wyoming-piper" PORTS="10300 10200"
if [ $STT2 != off ]; then
  stt_service wyoming-whisper2 10301 $STT2
  SERVICES="$SERVICES wyoming-whisper2" PORTS="$PORTS 10301"
elif [ -f /etc/systemd/system/wyoming-whisper2.service ]; then
  systemctl disable --now wyoming-whisper2
  rm /etc/systemd/system/wyoming-whisper2.service
fi

cat > /etc/systemd/system/wyoming-piper.service <<EOF
[Unit]
Description=Wyoming TTS ($VOICE)
After=network-online.target
Wants=network-online.target

[Service]
User=echobridge
EnvironmentFile=/etc/echo-bridge/echo-bridge.env
ExecStart=$APP/venv/bin/python -m $TTS_CMD --uri tcp://127.0.0.1:10200
WorkingDirectory=$APP
$CALM
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/echo-bridge.service <<EOF
[Unit]
Description=Echo Dot (hassmic) <-> agente locale
After=network-online.target wyoming-whisper.service wyoming-piper.service
Wants=network-online.target wyoming-whisper.service wyoming-piper.service

[Service]
User=echobridge
EnvironmentFile=/etc/echo-bridge/echo-bridge.env
WorkingDirectory=$APP
ExecStart=$APP/venv/bin/python -m echobridge
KillMode=mixed
NotifyAccess=main
LimitCORE=0
CPUWeight=400
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable $SERVICES
STARTED=$(date +%s)
systemctl restart $SERVICES          # anche in aggiornamento: nuovi modelli e versioni
echo "==> Attendo che STT e TTS scarichino i modelli e siano pronti (prima volta: qualche minuto)"
for port in $PORTS; do
  for i in $(seq 1 240); do nc -z 127.0.0.1 $port && break; sleep 5; done
  nc -z 127.0.0.1 $port && echo "    porta $port pronta" || echo "    porta $port NON pronta: journalctl$(printf " -u %s" $SERVICES)"
done
[[ ! $VOICE =~ ^(ginevra|giulia)$ ]] || journalctl -u wyoming-piper --since "@$STARTED" -o cat | grep -oE "$VOICE(: comincia| non disponibile).*" | tail -1 | sed 's/^/    /' || true
if systemctl is-active --quiet echo-bridge; then systemctl restart echo-bridge; echo "==> echo-bridge riavviato"; fi
echo
echo "Fatto. Ora:"
echo "  1. nano /etc/echo-bridge/echo-bridge.env   (ECHO_HOSTS e LLM_URL; per i nuovi parametri confronta con echo-bridge.env del repository)"
echo "  2. systemctl enable --now echo-bridge"
echo "  3. journalctl -fu echo-bridge"
