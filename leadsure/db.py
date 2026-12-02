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
CREATE TABLE IF NOT EXISTS followups (
    id TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    lead_id TEXT NOT NULL,
    phone TEXT NOT NULL,
    purpose TEXT NOT NULL,
    due_at TEXT NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    last_result TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_followups_due ON followups (status, due_at);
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


LEAD_COLUMNS = {
    "source": "TEXT",
    "consent": "INTEGER NOT NULL DEFAULT 0",
    "do_not_call": "INTEGER NOT NULL DEFAULT 0",
}


def init_db() -> None:
    with connect() as c:
        c.executescript(SCHEMA)
        existing = {r["name"] for r in c.execute("PRAGMA table_info(leads)")}
        for col, ddl in LEAD_COLUMNS.items():
            if col not in existing:
                c.execute(f"ALTER TABLE leads ADD COLUMN {col} {ddl}")


def upsert_lead(client_id: str, phone: str, **fields) -> str:
    """Create or update the caller's lead. One lead per phone number per client."""
    fields = {k: v for k, v in fields.items() if v is not None and v != ""}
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
        cols = {"id": lead_id, "client_id": client_id, "phone": phone, **fields,
                "created_at": now_iso(), "updated_at": now_iso()}
        c.execute(
            f"INSERT INTO leads ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
            tuple(cols.values()),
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


def pending_outbox(kind: str, limit: int = 50) -> list[dict]:
    with connect() as c:
        rows = c.execute(
            "SELECT * FROM outbox WHERE kind=? AND status='pending' AND attempts < 5 ORDER BY created_at LIMIT ?",
            (kind, limit),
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


# --- follow-ups (outbound) -------------------------------------------------

def schedule_followup(client_id: str, lead_id: str, phone: str, purpose: str, due_at: str, attempt: int = 0) -> str:
    """One open follow-up per lead: a new schedule replaces any pending one."""
    fid = uuid.uuid4().hex[:12]
    with connect() as c:
        c.execute(
            "UPDATE followups SET status='superseded' WHERE lead_id=? AND status IN ('pending','dialing')",
            (lead_id,),
        )
        c.execute(
            "INSERT INTO followups (id, client_id, lead_id, phone, purpose, due_at, attempt, created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (fid, client_id, lead_id, phone, purpose, due_at, attempt, now_iso()),
        )
    return fid


def claim_due_followups(now_utc: str, limit: int = 5) -> list[dict]:
    """Atomically move due follow-ups to 'dialing' so two workers never dial the same lead."""
    with connect() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM followups WHERE status='pending' AND due_at<=? ORDER BY due_at LIMIT ?",
            (now_utc, limit),
        )]
        claimed = []
        for r in rows:
            cur = c.execute(
                "UPDATE followups SET status='dialing' WHERE id=? AND status='pending'", (r["id"],)
            )
            if cur.rowcount:
                claimed.append(r)
        return claimed


def get_followup(fid: str) -> dict | None:
    with connect() as c:
        row = c.execute("SELECT * FROM followups WHERE id=?", (fid,)).fetchone()
        return dict(row) if row else None


def close_followup(fid: str, result: str) -> None:
    with connect() as c:
        c.execute("UPDATE followups SET status='done', last_result=? WHERE id=?", (result, fid))


def get_lead_by_id(lead_id: str) -> dict | None:
    with connect() as c:
        row = c.execute("SELECT * FROM leads WHERE id=?", (lead_id,)).fetchone()
        return dict(row) if row else None


def has_booking(lead_id: str) -> bool:
    with connect() as c:
        return c.execute(
            "SELECT 1 FROM bookings WHERE lead_id=? AND status='confirmed' LIMIT 1", (lead_id,)
        ).fetchone() is not None


def get_booking(booking_id: str) -> dict | None:
    """Booking joined with the lead's name and phone."""
    with connect() as c:
        row = c.execute(
            "SELECT b.*, l.name AS name, l.phone AS phone FROM bookings b"
            " LEFT JOIN leads l ON l.id = b.lead_id WHERE b.id=?",
            (booking_id,),
        ).fetchone()
        return dict(row) if row else None
