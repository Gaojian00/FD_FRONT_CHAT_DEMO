import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

from chat import joke_requested, only_acknowledges_joke
from session import Session


class JokeChatTest(unittest.IsolatedAsyncioTestCase):
    def test_request_vs_mention(self):
        for request in ("讲个笑话", "公司。讲个笑话。", "我想听个冷笑话。", "请给我讲一个关于猫的笑话。"):
            self.assertTrue(joke_requested(request, []), request)
        for mention in ("我给你讲个笑话。", "不要给我讲笑话。", "讲笑话是什么意思？", "讲个笑话，算了不用了。"):
            self.assertFalse(joke_requested(mention, []), mention)
        self.assertTrue(joke_requested("再来一个", [["讲个笑话。", "上一个笑话"]]))
        self.assertFalse(joke_requested("再来一个", [["打开车窗", "车窗打开了"]]))

    def test_acknowledgement_vs_content(self):
        for text in ("好啊 讲个笑话吧", "好呀，讲个笑话吧。", "好的，我来给你讲一个关于程序员的笑话。"):
            self.assertTrue(only_acknowledges_joke(text), text)
        self.assertFalse(only_acknowledges_joke("好呀，讲个笑话：蜗牛去送快递，签收人是明年的自己。"))

    async def test_logged_draft_replaced_in_same_turn(self):
        ws = AsyncMock()
        s = Session(ws, Mock(), None)
        s.latest_segment = 1
        s.front = Mock(step=6)
        s.front.update = AsyncMock(return_value=(6, 10.0))
        s.front.close = AsyncMock()
        s.history = [["把空调调高一点。", "好的。"]]
        request = "公司。讲个笑话。"
        joke = "蜗牛去送快递，签收人是明年的自己。"
        with patch("session.generate_chat", new_callable=AsyncMock, return_value=joke) as generate:
            await s.send_frame(request, "pause", 1, {})
            await s.model_event(dict(type="delta", step=6, speech_eligible=True, delta="好呀，讲个笑话吧。"), 10.1)
            await s.model_event(dict(type="final", step=6, state="complete", route="chat",
                                     committed=True, nlg="好呀，讲个笑话吧。"), 10.2)
            await asyncio.gather(*s.jobs)
            await s.events.put(("stop",))
            await s.dispatch()
        sent = [call.args[0] for call in ws.send_json.await_args_list]
        self.assertFalse(any(e.get("text") == "好呀，讲个笑话吧。" for e in sent))
        self.assertEqual([e["text"] for e in sent if e["type"] == "reply" and e["turn"] == 1], [joke])
        previous, question, *_ = generate.await_args.args
        self.assertEqual(previous, [["把空调调高一点。", "好的。"]])
        self.assertIn(request, question)
        self.assertIn("包袱", question)
        self.assertEqual(s.history[-1], [request, joke])
