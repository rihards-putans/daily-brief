from pathlib import Path

from dotenv import load_dotenv

from aggregator import aggregate_stories
from scriptwriter import generate_script
from tts import generate_audio

BASE_DIR = Path("~/ClaudeWorkspace/audio-briefing").expanduser()


def main() -> None:
    dotenv_path = BASE_DIR / ".env"
    load_dotenv(dotenv_path=dotenv_path)

    print(f"Loaded environment from: {dotenv_path}")
    print("Step 1/3: Aggregating stories...")
    stories = aggregate_stories(
        stories_per_source=5,
        sources=["BBC", "Bloomberg", "TechCrunch"],
    )
    print(f"Collected {len(stories)} stories after deduplication.")

    if not stories:
        raise RuntimeError("No stories available. Check feed availability and network access.")

    duration_minutes = 10
    print(f"Step 2/3: Generating {duration_minutes}-minute radio script...")
    script = generate_script(stories=stories, duration_minutes=duration_minutes)
    print(f"Generated script with approximately {len(script.split())} words.")

    print("Step 3/3: Converting script to audio via ElevenLabs...")
    output_file = generate_audio(script)
    print(f"Audio briefing created: {output_file}")


if __name__ == "__main__":
    main()
