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

### 3. The ElevenLabs agent

#### 3a. API key

**Developers → API Keys → + Create Key** (or the profile menu → API Keys; direct link
[elevenlabs.io/app/settings/api-keys](https://elevenlabs.io/app/settings/api-keys)). Name it,
create it, and copy it immediately — it is shown **once**. Put it in `.env` as
`ELEVENLABS_API_KEY`.

You need a paid plan for phone calls. The $22/month tier is the one the **Cost** figure assumes.

#### 3b. Tool secret

Set `TOOL_API_KEY` to a long random string before creating the agent — it gets baked into the
tool definitions:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Every tool call must present it as `x-api-key`. Without it, the agent's tools would be an
unauthenticated write API on your appointment book.

#### 3c. Create the agent from the prompts

```bash
.venv/Scripts/python scripts/setup_agent.py reminder
```

The script renders `prompts/reminder.md` and `agent/tools.json`, substituting `PUBLIC_HOST`,
`TOOL_API_KEY`, and `BUSINESS_NAME`, then creates the agent and prints its id →
`ELEVENLABS_AGENT_ID`. Put that in `.env` and **re-run the same command** to update the agent
in place from then on.

What it configures, so you do not have to click through it:

| Setting | Value | Why |
|---|---|---|
| `prompt` | rendered `prompts/<name>.md` | your script |
| `llm` | `claude-sonnet-5` | change in `scripts/setup_agent.py` |
| `tools` | five webhook tools pointing at this API | with the `x-api-key` header |
| `tts.voice_id` | `VOICE_ID` constant | swap for any voice id |
| audio format | `ulaw_8000` proxy / `pcm_16000` direct | must match the transport |
| `overrides.agent.first_message` | **true** | see below |
| `dynamic_variable_placeholders` | defaults for the `{{...}}` variables | see below |

Two settings there are easy to miss and both fail *silently*:

- **`first_message` override must be enabled.** Per-call overrides are rejected unless the agent
  opts in at `platform_settings.overrides.conversation_config_override.agent.first_message`.
  Leave it off and every reminder call falls back to the generic greeting instead of
  "Hi Ada, this is a reminder about your appointment on Thursday" — with no error anywhere.
- **Unset dynamic variables render literally.** A prompt referencing `{{customer_name}}` shows
  the raw `{{customer_name}}` text when nothing is supplied, which the agent can read out loud.
  Inbound calls from unknown numbers have no appointment attached, so the script sets
  `dynamic_variable_placeholders` defaults (`customer_name` → "there"). Add a default whenever
  you add a `{{variable}}` to a prompt.

Variables this project passes per call: `customer_name`, `appointment_time`, `appointment_id`.
`{{business_name}}` is substituted at render time, not at call time, so it needs no default.

#### 3d. Post-call webhook

This is how a conversation's outcome gets back into Postgres, and how the Temporal workflow
learns the call finished. Without it, reminders retry until they hit `MAX_CALL_ATTEMPTS` even
when the customer confirmed.

In the ElevenLabs dashboard add a **post-call webhook** (workspace webhook settings, or on the
agent) with:

| Field | Value |
|---|---|
| URL | `https://$PUBLIC_HOST/webhooks/elevenlabs/post-call` |
| Event | `post_call_transcription` |

Copy the **signing secret** into `ELEVENLABS_WEBHOOK_SECRET`. The endpoint verifies the HMAC and
returns 401 on anything unsigned, stale, or tampered with, so the secret is not optional — a
blank one rejects every delivery.

#### 3e. Attach the phone number

`MODE=direct` only. Import the Twilio number under **Phone Numbers** and copy the phone number
id into `ELEVENLABS_PHONE_NUMBER_ID`. Full field list in **4d** — do that step after buying the
number.

`MODE=proxy` needs no number here; the agent is reached over a signed WebSocket instead, and
`ELEVENLABS_PHONE_NUMBER_ID` can stay blank.

#### 3f. Check the agent before calling

```bash
curl -s -X POST https://$PUBLIC_HOST/tools/check_availability   -H "x-api-key: $TOOL_API_KEY" -H "content-type: application/json"   -d '{"days": 7}'
```

A JSON list of slots means the tool the agent depends on is reachable with the same credentials
the agent will use. `401` means `TOOL_API_KEY` does not match what was baked into the agent —
re-run `scripts/setup_agent.py` after changing it.

### 4. The Twilio number

#### 4a. Buy a voice-capable number

**Phone Numbers → Manage → Buy a number**. Pick the country, tick **Voice** under capabilities,
buy. Put it in `.env` as `TWILIO_PHONE_NUMBER` in E.164 form — `+14155551234`, country code
included, no spaces or dashes.

On a **trial account** you must add a Verified Caller ID before you can buy anything:
**Phone Numbers → Manage → Verified Caller IDs → Add a new caller ID** (trial accounts verify
by SMS only). A trial account can then place calls only *to* verified numbers, and inbound calls
to a trial number must come *from* a verified caller ID. To test against yourself, verify your
own mobile first. Upgrading lifts both limits.

A Verified Caller ID is not a substitute for buying a number. ElevenLabs will accept one, but it
is outbound-only — inbound calls will not work.

#### 4b. Credentials

`TWILIO_ACCOUNT_SID` and `TWILIO_AUTH_TOKEN` are on the Console home page. `MODE=proxy` uses
them to place outbound calls. `MODE=direct` never reads them — ElevenLabs holds its own copy,
which you supply in 4d.

For that copy, prefer an **API key** over the account auth token so it can be revoked on its
own: **Settings → Account settings → API keys & auth tokens → Create API key**, type
**Standard**. Copy the SID and Secret — the secret is shown **once** and cannot be retrieved
later.

#### 4c. Geo permissions — the step that silently blocks everything

Twilio blocks outbound calls to countries you have not explicitly enabled, as toll-fraud
protection. Open **Voice → Settings → Geo permissions**, find the destination country, and
enable it. Each country is split into low-risk and high-risk number ranges; enable the ranges
you actually need.

Skip this and calls fail with **error 21215** (`Geo Permission configuration is not permitting
call`). When a call will not connect, search the Console **Debugger** for warnings **21215**,
**32205**, and **13227**.

Budget note: the ~1,000-calls-for-$50 figure under **Cost** is US-to-US. International
destinations bill at much higher per-minute rates, so a Pakistan- or UK-bound reminder costs
several times a domestic one. Check your destination at
[twilio.com/voice/pricing](https://www.twilio.com/voice/pricing).

#### 4d. Point the number at the right place

The only Twilio step that differs between modes.

**`MODE=direct`** — ElevenLabs owns the number. In the ElevenLabs dashboard open
**Phone Numbers** and add one:

| Field | Value |
|---|---|
| Label | anything, e.g. `reminders` |
| Phone Number | the E.164 number from 4a |
| Twilio SID | your API Key SID (or Account SID) |
| Twilio Token | your API Key Secret (or Auth Token) |

ElevenLabs asks Twilio whether the number supports inbound, outbound, or both. Assign your agent
to it so inbound calls route there, then copy the **phone number id** into
`ELEVENLABS_PHONE_NUMBER_ID`. Do **not** set a voice webhook in Twilio for this mode — importing
the number hands webhook management to ElevenLabs, and your own will be overwritten or will
fight it.

**`MODE=proxy`** — you own the number. In Twilio open
**Phone Numbers → Manage → Active numbers**, click the number, and under **Voice
Configuration** set:

| Setting | Value |
|---|---|
| A call comes in | **Webhook** |
| URL | `https://$PUBLIC_HOST/twiml/inbound` |
| HTTP method | **POST** |

POST is required — `/twiml/inbound` is POST-only and a GET returns 405. Save.

#### 4e. Check it before placing a real call

```bash
curl -X POST https://$PUBLIC_HOST/twiml/inbound -d "From=%2B14155551234"
```

You should get TwiML containing `<Stream url="wss://$PUBLIC_HOST/media">`. If that caller has an
upcoming appointment it also carries `appointment_id` and `customer_name` parameters — that is
how the agent greets a known caller by name. A 500 means the API cannot reach Postgres; a
connection error means `PUBLIC_HOST` or the tunnel is wrong.

On ngrok's free tier the hostname changes on every restart, so after each `ngrok http 8000` you
must update `PUBLIC_HOST`, re-run `scripts/setup_agent.py` (tool URLs are baked into the agent),
and repoint the Twilio webhook. A reserved domain or any stable host avoids all three.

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
- `.env` — `REMINDER_LEAD_MINUTES` (how far ahead to call), `ANSWER_WINDOW_SECONDS` (how long
  to wait for the post-call webhook), `RETRY_GAP_SECONDS`, `MAX_CALL_ATTEMPTS`.

Nothing else should need touching to change industry.

## Switching modes

Set `MODE`, re-run `scripts/setup_agent.py` (the audio format differs: `ulaw_8000` for proxy,
`pcm_16000` for direct), repoint the Twilio webhook per step 4, restart both processes.

## Tests

```bash
.venv/Scripts/python -m pip install -r requirements-dev.txt
.venv/Scripts/python -m pytest
```

17 tests, about 17 seconds. `docker compose up -d` must be running: `tests/test_db.py` uses the
real Postgres and `tests/test_workflow.py` the real Temporal.

- `tests/test_core.py` — webhook HMAC (valid, tampered, stale, missing), tool auth, TwiML
  parameter escaping, health.
- `tests/test_db.py` — availability only returns business hours, booking a slot removes it from
  availability, the confirm → reschedule → cancel → lookup round trip, and inbound TwiML
  attaching a known caller's appointment.
- `tests/test_workflow.py` — the reminder stops calling once confirmed, gives up after the
  configured attempts, and ends its answer-wait early when the post-call webhook signals. The
  retry timings come from `ReminderInput`, so these run with one-second gaps instead of thirty
  minutes.

Two things worth knowing if you extend the workflow: Temporal's default converter cannot
deserialize `SomeDataclass | None`, nor a `datetime` field inside a dataclass. Keep activity
payloads JSON-native — `AppointmentView` carries a `found` flag and an ISO `starts_at` string
for exactly that reason.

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
