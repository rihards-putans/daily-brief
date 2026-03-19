import os
from datetime import datetime
from typing import Dict, List, Optional

from anthropic import Anthropic


def _ordinal_suffix(n: int) -> str:
    if 11 <= n <= 13:
        return "th"
    return {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")


def _spoken_date() -> str:
    now = datetime.now()
    day = now.day
    return now.strftime(f"%A, {day}{_ordinal_suffix(day)} of %B")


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
    greeting: str = "Welcome",
    topics: Optional[List[str]] = None,
    recency_hours: int = 24,
    model: str = "claude-sonnet-4-6",
    max_tokens: int = 8192,
) -> str:
    if not stories:
        raise ValueError("No stories provided to scriptwriter.")

    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        raise EnvironmentError("ANTHROPIC_API_KEY not found in environment.")

    today_spoken = _spoken_date()
    story_block = _format_stories_for_prompt(stories)
    target_words = duration_minutes * 130

    recency_label = "last hour" if recency_hours == 1 else f"last {recency_hours} hours"
    topics_str = ", ".join(topics) if topics else None

    if topics_str:
        opening = (
            f"{greeting}. This is your daily brief for {today_spoken}. "
            f"Today's coverage: {topics_str} — from the {recency_label}."
        )
    else:
        opening = (
            f"{greeting}. This is your daily brief for {today_spoken}. "
            f"Here are your top stories from the {recency_label}."
        )

    relevance_rule = ""
    if topics_str:
        relevance_rule = (
            f"RELEVANCE RULE: The listener requested news specifically about: {topics_str}. "
            "Prioritize stories that are primarily and directly about these topics. "
            "If a story only mentions these keywords incidentally but is really about something else, skip it entirely or cover it in one sentence. "
            "Do not pad the brief with off-topic content. Quality over quantity."
        )

    prompt = (
        "You are a personal news briefer — calm, clear, and direct. "
        "Write ONLY the words you would speak out loud. "
        "No stage directions, no music cues, no host labels, no brackets, no parentheses. "
        f"Open with EXACTLY this sentence, word for word: '{opening}' — do not change or paraphrase it. "
        "Then go straight into the first story with no transition phrase. "
        "Do not tease upcoming content, do not say 'more coming up', do not promise anything after this — this briefing ends when you finish. "
        "End with a short natural sign-off that mentions today's date (e.g. 'That was your brief for Thursday, 19th of March.').\n\n"
    )

    if relevance_rule:
        prompt += relevance_rule + "\n\n"

    prompt += (
        f"Target duration: {duration_minutes} minutes (spoken at ~130 words per minute). "
        f"Your script MUST be exactly {target_words} words long (±5%). "
        "If the relevant stories don't fill the time, go deeper on each — more context, background, analysis. "
        f"Do NOT cut the script short. Keep going until you reach {target_words} words.\n\n"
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
