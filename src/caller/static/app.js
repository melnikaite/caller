// caller owner page: hash router, New call / Setup / Live call / History / Call detail.

import { CallModel, FAILED, esc, fmtDur } from "./transcript-model.js";
import { TranscriptView, clock, icon } from "./transcript-view.js";
import { AudioOut, CH_BOT, CH_CALLEE, Mic, audioState, chime, hasAudioCtx, onAudioState, setMeter, unlockAudio } from "./audio.js";

const FACTS_SEP = "\n\nAdditional facts from the owner:\n"; // how older versions appended notes to the task
const COST_LABELS = {
  twilio: "Twilio",
  call: "Call model",
  translate_callee: "Interpreter (callee)",
  translate_bot: "Interpreter (bot)",
  transcribe_call: "Call transcript",
  transcribe_owner: "Your speech",
  transcribe_de: "Call transcript", // calls from before configurable languages
  transcribe_ru: "Your speech",
  assistant: "Assistant",
  summary: "Summary",
  planner: "Planner",
  supervisor: "Supervisor",
};
const METER = `<span class="meter is-idle" data-mic-meter><i></i><i></i><i></i><i></i><i></i></span>`;

const view = document.getElementById("view");
// Languages: the owner's comes from settings; a call's own languages from its plan event (old calls: de/ru).
const ownerLang = () => app.settings?.owner_language || "ru";
const langName = (code) => app.settings?.languages?.[code]?.native || code;
const app = {
  settings: null,
  mic: new Mic(),
  calls: new Map(), // id → LiveCall
  route: { name: "", id: null },
  cleanup: null,
};

// ------------------------------------------------------------------ helpers

async function api(path, { method = "GET", body } = {}) {
  const r = await fetch(path, {
    method,
    headers: body ? { "Content-Type": "application/json" } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  let data = null;
  try {
    data = await r.json();
  } catch {
    /* empty body */
  }
  if (!r.ok) {
    let msg = data?.error ?? data?.detail ?? `HTTP ${r.status}`;
    if (typeof msg !== "string") msg = JSON.stringify(msg);
    const err = new Error(msg);
    err.status = r.status;
    throw err;
  }
  return data;
}

const usd = (x) => (x == null ? "—" : `$${Number(x).toFixed(2)}`);
const setHTML = (el, html) => {
  if (el && el._html !== html) {
    el._html = html;
    el.innerHTML = html;
  }
};
const firstLine = (s) => (s || "").split("\n").find((l) => l.trim()) || "";

function splitTask(task) {
  const i = (task || "").indexOf(FACTS_SEP);
  if (i < 0) return { text: task || "", facts: [] };
  const facts = task
    .slice(i + FACTS_SEP.length)
    .split("\n")
    .map((l) => l.replace(/^\s*[-•]\s*/, "").trim())
    .filter(Boolean);
  return { text: task.slice(0, i), facts };
}

function planChecklist(model) {
  const steps = model.plan?.steps || [];
  if (!steps.length) return "";
  const items = steps.map((s) => `<li class="${model.planDone.has(s.id) ? "is-done" : ""}">${esc(s.do_owner || s.do_ru || s.do)}</li>`).join("");
  return `<section><h2 class="rail-title">Plan</h2><ol class="plan-check" lang="${model.ownerLang}">${items}</ol></section>`;
}

function costTitle(cost) {
  if (!cost) return "";
  return Object.entries(cost)
    .filter(([k, v]) => k !== "total" && v)
    .map(([k, v]) => `${COST_LABELS[k] || k} ${usd(v)}`)
    .join(" · ");
}

function costKv(cost) {
  if (!cost) return `<p class="muted" style="margin:0;font-size:13px">Not known yet</p>`;
  const rows = Object.entries(cost)
    .filter(([k, v]) => k !== "total" && v)
    .map(([k, v]) => `<dt>${esc(COST_LABELS[k] || k)}</dt><dd class="num">${usd(v)}</dd>`)
    .join("");
  return `<dl class="kv">${rows}<dt>Total</dt><dd class="num"><b>${usd(cost.total)}</b></dd></dl>`;
}

function dayLabel(ts) {
  const d = new Date(ts * 1000);
  const today = new Date();
  const y = new Date();
  y.setDate(today.getDate() - 1);
  if (d.toDateString() === today.toDateString()) return "Today";
  if (d.toDateString() === y.toDateString()) return "Yesterday";
  return d.toLocaleDateString(undefined, { day: "numeric", month: "short", ...(d.getFullYear() !== today.getFullYear() ? { year: "numeric" } : {}) });
}

const callDuration = (c) => (c.started_at && c.ended_at ? c.ended_at - c.started_at : 0);

function outcome(c) {
  const live = app.calls.get(c.id);
  if (live?.isActive || (c.active && !c.ended_at)) return { cls: "badge--ok", label: "Live" };
  if (c.status === "completed") return { cls: "badge--ok", label: "Done" };
  if (c.status === "no-answer" || c.status === "failed") return { cls: "badge--danger", label: FAILED[c.status] };
  if (c.status === "busy" || c.status === "canceled") return { cls: "", label: FAILED[c.status] };
  return { cls: "badge--warn", label: c.ended_at ? "Ended" : "Interrupted" };
}

const FAIL_TEXT = { "no-answer": "Nobody picked up.", busy: "Line busy.", failed: "Call failed.", canceled: "Call canceled." };

function e164(raw) {
  let s = (raw || "").replace(/[^\d+]/g, "");
  if (s.startsWith("00")) s = "+" + s.slice(2);
  // National format ("030 …"): assume the caller ID's country, dropping the trunk 0.
  else if (s.startsWith("0") && app.settings?.calling_code) s = `+${app.settings.calling_code}` + s.slice(1);
  return s;
}
const validNumber = (s) => /^\+[1-9]\d{6,14}$/.test(s);

function loadDoctor() {
  try {
    return JSON.parse(localStorage.getItem("caller.doctor") || "null");
  } catch {
    return null;
  }
}

// ------------------------------------------------------------------ top bar

function renderTopbar() {
  const s = app.settings;
  const doc = loadDoctor();
  const el = document.getElementById("service-status");
  let cls = "";
  let title = "Services not checked yet — open Setup to run the checks";
  let label = "Services";
  if (s && s.missing.length) {
    cls = "dot--danger";
    title = `Setup incomplete: ${s.missing.join(", ")}`;
  } else if (doc) {
    const bad = doc.checks.filter((c) => !c.ok);
    cls = bad.length ? "dot--danger" : "dot--ok";
    title = `caller doctor ${new Date(doc.ts).toLocaleString()}: ${bad.length ? bad.map((c) => c.name).join(", ") + " failing" : "all green"}`;
  }
  setHTML(el, `<span class="dot ${cls}"></span>${label}`);
  el.title = title;
  document.querySelectorAll(".nav [data-nav]").forEach((a) => {
    const cur = a.dataset.nav === (app.route.name === "detail" ? "history" : app.route.name === "setup" ? "new" : app.route.name);
    if (cur) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  });
}

function activeCall() {
  for (const lc of app.calls.values()) if (lc.isActive) return lc;
  return null;
}

function tickTopbar() {
  const lc = activeCall();
  document.body.toggleAttribute("data-live", !!lc);
  if (lc) {
    document.getElementById("live-pill").href = `#/call/${lc.id}`;
    const m = lc.model;
    document.getElementById("live-pill-time").textContent = m.startedAt ? fmtDur(Date.now() / 1000 - m.startedAt) : "…";
  }
}

// ------------------------------------------------------------------ router

function parseHash() {
  const h = location.hash.replace(/^#\/?/, "");
  const [path, q] = h.split("?");
  return { parts: path.split("/").filter(Boolean), params: new URLSearchParams(q || "") };
}

async function route() {
  app.cleanup?.();
  app.cleanup = null;
  const { parts, params } = parseHash();
  const [a, b] = parts;
  if (a === "call" && b) app.route = { name: "live", id: b };
  else if (a === "history" && b) app.route = { name: "detail", id: b };
  else if (a === "history") app.route = { name: "history" };
  else if (a === "setup") app.route = { name: "setup" };
  else app.route = { name: "new" };
  renderTopbar();
  // Finished calls opened only to look at them are dropped when leaving their screen.
  for (const [id, lc] of app.calls) if (!lc.isActive && !(app.route.name === "live" && app.route.id === id)) lc.destroy();
  if (app.route.name !== "new" && !activeCall()) app.mic.release();
  document.title = "caller";
  view.scrollTop = 0;
  try {
    if (app.route.name === "live") screenLive(b);
    else if (app.route.name === "detail") await screenDetail(b);
    else if (app.route.name === "history") await screenHistory();
    else if (app.route.name === "setup") screenSetup();
    else await screenNew(params);
  } catch (e) {
    view.innerHTML = `<div class="page"><div class="notice notice--danger">${icon("alert")}<div><div class="notice-title">Could not load this page</div>${esc(e.message)}</div></div></div>`;
  }
}

// ------------------------------------------------------------------ Setup

function doctorLines(checks) {
  return checks
    .map(
      (c) =>
        `<li class="doctor-line ${c.ok ? "is-ok" : "is-fail"}"><span class="doctor-mark">${c.ok ? "✓" : "✗"}</span><div><div class="doctor-name">${esc(c.name)}</div><p class="doctor-detail">${esc(c.detail)}</p></div></li>`,
    )
    .join("");
}

function screenSetup() {
  const s = app.settings;
  const missing = s?.missing || [];
  const doc = loadDoctor();
  const lines = doc
    ? doctorLines(doc.checks)
    : missing.length
      ? doctorLines(missing.map((m) => ({ name: m, ok: false, detail: "Not set in ~/.caller/.env" })))
      : `<li class="doctor-line"><span class="doctor-mark">?</span><div><div class="doctor-name">Not checked yet</div><p class="doctor-detail">Run the checks to test OpenAI, Twilio and the tunnel.</p></div></li>`;
  view.innerHTML = `<section class="screen"><div class="page">
    <h1 class="page-title">${missing.length ? "Setup incomplete" : "Setup"}</h1>
    <p class="muted" style="margin:-12px 0 20px">${missing.length ? "Calls are disabled until every check passes. " : ""}Same output as <code>caller doctor</code>; config lives in <code>~/.caller/.env</code>${doc ? ` · last run ${esc(new Date(doc.ts).toLocaleString())}` : ""}.</p>
    <ul class="doctor" id="doctor">${lines}</ul>
    <div style="display:flex;gap:8px;align-items:center"><button class="btn btn--primary" id="run-doctor">${doc ? "Re-run check" : "Run checks"}</button><a class="btn btn--ghost" href="#/history">History</a><span class="muted" id="doctor-status" style="font-size:13px"></span></div>
  </div></section>`;
  const btn = document.getElementById("run-doctor");
  btn.onclick = async () => {
    btn.disabled = true;
    document.getElementById("doctor-status").textContent = "Checking… (about 10 s)";
    try {
      const checks = await api("/api/doctor");
      localStorage.setItem("caller.doctor", JSON.stringify({ ts: Date.now(), checks }));
      app.settings = await api("/api/settings");
      renderTopbar();
      if (app.route.name === "setup" || app.route.name === "new") route();
    } catch (e) {
      document.getElementById("doctor-status").textContent = `Check failed: ${e.message}`;
      btn.disabled = false;
    }
  };
}

// ------------------------------------------------------------------ New call

async function screenNew(params) {
  if (!app.settings) app.settings = await api("/api/settings");
  renderTopbar();
  if (app.settings.missing.length) return screenSetup();

  const parentId = params.get("parent");
  const editId = params.get("edit");
  const src = parentId || editId ? await api(`/api/calls/${encodeURIComponent(parentId || editId)}`).catch(() => null) : null;
  const split = splitTask(src?.task);
  const st = {
    number: src?.number || "",
    // Older calls kept owner notes appended to the task; fold them back into the one textarea.
    task: split.facts.length ? `${split.text}\n${split.facts.join("\n")}` : split.text,
    plan: null, // {plan, usage, cost_usd} for planTask
    planTask: null,
    planLang: null,
    callLang: src?.call_lang || app.settings.call_language || "de",
    planning: false,
    planError: "",
    noMic: false,
    sending: false,
    error: "",
  };
  const recent = await api("/api/calls").catch(() => []);
  const numbers = [...new Set(recent.map((c) => c.number))].slice(0, 20);
  const back = parentId && src;

  const prev = back
    ? `<div class="prev-call">
        <div class="prev-call-head"><span class="badge ${outcome(src).cls}">${esc(outcome(src).label)}</span><span>Previous call · ${esc(dayLabel(src.created_at))}, ${esc(clock(src.created_at))} · <span class="num">${fmtDur(callDuration(src))}</span></span><a href="#/history/${esc(src.id)}">Transcript</a></div>
        <p lang="${esc(src.owner_lang || "ru")}">${esc(src.summary || "No summary.")}</p>
      </div>`
    : "";

  view.innerHTML = `<section class="screen"><div class="page">
    <h1 class="page-title">${back ? "Call back" : "New call"}</h1>
    <div id="nc-notice"></div>
    <div class="field">
      <label class="field-label" for="nc-number">Number</label>
      <input class="input input--number" id="nc-number" type="tel" autocomplete="off" list="nc-recent" placeholder="030 1234567" value="${esc(st.number)}">
      <datalist id="nc-recent">${numbers.map((n) => `<option value="${esc(n)}">`).join("")}</datalist>
    </div>
    <div class="field">
      <label class="field-label" for="nc-lang">Call language</label>
      <select class="input" id="nc-lang">${Object.entries(app.settings.languages || {})
        .sort((a, b) => a[1].name.localeCompare(b[1].name))
        .map(([code, l]) => `<option value="${esc(code)}" ${code === st.callLang ? "selected" : ""}>${esc(l.native)}${l.native === l.name ? "" : ` — ${esc(l.name)}`}</option>`)
        .join("")}</select>
      <span class="field-hint">The bot speaks this language on the call. You follow in ${esc(langName(ownerLang()))} (OWNER_LANGUAGE).</span>
    </div>
    ${prev}
    <div class="field">
      <label class="field-label" for="nc-task">Task</label>
      <textarea class="textarea" id="nc-task" lang="${esc(ownerLang())}" placeholder="Ask the bike shop when I can bring my bike in for repair and how much it will cost.">${esc(st.task)}</textarea>
      <span class="field-hint">${back ? "The previous transcript and summary go to the bot as context." : "Any language. What you want, what's acceptable, and facts the bot may need."}</span>
    </div>
    <div id="nc-plan"></div>
    <div id="nc-actions"></div>
    <div class="preflight" id="nc-preflight"></div>
  </div></section>`;

  const $ = (id) => document.getElementById(id);
  const numEl = $("nc-number");
  const taskEl = $("nc-task");
  const grow = () => {
    taskEl.style.height = "auto";
    taskEl.style.height = `${Math.max(150, taskEl.scrollHeight + 2)}px`;
  };
  grow();

  const fresh = () => st.plan && st.planTask === st.task.trim() && st.planLang === st.callLang;
  const ready = () => validNumber(st.number) && st.task.trim() && !st.sending && !st.planning && !activeCall();
  const canCall = () => ready() && fresh();

  function renderPlan() {
    let html = "";
    if (st.planning) html = `<div class="plan is-loading muted">Preparing the call…</div>`;
    else if (st.planError)
      html = `<div class="notice notice--danger">${icon("alert")}<div><div class="notice-title">Could not prepare the call</div>${esc(st.planError)}</div></div>`;
    else if (st.plan) {
      const p = st.plan.plan;
      const who = [p.callee?.who, p.callee?.address].filter((x) => x && x !== "unknown").join(" · ");
      const summary = p.summary_owner ?? p.summary_ru;
      const missing = p.missing_owner ?? p.missing_ru;
      html = `<div class="plan ${fresh() ? "" : "is-stale"}" lang="${esc(ownerLang())}">
        ${fresh() ? "" : `<p class="plan-stale">Task or language changed — prepare again.</p>`}
        ${summary ? `<p class="plan-summary">${esc(summary)}</p>` : ""}
        ${p.steps.length ? `<ol class="plan-steps">${p.steps.map((s) => `<li>${esc(s.do_owner || s.do_ru || s.do)}</li>`).join("")}</ol>` : ""}
        ${who ? `<p class="plan-meta">${esc(who)}</p>` : ""}
        ${missing?.length ? `<p class="plan-missing muted">The other side may ask for: <span>${esc(missing.join(", "))}</span>; add it to the task if you know it.</p>` : ""}
      </div>`;
    }
    setHTML($("nc-plan"), html);
  }

  function renderPreflight() {
    const m = app.mic.state;
    const mic =
      m === "granted"
        ? `<span class="preflight-item">${icon("mic", "")}Mic ready ${METER} · headphones on, the mic stays open</span>`
        : m === "denied"
          ? `<span class="preflight-item" style="color:var(--danger)">${icon("mic-off")}Mic blocked: address bar → Microphone → Allow, then reload</span>`
          : m === "error"
            ? `<span class="preflight-item" style="color:var(--danger)">${icon("mic-off")}Mic unavailable: ${esc(app.mic.error)}</span>`
            : `<span class="preflight-item">${icon("mic")}Allow the microphone to answer the bot by voice</span>`;
    const bad = loadDoctor()?.checks.filter((c) => !c.ok) || [];
    const svc = bad.length ? `<a class="preflight-item" href="#/setup" style="color:var(--danger)"><span class="dot dot--danger"></span>${esc(bad.map((c) => c.name).join(", "))} failing</a>` : "";
    setHTML($("nc-preflight"), mic + svc);
    const micIcon = $("nc-preflight").querySelector(".preflight-item .icon");
    if (m === "granted" && micIcon) micIcon.style.color = "var(--you)";
  }

  function renderActions() {
    const lc = activeCall();
    let notice = "";
    if (lc) notice += `<div class="notice" style="margin-bottom:24px">${icon("phone")}<div><div class="notice-title">A call is in progress</div>Only one call at a time. <a href="#/call/${esc(lc.id)}">Back to the live call</a></div></div>`;
    if (st.error) notice += `<div class="notice notice--danger" style="margin-bottom:24px">${icon("alert")}<div><div class="notice-title">Could not place the call</div>${esc(st.error)}</div></div>`;
    setHTML($("nc-notice"), notice);
    const denied = (app.mic.state === "denied" || app.mic.state === "error") && !st.noMic;
    const prepLabel = st.planning ? "Preparing…" : st.plan && !fresh() ? "Prepare again" : "Prepare";
    const prep = `<button class="btn ${fresh() ? "btn--ghost" : "btn--primary"} btn--lg" id="nc-prep" ${st.task.trim() && !st.planning ? "" : "disabled"}>${prepLabel}</button>`;
    const label = st.sending ? "Calling…" : `Call ${validNumber(st.number) ? esc(st.number) : ""}`;
    const callBtn = fresh() ? `<button class="btn btn--call btn--lg" id="nc-call" ${canCall() ? "" : "disabled"}>${icon("phone")}${label} <kbd>⌘↩</kbd></button>` : "";
    const skip = !fresh() && ready() ? `<button class="link-btn" id="nc-skip">Call without preparing</button>` : "";
    const nomic = denied ? `<button class="link-btn" id="nc-nomic">Call without mic</button>` : "";
    setHTML($("nc-actions"), `<div class="nc-actions">${prep}${callBtn}${skip}${nomic}</div>`);
  }

  const renderAll = () => {
    renderPlan();
    renderActions();
  };

  async function prepare() {
    const task = st.task.trim();
    if (!task || st.planning) return;
    st.planning = true;
    st.planError = "";
    renderAll();
    try {
      const body = { task, call_lang: st.callLang };
      if (back) body.parent_id = parentId;
      const res = await api("/api/plan", { method: "POST", body });
      st.plan = res;
      st.planTask = task;
      st.planLang = body.call_lang;
    } catch (e) {
      st.planError = e.message;
    }
    st.planning = false;
    renderAll();
  }

  async function call(withPlan = true) {
    if (withPlan ? !canCall() : !ready()) return;
    unlockAudio(); // inside the click/keypress: lets the live screen play audio without another gesture
    st.sending = true;
    st.error = "";
    renderActions();
    try {
      const body = { number: st.number, task: st.task.trim(), call_lang: st.callLang };
      if (withPlan) Object.assign(body, { plan: st.plan.plan, plan_usage: st.plan.usage || {} });
      if (back) body.parent_id = parentId;
      const { id } = await api("/api/calls", { method: "POST", body });
      openCall(id, true);
      location.hash = `#/call/${id}`;
    } catch (e) {
      st.sending = false;
      st.error = e.status === 409 ? "Another call is in progress." : e.message;
      renderActions();
    }
  }

  numEl.addEventListener("input", () => {
    st.number = e164(numEl.value);
    renderActions();
  });
  numEl.addEventListener("blur", () => {
    numEl.value = st.number = e164(numEl.value);
    renderActions();
  });
  $("nc-lang").addEventListener("change", (e) => {
    st.callLang = e.target.value;
    renderAll();
  });
  taskEl.addEventListener("input", () => {
    st.task = taskEl.value;
    grow();
    renderAll();
  });
  $("nc-actions").addEventListener("click", (e) => {
    if (e.target.closest("#nc-prep")) prepare();
    if (e.target.closest("#nc-call")) call(true);
    if (e.target.closest("#nc-skip")) call(false);
    if (e.target.closest("#nc-nomic")) {
      st.noMic = true;
      renderActions();
    }
  });
  const onKey = (e) => {
    if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) {
      e.preventDefault();
      if (fresh()) call(true);
      else prepare();
    }
  };
  document.addEventListener("keydown", onKey);

  renderAll();
  renderPreflight();
  app.mic.onState = () => {
    renderPreflight();
    renderActions();
  };
  app.mic.acquire();
  if (!st.number) numEl.focus();
  app.cleanup = () => {
    document.removeEventListener("keydown", onKey);
    app.mic.onState = null;
  };
}

// ------------------------------------------------------------------ Live call

function openCall(id, knownActive = false) {
  let lc = app.calls.get(id);
  if (!lc) {
    lc = new LiveCall(id, knownActive);
    app.calls.set(id, lc);
  }
  return lc;
}

function screenLive(id) {
  const lc = openCall(id);
  view.replaceChildren(lc.el);
  lc.shown();
  app.cleanup = () => lc.hidden();
}

class LiveCall {
  constructor(id, knownActive) {
    this.id = id;
    this.knownActive = knownActive;
    this.model = new CallModel();
    this.meta = null;
    this.micOn = true;
    this.interpreterMuted = false;
    this.retries = 0;
    this.ws = null;
    this.wsDown = false;
    this.finished = false;
    this.replaying = true;
    this.mediaOn = false;
    this.out = null;
    this.dismissedErrors = 0;
    this.hangingUp = false;
    this.askKey = null;
    this.endedLocal = null;
    this.el = document.createElement("section");
    this.el.className = "screen live";
    this.el.innerHTML = `
      <header class="call-header">
        <span class="status" data-r="status"><span class="status-dot"></span><span data-r="status-label">Connecting…</span></span>
        <span class="call-timer" data-r="timer"></span>
        <span class="call-cost" data-r="cost"></span>
        <span data-r="consent"></span>
        <span class="call-number" data-r="number"></span>
        <button class="btn btn--danger" data-act="hangup" hidden>${icon("phone", "icon--hangup")}<span data-r="hangup-label">Hang up</span> <kbd>H</kbd></button>
      </header>
      <div class="live-main">
        <div class="live-column">
          <div data-r="banner"></div>
          <div class="transcript" data-r="transcript"></div>
          <div class="dock"><div class="dock-inner">
            <div data-r="ask"></div>
            <div data-r="after"></div>
            <div class="dock-bar" data-r="bar">
              <div class="mic is-on" data-r="mic"><button class="icon-btn" data-act="mic" aria-pressed="false" title="Mute mic (M)">${icon("mic")}</button>${METER}<span class="mic-state" data-r="mic-state"></span><kbd>M</kbd></div>
              <div class="voices">
                <label class="voice">Callee <input type="range" min="0" max="100" value="100" data-vol="${CH_CALLEE}"></label>
                <label class="voice">Bot <input type="range" min="0" max="100" value="60" data-vol="${CH_BOT}"></label>
                <button class="btn toggle" data-act="interp" aria-pressed="false" title="Mute the interpreter (I); questions from the bot stay audible">${icon("volume")}Interpreter <kbd>I</kbd></button>
              </div>
            </div>
          </div></div>
        </div>
        <aside class="rail" data-r="rail"></aside>
      </div>`;
    this.r = {};
    this.el.querySelectorAll("[data-r]").forEach((n) => (this.r[n.dataset.r] = n));
    this.hangBtn = this.el.querySelector('[data-act="hangup"]');
    this.view = new TranscriptView(this.r.transcript, this.model, {
      live: true,
      emptyHint: `The bot will introduce itself as an AI assistant and ask for consent to record. You'll hear it in ${esc(langName(ownerLang()))}.`,
    });
    this.el.addEventListener("click", (e) => this.onClick(e));
    this.el.addEventListener("input", (e) => {
      const ch = e.target.dataset.vol;
      if (ch) this.out?.setVolume(+ch, e.target.value / 100);
    });
    this.onAudio = (s) => {
      if (s === "running" && this.mediaOn) this.ensureOut();
      this.render();
    };
    onAudioState(this.onAudio);
    this.loadMeta();
    this.connect();
  }

  get isActive() {
    if (this.finished || this.model.ended || this.model.active === false) return false;
    return this.model.active === true || this.knownActive;
  }

  async loadMeta() {
    try {
      this.meta = await api(`/api/calls/${encodeURIComponent(this.id)}`);
      if (!app.settings) app.settings = await api("/api/settings").catch(() => null);
    } catch (e) {
      this.metaError = e.status === 404 ? "Call not found." : e.message;
    }
    this.render();
  }

  connect() {
    clearTimeout(this.reconnectTimer);
    const ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws/calls/${encodeURIComponent(this.id)}`);
    ws.binaryType = "arraybuffer";
    this.ws = ws;
    let fresh = false;
    ws.onopen = () => {
      this.retries = 0;
    };
    ws.onmessage = (e) => {
      if (this.ws !== ws) return;
      if (typeof e.data !== "string") {
        if (this.mediaOn) this.ensureOut()?.frame(e.data);
        return;
      }
      if (fresh && e.data.includes('"flush"')) {
        const m = JSON.parse(e.data);
        if (m.kind === "live" && m.type === "flush") {
          this.out?.flush(m.channel);
          return;
        }
      }
      if (!fresh) {
        // The server replays the whole log on every connect: rebuild from scratch.
        fresh = true;
        this.wsDown = false;
        this.replaying = true;
        this.askKey = null;
        this.model.reset();
        this.view.reset();
      }
      this.onJson(JSON.parse(e.data));
    };
    ws.onclose = (e) => {
      if (this.ws !== ws || this.destroyed) return;
      this.ws = null;
      // 1000: the server closed on purpose (finished call replayed, or the call ended).
      if (e.code === 1000 || this.model.ended || this.model.active === false) {
        this.finish();
        return;
      }
      this.wsDown = true;
      const delay = Math.min(10000, 500 * 2 ** this.retries++);
      this.reconnectTimer = setTimeout(() => this.connect(), delay);
      this.render();
    };
  }

  onJson(msg) {
    const now = Date.now() / 1000;
    const res = this.model.apply(msg, now);
    this.view.update(res, now);
    if (msg.kind === "state") {
      this.replaying = false;
      if (msg.active) this.startMedia();
      else this.finish();
    } else if (msg.kind === "event") {
      if (msg.type === "ask_owner" && !this.replaying) chime();
      if (msg.type === "ended") this.stopMedia();
      if ((msg.type === "summary" || msg.type === "cost") && this.meta) this.loadMeta();
      if (msg.type === "summary" || (msg.type === "error" && msg.data?.where === "summary")) this.summaryDone = true;
    }
    this.render();
  }

  /** After the call, turn this screen into the history detail (summary, transcript, players) once the
   *  recordings exist; waits briefly for the summary. Without recordings the after-call card stays. */
  async toDetail() {
    if (this.switching) return;
    this.switching = true;
    const deadline = Date.now() + 45000;
    while (!this.destroyed && Date.now() < deadline) {
      const here = app.route.name === "live" && app.route.id === this.id;
      if (!here) return;
      let c = null;
      try {
        c = await api(`/api/calls/${encodeURIComponent(this.id)}`);
      } catch {}
      const summaryReady = this.summaryDone || !!c?.summary || Date.now() > deadline - 15000;
      if (c && !c.active && c.recordings?.length && summaryReady) {
        if (app.route.name === "live" && app.route.id === this.id) location.replace(`#/history/${encodeURIComponent(this.id)}`);
        return;
      }
      await new Promise((r) => setTimeout(r, 1500));
    }
  }

  finish() {
    if (!this.finished) {
      this.finished = true;
      this.endedLocal = Date.now() / 1000;
    }
    this.stopMedia();
    this.view.renderAll(Date.now() / 1000);
    renderTopbar();
    this.render();
    this.toDetail();
  }

  startMedia() {
    if (this.mediaOn) return;
    this.mediaOn = true;
    this.ensureOut();
    app.mic.onChunk = (pcm) => {
      if (this.mediaOn && this.micOn && this.ws?.readyState === WebSocket.OPEN) this.ws.send(pcm);
    };
    app.mic.acquire().then(() => this.render());
  }

  stopMedia() {
    if (!this.mediaOn) return;
    this.mediaOn = false;
    if (app.mic.onChunk) app.mic.onChunk = null;
    if (app.route.name !== "new") app.mic.release();
  }

  ensureOut() {
    if (!this.out && hasAudioCtx()) {
      this.out = new AudioOut();
      this.out.setInterpreterMuted(this.interpreterMuted);
      this.el.querySelectorAll("[data-vol]").forEach((s) => this.out.setVolume(+s.dataset.vol, s.value / 100));
    }
    return this.out;
  }

  send(obj) {
    if (this.ws?.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify(obj));
      return true;
    }
    return false;
  }

  hangup() {
    if (!this.isActive) return;
    this.hangingUp = true;
    if (!this.send({ type: "hangup" })) api(`/api/calls/${encodeURIComponent(this.id)}/hangup`, { method: "POST" }).catch(() => {});
    this.render();
  }

  toggleMic() {
    this.micOn = !this.micOn;
    this.send({ type: "mic", on: this.micOn });
    this.render();
  }

  toggleInterpreter() {
    this.interpreterMuted = !this.interpreterMuted;
    this.out?.setInterpreterMuted(this.interpreterMuted);
    this.render();
  }

  onClick(e) {
    const t = e.target.closest("[data-act]");
    if (!t) return;
    const act = t.dataset.act;
    if (act === "hangup") this.hangup();
    else if (act === "mic") this.toggleMic();
    else if (act === "interp") this.toggleInterpreter();
    else if (act === "unlock") unlockAudio();
    else if (act === "dismiss") {
      this.dismissedErrors = this.model.errors.length;
      this.render();
    } else if (act === "task") {
      this.taskOpen = !this.taskOpen;
      this.render();
    } else if (act === "retry") this.retry(t);
  }

  async retry(btn) {
    if (!this.meta) return;
    btn.disabled = true;
    unlockAudio();
    try {
      const { id } = await api("/api/calls", { method: "POST", body: { number: this.meta.number, task: this.meta.task } });
      openCall(id, true);
      location.hash = `#/call/${id}`;
    } catch (err) {
      btn.disabled = false;
      alert(`Could not place the call: ${err.message}`);
    }
  }

  onKey(e) {
    const k = e.key.toLowerCase();
    if (k === "h") this.hangup();
    else if (k === "i") this.toggleInterpreter();
    else if (k === "m" && this.isActive) this.toggleMic();
    else if (e.key === "End") this.view.jumpToLatest();
    else return false;
    return true;
  }

  shown() {
    this.visible = true;
    this.render();
    this.view.jumpToLatest();
  }

  hidden() {
    this.visible = false;
    document.title = "caller";
  }

  destroy() {
    this.destroyed = true;
    clearTimeout(this.reconnectTimer);
    this.ws?.close(1000);
    this.stopMedia();
    this.out?.close();
    app.calls.delete(this.id);
  }

  tick() {
    if (!this.visible) return;
    const now = Date.now() / 1000;
    this.view.tick(now);
    // A socket closed by the server misses the summary written after the call: poll for it.
    if (!this.ws && this.finished && this.summaryPending(now) && now - (this.lastPoll || 0) > 5) {
      this.lastPoll = now;
      this.loadMeta();
    }
    this.render(now);
  }

  // -------------------------------------------------------------- rendering

  render(now = Date.now() / 1000) {
    if (!this.visible) return;
    const m = this.model;
    const active = this.isActive;
    const failed = m.failed;
    const ended = !active && (this.finished || m.ended || failed);
    const pending = [...m.asks.values()].filter((a) => a.state === "pending");

    // header
    let cls = "";
    let label = "Dialing…";
    let timer = "";
    if (failed) {
      cls = "status--failed";
      label = failed;
    } else if (ended) {
      cls = "status--ended";
      label = "Ended";
      if (m.startedAt) timer = fmtDur((m.endedAt || this.endedLocal || now) - m.startedAt);
    } else if (m.status === "in-progress") {
      cls = "status--live";
      label = "In call";
      timer = fmtDur(now - m.startedAt);
    } else {
      if (m.status === "ringing") {
        cls = "status--ringing";
        label = "Ringing";
      }
      if (m.statusTs.dialing) timer = fmtDur(now - m.statusTs.dialing);
    }
    if (!m.status && !ended && this.wsDown) label = "Reconnecting…";
    this.r.status.className = `status ${cls}`;
    this.r["status-label"].textContent = label;
    this.r.timer.textContent = timer;
    const total = m.cost?.total;
    this.r.cost.textContent = total != null ? `${active ? "≈ " : ""}${usd(total)}` : "";
    this.r.cost.title = costTitle(m.cost);
    let consent = "";
    if (m.consent === true) consent = `<span class="chip chip--ok">${icon("rec")}${ended ? "Recorded" : "Recording"}</span>`;
    else if (m.consent === false) consent = `<span class="chip chip--warn">${icon("rec")}No recording — callee audio not kept</span>`;
    else if (m.startedAt && !ended) consent = `<span class="chip">${icon("rec")}Recording: asking…</span>`;
    setHTML(this.r.consent, consent);
    this.r.number.textContent = this.meta?.number || "";
    this.hangBtn.hidden = !active;
    this.hangBtn.disabled = this.hangingUp;
    this.r["hangup-label"].textContent = this.hangingUp ? "Hanging up…" : "Hang up";
    const lastErr = m.errors.slice(this.dismissedErrors).filter((x) => x.where === "call" || x.where === "connect").at(-1);
    this.hangBtn.classList.toggle("btn--emphasis", !!(active && lastErr));

    // banner
    const banners = [];
    if (this.metaError) banners.push(["danger", "alert", this.metaError, ""]);
    if (this.wsDown && !ended)
      banners.push(["danger", "alert", "Lost the connection to caller — reconnecting", "The call goes on; your mic and the interpreter are paused until the page reconnects."]);
    if (active && this.mediaOn && !(hasAudioCtx() && audioRunning()))
      banners.push(["warn", "volume-x", "Sound and mic are off", `Browsers start audio only after a click. <button class="btn" data-act="unlock">Turn on sound</button>`]);
    if (active && (app.mic.state === "denied" || app.mic.state === "error"))
      banners.push(["danger", "mic-off", "Microphone blocked — you can't answer the bot by voice", "Click the icon left of the address bar → Microphone → Allow, then reload. Every question will end in its fallback."]);
    if (active) {
      const errs = m.errors.slice(this.dismissedErrors);
      const callErr = errs.filter((x) => x.where === "call" || x.where === "connect").at(-1);
      const trErr = errs.filter((x) => x.where.startsWith("translate")).at(-1);
      const dismiss = `<button class="btn btn--ghost" data-act="dismiss">Dismiss</button>`;
      if (callErr) banners.push(["danger", "alert", "Bot connection problem — the callee may hear silence", `${esc(callErr.message)} ${dismiss}`]);
      if (trErr) banners.push(["warn", "alert", "Interpreter problem — rely on the original lines", `${esc(trErr.message)} ${dismiss}`]);
    }
    setHTML(
      this.r.banner,
      banners.length
        ? `<div class="live-banner">${banners
            .map(([kind, ic, title, text]) => `<div class="notice notice--${kind}" role="alert">${icon(ic)}<div><div class="notice-title">${esc(title)}</div>${text}</div></div>`)
            .join("")}</div>`
        : "",
    );

    // dock
    this.r.bar.hidden = !!ended;
    if (ended) {
      setHTML(this.r.ask, "");
      this.askKey = null;
      setHTML(this.r.after, this.afterCard(now));
    } else {
      setHTML(this.r.after, "");
      this.renderAsk(now, pending);
      this.renderMic(pending);
    }
    const interp = this.el.querySelector('[data-act="interp"]');
    interp.setAttribute("aria-pressed", String(this.interpreterMuted));
    setHTML(interp, `${icon(this.interpreterMuted ? "volume-x" : "volume")}Interpreter <kbd>I</kbd>`);

    // rail
    setHTML(this.r.rail, this.rail(ended));
    if (this.visible) document.title = pending.length && active ? "● Question — caller" : "caller";
  }

  ownerState() {
    const row = this.model.latestSpeech("owner");
    if (!row) return null;
    if (row.tr && !row.tr.final) return { kind: "listening", text: row.tr.text };
    if (!row.hints.length && row.finalTs && Date.now() / 1000 - row.finalTs <= 6) return { kind: "passing" };
    return null;
  }

  renderMic(pending) {
    const micEl = this.r.mic;
    const ms = app.mic.state;
    let state = "is-on";
    let text = "Mic on — speak anytime to brief the bot";
    const owner = this.ownerState();
    if (ms === "denied" || ms === "error") {
      state = "is-lost";
      text = "Microphone blocked — questions will fall back";
    } else if (!this.micOn) {
      state = "is-muted";
      text = "Mic muted (M)";
    } else if (!audioRunning()) {
      state = "is-lost";
      text = "Mic off until you turn on sound";
    } else if (this.wsDown || this.model.assistantLost) {
      state = "is-lost";
      text = "Your voice isn't reaching the bot";
    } else if (owner?.kind === "listening") text = `Listening… ${owner.text}`;
    else if (owner?.kind === "passing") text = "Passing to bot…";
    else if (pending.length) text = `Answer by voice, in ${langName(this.model.ownerLang)}`;
    micEl.className = `mic ${state}`;
    const btn = micEl.querySelector('[data-act="mic"]');
    btn.setAttribute("aria-pressed", String(!this.micOn));
    btn.title = this.micOn ? "Mute mic (M)" : "Unmute mic (M)";
    setHTML(btn, icon(this.micOn && state !== "is-lost" ? "mic" : "mic-off"));
    this.r["mic-state"].textContent = text;
  }

  askCard(now, pending) {
    const asks = [...this.model.asks.values()];
    if (pending.length) return { mode: "pending", asks: pending };
    const late = asks.filter((a) => a.late && now - a.lateTs < 4);
    if (late.length) return { mode: "late", asks: late };
    const resolved = asks.filter((a) => a.state === "resolved" && now - a.endTs < 2);
    if (resolved.length) return { mode: "resolved", asks: resolved };
    const expired = asks.filter((a) => a.state === "expired" && !a.late && now - a.endTs < 15);
    if (expired.length) return { mode: "expired", asks: expired };
    return null;
  }

  renderAsk(now, pending) {
    const card = this.askCard(now, pending);
    const key = card ? card.mode + card.asks.map((a) => a.id).join(",") : "";
    if (key !== this.askKey) {
      this.askKey = key;
      const cls = !card ? "" : card.mode === "pending" ? "" : card.mode === "expired" ? "is-expired" : "is-resolved";
      this.r.ask._html = null;
      this.r.ask.innerHTML = card
        ? `<div class="ask-card ${cls}" role="alert">${card.mode === "pending" ? `<div class="ask-timer"><div class="ask-timer-bar"></div></div>` : ""}
            <div class="ask-head"><span class="ask-label"></span><span class="ask-countdown"></span></div>
            <div class="ask-questions" lang="${this.model.ownerLang}"></div><p class="ask-note" lang="${this.model.ownerLang}" hidden></p><div class="ask-mic"></div></div>`
        : "";
    }
    if (!card) return;
    const q = (s) => this.r.ask.querySelector(s);
    const first = card.asks[0];
    const many = card.asks.length > 1;
    const labels = { pending: "Bot asks you", resolved: "Answered", late: "Late answer — passed", expired: "Bot moved on" };
    q(".ask-label").textContent = labels[card.mode] + (many ? ` · ${card.asks.length} questions` : "");
    setHTML(
      q(".ask-questions"),
      card.asks.map((a, i) => `<p class="ask-question">${many ? `<span class="ask-n">${i + 1} of ${card.asks.length}</span> ` : ""}${esc(a.question)}</p>`).join(""),
    );
    let countdown = "";
    let mic = "";
    if (card.mode === "pending") {
      const left = Math.max(0, first.ts + first.fallback - now);
      q(".ask-timer-bar").style.setProperty("--left", `${(left / first.fallback) * 100}%`);
      countdown = left > 0 ? `Bot offers a callback in <span class="num">${fmtDur(left)}</span>` : "Bot is moving on…";
      const owner = this.ownerState();
      if (!this.micOn) mic = `${icon("mic-off")}<span>Mic is muted — press <kbd>M</kbd> to answer</span>`;
      else if (app.mic.state === "denied" || app.mic.state === "error") mic = `${icon("mic-off")}<span>Microphone blocked — the bot will fall back</span>`;
      else if (owner?.kind === "listening") mic = `${METER}<span>Listening…</span><span class="ask-partial is-partial" lang="${this.model.ownerLang}">${esc(owner.text)}</span>`;
      else if (owner?.kind === "passing") mic = `${METER}<span>Passing to bot…</span>`;
      else mic = `${METER}<span>Listening for your answer</span>`;
      const note = card.asks.map((a) => a.note).filter(Boolean).at(-1);
      q(".ask-note").hidden = !note;
      q(".ask-note").textContent = note || "";
    } else if (card.mode === "expired") {
      mic = `<span>Bot moved on: it will offer to send this later or call back. A late answer is still passed.</span>`;
    } else {
      mic = `<span class="handoff-label">${icon("check")}Passed to bot</span><span class="ask-partial" lang="${this.model.callLang}">${esc(first.receipt || "")}</span>`;
      if (card.mode === "late") mic += `<span class="muted">The bot will use it if the call is still on</span>`;
    }
    setHTML(q(".ask-countdown"), countdown);
    setHTML(q(".ask-mic"), mic);
  }

  afterCard(now) {
    const m = this.model;
    const c = this.meta;
    const failed = m.failed;
    const cost = m.cost || c?.cost;
    if (failed) {
      const reason = m.errors.filter((e) => e.where === "dial" || e.where === "connect").at(-1);
      return `<div class="after-call">
        <div class="after-call-head"><span class="badge ${m.status === "busy" || m.status === "canceled" ? "" : "badge--danger"}">${esc(failed)}</span><span class="after-call-title">${esc(FAIL_TEXT[m.status] || failed)}</span><span class="muted num" style="margin-left:auto;font-size:12.5px">${cost ? usd(cost.total) : ""}</span></div>
        <p class="after-call-summary muted">${reason ? esc(reason.message) : m.status === "no-answer" ? "It rang, but nobody answered." : m.status === "busy" ? "The other side was on the phone." : "The call did not go through."}</p>
        <div class="after-call-actions">
          <button class="btn btn--call" data-act="retry" ${c ? "" : "disabled"}>${icon("phone")}Retry</button>
          <a class="btn" href="#/new?edit=${esc(this.id)}">Edit task</a>
          <a class="btn btn--ghost" href="#/history">History</a>
        </div></div>`;
    }
    const summary = m.summary || c?.summary || null;
    const hasTalk = m.rows.some((r) => r.kind === "speech");
    const waiting = this.summaryPending(now);
    const text = summary ?? (m.summaryError ? `Summary failed: ${m.summaryError}` : waiting ? "Generating the summary…" : hasTalk ? "No summary." : "Nothing was said.");
    const dur = m.startedAt ? fmtDur((m.endedAt || this.endedLocal || now) - m.startedAt) : "0:00";
    return `<div class="after-call ${waiting ? "is-generating" : ""}">
      <div class="after-call-head"><span class="badge ${m.status === "completed" ? "badge--ok" : "badge--warn"}">${m.status === "completed" ? "Done" : "Ended"}</span><span class="after-call-title">Summary</span><span class="muted num" style="margin-left:auto;font-size:12.5px">${dur}${cost ? ` · ${usd(cost.total)}` : ""}</span></div>
      <p class="after-call-summary" lang="${m.ownerLang}">${esc(text)}</p>
      <div class="after-call-actions">
        <a class="btn btn--primary" href="#/history/${esc(this.id)}">Open in history</a>
        <a class="btn" href="#/new?parent=${esc(this.id)}">${icon("phone")}Call back</a>
        <a class="btn btn--ghost" href="#/new">New call</a>
      </div></div>`;
  }

  /** The summary is written right after the call; until then the card shimmers (for at most 90 s). */
  summaryPending(now) {
    const m = this.model;
    const ended = m.endedAt || this.endedLocal;
    return !m.summary && !this.meta?.summary && !m.summaryError && !m.failed && m.rows.some((r) => r.kind === "speech") && ended && now - ended < 90;
  }

  rail(ended) {
    const c = this.meta;
    if (!c) return "";
    const { text, facts } = splitTask(c.task);
    const hints = [...this.model.facts].reverse();
    const t0 = this.model.timeZero;
    const factHtml =
      hints
        .map(
          (h) =>
            `<li class="fact">${esc(h.note_owner || h.text_call)}${h.note_owner ? `<span class="fact-orig" lang="${this.model.callLang}">${esc(h.text_call)}</span>` : ""}<span class="fact-src">you${t0 ? ` · ${fmtDur(h.ts - t0)}` : ""}${h.answers.length ? " · answer" : ""}</span></li>`,
        )
        .join("") + facts.map((f) => `<li class="fact">${esc(f)}<span class="fact-src">before call</span></li>`).join("");
    const consent = this.model.consent === true ? "allowed" : this.model.consent === false ? "declined" : "not asked yet";
    return `<section><h2 class="rail-title">Task</h2><p class="rail-task ${this.taskOpen ? "" : "is-clamped"}" lang="${this.model.ownerLang}">${esc(text)}</p>${
      text.split("\n").length > 3 || text.length > 140 ? `<a href="#" data-act="task" style="font-size:12.5px" onclick="event.preventDefault()">${this.taskOpen ? "Show less" : "Show all"}</a>` : ""
    }</section>
      ${planChecklist(this.model)}
      <section><h2 class="rail-title">${ended ? "Facts the bot had" : "Facts the bot has"}</h2>${factHtml ? `<ul class="facts" lang="${this.model.ownerLang}">${factHtml}</ul>` : `<p class="muted" style="margin:0;font-size:13px">${ended ? "Only the task." : "Only the task so far."}</p>`}</section>
      ${
        ended
          ? `<section><h2 class="rail-title">Cost</h2>${costKv(this.model.cost || c.cost)}</section>`
          : `<section><h2 class="rail-title">Call</h2><dl class="kv"><dt>Number</dt><dd class="num">${esc(c.number)}</dd>${app.settings ? `<dt>Model</dt><dd>${esc(app.settings.call_model)}</dd>` : ""}<dt>Recording</dt><dd>${consent}</dd></dl></section>`
      }`;
  }
}

const playSafe = (a) => a.play().catch(() => {}); // rejected only without a user gesture
const audioRunning = () => audioState() === "running";

// ------------------------------------------------------------------ History

async function screenHistory() {
  const calls = await api("/api/calls");
  if (!calls.length) {
    view.innerHTML = `<section class="screen"><div class="page page--wide"><div class="page-head"><h1 class="page-title">History</h1></div>
      <div class="empty"><p class="empty-title">No calls yet</p><p>Calls you place show up here with a summary, transcript and recording.</p>
      <a class="btn btn--call" href="#/new">${icon("phone")}New call</a></div></div></section>`;
    return;
  }
  view.innerHTML = `<section class="screen"><div class="page page--wide">
    <div class="page-head"><h1 class="page-title">History</h1>
      <label class="search">${icon("search")}<input class="input" id="h-search" placeholder="Search number, task, summary"><kbd>/</kbd></label></div>
    <ol class="call-list" id="h-list"></ol></div></section>`;
  const list = document.getElementById("h-list");
  const search = document.getElementById("h-search");
  const draw = () => {
    const q = search.value.trim().toLowerCase();
    const shown = calls.filter((c) => !q || [c.number, c.task, c.summary].some((s) => (s || "").toLowerCase().includes(q)));
    let day = null;
    let html = "";
    for (const c of shown) {
      const d = dayLabel(c.created_at);
      if (d !== day) {
        day = d;
        html += `<li class="day-label">${esc(d)}</li>`;
      }
      const o = outcome(c);
      const live = o.label === "Live";
      const summary = c.summary || FAIL_TEXT[c.status] || "";
      html += `<li><a class="call-row" href="#/${live ? "call" : "history"}/${esc(c.id)}">
        <time class="call-row-time">${esc(clock(c.created_at))}</time>
        <div><div class="call-row-title"><span class="num">${esc(c.number)}</span><span class="call-row-task" lang="${esc(c.owner_lang)}">${esc(firstLine(splitTask(c.task).text))}</span></div>
          ${summary ? `<p class="call-row-summary" lang="${esc(c.owner_lang)}">${esc(summary)}</p>` : ""}</div>
        <div class="call-row-meta"><span class="badge ${o.cls}">${esc(o.label)}</span><span class="num">${fmtDur(callDuration(c))} · ${usd(c.cost_usd ?? c.cost?.total ?? 0)}</span></div>
      </a></li>`;
    }
    list.innerHTML = html || `<li class="empty">Nothing matches “${esc(search.value)}”.</li>`;
  };
  search.addEventListener("input", draw);
  draw();
}

// ------------------------------------------------------------------ Call detail

const TRACKS = [
  ["call", "Mix"],
  ["callee", "Callee"],
  ["bot", "Bot"],
  ["owner", "You"],
  ["tr_callee", "Callee · translation"],
  ["tr_bot", "Bot · translation"],
  ["ru_callee", "Callee · ru"], // recordings from before configurable languages
  ["ru_bot", "Bot · ru"],
  ["assistant", "Assistant"],
];

async function screenDetail(id) {
  const c = await api(`/api/calls/${encodeURIComponent(id)}`);
  const model = new CallModel();
  for (const ev of c.events) model.apply({ kind: "event", ...ev });
  const { text, facts } = splitTask(c.task);
  const o = outcome(c);
  const cost = c.cost || model.cost;
  const recs = new Set(c.recordings);
  const tracks = TRACKS.filter(([k], i) => i < 4 || recs.has(`${k}.mp3`)).map(([k, label]) => {
    const ok = recs.has(`${k}.mp3`);
    const reason = ok ? "" : (k === "callee" || k === "call") && c.consent === false ? "Callee declined recording" : "Not recorded";
    return { k, label, ok, reason };
  });
  const firstTrack = tracks.find((t) => t.ok);
  const consent = c.consent === true ? "Recording allowed" : c.consent === false ? "Recording declined" : "Recording not asked";
  const summary = c.summary || model.summary;
  const hints = [...model.facts].reverse();
  const t0rec = model.streamAt ?? model.startedAt;
  const tz = model.timeZero;

  view.innerHTML = `<section class="screen"><div class="detail"><div>
    <a class="back" href="#/history">${icon("back")}History</a>
    <div class="detail-head"><div>
        <h1 class="detail-number">${esc(c.number)}</h1>
        <div class="detail-meta"><span>${esc(dayLabel(c.created_at))}, ${esc(clock(c.created_at))}</span><span class="num">${fmtDur(callDuration(c))}</span><span class="num">${usd(cost?.total ?? c.cost_usd)}</span><span class="badge ${o.cls}">${esc(o.label)}</span><span>${consent}</span></div>
      </div>
      <div style="margin-left:auto;display:flex;gap:8px">${c.active ? `<a class="btn" href="#/call/${esc(c.id)}">Open live</a>` : ""}<a class="btn btn--call" href="#/new?parent=${esc(c.id)}">${icon("phone")}Call back</a></div>
    </div>
    ${summary ? `<div class="summary-card"><p lang="${model.ownerLang}">${esc(summary)}</p></div>` : ""}
    ${
      firstTrack
        ? `<div class="player"><button class="player-play" id="p-play" title="Play (Space)">${icon("play", "icon--fill")}</button>
            <div class="scrub" id="p-scrub"><div class="scrub-track"><div class="scrub-fill"></div><div class="scrub-knob"></div></div></div>
            <span class="player-time" id="p-time">0:00 / 0:00</span><audio id="p-audio" preload="metadata"></audio></div>
          <div class="player-foot"><div class="segmented" role="group" aria-label="Track" id="p-tracks">${tracks
            .map((t) => `<button aria-pressed="${t === firstTrack}" data-track="${t.k}" ${t.ok ? "" : "disabled"} title="${esc(t.reason)}">${esc(t.label)}</button>`)
            .join("")}</div><span id="p-note">${firstTrack.k === "call" ? "Mix is stereo: callee left, bot right" : ""}</span></div>
          <div class="speaker-timeline" id="d-timeline"></div>`
        : `<div class="notice">${icon("volume-x")}<div>${c.active ? "Recordings are saved when the call ends." : c.consent === false ? "No recording: the callee declined, and nothing else was kept." : "No recordings for this call."}</div></div>`
    }
    <div class="section-head"><h2 class="section-title">Transcript</h2>
      <div class="segmented" role="group" aria-label="Languages" id="d-lang"><button aria-pressed="true" data-lang="">Both</button><button aria-pressed="false" data-lang="only-tr">${esc(langName(model.ownerLang))}</button><button aria-pressed="false" data-lang="only-orig">${esc(langName(model.callLang))}</button></div></div>
    <div class="cols-head" aria-hidden="true"><span></span><span>${esc(langName(model.callLang))} — original</span><span>${esc(langName(model.ownerLang))} — translation</span></div>
    <div class="transcript" id="d-transcript"></div>
  </div>
  <aside class="stack" style="gap:24px">
    <section><h2 class="rail-title">Task</h2><p class="rail-task" lang="${model.ownerLang}">${esc(text)}</p></section>
    ${planChecklist(model)}
    <section><h2 class="rail-title">Facts passed to the bot</h2>${
      hints.length || facts.length
        ? `<ul class="facts" lang="${model.ownerLang}">${hints
            .map(
              (h) =>
                `<li class="fact">${esc(h.note_owner || h.text_call)}${h.note_owner ? `<span class="fact-orig" lang="${model.callLang}">${esc(h.text_call)}</span>` : ""}<span class="fact-src">you${tz ? ` · ${fmtDur(h.ts - tz)}` : ""}${h.answers.length ? " · answer" : ""}</span></li>`,
            )
            .join("")}${facts.map((f) => `<li class="fact">${esc(f)}<span class="fact-src">before call</span></li>`).join("")}</ul>`
        : `<p class="muted" style="margin:0;font-size:13px">Only the task.</p>`
    }</section>
    <section><h2 class="rail-title">Cost</h2>${costKv(cost)}</section>
  </aside></div></section>`;

  const audio = document.getElementById("p-audio");
  const tv = new TranscriptView(document.getElementById("d-transcript"), model, {
    live: false,
    onSeek: audio ? true : null,
    columns: true,
    emptyHint: "No transcript.",
  });
  tv.update({ added: model.rows, changed: new Set() }, Date.now() / 1000);

  document.getElementById("d-lang").addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (!b) return;
    e.currentTarget.querySelectorAll("button").forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
    const tr = document.getElementById("d-transcript");
    tr.classList.remove("only-tr", "only-orig");
    if (b.dataset.lang) tr.classList.add(b.dataset.lang);
  });

  if (!audio) return;
  const play = document.getElementById("p-play");
  const scrub = document.getElementById("p-scrub");
  const time = document.getElementById("p-time");
  const setTrack = (k, keep) => {
    const pos = keep ? audio.currentTime : 0;
    const wasPlaying = keep && !audio.paused;
    audio.src = `/recordings/${encodeURIComponent(c.id)}/${k}.mp3`;
    audio.addEventListener(
      "loadedmetadata",
      () => {
        audio.currentTime = Math.min(pos, audio.duration || pos);
        if (wasPlaying) playSafe(audio);
      },
      { once: true },
    );
    document.getElementById("p-note").textContent = k === "call" ? "Mix is stereo: callee left, bot right" : "";
  };
  const draw = () => {
    const d = audio.duration || 0;
    scrub.style.setProperty("--pos", `${d ? (audio.currentTime / d) * 100 : 0}%`);
    time.textContent = `${fmtDur(audio.currentTime)} / ${fmtDur(d)}`;
    play.innerHTML = icon(audio.paused ? "play" : "pause", "icon--fill");
  };
  const toggle = () => (audio.paused ? playSafe(audio) : audio.pause());
  ["timeupdate", "loadedmetadata", "play", "pause", "ended"].forEach((ev) => audio.addEventListener(ev, draw));
  play.onclick = toggle;
  const seekTo = (e) => {
    const r = scrub.getBoundingClientRect();
    if (audio.duration) audio.currentTime = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width)) * audio.duration;
  };
  scrub.addEventListener("pointerdown", (e) => {
    scrub.setPointerCapture(e.pointerId);
    seekTo(e);
    const move = (ev) => seekTo(ev);
    scrub.addEventListener("pointermove", move);
    scrub.addEventListener("pointerup", () => scrub.removeEventListener("pointermove", move), { once: true });
  });
  document.getElementById("p-tracks").addEventListener("click", (e) => {
    const b = e.target.closest("button:not(:disabled)");
    if (!b) return;
    e.currentTarget.querySelectorAll("button").forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
    setTrack(b.dataset.track, true);
  });
  document.getElementById("d-transcript").addEventListener("click", (e) => {
    const a = e.target.closest("[data-seek]");
    if (!a) return;
    e.preventDefault();
    const row = model.rows.find((r) => r.id === a.dataset.seek);
    if (!row) return;
    if (row.t != null) {
      audio.currentTime = Math.max(0, row.t - 0.3);
      playSafe(audio);
      return;
    }
    if (t0rec == null) return;
    // Utterance timestamps are when the line was finalised; step back by its rough spoken length.
    const words = ((row.orig || row.tr)?.text || "").split(/\s+/).length;
    audio.currentTime = Math.max(0, row.ts - t0rec - Math.min(15, words / 2.5) - 0.5);
    playSafe(audio);
  });
  setTrack(firstTrack.k, false);
  const tl = speakerTimeline(document.getElementById("d-timeline"), c, model, audio);
  audio.addEventListener("timeupdate", () => {
    tl?.playhead(audio.currentTime);
    tv.highlight(audio.currentTime);
  });
  const onKey = (e) => {
    if (e.key === " " && !isTyping(e)) {
      e.preventDefault();
      toggle();
    }
  };
  document.addEventListener("keydown", onKey);
  app.cleanup = () => {
    document.removeEventListener("keydown", onKey);
    audio.pause();
  };
}

// ------------------------------------------------------------------ speaker timeline

const LANES = [
  ["callee", "Callee", "tr_callee"],
  ["bot", "Bot", "tr_bot"],
  ["owner", "You", null],
];

/** Who spoke when, on the recording timeline (t=0 = stream start, like the MP3s). Returns {playhead(t)} or null. */
function speakerTimeline(el, c, model, audio) {
  const ended = model.ended || {};
  const segs = {};
  if (ended.timeline) {
    Object.assign(segs, ended.timeline);
    for (const who of ["callee", "bot"]) segs[`tr_${who}`] ??= segs[`ru_${who}`]; // timelines from before the rename
  } else {
    // calls without a voice timeline: fall back to utterance spans
    for (const row of model.rows) {
      if (row.kind !== "speech") continue;
      for (const [slot, key] of [["orig", row.speaker], ["tr", row.speaker === "owner" ? "owner" : `tr_${row.speaker}`]]) {
        const sl = row[slot];
        if (sl?.t == null || (row.speaker === "owner" && slot === "orig")) continue;
        (segs[key] ||= []).push([sl.t, sl.tEnd ?? sl.t + 1]);
      }
    }
  }
  const any = Object.values(segs).some((v) => v?.length);
  let dur = ended.duration || 0;
  for (const v of Object.values(segs)) for (const [, b] of v || []) dur = Math.max(dur, b);
  if (!any) {
    el.remove();
    return null;
  }
  const t0 = model.streamAt;
  const marks = [];
  if (t0 != null)
    for (const r of model.rows) {
      if (r.kind === "event" && r.ask) marks.push([r.ts - t0, "is-ask", `Bot asked you: ${r.ask.question}`]);
    }
  if (t0 != null) for (const h of model.facts) marks.push([h.ts - t0, "is-hint", `Passed to bot: ${h.text_call}`]);
  for (const r of model.rows) if (r.kind === "speech" && r.speaker === "bot" && r.cutoff && r.tEnd != null) marks.push([r.tEnd, "is-barge", "Callee cut the bot off"]);

  const draw = (D) => {
    const pct = (t) => `${Math.max(0, Math.min(100, (t / D) * 100)).toFixed(3)}%`;
    const bars = (list, cls) =>
      (list || [])
        .map(([a, b]) => `<i class="tl-seg ${cls}" style="left:${pct(a)};width:calc(${pct(b - a)} + 2px)" title="${fmtDur(a)}–${fmtDur(b)}"></i>`)
        .join("");
    const step = D > 600 ? 120 : D > 240 ? 60 : D > 60 ? 30 : 10;
    let ticks = "";
    for (let t = 0; t <= D; t += step) ticks += `<span class="tl-tick" style="left:${pct(t)}">${fmtDur(t)}</span>`;
    el.innerHTML =
      LANES.map(
        ([k, label, ru]) => `<div class="tl-lane" data-sp="${k}"><span class="tl-label">${label}</span><div class="tl-track">${bars(segs[k], "")}${
          ru && segs[ru]?.length ? `<div class="tl-sub">${bars(segs[ru], "is-tr")}</div>` : ""
        }</div></div>`,
      ).join("") +
      `<div class="tl-lane tl-axis"><span class="tl-label"></span><div class="tl-track">${ticks}${marks
        .filter(([t]) => t >= 0 && t <= D)
        .map(([t, cls, tip]) => `<i class="tl-mark ${cls}" style="left:${pct(t)}" title="${esc(fmtDur(t) + " · " + tip)}"></i>`)
        .join("")}</div></div><div class="tl-head" hidden></div>`;
  };
  let D = Math.max(dur, 1);
  draw(D);
  audio.addEventListener("loadedmetadata", () => {
    if (audio.duration && Math.abs(audio.duration - D) > 1 && audio.duration > D) {
      D = audio.duration;
      draw(D);
    }
  });
  el.addEventListener("click", (e) => {
    const tr = e.target.closest(".tl-track") || el.querySelector(".tl-track");
    const r = tr.getBoundingClientRect();
    const t = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width)) * D;
    audio.currentTime = t;
    playSafe(audio);
  });
  return {
    playhead(t) {
      const head = el.querySelector(".tl-head");
      const tr = el.querySelector(".tl-track");
      if (!head || !tr) return;
      head.hidden = false;
      head.style.left = `${tr.offsetLeft + (Math.min(t, D) / D) * tr.offsetWidth}px`;
    },
  };
}

// ------------------------------------------------------------------ keys, boot

function isTyping(e) {
  const t = e.target;
  return t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.tagName === "SELECT" || t.isContentEditable);
}

document.addEventListener("keydown", (e) => {
  if (e.metaKey || e.ctrlKey || e.altKey || isTyping(e)) return;
  if (app.route.name === "live") {
    const lc = app.calls.get(app.route.id);
    if (lc && lc.onKey(e)) e.preventDefault();
  } else if (app.route.name === "history" && e.key === "/") {
    e.preventDefault();
    document.getElementById("h-search")?.focus();
  }
});

// Any click or key press counts as the gesture browsers require before audio may start.
for (const ev of ["pointerdown", "keydown"]) document.addEventListener(ev, () => unlockAudio(), { capture: true });
onAudioState(() => app.mic.attach());
app.mic.onLevel = (rms) => document.querySelectorAll("[data-mic-meter]").forEach((el) => setMeter(el, rms));

setInterval(() => {
  tickTopbar();
  for (const lc of app.calls.values()) lc.tick();
}, 250);

addEventListener("hashchange", route);

(async function boot() {
  app.settings = await api("/api/settings").catch(() => null);
  // Reattach to a call that is still running (e.g. after a reload).
  try {
    const calls = await api("/api/calls");
    const open = calls.find((c) => !c.ended_at);
    if (open) {
      const c = await api(`/api/calls/${encodeURIComponent(open.id)}`);
      if (c.active) openCall(c.id, true);
    }
  } catch {
    /* history unavailable: the page still works */
  }
  await route();
})();
