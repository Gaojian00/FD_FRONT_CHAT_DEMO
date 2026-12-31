# 声序 · 全双工对话台

在浏览器中持续采集麦克风，通过 D14 的流式 ASR 和 Front V4 展示每次文本修订、停顿、话轮状态与最终路由。右侧按输入帧显示转写、状态和延时。每次 ASR 文本更新显示一项从发送增量请求到收到该帧首个状态 token 的延时。最终回复显示在触发它的输入帧下。上翻可停在历史位置，点击「回到最新」恢复跟随。

## 打开 Demo

本机打开 **http://127.0.0.1:8796/**。同一内网的其他电脑打开 **https://172.16.30.128:9447/**。本机内网网卡的 TCP 9447 端口将页面和语音 WebSocket 的 TLS 连接转发到本机 HTTPS 服务（127.0.0.1:9446）。HTTPS 使用本机生成的测试证书，首次访问时在浏览器中信任证书。点击「开始对话」，允许麦克风，说「请把右后车窗打开」后停顿。「火山播报」开关控制当前会话的云端合成和浏览器播放。

当前机器已准备项目内的 `.venv`，HTTP、HTTPS 和内网端口转发分别运行在用户级临时服务中。查看或停止本次启动的实例：

```bash
systemctl --user status fd-front-chat-demo.service fd-front-chat-demo-https.service fd-front-chat-demo-lan.service
systemctl --user stop fd-front-chat-demo-lan.service fd-front-chat-demo-https.service fd-front-chat-demo.service
```

在项目目录中手动前台启动，按 Ctrl+C 停止。两个入口各用一个终端，也可只运行所需入口。

```bash
cd /home/aispeech/work/codes/FD_FRONT_CHAT_DEMO
./run.sh http
```

```bash
./run.sh https
```

重新登录或重启机器后，如需恢复内网转发，先启动 HTTPS 服务，再在另一个终端运行：

```bash
systemd-run --user --unit=fd-front-chat-demo-lan --collect \
  --property=Restart=on-failure --property=RestartSec=3s \
  /usr/bin/systemd-socket-activate --listen=172.16.30.128:9447 \
  /lib/systemd/systemd-socket-proxyd 127.0.0.1:9446
```

内网地址发生变化时，将监听地址改为新的网卡地址，并用相同的 `DEMO_IP` 启动 HTTPS 服务以更新证书。

新机器使用 Linux x86-64、Python 3.10+、coreutils 和 OpenSSL。首次启动自动安装项目依赖。用 `PYTHON_BIN` 指定解释器，`DEMO_PORT` 和 `DEMO_HTTPS_PORT` 可覆盖端口。多网卡机器用 `DEMO_IP` 指定笔记本可访问的 IPv4 地址，以便生成对应的证书。`.runtime/` 保存运行日志、测试证书和临时文件。

## 实时话轮

- 麦克风通过 AudioWorklet 连续发送 40 ms 的 16 kHz 单声道 PCM16。项目内的 ICAR VAD 检测语音起止，保留语音起点的预录音，默认停顿为 300 ms。回复和播报期间继续采音。
- ASR 每次修订文本时，Demo 按 V4 上一条已确认接收（`accepted`）的快照计算 `replace_from` 和 `delta`。若旧停顿或静音超时判定已关闭 V4 话轮，而用户已经续说，Demo 用当前完整转写重建 V4 会话。页面上的帧号连续，超时 ticket 使用对应 V4 会话的编号。ASR 定稿后单独提交空增量 `pause`。界面根据话轮和 `step` 对应显示 `incomplete`、`ignore`、`complete`，只有上游取消原因是 `superseded` 时显示「已被新帧替代」。例如最后一份转写仍在判定时，停顿帧到达，模型改用同样的文字加停顿信息进行判定。
- `incomplete` 表示继续听。V4 在 `pause` 或 `timeout` 帧上才允许提交 `complete`。若停顿仍判为 `incomplete`，再持续静音 1.5 秒，Demo 使用先前停顿的 ticket 请求一次 `timeout` 判定。`ignore` 结束候选话轮。`complete/chat` 展示流式回复，将可播报的文本增量送入火山 TTS，在模型提交后开始播放对应的音频流。新话轮被判定可接话时停止先前播报。`delegate` 创建独立后台任务，主会话立即接受下一轮语音。
- 收到「讲个笑话」之类的请求时，若主模型只返回应答语，Demo 在独立的 V4 会话里带上真实对话历史和原请求，明确要求两三句口语讲出铺垫和包袱。可在对应输入帧的「回复生成明细」查看这次请求，完成后在原话轮播报。
- `complete/function_call` 生成唯一调用 ID，等待 **500 ms**，产生 `code=0`、`message=执行成功` 的模拟回执。UI 显示函数名、参数、回执和最终模型回复。模拟过程不连接车辆。
- 当前部署的 V4 接受 `reset/history` 和 `update`。Demo 将原请求、函数参数和模拟回执放进独立的 V4 确认会话历史，询问执行结果，取得 `complete/chat` 的 NLG 后播报。确认失败时保留成功回执并显示模型错误。主对话保留最近六轮文本。

## 工具与配置

在主页右上角打开「工具与配置」，可以查看当前 14 个车控函数、高德天气和模拟搜索的参数、必填项、枚举和取值范围。VAD 停顿阈值与续说等待时间保存在当前浏览器，在下次开启会话时传给服务端。HTTP 和 HTTPS 有独立的浏览器存储。

主会话使用 D14 上的 `fd-demo` 提示词配置。提示词要求对无语义音节、明确对乘客说的话、节目播报输出 `ignore`。对典型填充音和旁人招呼，Demo 还会在语义状态、停顿、超时和播报链路上统一拒识。回复生成使用独立的 V4 会话。

`maps_weather(city)` 使用与旧 Demo 相同的高德 MCP。服务端从 `AMAP_MCP_URL` 或私有文件 `.runtime/secrets/amap_mcp_url` 读取地址。`web_search(query)` 通过 DeepSeek 生成明确标注的模拟摘要。查询异步执行，工具回执和前台生成的回复均关联原始话轮及调用 ID。查询失败也会返回失败回执交给前台生成说明。

`front_profile/profile.json` 定义 Demo 扩展提示词和查询参数。重新部署同版 V4 时，在模型服务端运行 `python3 install.py /path/to/deployed/model`（安装脚本与 profile.json 放在同一目录），然后重启对应 V4 服务。主会话通过 `X-Front-Profile: fd-demo` 选择扩展。车控清单来自部署目录的 `merged_functions_v2.5.json`。

## 前台与后台委托

Front V4 在主会话里判定话轮和路由。收到已提交的 `complete/delegate` 时，服务端为原话轮分配 `request_id`，在独立异步任务中请求 API Fusion 的 `deepseek-v4-flash`。请求带当前用户文本和最近六轮对话。DeepSeek 只模拟执行，返回的内容可以在原话轮里展开查看。

从收到 DeepSeek 结果开始等待 **2 秒**，再将结果放入独立 Front V4 会话的历史，将具体回执内容放进当前播报请求，让 V4 生成中文 NLG。多日行程按日期顺序核对，每天至少保留回执中的地点或活动；若 V4 漏报，则在提交给浏览器播放前用本次回执的对应条目补齐。浏览器在原话轮显示并播报这份 NLG。委托等待期间可以继续车控或聊天。若委托回复到达时用户正在说话、等待当前车控确认或已有播报，先显示文字，空闲后按结果到达顺序播报。关闭播报会清空语音队列。结束会话会取消该会话未完成的任务。请求失败只在所属话轮显示并记录。

HTTPS 与 HTTP 进程启动时从 `DEEPSEEK_API_KEY` 或项目私有文件 `.runtime/secrets/deepseek_api_key` 读取密钥。修改后重启相应服务。浏览器只向本地 Demo 建立 WebSocket 连接。

## ASR 增量请求的首状态 token 延时与后台日志

右侧「增量请求 → 首个状态 token」按 ASR 文本更新帧计时。Demo 准备好本次修订的 `replace_from` 和 `delta` 后，在向 Front V4 的 WebSocket 发送 `update` 前记录起点，在读取到同一请求的首个非空 `state` 时记录终点。两者使用 Demo 服务端的同一单调时钟，差值以毫秒展示，包含请求传输、上游排队、推理和状态回传。

转写新增、改写或删除文字时，每次请求独立计时。一帧返回多个事件时只取第一个状态 token。状态返回前被替代的帧显示「本帧未返回状态 token」。每个「可接话 · complete」标签旁也显示该帧的首状态 token 延时。停顿、静音超时、内部回复生成使用各自的请求发送时间作为起点。日志中的 `event=timing`、`stage=llm_ttft` 可通过会话号、话轮和帧号核对。已有的逐字声学估算可在后台通过 `event=word_latency` 查看。

HTTP 和 HTTPS 共用 SQLite 日志库 `.runtime/logs/events.sqlite3`。专用线程写入会话、识别文本、判定、委托结果、异常和逐帧 TTFT，默认保留 14 天。原始音频和 API 密钥不进入此库。在项目目录运行：

```bash
.venv/bin/python audit.py -f
.venv/bin/python audit.py --session "替换为页面会话号" --turn 1 --event timing --limit 200
.venv/bin/python audit.py --session "替换为页面会话号" --turn 1 --event word_latency --limit 200
.venv/bin/python audit.py --level ERROR
```

每个实际发起的 TTS 合成请求在原输入帧展示首包延时。从服务端以第一段文本创建合成流开始，到火山返回第一个非空 PCM 包为止，包括连接和会话建立时间。日志 `event=tts_first_packet` 带话轮、帧号、流号和毫秒数。忽略帧和关闭 TTS 的会话没有合成请求。

## 火山双向流式 TTS

服务端连接 `wss://openspeech.bytedance.com/api/v3/tts/bidirection`，以 `X-Api-Key` 和 `X-Api-Resource-Id: seed-tts-2.0` 鉴权。默认音色为 `zh_female_vv_uranus_bigtts`。密钥从服务端环境变量 `VOLC_TTS_API_KEY` 或仅当前用户可读的 `.runtime/secrets/volc_tts_api_key` 加载，可以通过 `VOLC_TTS_SPEAKER` 更换同一资源下已开通的音色。项目内的二进制协议模块来自[官方双向 WebSocket 协议包](https://portal.volccdn.com/obj/volcfe/cloud-universal-doc/upload_5ec6e28945592c909158dc1e2cf9a89c.zip)。

主对话以及车控、委托回执的 NLG 文本增量通过 `TaskRequest` 连续输入。收到最终确认后结束文本输入，音频以 24 kHz 单声道 PCM16 分块发往浏览器。浏览器通过 Web Audio 排程播放。合成可以在回复定稿前开始，播放从模型提交后的第一块可用音频开始，被新帧替代的候选回复会取消。播放期间持续接收音频和 ASR 修订。当前用户输入帧首次返回可接话状态 `complete` 时，立即停止上一轮正在播放的语音。等待续说、忽略、过期帧和后台回复生成的状态都会让当前播报继续。关闭播报或结束会话也会停止音频。火山请求失败时界面显示错误，文字对话可以继续。

## 笔记本外放

采集时优先请求 `echoCancellation: {exact: "all"}`，并开启降噪和自动增益。不支持该模式时回退至浏览器原生 AEC。音频监视器根据麦克风轨道的实际设置显示「全输出」「系统 AEC」「未开启」或「未报告」。浏览器播报开始和结束时向服务端报告话轮，残余回声还会与该话轮的实际播报文本比对，匹配的转写会被过滤或撤回。

在笔记本上开启外放，先听一次完整确认语，再在下一次播报中插话。观察确认语是否被重复接话，以及真实插话能否进入新一轮。原生 AEC 的声学效果取决于浏览器、驱动、音量和麦克风位置。

## 上游与回放验证

| 环境变量 | 默认 WebSocket 地址 |
|---|---|
| `ASR_WS_URL` | `ws://llm.gk-public.prod.duiopen.com/proxy/v1/chat/completions/realtime` |
| `FRONT_WS_URL` | `ws://llm.gk-public.prod.duiopen.com/proxy/v1/chat/completions/front/stream` |

浏览器只连接本应用的 `/ws`。本地 `/health` 提供应用状态和采样参数。以下命令将附带的合成中文语音实时送入同一条音频链路，检查流式转写、状态标签、右后车窗函数参数、回执关联和 V4 确认语。

```bash
.venv/bin/python tests/smoke.py
.venv/bin/python tests/smoke.py --overlap
```

本机实测转写为「请把右后车窗打开。」，收到 `controlCarWindow(action=OPEN, position=REAR_RIGHT)`，随后收到 `code=0`，V4 确认语为「右后车窗已经打开了。」。浏览器通过 Web Audio 播放服务端转发的火山音频。物理外放效果需要在目标笔记本上试听。

`--overlap` 先播放「帮我找一个有遮阳棚的车位，再看看附近哪个公园凉快」，在收到委托事件后用同一条 WebSocket 播放「请把右后车窗打开」。脚本检查第二轮在委托回复前获得转写、两个回复各自匹配话轮、各帧 TTFT 与请求对应以及两轮的火山 PCM 流均完整返回。本机通过内网 TLS 入口回放可运行：

```bash
SSL_CERT_FILE="$PWD/.runtime/demo.crt" .venv/bin/python tests/smoke.py --overlap --url wss://172.16.30.128:9447/ws
```

