# caller

An AI places a phone call on your behalf in a language of your choice; you follow it live in yours — an
interpreter voice in your headphones plus a transcript — and when the bot is missing information it asks
you; you answer by voice and it carries on in the call language. Defaults: the call in German, you in
Russian (`CALL_LANGUAGE` / `OWNER_LANGUAGE`; the call language can also be picked per call).

Twilio (your own mobile as a verified caller ID, no number rental) + OpenAI Realtime
(`gpt-realtime-2.1-mini` for the call, `gpt-realtime-translate` for the interpreter). Runs locally on macOS or Windows; a free
ngrok tunnel, opened only for the duration of a call, lets Twilio reach it. Roughly $0.15–0.20 per minute.

How it works and why: [DESIGN.md](DESIGN.md). UI spec: [docs/UI.md](docs/UI.md).

## Setup (macOS and Windows)

### 1. Install

**macOS** — open Terminal and paste:

```sh
curl -LsSf https://astral.sh/uv/install.sh | sh
~/.local/bin/uv tool install git+https://github.com/melnikaite/caller
~/.local/bin/caller install
```

**Windows** — open PowerShell (Start → "PowerShell") and paste:

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
& "$env:USERPROFILE\.local\bin\uv.exe" tool install git+https://github.com/melnikaite/caller
& "$env:USERPROFILE\.local\bin\caller.exe" install
```

The first line installs [uv](https://docs.astral.sh/uv/) (official installer), the second installs `caller`,
the third sets up autostart at login and the **Caller** shortcut (macOS: app in `~/Applications`; Windows:
Start menu). The config lives in `~/.caller/.env` (Windows: `%USERPROFILE%\.caller\.env`).

### 2. Config

Either drop a ready `.env` into `~/.caller/.env` (e.g. from the person who set up the accounts), or fill in
the one `caller install` opened (template: [.env.example](.env.example)). Then run `caller doctor` until
every line is ✔.

| Variable | Where to get it |
|---|---|
| `OPENAI_API_KEY` | platform.openai.com → API keys → Create new secret key (needs prepaid credits) |
| `TWILIO_ACCOUNT_SID` | console.twilio.com home page, Account Info (starts with `AC`) |
| `TWILIO_API_KEY_SID` / `_SECRET` | Twilio console Search → "Create API key" (Standard); the secret is shown once |
| `CALLER_ID` | Your mobile, verified in Twilio (Search → "Verified Caller IDs"), `+49151…` |
| `NGROK_AUTHTOKEN` | dashboard.ngrok.com → Your Authtoken (free account) |
| `NGROK_DOMAIN` | Optional — leave empty to use the free domain ngrok assigns |
| `OWNER_NAME`, `OWNER_EMAIL` | Who the bot calls for, and where to send written confirmations |
| `CALL_LANGUAGE` | Default language the bot speaks (ISO 639-1 code, default `de`); the New-call screen can change it per call |
| `OWNER_LANGUAGE` | Your language for the interpreter, questions and summaries (default `ru`); must be one of `en es pt fr ja ru zh de ko hi id vi it` (what `gpt-realtime-translate` can speak) |
| `TIMEZONE` | IANA timezone the bot uses for "today"/"tomorrow", e.g. `Europe/Berlin`; empty = this computer's timezone |

Twilio also needs every country you will call enabled in Voice Geo Permissions (console Search → "geo
permissions"); `caller doctor` checks your CALLER_ID's country, and a call to a blocked country fails with a
message naming it. Twilio's
new "One Console" breaks old deep links — use its Search. Full steps:
[DESIGN.md § Accounts](DESIGN.md#accounts-done-by-the-owner-before-milestone-1).

### 3. Use

Open **Caller** from Applications or Spotlight (Windows: Start menu → "Caller"; it opens in your default
browser — Chrome or Edge recommended; allow the microphone on the first call). The app is also running in the background after every
login. Put headphones on: the page plays the interpreter and listens to your microphone for the whole call
(`M` mutes the mic, `I` the interpreter, `H` hangs up).

### 4. Update / remove

- Update: `uv tool upgrade caller`, then `caller install` again (re-registers the autostart).
- Remove: `caller uninstall && uv tool uninstall caller` (your data in `~/.caller/` stays). On Windows, run
  `caller uninstall`, end "callerw.exe" in Task Manager (or reboot), then `uv tool uninstall caller`.
- `caller open` starts the background server if needed and opens the UI (what the shortcut does).

### Sharing one setup

The `.env` holds the account owner's secrets — send it privately, never via a public chat. `CALLER_ID` is
the number callees see and call back, and `OWNER_NAME` is who the bot says it calls for: whoever uses a
copy should set their own name, and verify their own number in Twilio if they want callbacks on their
phone. Only one call at a time per ngrok account (the tunnel is open only during a call).

## Privacy and law

The bot says it is an AI assistant and asks for consent to record. Without consent no audio derived from
the callee's voice is stored (only the bot's side and the text transcript). Everything stays in
`~/.caller/`; the tunnel exposes only the Twilio webhooks, never the UI.

## Development

From a checkout: `uv sync`, then `uv run caller serve` / `uv run caller doctor`.
`uv run pytest -q` runs the whole call flow offline against fake OpenAI and Twilio servers.
Contributing (humans and coding agents alike): see [AGENTS.md](AGENTS.md) — setup, tests, invariants and
the verified wire protocols. Claude Code picks it up through `CLAUDE.md` and ships a `worker` subagent in `.claude/`.

## License

MIT, see [LICENSE](LICENSE).
