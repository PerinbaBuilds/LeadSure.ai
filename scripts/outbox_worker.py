"""Retries queued WhatsApp messages and calendar events every 60 seconds (max 5 attempts each)."""

from __future__ import annotations

import asyncio
import logging

from dotenv import load_dotenv

from leadsure import db, gcal, whatsapp

logging.basicConfig(level=logging.INFO)


async def main() -> None:
    load_dotenv()
    db.init_db()
    while True:
        sent = await whatsapp.flush_outbox() + await gcal.flush_outbox()
        if sent:
            logging.info("outbox: sent %d", sent)
        await asyncio.sleep(60)


if __name__ == "__main__":
    asyncio.run(main())
