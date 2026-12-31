// Average over fractional source intervals. Preserve both phase and partial
// packets across worklet callbacks for continuous 16 kHz mono PCM16.
class Capture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.ratio = sampleRate / 16000;
    this.remaining = this.ratio;
    this.sum = 0;
    this.chunk = new Int16Array(640);
    this.pos = 0;
  }
  process(inputs) {
    const input = inputs[0]?.[0];
    if (!input) return true;
    for (let index = 0; index < input.length; index++) {
      const sample = input[index];
      let available = 1;
      while (available > 1e-8) {
        const weight = Math.min(this.remaining, available);
        this.sum += sample * weight;
        this.remaining -= weight;
        available -= weight;
        if (this.remaining < 1e-8) {
          const v = Math.max(-1, Math.min(1, this.sum / this.ratio));
          this.chunk[this.pos++] = Math.round(v * (v < 0 ? 32768 : 32767));
          this.remaining = this.ratio;
          this.sum = 0;
          if (this.pos === this.chunk.length) {
            const endTime = (currentFrame + index + 1 - available) / sampleRate;
            this.port.postMessage({pcm: this.chunk.buffer, endTime}, [this.chunk.buffer]);
            this.chunk = new Int16Array(640);
            this.pos = 0;
          }
        }
      }
    }
    return true;
  }
}
registerProcessor("capture-16k", Capture);
