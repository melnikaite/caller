"""Planner: turns the owner's loose task into an explicit call plan before dialing (see prompts.PLANNER_SYSTEM)."""

from __future__ import annotations

import json
import re

from . import llm
from .config import Settings
from .prompts import call_lang_of, now_text, owner_lang_of, planner_system


class PlanError(RuntimeError):
    pass


def _strs(v) -> list[str]:
    if isinstance(v, str):
        v = [v]
    return [str(x).strip() for x in (v or []) if str(x).strip()] if isinstance(v, list) else []


def normalize(raw: dict) -> dict:
    """Missing or malformed fields become safe defaults, so the prompt and UI can rely on the shape."""
    if not isinstance(raw, dict):
        raise PlanError("planner returned no JSON object")
    callee = raw.get("callee") if isinstance(raw.get("callee"), dict) else {}
    address = str(callee.get("address") or "formal").lower()
    steps = []
    for i, st in enumerate(raw.get("steps") or []):
        if isinstance(st, str):
            st = {"do": st}
        mine = (st.get("do_owner") or st.get("do_ru")) if isinstance(st, dict) else None  # do_ru: old plans
        if not isinstance(st, dict) or not str(st.get("do") or mine or "").strip():
            continue
        try:
            sid = int(st.get("id"))
        except (TypeError, ValueError):
            sid = i + 1
        do = str(st.get("do") or mine).strip()
        steps.append({"id": sid, "do": do, "do_owner": str(mine or do).strip()})
    return {
        "callee": {
            "who": str(callee.get("who") or "unknown"),
            "relation": str(callee.get("relation") or "unknown"),
            "address": "informal" if address in ("informal", "du") else "formal",
        },
        "goal": str(raw.get("goal") or ""),
        "steps": steps,
        "facts": _strs(raw.get("facts")),
        "relay_to_owner": _strs(raw.get("relay_to_owner")),
        "done_when": str(raw.get("done_when") or ""),
        "opening": str(raw.get("opening") or raw.get("opening_de") or ""),
        "wait_phrase": str(raw.get("wait_phrase") or "").strip(),
        "missing_owner": _strs(raw.get("missing_owner") or raw.get("missing_ru"))[:5],
        "summary_owner": str(raw.get("summary_owner") or raw.get("summary_ru") or ""),
    }


def parse(text: str) -> dict:
    try:
        return normalize(json.loads(re.sub(r"^```(?:json)?|```$", "", text.strip())))
    except json.JSONDecodeError as e:
        raise PlanError(f"planner returned invalid JSON: {e}: {text[:200]}") from e


async def make_plan(s: Settings, task: str, context: str = "", call_lang: str | None = None) -> tuple[dict, dict]:
    """(plan, usage)."""
    system = planner_system(call_lang_of(s, call_lang), owner_lang_of(s))
    user = f"Now: {now_text(tz=s.timezone)}\nOwner: {s.owner_name or 'the owner'}\n\nTask:\n{task}"
    if context:
        user += f"\n\nEarlier call with this number:\n{context}"
    text, usage = await llm._chat(s, system, user, json_mode=True, model=s.planner_model, reasoning_effort="medium", timeout=120)
    return parse(text), usage
