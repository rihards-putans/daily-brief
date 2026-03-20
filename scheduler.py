import asyncio
import logging
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from dotenv import load_dotenv
from telegram.ext import Application

from aggregator import RSS_FEEDS, aggregate_stories, aggregate_stories_per_topic, allocate_duration
from database import list_users, reset_daily_brief_count
from player import PUBLIC_PLAYER_BASE_URL
from scriptwriter import generate_script, generate_script_segmented
from tts import generate_audio, DEFAULT_VOICE

LOGGER = logging.getLogger(__name__)
BASE_DIR = Path("~/ClaudeWorkspace/audio-briefing").expanduser()
RIGA_TZ = ZoneInfo("Europe/Riga")
ALL_SOURCES = list(RSS_FEEDS.keys())
SCHEDULER_KEY = "_daily_brief_scheduler"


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


async def _generate_brief_audio_for_user(user: Dict[str, object]) -> Tuple[str, int]:
    duration = int(user.get("duration_minutes") or 10)
    selected_sources = _parse_sources_from_db(user.get("sources"))
    topics = _parse_topics_from_db(user.get("topics"))
    user_id = str(user.get("user_id") or "local")

    recency_hours = _parse_recency_from_db(user.get("recency_hours"))
    greeting = _compute_greeting(user.get("delivery_time"))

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
        script = await asyncio.to_thread(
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
        script = await asyncio.to_thread(
            generate_script, stories, duration,
            greeting=greeting, topics=topics, recency_hours=recency_hours,
        )
    voice_name = str(user.get("voice_name") or DEFAULT_VOICE)
    audio_path = await asyncio.to_thread(generate_audio, script, user_id=user_id, voice_name=voice_name)
    return audio_path, duration


async def _send_scheduled_brief(application: Application, user: Dict[str, object]) -> None:
    user_id = str(user.get("user_id") or "").strip()
    if not user_id:
        raise ValueError("User record missing user_id.")

    chat_id = int(user_id) if user_id.isdigit() else user_id
    audio_path, duration = await _generate_brief_audio_for_user(user)
    now_local = datetime.now(RIGA_TZ)
    caption = f"Your brief for {_format_weekday_date(now_local)} — {duration} min"

    with open(audio_path, "rb") as audio_file:
        await application.bot.send_voice(
            chat_id=chat_id,
            voice=audio_file,
            caption=caption,
        )
    await application.bot.send_message(
        chat_id=chat_id,
        text=f"🎧 Listen with full controls: {PUBLIC_PLAYER_BASE_URL}/u/{user_id}",
    )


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
    scheduler.start()
    application.bot_data[SCHEDULER_KEY] = scheduler
    LOGGER.info("Daily briefing scheduler started (timezone: Europe/Riga).")
