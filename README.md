# voice-agent

An appointment-reminder voice agent on Twilio + ElevenLabs Agents, with Temporal deciding when
calls happen. One flag switches between the two architectures that actually exist for this stack.

## The two modes

`MODE` in `.env` is the only thing that changes.

| | `MODE=direct` | `MODE=proxy` |
|---|---|---|
| Audio path | Twilio ⇄ ElevenLabs, we never see it | Twilio ⇄ **us** ⇄ ElevenLabs |
| Latency | ~250–300 ms | ~600–700 ms |
| Live transcription | **No** — transcript arrives after the call | **Yes** — SSE at `/calls/{id}/live` |
| Who owns the number | ElevenLabs (imported from Twilio) | You (TwiML webhook points here) |
| Sounds like | A person | Slightly laggy |

Pick `direct` unless something has to read the conversation while it is still happening — a
supervisor screen, live escalation, real-time compliance. The latency difference is audible.

Everything else is identical across modes: same prompts, same tools, same database, same
workflow, same post-call webhook. The call-placing activity and the transport layer are the only
code that branches.

## Cost

About **$72/month** to run: $22 ElevenLabs membership plus ~$50 of Twilio credit, which covers
roughly 1,000 US-to-US minutes. Temporal and Postgres are self-hosted here, so they are free.

## What runs where

```
Temporal workflow  ──places call──▶  ElevenLabs agent  ──webhook tools──▶  this API ──▶ Postgres
      ▲                                     │
      └────── post-call webhook ────────────┘
```

Temporal never touches audio. It owns one question: *should a call exist right now?* It sleeps
until an hour before the appointment, places the call, waits ten minutes for the post-call
webhook, re-reads the appointment, and tries again twice more before marking `no_response`.
Restart the worker mid-wait and the timer survives — that is the whole reason it is here.

## Setup

### 1. Infrastructure

```bash
cp .env.example .env
docker compose up -d
python -m venv .venv && .venv/Scripts/python -m pip install -r requirements.txt
```

Postgres applies `sql/` on first boot. Temporal's UI is at http://localhost:8233.

### 2. Expose this API

ElevenLabs and Twilio both need to reach you over HTTPS:

```bash
ngrok http 8000
```

Put the hostname (no scheme) in `PUBLIC_HOST`.

### 3. ElevenLabs

1. Create an API key → `ELEVENLABS_API_KEY`.
2. Push the agent: `.venv/Scripts/python scripts/setup_agent.py reminder`. It prints an agent id
   → `ELEVENLABS_AGENT_ID`.
3. Import your Twilio number under **Phone Numbers** (label, number, Twilio SID, Twilio token).
   Copy the phone number id → `ELEVENLABS_PHONE_NUMBER_ID`.
4. Add a post-call webhook pointing at `https://$PUBLIC_HOST/webhooks/elevenlabs/post-call`.
   Copy its signing secret → `ELEVENLABS_WEBHOOK_SECRET`.
5. Set `TOOL_API_KEY` to any long random string. It is the shared secret on every tool call.

### 4. Twilio

- `MODE=direct` — nothing to configure. ElevenLabs drives the number once imported.
- `MODE=proxy` — set the number's **A call comes in** webhook to
  `https://$PUBLIC_HOST/twiml/inbound`, **HTTP POST**, and set `TWILIO_PHONE_NUMBER`.

### 5. Run

```bash
.venv/Scripts/python -m uvicorn app.main:app --port 8000
.venv/Scripts/python -m app.worker
```

Then book something and watch it fire:

```bash
.venv/Scripts/python scripts/book.py "Ada Lovelace" "+14155551234" "2026-11-05 14:00"
```

## Changing it for a different business

This is the part you are meant to edit:

- `prompts/reminder.md` — the outbound script. Re-run `scripts/setup_agent.py reminder` after.
- `prompts/receptionist.md` — the inbound script. `scripts/setup_agent.py receptionist`.
- `BUSINESS_NAME` and `VOICE_ID` at the top of `scripts/setup_agent.py`.
- `agent/tools.json` — add a tool here and an endpoint in `app/tools.py` to match.
- `sql/001_schema.sql` — `free_slots` hardcodes Mon–Fri 09:00–17:00 UTC. Change the `where`
  clause for different hours, or a different timezone.

Nothing else should need touching to change industry.

## Switching modes

Set `MODE`, re-run `scripts/setup_agent.py` (the audio format differs: `ulaw_8000` for proxy,
`pcm_16000` for direct), repoint the Twilio webhook per step 4, restart both processes.

## Tests

```bash
.venv/Scripts/python -m pytest
```

`tests/test_db.py` needs the Postgres from compose. `tests/test_core.py` covers webhook
signature verification, tool auth, TwiML escaping, and runs the reminder workflow against
Temporal's time-skipping test server — the three-attempt retry is verified in about a second of
real time rather than ninety minutes.

## Security notes

- Every tool endpoint requires `x-api-key`. Without it the agent's tools are an open write API
  on your appointment book.
- The post-call webhook verifies the ElevenLabs HMAC (`t=…,v0=…` over `"{t}.{body}"`) and
  rejects anything older than 30 minutes. Unsigned requests are refused, so the signing secret
  is not optional.
- `.env` is gitignored. Keep it that way; it holds two sets of telephony credentials that can
  spend money.
- Prompts instruct the agent never to invent availability and never to answer outside
  scheduling. Keep those lines when you rewrite them — they are what stops a caller talking the
  agent into a commitment you cannot honour.
