"""LeadSure.ai — v0 AI phone receptionist.

Run:  python agent.py dev      (local dev, connects to LiveKit Cloud)
      python agent.py start    (production worker)
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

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
from livekit import api
from livekit.agents.voice.amd import AMD, AMDCategory
from livekit.plugins import cartesia, deepgram, noise_cancellation, openai, sarvam, silero

from leadsure import db, followups, gcal, postcall, scheduling, whatsapp
from leadsure.config import ClientConfig, load_config
from leadsure.prompts import build_instructions, build_outbound_instructions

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
    direction: str = "inbound"
    followup_id: str | None = None
    purpose: str = ""
    outcome: str | None = None  # booked / not_interested / wrong_number / call_later / voicemail / no_answer


def _fail(state: CallState, msg: str) -> str:
    """Count failures; after two, steer the agent to a human."""
    state.failures += 1
    if state.failures >= 2:
        return msg + " This has failed twice: apologise and offer to transfer to a team member now."
    return msg


CALENDAR_DOWN = (
    "The clinic calendar can't be checked right now. Don't promise a time: take their preferred "
    "day and time, call request_callback with it, and say the team will confirm shortly."
)


async def _free_slots(s: CallState, day) -> list[str] | None:
    """Slots free in LeadSure AND on the client's own calendar. None = calendar unreachable."""
    try:
        busy = await gcal.busy_intervals(s.cfg, *scheduling.day_bounds(s.cfg, day))
    except Exception as e:  # noqa: BLE001
        log.warning("calendar check failed: %s", e)
        return None
    return scheduling.free_slots(s.cfg, day, busy=busy)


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
        slots = await _free_slots(s, day)
        if slots is None:
            return _fail(s, CALENDAR_DOWN)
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
        slots = await _free_slots(s, day)
        if slots is None:
            return _fail(s, CALENDAR_DOWN)
        if time not in slots:
            return _fail(s, "That time is not free. Call check_availability and offer other times.")

        s.lead_id = db.upsert_lead(s.cfg.client_id, s.phone or "unknown", name=name, need=svc.name)
        try:
            booking_id, _ = db.create_booking(
                s.cfg.client_id, s.lead_id, svc.name, scheduling.slot_iso(s.cfg, day, time)
            )
        except ValueError:
            return _fail(s, "Someone just took that slot. Apologise and offer the next free times.")
        s.booking_ids.append(booking_id)
        s.outcome = "booked"
        booking = db.get_booking(booking_id)
        if booking:
            await gcal.push_booking(s.cfg, booking)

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


class OutboundCaller(Receptionist):
    """Same skills as the receptionist, plus tools for calling leads back."""

    def __init__(self, cfg: ClientConfig, call: dict) -> None:
        Agent.__init__(self, instructions=build_outbound_instructions(cfg, call))

    @function_tool
    async def schedule_call_later(self, context: RunContext[CallState], when: str) -> str:
        """Schedule a callback at the time the person asked for.

        Args:
            when: Local date and time as "YYYY-MM-DD HH:MM" (24h).
        """
        s = context.userdata
        tz = ZoneInfo(s.cfg.timezone)
        try:
            at = datetime.strptime(when.strip(), "%Y-%m-%d %H:%M").replace(tzinfo=tz)
        except ValueError:
            return _fail(s, "Couldn't read that time. Confirm the day and time again.")
        if not s.lead_id or not s.phone:
            return "No lead on this call; just thank them."
        fid = followups.schedule_at(s.cfg, s.lead_id, s.phone, s.purpose, at)
        due = db.get_followup(fid)["due_at"]
        local = datetime.fromisoformat(due).astimezone(tz)
        s.outcome = "call_later"
        return f"Callback scheduled for {local:%A %d %B, %I:%M %p}. Confirm that time to them, then say goodbye."

    @function_tool
    async def mark_not_interested(self, context: RunContext[CallState], reason: str = "") -> str:
        """The person is not interested. Stops all further calls to them.

        Args:
            reason: Optional short reason they gave.
        """
        s = context.userdata
        if s.lead_id:
            db.upsert_lead(s.cfg.client_id, s.phone or "unknown", do_not_call=1, need=reason or None)
        s.outcome = "not_interested"
        return "Noted; they won't be called again. Thank them politely and say goodbye."

    @function_tool
    async def mark_wrong_number(self, context: RunContext[CallState]) -> str:
        """The number doesn't belong to the lead. Stops all further calls to it."""
        s = context.userdata
        if s.lead_id:
            db.upsert_lead(s.cfg.client_id, s.phone or "unknown", do_not_call=1)
        s.outcome = "wrong_number"
        return "Noted. Apologise briefly and end the call."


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


def _attach_common_handlers(ctx: JobContext, session: AgentSession, state: CallState) -> None:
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
        await postcall.analyse_call(state.cfg, state.call_id, state.phone, session.history.to_dict())
        if state.followup_id:
            followups.record_result(state.cfg, state.followup_id, state.outcome or "completed")

    ctx.add_shutdown_callback(_after_call)


async def run_inbound(ctx: JobContext, cfg: ClientConfig) -> None:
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
    _attach_common_handlers(ctx, session, state)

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


def _sip_status(err: Exception) -> str:
    code = str((getattr(err, "metadata", None) or {}).get("sip_status_code", ""))
    if code == "486":
        return "busy"
    if code in ("408", "480", "487"):
        return "no_answer"
    return "failed"


async def run_outbound(ctx: JobContext, cfg: ClientConfig, call: dict) -> None:
    phone = call["phone"]
    identity = f"sip-{phone}"
    state = CallState(
        cfg=cfg,
        call_id=db.start_call(cfg.client_id, phone, direction="outbound"),
        phone=phone,
        sip_identity=identity,
        lead_id=call.get("lead_id"),
        direction="outbound",
        followup_id=call.get("followup_id"),
        purpose=call.get("purpose", ""),
    )
    session = build_session(cfg, state)
    _attach_common_handlers(ctx, session, state)

    # Start listening before dialling so nothing the person says is lost.
    await session.start(
        agent=OutboundCaller(cfg, call),
        room=ctx.room,
        room_options=room_io.RoomOptions(
            participant_identity=identity,
            audio_input=room_io.AudioInputOptions(noise_cancellation=noise_cancellation.BVCTelephony()),
        ),
    )

    name = call.get("lead_name")
    opening = f"Hi, am I speaking with {name}?" if name else f"Hi, this is {cfg.agent_name} from {cfg.business_name}."
    try:
        async with AMD(
            session,
            participant_identity=identity,
            opening_text=opening,
            voicemail_instructions=(
                f"Call state: voicemail. In one short sentence say you're {cfg.agent_name} from "
                f"{cfg.business_name}, returning their enquiry, and that you'll try again later."
            ),
            ivr_instructions=None,
            screening_instructions=None,
            timeout=40.0,
        ) as amd:
            await ctx.api.sip.create_sip_participant(
                api.CreateSIPParticipantRequest(
                    room_name=ctx.room.name,
                    sip_trunk_id=os.environ["SIP_OUTBOUND_TRUNK_ID"],
                    sip_call_to=phone,
                    participant_identity=identity,
                    wait_until_answered=True,
                    ringing_timeout={"seconds": 30},
                    max_call_duration={"seconds": 600},
                )
            )
            result = await amd.execute()
    except api.TwirpError as e:
        state.outcome = _sip_status(e)
        log.info("outbound call to %s not connected: %s", phone, state.outcome)
        ctx.shutdown()
        return

    if result.category != AMDCategory.HUMAN:
        state.outcome = "voicemail" if result.category == AMDCategory.MACHINE_VM else "no_answer"
        log.info("outbound call to %s reached %s", phone, result.category)
        await ctx.delete_room()
        return
    # A human answered: the agent carries on the conversation from here.


async def entrypoint(ctx: JobContext) -> None:
    cfg = load_config()
    db.init_db()
    await ctx.connect()
    call = json.loads(ctx.job.metadata or "{}")
    if call.get("direction") == "outbound" and call.get("phone"):
        await run_outbound(ctx, cfg, call)
    else:
        await run_inbound(ctx, cfg)


if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint, agent_name="leadsure-receptionist"))
