// AudioWorklet: mic Float32 → PCM16 LE mono 24 kHz, posted in 100 ms chunks with their RMS.
const RATE = 24000;
const CHUNK = RATE / 10;

class MicPcm extends AudioWorkletProcessor {
  constructor() {
    super();
    this.step = sampleRate / RATE; // 1 when the context already runs at 24 kHz
    this.pos = 0;
    this._fresh();
  }

  _fresh() {
    this.buf = new ArrayBuffer(CHUNK * 2);
    this.view = new DataView(this.buf);
    this.n = 0;
    this.sq = 0;
  }

  _push(x) {
    x = Math.max(-1, Math.min(1, x));
    this.sq += x * x;
    this.view.setInt16(this.n * 2, x < 0 ? x * 0x8000 : x * 0x7fff, true);
    if (++this.n === CHUNK) {
      this.port.postMessage({ pcm: this.buf, rms: Math.sqrt(this.sq / CHUNK) }, [this.buf]);
      this._fresh();
    }
  }

  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (!ch) return true;
    if (this.step === 1) {
      for (let i = 0; i < ch.length; i++) this._push(ch[i]);
    } else {
      for (; this.pos < ch.length; this.pos += this.step) {
        const i = Math.floor(this.pos);
        const a = ch[i];
        const b = i + 1 < ch.length ? ch[i + 1] : a;
        this._push(a + (b - a) * (this.pos - i));
      }
      this.pos -= ch.length;
    }
    return true;
  }
}

registerProcessor("mic-pcm", MicPcm);
