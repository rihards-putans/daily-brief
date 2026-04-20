import json
import logging
import os
from datetime import datetime, timezone
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

LOGGER = logging.getLogger(__name__)

METADATA_SENTINEL = "---METADATA---"


def parse_script_output(raw: str) -> tuple:
    """Split Claude's raw output into (script_text, metadata_dict).
    Claude appends metadata after METADATA_SENTINEL. Falls back to ({}) if absent/malformed."""
    if METADATA_SENTINEL in raw:
        parts = raw.split(METADATA_SENTINEL, 1)
        script_text = parts[0].strip()
        try:
            metadata = json.loads(parts[1].strip())
        except (json.JSONDecodeError, IndexError, ValueError):
            metadata = {}
    else:
        script_text = raw.strip()
        metadata = {}
    return script_text, metadata


_RIGA_TZ = ZoneInfo("Europe/Riga")


def _story_published_dt(s: Dict) -> "Optional[datetime]":
    """Get a UTC-aware datetime from a story dict.
    Handles both: 'published' (datetime, from fetch_latest_for_breaking)
    and 'published_at' (ISO string, from existing aggregator pipeline)."""
    pub = s.get("published")
    if isinstance(pub, datetime):
        return pub if pub.tzinfo else pub.replace(tzinfo=timezone.utc)
    raw = s.get("published_at", "")
    if raw:
        try:
            dt = datetime.fromisoformat(raw)
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return None


def format_source_card(
    topic_buckets: "Optional[Dict[str, List[Dict]]]" = None,
    flat_stories: "Optional[List[Dict]]" = None,
) -> str:
    """Format a post-brief source card as a Telegram text message.
    Pass topic_buckets for segmented briefs, flat_stories for no-topics briefs."""
    from aggregator import age_label  # local import to avoid circular
    lines = []
    if topic_buckets:
        for topic, stories in topic_buckets.items():
            if not stories:
                continue
            lines.append(f"📋 {topic}")
            for s in stories[:5]:
                pub_dt = _story_published_dt(s)
                age = age_label(pub_dt) if pub_dt else "recently"
                source = s.get("source", "Unknown")
                if isinstance(source, dict):
                    source = source.get("title", "Unknown")
                title = s.get("title", "")[:80]
                url = s.get("url", s.get("link", ""))
                link_text = f" · [link]({url})" if url else ""
                lines.append(f"• {source} · {title} · {age}{link_text}")
            lines.append("")
    elif flat_stories:
        for s in flat_stories[:10]:
            pub_dt = _story_published_dt(s)
            age = age_label(pub_dt) if pub_dt else "recently"
            source = s.get("source", "Unknown")
            if isinstance(source, dict):
                source = source.get("title", "Unknown")
            title = s.get("title", "")[:80]
            url = s.get("url", s.get("link", ""))
            link_text = f" · [link]({url})" if url else ""
            lines.append(f"• {source} · {title} · {age}{link_text}")
    return "\n".join(lines).strip()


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
    from aggregator import age_label  # local import
    lines = []
    for story in stories:
        source = story.get("source", "Unknown")
        if isinstance(source, dict):
            source = source.get("title", "Unknown")
        title = story.get("title", "").strip()
        description = story.get("description", story.get("summary", "")).strip()
        pub_dt = _story_published_dt(story)
        age = age_label(pub_dt) if pub_dt else "recently"
        lines.append(f"- [Source: {source}, Published: {age}] {title}: {description}")
    return "\n".join(lines)


def generate_script(
    stories: List[Dict],
    duration_minutes: int,
    greeting: str = "Welcome",
    topics: Optional[List[str]] = None,
    recency_hours: int = 24,
    model: str = "claude-sonnet-4-6",
    max_tokens: int = 8192,
    use_extended_thinking: bool = False,
) -> tuple:
    if not stories:
        raise ValueError("No stories provided to scriptwriter.")

    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        raise EnvironmentError("ANTHROPIC_API_KEY not found in environment.")

    today_spoken = _spoken_date()
    story_block = _format_stories_for_prompt(stories)
    target_words = duration_minutes * 140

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
        "CITATION RULE: Every story must include the source name and approximate age when first introduced. "
        "Format: '[source] reported [timeframe] that...' or 'According to [source], [timeframe] ago...' "
        "Use the Published time provided for each story to compute the age naturally.\n\n"
        "NEW-DEVELOPMENTS-ONLY RULE: Every story must lead with what is NEW — what just happened, not what the topic is. "
        "Forbidden phrases: 'has been', 'over the past few years', 'has long been', 'historically', 'for years'. "
        "Maximum 1 sentence of background context per story.\n\n"
        f"Target duration: {duration_minutes} minutes (spoken at ~140 words per minute). "
        f"Your script MUST be exactly {target_words} words long (±5%). "
        "This is a hard requirement. If the stories don't fill the time, go much deeper on each one: historical context, background, implications, expert perspective, related developments. "
        f"Do NOT end the script until you have written {target_words} words. Count as you go.\n\n"
        "Cover the following stories:\n"
        f"{story_block}"
    )
    prompt += (
        "\n\nAfter you finish writing the full script, append this exact separator and JSON:\n"
        f"{METADATA_SENTINEL}\n"
        "{\"clip_topic\": \"<main topic of the most shareable story>\", "
        "\"clip_headline\": \"<one-line summary of that story>\"}\n\n"
        "Select the clip story as the one most likely to make a recipient say 'I didn't know that'."
    )

    client = Anthropic(api_key=api_key)
    create_kwargs: Dict = dict(
        model=model,
        max_tokens=16000 if use_extended_thinking else max_tokens,
        messages=[{"role": "user", "content": prompt}],
    )
    if use_extended_thinking:
        create_kwargs["thinking"] = {"type": "enabled", "budget_tokens": 8000}
    response = client.messages.create(**create_kwargs)

    parts = []
    for block in response.content:
        if getattr(block, "type", "") == "thinking":
            continue
        text = getattr(block, "text", None)
        if text:
            parts.append(text)

    script = "\n".join(parts).strip()
    if not script:
        raise RuntimeError("Claude returned an empty script.")

    script, metadata = parse_script_output(script)
    target_words = int(140 * duration_minutes)
    script = _continuation_pass(script, target_words, client, model, max_tokens)
    return script, metadata


def _continuation_pass(
    script: str,
    target_words: int,
    client: "Anthropic",
    model: str,
    max_tokens: int,
) -> str:
    """If script is >15% short of target, ask Claude to extend it."""
    actual_words = len(script.split())
    LOGGER.info("Script: %d words (target %d)", actual_words, target_words)
    if actual_words >= int(target_words * 0.85):
        return script
    gap = target_words - actual_words
    LOGGER.info("Continuation pass: adding ~%d words", gap)
    continuation_prompt = (
        f"The script below is {actual_words} words, but the target is {target_words} words. "
        f"It needs {gap} more words. Continue the script from exactly where it ends — "
        f"add more depth, analysis, context, and implications on the topics already covered. "
        f"Do NOT repeat anything already written. Remove the existing sign-off and write a new one only at the very end. "
        f"Output only the continuation text, nothing else.\n\n"
        f"{script}"
    )
    resp = client.messages.create(
        model=model,
        max_tokens=max_tokens,
        messages=[{"role": "user", "content": continuation_prompt}],
    )
    parts = [
        getattr(b, "text", None)
        for b in resp.content
        if getattr(b, "type", "") != "thinking" and getattr(b, "text", None)
    ]
    continuation = "\n".join(parts).strip()
    if not continuation:
        return script
    # Drop old sign-off (last sentence) and append continuation
    body = script.rsplit(".", 1)[0] + "."
    return body + "\n" + continuation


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

    total_words = int(140 * duration_minutes)
    example_topic = active_topics[1] if len(active_topics) > 1 else active_topics[0] if active_topics else "next topic"

    segments = []
    for topic in active_topics:
        stories = topic_buckets[topic]
        segment_seconds = allocations[topic]
        segment_words = int(140 * (segment_seconds / 60))

        story_lines = []
        for i, s in enumerate(stories, 1):
            title = s.get("title", "")
            summary = s.get("description", s.get("summary", ""))[:400]
            source = s.get("source", "Unknown")
            if isinstance(source, dict):
                source = source.get("title", "Unknown")
            from aggregator import age_label as _age_label
            pub_dt = _story_published_dt(s)
            age = _age_label(pub_dt) if pub_dt else "recently"
            story_lines.append(f"  {i}. [Source: {source}, Published: {age}] {title}\n     {summary}")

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
        f"Total duration target: {duration_minutes} minutes (~{total_words} words at 140 wpm).\n"
        f"Tone: conversational, sharp, authoritative — like a well-read friend briefing you before your day.\n\n"
        f"STRICT RULES — read carefully:\n"
        f"1. Each segment below is SEPARATE. Cover each topic in its own segment. Do not blend or combine topics.\n"
        f"2. Do not reference one topic inside another topic's segment unless the stories themselves explicitly document a direct connection.\n"
        f"3. Use a short transition phrase between segments. Examples: \"Shifting to {example_topic} — \" or \"On the {example_topic} front — \"\n"
        f"4. Allocate words proportionally to each segment's target. Do not let one segment consume the full brief.\n"
        f"5. Every segment MUST reach its word target — this is non-negotiable. For each story, cover: (a) what happened, (b) why it matters, (c) historical context or background, (d) what happens next or what to watch for, (e) how it affects the listener. Use all five angles. If you finish a story early, expand with more context. Never end a segment before hitting its word target.\n"
        f"6. Write only the script. No headers, no segment labels, no meta-commentary. The listener only hears the words you write.\n"
        f"7. Start directly with the opening sentence above. No preamble before it.\n"
        f"8. End with one punchy closing line mentioning today's date. No 'That's all for today' clichés.\n"
        f"9. After you finish writing, check your word count. If you are below the total target of {total_words} words, keep writing — add more depth, context, or analysis until you reach it.\n"
        f"10. CITATION RULE: For every story, cite the source name and approximate age when first mentioned. "
        f"Format: '[source] reported [timeframe] that...' Use the Published time in each story.\n"
        f"11. NEW-DEVELOPMENTS-ONLY RULE: Lead every story with what is NEW. "
        f"Forbidden phrases: 'has been', 'over the past few years', 'has long been', 'historically'. "
        f"Maximum 1 sentence of context per story.\n\n"
        f"{segments_text}\n\n"
        f"After you finish writing the full script, append this exact separator and a JSON object:\n"
        f"---METADATA---\n"
        f"{{\"clip_topic\": \"<topic with the single most shareable story>\", "
        f"\"clip_headline\": \"<one-line summary of that story>\"}}\n\n"
        f"Select the clip_topic as the topic containing the story most likely to make someone say 'I didn't know that' — "
        f"prioritise surprising facts, major events, and market-moving developments.\n\n"
        f"Write the full script now. Target: {total_words} words."
    )


def generate_script_segmented(
    topic_buckets: Dict[str, List[Dict]],
    allocations: Dict[str, int],
    duration_minutes: int,
    greeting: str = "Welcome",
    model: str = "claude-sonnet-4-6",
    max_tokens: int = 8192,
    use_extended_thinking: bool = False,
) -> tuple:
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
    create_kwargs: Dict = dict(
        model=model,
        max_tokens=16000 if use_extended_thinking else max_tokens,
        messages=[{"role": "user", "content": prompt}],
    )
    if use_extended_thinking:
        create_kwargs["thinking"] = {"type": "enabled", "budget_tokens": 8000}
    response = client.messages.create(**create_kwargs)

    parts = []
    for block in response.content:
        if getattr(block, "type", "") == "thinking":
            continue
        text = getattr(block, "text", None)
        if text:
            parts.append(text)

    script = "\n".join(parts).strip()
    if not script:
        raise RuntimeError("Claude returned an empty script.")

    script, metadata = parse_script_output(script)
    target_words = int(140 * duration_minutes)
    script = _continuation_pass(script, target_words, client, model, max_tokens)
    return script, metadata


# ─── Shareable clip generator ─────────────────────────────────────────────────

BOT_HANDLE = "@MyBriefingByRPBot"


def generate_clip_script(
    topic: str,
    headline: str,
    story_text: str,
    source: str,
    story_age: str,
    bot_handle: str = BOT_HANDLE,
) -> str:
    """Generate a self-contained 60-second shareable clip script via Haiku."""
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        raise EnvironmentError("ANTHROPIC_API_KEY not found.")

    prompt = (
        f"You are writing a 60-second standalone audio clip for a news briefing app.\n\n"
        f"Story topic: {topic}\n"
        f"Headline: {headline}\n"
        f"Source: {source}, published {story_age}\n"
        f"Story content: {story_text}\n\n"
        f"Write a self-contained ~115-word spoken version of this story. Rules:\n"
        f"- Open with the most surprising or consequential fact first\n"
        f"- Cite the source and age naturally: '[source] reported [age] that...'\n"
        f"- No references to 'your brief' or 'as mentioned' — this clip is heard standalone\n"
        f"- No background context unless essential to understand the news\n"
        f"- End at exactly the story — do not add any sign-off\n\n"
        f"Output only the spoken text, nothing else."
    )

    client = Anthropic(api_key=api_key)
    response = client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=300,
        messages=[{"role": "user", "content": prompt}],
    )
    clip_text = response.content[0].text.strip()
    cta = (
        f" This was from The Daily Brief — your personalised morning intelligence. "
        f"Start yours at {bot_handle}."
    )
    return clip_text + cta
