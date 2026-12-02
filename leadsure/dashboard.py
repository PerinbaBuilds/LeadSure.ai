"""Owner dashboard API: what the AI receptionist did, and what it was worth.

All endpoints need `Authorization: Bearer <DASHBOARD_TOKEN>`.
"""

from __future__ import annotations

import hmac
import json
import os
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import FileResponse

from . import db
from .config import ClientConfig, load_config
from .scheduling import DAY_KEYS

router = APIRouter()
PAGE = Path(__file__).resolve().parent.parent / "dashboard" / "index.html"


def require_token(authorization: str = Header(default="")) -> None:
    expected = os.getenv("DASHBOARD_TOKEN", "")
    given = authorization.removeprefix("Bearer ").strip()
    if not expected or not hmac.compare_digest(given, expected):
        raise HTTPException(status_code=401, detail="bad token")


def _cfg() -> ClientConfig:
    return load_config()


def _window(cfg: ClientConfig, days: int) -> tuple[datetime, str]:
    tz = ZoneInfo(cfg.timezone)
    start_local = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days - 1)
    return start_local, start_local.astimezone(timezone.utc).isoformat()


def _local(cfg: ClientConfig, iso: str | None) -> datetime | None:
    return datetime.fromisoformat(iso).astimezone(ZoneInfo(cfg.timezone)) if iso else None


def is_after_hours(cfg: ClientConfig, when_local: datetime) -> bool:
    hours = cfg.hours.get(DAY_KEYS[when_local.weekday()])
    if not hours:
        return True
    t = when_local.strftime("%H:%M")
    return not hours[0] <= t < hours[1]


def _transcript_lines(raw: str | None) -> list[dict]:
    if not raw:
        return []
    try:
        history = json.loads(raw)
    except ValueError:
        return []
    lines = []
    for item in history.get("items", []):
        if item.get("type") != "message" or item.get("role") not in ("user", "assistant"):
            continue
        text = " ".join(c for c in item.get("content", []) if isinstance(c, str)).strip()
        if text:
            lines.append({"who": "Caller" if item["role"] == "user" else "Agent", "text": text})
    return lines


@router.get("/dashboard", include_in_schema=False)
def page() -> FileResponse:
    return FileResponse(PAGE)


@router.get("/api/summary", dependencies=[Depends(require_token)])
def summary(days: int = Query(7, ge=1, le=90)) -> dict:
    cfg = _cfg()
    start_local, start_utc = _window(cfg, days)
    with db.connect() as c:
        calls = [dict(r) for r in c.execute(
            "SELECT started_at, direction, score, qa_score, outcome FROM calls WHERE client_id=? AND started_at>=?",
            (cfg.client_id, start_utc),
        )]
        bookings = [dict(r) for r in c.execute(
            "SELECT created_at FROM bookings WHERE client_id=? AND created_at>=? AND status='confirmed'",
            (cfg.client_id, start_utc),
        )]
        open_callbacks = c.execute(
            "SELECT COUNT(*) n FROM callbacks WHERE client_id=? AND status='open'", (cfg.client_id,)
        ).fetchone()["n"]

    per_day = {(start_local + timedelta(days=i)).date().isoformat(): {"calls": 0, "bookings": 0} for i in range(days)}
    after_hours = 0
    for call in calls:
        t = _local(cfg, call["started_at"])
        per_day.setdefault(t.date().isoformat(), {"calls": 0, "bookings": 0})["calls"] += 1
        after_hours += is_after_hours(cfg, t)
    for b in bookings:
        per_day.setdefault(_local(cfg, b["created_at"]).date().isoformat(), {"calls": 0, "bookings": 0})["bookings"] += 1

    qa = [c["qa_score"] for c in calls if c["qa_score"]]
    scores = defaultdict(int)
    for c in calls:
        if c["score"]:
            scores[c["score"]] += 1
    return {
        "business": cfg.business_name,
        "agent": cfg.agent_name,
        "days": days,
        "calls": len(calls),
        "inbound": sum(1 for c in calls if c["direction"] == "inbound"),
        "outbound": sum(1 for c in calls if c["direction"] == "outbound"),
        "after_hours": after_hours,
        "bookings": len(bookings),
        "hot": scores["hot"],
        "warm": scores["warm"],
        "transferred": sum(1 for c in calls if c["outcome"] == "transferred"),
        "open_callbacks": open_callbacks,
        "avg_qa": round(sum(qa) / len(qa), 1) if qa else None,
        "revenue_estimate": len(bookings) * cfg.avg_booking_value,
        "avg_booking_value": cfg.avg_booking_value,
        "series": [{"date": d, **v} for d, v in sorted(per_day.items())],
    }


@router.get("/api/calls", dependencies=[Depends(require_token)])
def calls(limit: int = Query(50, ge=1, le=200), flagged: bool = False) -> list[dict]:
    cfg = _cfg()
    sql = "SELECT * FROM calls WHERE client_id=?"
    if flagged:
        sql += " AND (qa_score < 7 OR (qa_flags IS NOT NULL AND qa_flags NOT IN ('[]', '')))"
    sql += " ORDER BY started_at DESC LIMIT ?"
    with db.connect() as c:
        rows = [dict(r) for r in c.execute(sql, (cfg.client_id, limit))]
        names = {r["phone"]: r["name"] for r in c.execute(
            "SELECT phone, name FROM leads WHERE client_id=?", (cfg.client_id,))}
    out = []
    for r in rows:
        start, end = _local(cfg, r["started_at"]), _local(cfg, r["ended_at"])
        out.append({
            "id": r["id"],
            "when": start.isoformat(),
            "duration_sec": int((end - start).total_seconds()) if end else None,
            "phone": r["phone"],
            "name": names.get(r["phone"]),
            "direction": r["direction"],
            "after_hours": is_after_hours(cfg, start),
            "intent": r["intent"],
            "score": r["score"],
            "outcome": r["outcome"],
            "qa_score": r["qa_score"],
            "qa_flags": json.loads(r["qa_flags"]) if r["qa_flags"] else [],
            "summary": r["summary"],
            "transcript": _transcript_lines(r["transcript"]),
        })
    return out


@router.get("/api/leads", dependencies=[Depends(require_token)])
def leads(limit: int = Query(100, ge=1, le=500)) -> list[dict]:
    cfg = _cfg()
    with db.connect() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT l.*, EXISTS(SELECT 1 FROM bookings b WHERE b.lead_id=l.id AND b.status='confirmed') AS booked"
            " FROM leads l WHERE client_id=? ORDER BY"
            " CASE score WHEN 'hot' THEN 0 WHEN 'warm' THEN 1 ELSE 2 END, updated_at DESC LIMIT ?",
            (cfg.client_id, limit),
        )]
    return [{
        "id": r["id"], "name": r["name"], "phone": r["phone"], "need": r["need"], "score": r["score"],
        "source": r["source"], "booked": bool(r["booked"]), "do_not_call": bool(r["do_not_call"]),
        "updated": _local(cfg, r["updated_at"]).isoformat(),
    } for r in rows]


@router.get("/api/bookings", dependencies=[Depends(require_token)])
def upcoming_bookings() -> list[dict]:
    cfg = _cfg()
    now = datetime.now(ZoneInfo(cfg.timezone))
    with db.connect() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT b.*, l.name, l.phone FROM bookings b LEFT JOIN leads l ON l.id=b.lead_id"
            " WHERE b.client_id=? AND b.status='confirmed' ORDER BY b.starts_at",
            (cfg.client_id,),
        )]
    return [{"id": r["id"], "service": r["service"], "starts_at": r["starts_at"], "name": r["name"], "phone": r["phone"]}
            for r in rows if datetime.fromisoformat(r["starts_at"]) >= now][:50]


@router.get("/api/callbacks", dependencies=[Depends(require_token)])
def open_callbacks() -> list[dict]:
    cfg = _cfg()
    with db.connect() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM callbacks WHERE client_id=? AND status='open' ORDER BY created_at",
            (cfg.client_id,),
        )]
    return [{"id": r["id"], "phone": r["phone"], "reason": r["reason"],
             "created": _local(cfg, r["created_at"]).isoformat()} for r in rows]


@router.post("/api/callbacks/{callback_id}/done", dependencies=[Depends(require_token)])
def close_callback(callback_id: str) -> dict:
    with db.connect() as c:
        cur = c.execute("UPDATE callbacks SET status='done' WHERE id=? AND status='open'", (callback_id,))
    if not cur.rowcount:
        raise HTTPException(status_code=404, detail="not found")
    return {"ok": True}
