import unittest
from unittest.mock import AsyncMock, Mock, patch

from query_tools import FUNCTIONS, non_target, search_request, weather_request
from session import Frame, Session


class QueryRoutingTest(unittest.TestCase):
    def test_catalog_and_query_intents(self):
        names = {f["name"] for f in FUNCTIONS}
        self.assertEqual(len(names), 16)
        self.assertTrue({"maps_weather", "web_search", "controlCarWindow"} <= names)
        self.assertEqual(weather_request("北京明天的天气怎么样？"), "北京")
        self.assertEqual(weather_request("明天会下雨吗？"), "")
        self.assertTrue(search_request("今天有什么体育新闻？"))
        self.assertFalse(search_request("不用上网查，讲个笑话。"))

    def test_target_vs_bystander(self):
        self.assertTrue(non_target("嗯啊啊嗯。", []))
        self.assertTrue(non_target("妈妈，你把水递给爸爸。", []))
        self.assertFalse(non_target("嗯。", [["要继续吗？", ""]]))
        self.assertFalse(non_target("帮我给妈妈查一下北京天气。", []))


class ReceiptTest(unittest.IsolatedAsyncioTestCase):
    async def test_failed_query_produces_failure_receipt_and_nlg(self):
        s = Session(AsyncMock(), Mock(), None)
        s.generate_reply = AsyncMock()
        entry = ["北京天气？", ""]
        with patch("session.query_result", side_effect=TimeoutError):
            await s.execute({"turn": 1, "step": 2}, {"name": "maps_weather", "arguments": {"city": "北京"}},
                            entry[0], [], entry)
        kind, receipt = s.events.get_nowait()
        self.assertEqual((kind, receipt["code"], receipt["data"]), ("receipt", 1, ""))
        self.assertIn("失败", s.generate_reply.await_args.args[3])

    async def test_rejected_timeout_has_no_nlg_or_interrupt(self):
        s = Session(AsyncMock(), Mock(), None)
        s.latest_segment = 3
        s.front = Mock(step=2, close=AsyncMock())
        s.frames[2] = Frame("timeout", "嗯呃啊", 3, 10.0, reject=True)
        for event in (dict(type="state", state="complete"), dict(type="delta", speech_eligible=True, delta="好的"),
                      dict(type="final", committed=True, state="complete", route="chat", nlg="好的")):
            await s.model_event(dict(event, step=2), 11.0)
        events = [c.args[0] for c in s.ws.send_json.await_args_list]
        self.assertEqual([e["state"] for e in events if e["type"] == "label"], ["ignore", "ignore"])
        self.assertFalse({"reply", "delta", "interrupt", "tts_open"} & {e["type"] for e in events})
