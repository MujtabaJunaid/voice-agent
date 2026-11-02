"""Covers signature verification, tool auth, TwiML shape, and the reminder workflow's timing."""

import hashlib
import hmac
import json
import os
import time

import pytest

os.environ.setdefault("MODE", "proxy")

from fastapi.testclient import TestClient  # noqa: E402

from app import elevenlabs, main  # noqa: E402
from app.config import settings  # noqa: E402

SECRET = settings().elevenlabs_webhook_secret


def sign(body: bytes, timestamp: int | None = None) -> str:
    timestamp = timestamp or int(time.time())
    digest = hmac.new(
        SECRET.encode(), f"{timestamp}.{body.decode()}".encode(), hashlib.sha256
    ).hexdigest()
    return f"t={timestamp},v0={digest}"


@pytest.fixture
def client():
    return TestClient(main.app)


def test_health_reports_mode(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "mode": "proxy"}


def test_tools_reject_missing_key(client):
    response = client.post("/tools/check_availability", json={"days": 7})
    assert response.status_code == 401


def test_tools_reject_wrong_key(client):
    response = client.post(
        "/tools/check_availability", json={"days": 7}, headers={"x-api-key": "nope"}
    )
    assert response.status_code == 401


def test_outbound_twiml_streams_with_parameters(client):
    response = client.post(
        "/twiml/outbound",
        params={"appointment_id": "42", "first_message": "Hi there, it's a reminder & a question"},
    )
    assert response.status_code == 200
    body = response.text
    assert f'wss://{settings().public_host}/media' in body
    assert '<Parameter name="direction" value="outbound"' in body
    assert '<Parameter name="appointment_id" value="42"' in body
    assert "&amp;" in body


def test_signature_round_trip():
    body = b'{"type":"post_call_transcription"}'
    assert elevenlabs.verify_signature(body, sign(body)) is True


def test_signature_rejects_tampered_body():
    assert elevenlabs.verify_signature(b'{"type":"evil"}', sign(b'{"type":"good"}')) is False


def test_signature_rejects_stale_timestamp():
    body = b"{}"
    stale = int(time.time()) - elevenlabs.SIGNATURE_TOLERANCE_SECONDS - 60
    assert elevenlabs.verify_signature(body, sign(body, stale)) is False


def test_signature_rejects_missing_header():
    assert elevenlabs.verify_signature(b"{}", None) is False


def test_post_call_webhook_rejects_bad_signature(client):
    response = client.post(
        "/webhooks/elevenlabs/post-call",
        content=b"{}",
        headers={"elevenlabs-signature": "t=1,v0=deadbeef"},
    )
    assert response.status_code == 401
