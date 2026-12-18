# caller — UI/UX design

UI for localhost:8790 (desktop Chrome, headphones). Architecture: [`DESIGN.md`](../DESIGN.md). Reference
markup and tokens: [`design/mockup.html`](../design/mockup.html) — implementation copies its classes.

## Principles

1. **Listen first, read second.** During a call the owner's ears are busy and the page is a companion. The
   screen stays calm and almost monochrome; colour and motion are reserved for the one moment that needs
   eyes: the bot asking a question.
2. **The owner's language is the content, the call language is the evidence.** The translation (owner
   language; Russian by default, used as the example below) is always the primary line; the original sits
   under it, faint and smaller, to check names, numbers and dates.
3. **Show the machinery honestly.** Interpreter lag, partial text, what exactly was passed to the bot, and
   whether the callee's audio is being recorded are visible, never hidden behind a spinner.
4. **One place to act.** Status at the top, conversation in the middle, everything the owner does
   (answer, interject, mute, hang up) in the bottom dock.

## Information architecture

```
caller
├─ New call            /            (default; also /new?from=<call_id> for "Call back")
├─ Live call           /calls/<id>/live   (only while a call is active or just ended)
├─ History             /history
│  └─ Call detail      /calls/<id>
└─ Setup               /setup       (shown instead of New call while `caller doctor` fails)
```

Top bar: product name, two nav items (New call, History), and a service dot (green / amber / red) that
opens Setup. While a call is live the top bar shows a red "● Live 01:12" pill that returns to the Live
screen from anywhere; starting a second call is disabled.

## Screens

### 1. New call

Single centred column, 640 px.

- **Number** — monospace `tel` input; accepts `030…`/`0151…`, normalises to E.164 on blur; recent numbers
  as a datalist.
- **Call language** — select of all known languages, default `CALL_LANGUAGE`; the owner language is shown
  read-only. Changing it marks the plan stale.
- **Task** — auto-growing textarea, any language, no length limit.
- **Before calling** (pre-call check) — runs automatically 1.5 s after typing stops (and on blur); a quiet
  "Checking…" line while it runs. Result: a list of missing items in Russian, each with a reason and an
  inline input. Filled answers become **facts** (chips under the panel) passed alongside the task. Each
  item has "Ask me during the call" — an explicit skip that means "the bot may `ask_owner` about this".
  Unanswered items do not block the call. When nothing is missing: "Всё необходимое есть".
- **Pre-flight strip** — Microphone (level meter, permission state), "Headphones on?" reminder (Chrome cannot
  detect them; the open mic needs them), Services (last doctor result).
- **Call button** — green, full width, label includes the number: "Call +49 30 2345 678", `⌘↩`. Disabled
  until the number is valid and the task non-empty.

**Call back** (from history): the same screen with the number prefilled, a "Previous call" card (date,
duration, Russian summary, link to the transcript) above the task, and the task prefilled with a draft
("Перезвонить по поводу …") that the owner edits. The pre-call check runs immediately.

### 2. Live call

```
┌ call header: ● In call  01:12  ≈ $0.21   Recording ✓   +49 30 2345 678     [Hang up H] ┐
├──────────────────────────────────────────────────────────────┬─────────────────────────┤
│ transcript (max 720 px, auto-scroll)                         │ rail: task, facts passed │
│                                                              │ to the bot, call info    │
├──────────────────────────────────────────────────────────────┴─────────────────────────┤
│ dock: [ask card, only when asked]                                                       │
│       mic (level, "Mic on — speak anytime")  ·  Callee voice ▭  Bot voice ▭  ·  I  M    │
└─────────────────────────────────────────────────────────────────────────────────────────┘
```

**Header states:** `Dialing…` (grey, elapsed) → `Ringing` (grey, pulsing dot) → `In call` (green dot,
timer from answer, running cost updated every ~5 s, breakdown on hover) → `Ended` (timer frozen, final
cost). Failure states replace the pill: `No answer`, `Busy`, `Failed`.

**Recording consent chip:** appears on connect as "Recording: asking…", then "Recording ✓", or amber
"No recording — callee audio not kept" when declined. Mirrors the consent flag in the event log.

**Rail** (hidden under 1100 px): the task (clamped, expandable), **Facts the bot has** (pre-call facts and
every `pass_to_caller`, newest first — "what does the bot know?"), call info.

**Dock — mic:** a live level meter and a one-line state: `Mic on — speak anytime to brief the bot`,
`Listening…` (owner speaking, with live partial transcript), `Passing to bot…`, `Mic muted (M)`.

**Dock — voices:** two volume sliders, Callee voice (default 100 %) and Bot voice (default 60 % — the owner
already knows roughly what the bot says), and an Interpreter mute toggle (`I`). Muting the interpreter
never mutes the `ask_owner` readout.

**Ended:** the dock becomes an after-call card: summary (shimmer while generating, then 2–3 Russian lines),
duration, cost, buttons Open in history, Call back, New call.

### 3. History and call detail

**List:** one row per call, newest first, grouped by day. Row: time · number (monospace) · task first line
(medium weight) · Russian summary (2 lines, secondary) · duration · cost · outcome badge (`Done`,
`Follow-up`, `No answer`, `Busy`, `Failed`). `/` focuses search (number, task, summary). Empty: "No calls
yet" and a New call button.

**Detail:** header (number, date, duration, cost, consent), green **Call back**; summary card; audio
player — play/pause, scrubber, time, track switch `Mix · Callee · Bot · You` (Mix is stereo: callee left,
bot right). Tracks that were not stored are disabled with a reason ("Callee declined recording").
Under the player a **speaker timeline** (Attio-style): lanes Callee / Bot / You with voiced segments in
the speaker colour (thin sub-bars: the Russian interpreter voice), minute ticks, markers for questions to
you (amber), facts passed (teal) and barge-ins (red); a playhead follows the player; click anywhere seeks
and plays. The transcript is **two columns** per turn: "<call language> — original" left, "<owner language> —
translation" right (your rows: your speech right, the call-language text actually passed to the bot left). The gutter time is the
turn's position in the recording; clicking a row seeks there; the playing row is highlighted and scrolled
into view until you scroll yourself. Calls without timing fall back to approximate seeking and no timeline.
A `Both · <owner language> · <call language>` switch hides a column. Right after a call ends the live screen switches here. Rail: task, facts passed, cost breakdown.

### 4. Empty and error states

| State | Where | What the owner sees |
|---|---|---|
| Config missing (`caller doctor` fails) | Setup replaces New call | Doctor lines (✓ / ✗ / ? per check), each failing line with a one-sentence fix and its console link; "Re-run check"; History still reachable. |
| Mic permission denied | New call pre-flight + banner | "Microphone blocked — you can't answer the bot by voice." How to allow (lock icon → Microphone → Allow → reload). Call stays possible ("Call without mic") — every `ask_owner` will then fall back. |
| No answer / busy / failed | Live screen, header + end card | Short reason ("No answer after 45 s", "Busy", Twilio error text with code), cost, actions Retry, Edit task, History. |
| OpenAI disconnected mid-call | Live screen banner above transcript | Red: "Bot connection lost — reconnecting (2/3). The callee hears silence." Hang-up gets emphasis. If only translation drops: amber "Interpreter offline — showing German", German becomes the primary line. If only the assistant drops: mic indicator turns red, "Your voice isn't reaching the bot". |

## Live transcript line model

The transcript is a **script**, not a chat: left gutter (speaker name, time), right text column (max
66 ch). Rows are ordered by speech start time, keyed by utterance id, and never reorder.

| Speaker | Gutter colour | Text |
|---|---|---|
| Callee | `--callee` | Russian 17 px + German 13.5 px faint |
| Bot | `--bot` | same |
| You | `--you` | Russian only, plus a handoff receipt |
| Event | — | one 12.5 px grey line with an icon: status, consent, tool call |

Consecutive rows from the same speaker drop the gutter label.

**Arrival order.** German (whisper) usually arrives first; Russian (translate) lags about a clause.

1. Speech starts → the row appears with the German partial (faint, caret) and a **pending marker** in the
   Russian slot (three soft dots). The row exists before any Russian so the owner sees *who* is talking.
2. Russian deltas append to the Russian line in `--text-2` with a caret (`.is-partial`).
3. Segment final → the line switches to full contrast. If the final text differs from the deltas
   (revision), the text is replaced in place and the row flashes `--revise` for 800 ms. No "edited" badge.
4. Late Russian for an older row (the next speaker already started) fills that row in place; scroll anchoring
   keeps the viewport still.
5. Fragments are shown as they come, joined with spaces; no attempt to fix grammar in the UI.
6. Barge-in: the interrupted bot row ends with "— cut off" in `--text-3`.

**Auto-scroll** stays pinned to the bottom unless the owner scrolls up; then a "↓ New lines" pill appears.

**Your speech.** Every owner utterance becomes a You row (Russian transcript). If the assistant forwarded it,
the row carries a green **handoff receipt** — "Passed to bot" (the brief's "Передано боту"; chrome stays
English) plus the exact call-language `text_call`, i.e. what the callee will hear. If it was not forwarded (talk
aside, a question to the assistant), the row is dimmed with "Not passed to the bot" and the assistant's short
text reply, if any.

**Tool calls** show as event rows (`⚙ ask_owner`, `⚙ end_call · appointment booked`).

## The `ask_owner` flow

1. Bot calls `ask_owner(question)` and says a short wait phrase in the call language (a normal Bot row).
2. An event row "Bot asks you" is added to the transcript, and the **ask card** slides into the dock: amber
   surface, the question in 20 px Russian, a thin draining bar for the 60 s fallback with "Bot offers a
   callback in 0:42". Page title becomes "● Question — caller".
3. A short two-note chime plays, translators duck to −18 dB, and the assistant reads the question out. The
   owner may start answering during the readout — owner speech stops the readout.
4. The card's mic line switches to **Listening for your answer** with the level meter and the live partial
   transcript ("двенадцатое марта…").
5. End of the owner's turn → "Passing to bot…" → the card turns green-tinted with the receipt
   "Passed to bot · Geburtsdatum: 12. März 1985" and collapses after 2 s. The answer remains in the transcript
   as a You row with its receipt, and in the rail's facts.
6. If the assistant could not extract an answer, it says so in text on the card ("Не расслышал дату —
   повторите?"); the card stays open and the countdown continues.
7. At 0:00 the card turns grey: "Bot moved on: offered to send it by e-mail". A late answer is still passed;
   the card says "Late answer — passed, the bot will use it if the call is still on".
8. Mic muted when a question arrives → the card says "Mic is muted — press M to answer".

Two questions at once stack in one card ("1 of 2"); one answer can resolve both.

## Mic mode: always on

The mic is **open for the whole call**, with server VAD on the assistant session; `M` mutes it.

- **Voice-only answers** were decided; push-to-talk reintroduces a button for every answer, at the most
  stressful moment, and needs keyboard focus.
- **Nothing the owner says reaches the callee directly** — only the assistant's `pass_to_caller` text. A
  false trigger costs a stray hint, not an embarrassing utterance, and every forward is visible as a
  receipt the owner can correct by voice ("нет, не то, отмени").
- **Headphones + Chrome echo cancellation** keep the interpreter's voice out of the mic; the pre-flight
  strip reminds about headphones.
- **Interjections anytime** are a requirement; an "only during questions" mic would block them.

Rejected: push-to-talk (above); mic only while a question is pending (blocks interjections); hold-to-review
before forwarding (adds seconds to the 3 s answer budget).

## Keyboard

| Key | Where | Action |
|---|---|---|
| `H` | Live | Hang up (immediately; no text inputs exist on that screen) |
| `I` | Live | Mute / unmute interpreter |
| `M` | Live | Mute / unmute mic |
| `End` | Live | Jump to latest line, re-pin auto-scroll |
| `⌘↩` | New call | Call |
| `/` | History | Focus search |
| `Space` | Detail | Play / pause |

Shortcut hints are shown inside the buttons as `<kbd>`. Letter keys are ignored while focus is in a text
field. `Esc` is deliberately not hang-up: it is pressed reflexively to dismiss things.

## Tokens

One definition per token using `light-dark()` (Chrome ≥ 123), driven by `color-scheme: light dark`, so
`prefers-color-scheme` works with no duplicated blocks. Full values in the mockup's `:root`.

| Token | Use |
|---|---|
| `--bg`, `--surface`, `--surface-2` | page, cards, inset areas |
| `--border`, `--border-strong` | hairlines, inputs |
| `--text`, `--text-2`, `--text-3` | primary, secondary/partial, German/meta |
| `--accent` | links, focus ring |
| `--callee`, `--bot`, `--you` | speaker labels |
| `--ask`, `--ask-bg`, `--ask-border` | question card |
| `--ok`, `--ok-bg` | call button, in-call dot, receipts |
| `--danger`, `--danger-bg` | hang up, errors |
| `--warn`, `--warn-bg` | degraded states, no-recording chip |
| `--revise` | revision flash |
| `--font-sans` | `-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif` |
| `--font-mono` | `ui-monospace, "SF Mono", Menlo, Consolas, monospace` — numbers, timers, cost |
| `--fs-tr` / `--fs-orig` / `--fs-ui` / `--fs-small` | 17 / 13.5 / 14 / 12.5 px |
| `--radius`, `--radius-sm` | 10 / 6 px |

Timers and costs use `font-variant-numeric: tabular-nums`. Motion respects `prefers-reduced-motion`
(no pulsing, no shimmer; the countdown bar still moves).

## Directions considered

**A. Chat bubbles.** Familiar, but there are four speakers, not two; left/right alignment implies a
two-party chat; bubbles waste width and stack badly with a second language line.

**B. Parallel columns** (German left, Russian right). Good for checking translation, but doubles eye travel,
and the clause-level lag pulls the columns out of alignment exactly when the owner needs to read.

**C. Live captions** (one large current line, history hidden). Calmest, but questions often refer to
something said 20–30 s earlier. Kept one idea: a single fixed place that demands attention.

**Chosen: script + dock.** A single-column screenplay transcript reads well in two languages, tolerates lag
(rows exist before their Russian arrives), and reuses the same markup in history. The bottom dock puts the
question, the mic and every control in one fixed place, so the owner never hunts during a live call.
