"""Places due follow-up calls. Run alongside the agent worker:
    python -m scripts.dialer_worker
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from dotenv import load_dotenv
from livekit import api

from leadsure import db, followups, outbound
from leadsure.config import load_config

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("leadsure.dialer")
POLL_SECONDS = 15
MAX_PER_TICK = 3  # keep concurrent outbound calls low at first


async def tick(lkapi: api.LiveKitAPI) -> int:
    cfg = load_config()
    now = datetime.now(timezone.utc)
    if not followups.in_window(cfg, now):
        return 0
    placed = 0
    for f in db.claim_due_followups(now.isoformat(timespec="seconds"), MAX_PER_TICK):
        lead = db.get_lead_by_id(f["lead_id"])
        if not lead or lead.get("do_not_call") or not lead.get("consent") or db.has_booking(f["lead_id"]):
            db.close_followup(f["id"], "skipped")
            continue
        try:
            room = await outbound.dial(f, lead, lkapi)
            log.info("dialing %s (attempt %d) in %s", f["phone"], f["attempt"] + 1, room)
            placed += 1
        except Exception as e:  # noqa: BLE001
            log.warning("dispatch failed for %s: %s", f["phone"], e)
            followups.record_result(cfg, f["id"], "failed")
    return placed


async def main() -> None:
    load_dotenv()
    db.init_db()
    lkapi = api.LiveKitAPI()
    try:
        while True:
            await tick(lkapi)
            await asyncio.sleep(POLL_SECONDS)
    finally:
        await lkapi.aclose()


if __name__ == "__main__":
    asyncio.run(main())
