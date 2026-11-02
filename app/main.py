"""FastAPI entrypoint; proxy mode additionally mounts the TwiML and media-bridge routes."""

import logging
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI

from . import db, telephony, tools, workflows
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


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "mode": settings().mode}


@app.post("/appointments/{appointment_id}/schedule-reminder")
async def schedule_reminder(appointment_id: int) -> dict[str, str]:
    return {"workflow_id": await workflows.start_reminder(appointment_id)}
