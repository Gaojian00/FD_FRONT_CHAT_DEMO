import asyncio
import unittest
from unittest.mock import AsyncMock, Mock

from session import Frame, Session
from word_timing import CaptureClock, SegmentWords, word_values


class WordTimingTest(unittest.TestCase):
    def test_sample_at_packet_boundary_uses_preceding_clock(self):
        clock = CaptureClock()
        clock.add(640, 200, 1)
        clock.add(1280, 280, 2)
        self.assertIsNone(clock.at_end(640))
        self.assertEqual(clock.at_end(1280), (240, 1))
        self.assertEqual(clock.at_end(1440), (290, 2))

    def test_revised_text_repeated_characters_and_punctuation(self):
        track = SegmentWords(1600)
        first = track.revise("先、把。", (1, 1))
        second = track.revise("请把车窗打开！", (1, 2))
        last = track.revise("请把车窗打开。", (1, 3))
        self.assertEqual(last.tokens, [])
        self.assertEqual([w for _, w in second.tokens], list("请车窗打开"))
        clock = CaptureClock()
        clock.add(0, 0, 1)
        first.alignment = dict(zip(track.ids, [2000, 3200, 4000, 5000, 6000, 7000]))
        first.returned = 450
        result = word_values(first, clock)
        self.assertEqual(result[0], {"text": "先", "reason": "revised"})
        self.assertEqual(result[1]["ms"], 250)
        repeated = track.revise("请把车窗打开开。", (1, 4))
        self.assertEqual([w for _, w in repeated.tokens], ["开"])

    def test_missing_clock_or_end_never_becomes_zero_latency(self):
        row = SegmentWords(0).revise("车窗", (1, 1))
        row.returned, row.alignment = 150, {0: None, 1: 3200}
        clock = CaptureClock()
        self.assertEqual([w["reason"] for w in word_values(row, clock)], ["unaligned", "no_clock"])
        clock.add(0, 0, 1)
        self.assertEqual(word_values(row, clock)[1]["reason"], "before_end")


class FrameJoinTest(unittest.IsolatedAsyncioTestCase):
    async def test_align_after_turn_end_keeps_original_state_and_step(self):
        session = Session(AsyncMock(), Mock(), None)
        session.front = Mock(step=2)
        session.capture_clock.add(0, 10000, 1)
        trace = SegmentWords(0)
        row = trace.revise("车窗", (1, 1))
        session.frames[1] = Frame("revision", "车窗", 0, 10.5, words=row)
        await session.model_event(dict(type="state", step=1, state="incomplete"), 10.8)
        await session.model_event(dict(type="state", step=1, state="incomplete"), 10.9)
        session.turn = 2
        session.frames.clear()
        await session.events.put(("aligned", [row], {0: 3200, 1: 6400}, True))
        await session.events.put(("aligned", [row], {0: 1000, 1: 2000}, False))
        await session.events.put(("stop",))
        await asyncio.wait_for(session.dispatch(), 2)
        events = [c.args[0] for c in session.ws.send_json.await_args_list if c.args[0]["type"] == "word_latency"]
        self.assertEqual(len(events), 1)
        self.assertEqual((events[0]["turn"], events[0]["step"], events[0]["state"]), (1, 1, "incomplete"))
        self.assertEqual([w["ms"] for w in events[0]["words"]], [600, 400])
