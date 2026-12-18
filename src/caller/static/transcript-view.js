// Renders CallModel rows as the script transcript (shared by the live screen and the call detail).

import { HINT_WAIT_S, esc, fmtDur } from "./transcript-model.js";

const SPEAKER = { callee: "Callee", bot: "Bot", owner: "You" };
const CLS = { callee: "line--callee", bot: "line--bot", owner: "line--you" };
export const icon = (name, cls = "") => `<svg class="icon ${cls}"><use href="#i-${name}"/></svg>`;
const PENDING = `<span class="pending" aria-label="translating"><i></i><i></i><i></i></span>`;

export class TranscriptView {
  /**
   * @param scroller  the .transcript element (scroll container)
   * @param opts      {live: bool, onSeek(row) — makes timestamps links, emptyHint: html,
   *                   columns: bool — original (call language) left, translation (owner language) right (call detail)}
   */
  constructor(scroller, model, opts = {}) {
    this.el = scroller;
    this.model = model;
    this.opts = opts;
    this.inner = document.createElement("div");
    this.inner.className = "transcript-inner";
    this.el.replaceChildren(this.inner);
    this.nodes = new Map();
    this.pinned = true;
    this.pill = null;
    if (opts.live) {
      this.el.addEventListener("scroll", () => {
        const atBottom = this.el.scrollTop + this.el.clientHeight >= this.el.scrollHeight - 40;
        this.pinned = atBottom;
        if (atBottom) this._pill(false);
      });
    }
    if (opts.columns) {
      this.el.classList.add("is-cols");
      // Following the playhead stops once the reader scrolls on their own; a click on a row resumes it.
      const away = () => (this.followPlay = false);
      for (const ev of ["wheel", "touchmove"]) window.addEventListener(ev, away, { passive: true });
      this.el.addEventListener("click", () => (this.followPlay = true));
      this.followPlay = true;
    }
    this.reset();
  }

  /** Highlights the speech row being played at `t` seconds (recording timeline). */
  highlight(t) {
    let cur = null;
    for (const row of this.model.rows) if (row.kind === "speech" && row.t != null && row.t <= t + 0.2) cur = row;
    const node = cur && this.nodes.get(cur.id);
    if (node === this.current) return;
    this.current?.classList.remove("is-current");
    this.current = node;
    if (!node) return;
    node.classList.add("is-current");
    if (this.followPlay) node.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }

  reset() {
    this.nodes.clear();
    this.inner.replaceChildren();
    if (this.opts.emptyHint) {
      this.hint = document.createElement("p");
      this.hint.className = "transcript-hint";
      this.hint.innerHTML = this.opts.emptyHint;
      this.inner.append(this.hint);
    }
    this.pinned = true;
    this._pill(false);
  }

  /** Applies the result of model.apply(). */
  update({ added, changed }, now = Date.now() / 1000) {
    for (const row of added) {
      const node = document.createElement("div");
      node.dataset.row = row.id;
      this.nodes.set(row.id, node);
      this.inner.append(node);
      this._render(row, node, now);
    }
    for (const row of changed) {
      const node = this.nodes.get(row.id);
      if (node) this._render(row, node, now);
    }
    if (added.length && this.hint) {
      this.hint.remove();
      this.hint = null;
    }
    if (added.length || changed.size) this._follow();
  }

  /** Re-renders rows that depend on the clock (owner rows waiting for a receipt). */
  tick(now) {
    for (const row of this.model.waitingOwnerRows(now - 2)) {
      const node = this.nodes.get(row.id);
      if (node) this._render(row, node, now);
    }
  }

  renderAll(now) {
    for (const row of this.model.rows) {
      const node = this.nodes.get(row.id);
      if (node) this._render(row, node, now);
    }
  }

  jumpToLatest() {
    this.pinned = true;
    this._pill(false);
    this.el.scrollTo({ top: this.el.scrollHeight, behavior: "instant" });
  }

  _follow() {
    if (!this.opts.live) return;
    if (this.pinned) this.el.scrollTo({ top: this.el.scrollHeight, behavior: "instant" });
    else this._pill(true);
  }

  _pill(show) {
    if (!this.opts.live) return;
    if (show && !this.pill) {
      this.pill = document.createElement("button");
      this.pill.className = "new-lines";
      this.pill.innerHTML = "↓ New lines <kbd>End</kbd>";
      this.pill.onclick = () => this.jumpToLatest();
      this.el.append(this.pill);
    } else if (!show && this.pill) {
      this.pill.remove();
      this.pill = null;
    }
  }

  _time(row) {
    const t0 = this.model.timeZero;
    const label = this.opts.columns && row.t != null ? fmtDur(row.t) : t0 != null && row.ts >= t0 ? fmtDur(row.ts - t0) : clock(row.ts);
    if (this.opts.onSeek && row.kind === "speech") return `<a class="ts" href="#" data-seek="${row.id}">${label}</a>`;
    return `<time>${label}</time>`;
  }

  _render(row, node, now) {
    const prev = node.previousElementSibling;
    if (row.kind === "event") {
      node.className = `line line--event ${row.cls || ""}`;
      node.innerHTML = `<div class="line-meta">${this._time(row)}</div><div class="line-body"><p class="event">${icon(row.icon)}${row.ask ? askText(row.ask, this.model.ownerLang) : row.html}</p></div>`;
      return;
    }
    const cont = prev && prev.dataset.speaker === row.speaker && !prev.classList.contains("line--event");
    node.dataset.speaker = row.speaker;
    let body;
    const OL = this.model.ownerLang;
    if (row.speaker === "owner") {
      const ru = row.tr || { text: "", final: false };
      const passed = row.hints.length > 0;
      const waiting = !passed && !this.model.terminal && (!row.finalTs || now - row.finalTs <= HINT_WAIT_S);
      const notPassed = !passed && !waiting;
      node.className = `line line--you${notPassed ? " is-not-passed" : ""}`;
      body =
        `<p class="tr${ru.final ? "" : " is-partial"}" lang="${this.model.ownerLang}">${esc(ru.text)}</p>` +
        row.hints
          .map(
            (h) =>
              `<div class="handoff"><span class="handoff-label">${icon("check")}Passed to bot</span><p class="handoff-orig" lang="${this.model.callLang}">${esc(h.text_call)}</p></div>`,
          )
          .join("") +
        (notPassed ? `<p class="not-passed">Not passed to the bot${row.reply ? ` · <span lang="${this.model.ownerLang}">${esc(row.reply)}</span>` : ""}</p>` : "") +
        (waiting && ru.final ? `<p class="not-passed">Passing to bot…</p>` : "");
    } else {
      node.className = `line ${CLS[row.speaker]}`;
      const ru = row.tr;
      const de = row.orig;
      const cut = row.cutoff ? ` <span class="cutoff">— cut off</span>` : "";
      const ruHtml = ru
        ? `<p class="tr${ru.final ? "" : " is-partial"}" lang="${this.model.ownerLang}">${esc(ru.text)}${de ? "" : cut}</p>`
        : `<p class="tr" lang="${this.model.ownerLang}">${this.model.terminal || this.model.callLang === OL ? "" : PENDING}</p>`;
      const deHtml = de ? `<p class="orig${de.final ? "" : " is-partial"}" lang="${this.model.callLang}">${esc(de.text)}${cut}</p>` : "";
      body = ruHtml + deHtml;
    }
    if (this.opts.columns) body = this._cols(row, now);
    if (cont) node.classList.add("is-cont");
    if (this.opts.columns && this.opts.onSeek) node.dataset.seek = row.id;
    if (row.revisedAt && now - row.revisedAt < 1 && this.opts.live) {
      node.classList.add("is-revised");
      setTimeout(() => node.classList.remove("is-revised"), 800);
    }
    node.innerHTML = `<div class="line-meta"><span class="speaker">${SPEAKER[row.speaker] || esc(row.speaker)}</span>${this._time(row)}</div><div class="line-body">${body}</div>`;
  }
}

/** Call detail: the turn's original on the left, the translation on the right. */
TranscriptView.prototype._cols = function (row) {
  let de = "";
  let ru = "";
  const cut = row.cutoff ? ` <span class="cutoff">— cut off</span>` : "";
  if (row.speaker === "owner") {
    ru = `<p class="tr" lang="${this.model.ownerLang}">${esc(row.tr?.text || "")}</p>`;
    if (row.hints.length)
      de = row.hints.map((h) => `<p class="orig" lang="${this.model.callLang}"><span class="handoff-label">${icon("check")}Passed to bot</span> ${esc(h.text_call)}</p>`).join("");
    else ru += `<p class="not-passed">Not passed to the bot${row.reply ? ` · <span lang="${this.model.ownerLang}">${esc(row.reply)}</span>` : ""}</p>`;
  } else {
    if (row.orig) de = `<p class="orig" lang="${this.model.callLang}">${esc(row.orig.text)}${cut}</p>`;
    if (row.tr) ru = `<p class="tr" lang="${this.model.ownerLang}">${esc(row.tr.text)}${row.orig ? "" : cut}</p>`;
  }
  return `<div class="cols"><div class="col col-orig">${de}</div><div class="col col-tr">${ru}</div></div>`;
};

function askText(ask, lang) {
  const q = `<span lang="${lang}">${esc(ask.question)}</span>`;
  if (ask.state === "resolved") return `Bot asked you: ${q} · answered in ${Math.round(ask.endTs - ask.ts)} s`;
  if (ask.state === "expired") return `Bot asked you: ${q} · no answer in time`;
  return `Bot asks you: ${q}`;
}

export function clock(ts) {
  return new Date(ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}
