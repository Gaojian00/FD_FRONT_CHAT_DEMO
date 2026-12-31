"use strict";

const latencyRoutes = {
  chat: "闲聊", function_call: "工具调用", delegate: "异步委托",
  incomplete: "等待续说", ignore: "忽略",
};
const latencyStatus = {
  muted: "播报已关闭", synthesizing: "合成中", queued: "等待音频或排队",
  playing: "正在播放", finished: "播放结束", interrupted: "已打断",
  tts_error: "合成失败", tts_discard: "已撤销", error: "请求失败",
};

function duration(value) {
  return Number.isFinite(value) ? value.toLocaleString("zh-CN", {maximumFractionDigits: 1}) + " ms" : "待返回";
}

function showLatency(turn, sample) {
  turn.latency = sample;
  const dialog = $("latencyDialog");
  if (!turn.latencyButton) {
    const button = element("button", "latencyLink");
    button.type = "button";
    button.setAttribute("aria-haspopup", "dialog");
    button.onclick = () => {
      dialog.dataset.turn = String(sample.turn);
      renderLatency(turn.latency);
      dialog.showModal();
      $("latencyBody").scrollTop = 0;
    };
    turn.box.append(button);
    turn.latencyButton = button;
  }
  const m = sample.marks;
  const button = turn.latencyButton;
  button.replaceChildren(element("strong", "", "全链路耗时"));
  const secondary = sample.route === "function_call"
    ? [sample.local_call ? "函数组装" : "完整函数", sample.local_call ? m.local_call : m.decision]
    : sample.route === "delegate" ? ["委托执行", m.work_end - m.work_start] : ["首段正文", m.text];
  for (const [name, ms] of [
    ["首状态", m.state], secondary, ["前台 → TTS", m.tts_open],
    ["TTS 首包", m.tts_first_packet - m.tts_open],
  ]) {
    if (Number.isFinite(ms)) button.append(element("span", "", name + " " + duration(ms)));
  }
  button.append(element("span", "latencyArrow", "查看 ›"));
  if (dialog.open && dialog.dataset.turn === String(sample.turn)) renderLatency(sample);
}

function renderLatency(sample) {
  const m = sample.marks;
  const body = $("latencyBody");
  const route = latencyRoutes[sample.route] || sample.route;
  const trigger = sample.trigger === "timeout" ? "静音超时" : "停顿";
  const title = ["话轮 " + sample.turn, route, sample.tool, latencyStatus[sample.status]];
  $("latencyTitle").textContent = title.filter(Boolean).join(" · ");
  const lead = element("p", "latencyOrigin", "0 ms  ·  第 " + sample.step + " 帧 " + trigger + "请求发往 Front V4");
  const overview = element("div", "latencyTotals");
  for (const [name, amount] of [
    ["首个状态 token", m.state],
    ["前台 → TTS 请求", m.tts_open],
    ["TTS 请求 → 首包", m.tts_first_packet - m.tts_open],
    ["前台 → 预计首播", m.play],
  ]) {
    if (!Number.isFinite(amount)) continue;
    const stat = element("div", "");
    stat.append(element("span", "", name), element("strong", "", duration(amount)));
    overview.append(stat);
  }
  const content = document.createDocumentFragment();
  content.append(lead, overview);
  const before = element("div", "latencyInput");
  for (const [name, start, end] of [
    ["VAD 段首 → 启动 ASR", m.vad_start, m.asr_start],
    ["ASR 请求 → 首次转写", m.asr_start, m.asr_text],
    ["VAD 段尾 → ASR 定稿", m.vad_end, m.asr_done],
    ["ASR 定稿 → 本帧", m.asr_done, 0],
    ["续说等待", m.wait_start, 0],
  ]) {
    if (Number.isFinite(end - start) && end >= start) before.append(element("span", "", name + " " + duration(end - start)));
  }
  if (before.childElementCount) content.append(before);

  const chart = element("div", "latencyChart");
  const endTime = Math.max(1, ...Object.values(m));
  function span(group, label, start, end) {
    if (!Number.isFinite(end - start) || end < start) return;
    const row = element("div", "latencyRow " + group);
    const track = element("div", "latencyTrack");
    const bar = element("i", "");
    bar.style.left = 100 * start / endTime + "%";
    bar.style.width = 100 * (end - start) / endTime + "%";
    track.append(bar);
    const interval = element("span", "latencyInterval", duration(start) + " → " + duration(end));
    row.append(element("span", "latencyLabel", label), track,
               element("strong", "", duration(end - start)), interval);
    chart.append(row);
  }
  const heading = element("div", "latencyRow latencyColumns");
  for (const col of ["阶段", "时间轴", "耗时", "起点 → 终点"]) heading.append(element("span", "", col));
  chart.append(heading);
  span("front", "前台 → 首状态", 0, m.state);
  span("front", "前台 → 路由", 0, m.route);
  if (sample.route === "function_call") {
    span("front", sample.local_call ? "前台 → 本地组装函数" : "前台 → 完整 Function Call",
         0, sample.local_call ? m.local_call : m.decision);
  }
  span("front", "前台 → 判定定稿", 0, m.decision);
  const delegated = sample.route === "delegate";
  const work = delegated ? "DeepSeek 委托" : "工具执行";
  span("work", "决策定稿 → 开始执行", m.decision, m.work_start);
  span("work", work + (sample.tool_code ? " · 失败" : ""), m.work_start, m.work_end);
  span("work", "委托回执等待", m.work_end, m.wait_end);
  span("nlg", "执行回执 → NLG 建连", m.result, m.nlg_start);
  span("nlg", "NLG 建连与重置", m.nlg_start, m.nlg_input);
  span("nlg", "NLG 首帧 → 生成帧", m.nlg_input, m.nlg_sent);
  span("nlg", "生成请求 → 首状态", m.nlg_sent, m.nlg_state);
  const sent = m.nlg_sent ?? 0;
  span("nlg", "生成请求 → 首段正文", sent, m.text);
  span("nlg", "生成请求 → 完整正文", sent, m.nlg_final);
  span("nlg", "生成请求 → TTS 请求", m.nlg_sent, m.tts_open);
  span("nlg", "前台 → 文案确认", 0, m.confirmed);
  span("speech", "前台 → TTS 请求", 0, m.tts_open);
  for (const attempt of sample.syntheses) {
    if (attempt.discarded) {
      const times = attempt.marks;
      span("speech", "已撤销的合成 · 流 " + attempt.stream, times.tts_open, times.tts_discard);
    }
  }
  span("speech", "前台 → 首次发文本给火山", 0, m.tts_submit);
  span("speech", "TTS 请求 → 首次发文本", m.tts_open, m.tts_submit);
  span("speech", "首次发文本 → 首包", m.tts_submit, m.tts_first_packet);
  span("speech", "TTS 请求 → 首包", m.tts_open, m.tts_first_packet);
  span("speech", "前台 → 音频首包", 0, m.tts_first_packet);
  span("speech", "TTS 请求 → 合成流结束", m.tts_open, m.tts_end);
  span("output", "首包 → 浏览器收到", m.tts_first_packet, m.browser_pcm);
  span("output", "浏览器缓存等待定稿", m.browser_pcm, m.browser_commit);
  span("output", "定稿后等待首包", m.browser_commit, m.browser_pcm);
  span("output", "就绪 → 预计首播", Math.max(m.browser_commit, m.browser_pcm), m.play);
  span("output", "前台 → 预计首播", 0, m.play);
  content.append(chart);

  const counts = element("div", "latencyCounts");
  const totals = element("div", "latencyTokens");
  if (sample.front_tokens != null) {
    const nlg = m.nlg_sent != null && sample.nlg_tokens != null ? " · 回复生成 " + sample.nlg_tokens : "";
    totals.append(element("span", "", "模型输出 token　主请求 " + sample.front_tokens + nlg));
  }
  if (totals.childElementCount) counts.append(totals);
  for (const attempt of sample.syntheses) {
    const line = element("div", "latencyTokens");
    const count = attempt.trigger_tokens;
    const bodyCount = attempt.first_tokens;
    const unknown = m.nlg_final == null && !attempt.discarded ? "待定稿" : "无法对齐";
    const tag = attempt.discarded ? "已撤销" : attempt.finalized ? "定稿后提交" : "增量提交";
    line.append(element("span", "", "流 " + attempt.stream + " · " + tag),
      element("strong", "", "触发 TTS 时已输出 " + (count == null ? unknown : count + " token")),
      element("span", "", "首段正文 " + (bodyCount == null ? unknown : bodyCount + " token") +
        " · " + attempt.first_chars + " 字符"));
    counts.append(line);
  }
  if (counts.childElementCount) content.append(counts);
  const foot = element("div", "latencyNote");
  const uncertainty = sample.clock_uncertainty;
  foot.append(element("span", "", "并行阶段有重叠。首播按浏览器音频排程估算" +
    (Number.isFinite(uncertainty) ? "，时钟同步误差约 ±" + duration(uncertainty) : "") + "。"));
  const link = element("a", "", "计时与 token 口径");
  link.href = "/settings#chain-metrics";
  link.target = "_blank";
  link.rel = "noopener";
  foot.append(link);
  content.append(foot);
  body.replaceChildren(content);
}
