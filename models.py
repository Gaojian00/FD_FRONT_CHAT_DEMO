"""Qwen3 streaming ASR and Front V4 WebSocket clients."""
import asyncio
import json
import os
import time

import websockets

GATEWAY = "ws://llm.gk-public.prod.duiopen.com/proxy/v1/chat/completions"
ASR_URL = os.getenv("ASR_WS_URL", GATEWAY + "/realtime")
FRONT_URL = os.getenv("FRONT_WS_URL", GATEWAY + "/front/stream")


def connect(url, **options):
    return websockets.connect(url, open_timeout=10, close_timeout=2, max_size=2**21, **options)


async def send(ws, event):
    await ws.send(json.dumps(event, ensure_ascii=False))


async def receive(ws, *, check_error=True):
    event = json.loads(await asyncio.wait_for(ws.recv(), 45))
    if check_error and event["type"] == "error":
        raise RuntimeError(str(event.get("error") or event.get("message") or event))
    return event


async def transcribe(audio, on_text, on_audio):
    """Stream PCM as it arrives, concurrently consume revisable text."""
    async with connect(ASR_URL) as ws:
        if (await receive(ws))["type"] != "session.created":
            raise RuntimeError("ASR 会话握手失败")
        await send(ws, dict(type="session.start", sample_rate=16000,
                            channels=1, audio_format="pcm_s16le"))
        if (await receive(ws))["type"] != "session.started":
            raise RuntimeError("ASR 未接受 PCM16 格式")

        async def upload():
            while True:
                chunk = await audio.get()
                if chunk is None:
                    await send(ws, {"type": "session.finish"})
                    return
                on_audio(chunk)
                await ws.send(chunk)

        async def read_text():
            while True:
                event = await receive(ws)
                if event["type"] in ("transcription.partial", "transcription.done"):
                    final = event["type"] == "transcription.done"
                    await on_text(event.get("text", "").strip(), final, event.get("audio_processed_seconds"))
                    if final:
                        return

        tasks = [asyncio.create_task(upload()), asyncio.create_task(read_text())]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


class FrameRejected(RuntimeError):
    """The upstream rejected an update before accepting its transcript."""


class Front:
    def __init__(self, ws, step_base):
        self.ws = ws
        self.text = ""
        self.step = self.step_base = step_base
        self.version = 0
        self.closed_turn = False
        self.pending = None
        self.events = asyncio.Queue()
        self.reader = asyncio.create_task(self._read())

    @classmethod
    async def open(cls, history, step_base=0, *, narration=False):
        ws = await connect(FRONT_URL, extra_headers={} if narration else {"X-Front-Profile": "fd-demo"})
        try:
            await send(ws, dict(type="reset", history=history[-6:]))
            if (await receive(ws))["type"] != "reset":
                raise RuntimeError("前台模型会话重置失败")
            return cls(ws, step_base)
        except BaseException:
            await ws.close()
            raise

    async def _read(self):
        try:
            async for raw in self.ws:
                arrived = time.monotonic()
                event = json.loads(raw)
                wire_step = event.get("step")
                kind = event["type"]
                if self.pending and self.pending[0] == wire_step:
                    receipt = self.pending[1]
                    if not receipt.done():
                        if kind == "accepted":
                            receipt.set_result(None)
                            continue
                        if kind in ("dropped", "error"):
                            receipt.set_exception(FrameRejected(event.get("error") or event.get("reason") or kind))
                            continue
                if kind == "final" and event.get("committed") and event.get("state") == "complete":
                    self.closed_turn = True
                if isinstance(wire_step, int):
                    event["step"] = self.step_base + wire_step
                # Timeout tickets remain in the upstream connection's numbering.
                self.events.put_nowait((event, arrived))
            raise RuntimeError("前台连接已关闭")
        except Exception as exc:
            if self.pending and not self.pending[1].done():
                self.pending[1].set_exception(exc)
            self.events.put_nowait((None, exc))

    async def next_event(self):
        event, value = await self.events.get()
        if event is None:
            raise value
        return event, value

    async def close(self):
        self.reader.cancel()
        await asyncio.gather(self.reader, return_exceptions=True)
        await self.ws.close()

    async def update(self, text, event, **extra):
        if self.closed_turn:
            raise FrameRejected("closed turn")
        common = 0
        for old, new in zip(self.text, text):
            if old != new:
                break
            common += 1
        version = self.version + int(self.text != text)
        wire_step = self.step - self.step_base + 1
        packet = json.dumps(dict(type="update", step=wire_step, asr_version=version, event=event,
                                 replace_from=common, delta=text[common:], **extra), ensure_ascii=False)
        receipt = asyncio.get_running_loop().create_future()
        self.pending = (wire_step, receipt)
        try:
            sent = time.monotonic()
            await self.ws.send(packet)
            await asyncio.wait_for(receipt, 15)
        finally:
            self.pending = None
        self.text = text
        self.version = version
        self.step += 1
        return self.step, sent


async def generate_chat(history, question, on_frame, on_event):
    """Generate a spoken answer in an independent V4 session."""
    front = await Front.open(history, narration=True)
    try:
        for kind in ("asr", "pause"):
            step, sent = await front.update(question, kind)
            await on_frame(step, kind, sent)
        while True:
            event, arrived = await front.next_event()
            await on_event(event, arrived)
            if event.get("step") != step:
                continue
            if event["type"] in ("error", "dropped"):
                raise RuntimeError("前台回复生成失败：" + str(event.get("error") or event.get("reason")))
            if event["type"] == "final":
                break
        if (event.get("committed") and event.get("route") == "chat" and
                event.get("state") == "complete" and event.get("nlg", "").strip()):
            return event["nlg"].strip()
        raise RuntimeError("前台未返回聊天回复（%s / %s）" %
                           (event.get("state"), event.get("route")))
    finally:
        await front.close()
