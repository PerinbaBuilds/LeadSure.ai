"""Retries queued WhatsApp messages every 60 seconds (max 5 attempts each)."""

from __future__ import annotations

import asyncio
import logging

from dotenv import load_dotenv

from leadsure import db, whatsapp

logging.basicConfig(level=logging.INFO)


async def main() -> None:
    load_dotenv()
    db.init_db()
    while True:
        sent = await whatsapp.flush_outbox()
        if sent:
            logging.info("outbox: sent %d", sent)
        await asyncio.sleep(60)


if __name__ == "__main__":
    asyncio.run(main())
