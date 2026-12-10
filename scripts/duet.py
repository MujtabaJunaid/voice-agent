"""Run an agent-to-agent booking call and record it: scripts/duet.py --goal "book a cleaning".

Two agents talk to each other with no human on either end: one calls on behalf of a customer,
the other is the clinic receptionist with the real webhook tools. Writes the transcript, an MP3
of the two voices, an MP4, and a silent GIF of it for READMEs, into demo/. The recording needs
Windows SAPI and ffmpeg; without either the transcript is still written and the booking still
lands in Postgres.
"""

import argparse
import asyncio
import json
import logging
import pathlib
import shutil
import subprocess
import sys
import tempfile
import textwrap
import wave

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app import db, duet  # noqa: E402
from app.config import settings  # noqa: E402

RECEPTIONIST_VOICE = "Microsoft Zira Desktop"
CALLER_VOICE = "Microsoft David Desktop"
GAP_SECONDS = 0.4
FRAME_SIZE = (1280, 720)
WRAP_COLUMNS = 44
GIF_WIDTH = 760
GIF_FPS = 6

SPEAK_SCRIPT = """param([string]$Plan)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$items = Get-Content -Path $Plan -Raw -Encoding UTF8 | ConvertFrom-Json
$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
foreach ($item in $items) {
    $synth.SelectVoice($item.voice)
    $synth.Rate = $item.rate
    $synth.SetOutputToWaveFile($item.path)
    $synth.Speak($item.text)
}
$synth.SetOutputToNull()
$synth.Dispose()
"""

DEFAULT_GOAL = (
    "Book a new 30 minute dental cleaning. You want a weekday morning, as early next week as "
    "possible."
)


def ffmpeg() -> str | None:
    return shutil.which("ffmpeg")


def powershell() -> str | None:
    return shutil.which("powershell") or shutil.which("pwsh")


def synthesise(turns: list[duet.Turn], workspace: pathlib.Path) -> list[pathlib.Path] | None:
    shell = powershell()
    if shell is None:
        return None
    paths = [workspace / f"turn_{index:03d}.wav" for index in range(len(turns))]
    plan = [
        {
            "voice": RECEPTIONIST_VOICE if turn.role == duet.RECEPTIONIST else CALLER_VOICE,
            "rate": 1 if turn.role == duet.RECEPTIONIST else 0,
            "text": turn.text,
            "path": str(path),
        }
        for turn, path in zip(turns, paths)
    ]
    plan_file = workspace / "plan.json"
    plan_file.write_text(json.dumps(plan), encoding="utf-8")
    script = workspace / "speak.ps1"
    script.write_text(SPEAK_SCRIPT, encoding="utf-8")

    done = subprocess.run(
        [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script),
         "-Plan", str(plan_file)],
        capture_output=True,
        text=True,
    )
    if done.returncode != 0 or not all(path.exists() for path in paths):
        logging.warning("speech synthesis failed: %s", (done.stderr or "").strip()[:400])
        return None
    return paths


def wav_seconds(path: pathlib.Path) -> float:
    with wave.open(str(path)) as handle:
        return handle.getnframes() / float(handle.getframerate())


def wav_format(path: pathlib.Path) -> tuple[int, int]:
    with wave.open(str(path)) as handle:
        return handle.getframerate(), handle.getnchannels()


def join_audio(clips: list[pathlib.Path], workspace: pathlib.Path, target: pathlib.Path) -> bool:
    tool = ffmpeg()
    if tool is None:
        return False
    rate, channels = wav_format(clips[0])
    gap = workspace / "gap.wav"
    silence = subprocess.run(
        [tool, "-y", "-f", "lavfi", "-i",
         f"anullsrc=r={rate}:cl={'mono' if channels == 1 else 'stereo'}",
         "-t", str(GAP_SECONDS), str(gap)],
        capture_output=True,
        text=True,
    )
    if silence.returncode != 0:
        return False

    listing = workspace / "audio.txt"
    pieces: list[str] = []
    for index, clip in enumerate(clips):
        pieces.append(f"file '{clip.as_posix()}'")
        if index < len(clips) - 1:
            pieces.append(f"file '{gap.as_posix()}'")
    listing.write_text("\n".join(pieces) + "\n", encoding="utf-8")

    joined = subprocess.run(
        [tool, "-y", "-f", "concat", "-safe", "0", "-i", str(listing), "-c", "copy", str(target)],
        capture_output=True,
        text=True,
    )
    if joined.returncode != 0:
        logging.warning("could not join audio: %s", joined.stderr.strip()[-400:])
        return False
    return True


def encode_mp3(source: pathlib.Path, target: pathlib.Path) -> bool:
    tool = ffmpeg()
    if tool is None:
        return False
    done = subprocess.run(
        [tool, "-y", "-i", str(source), "-codec:a", "libmp3lame",
         "-ar", "44100", "-ac", "2", "-q:a", "4", str(target)],
        capture_output=True,
        text=True,
    )
    if done.returncode != 0:
        logging.warning("could not encode mp3: %s", done.stderr.strip()[-400:])
        return False
    return True


def draw_frames(
    turns: list[duet.Turn], clips: list[pathlib.Path], workspace: pathlib.Path
) -> list[tuple[pathlib.Path, float]] | None:
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return None

    def font(size: int):
        for name in ("segoeui.ttf", "arial.ttf", "DejaVuSans.ttf"):
            try:
                return ImageFont.truetype(name, size)
            except OSError:
                continue
        return ImageFont.load_default()

    speaker_font, line_font, label_font = font(34), font(30), font(22)
    frames: list[tuple[pathlib.Path, float]] = []
    for index, (turn, clip) in enumerate(zip(turns, clips)):
        caller = turn.role == duet.CALLER
        canvas = Image.new("RGB", FRAME_SIZE, (18, 20, 24))
        draw = ImageDraw.Draw(canvas)
        accent = (122, 196, 143) if caller else (232, 178, 94)

        draw.rectangle([0, 0, FRAME_SIZE[0], 76], fill=(26, 29, 34))
        draw.text((40, 26), "agent-to-agent booking call", font=label_font, fill=(150, 156, 166))
        draw.text(
            (FRAME_SIZE[0] - 40, 26),
            f"turn {index + 1} of {len(turns)}",
            font=label_font,
            fill=(150, 156, 166),
            anchor="ra",
        )

        draw.rectangle([40, 120, 48, 180], fill=accent)
        draw.text((70, 130), turn.speaker, font=speaker_font, fill=accent)
        draw.text(
            (70, 172),
            "caller agent" if caller else "receptionist agent",
            font=label_font,
            fill=(140, 146, 156),
        )

        top = 240
        for line in textwrap.wrap(turn.text, WRAP_COLUMNS * 2 - 20)[:9]:
            draw.text((70, top), line, font=line_font, fill=(236, 238, 242))
            top += 44

        path = workspace / f"frame_{index:03d}.png"
        canvas.save(path)
        frames.append((path, wav_seconds(clip) + GAP_SECONDS))
    return frames


def render_video(
    frames: list[tuple[pathlib.Path, float]],
    audio: pathlib.Path,
    workspace: pathlib.Path,
    target: pathlib.Path,
) -> bool:
    tool = ffmpeg()
    if tool is None:
        return False
    listing = workspace / "frames.txt"
    lines: list[str] = []
    for path, seconds in frames:
        lines.append(f"file '{path.as_posix()}'")
        lines.append(f"duration {seconds:.3f}")
    lines.append(f"file '{frames[-1][0].as_posix()}'")
    listing.write_text("\n".join(lines) + "\n", encoding="utf-8")

    done = subprocess.run(
        [tool, "-y", "-f", "concat", "-safe", "0", "-i", str(listing), "-i", str(audio),
         "-c:v", "libx264", "-preset", "medium", "-crf", "22", "-pix_fmt", "yuv420p",
         "-r", "12", "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
         "-movflags", "+faststart", "-shortest", str(target)],
        capture_output=True,
        text=True,
    )
    if done.returncode != 0:
        logging.warning("could not render video: %s", done.stderr.strip()[-400:])
        return False
    return True


def render_gif(video: pathlib.Path, workspace: pathlib.Path, target: pathlib.Path) -> bool:
    tool = ffmpeg()
    if tool is None:
        return False
    palette = workspace / "palette.png"
    scale = f"fps={GIF_FPS},scale={GIF_WIDTH}:-1:flags=lanczos"
    for arguments in (
        [tool, "-y", "-i", str(video), "-vf", f"{scale},palettegen=stats_mode=diff",
         str(palette)],
        [tool, "-y", "-i", str(video), "-i", str(palette), "-lavfi",
         f"{scale}[x];[x][1:v]paletteuse=dither=bayer:bayer_scale=5:diff_mode=rectangle",
         str(target)],
    ):
        done = subprocess.run(arguments, capture_output=True, text=True)
        if done.returncode != 0:
            logging.warning("could not render gif: %s", done.stderr.strip()[-400:])
            return False
    return True


def write_transcript(
    result: duet.DuetResult,
    appointment: dict | None,
    stored_turns: list[dict],
    target: pathlib.Path,
) -> None:
    lines = [
        "# Agent-to-agent booking call",
        "",
        f"- Conversation: `{result.conversation_id}`",
        f"- Outcome: **{result.outcome}**",
        f"- Length: {result.duration_seconds} seconds, {len(result.turns)} turns",
        f"- Model on both sides: `{settings().duet_model}`",
        "",
        "No human spoke on either end of this call. One agent calls on behalf of the customer;",
        "the other is the clinic receptionist and holds the booking tools.",
        "",
        "## Transcript",
        "",
    ]
    for turn in result.turns:
        side = "caller agent" if turn.role == duet.CALLER else "receptionist agent"
        lines.append(f"**{turn.speaker}** _({side})_")
        lines.append("")
        lines.append(turn.text)
        lines.append("")

    lines += ["## Tools the receptionist called", ""]
    for call in result.tool_calls:
        lines.append(f"- `{call.name}({json.dumps(call.arguments)})`")
        lines.append(f"  - returned `{json.dumps(call.result)}`")
    lines.append("")

    lines += ["## What ended up in Postgres", ""]
    if appointment is not None:
        lines += [
            "`appointments`",
            "",
            "| id | customer_name | phone | starts_at | ends_at | status |",
            "|---|---|---|---|---|---|",
            f"| {appointment['id']} | {appointment['customer_name']} | {appointment['phone']} "
            f"| {appointment['starts_at']} | {appointment['ends_at']} "
            f"| {appointment['status']} |",
            "",
        ]
    else:
        lines += ["No appointment was created by this call.", ""]
    lines += [
        f"`calls` holds one row for `{result.conversation_id}` with mode `duet`, and",
        f"`transcript_turns` holds {len(stored_turns)} rows for it.",
        "",
    ]
    target.write_text("\n".join(lines), encoding="utf-8")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--goal", default=DEFAULT_GOAL)
    parser.add_argument("--name", default="Mujtaba Junaid")
    parser.add_argument("--phone", default="+923001234567")
    parser.add_argument("--out", default="demo")
    parser.add_argument("--max-turns", type=int, default=None)
    parser.add_argument("--no-record", action="store_true")
    arguments = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    out = pathlib.Path(arguments.out)
    out.mkdir(parents=True, exist_ok=True)

    await db.connect()
    try:
        result = await duet.run(
            goal=arguments.goal,
            caller_name=arguments.name,
            caller_phone=arguments.phone,
            max_turns=arguments.max_turns,
        )
        appointment = (
            await db.get_appointment(result.appointment_id) if result.appointment_id else None
        )
        stored_turns = await db.transcript(result.conversation_id)
    finally:
        await db.disconnect()

    (out / "duet-transcript.json").write_text(
        json.dumps(
            {
                "conversation_id": result.conversation_id,
                "outcome": result.outcome,
                "model": settings().duet_model,
                "duration_seconds": result.duration_seconds,
                "appointment_id": result.appointment_id,
                "turns": [
                    {"role": turn.role, "speaker": turn.speaker, "text": turn.text}
                    for turn in result.turns
                ],
                "tool_calls": [
                    {"name": call.name, "arguments": call.arguments, "result": call.result}
                    for call in result.tool_calls
                ],
            },
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )
    write_transcript(result, appointment, stored_turns, out / "duet-transcript.md")

    print(f"\nstored conversation {result.conversation_id} with {len(stored_turns)} turns")
    if appointment is not None:
        print(
            f"booked appointment {appointment['id']} for {appointment['customer_name']} "
            f"({appointment['phone']}) at {appointment['starts_at']}"
        )

    if arguments.no_record:
        return

    with tempfile.TemporaryDirectory() as temporary:
        workspace = pathlib.Path(temporary)
        clips = synthesise(result.turns, workspace)
        if clips is None:
            print("no speech synthesis available, transcript only")
            return
        audio = workspace / "duet-call.wav"
        if not join_audio(clips, workspace, audio):
            print("no ffmpeg available, transcript only")
            return
        if encode_mp3(audio, out / "duet-call.mp3"):
            print(f"wrote {out / 'duet-call.mp3'} ({wav_seconds(audio):.1f}s)")

        frames = draw_frames(result.turns, clips, workspace)
        if frames is None:
            print("Pillow not installed, skipping the video")
            return
        video = out / "duet-call.mp4"
        if not render_video(frames, audio, workspace, video):
            return
        print(f"wrote {video}")
        if render_gif(video, workspace, out / "duet-call.gif"):
            print(f"wrote {out / 'duet-call.gif'}")


if __name__ == "__main__":
    asyncio.run(main())
