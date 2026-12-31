"use strict";

// PCM can arrive before V4 commits the final text. Only committed streams enter playback.
class ReplyAudio {
  constructor(session, onPlayback, onStatus) {
    this.session = session;
    this.onPlayback = onPlayback;
    this.onStatus = onStatus;
    this.streams = new Map();
    this.queue = [];
    this.current = null;
    this.completedTurn = 0;
  }

  open(e) {
    if (this.streams.has(e.stream)) return;
    this.streams.set(e.stream, {
      id: e.stream, turn: e.turn, step: e.step, rate: e.sample_rate, buffers: [], nodes: new Set(),
      ended: false, started: false, next: 0, carry: null,
    });
  }

  chunk(packet) {
    const view = new DataView(packet);
    const stream = this.streams.get(view.getUint32(0));
    if (!stream) return;
    stream.firstPcm ??= performance.now();
    let bytes = new Uint8Array(packet, 4);
    if (stream.carry !== null) {
      const joined = new Uint8Array(bytes.length + 1);
      joined[0] = stream.carry;
      joined.set(bytes, 1);
      bytes = joined;
    }
    stream.carry = bytes.length % 2 ? bytes[bytes.length - 1] : null;
    const samples = Math.floor(bytes.length / 2);
    if (!samples) return;
    const ctx = this.session.ctx;
    const buffer = ctx.createBuffer(1, samples, stream.rate);
    const pcm = new DataView(bytes.buffer, bytes.byteOffset, samples * 2);
    const channel = buffer.getChannelData(0);
    for (let i = 0; i < samples; i++) channel[i] = pcm.getInt16(i * 2, true) / 32768;
    if (this.current === stream && stream.hasOutput) this.schedule(stream, buffer);
    else stream.buffers.push(buffer);
  }

  commit(id, delegated) {
    const stream = this.streams.get(id);
    if (!stream || stream.committed) return;
    stream.committed = true;
    stream.commitAt = performance.now();
    if (!delegated && stream.turn < this.completedTurn) {
      this.drop(id);
      return;
    }
    stream.delegated = delegated;
    if (delegated) {
      this.queue.push(stream);
      this.onStatus(stream.turn, "文案已生成 · 等待播报");
      this.drain();
    } else if (this.current) {
      this.queue.unshift(stream);
    } else {
      this.play(stream);
    }
  }

  drain() {
    if (this.current || this.session.inputBusy || this.session.foregroundCall) return;
    const next = this.queue.shift();
    if (next) this.play(next);
  }

  play(stream) {
    this.current = stream;
    const start = () => {
      stream.hasOutput = true;
      for (const buffer of stream.buffers) this.schedule(stream, buffer);
      stream.buffers.length = 0;
      this.completeIfDrained(stream);
    };
    // Serialize audio output across Demo tabs as well as this connection.
    if (!navigator.locks) { start(); return; }
    stream.lock = new AbortController();
    navigator.locks.request("fd-demo-tts-output", {signal: stream.lock.signal}, async () => {
      if (this.current !== stream) return;
      const finished = new Promise(resolve => { stream.release = resolve; });
      start();
      await finished;
    }).catch(() => { if (this.current === stream) { this.drop(stream.id); this.drain(); } });
  }

  schedule(stream, buffer) {
    const ctx = this.session.ctx;
    const node = ctx.createBufferSource();
    node.buffer = buffer;
    node.connect(ctx.destination);
    const when = Math.max(ctx.currentTime + 0.015, stream.next);
    stream.next = when + buffer.duration;
    stream.nodes.add(node);
    node.onended = () => {
      node.disconnect();
      stream.nodes.delete(node);
      this.completeIfDrained(stream);
    };
    node.start(when);
    if (!stream.started) {
      stream.started = true;
      const scheduleAt = performance.now() + (when - ctx.currentTime) * 1000;
      const offset = this.session.clockOffset;
      const timings = Number.isFinite(offset) ? {
        browser_pcm: stream.firstPcm + offset,
        browser_commit: stream.commitAt + offset,
        play: scheduleAt + offset,
        uncertainty_ms: this.session.clockError,
      } : {};
      this.onPlayback(stream.turn, true, {step: stream.step, stream: stream.id, ...timings});
      this.onStatus(stream.turn, "正在播报 Front V4 回复");
    }
  }

  finish(id) {
    const stream = this.streams.get(id);
    if (stream) {
      stream.ended = true;
      this.completeIfDrained(stream);
    }
  }

  completeIfDrained(stream) {
    if (this.current !== stream || !stream.hasOutput || !stream.ended || stream.nodes.size) return;
    stream.release?.();
    this.current = null;
    this.streams.delete(stream.id);
    if (stream.started) this.onPlayback(stream.turn, false, {step: stream.step, stream: stream.id});
    this.onStatus(stream.turn, "Front V4 回复已播报");
    this.drain();
  }

  drop(id, notify = true) {
    const stream = this.streams.get(id);
    if (!stream) return;
    this.streams.delete(id);
    this.queue = this.queue.filter(item => item !== stream);
    if (this.current === stream) this.current = null;
    for (const node of stream.nodes) {
      node.onended = null;
      node.stop();
      node.disconnect();
    }
    stream.lock?.abort();
    stream.release?.();
    if (stream.started) this.onPlayback(stream.turn, false, {step: stream.step, stream: stream.id, interrupted: true});
    if (notify && this.session.ws?.readyState === WebSocket.OPEN)
      this.session.ws.send(JSON.stringify({type: "tts_cancel", stream: id, turn: stream.turn, step: stream.step}));
    this.onStatus(stream.turn, "播报已结束");
  }

  interrupt(turn) {
    this.completedTurn = Math.max(this.completedTurn, turn);
    if (this.current && this.current.turn < turn) this.drop(this.current.id);
    for (const stream of this.queue) {
      if (!stream.delegated && stream.turn < turn) this.drop(stream.id);
    }
  }

  clear() {
    for (const id of this.streams.keys()) this.drop(id, false);
  }
}
