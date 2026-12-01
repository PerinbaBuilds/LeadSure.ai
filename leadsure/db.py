"""Single source of truth. Every action is written here first, then synced out.

SQLite for v0 (swap the connection for Postgres later; the SQL is portable).
Writes are idempotent so a retried tool call never creates duplicates.
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

DB_PATH = Path(os.getenv("LEADSURE_DB", Path(__file__).resolve().parent.parent / "leadsure.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS leads (
    id TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    phone TEXT NOT NULL,
    name TEXT,
    need TEXT,
    urgency TEXT,
    score TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (client_id, phone)
);
CREATE TABLE IF NOT EXISTS bookings (
    id TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    lead_id TEXT NOT NULL,
    service TEXT NOT NULL,
    starts_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'confirmed',
    created_at TEXT NOT NULL,
    UNIQUE (client_id, starts_at)
);
CREATE TABLE IF NOT EXISTS calls (
    id TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    phone TEXT,
    direction TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    transcript TEXT,
    summary TEXT,
    intent TEXT,
    score TEXT,
    qa_score INTEGER,
    qa_flags TEXT,
    outcome TEXT
);
CREATE TABLE IF NOT EXISTS outbox (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS callbacks (
    id TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    phone TEXT,
    reason TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def connect():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    with connect() as c:
        c.executescript(SCHEMA)


def upsert_lead(client_id: str, phone: str, **fields) -> str:
    """Create or update the caller's lead. One lead per phone number per client."""
    fields = {k: v for k, v in fields.items() if v}
    with connect() as c:
        row = c.execute(
            "SELECT id FROM leads WHERE client_id=? AND phone=?", (client_id, phone)
        ).fetchone()
        if row:
            if fields:
                sets = ", ".join(f"{k}=?" for k in fields)
                c.execute(
                    f"UPDATE leads SET {sets}, updated_at=? WHERE id=?",
                    (*fields.values(), now_iso(), row["id"]),
                )
            return row["id"]
        lead_id = uuid.uuid4().hex[:12]
        c.execute(
            "INSERT INTO leads (id, client_id, phone, name, need, urgency, score, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (
                lead_id, client_id, phone, fields.get("name"), fields.get("need"),
                fields.get("urgency"), fields.get("score"), now_iso(), now_iso(),
            ),
        )
        return lead_id


def get_lead(client_id: str, phone: str) -> dict | None:
    with connect() as c:
        row = c.execute(
            "SELECT * FROM leads WHERE client_id=? AND phone=?", (client_id, phone)
        ).fetchone()
        return dict(row) if row else None


def booked_starts(client_id: str, day_prefix: str) -> set[str]:
    with connect() as c:
        rows = c.execute(
            "SELECT starts_at FROM bookings WHERE client_id=? AND starts_at LIKE ? AND status='confirmed'",
            (client_id, f"{day_prefix}%"),
        ).fetchall()
        return {r["starts_at"] for r in rows}


def create_booking(client_id: str, lead_id: str, service: str, starts_at: str) -> tuple[str, bool]:
    """Returns (booking_id, created). Same lead + same slot again = same booking (idempotent).
    Slot taken by someone else raises ValueError."""
    with connect() as c:
        row = c.execute(
            "SELECT id, lead_id FROM bookings WHERE client_id=? AND starts_at=? AND status='confirmed'",
            (client_id, starts_at),
        ).fetchone()
        if row:
            if row["lead_id"] == lead_id:
                return row["id"], False
            raise ValueError("slot_taken")
        booking_id = "B" + uuid.uuid4().hex[:6].upper()
        c.execute(
            "INSERT INTO bookings (id, client_id, lead_id, service, starts_at, created_at) VALUES (?,?,?,?,?,?)",
            (booking_id, client_id, lead_id, service, starts_at, now_iso()),
        )
        return booking_id, True


def start_call(client_id: str, phone: str | None, direction: str = "inbound") -> str:
    call_id = uuid.uuid4().hex[:12]
    with connect() as c:
        c.execute(
            "INSERT INTO calls (id, client_id, phone, direction, started_at) VALUES (?,?,?,?,?)",
            (call_id, client_id, phone, direction, now_iso()),
        )
    return call_id


def finish_call(call_id: str, **fields) -> None:
    fields["ended_at"] = now_iso()
    for k in ("transcript", "qa_flags"):
        if k in fields and not isinstance(fields[k], str):
            fields[k] = json.dumps(fields[k], ensure_ascii=False)
    sets = ", ".join(f"{k}=?" for k in fields)
    with connect() as c:
        c.execute(f"UPDATE calls SET {sets} WHERE id=?", (*fields.values(), call_id))


def enqueue(kind: str, payload: dict) -> str:
    item_id = uuid.uuid4().hex[:12]
    with connect() as c:
        c.execute(
            "INSERT INTO outbox (id, kind, payload, created_at) VALUES (?,?,?,?)",
            (item_id, kind, json.dumps(payload, ensure_ascii=False), now_iso()),
        )
    return item_id


def pending_outbox(limit: int = 50) -> list[dict]:
    with connect() as c:
        rows = c.execute(
            "SELECT * FROM outbox WHERE status='pending' AND attempts < 5 ORDER BY created_at LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def mark_outbox(item_id: str, ok: bool, error: str | None = None) -> None:
    with connect() as c:
        if ok:
            c.execute("UPDATE outbox SET status='sent' WHERE id=?", (item_id,))
        else:
            c.execute(
                "UPDATE outbox SET attempts=attempts+1, last_error=? WHERE id=?", (error, item_id)
            )


def create_callback(client_id: str, phone: str | None, reason: str) -> str:
    cb_id = uuid.uuid4().hex[:12]
    with connect() as c:
        c.execute(
            "INSERT INTO callbacks (id, client_id, phone, reason, created_at) VALUES (?,?,?,?,?)",
            (cb_id, client_id, phone, reason, now_iso()),
        )
    return cb_id
