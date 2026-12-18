// One AudioContext for the page: interpreter/assistant playback and the mic worklet.

export const CH_CALLEE = 1;
export const CH_BOT = 2;
export const CH_ASSISTANT = 3;
const RATE = 24000;
const DUCK = Math.pow(10, -18 / 20);
const DUCK_BOT = Math.pow(10, -24 / 20); // bot translation under the callee's
const STALE_S = 4; // bot-translation backlog beyond this is dropped

let ctx = null;
export function audioCtx() {
  if (!ctx) {
    ctx = new AudioContext({ sampleRate: RATE, latencyHint: "interactive" });
    ctx.onstatechange = () => listeners.forEach((f) => f(ctx.state));
  }
  return ctx;
}
const listeners = new Set();
export const hasAudioCtx = () => !!ctx;
export const audioState = () => (ctx ? ctx.state : "none");
export const onAudioState = (f) => listeners.add(f);

/** Resumes the context; must run inside a user gesture the first time. */
export function unlockAudio() {
  const c = audioCtx();
  if (c.state !== "running") c.resume().catch(() => {});
  return c;
}

export class AudioOut {
  constructor() {
    const c = audioCtx();
    this.gain = {};
    this.head = {};
    this.sources = { [CH_BOT]: new Set() };
    this.volume = { [CH_CALLEE]: 1, [CH_BOT]: 0.6, [CH_ASSISTANT]: 1 };
    this.interpreterMuted = false;
    for (const ch of [CH_CALLEE, CH_BOT, CH_ASSISTANT]) {
      this.gain[ch] = c.createGain();
      this.gain[ch].connect(c.destination);
      this.head[ch] = 0;
    }
    this._apply(true);
    this.timer = setInterval(() => this._apply(), 50);
  }

  /** frame: ArrayBuffer, byte 0 = channel, rest PCM16 LE mono 24 kHz. */
  frame(buf) {
    const c = audioCtx();
    if (c.state !== "running" || buf.byteLength < 3) return; // locked: drop rather than build a backlog
    const ch = new Uint8Array(buf, 0, 1)[0];
    if (!this.gain[ch]) return;
    const n = (buf.byteLength - 1) >> 1;
    const view = new DataView(buf, 1, n * 2);
    const ab = c.createBuffer(1, n, RATE);
    const out = ab.getChannelData(0);
    for (let i = 0; i < n; i++) out[i] = view.getInt16(i * 2, true) / 0x8000;
    const at = Math.max(c.currentTime + 0.05, this.head[ch]);
    if (ch === CH_BOT && at > c.currentTime + STALE_S) return; // stale backlog
    const src = c.createBufferSource();
    src.buffer = ab;
    src.connect(this.gain[ch]);
    src.start(at);
    this.head[ch] = at + ab.duration;
    const set = this.sources[ch];
    if (set) {
      set.add(src);
      src.onended = () => set.delete(src);
    }
    if (ch !== CH_BOT) this._apply();
  }

  /** Stops everything scheduled on a channel (bot translation after a barge-in). */
  flush(ch) {
    const set = this.sources[ch];
    if (set) {
      for (const s of set) {
        try {
          s.stop();
        } catch {}
      }
      set.clear();
    }
    if (ch in this.head) this.head[ch] = 0;
  }

  setVolume(ch, v) {
    this.volume[ch] = v;
    this._apply();
  }

  setInterpreterMuted(m) {
    this.interpreterMuted = m;
    this._apply();
  }

  /** Ducks the interpreters while the assistant speaks, and the bot's translation while the callee's plays;
   *  interpreter mute never touches channel 3. */
  _apply(now = false) {
    const c = audioCtx();
    const ducked = this.head[CH_ASSISTANT] > c.currentTime;
    const calleeOn = this.head[CH_CALLEE] > c.currentTime;
    for (const ch of [CH_CALLEE, CH_BOT, CH_ASSISTANT]) {
      let g = this.volume[ch];
      if (ch !== CH_ASSISTANT) g *= (this.interpreterMuted ? 0 : 1) * (ducked ? DUCK : 1);
      if (ch === CH_BOT && calleeOn) g *= DUCK_BOT;
      if (now) this.gain[ch].gain.value = g;
      else this.gain[ch].gain.setTargetAtTime(g, c.currentTime, 0.04);
    }
  }

  close() {
    clearInterval(this.timer);
    for (const g of Object.values(this.gain)) g.disconnect();
  }
}

/** Two-note chime for a question from the bot (not affected by the interpreter mute). */
export function chime() {
  const c = audioCtx();
  if (c.state !== "running") return;
  const t = c.currentTime + 0.02;
  [
    [880, 0, 0.14],
    [1318.5, 0.16, 0.24],
  ].forEach(([f, off, len]) => {
    const o = c.createOscillator();
    const g = c.createGain();
    o.type = "sine";
    o.frequency.value = f;
    g.gain.setValueAtTime(0, t + off);
    g.gain.linearRampToValueAtTime(0.18, t + off + 0.015);
    g.gain.exponentialRampToValueAtTime(0.001, t + off + len);
    o.connect(g).connect(c.destination);
    o.start(t + off);
    o.stop(t + off + len + 0.05);
  });
}

let workletReady = null;

/** The owner's microphone. state: idle | asking | granted | denied | error.
 *  The stream is opened right away; the worklet joins once the AudioContext runs (after a gesture). */
export class Mic {
  constructor() {
    this.state = "idle";
    this.stream = null;
    this.node = null;
    this.onChunk = null; // (ArrayBuffer) => void
    this.onLevel = null; // (rms) => void
    this.onState = null;
    this.error = "";
  }

  async acquire() {
    if (!this.stream) {
      if (this.pending) return this.pending;
      this._set("asking");
      this.pending = navigator.mediaDevices
        .getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: false /* AGC pumps the room noise up between words */, channelCount: 1 } })
        .then(
          (stream) => {
            this.stream = stream;
            this._set("granted");
            return true;
          },
          (e) => {
            this.error = e.message || e.name;
            this._set(e.name === "NotAllowedError" || e.name === "SecurityError" ? "denied" : "error");
            return false;
          },
        )
        .finally(() => (this.pending = null));
      if (!(await this.pending)) return false;
    }
    await this.attach();
    return true;
  }

  /** Connects the stream to the PCM worklet if the context is running; no-op otherwise. */
  async attach() {
    if (!this.stream || this.node || this.attaching || audioState() !== "running") return;
    this.attaching = true;
    const stream = this.stream;
    try {
      const c = audioCtx();
      workletReady ||= c.audioWorklet.addModule("/static/mic-worklet.js");
      await workletReady;
      if (this.stream !== stream) return; // released meanwhile
      const src = c.createMediaStreamSource(stream);
      const node = new AudioWorkletNode(c, "mic-pcm", { numberOfInputs: 1, numberOfOutputs: 1, outputChannelCount: [1] });
      const sink = c.createGain();
      sink.gain.value = 0; // keeps the worklet pulled without playing the mic back
      src.connect(node).connect(sink).connect(c.destination);
      node.port.onmessage = (e) => {
        this.onLevel?.(e.data.rms);
        this.onChunk?.(e.data.pcm);
      };
      Object.assign(this, { src, node, sink });
    } catch (e) {
      this.error = e.message || String(e);
      this.release();
      this._set("error");
    } finally {
      this.attaching = false;
    }
  }

  release() {
    this.stream?.getTracks().forEach((t) => t.stop());
    for (const n of [this.src, this.node, this.sink]) n?.disconnect();
    this.stream = this.node = this.src = this.sink = null;
    this.onLevel?.(0);
    if (this.state === "granted") this._set("idle");
  }

  _set(s) {
    this.state = s;
    this.onState?.(s);
  }
}

/** Sets the five bars of a .meter from an RMS level. */
export function setMeter(el, rms) {
  if (!el) return;
  const level = Math.min(1, (rms || 0) * 9);
  const bars = el.children;
  el.classList.toggle("is-idle", level < 0.04);
  const shape = [0.55, 1, 0.75, 0.9, 0.5];
  for (let i = 0; i < bars.length; i++) bars[i].style.setProperty("--h", `${3 + Math.round(level * 13 * shape[i % 5])}px`);
}
