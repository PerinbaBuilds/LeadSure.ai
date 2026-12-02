# LeadSure.ai — v0 AI phone receptionist

Answers every inbound call on the first ring, 24/7. It talks naturally in English, Hindi, Tamil and mixed speech, answers only from the client's real facts, captures the lead, books the appointment, confirms on WhatsApp, and hands off to a human when needed. After each call it writes a summary, lead score and QA grade, and alerts the owner about hot leads. A daily report goes to the owner's WhatsApp.

## How it fits together

```
Caller ─► Indian number (Exotel/Plivo/Vobiz) ─SIP─► LiveKit Cloud ─► agent.py worker
                                                                     │
          STT: Deepgram nova-3 (multi) ─ backup: Sarvam               │
          LLM: Gemini Flash-Lite (free) ─ backup: Gemini Flash        │
          TTS: Sarvam Bulbul (Indian)   ─ backup: Deepgram Aura       │
                                                                     ▼
          tools: save_lead · check_availability · book_appointment · request_callback
                 transfer_to_human · end_call
                                                                     ▼
          SQLite (single source of truth) ─► WhatsApp (outbox + retry) ─► post-call analysis
```

| File | What it does |
|---|---|
| `agent.py` | The live call: persona, tools, provider fallbacks, silence handling, transfer |
| `config/demo_clinic.json` | One client's facts: hours, services, prices, FAQs, transfer number. **The agent can only say what's in here.** Copy it for each new client. |
| `leadsure/prompts.py` | Persona and hard rules (language mirroring, short turns, honest AI disclosure, no guessing) |
| `leadsure/scheduling.py` | Real-hours slot engine: no past slots, no closed days, no double booking |
| `leadsure/db.py` | Leads, bookings, calls, callbacks, outbox. Idempotent writes. |
| `leadsure/whatsapp.py` | Meta Cloud API templates; failures are queued, never break a call |
| `leadsure/postcall.py` | Summary, intent, hot/warm/cold score, QA score and flags, owner alert |
| `scripts/daily_report.py` | Owner's daily WhatsApp report (run by cron) |
| `scripts/outbox_worker.py` | Retries failed WhatsApp sends and calendar events every minute |
| `leadsure/gcal.py` | Google Calendar: busy times + booking mirror |
| `leadsure/dashboard.py`, `dashboard/index.html` | Owner dashboard (API + page) |
| `sip/*.json` | LiveKit inbound trunk and dispatch rule |
| `tests/` | Slot rules, double-booking, idempotency, prompt facts, report |

## Setup (about 1 hour)

1. **Python 3.11+**
   ```bash
   python -m venv .venv && source .venv/bin/activate
   pip install -r requirements.txt
   python agent.py download-files      # turn detector + VAD models
   cp .env.example .env                 # fill in the keys
   ```
2. **Keys (all free, no card):** LiveKit Cloud (Build plan), Google AI Studio (Gemini), Deepgram, Sarvam. Put them in `.env`. OpenAI and Cartesia are optional paid upgrades, picked up automatically if their keys are set.
3. **Test without a phone:**
   ```bash
   python agent.py console    # quickest: talk to Priya through your laptop mic
   python agent.py dev        # or connect via the browser playground
   ```
   Open the LiveKit Agents Playground (agents-playground.livekit.io), connect to your project, and talk to Priya.
4. **Connect a real phone number:**
   - Buy an Indian number from a SIP provider that supports SIP trunking to LiveKit (Vobiz, Plivo, Exotel; check current India support with the provider).
   - Point the provider's SIP trunk at your LiveKit SIP URI (LiveKit Cloud → Telephony).
   - Put your number in `sip/inbound-trunk.json`, then:
     ```bash
     lk sip inbound create sip/inbound-trunk.json
     lk sip dispatch create sip/dispatch-rule.json
     ```
   - Call the number. The worker running `python agent.py dev` or `start` picks up.
5. **WhatsApp:** create a Meta WhatsApp Business app, get a token and phone number ID, and get three templates approved (`booking_confirmation` with 5 params, `owner_alert` with 3, `daily_report` with 2). Until then, messages queue in the `outbox` table.
6. **Run the background jobs:**
   ```bash
   python -m scripts.outbox_worker &
   # cron, 9 PM IST:  30 15 * * *  cd /path && .venv/bin/python -m scripts.daily_report
   ```
7. **Tests:** `pytest -q`

## Error control built in

| Failure | What happens |
|---|---|
| A speech, model or voice provider is slow or down | `FallbackAdapter` switches to the backup mid-call |
| Bad date, unknown service, slot just taken | Tool explains the problem; the agent re-asks. A second failure makes it offer a human. |
| Same booking sent twice (retry) | Idempotent: one booking, same reference |
| WhatsApp API fails | Queued in `outbox`, retried up to 5 times |
| Caller goes silent | Asks once if they're still there, then says goodbye and hangs up |
| Caller asks for a person, is angry, or it's an emergency | Warm transfer to `human_transfer_number`; if that fails, a callback ticket |
| Analysis model fails after the call | Transcript still saved; call marked `analysis_failed` |

## Making it sound human (tuning checklist)

- **Voice:** try 5–10 Cartesia and Sarvam voices and pick one warm, mid-pace Indian voice per client. Voice choice matters more than anything else.
- **Latency:** deploy the worker in an Indian region (e.g. AWS Mumbai) close to LiveKit's India edge. Target under 800 ms from the caller stopping to the agent starting.
- **Greeting:** `session.say()` plays the greeting instantly with no model delay. Keep it under 3 seconds.
- **Weekly QA:** check calls with `qa_score < 7` or any `qa_flags`, fix `prompts.py` or the client config, and re-test.

## v1: outbound callbacks and follow-ups

A lead fills a form (website, Meta lead ad via Zapier/Make/n8n) → `POST /webhooks/lead` → the agent calls them back within about a minute, inside calling hours.

```
form/ad ─► server.py (webhook) ─► followups table ─► scripts/dialer_worker.py ─► LiveKit dispatch
                                                                                    │
                     agent.py (outbound mode): dial → answering-machine detection → talk/book
                                                                                    │
                      result → followups.record_result() → retry or stop
```

| Rule | Behaviour |
|---|---|
| Consent | Only leads with `"consent": true` are called. Without it the lead is saved but not called. |
| Calling window | `outbound_hours` and `outbound_days` in the client config (default Mon–Sat, 10:00–19:00). Out-of-hours leads are called at the next opening. |
| Retries | No answer, busy or voicemail → +15 min → +2 h → next day 11:00. Max `max_followup_attempts` (default 4). |
| Stops | Booked, not interested, wrong number, or do-not-call → never called again |
| Voicemail | One short message, then hang up and schedule a retry |
| "Call me later" | The agent schedules that exact time with `schedule_call_later` |
| No double dialling | Follow-ups are claimed atomically, and each lead has only one open follow-up |

**Setup**
```bash
lk sip outbound create sip/outbound-trunk.json      # put the returned ID in SIP_OUTBOUND_TRUNK_ID
uvicorn server:app --host 0.0.0.0 --port 8080        # lead intake
python -m scripts.dialer_worker                      # places due calls
```
Test the webhook:
```bash
curl -X POST localhost:8080/webhooks/lead -H "X-LeadSure-Key: $LEADSURE_WEBHOOK_KEY" \
  -H "Content-Type: application/json" \
  -d '{"phone":"+919812345678","name":"Ravi","need":"Teeth cleaning","source":"website form","consent":true}'
```

## Google Calendar sync

When a client uses Google Calendar, the agent only offers times that are free in **both** LeadSure and their calendar, and every booking appears in their calendar instantly.

| Behaviour | Detail |
|---|---|
| Availability | Existing calendar events block any slot they overlap |
| New booking | Added to the client's calendar with service, name, phone and reference |
| Retries | Same booking pushed twice = one event (fixed event ID). If Google is down, the event is queued and `outbox_worker` retries it. |
| Calendar unreachable during a call | The agent doesn't guess. It takes the preferred time, creates a callback ticket, and says the team will confirm. |
| No calendar configured | Works exactly as before, using LeadSure's own bookings |

**Setup (once):**
1. Google Cloud Console → create a project → enable **Google Calendar API**.
2. IAM → Service accounts → create one → Keys → add a JSON key. Save it outside the repo and set `GOOGLE_SERVICE_ACCOUNT_FILE` to its path.

**Per client:**
1. The client opens their Google Calendar → Settings → *Share with specific people* → adds the service account's email with **Make changes to events**.
2. Copy the *Calendar ID* (Settings → Integrate calendar) into their config as `google_calendar_id`.

## Next steps

1. Owner dashboard (calls, recordings, transcripts, ROI)
1. Postgres instead of SQLite once you have more than one client in production
2. Per-client voice, greeting and language defaults
3. Call recordings in the dashboard (LiveKit egress to cloud storage)

Outbound here is for callbacks to people who asked to be contacted. Before any cold calling, check TRAI's telemarketing rules (DLT registration, DND scrubbing, registered number series). Always tell callers the call may be recorded.
