"""SQLite persistence. The `events` table is the source of truth for a call.

`calls` holds the request (number, task, context) and a few columns that are caches derived from events
at the end of the call (status, duration, summary, cost) so the history list does not replay every log.
Streaming deltas are broadcast live but never stored; only final utterances are events.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
    id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    number TEXT NOT NULL,
    task TEXT NOT NULL,
    context TEXT NOT NULL DEFAULT '',
    parent_id TEXT,
    twilio_sid TEXT,
    status TEXT NOT NULL DEFAULT 'created',
    started_at REAL,
    ended_at REAL,
    consent INTEGER,
    summary TEXT,
    call_lang TEXT,
    owner_lang TEXT,
    cost_usd REAL,
    cost_json TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    call_id TEXT NOT NULL REFERENCES calls(id),
    ts REAL NOT NULL,
    type TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_call ON events(call_id, id);
"""


class Store:
    def __init__(self, path: Path | str):
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        self._migrate()
        self._lock = threading.Lock()

    def _migrate(self) -> None:
        """Databases from before configurable languages: summary_ru → summary, plus the two language columns."""
        cols = {r["name"] for r in self._db.execute("PRAGMA table_info(calls)")}
        if "summary_ru" in cols and "summary" not in cols:
            self._db.execute("ALTER TABLE calls RENAME COLUMN summary_ru TO summary")
        for col in ("call_lang", "owner_lang"):
            if col not in cols:
                self._db.execute(f"ALTER TABLE calls ADD COLUMN {col} TEXT")

    def create_call(
        self, number: str, task: str, context: str = "", parent_id: str | None = None, call_lang: str = "de", owner_lang: str = "ru"
    ) -> str:
        call_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        with self._lock:
            self._db.execute(
                "INSERT INTO calls (id, created_at, number, task, context, parent_id, call_lang, owner_lang) VALUES (?,?,?,?,?,?,?,?)",
                (call_id, time.time(), number, task, context, parent_id, call_lang, owner_lang),
            )
        return call_id

    def update_call(self, call_id: str, **cols: Any) -> None:
        if not cols:
            return
        keys = ", ".join(f"{k} = ?" for k in cols)
        with self._lock:
            self._db.execute(f"UPDATE calls SET {keys} WHERE id = ?", (*cols.values(), call_id))

    def get_call(self, call_id: str) -> dict | None:
        row = self._db.execute("SELECT * FROM calls WHERE id = ?", (call_id,)).fetchone()
        return _call(row) if row else None

    def list_calls(self, limit: int = 200) -> list[dict]:
        rows = self._db.execute("SELECT * FROM calls ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [_call(r) for r in rows]

    def append_event(self, call_id: str, type_: str, data: dict, ts: float | None = None) -> dict:
        ts = time.time() if ts is None else ts
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO events (call_id, ts, type, data) VALUES (?,?,?,?)",
                (call_id, ts, type_, json.dumps(data, ensure_ascii=False)),
            )
        return {"id": cur.lastrowid, "call_id": call_id, "ts": ts, "type": type_, "data": data}

    def events(self, call_id: str, after_id: int = 0) -> list[dict]:
        rows = self._db.execute(
            "SELECT * FROM events WHERE call_id = ? AND id > ? ORDER BY id", (call_id, after_id)
        ).fetchall()
        return [
            {"id": r["id"], "call_id": r["call_id"], "ts": r["ts"], "type": r["type"], "data": json.loads(r["data"])}
            for r in rows
        ]


def _call(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["cost"] = json.loads(d.pop("cost_json") or "null")
    d["call_lang"] = d.get("call_lang") or "de"  # calls from before configurable languages
    d["owner_lang"] = d.get("owner_lang") or "ru"
    if d["consent"] is not None:
        d["consent"] = bool(d["consent"])
    return d
