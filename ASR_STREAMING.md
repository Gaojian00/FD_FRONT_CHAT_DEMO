# Qwen3-ASR 流式请求说明

本地 Demo 后端用一条 WebSocket 处理一个语音片段：连接建立后声明音频格式，边发送 PCM 音频边接收可修订的转写，音频发完后显式结束输入，收到最终转写再关闭连接。

## 接口与音频格式

| 项目 | 当前 Demo 使用的值 |
| --- | --- |
| ASR 网关地址 | `ws://llm.gk-public.prod.duiopen.com/proxy/v1/chat/completions/realtime`，可通过 `ASR_WS_URL` 覆盖 |
| GPU-010 上游 | `ws://10.141.23.16:18942/v1/realtime`，供具备对应集群网络权限的客户端使用 |
| 音频编码 | `pcm_s16le`，16,000 Hz，单声道，16 位有符号小端整数 |
| WebSocket 消息 | 会话控制与识别结果使用 JSON 文本帧。音频直接使用二进制帧，文件输入先去掉 WAV 容器头 |
| Demo 的实时分块 | 浏览器每 40 ms 发送 640 个采样点，即 1,280 字节。后端发给 ASR 的第一块可能包含更长的预录音 |

浏览器本身连接 Demo 的同源 `/ws`。自行编写 ASR 客户端时，使用表中的 ASR 地址即可。[D14 代理与端口映射](D14_GPU010_PROXY.md)

## 一段语音的消息顺序

| 顺序 | 方向 | 消息 | 客户端处理 |
| --- | --- | --- | --- |
| 1 | ASR → 客户端 | `{"type":"session.created"}` | WebSocket 建连后，等待服务端创建会话。 |
| 2 | 客户端 → ASR | `{"type":"session.start","sample_rate":16000,"channels":1,"audio_format":"pcm_s16le"}` | 声明接下来发送的音频格式。 |
| 3 | ASR → 客户端 | `{"type":"session.started"}` | 收到确认后开始发送音频，同时启动接收循环。 |
| 4a | 客户端 → ASR | 二进制 PCM 块，可连续多次 | 麦克风有新音频就发，上传和读取结果并行。 |
| 4b | ASR → 客户端 | `{"type":"transcription.partial","text":"…"}` | 用本次 `text` 更新当前语音片段的显示。每个音频块和转写事件之间没有一一对应关系。 |
| 5 | 客户端 → ASR | `{"type":"session.finish"}` | 最后一块音频已发出，继续读取同一条连接。 |
| 6 | ASR → 客户端 | `{"type":"transcription.done","text":"…"}` | 将该段文字定稿，然后关闭连接。此消息之前仍可能收到 `partial`。 |

**每条转写都是当前片段的完整文本。** 例如连续收到“请把右后”、“请把右后车窗”，应把当前显示更新为“请把右后车窗”。模型也可能改写或撤回先前识别的字，因此不能简单拼接两条 `text`。若事件带有 `audio_processed_seconds`，它表示已处理的音频时长，单位为秒。收到 `type: error` 时可读取 `error` 或 `message` 定位失败原因。

## 可直接运行的 Python 示例

从项目目录执行下面的命令。示例仅依赖 Python 标准库和项目已有的 `websockets`，将仓库里的车窗语音按实时速度送给 ASR。替换文件名即可测试其他同格式的 WAV。

```bash
cd /home/aispeech/work/codes/FD_FRONT_CHAT_DEMO
.venv/bin/python - tests/rear-right-window.wav <<'PY'
import asyncio
import json
import os
import sys
import wave

import websockets

URL = os.getenv("ASR_WS_URL", "ws://llm.gk-public.prod.duiopen.com/proxy/v1/chat/completions/realtime")

async def receive(ws):
    event = json.loads(await asyncio.wait_for(ws.recv(), timeout=45))
    if event["type"] == "error":
        raise RuntimeError(event.get("error") or event.get("message") or event)
    return event

async def expect(ws, kind):
    event = await receive(ws)
    if event["type"] != kind:
        raise RuntimeError(f"期望 {kind}，实际收到 {event}")

async def upload(ws, wav):
    clock = asyncio.get_running_loop()
    start = clock.time()
    while pcm := wav.readframes(640):
        await asyncio.sleep(max(0, start + wav.tell() / 16000 - clock.time()))
        await ws.send(pcm)
    await ws.send(json.dumps({"type": "session.finish"}))

async def main(path):
    with wave.open(path, "rb") as wav:
        if wav.getparams()[:3] != (1, 2, 16000) or wav.getcomptype() != "NONE":
            raise ValueError("需要 16 kHz、单声道、16 位未压缩 PCM WAV")
        async with websockets.connect(URL, open_timeout=10, close_timeout=2) as ws:
            await expect(ws, "session.created")
            await ws.send(json.dumps({"type": "session.start", "sample_rate": 16000,
                                      "channels": 1, "audio_format": "pcm_s16le"}))
            await expect(ws, "session.started")
            sender = asyncio.create_task(upload(ws, wav))
            try:
                while True:
                    event = await receive(ws)
                    if event["type"] in ("transcription.partial", "transcription.done"):
                        print(event["type"], event.get("text", ""), flush=True)
                    if event["type"] == "transcription.done":
                        break
                await sender
            finally:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)

asyncio.run(main(sys.argv[1]))
PY
```

2026-12-30 从本机经网关执行上述命令，收到以下结果。前两次临时转写都被后续快照修正：

```text
transcription.partial 钱。
transcription.partial 前排右后车。
transcription.partial 请把右后车窗打开。
transcription.done 请把右后车窗打开。
```

## ASR 如何接入全双工对话

- **开段与收尾。** 浏览器持续采音。VAD 检测到语音起点后，后端为该段排队建立 ASR 连接，并先送最多约 1 秒的预录音以保留句首。VAD 检测到段尾（默认停顿阈值 300 ms）后标记输入结束，发送完队列里的音频再发 `session.finish`。同一用户会话可包含多个语音片段，后端按片段顺序完成识别。[音频采集](static/capture.js) · [VAD 分段与 ASR 调用](session.py)
- **文字更新与状态判定。** 对有效转写，Demo 每次收到变化就用新快照计算 `replace_from` 和 `delta`，通过另一条 WebSocket 发给 Front V4。最新片段定稿后另发 `pause` 帧。界面上的 `incomplete`、`complete`、`ignore` 都由前台链路判定；“增量请求 → 首个状态 token”从后端发送该次文本更新给 Front V4 时开始计时。[ASR 与前台客户端](models.py)
