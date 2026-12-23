#!/bin/bash
# Installa echo-bridge + faster-whisper + Piper in un container Debian 13. Da eseguire come root nel container,
# dalla cartella del repository https://github.com/andreadegiovine/ai-echo-dot-bridge:  bash install.sh
# Variabili opzionali: STT (parakeet, turbo, qwen, oppure un modello faster-whisper; resta salvata in echo-bridge.env come STT_MODEL),
# THREADS (default nproc; resta salvata),
# VOICE: serena, kokoro-sara, supertonic-f1 … supertonic-f5, dii, oppure una voce Piper (default it_IT-paola-medium); VOICE_SPEED (es. 1.1).
# VOICE e VOICE_SPEED restano salvate in echo-bridge.env (TTS_VOICE, TTS_SPEED) per gli aggiornamenti.
set -euo pipefail
cd "$(dirname "$0")"
VOICE=${VOICE:-${PIPER_VOICE:-}}
ENV_FILE=/etc/echo-bridge/echo-bridge.env
saved() { [ ! -f $ENV_FILE ] || sed -n "s/^$1=//p" $ENV_FILE | tail -1 | tr -d "\"' \r"; }
STT=${STT:-${WHISPER_MODEL:-$(saved STT_MODEL)}}; STT=${STT:-parakeet}
[[ $STT =~ ^[A-Za-z0-9._/-]+$ ]] || { echo "STT=$STT non valido"; exit 1; }
case $STT in
  qwen)     STT_ARGS="" ;;
  parakeet) STT_ARGS="--stt-library sherpa --model sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8" ;;
  turbo)    STT_ARGS="--stt-library faster-whisper --model deepdml/faster-whisper-large-v3-turbo-ct2 --compute-type int8 --beam-size 5" ;;
  *)        STT_ARGS="--stt-library faster-whisper --model $STT --compute-type int8 --beam-size 5" ;;
esac
VOICE=${VOICE:-$(saved TTS_VOICE)}; VOICE=${VOICE:-it_IT-paola-medium}
VOICE_SPEED=${VOICE_SPEED:-$(saved TTS_SPEED)}; VOICE_SPEED=${VOICE_SPEED:-1.0}
[[ $VOICE =~ ^(serena|kokoro-sara|supertonic-f[1-5]|dii|[a-z]{2}_[A-Z]{2}-[A-Za-z0-9_]+-[a-z_]+)$ ]] || { echo "VOICE=$VOICE non esiste"; exit 1; }
[[ $VOICE_SPEED =~ ^[0-9]+(\.[0-9]+)?$ ]] && [[ ! $VOICE_SPEED =~ ^0+(\.0+)?$ ]] || { echo "VOICE_SPEED: serve un numero maggiore di 0, es. 1.1"; exit 1; }
THREADS=${THREADS:-$(saved THREADS)}; THREADS=${THREADS:-$(nproc)}
[[ $THREADS =~ ^[1-9][0-9]*$ ]] || { echo "THREADS=$THREADS non valido"; exit 1; }
APP=/opt/echo-bridge

echo "==> Pacchetti di sistema"
apt-get update
apt-get install -y python3 python3-venv python3-dev build-essential ca-certificates curl netcat-openbsd ffmpeg

echo "==> Utente di servizio"
id echobridge >/dev/null 2>&1 || useradd --system --home-dir $APP --shell /usr/sbin/nologin echobridge

echo "==> Ambiente Python"
mkdir -p $APP /var/lib/echo-bridge/{whisper,piper,voci,state} /etc/echo-bridge
python3 -m venv $APP/venv
$APP/venv/bin/pip install --upgrade pip
$APP/venv/bin/pip install -r requirements.txt
[ "$STT" != qwen ] || $APP/venv/bin/pip install -r requirements-qwen.txt
rm -rf $APP/echobridge $APP/echo_bridge.py
cp -r echobridge $APP/
install -m 755 selftest.py $APP/
[ -f /etc/echo-bridge/echo-bridge.env ] || install -m 640 echo-bridge.env /etc/echo-bridge/echo-bridge.env
chown -R echobridge:echobridge $APP /var/lib/echo-bridge
chgrp echobridge /etc/echo-bridge/echo-bridge.env

echo "==> Servizi systemd"
for kv in "TTS_VOICE=$VOICE" "TTS_SPEED=$VOICE_SPEED" "STT_MODEL=$STT"; do
  if grep -q "^${kv%%=*}=" $ENV_FILE; then sed -i "s|^${kv%%=*}=.*|$kv|" $ENV_FILE; else echo "$kv" >> $ENV_FILE; fi
done
[ "$THREADS" = "$(nproc)" ] && sed -i '/^THREADS=/d' $ENV_FILE || { sed -i '/^THREADS=/d' $ENV_FILE; echo "THREADS=$THREADS" >> $ENV_FILE; }
for k in WYO_WHISPER_INITIAL_PROMPT STT_VOCABULARY; do grep -q "^$k=" $ENV_FILE || grep "^$k=" echo-bridge.env >> $ENV_FILE; done
STT_SERVER=stt_server
[ "$STT" != qwen ] || STT_SERVER=stt_qwen
case $VOICE in
  serena|kokoro-sara|supertonic-f[1-5]|dii)
    TTS_CMD="echobridge.tts_server --voice $VOICE --speed $VOICE_SPEED --threads $THREADS --data-dir /var/lib/echo-bridge/voci" ;;
  *)
    TTS_CMD="wyoming_piper --voice $VOICE --length-scale $(awk "BEGIN{print 1/$VOICE_SPEED}") --data-dir /var/lib/echo-bridge/piper" ;;
esac
cat > /etc/systemd/system/wyoming-whisper.service <<EOF
[Unit]
Description=Wyoming STT (Parakeet, Whisper o Qwen3-ASR)
After=network-online.target
Wants=network-online.target

[Service]
User=echobridge
EnvironmentFile=/etc/echo-bridge/echo-bridge.env
WorkingDirectory=$APP
ExecStart=$APP/venv/bin/python -m echobridge.$STT_SERVER --uri tcp://127.0.0.1:10300 \\
  $STT_ARGS --language it \\
  --cpu-threads $THREADS --data-dir /var/lib/echo-bridge/whisper
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/wyoming-piper.service <<EOF
[Unit]
Description=Wyoming TTS (Piper, Kokoro o Supertonic)
After=network-online.target
Wants=network-online.target

[Service]
User=echobridge
ExecStart=$APP/venv/bin/python -m $TTS_CMD --uri tcp://127.0.0.1:10200
WorkingDirectory=$APP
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
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable wyoming-whisper wyoming-piper
systemctl restart wyoming-whisper wyoming-piper          # anche in aggiornamento: nuovi modelli e versioni
echo "==> Attendo che STT e TTS scarichino i modelli e siano pronti (prima volta: qualche minuto)"
for port in 10300 10200; do
  for i in $(seq 1 120); do nc -z 127.0.0.1 $port && break; sleep 5; done
  nc -z 127.0.0.1 $port && echo "    porta $port pronta" || echo "    porta $port NON pronta: journalctl -u wyoming-whisper -u wyoming-piper"
done
if systemctl is-active --quiet echo-bridge; then systemctl restart echo-bridge; echo "==> echo-bridge riavviato"; fi
echo
echo "Fatto. Ora:"
echo "  1. nano /etc/echo-bridge/echo-bridge.env   (ECHO_HOSTS e LLM_URL; per i nuovi parametri confronta con echo-bridge.env del repository)"
echo "  2. systemctl enable --now echo-bridge"
echo "  3. journalctl -fu echo-bridge"
