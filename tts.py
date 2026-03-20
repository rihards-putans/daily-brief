import base64
import os
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Optional

from google import genai
from google.genai import types

PRODUCTION_AUDIO_DIR = Path("/data/audio")
LOCAL_AUDIO_DIR = Path("~/ClaudeWorkspace/audio-briefing/output").expanduser()
PRODUCTION_SAMPLES_DIR = Path("/data/samples")
LOCAL_SAMPLES_DIR = Path("~/ClaudeWorkspace/audio-briefing/output/samples").expanduser()

AVAILABLE_VOICES = ["Charon", "Fenrir", "Kore"]
DEFAULT_VOICE = "Charon"

SAMPLE_TEXT = (
    "Good morning. This is your daily brief. "
    "Here's a sample of how I'll sound delivering your news every morning."
)

_genai_client: Optional[genai.Client] = None


def _get_client() -> genai.Client:
    global _genai_client
    if _genai_client is None:
        api_key = os.getenv("GOOGLE_API_KEY")
        if not api_key:
            raise EnvironmentError("GOOGLE_API_KEY not found in environment.")
        _genai_client = genai.Client(api_key=api_key)
    return _genai_client


def _ensure_ffmpeg() -> str:
    ffmpeg_path = shutil.which("ffmpeg")
    if ffmpeg_path:
        return ffmpeg_path
    raise EnvironmentError("ffmpeg is not installed.")


def _pcm_to_mp3(pcm_bytes: bytes, output_path: Path) -> None:
    """Convert raw PCM (s16le, 24kHz, mono) to MP3 via ffmpeg."""
    ffmpeg = _ensure_ffmpeg()
    pcm_path = output_path.with_suffix(".pcm")
    pcm_path.write_bytes(pcm_bytes)
    try:
        subprocess.run(
            [ffmpeg, "-y", "-f", "s16le", "-ar", "24000", "-ac", "1",
             "-i", str(pcm_path), str(output_path)],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    finally:
        pcm_path.unlink(missing_ok=True)


def _call_gemini_tts(text: str, voice_name: str) -> bytes:
    client = _get_client()
    response = client.models.generate_content(
        model="gemini-2.5-flash-preview-tts",
        contents=text,
        config=types.GenerateContentConfig(
            response_modalities=["AUDIO"],
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice_name)
                )
            ),
        ),
    )
    raw = response.candidates[0].content.parts[0].inline_data.data
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw)
    return base64.b64decode(raw)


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


def generate_audio(
    script: str,
    output_dir: Optional[str] = None,
    user_id: str = "local",
    voice_name: Optional[str] = None,
) -> str:
    if not script or not script.strip():
        raise ValueError("Script is empty.")

    voice = voice_name or os.getenv("GEMINI_VOICE_NAME", DEFAULT_VOICE)
    pcm_bytes = _call_gemini_tts(script, voice)

    out_path = Path(output_dir).expanduser() if output_dir else _audio_dir()
    out_path.mkdir(parents=True, exist_ok=True)

    safe_uid = _safe_user_id(user_id)
    filename = f"briefing_{safe_uid}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.mp3"
    file_path = out_path / filename
    _pcm_to_mp3(pcm_bytes, file_path)
    return str(file_path)


def get_voice_sample(voice_name: str) -> str:
    """Return path to a pre-generated sample MP3. Generates on first call if missing."""
    sample_path = _samples_dir() / f"sample_{voice_name.lower()}.mp3"
    if not sample_path.exists():
        pcm_bytes = _call_gemini_tts(SAMPLE_TEXT, voice_name)
        _pcm_to_mp3(pcm_bytes, sample_path)
    return str(sample_path)
