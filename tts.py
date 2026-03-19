import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path
from typing import List, Optional

import requests

ELEVENLABS_TTS_URL = "https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"
PRODUCTION_AUDIO_DIR = Path("/data/audio")
LOCAL_AUDIO_DIR = Path("~/ClaudeWorkspace/audio-briefing/output").expanduser()


def _ensure_ffmpeg() -> str:
    ffmpeg_path = shutil.which("ffmpeg")
    if ffmpeg_path:
        return ffmpeg_path

    try:
        subprocess.run(
            ["brew", "install", "ffmpeg"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
    except FileNotFoundError as exc:
        raise EnvironmentError("ffmpeg is not installed and Homebrew is not available.") from exc
    except subprocess.CalledProcessError as exc:
        output = (exc.stdout or "").strip()
        raise RuntimeError(f"Failed to install ffmpeg via Homebrew: {output}") from exc

    ffmpeg_path = shutil.which("ffmpeg")
    if not ffmpeg_path:
        raise EnvironmentError("ffmpeg install command finished, but ffmpeg was not found in PATH.")
    return ffmpeg_path


def _merge_mp3_chunks(chunk_paths: List[Path], output_file: Path, ffmpeg_path: str) -> None:
    if not chunk_paths:
        raise ValueError("No MP3 chunks to merge.")

    concat_input = "|".join(str(path) for path in chunk_paths)
    try:
        subprocess.run(
            [
                ffmpeg_path,
                "-y",
                "-loglevel",
                "error",
                "-i",
                f"concat:{concat_input}",
                "-acodec",
                "copy",
                str(output_file),
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except subprocess.CalledProcessError as exc:
        details = (exc.stderr or exc.stdout or "").strip()
        raise RuntimeError(f"ffmpeg failed while concatenating MP3 chunks: {details}") from exc


def _split_long_sentence(sentence: str, max_chars: int) -> List[str]:
    words = sentence.split()
    chunks: List[str] = []
    current = []
    current_len = 0

    for word in words:
        add_len = len(word) + (1 if current else 0)
        if current_len + add_len > max_chars:
            chunks.append(" ".join(current))
            current = [word]
            current_len = len(word)
        else:
            current.append(word)
            current_len += add_len

    if current:
        chunks.append(" ".join(current))

    return chunks


def _chunk_script(script: str, max_chars: int = 4500) -> List[str]:
    script = re.sub(r"\s+", " ", script).strip()
    if len(script) <= max_chars:
        return [script]

    sentences = re.split(r"(?<=[.!?])\s+", script)
    chunks: List[str] = []
    current = ""

    for sentence in sentences:
        sentence = sentence.strip()
        if not sentence:
            continue

        if len(sentence) > max_chars:
            if current:
                chunks.append(current)
                current = ""
            chunks.extend(_split_long_sentence(sentence, max_chars))
            continue

        candidate = f"{current} {sentence}".strip() if current else sentence
        if len(candidate) <= max_chars:
            current = candidate
        else:
            chunks.append(current)
            current = sentence

    if current:
        chunks.append(current)

    return chunks


def _resolve_output_directory(output_dir: Optional[str]) -> Path:
    if output_dir:
        return Path(output_dir).expanduser()
    if PRODUCTION_AUDIO_DIR.is_dir():
        return PRODUCTION_AUDIO_DIR
    return LOCAL_AUDIO_DIR


def _safe_user_id(user_id: Optional[str]) -> str:
    value = (user_id or "local").strip()
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", value)
    return cleaned or "local"


def generate_audio(
    script: str,
    output_dir: Optional[str] = None,
    user_id: str = "local",
) -> str:
    if not script or not script.strip():
        raise ValueError("Script is empty.")

    api_key = os.getenv("ELEVENLABS_API_KEY")
    voice_id = os.getenv("ELEVENLABS_VOICE_ID")
    if not api_key:
        raise EnvironmentError("ELEVENLABS_API_KEY not found in environment.")
    if not voice_id:
        raise EnvironmentError("ELEVENLABS_VOICE_ID not found in environment.")

    chunks = _chunk_script(script, max_chars=4500)
    url = ELEVENLABS_TTS_URL.format(voice_id=voice_id)
    headers = {
        "Accept": "audio/mpeg",
        "Content-Type": "application/json",
        "xi-api-key": api_key,
    }

    output_path = _resolve_output_directory(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)
    safe_user_id = _safe_user_id(user_id)
    filename = f"briefing_{safe_user_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.mp3"
    file_path = output_path / filename

    ffmpeg_path = _ensure_ffmpeg()
    with tempfile.TemporaryDirectory(prefix="audio_briefing_chunks_") as temp_dir:
        chunk_paths: List[Path] = []

        for idx, chunk in enumerate(chunks, start=1):
            payload = {
                "text": chunk,
                "model_id": "eleven_turbo_v2_5",
            }

            try:
                response = requests.post(url, headers=headers, json=payload, timeout=90)
                response.raise_for_status()
            except requests.RequestException as exc:
                raise RuntimeError(f"ElevenLabs TTS failed on chunk {idx}: {exc}") from exc

            chunk_file = Path(temp_dir) / f"chunk_{idx:04d}.mp3"
            chunk_file.write_bytes(response.content)
            chunk_paths.append(chunk_file)

        _merge_mp3_chunks(chunk_paths, file_path, ffmpeg_path)

    return str(file_path)
