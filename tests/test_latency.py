import unittest

from latency import TurnTiming, prefix_tokens


CHAT = dict(type="final", route="chat", state="complete", committed=True,
            nlg="你好呀，", tokens=[248079, 248080, 109266, 102894, 3709, 248086],
            stop_token_present=True, output_tokens=6)


class LatencyTest(unittest.TestCase):
    def test_visible_prefix_counts_actual_token_ids(self):
        self.assertEqual(prefix_tokens(CHAT, "你好"), 1)
        self.assertEqual(prefix_tokens(CHAT, "你好呀"), 2)
        self.assertIsNone(prefix_tokens(CHAT, "你"))  # this text ends inside a token
        self.assertIsNone(prefix_tokens(CHAT, "欢迎"))
        self.assertIsNone(prefix_tokens({**CHAT, "tokens": []}, "你好"))

    def test_replacing_speculative_tts_keeps_both_attempts(self):
        trace = TurnTiming(1, 3, "pause", 10, {})
        trace.audio("tts_open", 1, 10.2, "你好")
        trace.audio("tts_submit", 1, 10.25)
        trace.model(CHAT, 10.3)
        trace.audio("tts_discard", 1, 10.4)
        trace.audio("tts_open", 2, 10.41, "欢迎", finalized=True)
        trace.audio("tts_first_packet", 2, 10.8)
        self.assertFalse(trace.playback({"stream": 1, "active": True}))
        self.assertTrue(trace.playback({"stream": 2, "active": True, "play": 11000}))
        sample = trace.snapshot()
        old, new = sample["syntheses"]
        self.assertTrue(old["discarded"])
        self.assertEqual((old["first_tokens"], old["trigger_tokens"]), (1, 3))
        self.assertIsNone(new["first_tokens"])
        self.assertEqual(new["trigger_tokens"], 6)
        self.assertNotIn("tts_submit", sample["marks"])
        self.assertEqual(sample["marks"]["play"], 1000)
