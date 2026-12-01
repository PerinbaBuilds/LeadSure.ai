"""Daily WhatsApp report for the business owner. Schedule it with cron, e.g. 21:00 IST:
    30 15 * * *  cd /app && python -m scripts.daily_report
"""

from __future__ import annotations

import asyncio
import os
from collections import Counter
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from leadsure import db, whatsapp
from leadsure.config import load_config


def build_report(client_id: str, tz: str, day: datetime | None = None) -> dict:
    tzinfo = ZoneInfo(tz)
    day = day or datetime.now(tzinfo)
    start = day.replace(hour=0, minute=0, second=0, microsecond=0)
    start_utc, end_utc = start.astimezone(ZoneInfo("UTC")), (start + timedelta(days=1)).astimezone(ZoneInfo("UTC"))
    with db.connect() as c:
        calls = [dict(r) for r in c.execute(
            "SELECT * FROM calls WHERE client_id=? AND started_at>=? AND started_at<?",
            (client_id, start_utc.isoformat(), end_utc.isoformat()),
        )]
        bookings = c.execute(
            "SELECT COUNT(*) n FROM bookings WHERE client_id=? AND created_at>=? AND created_at<?",
            (client_id, start_utc.isoformat(), end_utc.isoformat()),
        ).fetchone()["n"]
        callbacks = c.execute(
            "SELECT COUNT(*) n FROM callbacks WHERE client_id=? AND status='open'", (client_id,)
        ).fetchone()["n"]
    scores = Counter(c.get("score") for c in calls)
    intents = Counter(c.get("intent") for c in calls if c.get("intent"))
    qa = [c["qa_score"] for c in calls if c.get("qa_score")]
    after_hours = sum(
        1 for c in calls
        if not 10 <= datetime.fromisoformat(c["started_at"]).astimezone(tzinfo).hour < 19
    )
    return {
        "date": f"{day:%d %b}",
        "calls": len(calls),
        "after_hours": after_hours,
        "bookings": bookings,
        "hot": scores.get("hot", 0),
        "warm": scores.get("warm", 0),
        "open_callbacks": callbacks,
        "top_intent": intents.most_common(1)[0][0] if intents else "—",
        "avg_qa": round(sum(qa) / len(qa), 1) if qa else None,
    }


def format_report(r: dict) -> str:
    return (
        f"{r['calls']} calls answered ({r['after_hours']} after hours), "
        f"{r['bookings']} bookings, {r['hot']} hot and {r['warm']} warm leads, "
        f"{r['open_callbacks']} callbacks waiting. Top reason: {r['top_intent']}."
    )


async def main() -> None:
    load_dotenv()
    db.init_db()
    cfg = load_config()
    report = build_report(cfg.client_id, cfg.timezone)
    print(report)
    if cfg.owner_whatsapp:
        await whatsapp.send_template(
            cfg.owner_whatsapp,
            os.getenv("WA_TEMPLATE_DAILY", "daily_report"),
            [report["date"], format_report(report)],
        )


if __name__ == "__main__":
    asyncio.run(main())
