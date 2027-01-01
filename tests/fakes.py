#!/usr/bin/env python3
"""Server finti per il test: STT (Wyoming), TTS (Wyoming), agente (OpenAI SSE). Registra cosa riceve in fakes.log."""
import asyncio, json, os, sys
from wyoming.asr import Transcribe, Transcript
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.info import Describe, Info
from wyoming.server import AsyncEventHandler, AsyncServer
from wyoming.tts import Synthesize

LOG = open(sys.argv[1], "a", buffering=1)
SLOW = float(sys.argv[2]) if len(sys.argv) > 2 else 0.0      # secondi prima della prima parola dell'agente
MODE = sys.argv[3] if len(sys.argv) > 3 else ""             # "followup": solo la prima risposta finisce con una domanda
CALLS = [0]
NOISE = os.environ.get("FAKE_NOISE") == "1"                 # la seconda trascrizione è vuota (rumore), la domanda non è in fondo
HEARD = [0]
RATE = int(os.environ.get("FAKE_RATE", 22050))               # frequenza della voce
WRONG = os.environ.get("FAKE_WRONG", "")                     # chi non va: stt-hang, stt-die, tts-hang, tts-die, llm-400, llm-sse
SAYS = [x for x in os.environ.get("FAKE_SAYS", "").split("|") if x]      # le risposte dell'agente, una per richiesta
TOOL = float(os.environ.get("FAKE_TOOL", 0))                 # secondi di silenzio dopo "Cerco sul web.", come un tool lungo


class Stt(AsyncEventHandler):
    n = 0
    async def handle_event(self, ev):
        if Describe.is_type(ev.type):
            await self.write_event(Info().event())
        if AudioStop.is_type(ev.type) and WRONG.startswith("stt"):
            await asyncio.sleep(300 if WRONG == "stt-hang" else 0)
            return False
        if AudioChunk.is_type(ev.type):
            self.n += len(ev.payload)
        elif Transcribe.is_type(ev.type):
            t = Transcribe.from_event(ev)
            LOG.write(f"stt: transcribe lang={t.language}\n")
            if t.context and t.context.get("usual"):
                LOG.write(f"stt: frasi di casa {t.context['usual']}\n")
            if t.context and t.context.get("titles"):
                LOG.write(f"stt: titoli {t.context['titles']}\n")
        elif AudioStop.is_type(ev.type):
            LOG.write(f"stt: {self.n} bytes ({self.n / 32000:.2f} s)\n")
            HEARD[0] += 1
            said = os.environ.get("FAKE_HEARD", "Alexa, che tempo fa domani?").split("|")       # una per richiesta, con "~sicurezza~frase di casa"
            text, sure, maybe = (said[min(HEARD[0], len(said)) - 1].split("~") + ["", ""])[:3]
            ev = Transcript(text="" if NOISE and HEARD[0] == 2 else text).event()
            if sure:
                ev.data.update(confidence=float(sure), maybe=maybe)
            await self.write_event(ev)
            return False
        return True


class Tts(AsyncEventHandler):
    async def handle_event(self, ev):
        if Describe.is_type(ev.type):
            await self.write_event(Info().event())
        if Synthesize.is_type(ev.type) and WRONG.startswith("tts"):
            await asyncio.sleep(300 if WRONG == "tts-hang" else 0)
            return False
        if Synthesize.is_type(ev.type):
            s = Synthesize.from_event(ev)
            LOG.write(f"tts: {s.text!r} voice={s.voice.name if s.voice else None}\n")
            await self.write_event(AudioStart(rate=RATE, width=2, channels=1).event())
            for _ in range(max(1, len(s.text) // 10)):                     # ~0.1 s di audio ogni 10 caratteri
                await self.write_event(AudioChunk(rate=RATE, width=2, channels=1, audio=b"\x10\x00" * 2205).event())
            await self.write_event(AudioStop().event())
            return False
        return True


async def llm(reader, writer):
    try:
        head = await reader.readuntil(b"\r\n\r\n")
    except asyncio.IncompleteReadError:                           # il controllo di /healthz: si collega e basta
        writer.close()
        return
    if head.startswith(b"DELETE"):
        LOG.write(f"llm: {head.split(b' HTTP')[0].decode()}\n")
        writer.write(b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n"); await writer.drain(); writer.close()
        return
    length = int([l for l in head.decode().split("\r\n") if l.lower().startswith("content-length")][0].split(":")[1])
    chat = next((l.split(":", 1)[1].strip() for l in head.decode().split("\r\n") if l.lower().startswith("x-openwebui-chat-id:")), "")
    body = json.loads(await reader.readexactly(length))
    LOG.write(f"llm: messages={json.dumps(body['messages'], ensure_ascii=False)} stream={body['stream']}\n")
    LOG.write(f"chat-id: {chat}\n")
    if WRONG == "llm-400":
        b = b'{"error":{"code":400,"message":"the request exceeds the available context size","type":"exceed_context_size_error"}}'
        writer.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % len(b) + b); await writer.drain(); writer.close()
        return
    writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n")
    try:
        await writer.drain()
        await asyncio.wait_for(reader.read(1), SLOW or 0.001)     # il tool lavora; EOF: il client ha chiuso, come in llama.cpp
        LOG.write("llm: interrotta dal client\n"); writer.close()
        return
    except asyncio.TimeoutError:
        pass
    if WRONG == "llm-sse":
        writer.write(b'data: {"error":{"code":500,"message":"tool andato male"}}\n\n'); await writer.drain(); writer.close()
        return
    if TOOL:
        writer.write(f"data: {json.dumps({'choices': [{'delta': {'content': 'Cerco sul web. '}}]})}\n\n".encode())
        await writer.drain()
        try:
            await asyncio.wait_for(reader.read(1), TOOL)
            LOG.write("llm: interrotta dal client\n"); writer.close()
            return
        except asyncio.TimeoutError:
            pass
    CALLS[0] += 1
    pieces = ["<think>devo usare lo strumento meteo</think>", "Domani a Roma ", "**sole** e 22 gradi. ", "Ti serve", " altro?"]
    if NOISE:
        pieces += [" Posso anche ", "avvisarti."]
    if MODE == "followup" and CALLS[0] > 1:
        pieces = ["Va bene, ", "a dopo."]
    if SAYS:
        pieces = [SAYS[min(CALLS[0], len(SAYS)) - 1]]
    for piece in pieces:
        writer.write(f"data: {json.dumps({'choices': [{'delta': {'content': piece}}]})}\n\n".encode())
        await writer.drain(); await asyncio.sleep(0.05)
    writer.write(b"data: [DONE]\n\n"); await writer.drain(); writer.close()


async def main():
    stt = AsyncServer.from_uri("tcp://127.0.0.1:10300")
    tts = AsyncServer.from_uri("tcp://127.0.0.1:10200")
    http = await asyncio.start_server(llm, "127.0.0.1", 18080)
    await asyncio.gather(stt.run(lambda r, w: Stt(r, w)), tts.run(lambda r, w: Tts(r, w)), http.serve_forever())

asyncio.run(main())
