# voice-agent

An appointment voice agent on Twilio + ElevenLabs Agents, with Temporal deciding when calls
happen. One flag switches between the two architectures that actually exist for this stack.

It books, confirms, reschedules and cancels, inbound or outbound. The appointment book is the
source of truth: Postgres refuses to double-book, and the booking tools refuse any time the
clinic does not actually offer, so a model that invents a slot cannot write one.

There is also a third path that needs no phone, no tunnel and no ElevenLabs account at all:
[two agents call each other](#agent-to-agent-calls) and the booking lands in the same database.
That is how the flow is tested and demonstrated end to end without a human on either end of
the line.

## Demo

One real agent-to-agent call, recorded as it ran. Nobody spoke on either end of it.
Press play, and unmute — GitHub's player starts muted.

https://github.com/user-attachments/assets/5f0a0475-22db-4d21-9286-e29bc3a350b4

[Audio only](https://github.com/MujtabaJunaid/voice-agent/blob/main/demo/duet-call.mp3) · [every turn and tool call](demo/duet-transcript.md) ·
[silent GIF](demo/duet-call.gif) if the player above does not load

The caller agent asks for a weekday morning cleaning, the receptionist agent checks real
availability and offers real times, and the caller picks one. Watch the middle of it: the
receptionist tries to book with a placeholder phone number, the API refuses it, and it has to
go back and ask the caller for a real one. That refusal comes from the tool layer, not from the
prompt — which is the whole point.

### What the call left in Postgres

![The rows the call wrote to Postgres](demo/duet-stored.png)

### The tests that cover it

![pytest, 76 passing](demo/tests-passing.png)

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

Reckon on about **$150/month** for roughly 1,000 US-to-US minutes, not the $72 the ElevenLabs
entry tier suggests:

| | Cost | Why |
|---|---|---|
| ElevenLabs | ~$99 | The $22 Creator plan includes only ~275 agent minutes. Pro covers ~1,238; overage runs ~$0.08/min |
| LLM | ~$30 | Billed separately from the agent minutes |
| Twilio | ~$20 | ~1,000 US-to-US minutes of the ~$50 credit |

Temporal and Postgres are self-hosted here, so they are free. International destinations bill at
several times the US rate — see **4c**. The agent-to-agent path costs nothing: it runs on a local
model.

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

## Agent-to-agent calls

Everything above needs a paid ElevenLabs plan, a Twilio number, a public tunnel and a human to
pick up the phone. None of that is needed to exercise the thing that actually matters — whether
the agent can take a booking and get it into the database correctly.

So there is a second kind of call where **both ends are agents**:

```
caller agent  ──speaks──▶  receptionist agent  ──webhook tools──▶  this API ──▶ Postgres
   (wants a slot)              (same prompt, same tools)
```

- The **caller agent** rings up on behalf of a customer, carrying a goal and that customer's
  name and number. It has exactly one tool, `hang_up`, and it is only allowed to use it once a
  booking exists — so it cannot end the call before the job is done.
- The **receptionist agent** is `prompts/receptionist.md` with the same ten webhook tools from
  `agent/tools.json` that the telephone path uses, hitting the same routes with the same
  `x-api-key`.

Only the transport differs. The prompts, the tools, the validation and the database are the real
ones, so a duet that books an appointment proves the booking flow works. Both brains run on a
local model through Ollama, so a call costs nothing and needs no API key.

```bash
ollama pull llama3.2:3b
.venv/Scripts/python scripts/duet.py
```

The call is written to `demo/`: the transcript as Markdown and JSON, an MP3 with a different
voice for each agent, an MP4 with the words on screen, and a silent GIF of it for READMEs. `--no-record` keeps just the
transcript; `--goal`, `--name` and `--phone` change what the caller is after. The recording
needs ffmpeg and Windows SAPI — without them the transcript is still written and the booking
still happens.

`POST /duet` does the same thing over HTTP and returns the transcript, which is the useful shape
for replaying a scenario against an edited prompt:

```bash
curl -s -X POST http://127.0.0.1:8000/duet -H "x-api-key: $TOOL_API_KEY" \
  -H 'content-type: application/json' \
  -d '{"goal": "Move my cleaning to the afternoon", "caller_name": "Ada Lovelace",
       "caller_phone": "+441632960123"}'
```

A recorded call is checked in under `demo/` — see [demo/README.md](demo/README.md).

These calls are stored exactly like phone calls, with `calls.mode = 'duet'`, so the same queries
in **5c** show them.

### Why a tiny local model is the right test

`llama3.2:3b` is far weaker than the model that would answer a real phone. That is the point: it
hallucinates in all the ways a production model occasionally will, and each thing it got wrong
was worth fixing at the boundary rather than in a prompt.

| What the model did | What now stops it |
|---|---|
| Booked `2026-12-13`, a Sunday, that nothing had offered | `slot_problem` rejects any time outside the offered grid → `closed_that_day` |
| Sent `customer_name: "Your Name"` and `phone: "phone number"` | The phone must be dialable, or the tool returns 422 and the agent has to ask |
| Copied the example number out of a tool description | No tool description contains a number to copy |
| Named the wrong weekday for a correct date | `check_availability` returns a `spoken` label to read out, so the agent never does date arithmetic |
| Offered eight consecutive slots on one day | Availability is spread, at most `SLOTS_PER_DAY` per day |
| Said "I've booked you an appointment" before calling any tool | The engine takes the claim back if no `appointment_id` exists |
| Sent the spoken label where the ISO `start` belonged, then looped on the 422 forever | `start` is validated in the handler and refused with `bad_start` and an example |

Guardrails in the prompt are advice. Guardrails in the API and in the schema are the ones that
hold, whatever is driving the conversation.

## The awkward calls

Booking a clean, cooperative appointment is the easy half. These are the cases that decide
whether a receptionist is usable, and each one is answered in the tool layer or the schema
rather than in the prompt, so it holds whatever model is driving.

**The caller goes quiet.** The engine counts consecutive turns with nothing in them. The first
gets "Are you still there?", and on the `DUET_SILENCE_PROMPTS`-th the clinic says goodbye and
hangs up instead of looping until the turn limit.

**They ask for a doctor who does not work here.** `find_provider` matches the name against real
staff, trigram-fuzzy so "doctor osei" and "Osei" both land. When nobody matches, the refusal
carries the actual staff list so the agent can offer someone instead of improvising. Booking with
an unknown name is refused outright.

**They want a procedure that needs a specialist.** `services` carries a duration and the set of
clinicians who perform it. Ask for a root canal and you are offered 90-minute slots with the
endodontist only; ask for a cleaning and you get 30 minutes with the hygienist. Asking the wrong
clinician for a treatment comes back `provider_cannot_do_service`.

**They ask for a time that cannot exist.** Every refusal names one reason, and every reason has
a sentence the agent reads out:

| Status | What the caller hears |
|---|---|
| `in_the_past` | that time has already gone |
| `too_soon` | we need a little more notice than that |
| `closed_that_day` | we are closed that day |
| `outside_business_hours` | that falls outside our opening hours |
| `not_a_slot_time` | we start appointments on the hour and the half hour |
| `bad_start` | (to the agent) send the slot's start value, not the words you read out |
| `provider_busy` | they are already booked at that time |
| `patient_double_booked` | you already have an appointment at that time |
| `provider_cannot_do_service` | that clinician does not do that treatment |
| `service_not_offered` | that is not something we offer |
| `unknown_provider` | we do not have anyone here by that name |

A long treatment is never offered too close to closing: a 90-minute root canal can start at 14:30
on a Friday when they shut at 16:00, and not at 15:30.

**They say a day instead of a date.** The model is told it cannot work out dates and must send
the caller's exact words to `resolve_when`. `dateparser` does most of it, with a thin layer for
the British forms it misses:

| What they said | What it resolves to, on Thursday 10 December |
|---|---|
| the Tuesday after next | Tuesday 22 December |
| a week on Thursday | Thursday 24 December |
| Tuesday week | Tuesday 22 December |
| the day after tomorrow | Saturday 12 December |
| next Tuesday | Tuesday 15 December, flagged to read back |
| whenever / sometime soon | `unclear`, so the agent asks again |

Anything genuinely ambiguous comes back with `confirm: true` and the agent has to say the date
back and get a yes. "Next Tuesday" means different things to different people, and guessing it
silently is how someone misses an appointment.

**They announce a booking that never happened.** The worst failure in this domain is not a
refusal, it is a caller who hangs up believing they have an appointment. The prompt forbids
claiming a booking before the tool returns; running it showed the model doing it anyway. So the
engine checks: if a reply claims a booking and no `appointment_id` exists, the claim is replaced
with "I have not got that in the diary yet" and counted in `false_claims`. A real booking is
announced normally.

**They send the wrong field back.** Each slot has a `spoken` label to read out and a `start`
value to send. A small model confuses them. That used to produce a raw pydantic 422 the agent
could not act on, and it looped on it until the call ran out of turns. `start` is now accepted as
text and validated in the handler, so a confused agent gets `bad_start` with the field it should
have sent and an example of the shape — an error it can recover from in one turn. Optional
fields sent as an empty string are read as absent for the same reason: a model that fills in
`on_date: ""` should get slots, not a schema error it cannot parse.

**Beyond the above.** Overlap is enforced per provider and per patient by two GiST exclusion
constraints, so the clinic can run four chairs at once but neither a dentist nor a patient can be
in two places at the same moment. Opening hours live in a table with a row per weekday, holidays
live in `closures`, and everything is evaluated in `CLINIC_TIMEZONE` rather than in whatever the
database server happens to be set to. `book_appointment` takes an `idempotency_key`, so an agent
that retries a call it already made gets the same appointment back rather than a second booking.
And if a caller mentions bleeding that will not stop, facial swelling, trouble breathing or
swallowing, or a knocked-out tooth, the engine escalates and ends the call before the
receptionist model gets a turn — that one is deliberately not left to the model to notice.

## Setup

### Checklist

Everything the code cannot do for itself. Six of these produce a value for `.env`; four are
dashboard configuration that produces nothing to copy, which is why they are the easiest to skip
and the most confusing to debug. The numbered sections below carry the detail — the reference in
brackets points at the one you want.

**ElevenLabs dashboard**

- [ ] Paid plan active — phone calls need one (3a)
- [ ] Create an API key → `ELEVENLABS_API_KEY` (3a)
- [ ] Add a post-call webhook at `https://$PUBLIC_HOST/webhooks/elevenlabs/post-call`, event
      `post_call_transcription` → copy its signing secret to `ELEVENLABS_WEBHOOK_SECRET` (3d)
- [ ] **`direct` only** — import the Twilio number and assign the agent to it →
      `ELEVENLABS_PHONE_NUMBER_ID` (4d)

**Twilio console**

- [ ] **Trial accounts only** — add a Verified Caller ID *before* trying to buy a number (4a)
- [ ] Buy a voice-capable number → `TWILIO_PHONE_NUMBER` (4a)
- [ ] Copy Account SID and Auth Token → `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN` (4b)
- [ ] Create a Standard API key — this is the credential pair you hand to ElevenLabs, not the
      account auth token (4b)
- [ ] Enable **geo permissions** for every country you will call (4c)
- [ ] **`proxy` only** — set the number's *A call comes in* to **Webhook**, **POST**,
      `https://$PUBLIC_HOST/twiml/inbound` (4d)

**Local**

- [ ] `ngrok config add-authtoken`, then start the tunnel → `PUBLIC_HOST` (2a, 2b)
- [ ] Generate `TOOL_API_KEY` **before** creating the agent — it gets baked into the tool
      definitions (3b)
- [ ] Run `scripts/setup_agent.py` → `ELEVENLABS_AGENT_ID` (3c)

The four with no value to copy are the post-call webhook, geo permissions, and whichever
number-pointing step your mode needs. Each fails quietly rather than loudly:

| Skipped | What you see |
|---|---|
| Post-call webhook | Reminders keep calling a customer who already confirmed |
| Geo permissions | Twilio error 21215, no call placed |
| Number not pointed (`direct`) | Inbound rings, nothing answers |
| Number not pointed (`proxy`) | Inbound call fails with no request reaching your API |

Everything from **Changing it for a different business** onward is local code and config — no
dashboard involved.

### 1. Infrastructure

```bash
cp .env.example .env
docker compose up -d
python -m venv .venv && .venv/Scripts/python -m pip install -r requirements.txt
```

Postgres applies `sql/` on first boot, in filename order. Temporal's UI is at
http://localhost:8233.

If you already have a volume from an earlier version, the files are not re-applied — apply the
newer ones by hand. They are written to be safe to re-run:

```bash
docker compose exec -T postgres psql -U voice -d voice -v ON_ERROR_STOP=1 < sql/003_booking_integrity.sql
```

`003` is what makes double-booking impossible: it adds a maintained `appointments.ends_at` and
an exclusion constraint over it. `004` splits that constraint per provider and adds a second
one per patient, alongside the staff, services, opening hours and closures tables; `005`
rebuilds `free_slots` around them and adds `slot_problem`. They will refuse to apply if the
appointments already in the table overlap each other — resolve those first, which is the point.

### 2. Expose this API over HTTPS

Twilio and ElevenLabs both call *into* this service — tool calls, the post-call webhook, and in
proxy mode the audio socket itself. None of that works against `localhost`, so it needs a public
HTTPS hostname. ngrok is the quickest; any stable tunnel or a real deployment works the same way.

#### 2a. Install and authenticate

```bash
winget install ngrok -s msstore     # or: choco install ngrok / scoop install ngrok
```

ngrok requires a free account. Sign up, copy the authtoken from the dashboard, and store it
once:

```bash
ngrok config add-authtoken <YOUR_AUTHTOKEN>
```

#### 2b. Start the tunnel

```bash
ngrok http 8000
```

Copy the `https://` forwarding hostname **without the scheme** into `PUBLIC_HOST`:

```
PUBLIC_HOST=your-assigned-name.ngrok-free.dev
```

Every ngrok account, free included, gets one auto-assigned **dev domain** that is static — it
does not change when you restart the agent, and `ngrok http 8000` lands on it automatically with
no flag. You only need `--url` to pin a reserved subdomain or your own domain on a paid plan.
(`--domain` is the old name for that flag.) So `PUBLIC_HOST` is normally set once and left alone.

Websockets ride the same endpoint: `ngrok http` carries the `wss://` upgrade that proxy mode's
`/media` socket needs, without any extra configuration.

#### 2c. The request inspector

`http://127.0.0.1:4040` shows every request that came through the tunnel, with full headers and
bodies, and lets you replay them. This is the single most useful debugging tool in this setup —
when a tool call or the post-call webhook misbehaves, look here first to see what was actually
sent and what status went back.

#### 2d. Free-plan limits that actually bite

The browser interstitial does **not** apply to webhooks. It only fronts HTML browser traffic;
programmatic POSTs from Twilio and ElevenLabs pass straight through. (If you ever need to bypass
it by hand, send an `ngrok-skip-browser-warning` header or a non-browser `User-Agent`.)

The data cap is the one to watch, and only in proxy mode:

| Free plan | Limit |
|---|---|
| Data transfer | 1 GB / month |
| HTTP requests | 20,000 / month |
| Rate | 4,000 requests / minute |
| Concurrent agents | 3 |

In **`MODE=direct`** the audio never touches your tunnel — only tool calls and one post-call
webhook per conversation cross it, which is a few KB. The caps are irrelevant.

In **`MODE=proxy`** every audio frame in both directions goes through ngrok. 8 kHz µ-law is
8 KB/s per direction, and it is base64 inside JSON frames, so reckon roughly **1.3 MB per
call-minute** both ways combined. That puts 1 GB at somewhere around **800 minutes of calls a
month**. Fine for development, not a production transport — deploy the service properly before
running proxy mode at volume.

### 3. The ElevenLabs agent

#### 3a. API key

**Developers → API Keys → + Create Key** (or the profile menu → API Keys; direct link
[elevenlabs.io/app/settings/api-keys](https://elevenlabs.io/app/settings/api-keys)). Name it,
create it, and copy it immediately — it is shown **once**. Put it in `.env` as
`ELEVENLABS_API_KEY`.

You need a paid plan for phone calls. The $22/month Creator tier is enough to prove the thing
works, but it only includes around 275 agent minutes — see **Cost** before planning on it.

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
| `tools` | ten webhook tools pointing at this API | with the `x-api-key` header |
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

Whenever `PUBLIC_HOST` *does* change — moving off ngrok, switching machines, a different tunnel
— three things need updating together: `.env`, the Twilio webhook above, and the agent itself via
`scripts/setup_agent.py` (tool URLs are baked into the agent at creation). ngrok's static dev
domain means this is normally a one-time step rather than something you redo each restart.

### 5. Run it

Three long-running processes, each in its own terminal. All three stay in the foreground.

```bash
# 1. tunnel
ngrok http 8000

# 2. API — serves the tools, the post-call webhook, and in proxy mode the media socket
.venv/Scripts/python -m uvicorn app.main:app --port 8000

# 3. Temporal worker — runs the reminder workflow and its activities
.venv/Scripts/python -m app.worker
```

Order does not matter, but the worker needs Temporal up (`docker compose ps`) and the API needs
Postgres. Confirm the API is live and reading the mode you expect:

```bash
curl -s http://127.0.0.1:8000/health
# {"status":"ok","mode":"direct"}
```

Add `--reload` to uvicorn while editing. Do not use it in proxy mode with a call in progress — a
reload drops the media socket mid-conversation.

#### 5a. Book a test appointment

```bash
.venv/Scripts/python scripts/book.py "Ada Lovelace" "+14155551234" "2026-11-05 14:00"
```

It inserts the appointment and starts the reminder workflow, printing both ids.

**Times are UTC.** `book.py` attaches UTC to whatever you type, so `"2026-11-05 14:00"` means
14:00 UTC, not 14:00 where you are. Convert before typing, or edit `scripts/book.py` if you would
rather it assume a local zone.

**To make a call happen right now**, book inside the reminder window. The workflow sleeps until
`starts_at - REMINDER_LEAD_MINUTES`; if that moment has already passed it calls immediately. With
the default 60-minute lead, an appointment 10 minutes out dials straight away — which is how to
test without waiting an hour.

#### 5b. Watch it happen

| Where | What it shows |
|---|---|
| http://localhost:8233 | the workflow: which step it is on, its timers, every activity, and the retry history |
| http://127.0.0.1:4040 | each tool call and the post-call webhook as they arrive, with bodies |
| the worker terminal | activity errors |

In proxy mode you can also follow the conversation live as it happens:

```bash
curl -N https://$PUBLIC_HOST/calls/<conversation_id>/live
```

Server-sent events, one JSON object per turn (`{"role": "user", "text": "..."}`). The
`conversation_id` appears in the `calls` table as soon as the agent socket opens. This endpoint
does not exist in direct mode — that is the trade-off.

#### 5c. Check what was recorded

```bash
docker compose exec postgres psql -U voice -d voice -c "
select c.conversation_id, c.direction, c.attempt, c.successful, c.summary_title,
       a.customer_name, a.status
from calls c left join appointments a on a.id = c.appointment_id
order by c.started_at desc limit 5;"
```

`appointments.status` is the real outcome — `confirmed`, `rescheduled` or `cancelled` means a
tool fired and the workflow stopped calling; `no_response` means it exhausted
`MAX_CALL_ATTEMPTS`. For the transcript of one call:

```bash
docker compose exec postgres psql -U voice -d voice -c "
select role, text from transcript_turns
where conversation_id = '<conversation_id>' order by seq;"
```

#### 5d. Stopping and resetting

```bash
docker compose down      # stop Postgres and Temporal, keep the data
docker compose down -v   # also delete the volume: appointments, calls, transcripts, all of it
```

Ctrl-C the three foreground processes. In-flight workflows survive a worker restart — that is the
point of Temporal — so a reminder scheduled for tomorrow still fires after you stop and start the
worker tonight.

#### 5e. Switching modes later

1. Change `MODE` in `.env`.
2. Re-run `scripts/setup_agent.py` — the audio format differs (`ulaw_8000` for proxy,
   `pcm_16000` for direct) and a mismatch is silence or noise on the call.
3. Repoint the number per **4d**: import it into ElevenLabs for direct, or set the Twilio voice
   webhook for proxy.
4. Restart the API and the worker.

## Changing it for a different business

This is the part you are meant to edit:

- `prompts/reminder.md` — the outbound script. Re-run `scripts/setup_agent.py reminder` after.
- `prompts/receptionist.md` — the inbound script. `scripts/setup_agent.py receptionist`.
- `BUSINESS_NAME` and `VOICE_ID` at the top of `scripts/setup_agent.py`.
- `prompts/caller.md` — the agent that rings *in* during an agent-to-agent call. Only used by
  `scripts/duet.py` and `POST /duet`; nothing uploads it to ElevenLabs.
- `agent/tools.json` — add a tool here and an endpoint in `app/tools.py` to match. This one file
  is the only tool definition: the ElevenLabs agent and the agent-to-agent path both read it.
- The `providers`, `services` and `provider_services` tables — who works there, what they treat,
  how long each treatment takes. Seeded in `sql/004_clinic.sql`; these are rows, not code, so a
  different clinic is an `insert`, not an edit.
- `business_hours` — one row per weekday, so Saturday can close at one. `closures` — one row per
  holiday. Both are read by `free_slots` and `slot_problem`, so changing a row changes what the
  agent offers and what it refuses, together.
- `.env` — `REMINDER_LEAD_MINUTES` (how far ahead to call), `ANSWER_WINDOW_SECONDS` (how long
  to wait for the post-call webhook), `RETRY_GAP_SECONDS`, `MAX_CALL_ATTEMPTS`,
  `SLOT_MINUTES` (the booking grid), `BOOKING_LEAD_MINUTES` (how soon a slot may be offered),
  `SLOTS_PER_DAY` (how many times to offer per day), `CLINIC_TIMEZONE` (the zone opening hours
  are read in), and `DUET_MODEL` / `DUET_BASE_URL` / `DUET_MAX_TURNS` / `DUET_BUSINESS_NAME` /
  `DUET_SILENCE_PROMPTS` for agent-to-agent calls.

Nothing else should need touching to change industry.

## Tests

```bash
.venv/Scripts/python -m pip install -r requirements-dev.txt
.venv/Scripts/python -m pytest
```

76 tests, about 30 seconds. `docker compose up -d` must be running: `tests/test_db.py`,
`tests/test_duet.py` and `tests/test_edge_cases.py` use the real Postgres and
`tests/test_workflow.py` the real Temporal. No
test needs a model, a phone number or an ElevenLabs key. Every test that writes an appointment
books a real free slot under a unique phone number and cancels it afterwards, so the suite is
repeatable against a database that already has bookings in it.

- `tests/test_core.py` — webhook HMAC (valid, tampered, stale, missing), tool auth, TwiML
  parameter escaping, health.
- `tests/test_db.py` — availability only returns business hours, booking a slot removes it from
  availability, the confirm → reschedule → cancel → lookup round trip, and inbound TwiML
  attaching a known caller's appointment.
- `tests/test_duet.py` — the guardrails that stop a model writing nonsense into the appointment
  book (a Sunday, an out-of-hours time, an undialable number, one provider booked twice over),
  that every tool in `agent/tools.json` maps to a real authenticated route, and one whole
  agent-to-agent call driven by a scripted model so it runs in milliseconds rather than minutes.
- `tests/test_edge_cases.py` — the awkward calls: a caller who goes silent and one who comes
  back, a doctor who does not work there, a treatment that needs a specialist, a long treatment
  against closing time, nine ways of saying a date, a retried booking, a patient in two chairs,
  two patients sharing a time with different clinicians, urgent symptoms cutting the call
  short no matter what the model wanted to do next, a spoken label sent where an ISO start
  belonged, and a booking announced that was never made.

Five of these were checked by breaking the code on purpose and confirming the test caught it:
removing the silence counter, letting the model decide about emergencies, swapping the
per-provider exclusion constraint back for the old global one, dropping the false-booking
guard, and making `start` a strict datetime again. All five failed as they should.
- `tests/test_workflow.py` — the reminder stops calling once confirmed, gives up after the
  configured attempts, ends its answer-wait early when the post-call webhook signals, and dials
  exactly once per attempt even when the dial fails, so a retry can never ring a customer twice.
  The retry timings come from `ReminderInput`, so these run with one-second gaps instead of
  thirty minutes.

Two things worth knowing if you extend the workflow: Temporal's default converter cannot
deserialize `SomeDataclass | None`, nor a `datetime` field inside a dataclass. Keep activity
payloads JSON-native — `AppointmentView` carries a `found` flag and an ISO `starts_at` string
for exactly that reason.

## Troubleshooting

Every error string below is one this project actually produces. Start at
`http://127.0.0.1:4040` — most "the agent is broken" reports are a tool call returning 401 or
never arriving at all, and the inspector shows both immediately.

### It will not start

| Symptom | Cause and fix |
|---|---|
| `ValidationError: 7 validation errors` — `public_host Field required` | No `.env`, or you are not in the repo root. Settings reads `.env` from the working directory. Blank values pass; **absent keys do not** — copy `.env.example` and keep every line. |
| `ConnectionRefusedError: [WinError 1225] The remote computer refused the network connection` | Postgres is not up, or `DATABASE_URL` has the wrong port. `docker compose ps`. |
| `failed to resolve reference "docker.io/temporalio/auto-setup:…": not found` | The pinned image tag was pulled from Docker Hub. List current tags and bump `docker-compose.yml`: `curl -s "https://hub.docker.com/v2/repositories/temporalio/auto-setup/tags?page_size=25&ordering=last_updated"` |
| Worker cannot reach Temporal although the container is up | `auto-setup` spends ~30s building its schemas on first boot. `docker compose exec temporal tctl --address temporal:7233 cluster health` should print `SERVING`. |

### The agent cannot use its tools

| Symptom | Cause and fix |
|---|---|
| Agent cannot check availability; `401` on `/tools/…` in the inspector | `TOOL_API_KEY` in `.env` no longer matches what was baked into the agent. Re-run `scripts/setup_agent.py`. |
| No tool calls reach the inspector at all | The agent's tool URLs still point at an older `PUBLIC_HOST`. They are baked in at creation — re-run `scripts/setup_agent.py`. |
| `404 no such appointment` | `appointment_id` never reached the agent. Direct mode passes it in `dynamic_variables`; proxy mode in the Stream `<Parameter>`. Check the request body in the inspector. |
| Agent offers times that are not really free | It answered from the prompt instead of calling `check_availability`. Keep the "never invent availability" instruction when you rewrite prompts. |

### The call connects but behaves wrong

| Symptom | Cause and fix |
|---|---|
| Twilio **error 21215** | Destination country not enabled in geo permissions — see **4c**. |
| Outbound call to an unverified number fails on a trial account | Trial accounts can only call Verified Caller IDs — see **4a**. |
| Generic "you've reached …" greeting instead of "Hi Ada, this is a reminder …" | The `first_message` override is disabled on the agent, so the per-call greeting is dropped with no error. `setup_agent.py` enables it now; re-run it on an agent created before that. |
| Agent reads `{{customer_name}}` out loud | A prompt variable with no default. Add it to `dynamic_variable_placeholders` in `scripts/setup_agent.py`. |
| Silence, static, or chipmunk audio | Audio format mismatch. `ulaw_8000` for proxy, `pcm_16000` for direct. Re-run `scripts/setup_agent.py` after changing `MODE`. |
| `405` on `/twiml/inbound` | The Twilio webhook is set to GET. It must be **POST** — see **4d**. |
| `500` on `/twiml/inbound` | The API cannot reach Postgres; the caller lookup fails. Same fix as the startup row above. |
| Inbound rings but no agent answers, `MODE=direct` | The number has no agent assigned in ElevenLabs, or you also set a Twilio voice webhook that is competing with ElevenLabs. Direct mode wants no Twilio webhook. |

### The reminder never fires

| Symptom | Cause and fix |
|---|---|
| Scheduled time passes and nothing happens | The worker is not running. Durable timers still need a worker polling the task queue to act on them. Check http://localhost:8233 — the workflow will be sitting on a timer with no poller. |
| `WorkflowAlreadyStartedError: Workflow execution already started` | One reminder per appointment, by design: the id is `reminder-{appointment_id}`. Terminate the existing one in the Temporal UI, or book a new appointment. |
| Call arrives hours off | `book.py` attaches **UTC** to whatever you typed — see **5a**. |
| Keeps calling after the customer confirmed | The post-call webhook is not arriving, so the workflow never learns the call ended. Look for a POST to `/webhooks/elevenlabs/post-call` in the inspector; a `401` there means `ELEVENLABS_WEBHOOK_SECRET` is wrong or blank. |
| Marked `no_response` even though they answered | The outcome is read from `appointments.status`, not from the transcript — so the agent never called `confirm_appointment`. Check the transcript and tighten the prompt's instruction to call the tool. |

### Extending the workflow

Temporal's default payload converter is stricter than it looks, and both of these fail as an
endless retry loop rather than a clean error — the workflow simply never progresses while the
worker terminal repeats `Failed activation on workflow`.

| Error in the worker log | Fix |
|---|---|
| `RuntimeError: Failed decoding arguments` caused by `Failed converting to app.workflows.X \| None` | No `Dataclass \| None` across an activity boundary. Return the dataclass with a `found: bool` flag, as `AppointmentView` does. |
| `Failed converting field starts_at on dataclass` / `Unserializable type during conversion: <class 'datetime.datetime'>` | No `datetime` fields inside an activity payload. Pass ISO strings and parse in the workflow. |

When a workflow is stuck, the first traceback in the worker terminal is the real error; every
line after it is the same failure retrying.

## Security notes

- Every tool endpoint requires `x-api-key`, compared in constant time, and so do
  `POST /duet` and `POST /appointments/{id}/schedule-reminder`. Without that the agent's tools
  are an open write API on your appointment book, and anyone who finds the tunnel can make it
  place phone calls.
- The appointment book is defended in the database, not in the prompt. `appointments` carries an
  exclusion constraint over `tstzrange(starts_at, ends_at)` for active appointments, so two
  overlapping bookings cannot exist however they are attempted — a race between two callers
  included. The constraints are per provider and per patient, so parallel chairs are allowed
  but nobody is ever in two of them. `book_appointment` and `reschedule_appointment`
  additionally refuse any time `slot_problem` names a reason for, and refuse a phone number
  that could not be dialled.
- The post-call webhook verifies the ElevenLabs HMAC (`t=…,v0=…` over `"{t}.{body}"`) and
  rejects anything older than 30 minutes. Unsigned requests are refused, so the signing secret
  is not optional.
- `.env` is gitignored. Keep it that way; it holds two sets of telephony credentials that can
  spend money.
- Prompts instruct the agent never to invent availability and never to answer outside
  scheduling. Keep those lines when you rewrite them — they are what stops a caller talking the
  agent into a commitment you cannot honour.
