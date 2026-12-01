"""Place an outbound call: create a room and dispatch the agent with the call details.

The agent (agent.py) reads the dispatch metadata, dials the number through the
LiveKit outbound SIP trunk, runs answering-machine detection, then talks.
"""

from __future__ import annotations

import json
import uuid

from livekit import api

AGENT_NAME = "leadsure-receptionist"


async def dial(followup: dict, lead: dict | None, lkapi: api.LiveKitAPI | None = None) -> str:
    """Dispatch the agent to call `followup['phone']`. Returns the room name."""
    room = f"out-{followup['id']}-{uuid.uuid4().hex[:4]}"
    metadata = {
        "direction": "outbound",
        "phone": followup["phone"],
        "followup_id": followup["id"],
        "lead_id": followup["lead_id"],
        "purpose": followup["purpose"],
        "attempt": followup["attempt"],
        "lead_name": (lead or {}).get("name"),
        "lead_need": (lead or {}).get("need"),
        "lead_source": (lead or {}).get("source"),
    }
    own = lkapi is None
    lkapi = lkapi or api.LiveKitAPI()
    try:
        await lkapi.agent_dispatch.create_dispatch(
            api.CreateAgentDispatchRequest(agent_name=AGENT_NAME, room=room, metadata=json.dumps(metadata))
        )
    finally:
        if own:
            await lkapi.aclose()
    return room
