"""Push prompts/ and agent/tools.json into ElevenLabs. Re-run after every prompt edit."""

import asyncio
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app.config import settings  # noqa: E402
from app.elevenlabs import client  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[1]
BUSINESS_NAME = "Northside Dental"
VOICE_ID = "21m00Tcm4TlvDq8ikWAM"


def render(path: pathlib.Path) -> str:
    config = settings()
    return (
        path.read_text(encoding="utf-8")
        .replace("{{PUBLIC_HOST}}", config.public_host)
        .replace("{{TOOL_API_KEY}}", config.tool_api_key)
        .replace("{{business_name}}", BUSINESS_NAME)
    )


def conversation_config(prompt: str, tools: list[dict]) -> dict:
    config = settings()
    audio_format = "ulaw_8000" if config.mode == "proxy" else "pcm_16000"
    return {
        "agent": {
            "language": "en",
            "first_message": f"Hi, you've reached {BUSINESS_NAME}. How can I help?",
            "prompt": {"prompt": prompt, "llm": "claude-sonnet-5", "tools": tools},
            "dynamic_variables": {
                "dynamic_variable_placeholders": {
                    "customer_name": "there",
                    "appointment_time": "your upcoming appointment",
                    "appointment_id": "",
                }
            },
        },
        "tts": {"voice_id": VOICE_ID, "agent_output_audio_format": audio_format},
        "asr": {"user_input_audio_format": audio_format},
        "turn": {"turn_timeout": 7},
        "conversation": {"max_duration_seconds": 600},
    }


def platform_settings() -> dict:
    return {
        "overrides": {
            "conversation_config_override": {"agent": {"first_message": True}}
        }
    }


async def main() -> None:
    config = settings()
    which = sys.argv[1] if len(sys.argv) > 1 else "reminder"
    prompt = render(ROOT / "prompts" / f"{which}.md")
    tools = json.loads(render(ROOT / "agent" / "tools.json"))
    body = conversation_config(prompt, tools)

    agents = client().conversational_ai.agents
    if config.elevenlabs_agent_id:
        await agents.update(
            agent_id=config.elevenlabs_agent_id,
            conversation_config=body,
            platform_settings=platform_settings(),
        )
        print(f"updated agent {config.elevenlabs_agent_id} from prompts/{which}.md")
        return

    created = await agents.create(
        name=f"{BUSINESS_NAME} {which}",
        conversation_config=body,
        platform_settings=platform_settings(),
    )
    print(f"created agent {created.agent_id} — put this in ELEVENLABS_AGENT_ID")


if __name__ == "__main__":
    asyncio.run(main())
