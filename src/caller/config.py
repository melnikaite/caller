"""Settings loaded from ~/.caller/.env (process environment wins)."""

from __future__ import annotations

import os
from dataclasses import dataclass, fields
from pathlib import Path

from dotenv import dotenv_values

HOME = Path(os.environ.get("CALLER_HOME", Path.home() / ".caller"))
ENV_FILE = HOME / ".env"

ENV_TEMPLATE = """\
# caller configuration. Paste each value after "=", no quotes, no spaces.
# Then run `caller doctor` until every line is green. DESIGN.md "Accounts" has the full steps.

# ---- OpenAI (https://platform.openai.com) ----
# API keys -> "Create new secret key" (project "caller"), starts with sk-
OPENAI_API_KEY=
OPENAI_BASE_URL=https://api.openai.com/v1
# gpt-realtime-2.1-mini (cheap) or gpt-realtime-2.1 (smarter, ~3x the price)
CALL_MODEL=gpt-realtime-2.1-mini

# ---- Twilio (https://console.twilio.com) ----
# Account Info box on the console home page, starts with AC
TWILIO_ACCOUNT_SID=
# Account -> API keys & tokens -> Create API key (Standard): SID starts with SK, the secret is shown once
TWILIO_API_KEY_SID=
TWILIO_API_KEY_SECRET=
# Your own mobile, verified in Phone Numbers -> Verified Caller IDs, E.164 format: +49151...
CALLER_ID=

# ---- ngrok (https://dashboard.ngrok.com) ----
# Getting Started -> Your Authtoken
NGROK_AUTHTOKEN=
# Optional - leave empty to use the free domain ngrok assigns. Without https://, e.g. something.ngrok-free.app
NGROK_DOMAIN=

# ---- You ----
# How the bot introduces you ("the AI assistant of <first name>")
OWNER_NAME=
# Where the callee should send a written confirmation (the bot spells it out if asked)
OWNER_EMAIL=

# ---- Languages ----
# Language the bot speaks on the call (ISO 639-1 code: de, en, fr, ...); can be changed per call in the UI
CALL_LANGUAGE=de
# Your language: live interpretation, questions and summaries (must be a gpt-realtime-translate output language)
OWNER_LANGUAGE=ru
# IANA timezone for "today"/"tomorrow" in prompts, e.g. Europe/Berlin; empty = this computer's timezone
TIMEZONE=
"""


@dataclass(frozen=True)
class Settings:
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    call_model: str = "gpt-realtime-2.1-mini"
    assistant_model: str = "gpt-realtime-2.1-mini"
    translate_model: str = "gpt-realtime-translate"
    transcribe_model: str = "gpt-realtime-whisper"
    summary_model: str = "gpt-5.4-mini"
    planner_model: str = "gpt-5.6-terra"
    supervisor_model: str = "gpt-5.6-luna"
    call_voice: str = "marin"
    call_transcript: bool = True

    twilio_account_sid: str = ""
    twilio_api_key_sid: str = ""
    twilio_api_key_secret: str = ""
    caller_id: str = ""

    ngrok_authtoken: str = ""
    ngrok_domain: str = ""

    owner_name: str = ""
    owner_email: str = ""

    call_language: str = "de"
    owner_language: str = "ru"
    timezone: str = ""  # empty = system local timezone

    port: int = 8790
    max_call_minutes: int = 20
    ask_owner_stall_s: int = 15
    ask_owner_fallback_s: int = 60

    @property
    def home(self) -> Path:
        return HOME

    @property
    def db_path(self) -> Path:
        return HOME / "caller.db"

    @property
    def recordings_dir(self) -> Path:
        return HOME / "recordings"

    @property
    def realtime_url(self) -> str:
        base = self.openai_base_url.rstrip("/")
        return base.replace("https://", "wss://", 1).replace("http://", "ws://", 1) + "/realtime"

    def missing(self) -> list[str]:
        required = [
            "openai_api_key",
            "twilio_account_sid",
            "twilio_api_key_sid",
            "twilio_api_key_secret",
            "caller_id",
            "ngrok_authtoken",
            "owner_name",
        ]
        return [name.upper() for name in required if not getattr(self, name)]


def ensure_home() -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    (HOME / "recordings").mkdir(exist_ok=True)
    if not ENV_FILE.exists():
        ENV_FILE.write_text(ENV_TEMPLATE)
        ENV_FILE.chmod(0o600)


def load_settings() -> Settings:
    ensure_home()
    values = {k.lower(): v for k, v in dotenv_values(ENV_FILE).items() if v not in (None, "")}
    values.update({k.lower(): v for k, v in os.environ.items() if k.lower() in _FIELD_TYPES and v})
    kwargs = {}
    for name, typ in _FIELD_TYPES.items():
        if name in values:
            raw = values[name]
            if typ is bool:
                kwargs[name] = raw.strip().lower() in ("1", "true", "yes", "on")
            elif typ is int:
                kwargs[name] = int(raw)
            else:
                kwargs[name] = raw.strip()
    return Settings(**kwargs)


_FIELD_TYPES = {f.name: {"bool": bool, "int": int}.get(f.type, str) for f in fields(Settings)}
