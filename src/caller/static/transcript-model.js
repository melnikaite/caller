// Call state derived from the owner-page WebSocket messages (or from /api/calls/<id> events).
// Pure: no DOM, no audio, so it can be exercised from node or a test page.

export const HINT_WAIT_S = 6; // an owner row with no receipt after this long is "Not passed to the bot"
export const TR_ONLY_ATTACH_S = 5; // the original may still join a translation-only row created this recently
const ORPHAN_HINT_S = 10;
export const FAILED = { "no-answer": "No answer", busy: "Busy", failed: "Failed", canceled: "Canceled" };
const TERMINAL = new Set(["completed", ...Object.keys(FAILED)]);

const norm = (s) => (s || "").replace(/\s+/g, " ").trim();

/**
 * Finds (or creates) the speech row a transcript line belongs to. A row is one speaker turn.
 *
 * Original lines (call language) come from the call session, one line_id per turn. Translation lines
 * (owner language) come from the interpreter with their own line_id, pause-based segmentation and ~1
 * clause of lag, so they are paired by position: among the same speaker's rows after the newest row that
 * already has a translation, take the newest one that started before this translation did (the oldest one
 * if none did). Taking the newest rather than the oldest keeps one translation that covered two original
 * turns from shifting every later translation by one row. With no candidate, the translation opens its own
 * row; an original that arrives shortly after joins it if that row is still the latest speech row.
 * Rows keep the original in `orig` and the translation (or the owner's own speech) in `tr`.
 *
 * @param rows   all rows (speech and event) in display order; new rows are pushed here
 * @param index  Map line_id → row
 * @param line   {speaker, line_id, tr: bool — an interpreter line, not the original}
 * @param ts     seconds; start of the line (live) or its final timestamp (replay)
 * @param make   () => new row object (kind "speech", speaker, ts filled in by the caller)
 * @returns {row, created}
 */
export function placeLine(rows, index, line, ts, make) {
  if (line.line_id && index.has(line.line_id)) return { row: index.get(line.line_id), created: false };
  let row = null;
  if (line.speaker !== "owner") {
    const speech = rows.filter((r) => r.kind === "speech");
    const same = speech.filter((r) => r.speaker === line.speaker);
    if (line.tr) {
      let start = 0;
      for (let i = same.length - 1; i >= 0; i--) {
        if (same[i].tr) {
          start = i + 1;
          break;
        }
      }
      const cands = same.slice(start);
      row = cands.filter((r) => r.ts <= ts).at(-1) ?? cands[0] ?? null;
    } else {
      const last = speech.at(-1);
      if (last && last.speaker === line.speaker && !last.orig && last.tr && ts - last.ts <= TR_ONLY_ATTACH_S) row = last;
    }
  }
  let created = false;
  if (!row) {
    row = make();
    rows.push(row);
    created = true;
  }
  if (line.line_id) index.set(line.line_id, row);
  return { row, created };
}

let seq = 0;

export class CallModel {
  constructor() {
    this.reset();
  }

  reset() {
    this.rows = [];
    this.index = new Map();
    this.status = null;
    this.statusTs = {};
    this.startedAt = null; // first status in-progress
    this.streamAt = null; // recordings start here
    this.endedAt = null;
    this.ended = null;
    this.active = null; // unknown until a state message
    this.consent = null;
    this.cost = null;
    this.costFinal = false;
    this.asks = new Map();
    this.facts = []; // owner_hint receipts, oldest first
    this.summary = null;
    this.summaryError = null;
    this.errors = [];
    this.assistantLost = false;
    this.fallbackS = 60;
    this.orphanHints = [];
    this.plan = null; // the planner's plan (event "plan")
    this.callLang = "de"; // from the plan event; calls from before configurable languages are de/ru
    this.ownerLang = "ru";
    this.planDone = new Set(); // step ids ticked by the supervisor (event "plan_progress")
  }

  /** Applies one message; returns {added: rows appended, changed: rows to re-render}. */
  apply(msg, now = Date.now() / 1000) {
    const out = { added: [], changed: new Set() };
    if (msg.kind === "state") this._state(msg);
    else if (msg.kind === "live") {
      if (msg.type === "cost") this.cost = msg.cost;
      else if (msg.line_id) this._line(msg, msg.text || "", false, now, out);
    } else if (msg.kind === "event" || msg.type) this._event(msg, out);
    return out;
  }

  _state(msg) {
    if (msg.status) this.status = msg.status;
    if (typeof msg.active === "boolean") this.active = msg.active;
    if (msg.consent !== undefined && msg.consent !== null) this.consent = msg.consent;
    if (msg.cost && !this.costFinal) this.cost = msg.cost;
    if (msg.fallback_s) this.fallbackS = msg.fallback_s;
    if (Array.isArray(msg.asks)) {
      const open = new Set(msg.asks.map((a) => a.id));
      for (const a of this.asks.values()) if (a.state === "pending" && !open.has(a.id)) a.state = "gone";
      for (const a of msg.asks)
        if (!this.asks.has(a.id)) this.asks.set(a.id, { id: a.id, question: a.question ?? a.question_ru, ts: a.asked_at, fallback: this.fallbackS, state: "pending" });
    }
  }

  _row(kind, extra, ts) {
    return { id: `r${++seq}`, kind, ts, ...extra };
  }

  _eventRow(out, ts, icon, html, cls = "") {
    const row = this._row("event", { icon, html, cls }, ts);
    this.rows.push(row);
    out.added.push(row);
    return row;
  }

  _line(line, text, final, ts, out) {
    // Owner speech goes into the owner-language slot; callee/bot lines in another language are interpreter output.
    const isTr = line.speaker === "owner" || (line.lang !== this.callLang && this.callLang !== this.ownerLang);
    line = { ...line, tr: isTr && line.speaker !== "owner" };
    const { row, created } = placeLine(this.rows, this.index, line, ts, () =>
      this._row("speech", { speaker: line.speaker, tr: null, orig: null, hints: [], reply: null, cutoff: false }, ts),
    );
    if (created) out.added.push(row);
    else out.changed.add(row);
    const lang = isTr ? "tr" : "orig";
    const slot = (row[lang] ||= { text: "", final: false, lineId: line.line_id });
    if (typeof line.t === "number") {
      // position on the recording timeline (seconds from stream start); the original wins over the translation
      slot.t = line.t;
      slot.tEnd = line.t_end;
      row.t = row.orig?.t ?? row.tr?.t;
      row.tEnd = row.orig?.tEnd ?? row.tr?.tEnd;
    }
    if (final) {
      if (slot.text && !slot.final && norm(slot.text) !== norm(text)) row.revisedAt = ts;
      slot.text = text;
      slot.final = true;
      slot.finalTs = ts;
      if (row.speaker === "owner") {
        row.finalTs = ts;
        this.assistantLost = false;
        this._adoptOrphanHints(row, ts);
      }
    } else if (!slot.final) slot.text += text;
    if (created && row.speaker === "owner") this._adoptOrphanHints(row, ts);
  }

  _adoptOrphanHints(row, ts) {
    if (!this.orphanHints.length) return;
    row.hints.push(...this.orphanHints.filter((h) => ts - h.ts <= ORPHAN_HINT_S));
    this.orphanHints = [];
  }

  latestSpeech(speaker) {
    for (let i = this.rows.length - 1; i >= 0; i--) if (this.rows[i].kind === "speech" && this.rows[i].speaker === speaker) return this.rows[i];
    return null;
  }

  _event(ev, out) {
    const d = ev.data || {};
    const ts = ev.ts;
    switch (ev.type) {
      case "utterance":
        this._line(d, d.text || "", true, ts, out);
        break;
      case "status": {
        const s = d.status;
        this.status = s;
        this.statusTs[s] ??= ts;
        if (s === "in-progress" && this.startedAt == null) this.startedAt = ts;
        if (s === "dialing") this._eventRow(out, ts, "phone", "Dialing");
        else if (s === "ringing") this._eventRow(out, ts, "dot", "Ringing");
        else if (s === "in-progress") this._eventRow(out, ts, "phone", "Connected");
        else if (FAILED[s]) this._eventRow(out, ts, "alert", FAILED[s], "is-error");
        break;
      }
      case "plan":
        this.plan = d.plan || null;
        this.callLang = d.call_lang || "de";
        this.ownerLang = d.owner_lang || "ru";
        break;
      case "plan_progress":
        this.planDone = new Set(d.done || []);
        break;
      case "stream_started":
        this.streamAt ??= ts;
        break;
      case "consent":
        this.consent = !!d.granted;
        this._eventRow(out, ts, "rec", d.granted ? "Recording consent: yes" : "Recording declined — callee audio not kept");
        break;
      case "ask_owner": {
        const row = this._eventRow(out, ts, "ask", "", "is-ask");
        const ask = { id: d.ask_id, question: d.question ?? d.question_ru ?? "", ts, fallback: d.fallback_s || this.fallbackS, state: "pending", row };
        this.asks.set(ask.id, ask);
        row.ask = ask;
        break;
      }
      case "ask_timeout": {
        const ask = this.asks.get(d.ask_id);
        if (ask && ask.state === "pending") {
          ask.state = "expired";
          ask.endTs = ts;
          if (ask.row) out.changed.add(ask.row);
        }
        this._eventRow(out, ts, "alert", "No answer in time — the bot moved on");
        break;
      }
      case "owner_hint": {
        // text_de/note_ru: events stored before the rename
        const hint = { ts, text_call: d.text_call ?? d.text_de ?? "", note_owner: d.note_owner ?? d.note_ru ?? "", answers: d.answers || [] };
        this.facts.push(hint);
        for (const id of hint.answers) {
          const ask = this.asks.get(id);
          if (ask && (ask.state === "pending" || ask.state === "gone")) {
            Object.assign(ask, { state: "resolved", endTs: ts, receipt: hint.text_call });
            if (ask.row) out.changed.add(ask.row);
          }
        }
        if (!hint.answers.length)
          for (const ask of this.asks.values())
            if (ask.state === "expired" && ts - ask.endTs < 120 && !ask.late) Object.assign(ask, { late: true, lateTs: ts, receipt: hint.text_call });
        const row = this.latestSpeech("owner");
        if (row && (!row.finalTs || ts - row.finalTs <= 60)) {
          row.hints.push(hint);
          out.changed.add(row);
        } else this.orphanHints.push(hint);
        break;
      }
      case "assistant_note": {
        const row = this.latestSpeech("owner");
        if (row && !row.hints.length) {
          row.reply = d.text || "";
          out.changed.add(row);
        }
        for (const ask of this.asks.values()) if (ask.state === "pending") ask.note = d.text || "";
        break;
      }
      case "barge_in": {
        const row = (d.line_id && this.index.get(d.line_id)) || this.latestSpeech("bot");
        if (row) {
          row.cutoff = true;
          out.changed.add(row);
        }
        break;
      }
      case "end_call":
        this._eventRow(out, ts, "tool", `<code>end_call</code>${d.outcome ? " · " + esc(d.outcome) : ""}`);
        break;
      case "hangup_requested":
        this._eventRow(out, ts, "phone", `Hanging up · ${d.by === "owner" ? "by you" : d.by === "bot" ? "by the bot" : esc(d.by || "")}`);
        break;
      case "error":
        this.errors.push({ ts, where: d.where || "", message: d.message || "" });
        if (d.where === "assistant") this.assistantLost = true;
        if (d.where === "summary") this.summaryError = d.message || "failed";
        this._eventRow(out, ts, "alert", `${esc(ERROR_WHERE[d.where] || d.where || "Error")}: ${esc(d.message || "")}`, "is-error");
        break;
      case "ended":
        this.ended = d;
        this.endedAt = ts;
        this.active = false;
        if (d.status) this.status = d.status;
        for (const a of this.asks.values()) if (a.state === "pending") a.state = "gone";
        this._eventRow(out, ts, "phone", this.startedAt ? `Call ended · ${fmtDur(ts - this.startedAt)}` : "Call ended");
        break;
      case "summary":
        this.summary = d.text ?? d.text_ru ?? "";
        break;
      case "cost":
        this.cost = d;
        this.costFinal = true;
        break;
      default:
        break; // mic, unknown future types: nothing to show
    }
  }

  /** Owner rows whose receipt may still arrive (the view re-renders them until the wait is over). */
  waitingOwnerRows(now) {
    return this.rows.filter((r) => r.kind === "speech" && r.speaker === "owner" && !r.hints.length && (!r.finalTs || now - r.finalTs <= HINT_WAIT_S));
  }

  get timeZero() {
    return this.startedAt; // before the callee answers, rows show the wall clock
  }

  get failed() {
    return FAILED[this.status] || null;
  }

  get terminal() {
    return TERMINAL.has(this.status) || !!this.ended;
  }
}

export const ERROR_WHERE = {
  call: "Bot connection",
  connect: "Connecting",
  dial: "Dialing",
  assistant: "Your assistant",
  translate_callee: "Interpreter (callee)",
  translate_bot: "Interpreter (bot)",
  tr_callee: "Interpreter (callee)",
  tr_bot: "Interpreter (bot)",
  summary: "Summary",
  recording: "Recording",
};

export function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}

export function fmtDur(s) {
  s = Math.max(0, Math.floor(s || 0));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const ss = String(s % 60).padStart(2, "0");
  return h ? `${h}:${String(m).padStart(2, "0")}:${ss}` : `${m}:${ss}`;
}
