"""Volcengine bidirectional TTS. Only the backend opens authenticated connections."""
import asyncio
import json
import os
import time
import uuid
from contextlib import suppress
from pathlib import Path

import websockets

from vendor import volc_protocol as wire

URL = "wss://openspeech.bytedance.com/api/v3/tts/bidirection"
RESOURCE = "seed-tts-2.0"
SPEAKER = os.getenv("VOLC_TTS_SPEAKER", "zh_female_vv_uranus_bigtts")
RATE = 24000
KEY_FILE = Path(__file__).resolve().parent / ".runtime/secrets/volc_tts_api_key"
Event = wire.EventType


async def synthesize(text_queue, on_audio, on_submit):
    key = os.getenv("VOLC_TTS_API_KEY") or (KEY_FILE.read_text().strip() if KEY_FILE.is_file() else "")
    if not key:
        raise RuntimeError("缺少火山 TTS API Key")
    headers = {"X-Api-Key": key, "X-Api-Resource-Id": RESOURCE,
               "X-Api-Connect-Id": str(uuid.uuid4())}
    sid = str(uuid.uuid4())
    params = {"speaker": SPEAKER, "audio_params": {"format": "pcm", "sample_rate": RATE}}

    def payload(event, fields):
        return json.dumps({"event": int(event), "namespace": "BidirectionalTTS",
                           "req_params": fields}, ensure_ascii=False).encode()

    async with websockets.connect(URL, extra_headers=headers, open_timeout=8, close_timeout=1,
                                  max_size=4*1024*1024) as ws:
        async def receive():
            msg = await asyncio.wait_for(wire.receive_message(ws), 40)
            if msg.type == wire.MsgType.Error or msg.event in (Event.ConnectionFailed, Event.SessionFailed):
                detail = msg.payload.decode(errors="replace")[:350]
                raise RuntimeError(f"火山 TTS {msg.event} ({msg.error_code}) {detail}")
            if msg.session_id and msg.session_id != sid:
                raise RuntimeError("火山 TTS 会话 ID 不匹配")
            return msg

        async def expect(event):
            if (await receive()).event != event:
                raise RuntimeError(f"火山 TTS 未返回 {event}")

        async def upload():
            first = True
            while True:
                text = await text_queue.get()
                if text is None:
                    await wire.finish_session(ws, sid)
                    return
                if first:
                    on_submit(time.monotonic())
                    first = False
                await wire.task_request(ws, payload(Event.TaskRequest, {"text": text}), sid)

        async def download():
            got_audio = False
            while True:
                msg = await receive()
                if msg.event == Event.TTSResponse and msg.type == wire.MsgType.AudioOnlyServer and msg.payload:
                    await on_audio(msg.payload)
                    got_audio = True
                if msg.event == Event.SessionFinished:
                    if not got_audio:
                        raise RuntimeError("火山 TTS 会话结束但未返回音频")
                    return
                if msg.event == Event.SessionCanceled:
                    raise RuntimeError("火山 TTS 会话被取消")

        await wire.start_connection(ws)
        await expect(Event.ConnectionStarted)
        await wire.start_session(ws, payload(Event.StartSession, params), sid)
        await expect(Event.SessionStarted)
        tasks = [asyncio.create_task(upload()), asyncio.create_task(download())]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            with suppress(Exception):
                await asyncio.wait_for(wire.cancel_session(ws, sid), 1)
            raise
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        await wire.finish_connection(ws)
        await expect(Event.ConnectionFinished)


class Synthesis:
    """One client session. A model revision can retire its own speculative audio."""
    def __init__(self, emit, send_audio, on_timing):
        self.emit = emit
        self.send_audio = send_audio
        self.on_timing = on_timing
        self.enabled = False
        self.pending = {}
        self.tasks = {}
        self.serial = 0

    async def append(self, turn, step, text, *, finalized=False):
        if not self.enabled or not text:
            return
        key = (turn, step)
        stream = self.pending.get(key)
        if stream is None:
            self.serial += 1
            stream = self.pending[key] = SpeechStream(self.serial)
            meta = dict(turn=turn, step=step, stream=stream.id)
            started = time.monotonic()
            first_packet = True
            self.on_timing(key, "tts_open", stream.id, started, text, finalized)
            await self.emit("tts_open", sample_rate=RATE, **meta)

            def submitted(at):
                self.on_timing(key, "tts_submit", stream.id, at)

            async def send_chunk(data):
                nonlocal first_packet
                if first_packet:
                    received = time.monotonic()
                    self.on_timing(key, "tts_first_packet", stream.id, received)
                    elapsed_ms = round((received - started) * 1000, 1)
                    first_packet = False
                    await self.emit("tts_first_packet", ms=elapsed_ms, **meta)
                await self.send_audio(stream.id.to_bytes(4, "big") + data)

            async def run():
                try:
                    await synthesize(stream.queue, send_chunk, submitted)
                    self.on_timing(key, "tts_end", stream.id, time.monotonic())
                    await self.emit("tts_end", **meta)
                except Exception as exc:
                    self.on_timing(key, "tts_error", stream.id, time.monotonic())
                    await self.emit("tts_error", message=str(exc) or type(exc).__name__, **meta)

            task = asyncio.create_task(run())
            self.tasks[stream.id] = task
            task.add_done_callback(lambda done: self._finished(stream.id, done))
        stream.text += text
        stream.queue.put_nowait(text)

    def _finished(self, stream_id, task):
        self.tasks.pop(stream_id, None)
        # A browser disconnect can race the final WebSocket notification.
        if not task.cancelled():
            task.exception()

    async def commit(self, turn, step, final):
        if not self.enabled:
            return None
        key = (turn, step)
        stream = self.pending.get(key)
        if stream and not final.startswith(stream.text):
            await self.discard(turn, step)
            stream = None
        await self.append(turn, step, final[len(stream.text):] if stream else final, finalized=True)
        stream = self.pending.pop(key, None)
        if stream:
            stream.queue.put_nowait(None)
            return stream.id
        return None

    def cancel(self, stream_id):
        task = self.tasks.get(stream_id)
        if task:
            task.cancel()

    async def discard(self, turn, step):
        stream = self.pending.pop((turn, step), None)
        if stream:
            self.cancel(stream.id)
            self.on_timing((turn, step), "tts_discard", stream.id, time.monotonic())
            await self.emit("tts_discard", turn=turn, step=step, stream=stream.id)

    def mute(self):
        self.enabled = False
        self.pending.clear()
        for task in self.tasks.values():
            task.cancel()

    async def close(self):
        self.mute()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)


class SpeechStream:
    def __init__(self, stream_id):
        self.id = stream_id
        self.text = ""
        self.queue = asyncio.Queue()
