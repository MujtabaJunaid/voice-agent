"""Agent-to-agent calls: a caller agent books against the receptionist agent, with no human on either end.

The receptionist side is the same prompt, the same webhook tools and the same database the
telephone path uses — only the transport differs, so a duet exercises the whole booking flow
without a phone number, a tunnel or an ElevenLabs account. Both brains run on a local model.
"""

import json
import logging
import pathlib
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import httpx

from . import db
from .config import settings
from .tools import EMERGENCY

log = logging.getLogger(__name__)

ROOT = pathlib.Path(__file__).resolve().parents[1]
CALLER = "user"
RECEPTIONIST = "agent"
HANG_UP = "hang_up"
MAX_TOOL_ROUNDS = 3

CLAIMS_BOOKED = re.compile(
    r"\b(i(?:'ve| have)?\s+(?:booked|scheduled|got you (?:in|down))|"
    r"you(?:'re| are)\s+(?:booked|all set|confirmed)|"
    r"that(?:'s| is)\s+(?:booked|confirmed|all set)|"
    r"your appointment (?:is|has been)\s+(?:booked|confirmed|set))\b",
    re.I,
)
NOT_BOOKED_YET = (
    "Sorry, I have not got that in the diary yet. Let me take the details and do it properly."
)

HANG_UP_TOOL = {
    "type": "function",
    "function": {
        "name": HANG_UP,
        "description": "End the call. Call this once the booked time has been stated back to you, "
        "or if the clinic cannot help at all.",
        "parameters": {
            "type": "object",
            "properties": {
                "outcome": {
                    "type": "string",
                    "description": "What the call achieved, in a few words.",
                }
            },
            "required": ["outcome"],
        },
    },
}


@dataclass
class Turn:
    role: str
    speaker: str
    text: str


@dataclass
class ToolCall:
    name: str
    arguments: dict[str, Any]
    result: dict[str, Any]


@dataclass
class DuetResult:
    conversation_id: str
    turns: list[Turn] = field(default_factory=list)
    tool_calls: list[ToolCall] = field(default_factory=list)
    appointment_id: int | None = None
    outcome: str = "unfinished"
    silences: int = 0
    escalated: bool = False
    false_claims: int = 0
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    ended_at: datetime | None = None

    @property
    def duration_seconds(self) -> int:
        end = self.ended_at or datetime.now(timezone.utc)
        return int((end - self.started_at).total_seconds())


def render(name: str, **values: str) -> str:
    text = (ROOT / "prompts" / f"{name}.md").read_text(encoding="utf-8")
    replacements = {"business_name": settings().duet_business_name, **values}
    for key, value in replacements.items():
        text = text.replace(f"{{{{{key}}}}}", value)
    return text


def webhook_tools() -> tuple[list[dict[str, Any]], dict[str, dict[str, str]]]:
    specs = json.loads((ROOT / "agent" / "tools.json").read_text(encoding="utf-8"))
    tools: list[dict[str, Any]] = []
    routes: dict[str, dict[str, str]] = {}
    for spec in specs:
        schema = spec["api_schema"]
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": spec["name"],
                    "description": spec["description"],
                    "parameters": schema["request_body_schema"],
                },
            }
        )
        routes[spec["name"]] = {
            "path": "/" + schema["url"].split("/", 3)[3],
            "key": settings().tool_api_key,
        }
    return tools, routes


def local_api() -> httpx.AsyncClient:
    from .main import app

    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://duet", timeout=30
    )


class Brain:
    def __init__(self, system: str) -> None:
        self.messages: list[dict[str, Any]] = [{"role": "system", "content": system}]

    def hear(self, text: str) -> None:
        self.messages.append({"role": "user", "content": text})

    def said(self, text: str) -> None:
        self.messages.append({"role": "assistant", "content": text})

    async def think(
        self, model: httpx.AsyncClient, tools: list[dict[str, Any]]
    ) -> tuple[str, list[dict[str, Any]]]:
        config = settings()
        response = await model.post(
            f"{config.duet_base_url}/api/chat",
            json={
                "model": config.duet_model,
                "messages": self.messages,
                "tools": tools,
                "stream": False,
                "options": {"temperature": 0.3, "num_ctx": 8192},
            },
            timeout=300,
        )
        response.raise_for_status()
        message = response.json()["message"]
        return (message.get("content") or "").strip(), message.get("tool_calls") or []


async def _run_tool(
    api: httpx.AsyncClient, routes: dict[str, dict[str, str]], name: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    route = routes.get(name)
    if route is None:
        return {"error": f"no such tool: {name}"}
    response = await api.post(
        route["path"], json=arguments, headers={"x-api-key": route["key"]}
    )
    if response.status_code >= 400:
        return {"error": response.text, "status": response.status_code}
    return response.json()


async def _receptionist_turn(
    brain: Brain,
    model: httpx.AsyncClient,
    api: httpx.AsyncClient,
    tools: list[dict[str, Any]],
    routes: dict[str, dict[str, str]],
    result: DuetResult,
) -> str:
    for _ in range(MAX_TOOL_ROUNDS):
        text, calls = await brain.think(model, tools)
        if not calls:
            return text or "Sorry, could you say that again?"
        brain.messages.append({"role": "assistant", "content": text, "tool_calls": calls})
        for call in calls:
            function = call["function"]
            name = function["name"]
            arguments = function.get("arguments") or {}
            if isinstance(arguments, str):
                arguments = json.loads(arguments)
            payload = await _run_tool(api, routes, name, arguments)
            result.tool_calls.append(ToolCall(name, arguments, payload))
            if payload.get("appointment_id"):
                result.appointment_id = int(payload["appointment_id"])
            log.info("receptionist called %s -> %s", name, payload)
            brain.messages.append(
                {"role": "tool", "tool_name": name, "content": json.dumps(payload)}
            )
    text, _ = await brain.think(model, [])
    return text or "Let me get someone to call you back about that."


async def run(
    goal: str,
    caller_name: str,
    caller_phone: str,
    api: httpx.AsyncClient | None = None,
    max_turns: int | None = None,
    model: httpx.AsyncClient | None = None,
) -> DuetResult:
    config = settings()
    owns_api = api is None
    api = api or local_api()
    owns_model = model is None
    model = model or httpx.AsyncClient(timeout=300)
    tools, routes = webhook_tools()
    now = datetime.now(timezone.utc)
    clock = f"\n\nRight now it is {now:%A %d %B %Y, %H:%M} UTC. All times are UTC, ISO 8601."

    receptionist = Brain(render("receptionist") + clock)
    caller = Brain(
        render("caller", caller_name=caller_name, caller_phone=caller_phone, goal=goal) + clock
    )
    result = DuetResult(conversation_id=f"duet_{uuid.uuid4().hex[:16]}", started_at=now)

    try:
        opening = f"Hi, you've reached {config.duet_business_name}. How can I help?"
        result.turns.append(Turn(RECEPTIONIST, config.duet_business_name, opening))
        log.info("[%s] %s", config.duet_business_name, opening)
        receptionist.said(opening)
        caller.hear(opening)

        def say(reply: str) -> None:
            result.turns.append(Turn(RECEPTIONIST, config.duet_business_name, reply))
            log.info("[%s] %s", config.duet_business_name, reply)
            receptionist.said(reply)
            caller.hear(reply)

        for _ in range(max_turns or config.duet_max_turns):
            may_hang_up = result.appointment_id is not None
            text, calls = await caller.think(model, [HANG_UP_TOOL] if may_hang_up else [])
            hung_up = next((c for c in calls if c["function"]["name"] == HANG_UP), None)

            if not text and hung_up is None:
                result.silences += 1
                log.info("silence %s from the caller", result.silences)
                if result.silences >= config.duet_silence_prompts:
                    result.outcome = "caller went quiet, line closed"
                    say("I can't hear anything there, so I'll let you go. Do call us back.")
                    break
                say("Are you still there?")
                continue

            if text:
                result.silences = 0
                result.turns.append(Turn(CALLER, caller_name, text))
                log.info("[%s] %s", caller_name, text)
                caller.said(text)
                receptionist.hear(text)

            if hung_up is not None:
                arguments = hung_up["function"].get("arguments") or {}
                if isinstance(arguments, str):
                    arguments = json.loads(arguments)
                result.outcome = str(arguments.get("outcome") or "caller hung up")
                break

            if EMERGENCY.search(text):
                payload = await _run_tool(
                    api, routes, "escalate_emergency", {"summary": text[:200]}
                )
                result.tool_calls.append(
                    ToolCall("escalate_emergency", {"summary": text[:200]}, payload)
                )
                result.escalated = True
                result.outcome = "urgent symptoms, caller sent to emergency care"
                say(payload.get("say") or "This sounds urgent, please seek care now.")
                break

            reply = await _receptionist_turn(receptionist, model, api, tools, routes, result)
            if result.appointment_id is None and CLAIMS_BOOKED.search(reply):
                log.warning("receptionist claimed a booking that does not exist: %r", reply)
                result.false_claims += 1
                reply = NOT_BOOKED_YET
            say(reply)
        else:
            result.outcome = "ran out of turns"
    finally:
        if owns_model:
            await model.aclose()
        if owns_api:
            await api.aclose()

    result.ended_at = datetime.now(timezone.utc)
    await store(result)
    return result


async def store(result: DuetResult) -> None:
    booked = any(
        call.name in ("book_appointment", "reschedule_appointment", "confirm_appointment")
        and call.result.get("status") not in (None, "slot_taken")
        for call in result.tool_calls
    )
    await db.record_call(
        conversation_id=result.conversation_id,
        direction="inbound",
        appointment_id=result.appointment_id,
        attempt=1,
        mode="duet",
    )
    await db.replace_transcript(
        result.conversation_id, [(turn.role, turn.text) for turn in result.turns]
    )
    await db.finish_call(
        result.conversation_id,
        {"call_duration_secs": result.duration_seconds},
        {
            "call_successful": "success" if booked else "failure",
            "call_summary_title": result.outcome,
        },
    )
