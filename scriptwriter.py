import os
from datetime import datetime
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

_RIGA_TZ = ZoneInfo("Europe/Riga")

from anthropic import Anthropic


def _ordinal_suffix(n: int) -> str:
    if 11 <= n <= 13:
        return "th"
    return {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")


def _spoken_date() -> str:
    now = datetime.now(_RIGA_TZ)
    day = now.day
    return now.strftime(f"%A, {day}{_ordinal_suffix(day)} of %B")


def _format_stories_for_prompt(stories: List[Dict]) -> str:
    lines = []
    for story in stories:
        source = story.get("source", "Unknown")
        title = story.get("title", "").strip()
        description = story.get("description", "").strip()
        lines.append(f"- [{source}] {title}: {description}")
    return "\n".join(lines)


def generate_script(
    stories: List[Dict],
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


# ─── Segmented scriptwriter ───────────────────────────────────────────────────

def build_segmented_prompt(
    topic_buckets: Dict[str, List[Dict]],
    allocations: Dict[str, int],
    duration_minutes: int,
    greeting: str = "Welcome",
) -> str:
    """
    Build the full prompt for the segmented scriptwriter.
    Each topic becomes a clearly labelled segment with its own story list and word target.
    """
    today_spoken = _spoken_date()
    active_topics = [t for t in topic_buckets if topic_buckets[t] and t in allocations]

    topics_str = ", ".join(active_topics)
    opening = (
        f"{greeting}. This is your daily brief for {today_spoken}. "
        f"Today's coverage: {topics_str}."
    )

    total_words = int(130 * duration_minutes)
    example_topic = active_topics[1] if len(active_topics) > 1 else active_topics[0] if active_topics else "next topic"

    segments = []
    for topic in active_topics:
        stories = topic_buckets[topic]
        segment_seconds = allocations[topic]
        segment_words = int(130 * (segment_seconds / 60))

        story_lines = []
        for i, s in enumerate(stories, 1):
            title = s.get("title", "")
            summary = s.get("description", s.get("summary", ""))[:400]
            source = s.get("source", "Unknown")
            if isinstance(source, dict):
                source = source.get("title", "Unknown")
            story_lines.append(f"  {i}. [{source}] {title}\n     {summary}")

        stories_text = "\n\n".join(story_lines)
        segments.append(
            f"--- SEGMENT: {topic.upper()} ---\n"
            f"Target length: approximately {segment_words} words ({int(segment_seconds)}s)\n"
            f"Stories:\n{stories_text}"
        )

    segments_text = "\n\n".join(segments)

    return (
        f"You are writing a personalized audio news brief for a single listener.\n\n"
        f"Open with EXACTLY this sentence, word for word: '{opening}' — do not change or paraphrase it.\n\n"
        f"Total duration target: {duration_minutes} minutes (~{total_words} words at 130 wpm).\n"
        f"Tone: conversational, sharp, authoritative — like a well-read friend briefing you before your day.\n\n"
        f"STRICT RULES — read carefully:\n"
        f"1. Each segment below is SEPARATE. Cover each topic in its own segment. Do not blend or combine topics.\n"
        f"2. Do not reference one topic inside another topic's segment unless the stories themselves explicitly document a direct connection.\n"
        f"3. Use a short transition phrase between segments. Examples: \"Shifting to {example_topic} — \" or \"On the {example_topic} front — \"\n"
        f"4. Allocate words proportionally to each segment's target. Do not let one segment consume the full brief.\n"
        f"5. If a segment has weak stories, give it a brief mention and move on — do not pad it.\n"
        f"6. Write only the script. No headers, no segment labels, no meta-commentary. The listener only hears the words you write.\n"
        f"7. Start directly with the opening sentence above. No preamble before it.\n"
        f"8. End with one punchy closing line mentioning today's date. No 'That's all for today' clichés.\n\n"
        f"{segments_text}\n\n"
        f"Write the full script now."
    )


def generate_script_segmented(
    topic_buckets: Dict[str, List[Dict]],
    allocations: Dict[str, int],
    duration_minutes: int,
    greeting: str = "Welcome",
    model: str = "claude-sonnet-4-6",
    max_tokens: int = 8192,
) -> str:
    """
    Generate a segmented script where each topic is covered in its own distinct segment.
    Replaces generate_script() when topics are set.
    """
    active = {t: s for t, s in topic_buckets.items() if s}
    if not active:
        raise ValueError("No stories in any topic bucket.")

    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        raise EnvironmentError("ANTHROPIC_API_KEY not found in environment.")

    prompt = build_segmented_prompt(topic_buckets, allocations, duration_minutes, greeting)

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
