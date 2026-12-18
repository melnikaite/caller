"""`caller doctor`: one line per external dependency."""

from __future__ import annotations

import socket
from dataclasses import asdict, dataclass

import httpx

from . import languages, telephony
from .config import ENV_FILE, Settings


@dataclass
class Check:
    name: str
    ok: bool
    detail: str


def _port_open(port: int) -> bool:
    with socket.socket() as sock:
        sock.settimeout(0.3)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def check_config(s: Settings) -> Check:
    missing = s.missing()
    if missing:
        return Check("config", False, f"fill in {', '.join(missing)} in {ENV_FILE}")
    return Check("config", True, str(ENV_FILE))


def check_languages(s: Settings) -> Check:
    call, owner = (s.call_language or "").strip().lower(), (s.owner_language or "").strip().lower()
    bad = [f"{var}={code!r} is not a known ISO 639-1 code (see caller/languages.py)"
           for var, code in (("CALL_LANGUAGE", call), ("OWNER_LANGUAGE", owner)) if not languages.known(code)]
    if not bad and owner not in languages.TRANSLATE_OUTPUT:
        bad.append(f"OWNER_LANGUAGE={owner!r}: the live interpreter (gpt-realtime-translate) cannot speak it; "
                   f"supported: {', '.join(sorted(languages.TRANSLATE_OUTPUT))}")
    if s.timezone:
        try:
            from zoneinfo import ZoneInfo

            ZoneInfo(s.timezone)
        except Exception:
            bad.append(f"TIMEZONE={s.timezone!r} is not an IANA timezone (e.g. Europe/Berlin; empty = this computer's)")
    if bad:
        return Check("languages", False, "; ".join(bad))
    return Check("languages", True, f"call {languages.name(call)}, owner {languages.name(owner)}")


def check_openai(s: Settings) -> Check:
    if not s.openai_api_key:
        return Check("openai", False, "OPENAI_API_KEY is empty")
    try:
        r = httpx.get(
            f"{s.openai_base_url.rstrip('/')}/models",
            headers={"Authorization": f"Bearer {s.openai_api_key}"},
            timeout=15,
        )
    except httpx.HTTPError as e:
        return Check("openai", False, f"request failed: {e}")
    if r.status_code != 200:
        return Check("openai", False, f"HTTP {r.status_code}: {r.text[:200]}")
    ids = {m["id"] for m in r.json().get("data", [])}
    wanted = {s.call_model, s.assistant_model, s.translate_model, s.summary_model, s.planner_model, s.supervisor_model}
    if s.call_transcript:
        wanted.add(s.transcribe_model)
    missing = sorted(wanted - ids)
    if missing:
        return Check("openai", False, f"key works, but these models are not available to it: {', '.join(missing)}")
    return Check("openai", True, f"key works, {len(wanted)} models available")


def check_twilio(s: Settings) -> list[Check]:
    if not (s.twilio_account_sid and s.twilio_api_key_sid and s.twilio_api_key_secret):
        return [Check("twilio", False, "TWILIO_ACCOUNT_SID / TWILIO_API_KEY_SID / TWILIO_API_KEY_SECRET are empty")]
    out = []
    try:
        # Standard API keys may not read the Account resource itself, but its sub-resources are fine.
        bal = telephony.client(s).api.v2010.account.balance.fetch()
        out.append(Check("twilio", True, f"credentials work, balance {float(bal.balance):.2f} {bal.currency}"))
    except Exception as e:  # twilio raises TwilioRestException / TwilioException
        return [Check("twilio", False, f"credentials rejected: {getattr(e, 'msg', e)}")]
    try:
        ok = bool(s.caller_id) and telephony.caller_id_verified(s)
        out.append(Check("caller id", ok, s.caller_id if ok else f"{s.caller_id or 'CALLER_ID empty'} is not in Verified Caller IDs"))
    except Exception as e:
        out.append(Check("caller id", False, str(e)))
    try:
        iso = telephony.country_of(s, s.caller_id) if s.caller_id else None
        if not iso:
            out.append(Check("geo permissions", False, f"could not look up the country of CALLER_ID; {telephony.GEO_HINT}"))
        else:
            ok = telephony.country_allowed(s, iso)
            detail = f"calls to {iso} allowed; {telephony.GEO_HINT}" if ok else f"calls to {iso} blocked: {telephony.GEO_HINT}"
            out.append(Check("geo permissions", ok, detail))
    except Exception as e:
        out.append(Check("geo permissions", False, f"could not read (check in the console): {e}"))
    return out


def check_tunnel(s: Settings) -> Check:
    """Open a temporary tunnel (as a call would), probe /healthz through it, close it."""
    if not s.ngrok_authtoken:
        return Check("tunnel", False, "NGROK_AUTHTOKEN is empty (dashboard.ngrok.com -> Your Authtoken)")
    import ngrok

    from .tunnel import forward_sync, host_of

    srv = None
    if not _port_open(s.port):
        # No server running: expose a throwaway responder instead.
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *a):
                pass

        srv = HTTPServer(("127.0.0.1", s.port), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        try:
            listener = forward_sync(s)
        except Exception as e:
            return Check("tunnel", False, f"ngrok refused: {e}")
        host = host_of(listener)
        try:
            r = httpx.get(f"https://{host}/healthz", timeout=15)
            ok = r.status_code == 200
            return Check("tunnel", ok, f"https://{host} reachable (opened per call)" if ok else f"https://{host}: HTTP {r.status_code}")
        except httpx.HTTPError as e:
            return Check("tunnel", False, f"https://{host} unreachable: {e}")
        finally:
            try:
                ngrok.kill()
            except Exception:
                pass
    finally:
        if srv:
            srv.shutdown()


def run_checks(s: Settings, tunnel: bool = True) -> list[Check]:
    checks = [check_config(s), check_languages(s), check_openai(s), *check_twilio(s)]
    if tunnel:
        checks.append(check_tunnel(s))
    return checks


def as_dicts(checks: list[Check]) -> list[dict]:
    return [asdict(c) for c in checks]
