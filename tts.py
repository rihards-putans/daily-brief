import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

import requests as _requests

LOGGER = logging.getLogger(__name__)

PRODUCTION_AUDIO_DIR = Path("/data/audio")
LOCAL_AUDIO_DIR = Path("~/ClaudeWorkspace/audio-briefing/output").expanduser()
PRODUCTION_SAMPLES_DIR = Path("/data/samples")
LOCAL_SAMPLES_DIR = Path("~/ClaudeWorkspace/audio-briefing/output/samples").expanduser()

AVAILABLE_VOICES = ["Bella", "Onyx", "Emma", "George"]
DEFAULT_VOICE = "Onyx"

# Maps user-facing voice names to Kokoro voice IDs
# Legacy Gemini names kept for backward compat with existing DB rows
_VOICE_MAP = {
    "Bella": "af_bella",
    "Onyx": "am_onyx",
    "Emma": "bf_emma",
    "George": "bm_george",
    # Legacy
    "Charon": "am_onyx",
    "Fenrir": "am_fenrir",
    "Kore": "af_kore",
}

SAMPLE_TEXT = (
    "Good morning. This is your daily brief. "
    "Here's a sample of how I'll sound delivering your news every morning."
)


def _ensure_ffmpeg() -> str:
    ffmpeg_path = shutil.which("ffmpeg")
    if ffmpeg_path:
        return ffmpeg_path
    raise EnvironmentError("ffmpeg is not installed.")


def _wav_chunks_to_mp3(wav_chunks: list, output_path: Path) -> None:
    """Concatenate one or more WAV byte chunks and convert to MP3 via ffmpeg."""
    ffmpeg = _ensure_ffmpeg()
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        wav_files = []
        for i, chunk in enumerate(wav_chunks):
            p = tmp / f"chunk_{i}.wav"
            p.write_bytes(chunk)
            wav_files.append(p)

        if len(wav_files) == 1:
            subprocess.run(
                [ffmpeg, "-y", "-i", str(wav_files[0]), "-b:a", "192k", str(output_path)],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        else:
            concat_list = tmp / "concat.txt"
            concat_list.write_text("\n".join(f"file '{str(f)}'" for f in wav_files))
            subprocess.run(
                [ffmpeg, "-y", "-f", "concat", "-safe", "0",
                 "-i", str(concat_list), "-b:a", "192k", str(output_path)],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )


def _call_replicate_kokoro(text: str, voice_name: str) -> bytes:
    """Call jaaari/kokoro-82m on Replicate via HTTP API and return audio bytes."""
    api_token = os.getenv("REPLICATE_API_TOKEN")
    if not api_token:
        raise EnvironmentError("REPLICATE_API_TOKEN not found in environment.")

    kokoro_voice = _VOICE_MAP.get(voice_name, "am_onyx")
    LOGGER.info("TTS voice: user=%r kokoro=%r", voice_name, kokoro_voice)
    headers = {
        "Authorization": f"Bearer {api_token}",
        "Content-Type": "application/json",
    }

    payload = {
        "version": "f559560eb822dc509045f3921a1921234918b91739db4bf3daab2169b71c7a13",
        "input": {"text": text, "voice": kokoro_voice, "speed": 0.85},
    }

    # Create prediction — retry once on 429 rate limit
    for attempt in range(3):
        resp = _requests.post(
            "https://api.replicate.com/v1/predictions",
            headers=headers,
            json=payload,
            timeout=30,
        )
        if resp.status_code == 429:
            wait = resp.json().get("retry_after", 10)
            LOGGER.warning("Replicate rate limit, retrying in %ds", wait)
            time.sleep(wait)
            continue
        if not resp.ok:
            LOGGER.error("Replicate POST %s: %s", resp.status_code, resp.text)
            resp.raise_for_status()
        break
    else:
        resp.raise_for_status()
    prediction = resp.json()
    poll_url = prediction["urls"]["get"]

    # Poll until complete (up to 90s)
    for _ in range(90):
        time.sleep(1)
        poll = _requests.get(poll_url, headers=headers, timeout=10)
        poll.raise_for_status()
        data = poll.json()
        status = data["status"]
        if status == "succeeded":
            audio_url = data["output"]
            break
        if status in ("failed", "canceled"):
            raise RuntimeError(f"Replicate prediction {status}: {data.get('error')}")
    else:
        raise RuntimeError("Replicate prediction timed out after 90s")

    audio_resp = _requests.get(audio_url, timeout=60)
    audio_resp.raise_for_status()
    return audio_resp.content


def _on_railway() -> bool:
    return Path("/data").is_dir()


def _audio_dir() -> Path:
    d = PRODUCTION_AUDIO_DIR if _on_railway() else LOCAL_AUDIO_DIR
    d.mkdir(parents=True, exist_ok=True)
    return d


def _samples_dir() -> Path:
    d = PRODUCTION_SAMPLES_DIR if _on_railway() else LOCAL_SAMPLES_DIR
    d.mkdir(parents=True, exist_ok=True)
    return d


def _safe_user_id(user_id: Optional[str]) -> str:
    value = (user_id or "local").strip()
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", value)
    return cleaned or "local"


_CHUNK_WORDS = 800  # ~3 min of audio


def _split_into_chunks(text: str, max_words: int = _CHUNK_WORDS) -> list:
    """Split text into chunks of ~max_words at sentence boundaries."""
    sentences = re.split(r'(?<=[.!?])\s+', text.strip())
    chunks = []
    current: list = []
    current_words = 0
    for sentence in sentences:
        words = len(sentence.split())
        if current_words + words > max_words and current:
            chunks.append(" ".join(current))
            current = [sentence]
            current_words = words
        else:
            current.append(sentence)
            current_words += words
    if current:
        chunks.append(" ".join(current))
    return chunks


def generate_audio(
    script: str,
    output_dir: Optional[str] = None,
    user_id: str = "local",
    voice_name: Optional[str] = None,
) -> str:
    if not script or not script.strip():
        raise ValueError("Script is empty.")

    voice = voice_name or os.getenv("GEMINI_VOICE_NAME", DEFAULT_VOICE)
    chunks = _split_into_chunks(script)
    LOGGER.info("TTS: %d chunk(s) for %d words.", len(chunks), len(script.split()))
    wav_parts = [_call_replicate_kokoro(chunk, voice) for chunk in chunks]

    out_path = Path(output_dir).expanduser() if output_dir else _audio_dir()
    out_path.mkdir(parents=True, exist_ok=True)

    safe_uid = _safe_user_id(user_id)
    filename = f"briefing_{safe_uid}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.mp3"
    file_path = out_path / filename
    _wav_chunks_to_mp3(wav_parts, file_path)
    return str(file_path)


def is_voice_sample_cached(voice_name: str) -> bool:
    return (_samples_dir() / f"sample_{voice_name.lower()}.mp3").exists()


def get_voice_sample(voice_name: str) -> str:
    """Return path to a pre-generated sample MP3. Generates on first call if missing."""
    sample_path = _samples_dir() / f"sample_{voice_name.lower()}.mp3"
    if not sample_path.exists():
        wav_bytes = _call_replicate_kokoro(SAMPLE_TEXT, voice_name)
        _wav_chunks_to_mp3([wav_bytes], sample_path)
    return str(sample_path)
