"""Twilio TwiML for proxy mode, plus the ElevenLabs post-call webhook used by both modes."""

import json
import logging

from fastapi import APIRouter, HTTPException, Request, Response
from twilio.twiml.voice_response import VoiceResponse

from . import db, elevenlabs, workflows
from .config import settings

log = logging.getLogger(__name__)

twiml_router = APIRouter(prefix="/twiml")
webhook_router = APIRouter(prefix="/webhooks")

PASSTHROUGH_PARAMETERS = ("appointment_id", "customer_name", "appointment_time", "first_message", "attempt")


def _stream_response(direction: str, parameters: dict[str, str]) -> Response:
    response = VoiceResponse()
    connect = response.connect()
    stream = connect.stream(url=f"wss://{settings().public_host}/media")
    stream.parameter(name="direction", value=direction)
    for name, value in parameters.items():
        stream.parameter(name=name, value=value)
    return Response(content=str(response), media_type="text/xml")


@twiml_router.post("/inbound")
async def inbound(request: Request) -> Response:
    form = await request.form()
    caller = str(form.get("From", ""))
    appointment = await db.find_appointment_by_phone(caller) if caller else None
    parameters = {}
    if appointment:
        parameters = {
            "appointment_id": str(appointment["id"]),
            "customer_name": appointment["customer_name"],
            "appointment_time": appointment["starts_at"].isoformat(),
        }
    return _stream_response("inbound", parameters)


@twiml_router.post("/outbound")
async def outbound(request: Request) -> Response:
    parameters = {
        key: value
        for key, value in request.query_params.items()
        if key in PASSTHROUGH_PARAMETERS
    }
    return _stream_response("outbound", parameters)


@webhook_router.post("/elevenlabs/post-call")
async def post_call(request: Request) -> dict[str, str]:
    raw = await request.body()
    if not elevenlabs.verify_signature(raw, request.headers.get("elevenlabs-signature")):
        raise HTTPException(status_code=401, detail="bad signature")

    event = json.loads(raw)
    if event.get("type") != "post_call_transcription":
        return {"status": "ignored"}

    data = event.get("data") or {}
    conversation_id = data.get("conversation_id")
    if not conversation_id:
        raise HTTPException(status_code=400, detail="missing conversation_id")

    client_data = data.get("conversation_initiation_client_data") or {}
    variables = client_data.get("dynamic_variables") or {}
    raw_appointment_id = variables.get("appointment_id")
    appointment_id = int(raw_appointment_id) if raw_appointment_id else None

    await db.record_call(
        conversation_id=conversation_id,
        direction="outbound" if appointment_id else "inbound",
        appointment_id=appointment_id,
    )

    for index, turn in enumerate(data.get("transcript") or []):
        role = "agent" if turn.get("role") == "agent" else "user"
        message = turn.get("message")
        if message:
            await db.add_turn(conversation_id, role, index, message)

    await db.finish_call(conversation_id, data.get("metadata") or {}, data.get("analysis") or {})

    if appointment_id is None:
        appointment_id = await db.appointment_for_conversation(conversation_id)
    if appointment_id is not None:
        await workflows.signal_call_finished(appointment_id, conversation_id)

    return {"status": "stored"}
