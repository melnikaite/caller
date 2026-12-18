"""FastAPI app: local UI + API, and the public Twilio webhooks behind ngrok."""

from __future__ import annotations

import asyncio
import json
import logging
import webbrowser
from importlib import resources
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import doctor, planner, telephony
from . import languages
from .config import Settings
from .costs import CostMeter
from .prompts import call_lang_of, owner_lang_of
from .session import CallSession, transcript_text
from .store import Store

log = logging.getLogger(__name__)
STATIC = Path(str(resources.files("caller") / "static"))
LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]"}


class PublicOnlyTwilio:
    """Everything that arrives through the tunnel may only reach /twilio/* and /healthz.

    The UI and API can place paid calls, so they answer only on loopback with a local Host header.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            headers = dict(scope.get("headers") or [])
            host = headers.get(b"host", b"").decode().rsplit(":", 1)[0]
            forwarded = b"x-forwarded-for" in headers
            path = scope.get("path", "")
            local = host in LOCAL_HOSTS and not forwarded
            if not local and not (path.startswith("/twilio/") or path == "/healthz"):
                if scope["type"] == "http":
                    await send({"type": "http.response.start", "status": 404, "headers": []})
                    await send({"type": "http.response.body", "body": b""})
                else:
                    await send({"type": "websocket.close", "code": 1008})
                return
        await self.app(scope, receive, send)


class NewCall(BaseModel):
    number: str
    task: str
    plan: dict | None = None
    plan_usage: dict | None = None  # from /api/plan, so the planner's cost is counted into the call
    parent_id: str | None = None
    call_lang: str | None = None  # default: CALL_LANGUAGE; the owner language always comes from settings


class PlanRequest(BaseModel):
    task: str
    parent_id: str | None = None
    call_lang: str | None = None


def create_app(settings: Settings, store: Store | None = None) -> FastAPI:
    store = store or Store(settings.db_path)
    sessions: dict[str, CallSession] = {}
    app = FastAPI(title="caller")
    app.state.sessions = sessions
    app.state.store = store
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    @app.get("/")
    async def index():
        return HTMLResponse((STATIC / "index.html").read_text())

    @app.get("/api/doctor")
    async def api_doctor():
        # During a call the tunnel is in use; a second one on the same account would fail or disturb it.
        in_call = any(s.active for s in sessions.values())
        checks = await asyncio.to_thread(doctor.run_checks, settings, not in_call)
        return doctor.as_dicts(checks)

    @app.get("/api/settings")
    async def api_settings():
        return {
            "owner_name": settings.owner_name,
            "call_model": settings.call_model,
            "missing": settings.missing(),
            "call_language": call_lang_of(settings),
            "calling_code": telephony.calling_code(settings.caller_id),  # for numbers typed with a leading 0
            "owner_language": owner_lang_of(settings),
            "languages": {code: {"name": en, "native": nat} for code, (en, nat) in languages.LANGUAGES.items()},
        }

    def pick_call_lang(code: str | None) -> str:
        cl = call_lang_of(settings, code)
        if not languages.known(cl):
            raise HTTPException(400, f"unknown call language: {cl}")
        return cl

    def parent_context(parent_id: str | None) -> str:
        if not parent_id:
            return ""
        parent = store.get_call(parent_id)
        if not parent:
            raise HTTPException(404, "parent call not found")
        lang = languages.name(parent.get("owner_lang") or "ru")
        return f"Summary ({lang}): {parent.get('summary') or '-'}\nTranscript:\n{transcript_text(store.events(parent_id))}"

    async def plan_for(task: str, context: str, call_lang: str) -> tuple[dict, dict]:
        if not settings.openai_api_key:
            raise HTTPException(400, "OPENAI_API_KEY is not set")
        try:
            return await planner.make_plan(settings, task, context, call_lang=call_lang)
        except Exception as e:
            log.warning("planner failed: %r", e)
            raise HTTPException(502, f"could not prepare the call: {e}")

    @app.post("/api/plan")
    async def api_plan(body: PlanRequest):
        if not body.task.strip():
            raise HTTPException(400, "the task is empty")
        plan, usage = await plan_for(body.task.strip(), parent_context(body.parent_id), pick_call_lang(body.call_lang))
        meter = CostMeter()
        meter.chat("planner", settings.planner_model, usage)
        return {"plan": plan, "cost_usd": round(meter.total, 5), "usage": usage}

    @app.post("/api/calls")
    async def api_create_call(body: NewCall):
        if settings.missing():
            raise HTTPException(400, f"configuration incomplete: {', '.join(settings.missing())}")
        if any(s.active for s in sessions.values()):
            raise HTTPException(409, "another call is in progress")
        task = body.task.strip()
        call_lang = pick_call_lang(body.call_lang)
        context = parent_context(body.parent_id)
        usage: dict = {}
        if body.plan:
            plan, usage = planner.normalize(body.plan), body.plan_usage or {}
        else:
            plan, usage = await plan_for(task, context, call_lang)
        call_id = store.create_call(body.number.strip(), task, context, body.parent_id, call_lang, owner_lang_of(settings))
        session = CallSession(settings, store, call_id, plan=plan, plan_usage=usage)
        sessions[call_id] = session
        try:
            await session.start()
        except Exception as e:
            log.exception("could not place call")
            await session.fail(str(e))
            raise HTTPException(502, f"could not place the call: {e}")
        return {"id": call_id}

    @app.get("/api/calls")
    async def api_calls():
        calls = store.list_calls()
        for c in calls:
            c["active"] = c["id"] in sessions and sessions[c["id"]].active
        return calls

    @app.get("/api/calls/{call_id}")
    async def api_call(call_id: str):
        call = store.get_call(call_id)
        if not call:
            raise HTTPException(404)
        rec_dir = settings.recordings_dir / call_id
        call["recordings"] = sorted(p.name for p in rec_dir.glob("*.mp3")) if rec_dir.exists() else []
        call["events"] = store.events(call_id)
        call["active"] = call_id in sessions and sessions[call_id].active
        return call

    @app.post("/api/calls/{call_id}/hangup")
    async def api_hangup(call_id: str):
        session = sessions.get(call_id)
        if not session:
            raise HTTPException(404, "call is not active")
        await session.hangup("owner")
        return {"ok": True}

    @app.get("/recordings/{call_id}/{name}")
    async def recording(call_id: str, name: str):
        path = (settings.recordings_dir / call_id / name).resolve()
        if not path.is_relative_to(settings.recordings_dir.resolve()) or not path.exists():
            raise HTTPException(404)
        return FileResponse(path, media_type="audio/mpeg")

    @app.websocket("/ws/calls/{call_id}")
    async def owner_ws(ws: WebSocket, call_id: str):
        await ws.accept()
        session = sessions.get(call_id)
        if session is None:
            # Finished call: replay the stored log so the page renders the same way.
            for ev in store.events(call_id):
                await ws.send_text(json.dumps({"kind": "event", **ev}, ensure_ascii=False))
            await ws.send_text(json.dumps({"kind": "state", "active": False, "status": (store.get_call(call_id) or {}).get("status")}))
            await ws.close()
            return
        await session.attach_owner(ws)

    # ---- public (through ngrok) ----

    @app.post("/twilio/status")
    async def twilio_status(request: Request, call_id: str, token: str):
        session = sessions.get(call_id)
        if session is None or token != session.token:
            return Response(status_code=403)
        form = dict(await request.form())
        await session.on_twilio_status(form)
        return Response(status_code=204)

    @app.websocket("/twilio/stream")
    async def twilio_stream(ws: WebSocket):
        await ws.accept()
        # The first frames are "connected" and "start"; start carries our custom parameters.
        session = None
        start = None
        for _ in range(3):
            msg = json.loads(await ws.receive_text())
            if msg.get("event") == "start":
                start = msg["start"]
                params = start.get("customParameters", {})
                cand = sessions.get(params.get("call_id", ""))
                if cand is not None and params.get("token") == cand.token:
                    session = cand
                break
        if session is None or start is None:
            await ws.close(code=1008)
            return
        await session.attach_twilio(ws, start)

    @app.middleware("http")
    async def no_cache_ui(request: Request, call_next):
        # Local app: after an upgrade the browser must pick up new JS/CSS without a hard refresh.
        response = await call_next(request)
        if request.url.path == "/" or request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    app.add_middleware(PublicOnlyTwilio)

    @app.exception_handler(HTTPException)
    async def http_error(_req, exc: HTTPException):
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code)

    return app


def serve(settings: Settings, browser: bool = True) -> None:
    """Local server only; the ngrok tunnel is opened per call (session.start) and closed after it."""
    app = create_app(settings)
    url = f"http://127.0.0.1:{settings.port}/"
    if browser:
        import threading

        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    log.info("UI: %s", url)
    uvicorn.run(app, host="127.0.0.1", port=settings.port, log_level="info", ws_ping_interval=20)
