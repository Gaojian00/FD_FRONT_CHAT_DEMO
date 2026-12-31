"use strict";
const form = document.querySelector("#configForm");
const el = (tag, text) => {
  const node = document.createElement(tag);
  node.textContent = text;
  return node;
};
async function loadSettings() {
  const response = await fetch("/api/settings");
  if (!response.ok) throw Error("读取配置失败");
  const cfg = await response.json(), key = "fd-session-settings";
  const saved = JSON.parse(localStorage.getItem(key) || "{}");
  for (const [name, range] of [["vad_pause_ms", cfg.vad_range], ["timeout_ms", cfg.timeout_range]]) {
    const input = form.elements[name];
    [input.min, input.max] = range;
    input.value = saved[name] ?? cfg[name];
  }
  form.querySelector("button").disabled = false;
  form.onsubmit = e => {
    e.preventDefault();
    localStorage.setItem(key, JSON.stringify(Object.fromEntries(new FormData(form))));
    document.querySelector("#configStatus").textContent = "已保存，下次开始对话时生效。";
  };
  const runtime = document.querySelector("#runtime");
  for (const [label, value] of [["VAD 最长语音", cfg.max_speech_ms + " ms"], ["采集 / 播报采样率", cfg.input_rate + " / " + cfg.tts_rate + " Hz"], ["火山音色", cfg.speaker], ["车控模拟执行", cfg.mcp_delay_ms + " ms"], ["委托回执等待", cfg.delegate_delay_ms + " ms"]]) {
    runtime.append(el("dt", label), el("dd", value));
  }
  document.querySelector("#count").textContent = cfg.functions.length + " 项";
  for (const tool of cfg.functions) {
    const details = el("details", ""), summary = el("summary", tool.title + " · " + tool.name);
    details.append(summary, el("p", tool.description));
    const list = el("dl", ""), spec = tool.inputSchema;
    for (const [name, arg] of Object.entries(spec.properties)) {
      const limits = [arg.type, spec.required.includes(name) ? "必填" : "可选", arg.enum?.join(" / "),
        arg.minimum != null ? "最小 " + arg.minimum : "", arg.maximum != null ? "最大 " + arg.maximum : ""];
      list.append(el("dt", name), el("dd", limits.filter(Boolean).join(" · ") + "　" + (arg.description || "")));
    }
    details.append(list); document.querySelector("#catalog").append(details);
  }
}
loadSettings().catch(() => {document.querySelector("#configStatus").textContent = "配置加载失败，请刷新重试。";});
