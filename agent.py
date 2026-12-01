"""LeadSure.ai — v0 AI phone receptionist.

Run:  python agent.py dev      (local dev, connects to LiveKit Cloud)
      python agent.py start    (production worker)
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field

from dotenv import load_dotenv
from livekit.agents import (
    Agent,
    AgentSession,
    JobContext,
    RunContext,
    TurnHandlingOptions,
    WorkerOptions,
    cli,
    function_tool,
    get_job_context,
    inference,
    llm,
    room_io,
    stt,
    tts,
)
from livekit.plugins import cartesia, deepgram, noise_cancellation, openai, sarvam, silero

from leadsure import db, postcall, scheduling, whatsapp
from leadsure.config import ClientConfig, load_config
from leadsure.prompts import build_instructions

load_dotenv()
log = logging.getLogger("leadsure.agent")


@dataclass
class CallState:
    cfg: ClientConfig
    call_id: str
    phone: str | None
    sip_identity: str | None
    lead_id: str | None = None
    booking_ids: list[str] = field(default_factory=list)
    failures: int = 0


def _fail(state: CallState, msg: str) -> str:
    """Count failures; after two, steer the agent to a human."""
    state.failures += 1
    if state.failures >= 2:
        return msg + " This has failed twice: apologise and offer to transfer to a team member now."
    return msg


class Receptionist(Agent):
    def __init__(self, cfg: ClientConfig, caller: dict | None) -> None:
        super().__init__(instructions=build_instructions(cfg, caller))

    @function_tool
    async def save_lead(
        self, context: RunContext[CallState], name: str, need: str, urgency: str = "normal"
    ) -> str:
        """Save the caller's name and what they need. Call as soon as you know both.

        Args:
            name: Caller's name as they said it.
            need: Short description of what they want.
            urgency: "urgent", "normal" or "just_enquiring".
        """
        s = context.userdata
        s.lead_id = db.upsert_lead(s.cfg.client_id, s.phone or "unknown", name=name, need=need, urgency=urgency)
        return "Saved."

    @function_tool
    async def check_availability(self, context: RunContext[CallState], date: str) -> str:
        """Get free appointment times for a date.

        Args:
            date: The day in YYYY-MM-DD format.
        """
        s = context.userdata
        try:
            day = scheduling.parse_day(date)
        except ValueError:
            return _fail(s, "Invalid date. Ask the caller to repeat the day.")
        slots = scheduling.free_slots(s.cfg, day)
        if not slots:
            return f"No free slots on {day:%A %d %B} (closed, full, or outside the booking window). Offer another day."
        spoken = ", ".join(scheduling.spoken_time(t) for t in slots[:6])
        return f"Free on {day:%A %d %B}: {spoken}. Offer the caller 2 or 3 of these."

    @function_tool
    async def book_appointment(
        self, context: RunContext[CallState], name: str, service: str, date: str, time: str
    ) -> str:
        """Book a confirmed appointment. Only call after the caller agreed to the exact day and time.

        Args:
            name: Caller's name.
            service: Service name from the FACTS list.
            date: YYYY-MM-DD.
            time: HH:MM in 24-hour time, one of the free slots.
        """
        s = context.userdata
        svc = s.cfg.service(service)
        if not svc:
            return _fail(s, f"'{service}' is not a listed service. Ask which listed service they want.")
        try:
            day = scheduling.parse_day(date)
        except ValueError:
            return _fail(s, "Invalid date format. Re-confirm the day with the caller.")
        if time not in scheduling.free_slots(s.cfg, day):
            return _fail(s, "That time is not free. Call check_availability and offer other times.")

        s.lead_id = db.upsert_lead(s.cfg.client_id, s.phone or "unknown", name=name, need=svc.name)
        try:
            booking_id, _ = db.create_booking(
                s.cfg.client_id, s.lead_id, svc.name, scheduling.slot_iso(s.cfg, day, time)
            )
        except ValueError:
            return _fail(s, "Someone just took that slot. Apologise and offer the next free times.")
        s.booking_ids.append(booking_id)

        when = f"{day:%a %d %b}, {scheduling.spoken_time(time)}"
        if s.phone:
            await whatsapp.send_template(
                s.phone,
                os.getenv("WA_TEMPLATE_BOOKING", "booking_confirmation"),
                [name, svc.name, when, s.cfg.business_name, s.cfg.address],
            )
        return (
            f"Booked {svc.name} for {name} on {when}. Reference {booking_id}. "
            "Tell the caller it's confirmed and a WhatsApp confirmation is on its way."
        )

    @function_tool
    async def request_callback(self, context: RunContext[CallState], reason: str) -> str:
        """Create a callback ticket for the team when you can't answer or help.

        Args:
            reason: What the caller needs from the team.
        """
        s = context.userdata
        db.create_callback(s.cfg.client_id, s.phone, reason)
        return "Callback ticket created. Tell the caller the team will call them back shortly."

    @function_tool
    async def transfer_to_human(self, context: RunContext[CallState], reason: str) -> str:
        """Transfer the live call to a team member.

        Args:
            reason: Why the caller needs a human.
        """
        s = context.userdata
        number = s.cfg.human_transfer_number
        if not number or not s.sip_identity:
            db.create_callback(s.cfg.client_id, s.phone, f"Transfer requested: {reason}")
            return "Transfer isn't possible right now. Promise a callback within 15 minutes."
        await context.session.say("Sure, connecting you to my colleague now. Please stay on the line.")
        try:
            await get_job_context().transfer_sip_participant(s.sip_identity, f"tel:{number}")
            return "Transferred."
        except Exception as e:  # noqa: BLE001
            log.warning("transfer failed: %s", e)
            db.create_callback(s.cfg.client_id, s.phone, f"Transfer failed: {reason}")
            return "Transfer failed. Apologise and promise a callback within 15 minutes."

    @function_tool
    async def end_call(self, context: RunContext[CallState]) -> str:
        """Hang up after you have said goodbye and the caller has nothing else."""
        await context.wait_for_playout()
        await get_job_context().delete_room()
        return "Call ended."


def build_session(cfg: ClientConfig, state: CallState) -> AgentSession:
    # Every stage has a backup provider: if one is slow or down, the call continues.
    speech_to_text = stt.FallbackAdapter(
        [
            deepgram.STT(model="nova-3", language="multi", keyterm=[cfg.business_name]),
            sarvam.STT(language=os.getenv("SARVAM_STT_LANG", "en-IN")),
        ]
    )
    brain = llm.FallbackAdapter(
        [
            openai.LLM(model=os.getenv("LLM_PRIMARY", "gpt-4.1-mini"), temperature=0.4),
            openai.LLM(model=os.getenv("LLM_BACKUP", "gpt-4o-mini"), temperature=0.4),
        ],
        attempt_timeout=4.0,
    )
    voice = tts.FallbackAdapter(
        [
            cartesia.TTS(model="sonic-3", language=os.getenv("TTS_LANG", "hi"), voice=os.getenv("CARTESIA_VOICE_ID"), word_timestamps=False),
            sarvam.TTS(target_language_code=os.getenv("SARVAM_TTS_LANG", "en-IN"), speaker=os.getenv("SARVAM_SPEAKER")),
        ]
    )
    return AgentSession[CallState](
        userdata=state,
        stt=speech_to_text,
        llm=brain,
        tts=voice,
        vad=silero.VAD.load(),
        turn_handling=TurnHandlingOptions(
            turn_detection=inference.TurnDetector(),
            interruption={"enabled": True, "resume_false_interruption": True, "false_interruption_timeout": 1.0},
            preemptive_generation={"enabled": True},
        ),
        max_tool_steps=4,
        user_away_timeout=12.0,
    )


async def entrypoint(ctx: JobContext) -> None:
    cfg = load_config()
    db.init_db()
    await ctx.connect()

    participant = await ctx.wait_for_participant()
    phone = participant.attributes.get("sip.phoneNumber")
    is_sip = participant.attributes.get("sip.callID") is not None or phone is not None
    caller = db.get_lead(cfg.client_id, phone) if phone else None

    state = CallState(
        cfg=cfg,
        call_id=db.start_call(cfg.client_id, phone),
        phone=phone,
        sip_identity=participant.identity if is_sip else None,
    )
    session = build_session(cfg, state)

    away_nudges = {"count": 0}

    @session.on("user_state_changed")
    def _on_user_state(ev) -> None:
        if ev.new_state != "away":
            return
        away_nudges["count"] += 1
        if away_nudges["count"] == 1:
            session.generate_reply(instructions="The caller went silent. Gently ask if they're still there.")
        else:
            session.generate_reply(instructions="Still silent. Say a warm goodbye, then call end_call.")

    async def _after_call() -> None:
        await postcall.analyse_call(cfg, state.call_id, phone, session.history.to_dict())

    ctx.add_shutdown_callback(_after_call)

    await session.start(
        agent=Receptionist(cfg, caller),
        room=ctx.room,
        room_options=room_io.RoomOptions(
            audio_input=room_io.AudioInputOptions(
                noise_cancellation=noise_cancellation.BVCTelephony() if is_sip else noise_cancellation.BVC()
            ),
        ),
    )

    if caller and caller.get("name"):
        await session.generate_reply(instructions=f"Greet {caller['name']} warmly by name and ask how you can help.")
    else:
        await session.say(cfg.greeting)


if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint, agent_name="leadsure-receptionist"))
