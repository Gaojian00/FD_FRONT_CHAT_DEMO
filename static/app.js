"use strict";
const $ = (id) => document.getElementById(id);
const labels = { incomplete: "等待续说", complete: "可接话", ignore: "忽略" };
const events = {
  asr: "首次转写",
  revision: "转写修订",
  resume: "继续说话",
  pause: "停顿",
  timeout: "静音超时",
};
const routes = { chat: "对话", function_call: "工具调用", delegate: "转交" };
const turns = new Map();
const frames = new Map();
let active = null,
  sequence = 0,
  totalFrames = 0,
  newestInput = 0;
const element = (tag, cls, text) => {
  const el = document.createElement(tag);
  el.className = cls;
  el.textContent = text ?? "";
  return el;
};
function notice(message = "") {
  $("notice").textContent = message;
  $("notice").hidden = !message;
}
function badge(text, state = "") {
  return element("span", "tag " + state, text);
}
function activity(text, on = true) {
  const el = $("activity");
  el.className = on ? "on" : "";
  el.replaceChildren(element("b", ""), document.createTextNode(text));
}
function connection(text, on = false) {
  $("connection").className = "pill" + (on ? " on" : "");
  $("connection").replaceChildren(
    element("b", ""),
    document.createTextNode(text),
  );
}
function stamp() {
  return new Date().toLocaleTimeString("zh-CN", { hour12: false });
}
function follow(pane, update) {
  const atEnd = pane.scrollHeight - pane.scrollTop - pane.clientHeight < 65;
  update();
  if (atEnd) pane.scrollTop = pane.scrollHeight;
}
const tracePane = $("frames");
let followTrace = true;
function nearEnd() {
  return tracePane.scrollHeight - tracePane.clientHeight - tracePane.scrollTop < 16;
}
function scrollLatest() {
  tracePane.scrollTop = tracePane.scrollHeight;
  followTrace = true;
  $("jumpLatest").hidden = true;
}
tracePane.addEventListener("scroll", () => {
  followTrace = nearEnd();
  $("jumpLatest").hidden = followTrace;
});
$("jumpLatest").onclick = scrollLatest;

function inputFrame(turn, step) {
  return frames.get(turn + "/" + step);
}
function findFrame(e) {
  if (!e.scope) return inputFrame(e.turn, e.step);
  return inputFrame(e.turn, e.source_step)?.generation?.get(e.scope + "/" + e.step);
}
function showTiming(e) {
  const frame = findFrame(e);
  if (!frame || e.stage !== "llm_ttft" || !Number.isFinite(e.ms) || frame.ttft !== undefined) return;
  frame.ttft = e.ms;
  if (frame.timing) displayTiming(frame);
  if (followTrace) scrollLatest();
}
function displayTiming(frame) {
  if (!frame.timing) {
    frame.timing = element("div", "frameMetrics", "等待首个状态 token");
    frame.state.after(frame.timing);
  }
  if (frame.ttft !== undefined) {
    frame.timing.textContent = frame.requestName + " → 首个状态 token · " +
      frame.ttft.toLocaleString("zh-CN", {maximumFractionDigits: 1}) + " ms";
  }
}
function terminalTiming(frame) {
  if (frame.timing && frame.ttft === undefined) frame.timing.textContent = "本帧未返回状态 token";
}
function turnFor(id) {
  if (turns.has(id)) return turns.get(id);
  const box = element("article", "turn");
  const head = element("div", "turnhead");
  const tag = badge("识别中");
  head.append(
    element("span", "frameId", "话轮 " + String(id).padStart(2, "0")),
    tag,
  );
  const heard = element("div", "utterance");
  const answer = element("div", "assistant");
  answer.hidden = true;
  box.append(head, heard, answer);
  $("chatEmpty").hidden = true;
  follow($("chat"), () => $("chat").append(box));
  const data = { box, tag, heard, answer, partialStep: null };
  turns.set(id, data);
  if (turns.size > 60) {
    const [old, value] = turns.entries().next().value;
    value.box.remove();
    turns.delete(old);
  }
  return data;
}
function setAnswer(id, text, isError = false) {
  const turn = turnFor(id);
  follow($("chat"), () => {
    turn.answer.hidden = !text;
    turn.answer.textContent = text;
    turn.answer.classList.toggle("warn", isError);
  });
}
function traceRow(turn, step, eventName) {
  const row = element("article", "frame");
  const header = element("div", "rowhead");
  header.append(
    element("b", "frameId", String(turn).padStart(2, "0") + " / " + String(step).padStart(2, "0")),
    element("span", "", eventName),
    element("time", "", stamp()),
  );
  row.append(header);
  $("frameEmpty").hidden = true;
  tracePane.append(row);
  const frame = { row };
  frames.set(turn + "/" + step, frame);
  if (frames.size > 160) {
    const [old, value] = frames.entries().next().value;
    const removedHeight = value.row.offsetHeight;
    value.row.remove();
    if (!followTrace) tracePane.scrollTop = Math.max(0, tracePane.scrollTop - removedHeight);
    frames.delete(old);
  }
  return frame;
}
function addState(frame, container, pending) {
  frame.state = element("div", "traceState");
  frame.state.append(badge(pending));
  container.append(frame.state);
}
function replyFrame(turn, step) {
  // A long-running delegate may finish after its original frame scrolled out of retention.
  return inputFrame(turn, step) || traceRow(turn, step, "较早话轮的回复");
}
function newGenerationFrame(e) {
  if (e.source_step == null) return;
  const parent = replyFrame(e.turn, e.source_step);
  if (!parent.details) {
    parent.details = element("details", "generation");
    parent.details.append(element("summary", "", "回复生成明细"));
    parent.generation = new Map();
    parent.row.append(parent.details);
  }
  const item = element("div", "generationFrame");
  const phase = e.event === "pause" ? "生成回复" : "提交请求";
  item.append(element("span", "frameId", "第 " + e.step + " 帧 · " + phase));
  const frame = {requestName: "回复生成请求"};
  addState(frame, item, "处理中");
  parent.generation.set(e.scope + "/" + e.step, frame);
  parent.details.append(item);
  if (followTrace) scrollLatest();
}
function showTraceReply(e, error = false) {
  if (e.step == null) return;
  const frame = replyFrame(e.turn, e.step);
  if (!frame.answer) {
    frame.answer = element("div", "traceReply");
    frame.row.insertBefore(frame.answer, frame.details || null);
  }
  frame.answer.replaceChildren(element("strong", "", error ? "话轮错误" : "助手回复"),
                               element("div", "", error ? e.message : e.text));
  frame.answer.classList.toggle("warn", error);
  if (followTrace) scrollLatest();
}
function newFrame(e) {
  if (e.scope) return newGenerationFrame(e);
  const turn = turnFor(e.turn);
  const frame = traceRow(e.turn, e.step, events[e.event] || e.event);
  frame.row.append(element("div", "snapshot", e.text));
  addState(frame, frame.row, "判定中");
  frame.requestName = e.event === "pause" ? "停顿请求" : e.event === "timeout" ? "静音超时请求" : "增量请求";
  if (["asr", "revision", "resume"].includes(e.event) && e.text !== turn.lastSnapshot) {
    displayTiming(frame);
  }
  turn.lastSnapshot = e.text;
  $("count").textContent = ++totalFrames + " 个输入帧";
  if (followTrace) scrollLatest();
  turn.heard.textContent = e.text;
  if (turn.partialStep !== null && turn.partialStep !== e.step) {
    setAnswer(e.turn, "");
    turn.partialStep = null;
  }
}
function label(e) {
  const frame = findFrame(e);
  if (!frame?.state) return;
  if (e.state === "complete") displayTiming(frame);
  if (["cancelled", "dropped", "error", "final"].includes(e.status)) terminalTiming(frame);
  if (e.state) frame.value = e.state;
  if (e.route) frame.route = e.route;
  const tags = [];
  if (frame.value)
    tags.push(badge(labels[frame.value] + " · " + frame.value, frame.value));
  if (frame.route && frame.route !== "none") tags.push(badge(frame.route));
  if (["cancelled", "dropped"].includes(e.status)) {
    const superseded = e.reason === "superseded";
    const tag = badge(superseded ? "已被新帧替代" : (e.status === "cancelled" ? "判定已取消" : "帧未受理"), "cancelled");
    tag.title = superseded ? "更新的转写或停顿帧已接手判定，本帧不会单独触发回复。" : (e.reason || "");
    tags.push(tag);
  }
  if (e.status === "error") tags.push(badge("判定失败", "cancelled"));
  if (tags.length) frame.state.replaceChildren(...tags);
  if (followTrace) scrollLatest();
  if (e.current && e.state) {
    const turn = turnFor(e.turn);
    turn.tag.textContent =
      labels[e.state] + (routes[e.route] ? " · " + routes[e.route] : "");
    turn.tag.className = "tag " + e.state;
  }
}
function setTTS(s) {
  if (s?.ws?.readyState === WebSocket.OPEN)
    s.ws.send(JSON.stringify({type: "tts", enabled: $("tts").checked}));
}
function probeClock(s) {
  s.probes = 0;
  s.bestRtt = Infinity;
  s.ws.send(JSON.stringify({type: "clock_ping", sent: performance.now()}));
}
function handle(e, s) {
  if (e.type === "latency") {
    const turn = turns.get(e.turn);
    if (turn && (!turn.latency || e.step >= turn.latency.step)) {
      follow($("chat"), () => showLatency(turn, e));
    }
  } else if (e.type === "ready") {
    setTTS(s);
    s.ready = true;
    probeClock(s);
    s.clockInterval = setInterval(() => probeClock(s), 30000);
    $("sessionId").textContent = "会话 " + e.session;
    s.since = performance.now();
    $("toggleText").textContent = "结束对话";
    connection("已连接", true);
    activity("正在聆听");
  } else if (e.type === "clock_pong") {
    const now = performance.now(), rtt = now - e.sent;
    if (rtt < s.bestRtt) {
      s.bestRtt = rtt;
      s.clockOffset = e.server_ms - (e.sent + now) / 2;
      s.clockError = rtt / 2;
      s.needAnchor = true;
    }
    if (++s.probes < 3) s.ws.send(JSON.stringify({type: "clock_ping", sent: performance.now()}));
  } else if (e.type === "activity") {
    if (e.phase === "speech") {
      s.inputBusy = true;
      s.inputSegment = e.segment;
      newestInput = Math.max(newestInput, e.turn);
    }
    activity(e.phase === "speech" ? "检测到语音" : "检测到停顿");
  } else if (e.type === "input_idle") {
    if (e.segment === s.inputSegment) {
      s.inputBusy = false;
      s.player.drain();
    }
  } else if (e.type === "interrupt") {
    newestInput = Math.max(newestInput, e.turn);
    s.player.interrupt(e.turn);
    activity("正在识别");
  } else if (e.type === "frame") {
    newFrame(e);
  } else if (e.type === "timing") {
    showTiming(e);
  } else if (e.type === "transcript") {
    if (e.text) newestInput = Math.max(newestInput, e.turn);
    turnFor(e.turn).heard.textContent = e.text;
    activity(e.final ? "转写已定稿 · 判定中" : "流式识别中");
  } else if (e.type === "frame_error") {
    const frame = findFrame(e);
    if (frame?.state) {
      terminalTiming(frame);
      frame.state.append(badge("判定失败 · " + e.message, "cancelled"));
    }
    if (followTrace) scrollLatest();
  } else if (e.type === "label") {
    label(e);
    if (e.current && e.status === "final" && !s.player.current)
      activity(e.state === "incomplete" ? "等待继续说话" : "正在聆听");
  } else if (e.type === "chat_refine") {
    s.foregroundCall = e.turn;
    const t = turnFor(e.turn);
    t.partialStep = null;
    setAnswer(e.turn, "");
    t.tag.textContent = "可接话 · 对话";
    activity("正在生成笑话");
  } else if (e.type === "delta") {
    const turn = turnFor(e.turn);
    turn.partialStep = e.step;
    setAnswer(e.turn, turn.answer.textContent + e.text);
  } else if (e.type === "call") {
    s.foregroundCall = e.turn;
    const t = turnFor(e.turn);
    const box = element("div", "toolbox");
    const toolTitle = {maps_weather: "高德天气查询", web_search: "网页搜索（模拟）"}[e.call.name] || "车控模拟执行";
    t.result = element("div", "receipt", "执行中");
    box.append(
      element("strong", "", toolTitle),
      element("code", "", e.call.name),
      element("code", "", JSON.stringify(e.call.arguments)),
      t.result,
    );
    t.box.insertBefore(box, t.answer);
    activity("等待工具回执");
  } else if (e.type === "receipt") {
    const t = turnFor(e.turn);
    if (t.result)
      t.result.textContent =
        "code " + e.code + " · " + e.message + " · " + e.call_id;
    if (t.result && e.data) {
      const detail = element("details", "timings");
      detail.append(element("summary", "", "查询结果"), element("pre", "toolData", JSON.stringify(e.data, null, 2)));
      t.result.after(detail);
    }
    if (e.turn >= newestInput) activity("回执已收到 · 生成确认语");
  } else if (e.type === "tts_open") {
    const frame = inputFrame(e.turn, e.step);
    if (frame) {
      frame.ttsStream = e.stream;
      frame.ttsTiming ||= element("div", "frameMetrics");
      frame.ttsTiming.textContent = "等待 TTS 首包";
      frame.row.insertBefore(frame.ttsTiming, frame.details || null);
    }
    if ($("tts").checked) s.player.open(e);
  } else if (e.type === "tts_first_packet") {
    const frame = inputFrame(e.turn, e.step);
    if (frame?.ttsStream === e.stream)
      frame.ttsTiming.textContent = "TTS 合成请求 → 首包 · " + e.ms + " ms";
  } else if (e.type === "tts_end") {
    s.player.finish(e.stream);
  } else if (e.type === "tts_discard" || e.type === "tts_error") {
    const frame = inputFrame(e.turn, e.step);
    if (frame?.ttsStream === e.stream && frame.ttsTiming.textContent === "等待 TTS 首包")
      frame.ttsTiming.textContent = "TTS 未收到首包";
    s.player.drop(e.stream, false);
    if (e.type === "tts_error") notice("话轮 " + e.turn + " 火山播报失败：" + e.message);
    s.player.drain();
  } else if (e.type === "reply") {
    showTraceReply(e);
    const t = turnFor(e.turn);
    t.partialStep = null;
    if (t.delegateStatus) t.delegateStatus.textContent = "Front V4 已生成播报文案";
    setAnswer(e.turn, e.text);
    if (s.foregroundCall === e.turn) s.foregroundCall = null;
    s.player.commit(e.stream, Boolean(e.request_id));
    s.player.drain();
  } else if (e.type === "delegate") {
    const t = turnFor(e.turn);
    const box = element("div", "toolbox");
    t.delegateStatus = element("div", "receipt", "已异步提交 · " + e.request_id);
    box.append(element("strong", "", "DeepSeek 模拟委托"), t.delegateStatus);
    t.box.insertBefore(box, t.answer);
  } else if (e.type === "delegate_result") {
    const t = turns.get(e.turn);
    if (t?.delegateStatus) {
      const detail = element("details", "timings");
      detail.append(element("summary", "", "模拟执行结果"), element("p", "", e.text));
      t.delegateStatus.before(detail);
      t.delegateStatus.textContent = "已收到结果 · 等待 2 秒后交给 Front V4";
    }
  } else if (e.type === "delegate_nlg") {
    const t = turns.get(e.turn);
    if (t?.delegateStatus) t.delegateStatus.textContent = "Front V4 正在生成播报文案";
  } else if (e.type === "turn_error") {
    showTraceReply(e, true);
    if (s.foregroundCall === e.turn) s.foregroundCall = null;
    s.player.drain();
    const t = turnFor(e.turn);
    if (t.delegateStatus) t.delegateStatus.textContent = "本轮委托失败";
    setAnswer(e.turn, e.message, true);
  } else if (e.type === "withdrawn") {
    const turn = turnFor(e.turn);
    turn.tag.textContent = e.echo ? "播报回声" : "转写已撤回";
    turn.heard.textContent = "—";
    setAnswer(e.turn, "");
  } else if (e.type === "echo") {
    activity("已过滤播报回声");
  } else if (e.type === "error") {
    throw new Error(e.message);
  }
}

const wave = $("wave");
const pen = wave.getContext("2d");
let peaks = [],
  db = -Infinity;
function draw() {
  const w = wave.clientWidth,
    h = wave.clientHeight,
    ratio = devicePixelRatio || 1;
  if (
    wave.width !== Math.round(w * ratio) ||
    wave.height !== Math.round(h * ratio)
  ) {
    wave.width = Math.round(w * ratio);
    wave.height = Math.round(h * ratio);
  }
  pen.setTransform(ratio, 0, 0, ratio, 0, 0);
  pen.clearRect(0, 0, w, h);
  pen.lineWidth = 1;
  pen.strokeStyle = "#29483e";
  pen.beginPath();
  for (let x = 0.5; x < w; x += 26) {
    pen.moveTo(x, 0);
    pen.lineTo(x, h);
  }
  for (let y = h / 2; y > 0; y -= 18) {
    pen.moveTo(0, y);
    pen.lineTo(w, y);
    pen.moveTo(0, h - y);
    pen.lineTo(w, h - y);
  }
  pen.stroke();
  pen.strokeStyle = "#7adbaa";
  pen.beginPath();
  pen.moveTo(0, h / 2);
  pen.lineTo(w, h / 2);
  pen.stroke();
  const gap = w / 144;
  pen.lineWidth = Math.max(1, gap * 0.52);
  pen.lineCap = "round";
  pen.beginPath();
  peaks.forEach((v, i) => {
    const x = (144 - peaks.length + i) * gap,
      amp = Math.min(1, Math.sqrt(v)) * h * 0.47;
    pen.moveTo(x, h / 2 - amp);
    pen.lineTo(x, h / 2 + amp);
  });
  pen.stroke();
}
new ResizeObserver(draw).observe(wave);
function meter(buffer) {
  const pcm = new Int16Array(buffer);
  let sum = 0,
    max = 0;
  for (const s of pcm) {
    const val = s / 32768;
    sum += val * val;
    max = Math.max(max, Math.abs(val));
  }
  peaks.push(max);
  if (peaks.length > 144) peaks.shift();
  db = 10 * Math.log10(sum / pcm.length || 0);
  $("level").firstChild.textContent =
    (isFinite(db) ? Math.max(-90, Math.round(db)) : "−∞") + " ";
  draw();
}
function clearView() {
  $("latencyDialog").close();
  $("chat")
    .querySelectorAll(".turn")
    .forEach((e) => e.remove());
  $("frames")
    .querySelectorAll(".frame")
    .forEach((e) => e.remove());
  followTrace = true;
  $("jumpLatest").hidden = true;
  $("sessionId").textContent = "Qwen3-ASR · Front V4";
  turns.clear();
  frames.clear();
  totalFrames = 0;
  newestInput = 0;
  $("frameEmpty").hidden = $("chatEmpty").hidden = false;
  $("count").textContent = "0 个输入帧";
  $("clock").textContent = "00:00";
}
async function microphone() {
  const options = {
    channelCount: 1,
    noiseSuppression: true,
    autoGainControl: true,
  };
  try {
    return await navigator.mediaDevices.getUserMedia({
      audio: { ...options, echoCancellation: { exact: "all" } },
    });
  } catch (e) {
    if (
      !["OverconstrainedError", "TypeError", "NotSupportedError"].includes(
        e.name,
      )
    )
      throw e;
    return navigator.mediaDevices.getUserMedia({
      audio: { ...options, echoCancellation: true },
    });
  }
}
async function start() {
  if (!isSecureContext || !navigator.mediaDevices?.getUserMedia) {
    notice(
      "麦克风需要安全连接。请使用本机 localhost 地址，或通过 HTTPS 打开。",
    );
    return;
  }
  notice();
  clearView();
  const s = { id: ++sequence, ready: false, inputBusy: false, foregroundCall: null };
  active = s;
  $("toggle").classList.add("stop");
  $("toggleText").textContent = "取消连接";
  connection("连接中");
  activity("等待麦克风授权");
  try {
    s.ctx = new AudioContext();
    await s.ctx.resume();
    s.ctx.onstatechange = () => { s.needAnchor = true; };
    s.player = new ReplyAudio(s, (turn, on, timing) => {
      if (s.ws.readyState === WebSocket.OPEN) s.ws.send(JSON.stringify({type:"playback", turn, active:on, ...timing}));
      if (active === s && !s.inputBusy) activity(on ? "正在播报 · 麦克风持续监听" : "正在聆听");
    }, (turn, text) => {
      const status = turns.get(turn)?.delegateStatus;
      if (status) status.textContent = text;
    });
    const stream = await microphone();
    if (active !== s) {
      stream.getTracks().forEach((t) => t.stop());
      return;
    }
    s.stream = stream;
    const track = stream.getAudioTracks()[0];
    const aec = track.getSettings().echoCancellation;
    $("aec").textContent =
      aec === "all"
        ? "全输出"
        : aec === true
          ? "系统 AEC"
          : aec === false
            ? "未开启"
            : "未报告";
    if (aec === false)
      notice("当前设备未开启回声消除。外放时可改用耳机或降低音量。");
    track.onended = () => {
      if (active === s) end("麦克风已断开");
    };
    await s.ctx.audioWorklet.addModule("/static/capture.js");
    if (active !== s) return;
    const source = s.ctx.createMediaStreamSource(stream);
    s.node = new AudioWorkletNode(s.ctx, "capture-16k");
    const silent = s.ctx.createGain();
    silent.gain.value = 0;
    source.connect(s.node).connect(silent).connect(s.ctx.destination);
    s.ws = new WebSocket(
      (location.protocol === "https:" ? "wss://" : "ws://") +
        location.host +
        "/ws?" + new URLSearchParams(JSON.parse(localStorage.getItem("fd-session-settings") || "{}")),
    );
    s.ws.binaryType = "arraybuffer";
    s.ws.onmessage = (msg) => {
      if (active !== s) return;
      try {
        if (msg.data instanceof ArrayBuffer) s.player.chunk(msg.data);
        else handle(JSON.parse(msg.data), s);
      } catch (e) {
        end(e.message);
      }
    };
    s.ws.onerror = () => {
      if (active === s) end("无法连接对话服务");
    };
    s.ws.onclose = () => {
      if (active === s) end("对话连接已断开，可重新开始");
    };
    s.node.port.onmessage = ({ data }) => {
      if (active !== s) return;
      const {pcm, endTime} = data;
      if (s.ready && s.ws.readyState === WebSocket.OPEN) {
        if (s.ws.bufferedAmount > 256000) {
          end("网络拥堵，音频积压，请重新连接");
          return;
        }
        const duration = pcm.byteLength / (2 * 16000);
        const start = endTime - duration;
        if (Number.isFinite(s.clockOffset) && (s.needAnchor || endTime - s.anchorTime >= 1 ||
            Math.abs(start - s.lastAudioEnd) > 0.0001)) {
          // Map the first captured sample of this packet onto the Demo's monotonic clock.
          const startMs = performance.now() + (start - s.ctx.currentTime) * 1000 + s.clockOffset;
          s.ws.send(JSON.stringify({type: "audio_clock", start_ms: startMs, uncertainty_ms: s.clockError}));
          s.anchorTime = endTime;
          s.needAnchor = false;
        }
        s.lastAudioEnd = endTime;
        s.ws.send(pcm);
      }
      meter(pcm);
    };
  } catch (e) {
    if (active === s)
      end(
        e.name === "NotAllowedError"
          ? "麦克风访问被拒绝，请在浏览器中允许录音。"
          : e.message,
      );
  }
}
function end(reason = "") {
  const s = active;
  if (!s) return;
  clearInterval(s.clockInterval);
  s.player?.clear();
  for (const frame of frames.values()) terminalTiming(frame);
  active = null;
  if (s.ws?.readyState === WebSocket.OPEN)
    s.ws.send(JSON.stringify({ type: "stop" }));
  s.ws?.close();
  if (s.node) {
    s.node.port.onmessage = null;
    s.node.disconnect();
  }
  s.stream?.getTracks().forEach((t) => t.stop());
  if (s.ctx?.state !== "closed") s.ctx?.close().catch(() => {});
  peaks = [];
  draw();
  $("level").firstChild.textContent = "−∞ ";
  $("aec").textContent = "待检测";
  connection("未连接");
  activity("麦克风未开启", false);
  $("toggle").classList.remove("stop");
  $("toggleText").textContent = "开始对话";
  notice(reason);
}
$("toggle").onclick = () => (active ? end() : start());
$("tts").onchange = () => {
  if (!$("tts").checked) active?.player?.clear();
  setTTS(active);
};
window.addEventListener("pagehide", () => end());
setInterval(() => {
  if (!active?.since) return;
  const elapsed = Math.floor((performance.now() - active.since) / 1000);
  $("clock").textContent = [Math.floor(elapsed / 60), elapsed % 60]
    .map((n) => String(n).padStart(2, "0"))
    .join(":");
}, 500);
