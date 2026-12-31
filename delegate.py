"""Request a simulated execution result for a committed Front V4 delegation."""
import os
import re
from pathlib import Path

import httpx

URL = "https://apifusion.aispeech.com.cn/v1/chat/completions"
MODEL = "deepseek-v4-flash"
KEY_FILE = Path(__file__).resolve().parent / ".runtime/secrets/deepseek_api_key"
INSTRUCTION = (
    "你是车载全双工对话演示中的模拟执行器。根据最后一条用户请求，给出具体、简短、可供前台复述的中文模拟结果。"
    "对于查询、导航或多意图任务可以构造合理的示例数据，明确是模拟结果。"
    "多日行程从第1天到最后一天逐天列出，每天单独一行，格式为“第N天：地点、活动。”，"
    "每天保留一至两个具体地点或活动，模拟提示最多一句。不需要寒暄。"
    "不要声称已查询实时数据、操作设备或执行真实业务。"
)


DAY = re.compile(r"第\s*([0-9零〇一二两三四五六七八九十]+)\s*[天日]|(?<![a-z0-9])day\s*(\d+)\b", re.I)
DIGITS = str.maketrans("零〇一二两三四五六七八九", "001223456789")


def day_sections(text):
    """Read labeled day sections from both multiline receipts and one-line V4 speech."""
    clean = text.replace("**", "")
    matches = list(DAY.finditer(clean))
    sections = {}
    for i, match in enumerate(matches):
        number = (match[1] or match[2]).translate(DIGITS)
        if "十" in number:
            tens, _, units = number.partition("十")
            if not (tens or "1").isdigit() or not (units or "0").isdigit():
                continue
            day = 10 * int(tens or "1") + int(units or "0")
        else:
            day = int(number)
        stop = matches[i + 1].start() if i + 1 < len(matches) else len(clean)
        body = re.split(r"\n\s*(?:温馨提示|模拟提示|提示|备注|注意)[：:]", clean[match.end():stop])[0]
        body = " ".join(body.split()).strip(" ：:，,。；;、—-#|")
        if body:
            sections[day] = body
    return sections


def narration_question(result, days):
    if len(days) > 1:
        itinerary = "；".join(f"第{n}天：{body}" for n, body in days.items())
        return "请朗读下面的参考行程，按顺序说完每天的主要地点或活动：" + itinerary
    return "请用口语把下面模拟回执里的具体结果告诉我，保留地点、数值和结论：" + result


def itinerary_speech(generated, days):
    """Restore omitted daily facts from the same receipt before committing audio."""
    if len(days) < 2:
        return generated, []
    spoken = day_sections(generated)
    lines = []
    restored = []
    for day, source in days.items():
        candidate = spoken.get(day, "")
        stops = re.split(r"[，,。；;：:、—–→/（）()\s]+|或", source)
        if not any(len(stop) >= 2 and stop in candidate for stop in stops):
            candidate = source
            restored.append(day)
        lines.append(f"第{day}天，{candidate}")
    if not restored and list(spoken) == list(days):
        return generated, []
    return "模拟行程供参考。" + "；".join(lines) + "。", restored


def delegate_client():
    key = os.environ.get("DEEPSEEK_API_KEY") or (KEY_FILE.read_text().strip() if KEY_FILE.is_file() else "")
    headers = {"Authorization": "Bearer " + key} if key else {}
    return httpx.AsyncClient(headers=headers, timeout=httpx.Timeout(60, connect=10))


async def request_delegate(client, text, history, instruction=INSTRUCTION):
    if "Authorization" not in client.headers:
        raise RuntimeError("缺少 DeepSeek API 密钥")
    messages = [{"role": "system", "content": instruction}]
    for question, answer in history:
        messages.extend([{"role": "user", "content": question}, {"role": "assistant", "content": answer}])
    messages.append({"role": "user", "content": text})
    response = await client.post(URL, json={"model": MODEL, "messages": messages})
    response.raise_for_status()
    payload = response.json()
    try:
        result = payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError("DeepSeek 响应中缺少执行结果") from exc
    if not isinstance(result, str) or not result.strip():
        raise ValueError("DeepSeek 返回空执行结果")
    return result.strip()
