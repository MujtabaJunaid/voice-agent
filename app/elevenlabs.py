"""ElevenLabs Agents client: signed socket URLs, native outbound calls, webhook verification."""

import hashlib
import hmac
import time
from functools import lru_cache
from typing import Any

from elevenlabs.client import AsyncElevenLabs

from .config import settings

SIGNATURE_TOLERANCE_SECONDS = 30 * 60


@lru_cache
def client() -> AsyncElevenLabs:
    return AsyncElevenLabs(api_key=settings().elevenlabs_api_key)


def initiation_data(first_message: str, variables: dict[str, Any]) -> dict[str, Any]:
    return {
        "conversation_config_override": {"agent": {"first_message": first_message}},
        "dynamic_variables": {k: str(v) for k, v in variables.items()},
    }


async def signed_url() -> str:
    response = await client().conversational_ai.conversations.get_signed_url(
        agent_id=settings().elevenlabs_agent_id
    )
    return response.signed_url


async def place_direct_call(
    to_number: str, first_message: str, variables: dict[str, Any]
) -> tuple[str, str]:
    config = settings()
    response = await client().conversational_ai.twilio.outbound_call(
        agent_id=config.elevenlabs_agent_id,
        agent_phone_number_id=config.elevenlabs_phone_number_id,
        to_number=to_number,
        call_recording_enabled=True,
        conversation_initiation_client_data=initiation_data(first_message, variables),
        telephony_call_config={
            "ringing_timeout_secs": 45,
            "twilio_machine_detection": {
                "mode": "enable",
                "actions": [{"action": "hang_up", "answered_by": ["machine_start", "fax"]}],
            },
        },
    )
    return response.conversation_id, response.call_sid


def verify_signature(raw_body: bytes, header: str | None) -> bool:
    secret = settings().elevenlabs_webhook_secret
    if not secret or not header:
        return False
    parts = dict(piece.split("=", 1) for piece in header.split(",") if "=" in piece)
    timestamp, digest = parts.get("t"), parts.get("v0")
    if not timestamp or not digest:
        return False
    try:
        age = abs(time.time() - int(timestamp))
        signed = f"{timestamp}.{raw_body.decode()}".encode()
    except (ValueError, UnicodeDecodeError):
        return False
    if age > SIGNATURE_TOLERANCE_SECONDS:
        return False
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, digest)
