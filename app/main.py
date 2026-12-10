"""FastAPI entrypoint; proxy mode additionally mounts the TwiML and media-bridge routes."""

import logging
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from fastapi import Depends, FastAPI
from pydantic import BaseModel, Field

from . import db, duet, telephony, tools, workflows
from .config import settings


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    logging.basicConfig(level=logging.INFO)
    await db.connect()
    yield
    await db.disconnect()


app = FastAPI(title="voice-agent", lifespan=lifespan)
app.include_router(tools.router)
app.include_router(telephony.webhook_router)

if settings().mode == "proxy":
    from . import bridge

    app.include_router(telephony.twiml_router)
    app.include_router(bridge.router)


class DuetRequest(BaseModel):
    goal: str = Field(min_length=1, max_length=2000)
    caller_name: str = Field(min_length=1, max_length=120)
    caller_phone: str = Field(min_length=3, max_length=32)
    max_turns: int | None = Field(default=None, ge=1, le=40)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "mode": settings().mode}


@app.post("/appointments/{appointment_id}/schedule-reminder", dependencies=[Depends(tools.require_key)])
async def schedule_reminder(appointment_id: int) -> dict[str, str]:
    return {"workflow_id": await workflows.start_reminder(appointment_id)}


@app.post("/duet", dependencies=[Depends(tools.require_key)])
async def run_duet(payload: DuetRequest) -> dict[str, Any]:
    result = await duet.run(
        goal=payload.goal,
        caller_name=payload.caller_name,
        caller_phone=payload.caller_phone,
        max_turns=payload.max_turns,
    )
    return {
        "conversation_id": result.conversation_id,
        "outcome": result.outcome,
        "appointment_id": result.appointment_id,
        "duration_seconds": result.duration_seconds,
        "turns": [
            {"role": turn.role, "speaker": turn.speaker, "text": turn.text}
            for turn in result.turns
        ],
        "tool_calls": [
            {"name": call.name, "arguments": call.arguments, "result": call.result}
            for call in result.tool_calls
        ],
    }
