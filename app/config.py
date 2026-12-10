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

    slot_minutes: int = 30
    booking_lead_minutes: int = 120
    slots_per_day: int = 2
    clinic_timezone: str = "Europe/London"

    duet_base_url: str = "http://localhost:11434"
    duet_model: str = "llama3.2:3b"
    duet_max_turns: int = 14
    duet_business_name: str = "Northside Dental"
    duet_silence_prompts: int = 2


@lru_cache
def settings() -> Settings:
    return Settings()
