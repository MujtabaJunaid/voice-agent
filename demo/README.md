# A recorded agent-to-agent booking call

One real call, recorded as it ran. No human spoke on either end and no telephony was involved:
a caller agent rings the clinic on a customer's behalf, the receptionist agent answers with the
same prompt and the same webhook tools the phone path uses, and the booking lands in Postgres.

[![An agent-to-agent booking call](duet-call.gif)](https://github.com/MujtabaJunaid/voice-agent/blob/main/demo/duet-call.mp4)

The GIF is silent. **▶ [Play it with sound](https://github.com/MujtabaJunaid/voice-agent/blob/main/demo/duet-call.mp4)** ·
[audio only](https://github.com/MujtabaJunaid/voice-agent/blob/main/demo/duet-call.mp3)

| File | What it is |
|---|---|
| `duet-call.mp4` | The call with the words on screen and sound — the one to watch |
| `duet-call.gif` | The same thing without sound, so it plays inline on GitHub |
| `duet-call.mp3` | Audio only. A different voice for each agent |
| `duet-transcript.md` | Every turn, every tool call and its result, and the rows left in Postgres |
| `duet-transcript.json` | The same thing for diffing one run against another |
| `duet-stored.png` | The rows the call wrote to Postgres |
| `tests-passing.png` | The suite covering the flow and its guardrails |

![The rows the call wrote to Postgres](duet-stored.png)

![pytest, 29 passing](tests-passing.png)

Both agents are `llama3.2:3b` running locally through Ollama, so the call cost nothing and
needed no API key. That model is far weaker than one that would answer a real phone, which is
why it is worth watching: the transcript shows it reaching for a placeholder phone number, being
refused by the API, and having to ask the caller for a real one. The guardrails that caught it
live in the tool layer and the database schema, not in the prompt, so they hold regardless of
what is driving the conversation.

Regenerate with:

```bash
.venv/Scripts/python scripts/duet.py
```

Each run is a fresh conversation, so the wording changes. `--goal`, `--name` and `--phone`
change what the caller wants. The repository root README explains the flow under
**Agent-to-agent calls**.
