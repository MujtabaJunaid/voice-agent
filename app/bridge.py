"""Proxy mode: relay audio between a Twilio media stream and an ElevenLabs agent socket.

Seeing every frame is what buys live transcription, and what costs the extra latency.
"""

import asyncio
import json
import logging
from typing import Any, AsyncIterator

import websockets
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse

from . import db, elevenlabs

log = logging.getLogger(__name__)
router = APIRouter()

KEEPALIVE_SECONDS = 15

_listeners: dict[str, set[asyncio.Queue]] = {}


def publish(conversation_id: str, event: dict[str, Any]) -> None:
    for queue in list(_listeners.get(conversation_id, ())):
        queue.put_nowait(event)


async def _await_start(twilio_ws: WebSocket) -> dict[str, Any]:
    while True:
        frame = json.loads(await twilio_ws.receive_text())
        if frame.get("event") == "start":
            return frame["start"]


async def _caller_to_agent(twilio_ws: WebSocket, agent_ws: Any) -> None:
    while True:
        frame = json.loads(await twilio_ws.receive_text())
        event = frame.get("event")
        if event == "media":
            await agent_ws.send(json.dumps({"user_audio_chunk": frame["media"]["payload"]}))
        elif event == "stop":
            return


async def _agent_to_caller(
    twilio_ws: WebSocket, agent_ws: Any, stream_sid: str, state: dict[str, Any]
) -> None:
    async for raw in agent_ws:
        message = json.loads(raw)
        kind = message.get("type")

        if kind == "audio":
            payload = message["audio_event"]["audio_base_64"]
            await twilio_ws.send_text(
                json.dumps({"event": "media", "streamSid": stream_sid, "media": {"payload": payload}})
            )

        elif kind == "interruption":
            await twilio_ws.send_text(json.dumps({"event": "clear", "streamSid": stream_sid}))

        elif kind == "ping":
            await agent_ws.send(
                json.dumps({"type": "pong", "event_id": message["ping_event"]["event_id"]})
            )

        elif kind == "conversation_initiation_metadata":
            state["conversation_id"] = message["conversation_initiation_metadata_event"][
                "conversation_id"
            ]
            await db.record_call(
                conversation_id=state["conversation_id"],
                direction=state["direction"],
                appointment_id=state["appointment_id"],
                call_sid=state["call_sid"],
                attempt=state["attempt"],
            )

        elif kind in ("user_transcript", "agent_response"):
            if kind == "user_transcript":
                role = "user"
                text = message["user_transcription_event"]["user_transcript"]
            else:
                role = "agent"
                text = message["agent_response_event"]["agent_response"]
            conversation_id = state.get("conversation_id")
            if conversation_id and text:
                await db.add_turn(conversation_id, role, state["seq"], text)
                publish(conversation_id, {"role": role, "text": text})
                state["seq"] += 1


@router.websocket("/media")
async def media(twilio_ws: WebSocket) -> None:
    await twilio_ws.accept()
    start = await _await_start(twilio_ws)
    parameters = start.get("customParameters") or {}
    appointment_id = parameters.get("appointment_id")

    state: dict[str, Any] = {
        "conversation_id": None,
        "call_sid": start.get("callSid"),
        "appointment_id": int(appointment_id) if appointment_id else None,
        "attempt": int(parameters.get("attempt", 1)),
        "direction": parameters.get("direction", "inbound"),
        "seq": 0,
    }

    variables = {
        key: value
        for key, value in parameters.items()
        if key not in ("first_message", "direction", "attempt")
    }
    first_message = parameters.get("first_message", "")

    async with websockets.connect(await elevenlabs.signed_url()) as agent_ws:
        await agent_ws.send(
            json.dumps(
                {
                    "type": "conversation_initiation_client_data",
                    **elevenlabs.initiation_data(first_message, variables),
                }
            )
        )
        tasks = [
            asyncio.create_task(_caller_to_agent(twilio_ws, agent_ws)),
            asyncio.create_task(_agent_to_caller(twilio_ws, agent_ws, start["streamSid"], state)),
        ]
        try:
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            for task in done:
                task.result()
        except WebSocketDisconnect:
            log.info("caller hung up on conversation %s", state.get("conversation_id"))
        finally:
            for task in tasks:
                task.cancel()


@router.get("/calls/{conversation_id}/live")
async def live(conversation_id: str) -> StreamingResponse:
    queue: asyncio.Queue = asyncio.Queue()
    _listeners.setdefault(conversation_id, set()).add(queue)

    async def stream() -> AsyncIterator[str]:
        try:
            for turn in await db.transcript(conversation_id):
                yield f"data: {json.dumps(turn)}\n\n"
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=KEEPALIVE_SECONDS)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                yield f"data: {json.dumps(event)}\n\n"
        finally:
            listeners = _listeners.get(conversation_id)
            if listeners is not None:
                listeners.discard(queue)
                if not listeners:
                    _listeners.pop(conversation_id, None)

    return StreamingResponse(stream(), media_type="text/event-stream")
