# caller — AI phone calls on your behalf, with a live interpreter for the owner

## Goal

The owner gives a task ("book a doctor's appointment, any slot Tue–Thu after 14:00, my data: …") and a
phone number. An AI places the call and talks to the callee in the call language. The owner follows the
call live in their own language (voice in headphones + text on a web page) and, when the bot lacks
information, answers by voice in it; the bot continues in the call language. The original use case — and
the defaults — is German calls for a Russian-speaking owner; the rest of this document uses de/ru as the
example.

## Non-goals (v1)

- Inbound calls. Callbacks land on the owner's own mobile; the owner does not pick up and instead presses
  "Call back" in the history, which places a new outbound call with the previous call's context.
- Buttons / multiple-choice answers to the bot's questions — voice only.
- Docker, local LLM/STT/TTS (measured too slow for a phone call: XTTS RTF 1.6, ~3 s per turn).
- Renting a Twilio number.

## Decisions

| Topic | Decision |
|---|---|
| Languages | **Configurable, nothing hardcoded.** `CALL_LANGUAGE` (default `de`, overridable per call: `call_lang` on `/api/plan` and `/api/calls`, a select on the New-call screen) and `OWNER_LANGUAGE` (default `ru`). Both are stored per call (`calls.call_lang/owner_lang` and in the `plan` event), so history renders correctly; old calls without them are de/ru. Prompt instructions stay English with the language names filled in, plus "Speak only <call language>"; German example turns are used for German calls, English examples with a note otherwise. The owner language must be a `gpt-realtime-translate` output language (13, see AGENTS.md); `caller doctor` checks. Same call and owner language → the interpreters [2]/[2'] are not opened. Field names are language-neutral (`question`, `text_call`/`note_owner`, `relay_owner`, `do_owner`, `summary_owner`, `tr_callee`); readers fall back to the old `*_ru`/`*_de` names for stored calls. `TIMEZONE` (default: system local) feeds "now" in the prompts. |
| Telephony | Twilio Programmable Voice, outbound only, **owner's own mobile number as a verified caller ID** (no number rental, no German regulatory bundle; EEA caller ID gets the cheap German-mobile rate ≈ $0.04/min vs ≈ $0.24–0.38 from a US number). Upgraded (paid) account, prepaid balance, no auto-recharge. |
| Audio transport | Twilio Media Streams, one bidirectional stream per call (μ-law 8 kHz). The bot's audio is ours (we generate it), so one stream is enough. |
| AI provider | **OpenAI directly.** OpenRouter's realtime is alpha and only has `gpt-realtime-2.1` (no mini, translate, whisper). Keep base URL + key in config so switching later is one line. |
| Call model | `gpt-realtime-2.1-mini` (default), `gpt-realtime-2.1` switchable via config if mini is too weak at negotiation. Speech-to-speech, input `audio/pcmu` straight from Twilio. |
| Interpreter | `gpt-realtime-translate` (`/v1/realtime/translations`), target = owner language (`ru` by default), PCM16 24 kHz in/out. Two sessions: callee track and bot track. No voice parameter: the model adapts to the source speaker, so the two sides sound different anyway. Russian text comes from `session.output_transcript.delta` (confirmed in the docs). Deltas have no turn boundaries: a ~1.5 s pause or the other side starting closes a line. Bot audio is fed at real-time pace so a barge-in drops what the callee never heard. Billed per audio minute sent, so the callee track is speech-gated: only between [1]'s VAD `speech_started`/`speech_stopped`, plus a 0.5 s pre-roll ring buffer (VAD reports late) and a 0.6 s tail; the bot track naturally only carries audio while the bot speaks. |
| Original transcript | No separate session: [1]'s own input transcription (`gpt-realtime-whisper`, `language: <call_lang>`, `delay: low`) for the callee, and [1]'s output transcript for the bot. |
| Owner assistant | `gpt-realtime-2.1-mini` session on the owner's mic (PCM16 24 kHz, owner language). Text-only output except when it reads out an `ask_owner` question (per-response `output_modalities: ["audio"]`). Tool `pass_to_caller(text_call, note_owner)`. |
| Planner | Before dialing, `gpt-5.6-terra` (`PLANNER_MODEL`, reasoning medium, JSON) turns the owner's loose task into an explicit plan: callee + register (informal|formal, i.e. du/Sie in German), numbered steps (English for the bot, owner language for the owner), facts, things to relay, opening, `missing_owner`, `summary_owner`, `wait_phrase`. The first real call showed the voice model skips requests buried in a loose task. The owner sees the plan on the New-call screen (`POST /api/plan`); `POST /api/calls` plans server-side if no plan is given. Stored as the call's first event `plan`; rendered into [1]'s instructions (with the current date/time). |
| Supervisor | Side path, `gpt-5.6-luna` (`SUPERVISOR_MODEL`, reasoning low, JSON). After each final callee utterance it reviews the plan (with done flags), the last ~30 transcript lines, pending asks and the latest turn; at most one review in flight (a newer turn is reviewed right after). Returns `relay_owner` (→ the same `ask_owner` path, `source: supervisor`, plus a `[System]` note to [1]), `nudge` (→ `[System]` item, no response), `done_steps` (→ event `plan_progress`). Catches the bot answering in the owner's place. |
| Bot length | Short-turn examples in the prompt, plus `max_output_tokens: 500` on [1] (≈ 20 s of speech) as a hard cap. |
| Async tool calls | The Realtime API has no async flag. `ask_owner` returns at once (`sent_to_owner`); the answer is injected later as a user message `[Owner] …`, and `response.create` is sent only when no response is active and the callee is silent. |
| Exposure | Through the tunnel only `/twilio/*` and `/healthz` answer; the UI/API (which can place paid calls) is loopback-only. Twilio endpoints check a per-call random token. |
| Recordings | MP3 via `lameenc` (pip wheel), per track + stereo `call.mp3`. |
| Tunnel | ngrok free tier, Python `ngrok` package (authtoken from a free account). Tunnel opened per call (before dialing, in parallel with the OpenAI sessions) and closed when the call ends; `NGROK_DOMAIN` optional (empty = the account's assigned dev domain; Twilio gets the URLs per call). Lets several Macs share one ngrok account — one call at a time. |
| UI | Local web page served by the same FastAPI app; plain HTML + JS + WebSocket, no build step. Mic and headphones via the browser (getUserMedia / WebAudio, browser echo cancellation). |
| Packaging | uv only, `uv tool install`, entry point `caller`; data in `~/.caller/` (SQLite, recordings, config). macOS: `caller install` registers a LaunchAgent (`com.caller.serve`, `serve --no-browser` at login, KeepAlive) and `~/Applications/Caller.app` (starts the agent if needed, opens the UI); `caller uninstall` removes both. Windows: `caller install` creates Start-menu and Startup `.lnk` shortcuts (via PowerShell WScript.Shell) to the windowless gui-script `callerw.exe` (`open` / `serve --no-browser`). `caller open` (all platforms) starts the server if `/healthz` is down and opens the browser. |
| Port | 8790 (re-check with `lsof` — 8000–8011, 8080, 8100, 8210–8211, 8501, 8765, 9876–9877 are taken). |

## Architecture

```
            Twilio (owner's verified number as caller ID)
                │  bidirectional Media Stream, μ-law 8 kHz
                ▼
   ┌──────────── FastAPI app on the Mac ───────────┐  ← ngrok static domain
   │                                               │
   │ callee audio ─┬─► [1] Call (2.1-mini, de) ────────► German speech → Twilio
   │               │        │ ask_owner(question)
   │               ├─► [2]  translate → ru ─────────► browser: headphones + text
   │ bot audio ────┴─► [2'] translate → ru (2nd voice)
   │ callee turn (de text) ─► supervisor (text, side path) ─ relay → ask_owner, nudge → [1]
   │                                               │
   │ owner mic (browser) ─► [3] Assistant (2.1-mini) ─ pass_to_caller(text_call) ─► [1]
   └───────────────────────────────────────────────┘
```

Invariants:

- **The callee's critical path is session [1] only.** Translation, transcription and the assistant run in
  parallel and must never delay [1]'s reply.
- **Session [1] never invents facts about the owner.** Facts come only from the task and from
  `pass_to_caller`.
- **One source of truth per call: the event log** (timestamped events: utterances per speaker in de/ru,
  tool calls, owner hints, status changes, cost counters). The live UI, the history page, the summary and the
  "Call back" context are all derived from it.

## Call flow

1. **Prepare.** The planner turns the task into a plan; the owner sees a Russian summary, the numbered
   steps and what the other side may ask for (added to the task text if known), then calls.
2. **Opening line** (German): the bot is an AI assistant calling on behalf of <owner>, and asks for consent
   to record ("Ist es in Ordnung, wenn das Gespräch aufgezeichnet wird?"). EU AI Act disclosure; § 201 StGB
   for recording.
3. **Conversation.** Owner hears Russian in headphones and sees Russian text (+ faint German).
4. **Missing info.** [1] calls `ask_owner(question)` and says a short wait phrase in the call language (the plan's `wait_phrase`, else a built-in one, e.g. "Moment, ich frage kurz nach.").
   The question appears on the page and is read out to the owner by [3]. The owner answers by voice; [3] calls
   `pass_to_caller(text_call)`; [1] continues. While waiting, [1] covers other points or politely stalls every
   ~15 s; after ~60 s without an answer it falls back ("Darf ich Sie dazu zurückrufen?" / "Das reiche ich per
   E-Mail nach") and wraps up. Verify that `gpt-realtime-2.1-mini` handles a pending tool call without
   blocking the conversation (async function calling); otherwise return immediately and inject the answer
   as a conversation item later.
5. **Owner can interject anytime** by speaking; [3] forwards it as a hint.
6. **Closing.** The bot asks for a confirmation by **SMS or e-mail**, says the owner is hard to reach by
   phone, says goodbye.
7. **After the call.** Summary in Russian (2–3 lines), cost, saved to history.

## Recordings

All streams pass through the app, so all can be saved (per-track files + a stereo mix: callee left, bot
right; MP3 or Opus via a pip-installable encoder). **If the callee declines recording, do not store the
callee's audio** — keep only the bot/owner tracks and the text transcript.

## History page

List: date, number, task, duration, cost, Russian summary. Detail: full transcript (ru + de), audio player,
**"Call back"** — new outbound call to the same number with the previous call's transcript and summary in
the task context ("Sie hatten mich gerade angerufen wegen …").

## Costs (≈, Dec 2026 — verify on the first test call)

| Item | $/min |
|---|---|
| Twilio → German mobile, EEA caller ID | ≈ 0.04, billed per started minute |
| Twilio → German landline | ≈ 0.015–0.03 |
| Media Streams | ≈ 0.004 (2019 figure) |
| [1] `gpt-realtime-2.1-mini` ($10/$20 per 1M audio tokens in/out) | ≈ 0.035 measured on the first call (full `2.1`: ≈ 3×) |
| 2 × `gpt-realtime-translate` | 0.034 × speech share (callee: only while they speak, speech-gated; bot: only while it speaks) — ≈ 0.02–0.03 together |
| `gpt-realtime-whisper` input transcription in [1] | 0.017 |
| [3] assistant | ≈ 0 (idle most of the time) |
| Planner + supervisor (text models) | ≈ 0.04 per call |
| **Total with mini** | **≈ 0.11–0.13** (first real call before speech-gating: ≈ 0.17) |

One-off: OpenAI prepaid credits (from $5; a ChatGPT subscription does not cover the API), Twilio upgrade
top-up (≈ $20).

## Config (`~/.caller/.env`)

`OPENAI_API_KEY`, `OPENAI_BASE_URL` (default `https://api.openai.com/v1`), `CALL_MODEL`,
`TWILIO_ACCOUNT_SID`, `TWILIO_API_KEY_SID`, `TWILIO_API_KEY_SECRET`, `CALLER_ID` (owner's verified number),
`NGROK_AUTHTOKEN`, `NGROK_DOMAIN` (optional), `OWNER_NAME`, `OWNER_EMAIL`, `CALL_LANGUAGE` (default `de`),
`OWNER_LANGUAGE` (default `ru`), `TIMEZONE` (default: system local).

## Accounts (done by the owner, before milestone 1)

Console URLs drift; if a link 404s, find the same item in the console menu. Twilio moved to the new
"One Console" (Dec 2026): the old `console.twilio.com` deep links for Geo Permissions and API keys land on a
404 — use the console's Search ("geo permissions" → Communications › Voice › Settings; "Create API key").
A Standard API key cannot read the Account resource itself; `caller doctor` checks the balance instead.

**OpenAI** — a ChatGPT subscription does not cover the API.
1. Sign up / sign in: https://platform.openai.com/signup
2. Add a payment method and prepaid credits (from $5), auto-recharge off:
   https://platform.openai.com/settings/organization/billing/overview
3. Monthly budget alert/limit: https://platform.openai.com/settings/organization/limits
4. New project `caller`, then a key with Restricted permissions (Realtime + Model capabilities):
   https://platform.openai.com/api-keys → `OPENAI_API_KEY`

**Twilio**
1. Sign up: https://www.twilio.com/try-twilio (trial; skip buying a number when offered).
2. Upgrade to a paid account (one prepaid top-up, auto-recharge off):
   https://console.twilio.com/us1/billing/manage-billing/upgrade
3. Verify the owner's mobile as a caller ID (Twilio calls/SMSes a code):
   https://console.twilio.com/us1/develop/phone-numbers/manage/verified → `CALLER_ID`
4. **Enable every destination country in Voice Geo Permissions** — international calls are blocked by default
   (`caller doctor` checks the CALLER_ID's country; a blocked destination fails with Twilio error 21215/13227,
   shown with the country):
   https://console.twilio.com/us1/develop/voice/settings/geo-permissions
5. API key (Standard) instead of the Auth Token:
   https://console.twilio.com/us1/account/keys-credentials/api-keys
   → `TWILIO_API_KEY_SID`, `TWILIO_API_KEY_SECRET`; Account SID from https://console.twilio.com → `TWILIO_ACCOUNT_SID`

**ngrok**
1. Sign up: https://dashboard.ngrok.com/signup
2. Authtoken: https://dashboard.ngrok.com/get-started/your-authtoken → `NGROK_AUTHTOKEN`
3. Optional: the free static domain: https://dashboard.ngrok.com/domains → `NGROK_DOMAIN`

## Milestones

Each milestone ends with its acceptance check passing; measured numbers go into this file.

### 1. Skeleton
- `pyproject.toml` (uv): fastapi, uvicorn, websockets, twilio, ngrok, python-dotenv; entry point `caller`.
- `caller serve` — loads `~/.caller/.env`, starts the app on 8790, opens the browser. The ngrok tunnel is
  opened per call (domain optional) and closed afterwards.
- `caller doctor` — checks every external dependency and prints one line each: OpenAI key works and
  `GET /v1/models` lists `CALL_MODEL`, `gpt-realtime-translate`, `gpt-realtime-whisper`; Twilio credentials
  work, `CALLER_ID` is in the verified list, the CALLER_ID's country is allowed in Geo Permissions;
  ngrok tunnel reachable from outside.
- Event log + SQLite schema (calls, events) in `~/.caller/caller.db`.
- **Accept:** `caller doctor` all green; `https://<host>/healthz` answers through a temporary tunnel (the UI itself is loopback-only).

### 2. Call (session [1])
- `POST /api/calls {number, task}` → Twilio `calls.create` with TwiML
  `<Connect><Stream url="wss://<domain>/twilio/stream"/></Connect>`, status callback → event log.
- `/twilio/stream` bridges Twilio frames ↔ session [1] (`audio/pcmu` both ways, no resampling).
- Barge-in: on `input_audio_buffer.speech_started` send Twilio `clear`, `response.cancel`,
  `conversation.item.truncate` at the played position.
- Tool `end_call(reason)`; hang-up button on the page; max call duration guard.
- System prompt (German conversation, facts only from task/hints, AI disclosure, SMS/e-mail closing).
- **Accept:** call the owner's second phone (or a family member's), hold a 2-minute German conversation;
  median reply latency measured and < 1.5 s; interrupting the bot stops it within ~0.5 s.

### 3. Interpreter (sessions [2], [2'])  — UI/UX design pass first
- Design pass for the live-call screen and the history page (separate from implementation).
- Two `gpt-realtime-translate` sessions (callee track, bot track); convert μ-law 8 kHz → whatever input
  format translate accepts (likely PCM16 24 kHz; `audioop-lts` or numpy).
- Browser WebSocket: Russian audio frames → WebAudio playback (two voices), text events → page;
  German line (from [1]'s transcription) under the Russian one.
- **Accept:** translate's output transcript confirmed (or fallback wired); interpreter lag measured;
  the owner can follow a test call in Russian only.

### 4. Owner assistant (session [3])
- Browser mic (getUserMedia, echo cancellation on, headphones) → server → session [3].
- `ask_owner(question)` in [1] → question highlighted on the page and read out by [3]; translators
  ducked while it speaks.
- `pass_to_caller(text_call)` in [3] → `conversation.item.create` into [1] + `response.create` unless the
  callee is speaking.
- Stall timer (~15 s) and fallback (~60 s) in [1].
- **Accept:** a test task that deliberately omits the date of birth: the bot asks, the owner answers by voice,
  the callee hears the date within ~3 s of the owner finishing; an unsolicited owner hint also reaches the bot.

### 5. Wrap-around
- Prepare: planner (plan + missing data in Russian before dialing); supervisor during the call.
- Opening line with disclosure + recording consent; consent flag decides whether the callee track is saved.
- Recordings: per-track files + stereo mix in `~/.caller/recordings/<call_id>/`.
- Summary in Russian after hang-up; cost per call (OpenAI usage events + Twilio call price via API).
- History page (list + detail with transcript and player) and **"Call back"** with previous-call context.
- **Accept:** a full test call end to end shows up in history with summary, cost, transcript and audio;
  "Call back" opens with the right context.

### 6. Real use
- Test with a German-speaking friend playing a receptionist (refusals, fragments, interruptions, long
  holds); then one real call.
- Record measured latency, interpreter lag and cost per minute here; switch `CALL_MODEL` to `gpt-realtime-2.1`
  if mini fails on negotiation.

## Open items

- Separate UI/UX design pass (live call screen + history) before milestone 3.
- Exact prices from the OpenAI and Twilio pricing pages; Twilio upgrade minimum.
- Real interpreter lag on German (docs give no number).
- Whether 2.1-mini keeps talking naturally after `ask_owner` returns `sent_to_owner` (preambles are on by default in 2.x).
