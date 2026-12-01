"""Follow-up engine: who to call, when, and when to stop.

Rules
- New web/ad lead with consent -> call now (or at the next calling-window opening).
- No answer / busy / voicemail -> retry after 15 min, then 2 h, then next day 11:00.
- Caller asks to be called later -> that exact time (moved into the calling window).
- Booked, not interested, wrong number, or do-not-call -> stop for good.
- Never call outside the client's outbound hours/days, and never more than max attempts.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from . import db
from .config import ClientConfig

DAY_KEYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
RETRY_RESULTS = {"no_answer", "busy", "voicemail", "failed"}
STOP_RESULTS = {"booked", "not_interested", "wrong_number", "do_not_call", "completed"}
RETRY_DELAYS = [timedelta(minutes=15), timedelta(hours=2), None]  # None = next day 11:00


def _window(cfg: ClientConfig) -> tuple[time, time]:
    o, c = cfg.outbound_hours
    return datetime.strptime(o, "%H:%M").time(), datetime.strptime(c, "%H:%M").time()


def in_window(cfg: ClientConfig, when: datetime) -> bool:
    local = when.astimezone(ZoneInfo(cfg.timezone))
    open_t, close_t = _window(cfg)
    return DAY_KEYS[local.weekday()] in cfg.outbound_days and open_t <= local.time() < close_t


def next_window_time(cfg: ClientConfig, when: datetime) -> datetime:
    """`when` if it's inside the calling window, else the next window opening."""
    tz = ZoneInfo(cfg.timezone)
    local = when.astimezone(tz)
    if in_window(cfg, local):
        return local
    open_t, _ = _window(cfg)
    day = local.date()
    if local.time() >= open_t:
        day += timedelta(days=1)
    for _ in range(8):
        if DAY_KEYS[day.weekday()] in cfg.outbound_days:
            return datetime.combine(day, open_t, tz)
        day += timedelta(days=1)
    raise ValueError("no outbound days configured")


def _utc(dt: datetime) -> str:
    return dt.astimezone(ZoneInfo("UTC")).isoformat(timespec="seconds")


def schedule_new_lead(cfg: ClientConfig, lead_id: str, phone: str, purpose: str,
                      now: datetime | None = None) -> str:
    now = now or datetime.now(ZoneInfo(cfg.timezone))
    return db.schedule_followup(cfg.client_id, lead_id, phone, purpose, _utc(next_window_time(cfg, now)))


def schedule_at(cfg: ClientConfig, lead_id: str, phone: str, purpose: str, when: datetime,
                attempt: int = 0) -> str:
    return db.schedule_followup(cfg.client_id, lead_id, phone, purpose,
                                _utc(next_window_time(cfg, when)), attempt)


def record_result(cfg: ClientConfig, followup_id: str, result: str,
                  now: datetime | None = None) -> str | None:
    """Close this attempt and schedule the next one if the rules allow. Returns the new id or None."""
    f = db.get_followup(followup_id)
    if not f or f["status"] == "superseded":
        return None
    db.close_followup(followup_id, result)
    if result in STOP_RESULTS:
        return None
    lead = db.get_lead_by_id(f["lead_id"])
    if not lead or lead.get("do_not_call") or db.has_booking(f["lead_id"]):
        return None
    if result not in RETRY_RESULTS:
        return None
    attempt = f["attempt"] + 1
    if attempt >= cfg.max_followup_attempts:
        return None
    tz = ZoneInfo(cfg.timezone)
    now = now or datetime.now(tz)
    delay = RETRY_DELAYS[min(attempt - 1, len(RETRY_DELAYS) - 1)]
    if delay is None:
        when = datetime.combine(now.astimezone(tz).date() + timedelta(days=1), time(11, 0), tz)
    else:
        when = now + delay
    return schedule_at(cfg, f["lead_id"], f["phone"], f["purpose"], when, attempt)
