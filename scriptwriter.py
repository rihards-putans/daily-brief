import os
from datetime import datetime
from typing import Dict, List

from anthropic import Anthropic


def _format_stories_for_prompt(stories: List[Dict[str, str]]) -> str:
    lines = []
    for story in stories:
        source = story.get("source", "Unknown")
        title = story.get("title", "").strip()
        description = story.get("description", "").strip()
        lines.append(f"- [{source}] {title}: {description}")
    return "\n".join(lines)


def generate_script(
    stories: List[Dict[str, str]],
    duration_minutes: int,
    model: str = "claude-sonnet-4-6",
    max_tokens: int = 8192,
) -> str:
    if not stories:
        raise ValueError("No stories provided to scriptwriter.")

    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        raise EnvironmentError("ANTHROPIC_API_KEY not found in environment.")

    today = datetime.now().strftime("%A, %B %-d")
    story_block = _format_stories_for_prompt(stories)
    target_words = duration_minutes * 130
    prompt = (
        "You are a personal news briefer — calm, clear, and direct. "
        "Write ONLY the words you would speak out loud. "
        "No stage directions, no music cues, no host labels, no brackets, no parentheses. "
        "Do NOT open with 'Good morning', 'Good afternoon', 'Good evening', 'Hello', or any time-of-day greeting. Start immediately with the first story. "
        "Do not tease upcoming content, do not say 'more coming up', do not promise anything after this — this briefing ends when you finish. "
        "End with a natural sign-off that mentions today's date (e.g. 'That was your brief for Thursday, March 19.'). "
        f"Target duration: {duration_minutes} minutes (spoken at ~130 words per minute). "
        f"Today is {today}. "
        f"Your script MUST be exactly {target_words} words long (±5%). If the stories don't fill the time, expand on each story with more context, background, and analysis — do not pad with filler, give the listener depth. Every story deserves proper coverage. "
        f"Do NOT cut the script short. Keep going until you reach {target_words} words. "
        "Cover the following stories:\n"
        f"{story_block}"
    )

    client = Anthropic(api_key=api_key)
    response = client.messages.create(
        model=model,
        max_tokens=max_tokens,
        messages=[{"role": "user", "content": prompt}],
    )

    parts = []
    for block in response.content:
        text = getattr(block, "text", None)
        if text:
            parts.append(text)

    script = "\n".join(parts).strip()
    if not script:
        raise RuntimeError("Claude returned an empty script.")
    return script
