# caller — guide for contributors and coding agents

AI places phone calls on the owner's behalf in a configurable call language (default German); the owner
follows live through an interpreter in their own language (default Russian) and answers the bot's questions
by voice. Architecture, decisions and milestones: `DESIGN.md`. UI spec: `docs/UI.md`,
static mockup `design/mockup.html`. User-facing setup: `README.md`.

This file is the single source of project instructions for any coding agent (Claude Code reads it via
`CLAUDE.md`, Codex/Cursor/others read `AGENTS.md` directly) and for humans.

## Contributing

- **Setup:** `uv sync` (Python 3.13, pinned in `.python-version`). No Docker, no Homebrew, no system
  libraries: every dependency must install via uv on macOS and Windows (check new ones with
  `uv pip compile pyproject.toml --python-platform x86_64-pc-windows-msvc --python-version 3.13 --only-binary :all:`).
- **Tests:** `uv run pytest -q` must pass. They are fully offline (fake OpenAI realtime server + fake Twilio
  stream in `tests/fakes.py`); no keys, no network. New behaviour in the call flow gets a scenario in
  `tests/test_call_flow.py`; anything you had to re-check by hand twice deserves a test.
- **Live checks** need your own accounts (`~/.caller/.env`, see `.env.example`): `uv run caller doctor`, then a
  test call to your own second phone. Never commit `.env`, recordings or `caller.db`; never paste keys into
  issues, PRs or chat.
- **Design first:** if a change does not fit the model in `DESIGN.md` (sessions, event log, invariants
  below), update `DESIGN.md` in the same PR before the code. External APIs here move fast (OpenAI realtime,
  Twilio console) — verify against current docs instead of memory, and record verified facts in this file.
- **Language:** code, comments, docs, UI labels, commits and PRs in English. Transcript content is
  in the call/owner languages by design. Never hardcode a language: use the call's `call_lang` /
  `owner_lang` (see `languages.py`, `prompts.call_lang_of` / `owner_lang_of`).
- **Style:** small focused PRs; short comments that explain *why*; no new dependency without a reason in
  the PR description.

## Commands


- `uv sync` — install; `uv run caller serve` / `uv run caller doctor`; `uv tool install -e .` for the CLI.
- `caller install` / `caller uninstall` — macOS: LaunchAgent `com.caller.serve` + `~/Applications/Caller.app`; Windows:
  Start-menu + Startup `.lnk` → `callerw.exe` (windowless gui-script). `caller open` starts the server if needed + opens the UI.
  Never bootstrap a real agent from tests: they stub `subprocess.run` and use a tmp HOME.
- `uv run pytest -q` — tests (offline; fake OpenAI/Twilio, no keys needed).
- Data and config live in `~/.caller/` (`.env`, `caller.db`, `recordings/`); set `CALLER_HOME` to isolate.

## Code map (`src/caller/`)

| File | Role |
|---|---|
| `session.py` | One call: Twilio media stream ↔ OpenAI sessions [1] call, [2]/[2'] translators (callee track speech-gated), [3] owner assistant; ask_owner/pass_to_caller; supervisor scheduling; barge-in; recordings; post-call summary + cost |
| `planner.py`, `supervisor.py` | Text models: plan before dialing (`/api/plan`, first event `plan`); per-callee-turn review on a side path (relay → ask_owner, nudge → [System] item, `plan_progress`) |
| `server.py` | FastAPI: local UI + `/api/*`, owner WebSocket `/ws/calls/{id}`, public `/twilio/status` + `/twilio/stream` |
| `realtime.py` | Thin WebSocket client for `/v1/realtime` and `/v1/realtime/translations` |
| `store.py` | SQLite; `events` is the source of truth per call |
| `languages.py` | ISO 639-1 code → English/native name; `TRANSLATE_OUTPUT` (owner languages the interpreter supports); fixed wait phrases |
| `prompts.py` | System prompts (call, assistant, planner, supervisor, summary) + tool schemas |
| `recorder.py`, `audio.py` | Timeline recorder → MP3 (lameenc); μ-law/PCM/resampling (audioop-lts) |
| `tunnel.py` | ngrok tunnel opened per call (`open` → public host, `close` in `finish()`); `NGROK_DOMAIN` optional |
| `install.py` | `caller install/uninstall/open`: macOS LaunchAgent + Caller.app; Windows .lnk shortcuts |
| `telephony.py`, `doctor.py`, `llm.py`, `costs.py`, `config.py` | Twilio REST (host passed per call), health checks, chat calls, prices, settings; `.env.example` == `ENV_TEMPLATE` (tested) |

## Invariants

- The callee's critical path is session [1] only; nothing on a side path may await before [1] gets audio.
  The supervisor is a side path: spawned after a callee turn, at most one in flight, never awaited by [1].
- The bot never invents owner facts: only the task and `[Owner]` messages.
- `events` is the source of truth; live UI, history, summary and "Call back" context are derived from it.
  Streaming deltas are broadcast (`kind: "live"`) but not stored; finals are events.
- The tunnel exists only while a call is running; through it only `/twilio/*` and `/healthz` answer (`PublicOnlyTwilio`); the UI/API can
  place paid calls and is loopback-only. Twilio endpoints check a per-call token.
- No consent to record → no audio derived from the callee's voice is saved (`callee`, `tr_callee`; `ru_callee` in old calls).

## OpenAI wire protocol (verified against the docs, Dec 2026)

- Call/assistant: `wss://api.openai.com/v1/realtime?model=…`, no `OpenAI-Beta` header, GA `session.update`
  with `session.type="realtime"`, `audio.input/output.format` (`audio/pcmu` for Twilio, `audio/pcm` 24 kHz
  for the browser), `output_modalities` is either `["audio"]` or `["text"]`.
- Translate: `wss://api.openai.com/v1/realtime/translations?model=gpt-realtime-translate`; client events
  only `session.update` (no `type`; `audio.output.language`), `session.input_audio_buffer.append`
  (PCM16 24 kHz, 200 ms chunks), `session.close`. Server: `session.output_audio.delta`,
  `session.output_transcript.delta`, `session.input_transcript.delta`. No voice choice, no turn boundaries.
- `gpt-realtime-translate` output languages (`audio.output.language`, so the only valid OWNER_LANGUAGE values):
  13 — `en es pt fr ja ru zh de ko hi id vi it`; input: 70+ languages, auto-detected. Source:
  https://developers.openai.com/cookbook/examples/voice_solutions/realtime_translation_guide (and the model
  page https://developers.openai.com/api/docs/models/gpt-realtime-translate), checked Dec 2026. `caller doctor`
  rejects other owner languages. The call language only needs [1] + transcription, which cover far more.

## Owner page WebSocket `/ws/calls/{id}`

Server → page, text JSON:
- `{"kind":"event", id, ts, type, data}` — persisted events, replayed in full on connect. Types: `plan` {plan, call_lang, owner_lang}
  (always the first event), `plan_progress` {done: [step ids]}, `supervisor` {relay_owner, nudge, done_steps}
  (only when non-empty), `status`,
  `utterance` {speaker: callee|bot|owner, lang: <ISO code>, text, line_id, t, t_end?} (callee/bot in `call_lang` = original,
  in `owner_lang` = interpreter; owner in `owner_lang`), `ask_owner` {ask_id, question,
  fallback_s, source?: "supervisor"}, `ask_timeout`, `owner_hint` {text_call, note_owner}, `consent` {granted}, `barge_in`, `end_call`,
  `ended` {status, outcome, recordings, timeline {track: [[start,end],…]}, duration}, `summary` {text}, `cost`, `error` {where, message}, `mic`.
  Plan fields: `steps[].do_owner`, `missing_owner`, `summary_owner`, `opening`, `wait_phrase`, callee `address`
  informal|formal.
  **Old calls** (before configurable languages) have no `call_lang`/`owner_lang` (= de/ru) and the old names
  `question_ru`, `text_de`/`note_ru`, `text_ru`, `relay_ru`, `do_ru`/`missing_ru`/`summary_ru`/`opening_de`,
  address du|Sie, tracks `ru_callee`/`ru_bot`. Every reader (server `transcript_text`, planner/supervisor parse,
  `transcript-model.js`, `app.js`) uses `new ?? old`; the `calls.summary_ru` column is renamed to `summary` on open.
- `{"kind":"live", line_id, speaker, lang, text}` — streaming delta to append to line `line_id` (the final
  `utterance` with the same `line_id` replaces it); `{"kind":"live","type":"cost",cost}`;
  `{"kind":"live","type":"flush","channel":2}` — on barge-in: stop all scheduled bot→owner-language audio and reset its play-head.
- `{"kind":"state", status, active, consent, cost, asks[], fallback_s}` — after replay and at the end.

  `t`/`t_end` and `timeline` are seconds from the Twilio stream start (`Recorder.t0`, = 0:00 of every MP3).
  `timeline` holds voiced segments of callee/bot/owner/tr_callee/tr_bot; it is timing only, kept without consent.

Server → page, binary: first byte channel (1 callee→owner language, 2 bot→owner language, 3 assistant voice), then PCM16 mono 24 kHz.
Page → server: binary PCM16 mono 24 kHz mic audio; text `{"type":"hangup"}`, `{"type":"mic","on":bool}`.
