import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from anthropic import Anthropic as _Anthropic
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from dotenv import load_dotenv
from telegram.ext import Application

from aggregator import RSS_FEEDS, aggregate_stories, aggregate_stories_per_topic, allocate_duration
from database import list_users, reset_daily_brief_count, add_seen_story_ids
from player import PUBLIC_PLAYER_BASE_URL
from scriptwriter import generate_script, generate_script_segmented, format_source_card, generate_clip_script
from tts import generate_audio, DEFAULT_VOICE

LOGGER = logging.getLogger(__name__)
BASE_DIR = Path("~/ClaudeWorkspace/audio-briefing").expanduser()
RIGA_TZ = ZoneInfo("Europe/Riga")
ALL_SOURCES = list(RSS_FEEDS.keys())
SCHEDULER_KEY = "_daily_brief_scheduler"

_haiku_client_instance = None


def _get_haiku_client():
    global _haiku_client_instance
    if _haiku_client_instance is None:
        _haiku_client_instance = _Anthropic()
    return _haiku_client_instance


_SIGNIFICANCE_PROMPT = """\
Rate the significance of this news story for someone tracking {topic}.
Story: {headline}
Source: {source}

Respond with a single integer 1-10:
10 = Market crash, geopolitical crisis, major product launch (Apple, OpenAI), regulatory crackdown
7-9 = Major price move >5%, significant funding round, notable policy change
4-6 = Routine update, minor price move, analysis piece
1-3 = Background, opinion, tangentially related

Integer only. No explanation."""


def score_story_significance(topic: str, headline: str, source: str) -> int:
    """Score 1-10 how significant this story is for the topic. Uses Haiku."""
    try:
        client = _get_haiku_client()
        resp = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=5,
            messages=[{"role": "user", "content": _SIGNIFICANCE_PROMPT.format(
                topic=topic, headline=headline, source=source
            )}],
        )
        text = resp.content[0].text.strip()
        score = int("".join(c for c in text if c.isdigit())[:2])
        return min(max(score, 1), 10)
    except Exception:
        LOGGER.warning("Significance scoring failed for '%s' — defaulting to 0.", headline)
        return 0


_ALERT_SCRIPT_PROMPT = """\
You are writing a 2-minute breaking alert for a personalised news app.

Topic: {topic}
Stories (most significant first):
{story_list}

Rules:
- Open with: "Breaking alert — {topic}."
- Lead with the most significant development
- Cite source and age for every claim: "[source], [age] ago..."
- No background context — only new developments
- End with: "This is developing. More in your scheduled brief."
- Target: 280 words exactly

Output only the spoken text."""


def _generate_alert_script(topic: str, stories: list) -> str:
    from aggregator import age_label
    client = _get_haiku_client()
    story_lines = []
    for s in stories:
        pub = s.get("published")
        if pub:
            from scriptwriter import _story_published_dt
            pub_dt = _story_published_dt(s)
            age = age_label(pub_dt) if pub_dt else "recently"
        else:
            age = "recently"
        story_lines.append(
            f"- [{s.get('source', 'Unknown')}, {age}] {s.get('title', '')}: {s.get('summary', '')[:200]}"
        )
    story_list = "\n".join(story_lines)
    prompt = _ALERT_SCRIPT_PROMPT.format(topic=topic, story_list=story_list)
    resp = client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=600,
        messages=[{"role": "user", "content": prompt}],
    )
    return resp.content[0].text.strip()


BREAKING_ALERT_SIGNIFICANCE_THRESHOLD = 8
BREAKING_ALERTS_MAX_PER_DAY = 2


async def check_breaking_news_all_users(application: Application) -> None:
    """Check for breaking stories for all active users. Runs every 30 minutes."""
    from aggregator import fetch_latest_for_breaking, _normalize_title
    from database import get_seen_story_ids, add_seen_story_ids, update_user

    try:
        all_users = await asyncio.to_thread(list_users)
    except Exception:
        LOGGER.exception("Breaking news check: failed to fetch users.")
        return

    active_users = [
        u for u in all_users
        if u.get("topics")
        and u.get("breaking_alerts_enabled", 1)
        and (u.get("breaking_alert_count") or 0) < BREAKING_ALERTS_MAX_PER_DAY
    ]

    if not active_users:
        return

    LOGGER.info("Breaking news check: %d active user(s).", len(active_users))

    for user in active_users:
        user_id = str(user.get("user_id") or "")
        if not user_id:
            continue

        topics = _parse_topics_from_db(user.get("topics")) or []
        alerts_sent = 0
        current_count = user.get("breaking_alert_count") or 0
        seen = await asyncio.to_thread(get_seen_story_ids, user_id)
        seen_norms = {e["norm"] for e in seen}
        seen_urls = {e["url"] for e in seen}
        now_ts = datetime.now(timezone.utc).isoformat()

        for topic in topics:
            if alerts_sent >= BREAKING_ALERTS_MAX_PER_DAY:
                break
            remaining_alerts = BREAKING_ALERTS_MAX_PER_DAY - current_count - alerts_sent
            if remaining_alerts <= 0:
                break

            try:
                stories = await asyncio.to_thread(
                    fetch_latest_for_breaking, topic, recency_minutes=35
                )
            except Exception:
                LOGGER.warning("Breaking fetch failed for user=%s topic=%s", user_id, topic)
                continue

            # Filter out already-seen stories
            new_stories = []
            for s in stories:
                norm = _normalize_title(s.get("title", ""))[:60].replace(" ", "-")
                url = s.get("url", "")
                if norm in seen_norms or url in seen_urls:
                    continue
                new_stories.append(s)

            if not new_stories:
                continue

            # Score significance
            significant = []
            for s in new_stories:
                score = await asyncio.to_thread(
                    score_story_significance, topic, s.get("title", ""), s.get("source", "")
                )
                if score >= BREAKING_ALERT_SIGNIFICANCE_THRESHOLD:
                    significant.append(s)

            if not significant:
                continue

            # Generate and send alert
            try:
                chat_id = int(user_id) if user_id.isdigit() else user_id
                alert_script = await asyncio.to_thread(_generate_alert_script, topic, significant[:3])
                voice_name = str(user.get("voice_name") or DEFAULT_VOICE)
                alert_audio_path = await asyncio.to_thread(
                    generate_audio, alert_script, user_id=user_id + "_alert", voice_name=voice_name
                )
                with open(alert_audio_path, "rb") as af:
                    await application.bot.send_voice(
                        chat_id=chat_id,
                        voice=af,
                        caption=f"⚡ Breaking — {topic}",
                    )

                # Increment count in DB immediately — use current_count, not stale user.get()
                alerts_sent += 1
                current_count += 1
                await asyncio.to_thread(update_user, user_id, breaking_alert_count=current_count)

                # Mark stories as seen
                new_entries = [
                    {
                        "url": s.get("url", ""),
                        "norm": _normalize_title(s.get("title", ""))[:60].replace(" ", "-"),
                        "ts": now_ts,
                    }
                    for s in significant
                ]
                await asyncio.to_thread(add_seen_story_ids, user_id, new_entries)
                seen_norms.update(e["norm"] for e in new_entries)
                seen_urls.update(e["url"] for e in new_entries)

                LOGGER.info(
                    "Breaking alert sent: user=%s topic=%s stories=%d", user_id, topic, len(significant)
                )
            except Exception:
                LOGGER.exception("Breaking alert failed for user=%s topic=%s", user_id, topic)


def _parse_sources_from_db(value: Optional[str]) -> List[str]:
    if not value:
        return list(ALL_SOURCES)

    parsed = [item.strip() for item in value.split(",") if item.strip()]
    valid_sources = [source for source in parsed if source in RSS_FEEDS]
    return valid_sources or list(ALL_SOURCES)


def _parse_topics_from_db(value: Optional[str]) -> Optional[List[str]]:
    if not value or value.strip().lower() == "all":
        return None
    return [t.strip() for t in value.split(",") if t.strip()]


def _parse_recency_from_db(value: Optional[Any]) -> int:
    try:
        return int(value or 24)
    except (TypeError, ValueError):
        return 24


def _compute_greeting(delivery_time_str: Optional[str]) -> str:
    try:
        hour = int((delivery_time_str or "").split(":")[0])
    except (ValueError, IndexError, AttributeError):
        hour = datetime.now(RIGA_TZ).hour
    if 5 <= hour < 12:
        return "Good morning"
    elif 12 <= hour < 18:
        return "Good afternoon"
    else:
        return "Good evening"


def _normalize_hhmm(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    try:
        parsed = datetime.strptime(value.strip(), "%H:%M")
        return parsed.strftime("%H:%M")
    except ValueError:
        return None


def _format_weekday_date(dt: datetime) -> str:
    return f"{dt.strftime('%A')}, {dt.strftime('%B')} {dt.day}"


async def _generate_brief_audio_for_user(user: Dict[str, object]) -> Dict:
    duration = int(user.get("duration_minutes") or 10)
    selected_sources = _parse_sources_from_db(user.get("sources"))
    topics = _parse_topics_from_db(user.get("topics"))
    user_id = str(user.get("user_id") or "local")

    recency_hours = _parse_recency_from_db(user.get("recency_hours"))
    greeting = _compute_greeting(user.get("delivery_time"))

    topic_buckets = None  # set only in topics path
    stories = None        # set only in no-topics path
    metadata = {}

    if topics:
        topic_buckets = await asyncio.to_thread(
            aggregate_stories_per_topic,
            topics=topics,
            sources=selected_sources,
            recency_hours=recency_hours,
        )
        allocations = allocate_duration(topic_buckets, duration * 60)
        if not any(topic_buckets.values()):
            raise RuntimeError("No stories found in any topic bucket.")
        script, metadata = await asyncio.to_thread(
            generate_script_segmented,
            topic_buckets, allocations, duration, greeting,
        )
    else:
        stories = await asyncio.to_thread(
            aggregate_stories,
            stories_per_source=5,
            sources=selected_sources,
            topics=topics,
            recency_hours=recency_hours,
        )
        if not stories:
            raise RuntimeError("No stories returned from aggregator.")
        script, metadata = await asyncio.to_thread(
            generate_script, stories, duration,
            greeting=greeting, topics=topics, recency_hours=recency_hours,
        )
    voice_name = str(user.get("voice_name") or DEFAULT_VOICE)
    audio_path = await asyncio.to_thread(generate_audio, script, user_id=user_id, voice_name=voice_name)

    # Build source card
    if topics and topic_buckets and any(topic_buckets.values()):
        source_card_text = format_source_card(topic_buckets)
    elif not topics and stories:
        source_card_text = format_source_card(flat_stories=stories)
    else:
        source_card_text = ""

    return {
        "audio_path": audio_path,
        "duration": duration,
        "source_card_text": source_card_text,
        "metadata": metadata,
        "topic_buckets": topic_buckets if topics else None,
        "stories": stories if not topics else None,
        "voice_name": voice_name,
    }


async def _send_scheduled_brief(application: Application, user: Dict[str, object]) -> None:
    user_id = str(user.get("user_id") or "").strip()
    if not user_id:
        raise ValueError("User record missing user_id.")

    chat_id = int(user_id) if user_id.isdigit() else user_id
    result = await _generate_brief_audio_for_user(user)
    audio_path = result["audio_path"]
    duration = result["duration"]
    source_card_text = result["source_card_text"]
    metadata = result["metadata"]
    topic_buckets = result["topic_buckets"]
    stories = result["stories"]
    voice_name = result["voice_name"]

    now_local = datetime.now(RIGA_TZ)
    caption = f"Your brief for {_format_weekday_date(now_local)} — {duration} min"

    with open(audio_path, "rb") as audio_file:
        await application.bot.send_voice(
            chat_id=chat_id,
            voice=audio_file,
            caption=caption,
        )

    if source_card_text:
        await application.bot.send_message(
            chat_id=chat_id,
            text=source_card_text,
            parse_mode="Markdown",
            disable_web_page_preview=True,
        )

    await application.bot.send_message(
        chat_id=chat_id,
        text=f"🎧 Listen with full controls: {PUBLIC_PLAYER_BASE_URL}/u/{user_id}",
    )

    # Generate and send clip
    clip_topic = metadata.get("clip_topic")
    clip_headline = metadata.get("clip_headline")
    if clip_topic and clip_headline:
        try:
            if topic_buckets and clip_topic in topic_buckets and topic_buckets[clip_topic]:
                clip_story = topic_buckets[clip_topic][0]
            elif stories:
                clip_story = stories[0]
            else:
                clip_story = None
            if clip_story:
                from aggregator import age_label
                from scriptwriter import _story_published_dt
                clip_source = str(clip_story.get("source", "Unknown"))
                clip_story_text = str(clip_story.get("description", clip_story.get("summary", "")))[:400]
                clip_pub_dt = _story_published_dt(clip_story)
                clip_age = age_label(clip_pub_dt) if clip_pub_dt else "recently"
                clip_script = await asyncio.to_thread(
                    generate_clip_script,
                    clip_topic, clip_headline, clip_story_text, clip_source, clip_age,
                )
                clip_audio_path = await asyncio.to_thread(
                    generate_audio, clip_script, user_id=user_id + "_clip", voice_name=voice_name
                )
                with open(clip_audio_path, "rb") as clip_file:
                    await application.bot.send_voice(
                        chat_id=chat_id,
                        voice=clip_file,
                        caption="🎙 Your clip from today's brief — forward this to anyone:",
                    )
        except Exception:
            LOGGER.warning("Clip generation failed for scheduled brief user %s.", user_id)

    # Write used story IDs to seen_story_ids
    from aggregator import _normalize_title
    now_ts = datetime.now(timezone.utc).isoformat()
    new_seen = []
    if topic_buckets:
        for bucket_stories in topic_buckets.values():
            for s in bucket_stories:
                url = s.get("url", s.get("link", ""))
                norm = _normalize_title(s.get("title", ""))[:60].replace(" ", "-")
                new_seen.append({"url": url, "norm": norm, "ts": now_ts})
    elif stories:
        for s in stories:
            url = s.get("url", s.get("link", ""))
            norm = _normalize_title(s.get("title", ""))[:60].replace(" ", "-")
            new_seen.append({"url": url, "norm": norm, "ts": now_ts})
    if new_seen:
        await asyncio.to_thread(add_seen_story_ids, user_id, new_seen)


async def _dispatch_due_briefs(application: Application) -> None:
    now_local = datetime.now(RIGA_TZ)
    now_hhmm = now_local.strftime("%H:%M")

    try:
        users = await asyncio.to_thread(list_users)
    except Exception:
        LOGGER.exception("Failed to fetch users for scheduled dispatch.")
        return

    due_users: List[Dict[str, object]] = []
    for user in users:
        delivery_time = _normalize_hhmm(user.get("delivery_time"))
        if not delivery_time:
            continue
        if delivery_time == now_hhmm:
            due_users.append(user)

    if not due_users:
        return

    LOGGER.info("Scheduled dispatch at %s (Europe/Riga): %d user(s) due.", now_hhmm, len(due_users))

    for user in due_users:
        user_id = str(user.get("user_id") or "unknown")
        try:
            await _send_scheduled_brief(application, user)
            LOGGER.info("Scheduled brief sent successfully for user %s.", user_id)
        except Exception:
            LOGGER.exception("Scheduled brief failed for user %s.", user_id)


async def _reset_daily_counts() -> None:
    try:
        updated = await asyncio.to_thread(reset_daily_brief_count)
        LOGGER.info("Daily reset complete at 00:01 Europe/Riga. Updated %d user(s).", updated)
    except Exception:
        LOGGER.exception("Daily reset failed at 00:01 Europe/Riga.")


def start_scheduler(application: Application) -> None:
    dotenv_path = BASE_DIR / ".env"
    load_dotenv(dotenv_path=dotenv_path)

    existing = application.bot_data.get(SCHEDULER_KEY)
    if isinstance(existing, AsyncIOScheduler) and existing.running:
        LOGGER.info("Scheduler already running; skipping duplicate start.")
        return

    scheduler = AsyncIOScheduler(timezone=RIGA_TZ)
    scheduler.add_job(
        _dispatch_due_briefs,
        trigger=CronTrigger(minute="*", second="0", timezone=RIGA_TZ),
        id="dispatch_due_briefs",
        args=[application],
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=45,
        next_run_time=datetime.now(RIGA_TZ),
    )
    scheduler.add_job(
        _reset_daily_counts,
        trigger=CronTrigger(hour="0", minute="1", second="0", timezone=RIGA_TZ),
        id="reset_daily_brief_count",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=300,
    )
    scheduler.add_job(
        check_breaking_news_all_users,
        trigger=IntervalTrigger(minutes=30),
        id="breaking_news_check",
        args=[application],
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=120,
    )
    scheduler.start()
    application.bot_data[SCHEDULER_KEY] = scheduler
    LOGGER.info("Daily briefing scheduler started (timezone: Europe/Riga).")
