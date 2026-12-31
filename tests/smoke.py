"""Replay a synthetic spoken request through the same WebSocket as the browser."""
import argparse
import asyncio
import json
import time
import wave
from pathlib import Path

import websockets


async def sync_clock(ws):
    start = time.monotonic() * 1000
    await ws.send(json.dumps(dict(type="clock_ping", sent=start)))
    pong = json.loads(await ws.recv())
    end = time.monotonic() * 1000
    assert pong["type"] == "clock_pong" and pong["sent"] == start
    return pong["server_ms"] - (start + end) / 2, (end - start) / 2


async def upload(ws, filename, clock):
    with wave.open(str(Path(__file__).with_name(filename))) as audio:
        assert audio.getparams()[:3] == (1, 2, 16000)
        start = time.monotonic()
        await ws.send(json.dumps(dict(type="audio_clock", start_ms=start * 1000 + clock[0],
                                      uncertainty_ms=clock[1])))
        while pcm := audio.readframes(640):
            await asyncio.sleep(max(0, start + audio.tell() / 16000 - time.monotonic()))
            await ws.send(pcm)


class Trace:
    def __init__(self):
        self.frames = {}
        self.ttft = {}
        self.chunks = {}
        self.first_audio = set()
        self.ended = set()
        self.committed = {}
        self.word_latencies = {}

    def receive(self, raw):
        if isinstance(raw, bytes):
            stream = int.from_bytes(raw[:4], "big")
            assert stream in self.chunks and stream in self.first_audio and len(raw) > 4
            self.chunks[stream] += 1
            return {}
        e = json.loads(raw)
        kind = e["type"]
        key = (e.get("turn"), e.get("scope", "input"), e.get("step"))
        if e.get("scope") in ("nlg", "chat_nlg"):
            assert (e["turn"], "input", e["source_step"]) in self.frames, e
        if kind == "frame":
            if e.get("scope"):
                assert not e["text"], "Internal prompt was sent as a transcript"
            self.frames[key] = e["text"]
        if kind == "timing":
            assert key in self.frames and key not in self.ttft
            assert e["stage"] == "llm_ttft" and e["ms"] >= 0, e
            self.ttft[key] = e["ms"]
        if kind == "label" and e["status"] == "state":
            assert key in self.ttft
        if kind == "word_latency":
            assert key in self.ttft and "scope" not in e
            for word in e["words"]:
                if "ms" in word:
                    assert word["ms"] >= 0
                    assert abs(e["state_mono_ms"] - word["end_mono_ms"] - word["ms"]) < 0.2
                    if e["final"]:
                        self.word_latencies.setdefault(key, []).append((word["text"], word["ms"]))
        if kind == "tts_open":
            assert e["sample_rate"] == 24000
            self.chunks[e["stream"]] = 0
        if kind == "tts_first_packet":
            assert e["stream"] in self.chunks and e["stream"] not in self.first_audio and e["ms"] >= 0
            self.first_audio.add(e["stream"])
        if kind == "tts_end":
            assert self.chunks[e["stream"]] > 0
            self.ended.add(e["stream"])
        if kind == "reply":
            assert (e["turn"], "input", e["step"]) in self.frames, e
            assert e["stream"] in self.chunks, e
            self.committed[e["turn"]] = e["stream"]
        if kind in ("turn_error", "tts_error", "error"):
            raise RuntimeError(e)
        return e

    def done(self, turns):
        return set(self.committed) == turns and set(self.committed.values()) <= self.ended


async def check(url):
    async with websockets.connect(url, open_timeout=8) as ws:
        assert json.loads(await ws.recv())["type"] == "ready"
        clock = await sync_clock(ws)
        sender = asyncio.create_task(upload(ws, "rear-right-window.wav", clock))
        trace = Trace()
        await ws.send(json.dumps({"type": "tts", "enabled": True}))
        labels = []
        call = receipt = None
        try:
            async for raw in ws:
                e = trace.receive(raw)
                kind = e.get("type")
                if kind == "label" and e["status"] == "final" and "scope" not in e:
                    labels.append(e["state"])
                if kind == "call":
                    assert call is None
                    call = e
                    assert call["call"] == {
                        "name": "controlCarWindow",
                        "arguments": {"action": "OPEN", "position": "REAR_RIGHT"},
                    }, call
                if kind == "receipt":
                    receipt = e
                    for key in ("turn", "session_id", "call_id", "step", "generation", "asr_version"):
                        assert receipt[key] == call[key]
                    assert receipt["code"] == 0
                    print("模拟执行回执", receipt["code"])
                if kind == "reply":
                    assert receipt and e["turn"] == receipt["turn"] and e["text"].strip()
                    assert "incomplete" in labels and "complete" in labels
                    print("V4 确认语", e["text"])
                if trace.done({1}) and trace.word_latencies:
                    print("逐字到同帧状态 (ms)", trace.word_latencies)
                    print("逐帧 TTFT (ms)", trace.ttft, "PCM 包数", trace.chunks)
                    await ws.send(json.dumps({"type": "stop"}))
                    return
            raise RuntimeError("会话在收到模型确认语前关闭")
        finally:
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)


async def check_overlap(url):
    """Send a second request on the same socket as soon as the first is delegated."""
    async with websockets.connect(url, open_timeout=8) as ws:
        ready = json.loads(await ws.recv())
        assert ready["type"] == "ready"
        print("会话", ready["session"], flush=True)
        clock = await sync_clock(ws)
        sender = asyncio.create_task(upload(ws, "parking-and-park.wav", clock))
        request_id = None
        phases = []
        replies = {}
        trace = Trace()
        await ws.send(json.dumps({"type": "tts", "enabled": True}))
        second_turn_heard = False

        async def next_utterance(first):
            await first
            await upload(ws, "rear-right-window.wav", clock)

        try:
            async for raw in ws:
                e = trace.receive(raw)
                kind, turn = e.get("type"), e.get("turn")
                if kind in {"error", "turn_error"}:
                    raise RuntimeError(e)
                if kind == "delegate" and turn == 1:
                    assert request_id is None
                    request_id = e["request_id"]
                    sender = asyncio.create_task(next_utterance(sender))
                if kind in {"delegate", "delegate_result", "delegate_nlg", "reply"} and turn == 1:
                    assert e["request_id"] == request_id
                    phases.append(kind)
                if turn == 2 and kind == "transcript" and e["text"] and 1 not in replies:
                    second_turn_heard = True
                if kind == "reply":
                    replies[turn] = e["text"]
                    print("话轮", turn, e["text"], flush=True)
                if trace.done({1, 2}):
                    assert second_turn_heard and set(replies) == {1, 2}
                    assert phases == ["delegate", "delegate_result", "delegate_nlg", "reply"]
                    print("逐帧 TTFT (ms)", trace.ttft, "PCM 包数", trace.chunks)
                    await ws.send(json.dumps({"type": "stop"}))
                    return
            raise RuntimeError("会话在两个话轮完成前关闭")
        finally:
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="ws://127.0.0.1:8796/ws")
    parser.add_argument("--overlap", action="store_true", help="在 DeepSeek 委托期间继续发送车窗指令")
    args = parser.parse_args()
    run = check_overlap if args.overlap else check
    asyncio.run(asyncio.wait_for(run(args.url), 240 if args.overlap else 180))
