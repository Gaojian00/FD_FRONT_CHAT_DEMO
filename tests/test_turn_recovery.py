"""Regression cases for daily delegate receipts and an interleaved timeout/resume."""
import asyncio
import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

from delegate import day_sections, itinerary_speech
from models import FrameRejected, Front
from session import Frame, Session


class ItineraryTest(unittest.TestCase):
    def setUp(self):
        self.days = day_sections("北京参考行程：\n第一天：故宫—景山。\n第二天：慕田峪长城。\n"
                                 "第三天：颐和园。\n第四天：天坛。\n第五天：什刹海。")

    def test_disclaimer_without_itinerary(self):
        speech, repaired = itinerary_speech("刚才的北京五日游行程是模拟结果，不是实时信息。", self.days)
        self.assertEqual(repaired, [1, 2, 3, 4, 5])
        self.assertEqual(day_sections(speech), self.days)

    def test_missing_and_misattributed_days(self):
        candidate = "第一天逛故宫；第二天逛颐和园；第五天走走什刹海。"
        speech, repaired = itinerary_speech(candidate, self.days)
        self.assertEqual(repaired, [2, 3, 4])
        self.assertEqual(list(day_sections(speech)), [1, 2, 3, 4, 5])
        self.assertIn("第1天，逛故宫", speech)
        self.assertIn("第2天，慕田峪长城", speech)


class Wire:
    """Let the test deliver acceptance, terminal results and rejections in wire order."""
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.sent = asyncio.Queue()

    def __aiter__(self):
        return self

    async def __anext__(self):
        return json.dumps(await self.incoming.get())

    async def send(self, data):
        self.sent.put_nowait(json.loads(data))

    async def close(self):
        pass

    async def accepted(self):
        p = await asyncio.wait_for(self.sent.get(), 1)
        self.incoming.put_nowait(dict(type="accepted", step=p["step"], asr_version=p["asr_version"]))
        return p


class TurnRecoveryTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_current_complete_interrupts_and_does_so_before_final(self):
        for trigger in ("pause", "timeout"):
            with self.subTest(trigger=trigger):
                session = Session(AsyncMock(), Mock(), None)
                session.turn, session.latest_segment = 2, 3
                session.front = Mock(step=3, close=AsyncMock())
                session.frames = {i: Frame(trigger, "开窗", 3, 10.0) for i in (1, 2, 3)}
                for step, state in ((1, "complete"), (2, "ignore"), (3, "incomplete")):
                    await session.model_event(dict(type="state", step=step, state=state), 10.1)
                session.front.step = 4
                session.frames[4] = Frame(trigger, "开窗", 3, 12.0)
                def interrupts():
                    return [call.args[0] for call in session.ws.send_json.await_args_list
                            if call.args[0]["type"] == "interrupt"]
                self.assertEqual(interrupts(), [])
                await session.model_event(dict(type="state", step=4, state="complete"), 12.175)
                self.assertEqual(interrupts(), [dict(type="interrupt", turn=2, step=4)])
                session.front.step = 5
                session.frames[5] = Frame("pause", "开窗", 3, 13.0)
                await session.model_event(dict(type="state", step=5, state="complete"), 13.2)
                await session.model_event(dict(type="final", step=5, state="complete", committed=True), 14.0)
                self.assertEqual(len(interrupts()), 1)
                durations = [c.args[0]["ms"] for c in session.ws.send_json.await_args_list
                             if c.args[0]["type"] == "timing" and c.args[0]["step"] == 4]
                self.assertEqual(durations, [175.0])

    async def test_rejected_update_never_advances_acknowledged_prefix(self):
        wire = Wire()
        front = Front(wire, 0)
        self.addAsyncCleanup(front.close)
        first = asyncio.create_task(front.update("车窗", "asr"))
        await wire.accepted()
        await first
        rejected = asyncio.create_task(front.update("车窗打开", "revision"))
        packet = await wire.sent.get()
        self.assertEqual((packet["replace_from"], packet["delta"]), (2, "打开"))
        wire.incoming.put_nowait(dict(type="error", step=2, error="closed turn"))
        with self.assertRaisesRegex(FrameRejected, "closed turn"):
            await rejected
        self.assertEqual((front.text, front.step, front.version), ("车窗", 1, 1))

    async def test_resume_racing_with_timeout_commit_replays_latest_snapshot(self):
        session = Session(AsyncMock(), Mock(), None)
        old, fresh = Wire(), Wire()
        wires = iter([old, fresh])

        async def open_front(history, step_base=0):
            return Front(next(wires), step_base)

        with patch.object(Front, "open", side_effect=open_front):
            await session.open_front()
            self.addAsyncCleanup(session.close_front)
            session.latest_segment = 1
            first = asyncio.create_task(session.transcript(1, "偶尔上吧。", False))
            await old.accepted()
            await first
            # A commit arrives while the next write is already on the wire.
            session.latest_segment = 2
            resumed = asyncio.create_task(session.transcript(2, "关上。", False))
            await asyncio.wait_for(old.sent.get(), 1)
            old.incoming.put_nowait(dict(type="final", step=1, state="complete", committed=True))
            old.incoming.put_nowait(dict(type="error", step=2, error="closed turn"))
            reset_frame = await fresh.accepted()
            self.assertEqual((reset_frame["step"], reset_frame["asr_version"], reset_frame["replace_from"],
                              reset_frame["delta"]), (1, 1, 0, "偶尔上吧。关上。"))
            await resumed
            final = asyncio.create_task(session.transcript(2, "关上吧。", True))
            revised, pause = await fresh.accepted(), await fresh.accepted()
            await final
            self.assertEqual(revised["delta"], "吧。")
            self.assertEqual((pause["event"], pause["asr_version"], pause["delta"]), ("pause", 2, ""))
            self.assertEqual(session.front.text, "偶尔上吧。关上吧。")
            self.assertEqual(list(session.frames), [1, 2, 3, 4])
            types = [call.args[0]["type"] for call in session.ws.send_json.await_args_list]
            self.assertNotIn("frame_error", types)
            self.assertNotIn("turn_error", types)
