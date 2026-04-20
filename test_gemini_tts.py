"""
Phase 1 — Gemini TTS proof of concept.
Tests 3 voices on a sample news script and saves MP3s to output/.
Run: python test_gemini_tts.py
"""
import base64
import os
import shutil
import subprocess
import time
from pathlib import Path

from dotenv import load_dotenv
from google import genai
from google.genai import types

load_dotenv(dotenv_path=Path(__file__).parent / ".env")

SAMPLE_SCRIPT = """
Good morning. This is your daily brief for Friday, 20th of March.

Bitcoin surged past ninety thousand dollars overnight, driven by renewed institutional
demand and a weakening dollar. Several major hedge funds disclosed new positions in
spot Bitcoin ETFs, pushing total inflows to a two-month high. Analysts are watching
the ninety-five thousand level as the next key resistance zone.

On the AI front, Google DeepMind released a new reasoning model overnight that
outperforms current benchmarks on mathematical and scientific tasks. The release
has reignited debate about the pace of AI development, with several researchers
calling it a meaningful step toward more general capabilities.

In geopolitics, ceasefire talks between Ukraine and Russia resumed in Istanbul,
with both sides reportedly closer on territorial questions than at any point in
the past eighteen months. European leaders are cautiously optimistic but warn
that any deal remains fragile.

That was your brief for Friday, 20th of March. Stay sharp.
""".strip()

# Voices to test — range from authoritative to warm
VOICES = ["Charon", "Fenrir", "Kore"]

OUTPUT_DIR = Path(__file__).parent / "output"
OUTPUT_DIR.mkdir(exist_ok=True)


def pcm_to_mp3(pcm_bytes: bytes, output_path: Path) -> None:
    """Convert raw PCM (s16le, 24kHz, mono) to MP3 via ffmpeg."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise EnvironmentError("ffmpeg not found.")

    # Write raw PCM to temp file
    pcm_path = output_path.with_suffix(".pcm")
    pcm_path.write_bytes(pcm_bytes)

    try:
        subprocess.run(
            [
                ffmpeg, "-y",
                "-f", "s16le",
                "-ar", "24000",
                "-ac", "1",
                "-i", str(pcm_path),
                str(output_path),
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    finally:
        pcm_path.unlink(missing_ok=True)


def test_voice(client: genai.Client, voice_name: str) -> None:
    print(f"  Testing voice: {voice_name}...")

    response = client.models.generate_content(
        model="gemini-2.5-flash-preview-tts",
        contents=SAMPLE_SCRIPT,
        config=types.GenerateContentConfig(
            response_modalities=["AUDIO"],
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                        voice_name=voice_name
                    )
                )
            )
        ),
    )

    inline = response.candidates[0].content.parts[0].inline_data
    raw = inline.data
    # SDK may return bytes directly or base64-encoded string
    if isinstance(raw, (bytes, bytearray)):
        pcm_bytes = bytes(raw)
    else:
        pcm_bytes = base64.b64decode(raw)

    print(f"  PCM bytes received: {len(pcm_bytes)}")
    output_path = OUTPUT_DIR / f"gemini_test_{voice_name.lower()}.mp3"
    pcm_to_mp3(pcm_bytes, output_path)
    size_kb = output_path.stat().st_size // 1024
    print(f"  Saved: {output_path} ({size_kb} KB)")


def main() -> None:
    api_key = os.getenv("GOOGLE_API_KEY")
    if not api_key:
        raise EnvironmentError("GOOGLE_API_KEY not found in .env")

    client = genai.Client(api_key=api_key)
    print(f"Script length: {len(SAMPLE_SCRIPT)} chars / ~{len(SAMPLE_SCRIPT.split())} words")
    print(f"Testing {len(VOICES)} voices...\n")

    for i, voice in enumerate(VOICES):
        try:
            test_voice(client, voice)
        except Exception as e:
            print(f"  FAILED ({voice}): {e}")
        if i < len(VOICES) - 1:
            print("  Waiting 25s (free tier rate limit)...")
            time.sleep(25)

    print(f"\nDone. Open the files in {OUTPUT_DIR} and compare.")
    print("Files: " + ", ".join(f"gemini_test_{v.lower()}.mp3" for v in VOICES))


if __name__ == "__main__":
    main()
