# D14 GPU-010 的模型服务如何接到本地 Demo

本地 Demo 后端主动连到 `llm.gk-public.prod.duiopen.com`。它为 ASR 和 Front V4 分别建立一条 WebSocket 连接，网关根据请求路径把流量送入 D14 代理，再由 Nginx 转发到对应的模型端口。浏览器只连接本地 Demo，因此使用者的电脑只需要能访问 Demo 的内网 HTTPS 地址。

## 一次对话经过哪些节点

```text
内网电脑的浏览器
  │  HTTPS 页面、WSS /ws，目标 172.16.30.128:9447
  ▼
本地 Demo 主机上的 systemd TCP 转发
  │  9447 → 127.0.0.1:9446，TLS 在 9446 的 Demo 服务终止
  ▼
本地 Demo 后端（FastAPI）
  │  分别建立两条 ws:// 连接，使用网关默认端口 80
  ▼
llm.gk-public.prod.duiopen.com/proxy/v1/chat/completions
  │  平台网关转发到 D14 代理入口
  ▼
D14 Nginx（本地配置副本中 listen 8080）
  ├─ /realtime     → 10.141.23.16:18942/v1/realtime       → Qwen3-ASR
  └─ /front/stream → 10.141.23.16:18943/v1/front/stream  → Front V4
```

图中最后两条分支展示的是公共前缀之后的路径。ASR 连接上传 PCM 音频并返回转写，Front 连接上传文本增量、停顿等事件并返回状态和回复。两条连接都由本地后端发起。若浏览器就在 Demo 主机上，也可以从 `http://127.0.0.1:8796/` 进入同一个应用。

## 两条模型路由

| 模型 | 本地后端连接的完整 URL | D14 Nginx 配置副本中的上游 |
| --- | --- | --- |
| Qwen3-ASR | `ws://llm.gk-public.prod.duiopen.com/proxy/v1/chat/completions/realtime` | `http://10.141.23.16:18942/v1/realtime` |
| Front V4 | `ws://llm.gk-public.prod.duiopen.com/proxy/v1/chat/completions/front/stream` | `http://10.141.23.16:18943/v1/front/stream` |

这里的 `/proxy/v1/chat/completions` 是网关路由前缀。Nginx 用两个精确匹配的 `location =` 选出服务，`proxy_pass` 将外部路径改写为模型实际监听的路径。虽然上游地址写成 `http://`，握手后承载的是双向 WebSocket 帧。两个 location 都使用这些设置：

```nginx
proxy_http_version 1.1;
proxy_set_header Upgrade $http_upgrade;
proxy_set_header Connection "upgrade";
proxy_read_timeout 300s;
proxy_send_timeout 300s;
```

本地后端的默认地址定义在 [models.py](models.py)，可通过 `ASR_WS_URL` 和 `FRONT_WS_URL` 覆盖。主对话连接 Front 时额外发送 `X-Front-Profile: fd-demo`，用来选择 Demo 提示词与工具定义。

## 如何核对线上配置

- **D14 的配置以远端文件为准。** 在 GPU-010 的管理环境查看 `/aistor/hpc_stor01/home/xueliang.wu/nginx_proxy/nginx_llm_proxy.conf`。本文列出的 `8080`、上游 IP 和端口来自 [本地配置副本](/home/aispeech/nginx_llm_proxy.conf)。副本中的前台注释仍标作 V3，当前 Demo 客户端使用 V4 协议。
- **002 的角色。** 本机 SSH 配置中的 `d14-hpc-debuggpu-002` 指向调试节点 `10.141.23.80`。可以从有权限的 D14 节点分段检查网络。仅凭本地网关握手成功，无法确定平台网关的内部下一跳，也无法判断 002 在代理部署前是否能直连 010。
- **本次核对范围（2026-12-30）。** 本机实测两条网关 WebSocket 均完成应用层握手，Demo 内网 HTTPS 健康检查也通过。D14 跳板机拒绝了本次 SSH 认证，因此线上容器挂载、实际加载的配置和平台网关内部映射未独立核验。

需要在 GPU-010 上核对时，先确认两个模型的健康状态、远端配置与 Nginx 容器：

```bash
curl -fsS --max-time 5 http://10.141.23.16:18942/health
curl -fsS --max-time 5 http://10.141.23.16:18943/health
cat /aistor/hpc_stor01/home/xueliang.wu/nginx_proxy/nginx_llm_proxy.conf
aidocker ps
```

核对容器挂载与这份配置的对应关系。如果已经修改远端配置，在确认容器 ID 后按现有部署方式执行 `aidocker restart <Nginx容器ID>`。随后从本地重新做下面的握手检查。日常使用 Demo 无需保持 SSH 窗口开启。

## 从本地验证

在 Demo 主机执行以下命令。它复用项目的 WebSocket 客户端，不依赖麦克风，也不调用车控或委托服务。

```bash
cd /home/aispeech/work/codes/FD_FRONT_CHAT_DEMO
.venv/bin/python - <<'PY'
import asyncio
from models import ASR_URL, FRONT_URL, connect, receive, send

async def check():
    async with connect(ASR_URL) as ws:
        print("ASR", ASR_URL, (await receive(ws))["type"])
        await send(ws, dict(type="session.start", sample_rate=16000,
                            channels=1, audio_format="pcm_s16le"))
        print("ASR start", (await receive(ws))["type"])
    async with connect(FRONT_URL, extra_headers={"X-Front-Profile": "fd-demo"}) as ws:
        await send(ws, dict(type="reset", history=[]))
        print("Front", FRONT_URL, (await receive(ws))["type"])

asyncio.run(asyncio.wait_for(check(), timeout=20))
PY
```

本次返回的事件依次是 `session.created`、`session.started` 和 `reset`。这验证了本地后端到两个模型的双向消息链路。内网浏览器入口可以另外检查：

```bash
curl --cacert .runtime/demo.crt -fsS https://172.16.30.128:9447/health
```

这个健康接口由本地 FastAPI 返回。若页面能打开但模型没反应，先执行 WebSocket 握手检查。若 GPU-010 上两个健康接口正常，而网关握手失败，则核对完整路径、Nginx 的 Upgrade 配置及平台网关到代理入口的转发。若两个模型握手均成功，但其他电脑打不开页面，则检查本地 `9447 → 9446` 转发、内网连通性和浏览器证书信任。
