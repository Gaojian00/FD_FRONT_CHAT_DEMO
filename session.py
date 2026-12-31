import asyncio
import json
from dataclasses import dataclass
from difflib import SequenceMatcher
import re
import time
import uuid

from chat import joke_prompt, joke_requested, only_acknowledges_joke
from latency import TurnTiming
from delegate import MODEL as DELEGATE_MODEL, day_sections, itinerary_speech, narration_question, request_delegate
from query_tools import NAMES, non_target, query_result, narration_for_query, search_request, weather_request
from settings import VAD_PAUSE_MS, MAX_SPEECH_MS, SILENCE_TIMEOUT_MS, MCP_DELAY_MS, DELEGATE_DELAY_MS
from models import FrameRejected, Front, generate_chat, transcribe
from vad import StreamingVAD, VADConfig
from volc_tts import Synthesis
from word_timing import CaptureClock, SegmentWords, WordFrame, word_values


def ms(start, end):
    return round((end - start) * 1000, 1)


@dataclass
class Frame:
    event: str
    text: str
    segment: int
    sent: float
    first_token: bool = False
    joke_prefix: str | None = None
    words: WordFrame | None = None
    reject: bool = False
    lookup: bool = False
    weather_location: str | None = None


class Session:
    def __init__(self, ws, journal, delegate_client, *, pause_ms=VAD_PAUSE_MS, timeout_ms=SILENCE_TIMEOUT_MS):
        self.ws = ws
        self.journal = journal
        self.delegate_client = delegate_client
        self.timelines = {}
        self.segment_times = {}
        self.synthesis = Synthesis(self.emit, ws.send_bytes, self.audio_timing)
        self.id = uuid.uuid4().hex[:12]
        self.vad = StreamingVAD(config=VADConfig(pause_ms=pause_ms, max_speech_ms=MAX_SPEECH_MS))
        self.timeout_ms = timeout_ms
        self.events = asyncio.Queue(maxsize=512)
        self.segments = asyncio.Queue(maxsize=10)
        self.audio = None
        self.pre_roll = bytearray()
        self.captured_samples = 0
        self.capture_clock = CaptureClock()
        self.history = []
        self.weather_city = None
        self.parts = {}
        self.turn = 1
        self.latest_segment = -1
        self.front = None
        self.reader = None
        self.timeout = None
        self.jobs = set()
        self.frames = {}
        self.echo_references = {}
        self.voice_ref = ""
        self.voice_until = 0.0
        self.last_spoken = {}
        self.speaking_segment = False
        self.interrupted_input = None

    def log(self, kind, fields, level="INFO"):
        self.journal.record(self.id, fields.get("turn", self.turn), kind,
                            fields, level)

    def audio_timing(self, key, kind, stream, at, text="", finalized=False):
        trace = self.timelines.get(key)
        if trace:
            trace.audio(kind, stream, at, text, finalized)

    async def publish_timing(self, trace):
        if trace and trace.route:
            await self.emit("latency", **trace.snapshot())

    async def emit(self, kind, **fields):
        if kind != "delta":
            self.log(kind, fields, "ERROR" if kind in {"turn_error", "frame_error", "tts_error"} else "INFO")
        if kind == "frame" and fields.get("scope"):
            # These frames carry an internal NLG prompt in the journal, not user speech.
            fields = {**fields, "text": ""}
        await self.ws.send_json(dict(type=kind, **fields))
        if kind in {"call", "delegate", "receipt", "delegate_result", "delegate_nlg",
                    "reply", "turn_error", "tts_open", "tts_first_packet", "tts_end", "tts_error", "tts_discard"}:
            trace = self.timelines.get((fields.get("turn"), fields.get("step")))
            if trace and kind == "turn_error":
                trace.status = "error"
            await self.publish_timing(trace)

    async def run(self):
        self.log("session_open", {"vad_pause_ms": self.vad.config.pause_ms, "timeout_ms": self.timeout_ms})
        try:
            await self.vad.start()
            await self.open_front()
            await self.emit("ready", session=self.id)
            tasks = [asyncio.create_task(f()) for f in
                     (self.capture, self.vad_events, self.asr_worker, self.dispatch)]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            self.cancel_timer()
            for job in list(self.jobs):
                job.cancel()
            await asyncio.gather(*list(self.jobs), return_exceptions=True)
            await self.synthesis.close()
            await self.close_front()
            await self.vad.close()

    async def capture(self):
        while True:
            msg = await self.ws.receive()
            if msg["type"] == "websocket.disconnect":
                return
            pcm = msg.get("bytes")
            if pcm is not None:
                if not pcm or len(pcm) % 2 or len(pcm) > 32000:
                    raise ValueError("需要 16 kHz 单声道 PCM16 音频块")
                self.captured_samples += len(pcm) // 2
                if self.audio is None:
                    self.pre_roll.extend(pcm)
                    del self.pre_roll[:-32000]  # keep onset preceding the VAD notification
                else:
                    self.audio.put_nowait(pcm)
                await self.vad.feed(pcm)
            else:
                control = json.loads(msg["text"])
                if control["type"] == "clock_ping":
                    await self.ws.send_json(dict(type="clock_pong", sent=control.get("sent"),
                                                 server_ms=time.monotonic() * 1000))
                if control["type"] == "audio_clock":
                    self.capture_clock.add(self.captured_samples, control.get("start_ms"),
                                           control.get("uncertainty_ms"))
                if control["type"] == "stop":
                    await self.events.put(("stop",))
                    await asyncio.Future()  # dispatch drains preceding playback reports, then ends the session
                if control["type"] == "tts":
                    await self.events.put(("tts", control.get("enabled") is True))
                if control["type"] == "tts_cancel" and type(control.get("stream")) is int:
                    self.synthesis.cancel(control["stream"])
                    trace = self.timelines.get((control.get("turn"), control.get("step")))
                    if trace and trace.stream == control["stream"] and trace.status != "interrupted":
                        trace.status = "interrupted"
                        await self.publish_timing(trace)
                if control["type"] == "playback":
                    ref = self.last_spoken.get(control.get("turn"))
                    self.log("playback", {"turn": control.get("turn"), "active": control.get("active") is True})
                    if ref:
                        self.voice_ref = ref
                        self.voice_until = time.monotonic() + (120 if control.get("active") else 0.8)
                    trace = self.timelines.get((control.get("turn"), control.get("step")))
                    if trace and trace.playback(control):
                        await self.publish_timing(trace)

    async def vad_events(self):
        async for event in self.vad.events():
            sid = event["segment_id"]
            if event["type"] == "vad_start" and self.audio is None:
                self.segment_times[sid] = {"vad_start": time.monotonic()}
                if len(self.segment_times) > 32:
                    self.segment_times.pop(next(iter(self.segment_times)))
                self.audio = asyncio.Queue(maxsize=1600)
                words = SegmentWords(self.captured_samples - len(self.pre_roll) // 2)
                if self.pre_roll:
                    self.audio.put_nowait(bytes(self.pre_roll))
                self.pre_roll.clear()
                await self.events.put(("onset", sid))
                self.segments.put_nowait((sid, self.audio, words))
            elif event["type"] == "vad_end" and self.audio is not None:
                self.segment_times[sid]["vad_end"] = time.monotonic()
                self.audio.put_nowait(None)
                self.audio = None
                await self.events.put(("offset", sid))

    async def asr_worker(self):
        # Segment order is preserved even if the previous ASR is still finalizing.
        while True:
            sid, audio, words = await self.segments.get()
            stamps = self.segment_times[sid]
            stamps["asr_start"] = time.monotonic()

            async def on_text(text, final, seconds):
                now = time.monotonic()
                if text:
                    stamps.setdefault("asr_text", now)
                if final:
                    stamps["asr_done"] = now
                await self.events.put(("text", sid, text, final, words, seconds))
            try:
                await transcribe(audio, on_text, words.append)
            except Exception as exc:
                raise RuntimeError(f"ASR 连接或识别失败：{exc}") from exc

    async def open_front(self, step_base=0):
        front = await Front.open(self.history, step_base)
        self.front = front

        async def listen():
            try:
                while True:
                    event, arrived = await front.next_event()
                    await self.events.put(("model", front, event, arrived))
            except Exception as exc:
                await self.events.put(("lost", front, str(exc)))
        self.reader = asyncio.create_task(listen())

    async def close_front(self):
        if self.reader:
            self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)
            self.reader = None
        if self.front:
            front, self.front = self.front, None
            await front.close()

    def cancel_timer(self):
        if self.timeout:
            self.timeout.cancel()
            self.timeout = None

    async def dispatch(self):
        while True:
            kind, *args = await self.events.get()
            if kind == "stop":
                return
            if kind == "onset":
                self.latest_segment = args[0]
                if time.monotonic() < self.voice_until:
                    self.echo_references[args[0]] = self.voice_ref
                self.speaking_segment = True
                self.cancel_timer()
                await self.emit("activity", phase="speech", turn=self.turn, segment=args[0])
            elif kind == "offset":
                self.speaking_segment = False
                await self.emit("activity", phase="pause", turn=self.turn, segment=args[0])
            elif kind == "text":
                await self.transcript(*args)
            elif kind == "model" and args[0] is self.front:
                await self.model_event(*args[1:])
            elif kind == "aligned":
                rows, endpoints, final = args
                for row in rows:
                    if not row.final:
                        row.alignment, row.final = endpoints, final
                        await self.report_words(row)
            elif kind == "alignment_error":
                self.log("alignment_error", {"message": args[0]}, "WARNING")
            elif kind == "lost" and args[0] is self.front:
                raise RuntimeError(args[1])
            elif kind == "timeout":
                turn, step, ticket, sid = args
                if (self.turn == turn and self.front and self.front.step == step
                        and self.latest_segment == sid and not self.speaking_segment):
                    await self.frame("timeout", sid, timeout_for=ticket)
            elif kind in {"receipt", "delegate_result", "delegate_nlg"}:
                await self.emit(kind, **args[0])
            elif kind == "tts":
                if args[0]:
                    self.synthesis.enabled = True
                else:
                    self.synthesis.mute()
            elif kind == "nlg_event":
                name, fields = args
                await self.emit(name, **fields)
            elif kind == "nlg_delta":
                meta, delta = args
                await self.synthesis.append(meta["turn"], meta["step"], delta)
            elif kind == "completed_job":
                meta, entry, text = args
                entry[1] = text
                await self.reply(meta, text)
            elif kind == "job_error":
                meta, entry, message = args
                await self.synthesis.discard(meta["turn"], meta["step"])
                entry[1] = message
                await self.emit("turn_error", message=message, **meta)

    def align_words(self, words, text, step, seconds, final):
        if words is None:
            return
        row = words.revise(text, (self.turn, step) if step is not None else None)
        if row is not None:
            self.frames[step].words = row
        work = words.measure(row, seconds, final, self.events)
        if work is not None:
            self.background(work)

    async def report_words(self, row):
        if row.state and row.alignment is not None:
            await self.emit("word_latency", turn=row.turn, step=row.step, state=row.state,
                            state_mono_ms=round(row.returned, 1), final=row.final,
                            words=word_values(row, self.capture_clock))

    async def transcript(self, sid, text, final, words=None, seconds=None):
        reference = self.echo_references.get(sid, "")
        if not reference and time.monotonic() < self.voice_until:
            reference = self.voice_ref
        if final:
            self.echo_references.pop(sid, None)
        echo = bool(reference and self.is_playback_echo(text, reference, final))
        if not text or echo:
            if final:
                self.align_words(words, "", None, seconds, True)
            original_turn = self.turn
            if final and sid in self.parts:
                # Final ASR can retract an earlier, unrelated partial.
                self.parts.pop(sid)
                if self.parts:
                    if not await self.frame("revision", sid):
                        return
                    await self.emit("transcript", turn=self.turn, step=self.front.step,
                                    text=self.front.text, final=True)
                    if sid == self.latest_segment:
                        await self.frame("pause", sid)
                else:
                    await self.emit("withdrawn", turn=self.turn, echo=echo)
                    await self.advance()
            if final and self.turn == original_turn and sid == self.latest_segment and not self.parts:
                await self.emit("input_idle", turn=self.turn, segment=sid)
            if final and echo:
                await self.emit("echo")
            return
        if self.front is None:
            await self.open_front()
        changed = self.parts.get(sid) != text
        first = sid not in self.parts
        self.parts[sid] = text
        snapshot = "".join(self.parts.values())
        if changed:
            event = "asr" if not self.front.text else ("resume" if first else "revision")
            if not await self.frame(event, sid):
                return
        if changed or final:
            self.align_words(words, text, self.front.step if changed else None, seconds, final)
        await self.emit("transcript", turn=self.turn, step=self.front.step,
                        text=snapshot, final=final)
        if final and sid == self.latest_segment:
            await self.frame("pause", sid)

    @staticmethod
    def is_playback_echo(text, reference, final):
        # Native AEC runs before ASR. This second check only compares speech
        # with a recent utterance the browser actually started playing.
        sample = re.sub(r"[^\w]", "", text).casefold()
        ref = re.sub(r"[^\w]", "", reference).casefold()
        if not sample or not ref:
            return False
        if len(sample) < 3:
            return not final and sample in ref
        if sample in ref:
            return True
        if len(sample) < 5 or len(sample) > len(ref) + 1:
            return False
        match = SequenceMatcher(None, sample, ref, autojunk=False)
        blocks = [block for block in match.get_matching_blocks() if block.size]
        if not blocks:
            return False
        span = blocks[-1].b + blocks[-1].size - blocks[0].b
        return (span <= len(sample) + 1 and
                sum(block.size for block in blocks) >= 0.88 * len(sample))

    async def frame(self, kind, sid, **extra):
        text = "".join(self.parts.values())
        await self.synthesis.discard(self.turn, self.front.step)
        try:
            try:
                await self.send_frame(text, kind, sid, extra)
            except FrameRejected as exc:
                if str(exc) not in {"closed turn", "invalid replace_from", "stale transcript version",
                                    "out of order or stale packet"}:
                    raise
                # The old timeout may have committed while the user resumed. Keep
                # all live ASR parts and logical frame IDs, reset wire state only.
                last_step = self.front.step
                self.log("front_resync", dict(turn=self.turn, step=last_step, reason=str(exc)))
                self.cancel_timer()
                await self.close_front()
                await self.open_front(last_step)
                await self.send_frame(text, "asr", sid, {})
                if kind in ("pause", "timeout"):
                    await self.send_frame(text, "pause", sid, {})
            return True
        except FrameRejected as exc:
            if kind == "timeout" and str(exc) == "stale_timeout_ticket":
                self.log("timeout_superseded", dict(turn=self.turn, step=self.front.step))
                return False
            await self.emit("turn_error", turn=self.turn, message="前台未接受转写帧：" + str(exc))
            await self.advance()
            return False

    async def send_frame(self, text, kind, sid, extra):
        step, sent = await self.front.update(text, kind, **extra)
        if kind in ("pause", "timeout"):
            trace = TurnTiming(self.turn, step, kind, sent, self.segment_times.get(sid, {}))
            self.timelines[self.turn, step] = trace
            if len(self.timelines) > 160:
                self.timelines.pop(next(iter(self.timelines)))
        frame = self.frames[step] = Frame(kind, text, sid, sent, reject=non_target(text, self.history), lookup=search_request(text),
                                          weather_location=weather_request(text))
        if kind in ("pause", "timeout") and joke_requested(text, self.history):
            frame.joke_prefix = ""
        await self.emit("frame", turn=self.turn, step=step, event=kind, text=text, segment=sid)

    async def model_event(self, event, arrived):
        kind = event["type"]
        step = event.get("step")
        frame = self.frames.get(step)
        if not frame:
            if kind == "error":
                raise RuntimeError("前台模型：" + str(event.get("error")))
            return
        frame_type, text, sid = frame.event, frame.text, frame.segment
        trace = self.timelines.get((self.turn, step))
        original_call = event.get("call")
        if frame.reject:
            if kind in ("delta", "route"):
                return
            if kind in ("state", "final"):
                event = dict(event, state="ignore", route="none", nlg="", call=None)
        elif frame.weather_location is not None:
            if kind == "delta":
                return
            if kind in ("route", "final") and event.get("route") in ("chat", "delegate", "function_call"):
                city = frame.weather_location or self.weather_city
                if city:
                    event = dict(event, route="function_call", nlg="", call={
                        "name": "maps_weather", "arguments": {"city": city}})
                else:
                    event = dict(event, route="chat", nlg="你想查哪个城市的天气？", call=None)
        elif frame.lookup:
            if kind == "delta":
                return
            if kind in ("route", "final") and event.get("route") in ("chat", "delegate"):
                event = dict(event, route="function_call", nlg="",
                             call={"name": "web_search", "arguments": {"query": text}})
        if trace:
            trace.model(event, arrived)
            if kind == "final" and event.get("call") and original_call != event["call"]:
                trace.metrics["local_call"] = True
                trace.times["local_call"] = time.monotonic()
        if kind == "state" and event.get("state") and not frame.first_token:
            frame.first_token = True
            await self.emit("timing", stage="llm_ttft", ms=ms(frame.sent, arrived),
                            turn=self.turn, step=step, segment=sid)
            if frame.words:
                frame.words.state, frame.words.returned = event["state"], arrived * 1000
                await self.report_words(frame.words)
        current = step == self.front.step and sid == self.latest_segment
        if kind in {"error", "dropped", "cancelled"}:
            await self.synthesis.discard(self.turn, step)
        if kind in {"error", "dropped"}:
            reason = str(event.get("error") or event.get("reason") or "该帧未被模型接收")
            await self.emit("frame_error", turn=self.turn, step=step, message=reason)
            if current and frame_type in ("pause", "timeout"):
                await self.emit("turn_error", turn=self.turn, step=step, message="前台判定失败：" + reason)
                await self.advance()
            return
        if kind in {"state", "route", "final", "cancelled"}:
            await self.emit("label", turn=self.turn, step=step, state=event.get("state"),
                            route=event.get("route"), status=kind, reason=event.get("reason"), current=current)
        if not current:
            return
        if trace and kind == "route" and event.get("route") and not trace.route:
            trace.route = event["route"]
            await self.publish_timing(trace)
        if (event.get("state") == "complete" and self.interrupted_input != (self.turn, sid)
                and (kind == "state" or (kind == "final" and event.get("committed")))):
            self.interrupted_input = (self.turn, sid)
            await self.emit("interrupt", turn=self.turn, step=step)
        if kind == "delta" and event.get("speech_eligible") and frame_type in ("pause", "timeout"):
            delta = event.get("delta", "")
            if frame.joke_prefix is not None:
                # Hold the opening until a complete clause contains actual material.
                # V4 may finish after saying only “好呀，讲个笑话吧”.
                frame.joke_prefix += delta
                clauses = re.split(r"[。！？!?：:；;]", frame.joke_prefix)
                if only_acknowledges_joke("".join(clauses[:-1])):
                    return
                delta, frame.joke_prefix = frame.joke_prefix, None
            await self.emit("delta", turn=self.turn, step=step, text=delta)
            await self.synthesis.append(self.turn, step, delta)
        if kind != "final" or not event.get("committed"):
            return
        state = event.get("state")
        if frame_type not in ("pause", "timeout"):
            return
        if state == "incomplete":
            if trace:
                await self.publish_timing(trace)
            await self.emit("input_idle", turn=self.turn, segment=sid)
            if frame_type == "pause" and event.get("ticket"):
                if sid in self.segment_times:
                    self.segment_times[sid]["wait_start"] = time.monotonic()
                self.schedule_timeout(step, event["ticket"], sid)
            return
        turn = self.turn
        route = event.get("route")
        if state != "complete":
            await self.publish_timing(trace)
        if state == "complete" and route == "chat":
            spoken = event.get("nlg", "").strip()
            if joke_requested(text, self.history) and only_acknowledges_joke(spoken):
                previous = [row.copy() for row in self.history]
                entry = self.record(text, "正在准备笑话")
                meta = dict(turn=turn, step=step)
                await self.emit("chat_refine", **meta)
                self.background(self.refine_joke(meta, text, previous, entry))
            elif spoken:
                self.record(text, spoken)
                await self.reply(dict(turn=turn, step=step), spoken)
        elif state == "complete" and route == "function_call" and event.get("call"):
            call = event["call"]
            if call.get("name") == "maps_weather":
                self.weather_city = call["arguments"].get("city")
            call_id = "fc-" + uuid.uuid4().hex[:10]
            meta = dict(turn=turn, session_id=self.id, call_id=call_id, step=step,
                        asr_version=event["asr_version"], generation=event["generation"])
            await self.emit("call", call=call, **meta)
            previous = [row.copy() for row in self.history]
            entry = self.record(text, "已提交工具调用：" + json.dumps(call, ensure_ascii=False))
            self.background(self.execute(meta, call, text, previous, entry))
        elif state == "complete" and route == "delegate":
            meta = dict(turn=turn, step=step, request_id="del-" + uuid.uuid4().hex[:12])
            previous = [row.copy() for row in self.history]
            entry = self.record(text, "已提交委托，等待回复")
            await self.emit("delegate", model=DELEGATE_MODEL, **meta)
            self.background(self.delegate(meta, text, previous, entry))
        await self.advance()

    async def advance(self):
        await self.emit("input_idle", turn=self.turn, segment=self.latest_segment)
        self.cancel_timer()
        if self.front:
            await self.synthesis.discard(self.turn, self.front.step)
        self.parts.clear()
        self.frames.clear()
        self.turn += 1
        await self.close_front()

    def record(self, text, answer):
        entry = [text, answer]
        self.history.append(entry)
        del self.history[:-6]
        return entry

    def schedule_timeout(self, step, ticket, sid):
        self.cancel_timer()
        args = ("timeout", self.turn, step, ticket, sid)

        async def check():
            await asyncio.sleep(self.timeout_ms / 1000)
            await self.events.put(args)
        self.timeout = asyncio.create_task(check())

    def background(self, operation):
        job = asyncio.create_task(operation)
        self.jobs.add(job)
        job.add_done_callback(self.jobs.discard)

    async def delegate(self, meta, text, history, entry):
        trace = self.timelines.get((meta["turn"], meta["step"]))
        try:
            if trace:
                trace.times["work_start"] = time.monotonic()
            result = await asyncio.wait_for(request_delegate(self.delegate_client, text, history), timeout=75)
            if trace:
                trace.times["work_end"] = time.monotonic()
                trace.times["result"] = time.monotonic()
            await self.events.put(("delegate_result", {**meta, "text": result}))
            await asyncio.sleep(DELEGATE_DELAY_MS / 1000)
            if trace:
                trace.times["wait_end"] = time.monotonic()
            await self.events.put(("delegate_nlg", meta))
            evidence = "DeepSeek 模拟执行结果：" + result
            days = day_sections(result)
            question = narration_question(result, days)
            await self.generate_reply(meta, [*history, [text, evidence]], entry, question, days=days)
        except asyncio.CancelledError:
            self.log("delegate_cancelled", meta)
            raise
        except Exception as exc:
            if trace and "work_start" in trace.times and "work_end" not in trace.times:
                trace.times["work_end"] = time.monotonic()
                trace.metrics["tool_code"] = 1
            await self.events.put(("job_error", meta, entry, "委托失败：" + (str(exc) or type(exc).__name__)))

    async def execute(self, meta, call, text, previous, entry):
        trace = self.timelines.get((meta["turn"], meta["step"]))
        try:
            if trace:
                trace.times["work_start"] = time.monotonic()
            name = call["name"]
            code, data, message = 0, "", "执行成功"
            if name in ("maps_weather", "web_search"):
                try:
                    data = await asyncio.wait_for(query_result(self.delegate_client, call, previous), 65)
                    message = "天气查询成功" if name == "maps_weather" else "模拟搜索完成"
                except Exception as exc:
                    # Provider exceptions may include authenticated URLs.
                    self.log("query_error", {**meta, "tool": name, "error_type": type(exc).__name__}, "ERROR")
                    code, message = 1, "天气查询失败" if name == "maps_weather" else "模拟搜索失败"
            elif name in NAMES:
                await asyncio.sleep(MCP_DELAY_MS / 1000)
            else:
                code, message = 1, "不支持的函数"
            if trace:
                trace.times["work_end"] = time.monotonic()
                trace.metrics["tool_code"] = code
                trace.times["result"] = time.monotonic()
            await self.events.put(("receipt", {**meta, "code": code, "message": message, "data": data}))
            if code:
                evidence = message + "，本次没有可用结果。"
                question = "请告知我：" + evidence
            elif name in ("maps_weather", "web_search"):
                evidence = narration_for_query(name, data, text)
                if name == "web_search":
                    question = "请把下列文字改成一句适合朗读的话，保留具体信息：" + data["summary"][:900]
                else:
                    question = "请根据这份已完成的查询回执，直接用简短中文播报具体结果。" + evidence
            else:
                evidence = "模拟车控执行成功：" + json.dumps(call, ensure_ascii=False)
                question = "刚才的操作结果是什么？请用一句简短的中文告诉我。"
            entry[1] = evidence
            await self.generate_reply(meta, [*previous, [text, evidence]], entry, question,
                                      search_summary=data["summary"] if name == "web_search" and code == 0 else None)
        except Exception as exc:
            await self.events.put(("job_error", meta, entry, "工具回执播报生成失败：" + (str(exc) or type(exc).__name__)))

    async def refine_joke(self, meta, request, history, entry):
        try:
            await self.generate_reply(meta, history, entry, joke_prompt(request), scope="chat_nlg")
        except Exception as exc:
            await self.events.put(("job_error", meta, entry, "笑话生成失败：" + (str(exc) or type(exc).__name__)))

    async def generate_reply(self, meta, history, entry, question, *, days=None, scope="nlg", search_summary=None):
        frames = {}
        trace = self.timelines.get((meta["turn"], meta["step"]))
        if trace:
            trace.start_nlg(time.monotonic())
        source = dict(turn=meta["turn"], scope=scope, source_step=meta["step"])

        async def on_frame(step, kind, sent):
            if trace:
                trace.times["nlg_sent" if kind == "pause" else "nlg_input"] = sent
            frames[step] = Frame(kind, question, -1, sent)
            fields = dict(source, step=step, event=kind, text=question)
            await self.events.put(("nlg_event", "frame", fields))

        async def on_event(event, arrived):
            step = event.get("step")
            frame = frames.get(step)
            if frame is None:
                return
            fields = dict(source, step=step)
            kind = event["type"]
            if trace and frame.event == "pause":
                trace.model(event, arrived, nlg=True)
            if kind == "state" and event.get("state") and not frame.first_token:
                frame.first_token = True
                await self.events.put(("nlg_event", "timing", dict(fields, stage="llm_ttft", ms=ms(frame.sent, arrived))))
            if kind in {"state", "route", "final", "cancelled", "dropped", "error"}:
                await self.events.put(("nlg_event", "label", dict(fields, status=kind, state=event.get("state"),
                                       route=event.get("route"), reason=event.get("reason"), current=False)))
            if kind == "delta" and frame.event == "pause" and event.get("speech_eligible") and event.get("delta"):
                await self.events.put(("nlg_delta", meta, event["delta"]))
                if scope == "chat_nlg":
                    await self.events.put(("nlg_event", "delta", dict(meta, text=event["delta"])))

        spoken = await asyncio.wait_for(generate_chat(history, question, on_frame, on_event), 60)
        if scope == "chat_nlg" and only_acknowledges_joke(spoken):
            raise ValueError("前台只返回应答语，未生成笑话正文")
        if search_summary:
            # A disclaimer-only draft can omit every subject in the tool receipt.
            if SequenceMatcher(None, spoken, search_summary, autojunk=False).find_longest_match().size < 3:
                spoken = search_summary.strip()
                self.log("search_summary_restored", meta)
            if "模拟" not in spoken:
                spoken = "模拟搜索结果：" + spoken
        if days:
            spoken, restored = itinerary_speech(spoken, days)
            if restored:
                self.log("itinerary_days_restored", {**meta, "days": restored})
        await self.events.put(("completed_job", meta, entry, spoken))

    async def reply(self, meta, text):
        turn = meta["turn"]
        if turn in self.last_spoken:
            self.log("duplicate_reply", meta)
            await self.synthesis.discard(turn, meta["step"])
            return
        self.last_spoken[turn] = text
        for old in list(self.last_spoken)[:-60]:
            del self.last_spoken[old]
        trace = self.timelines.get((turn, meta["step"]))
        if trace:
            trace.times["confirmed"] = time.monotonic()
        stream = await self.synthesis.commit(turn, meta["step"], text)
        if trace:
            trace.times["reply"] = time.monotonic()
            if not stream:
                trace.status = "muted"
            elif trace.status != "tts_error":
                trace.status = "queued"
        await self.emit("reply", text=text, stream=stream, **meta)
