"""Environment-backed settings; MODE selects the direct or proxy call path."""

from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    mode: Literal["direct", "proxy"] = "direct"
    public_host: str

    elevenlabs_api_key: str
    elevenlabs_agent_id: str
    elevenlabs_phone_number_id: str = ""
    elevenlabs_webhook_secret: str = ""

    twilio_account_sid: str
    twilio_auth_token: str
    twilio_phone_number: str = ""

    database_url: str

    temporal_address: str = "localhost:7233"
    temporal_namespace: str = "default"
    temporal_task_queue: str = "voice-agent"

    tool_api_key: str
    reminder_lead_minutes: int = 60
    answer_window_seconds: int = 600
    retry_gap_seconds: int = 1800
    max_call_attempts: int = 3


@lru_cache
def settings() -> Settings:
    return Settings()
