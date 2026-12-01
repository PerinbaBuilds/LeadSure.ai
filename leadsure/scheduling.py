"""Slot engine. Only offers times inside the client's real opening hours."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from . import db
from .config import ClientConfig

DAY_KEYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def parse_day(value: str) -> date:
    return datetime.strptime(value.strip(), "%Y-%m-%d").date()


def free_slots(cfg: ClientConfig, day: date, now: datetime | None = None) -> list[str]:
    """Free start times ("HH:MM") on a day. Empty if closed, past, or outside the booking window."""
    tz = ZoneInfo(cfg.timezone)
    now = now or datetime.now(tz)
    if day < now.date() or day > now.date() + timedelta(days=cfg.booking_window_days):
        return []
    hours = cfg.hours.get(DAY_KEYS[day.weekday()])
    if not hours:
        return []
    open_t = datetime.combine(day, datetime.strptime(hours[0], "%H:%M").time(), tz)
    close_t = datetime.combine(day, datetime.strptime(hours[1], "%H:%M").time(), tz)
    taken = db.booked_starts(cfg.client_id, day.isoformat())
    slots, t = [], open_t
    step = timedelta(minutes=cfg.slot_minutes)
    while t + step <= close_t:
        iso = t.isoformat(timespec="minutes")
        if t > now + timedelta(minutes=30) and iso not in taken:
            slots.append(t.strftime("%H:%M"))
        t += step
    return slots


def slot_iso(cfg: ClientConfig, day: date, hhmm: str) -> str:
    tz = ZoneInfo(cfg.timezone)
    t = datetime.strptime(hhmm.strip(), "%H:%M").time()
    return datetime.combine(day, t, tz).isoformat(timespec="minutes")


def spoken_time(hhmm: str) -> str:
    """'16:30' -> '4:30 PM' — how a receptionist would say it."""
    return datetime.strptime(hhmm, "%H:%M").strftime("%-I:%M %p").replace(":00", "")
