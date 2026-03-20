import asyncio
import json
import logging
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from anthropic import Anthropic

from dotenv import load_dotenv
from telegram import ReplyKeyboardMarkup, ReplyKeyboardRemove, Update
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from aggregator import RSS_FEEDS, aggregate_stories, aggregate_stories_per_topic, allocate_duration
from database import create_user, get_user, update_user
from player import PUBLIC_PLAYER_BASE_URL, start_player_server
from scheduler import start_scheduler
from scriptwriter import generate_script, generate_script_segmented
from tts import generate_audio, get_voice_sample, AVAILABLE_VOICES, DEFAULT_VOICE

LOGGER = logging.getLogger(__name__)
BASE_DIR = Path("~/ClaudeWorkspace/audio-briefing").expanduser()
RIGA_TZ = ZoneInfo("Europe/Riga")
ALL_SOURCES = list(RSS_FEEDS.keys())
VALID_DURATIONS = {5, 10, 15, 20, 30}
EMAIL_REGEX = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")

TOPICS, SOURCES, DURATION, DELIVERY_TIME, EMAIL, SETTINGS_MENU, RECENCY, VOICE = range(8)

WELCOME_PROMPT = (
    "Hey! I'm your personal news briefer. Let's get you set up. First — what topics "
    "matter to you? (e.g. tech, finance, world news, politics, crypto) — or just type "
    "'all' for everything"
)
_SOURCES_MENU = (
    "General: BBC, Guardian, Al Jazeera, NPR, The Independent, Axios\n"
    "Politics: Politico, The Hill, Vox\n"
    "Tech: TechCrunch, The Verge, Wired, Ars Technica, Hacker News, MIT Tech Review, Engadget, VentureBeat, 9to5Mac, MacRumors\n"
    "Finance: Bloomberg, CNBC, Forbes, MarketWatch\n"
    "Crypto: CoinDesk, CoinTelegraph, Decrypt, Bitcoin Magazine\n"
    "Science: Science Daily, New Scientist\n"
    "Entertainment: Variety, Rolling Stone\n"
    "Gaming: IGN, Kotaku, Polygon\n"
    "Sports: BBC Sport, ESPN"
)
SOURCES_PROMPT = (
    "Which sources do you want included?\n\n"
    f"{_SOURCES_MENU}\n\n"
    "Type any combination of names, or 'all'.\n"
    "Tip: if you set topics above, those already pull from across the web — sources add extra depth."
)
DURATION_PROMPT = (
    "How long should your daily brief be? Reply with a number in minutes "
    "(5, 10, 15, 20, or 30)"
)
TIME_PROMPT = (
    "What time should I send your daily brief? (e.g. 08:00) — use 24h format, "
    "Riga timezone"
)
EMAIL_PROMPT = (
    "Last one — your email address. This is so we can stay in touch even outside Telegram."
)
HELP_TEXT = (
    "Commands:\n"
    "/brief — get your brief now (5x per day)\n"
    "/test — 1-minute brief to test your setup (no limit)\n"
    "/settings — update your preferences\n"
    "/start — redo onboarding"
)
SETTINGS_FIELD_BY_OPTION = {
    "1": ("topics", TOPICS),
    "2": ("sources", SOURCES),
    "3": ("duration_minutes", DURATION),
    "4": ("delivery_time", DELIVERY_TIME),
    "5": ("recency_hours", RECENCY),
    "6": ("voice_name", VOICE),
}


_TOPIC_EXTRACTION_SYSTEM = (
    "You extract news topics from user input. Return a JSON array of short topic strings only. No other text."
)
_TOPIC_EXTRACTION_PROMPT = """\
Extract the distinct news topics the user wants to follow as separate topics.
Return ONLY a JSON array of concise topic strings.

Examples:
"bitcoin and iran war" → ["Bitcoin", "Iran war"]
"solana, ukraine and apple" → ["Solana", "Ukraine", "Apple"]
"tech finance politics" → ["Tech", "Finance", "Politics"]
"crypto" → ["Crypto"]
"everything about elon musk and also space news" → ["Elon Musk", "Space"]

User input: {raw_input}"""


def _extract_topics_with_haiku(raw_input: str) -> List[str]:
    """Use Haiku to extract distinct topics from any natural language input."""
    try:
        client = Anthropic()
        response = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=100,
            system=_TOPIC_EXTRACTION_SYSTEM,
            messages=[{
                "role": "user",
                "content": _TOPIC_EXTRACTION_PROMPT.format(raw_input=raw_input),
            }],
        )
        text = response.content[0].text.strip()
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()
        topics = json.loads(text)
        return [str(t).strip() for t in topics if str(t).strip()]
    except Exception:
        LOGGER.warning("Haiku topic extraction failed for '%s'; falling back to split.", raw_input)
        parts = re.split(r",|\band\b", raw_input, flags=re.IGNORECASE)
        return [p.strip() for p in parts if p.strip()] or [raw_input]


def _settings_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [["Topics", "Sources"], ["Duration", "Delivery time"], ["Freshness", "Voice"]],
        one_time_keyboard=True,
        resize_keyboard=True,
    )


def _voice_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [["Charon", "Fenrir", "Kore"]],
        one_time_keyboard=True,
        resize_keyboard=True,
    )


def _recency_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [["Last hour", "Last 6 hours"], ["Last 12 hours", "Last 24 hours"]],
        one_time_keyboard=True,
        resize_keyboard=True,
    )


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


def _parse_sources_input(value: str) -> Optional[List[str]]:
    cleaned = value.strip().lower()
    if not cleaned:
        return None
    if cleaned in ("all", "any", "everything"):
        return list(ALL_SOURCES)

    words = [w for w in cleaned.split() if len(w) > 2]
    selected: List[str] = []
    for source_name in RSS_FEEDS.keys():
        source_lower = source_name.lower()
        normalized = source_lower.replace(" ", "")
        # Full name match or no-space match
        if source_lower in cleaned or normalized in cleaned.replace(" ", ""):
            selected.append(source_name)
            continue
        # Word-level match: any input word appears in the source name
        if any(word in source_lower for word in words):
            selected.append(source_name)
    return selected or None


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


def _settings_prompt_for_field(field: str, user: Dict[str, object]) -> str:
    if field == "topics":
        current_topics = str(user.get("topics") or "").strip() or "all"
        return f"Current topics: {current_topics}. What topics matter to you now?"

    if field == "sources":
        current_sources = ", ".join(_parse_sources_from_db(user.get("sources")))
        return (
            f"Current sources: {current_sources}.\n\n"
            f"{_SOURCES_MENU}\n\n"
            "Type any combination of names, or 'all'."
        )

    if field == "duration_minutes":
        try:
            current_duration = int(user.get("duration_minutes") or 10)
        except (TypeError, ValueError):
            current_duration = 10
        return (
            f"Current duration: {current_duration} minutes. "
            "How long should your daily brief be? Reply with a number in minutes "
            "(5, 10, 15, 20, or 30)"
        )

    if field == "delivery_time":
        current_delivery_time = str(user.get("delivery_time") or "").strip() or "not set"
        return (
            f"Current delivery time: {current_delivery_time}. "
            "What time should I send your daily brief? (e.g. 08:00) — use 24h format, Riga timezone"
        )

    recency = _parse_recency_from_db(user.get("recency_hours"))
    recency_label = "1 hour" if recency == 1 else f"{recency} hours"
    return (
        f"Current freshness: last {recency_label}.\n\n"
        "How far back should the brief look for news? Choose below."
    )


async def _finish_single_setting_update(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    field: str,
    value: object,
    display_value: str,
    field_label: str,
) -> int:
    user_id = str(update.effective_user.id)
    updated = update_user(user_id, **{field: value})
    context.user_data.pop("settings_field", None)
    if not updated:
        await update.message.reply_text("Please run /start first so I can set up your briefing.")
        return ConversationHandler.END

    await update.message.reply_text(
        f"{field_label} updated.\n\nNow set to: {display_value}\n\nUse /settings to change anything else or /brief to get a brief now.",
        reply_markup=ReplyKeyboardRemove(),
    )
    return ConversationHandler.END


def _valid_time(value: str) -> bool:
    try:
        datetime.strptime(value.strip(), "%H:%M")
        return True
    except ValueError:
        return False


def _format_weekday_date(dt: datetime) -> str:
    return f"{dt.strftime('%A')}, {dt.strftime('%B')} {dt.day}"


def _today_iso() -> str:
    return datetime.now(RIGA_TZ).date().isoformat()


def _daily_count_for_today(user: Dict[str, object], today: str) -> int:
    last_brief_date = user.get("last_brief_date")
    count = int(user.get("daily_brief_count") or 0)
    if last_brief_date != today:
        return 0
    return count


def _player_url(user_id: str) -> str:
    return f"{PUBLIC_PLAYER_BASE_URL}/u/{user_id}"


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.pop("settings_field", None)
    context.user_data["onboarding"] = {}
    await update.message.reply_text(WELCOME_PROMPT)
    return TOPICS


async def settings_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user_id = str(update.effective_user.id)
    user = get_user(user_id)
    context.user_data.pop("onboarding", None)
    context.user_data.pop("settings_field", None)
    if not user:
        await update.message.reply_text("Please run /start first so I can set up your briefing.")
        return ConversationHandler.END

    topics = str(user.get("topics") or "not set")
    sources = ", ".join(_parse_sources_from_db(user.get("sources")))
    duration = int(user.get("duration_minutes") or 10)
    delivery = str(user.get("delivery_time") or "not set")
    recency = _parse_recency_from_db(user.get("recency_hours"))
    recency_label = "1 hour" if recency == 1 else f"{recency} hours"
    voice = str(user.get("voice_name") or DEFAULT_VOICE)

    summary = (
        "Your current settings:\n\n"
        f"Topics: {topics}\n"
        f"Sources: {sources}\n"
        f"Duration: {duration} min\n"
        f"Delivery time: {delivery} (Riga timezone)\n"
        f"Freshness: last {recency_label}\n"
        f"Voice: {voice}\n\n"
        "What would you like to update?"
    )
    await update.message.reply_text(summary, reply_markup=_settings_keyboard())
    return SETTINGS_MENU


async def settings_menu_step(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    choice = (update.message.text or "").strip().lower()
    choice_map = {
        "topics": ("1", TOPICS),
        "sources": ("2", SOURCES),
        "duration": ("3", DURATION),
        "delivery time": ("4", DELIVERY_TIME),
        "freshness": ("5", RECENCY),
        "voice": ("6", VOICE),
    }
    # Support both button text and legacy number input
    matched = choice_map.get(choice)
    if not matched:
        num_entry = SETTINGS_FIELD_BY_OPTION.get(choice)
        if num_entry:
            matched = (choice, num_entry[1])

    if not matched:
        await update.message.reply_text(
            "Tap one of the buttons below.",
            reply_markup=_settings_keyboard(),
        )
        return SETTINGS_MENU

    _, next_state = matched
    field_key_map = {
        TOPICS: "topics",
        SOURCES: "sources",
        DURATION: "duration_minutes",
        DELIVERY_TIME: "delivery_time",
        RECENCY: "recency_hours",
        VOICE: "voice_name",
    }
    field = field_key_map[next_state]

    user_id = str(update.effective_user.id)
    user = get_user(user_id)
    if not user:
        context.user_data.pop("settings_field", None)
        await update.message.reply_text(
            "Please run /start first so I can set up your briefing.",
            reply_markup=ReplyKeyboardRemove(),
        )
        return ConversationHandler.END

    if next_state == VOICE:
        context.user_data["settings_field"] = "voice_name"
        current_voice = str(user.get("voice_name") or DEFAULT_VOICE)
        await update.message.reply_text(
            f"Current voice: {current_voice}.\n\nHere's how each option sounds — tap one to select it:",
            reply_markup=ReplyKeyboardRemove(),
        )
        for voice in AVAILABLE_VOICES:
            sample_path = await asyncio.to_thread(get_voice_sample, voice)
            with open(sample_path, "rb") as f:
                await context.bot.send_voice(
                    chat_id=update.effective_chat.id,
                    voice=f,
                    caption=voice,
                )
        await update.message.reply_text("Choose your voice:", reply_markup=_voice_keyboard())
        return VOICE

    context.user_data["settings_field"] = field
    reply_markup = _recency_keyboard() if next_state == RECENCY else ReplyKeyboardRemove()
    await update.message.reply_text(
        _settings_prompt_for_field(field, user),
        reply_markup=reply_markup,
    )
    return next_state


async def topics_step(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    settings_field = context.user_data.get("settings_field")
    raw_input = (update.message.text or "").strip()
    if not raw_input:
        if settings_field == "topics":
            user = get_user(str(update.effective_user.id))
            if not user:
                context.user_data.pop("settings_field", None)
                await update.message.reply_text("Please run /start first so I can set up your briefing.")
                return ConversationHandler.END
            await update.message.reply_text(_settings_prompt_for_field("topics", user))
        else:
            await update.message.reply_text(WELCOME_PROMPT)
        return TOPICS

    extracted = await asyncio.to_thread(_extract_topics_with_haiku, raw_input)
    topics_str = ", ".join(extracted)
    n = len(extracted)
    if n == 1:
        confirmation = f"Got it — tracking: {topics_str}."
    else:
        confirmation = (
            f"Got it — I'll track {n} topics separately: {topics_str}. "
            "Each gets its own segment in your brief."
        )

    if settings_field == "topics":
        await update.message.reply_text(confirmation)
        return await _finish_single_setting_update(
            update, context, "topics", topics_str, topics_str, "Topics"
        )

    onboarding = context.user_data.setdefault("onboarding", {})
    onboarding["topics"] = topics_str
    await update.message.reply_text(confirmation)
    await update.message.reply_text(SOURCES_PROMPT)
    return SOURCES


async def sources_step(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    settings_field = context.user_data.get("settings_field")
    sources = _parse_sources_input(update.message.text or "")
    if not sources:
        await update.message.reply_text(
            "Couldn't match any sources. Type names from the list, or 'all'."
        )
        if settings_field == "sources":
            user = get_user(str(update.effective_user.id))
            if not user:
                context.user_data.pop("settings_field", None)
                await update.message.reply_text("Please run /start first so I can set up your briefing.")
                return ConversationHandler.END
            await update.message.reply_text(_settings_prompt_for_field("sources", user))
        else:
            await update.message.reply_text(SOURCES_PROMPT)
        return SOURCES

    if settings_field == "sources":
        source_text = ", ".join(sources)
        return await _finish_single_setting_update(
            update, context, "sources", sources, source_text, "Sources"
        )

    onboarding = context.user_data.setdefault("onboarding", {})
    onboarding["sources"] = sources
    await update.message.reply_text(DURATION_PROMPT)
    return DURATION


async def duration_step(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    settings_field = context.user_data.get("settings_field")
    value = (update.message.text or "").strip()
    try:
        duration = int(value)
    except ValueError:
        duration = -1

    if duration not in VALID_DURATIONS:
        await update.message.reply_text(
            "Please reply with one of: 5, 10, 15, 20, 30."
        )
        if settings_field == "duration_minutes":
            user = get_user(str(update.effective_user.id))
            if not user:
                context.user_data.pop("settings_field", None)
                await update.message.reply_text("Please run /start first so I can set up your briefing.")
                return ConversationHandler.END
            await update.message.reply_text(_settings_prompt_for_field("duration_minutes", user))
        else:
            await update.message.reply_text(DURATION_PROMPT)
        return DURATION

    if settings_field == "duration_minutes":
        return await _finish_single_setting_update(
            update, context, "duration_minutes", duration, f"{duration} minutes", "Duration"
        )

    onboarding = context.user_data.setdefault("onboarding", {})
    onboarding["duration_minutes"] = duration
    await update.message.reply_text(TIME_PROMPT)
    return DELIVERY_TIME


async def delivery_time_step(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    settings_field = context.user_data.get("settings_field")
    delivery_time = (update.message.text or "").strip()
    if not _valid_time(delivery_time):
        await update.message.reply_text("Please use HH:MM in 24h format, for example 08:00.")
        if settings_field == "delivery_time":
            user = get_user(str(update.effective_user.id))
            if not user:
                context.user_data.pop("settings_field", None)
                await update.message.reply_text("Please run /start first so I can set up your briefing.")
                return ConversationHandler.END
            await update.message.reply_text(_settings_prompt_for_field("delivery_time", user))
        else:
            await update.message.reply_text(TIME_PROMPT)
        return DELIVERY_TIME

    if settings_field == "delivery_time":
        return await _finish_single_setting_update(
            update, context, "delivery_time", delivery_time, f"{delivery_time} Riga time", "Delivery time"
        )

    onboarding = context.user_data.setdefault("onboarding", {})
    onboarding["delivery_time"] = delivery_time
    await update.message.reply_text(EMAIL_PROMPT)
    return EMAIL


async def recency_step(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    settings_field = context.user_data.get("settings_field")
    text = (update.message.text or "").strip().lower()
    recency_map = {
        "last hour": 1,
        "1 hour": 1,
        "1": 1,
        "last 6 hours": 6,
        "6 hours": 6,
        "6": 6,
        "last 12 hours": 12,
        "12 hours": 12,
        "12": 12,
        "last 24 hours": 24,
        "24 hours": 24,
        "24": 24,
    }
    recency = recency_map.get(text)
    if recency is None:
        await update.message.reply_text(
            "Please choose one of the options.",
            reply_markup=_recency_keyboard(),
        )
        return RECENCY

    label = "1 hour" if recency == 1 else f"{recency} hours"
    if settings_field == "recency_hours":
        return await _finish_single_setting_update(
            update, context, "recency_hours", recency, f"last {label}", "Freshness"
        )

    return ConversationHandler.END


async def voice_step(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    voice = (update.message.text or "").strip()
    if voice not in AVAILABLE_VOICES:
        await update.message.reply_text(
            "Please tap one of the voice buttons.",
            reply_markup=_voice_keyboard(),
        )
        return VOICE
    return await _finish_single_setting_update(
        update, context, "voice_name", voice, voice, "Voice"
    )


async def email_step(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    email = (update.message.text or "").strip()
    if not EMAIL_REGEX.match(email):
        await update.message.reply_text("Please send a valid email address.")
        await update.message.reply_text(EMAIL_PROMPT)
        return EMAIL

    onboarding = context.user_data.setdefault("onboarding", {})
    onboarding["email"] = email

    telegram_user = update.effective_user
    user_id = str(telegram_user.id)
    username = telegram_user.username

    existing = get_user(user_id)
    payload = {
        "username": username,
        "topics": onboarding.get("topics"),
        "sources": onboarding.get("sources"),
        "duration_minutes": onboarding.get("duration_minutes"),
        "delivery_time": onboarding.get("delivery_time"),
        "email": onboarding.get("email"),
    }

    if existing:
        update_user(user_id, **payload)
    else:
        create_user(user_id=user_id, **payload)

    duration = onboarding["duration_minutes"]
    delivery_time = onboarding["delivery_time"]
    context.user_data.pop("onboarding", None)

    await update.message.reply_text(
        f"You're all set! Your {duration}-minute brief will arrive at {delivery_time} every day. "
        "Type /brief anytime to get one on demand."
    )
    return ConversationHandler.END


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.pop("onboarding", None)
    context.user_data.pop("settings_field", None)
    await update.message.reply_text("Onboarding cancelled. Use /start to begin again.")
    return ConversationHandler.END


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(HELP_TEXT)


async def _run_brief(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user: Dict,
    duration: int,
    count_today: Optional[int] = None,
) -> None:
    """Shared brief generation logic. Pass count_today to increment it after delivery."""
    user_id = str(update.effective_user.id)
    selected_sources = _parse_sources_from_db(user.get("sources"))
    topics = _parse_topics_from_db(user.get("topics"))
    recency_hours = _parse_recency_from_db(user.get("recency_hours"))
    greeting = _compute_greeting(user.get("delivery_time"))

    await update.message.reply_text("Generating your brief... this takes about 30 seconds ⏳")

    try:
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
                generate_script,
                stories, duration,
                greeting=greeting, topics=topics, recency_hours=recency_hours,
            )
        voice_name = str(user.get("voice_name") or DEFAULT_VOICE)
        audio_path = await asyncio.to_thread(generate_audio, script, user_id=user_id, voice_name=voice_name)
    except Exception:
        LOGGER.exception("Brief generation failed for user %s", user_id)
        await update.message.reply_text(
            "Something went wrong generating your brief. Try again in a moment."
        )
        return

    now_local = datetime.now(RIGA_TZ)
    caption = f"Your brief for {_format_weekday_date(now_local)} — {duration} min"

    try:
        with open(audio_path, "rb") as audio_file:
            await context.bot.send_voice(
                chat_id=update.effective_chat.id,
                voice=audio_file,
                caption=caption,
            )
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=f"🎧 Listen with full controls: {_player_url(user_id)}",
        )
    except Exception:
        LOGGER.exception("Failed sending audio for user %s", user_id)
        await update.message.reply_text(
            "Something went wrong generating your brief. Try again in a moment."
        )
        return

    if count_today is not None:
        update_user(
            user_id,
            daily_brief_count=count_today + 1,
            last_brief_date=_today_iso(),
        )


async def brief_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = str(update.effective_user.id)
    user = get_user(user_id)

    if not user:
        await update.message.reply_text("Please run /start first so I can set up your briefing.")
        return

    today = _today_iso()
    count_today = _daily_count_for_today(user, today)
    delivery_time = user.get("delivery_time") or "your scheduled time"

    if count_today >= 5:
        await update.message.reply_text(
            "You've already used your 5 on-demand briefs today. "
            f"Your next one arrives tomorrow at {delivery_time}."
        )
        return

    duration = int(user.get("duration_minutes") or 10)
    await _run_brief(update, context, user, duration, count_today=count_today)


async def test_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """1-minute brief for testing — same pipeline, no daily count, no limit."""
    user_id = str(update.effective_user.id)
    user = get_user(user_id)

    if not user:
        await update.message.reply_text("Please run /start first so I can set up your briefing.")
        return

    await _run_brief(update, context, user, duration=1, count_today=None)


async def unknown_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Catch-all for text messages outside of any conversation (e.g. after a redeploy)."""
    await update.message.reply_text(
        "Use /brief to get your brief, /settings to update preferences, or /help for all commands.",
        reply_markup=ReplyKeyboardRemove(),
    )


async def post_init(application: Application) -> None:
    start_scheduler(application)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s - %(message)s",
    )

    dotenv_path = BASE_DIR / ".env"
    load_dotenv(dotenv_path=dotenv_path)

    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        raise EnvironmentError("TELEGRAM_BOT_TOKEN not found in environment.")

    start_player_server()

    conversation = ConversationHandler(
        entry_points=[
            CommandHandler("start", start_command),
            CommandHandler("settings", settings_command),
        ],
        states={
            SETTINGS_MENU: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, settings_menu_step),
            ],
            TOPICS: [MessageHandler(filters.TEXT & ~filters.COMMAND, topics_step)],
            SOURCES: [MessageHandler(filters.TEXT & ~filters.COMMAND, sources_step)],
            DURATION: [MessageHandler(filters.TEXT & ~filters.COMMAND, duration_step)],
            DELIVERY_TIME: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, delivery_time_step)
            ],
            EMAIL: [MessageHandler(filters.TEXT & ~filters.COMMAND, email_step)],
            RECENCY: [MessageHandler(filters.TEXT & ~filters.COMMAND, recency_step)],
            VOICE: [MessageHandler(filters.TEXT & ~filters.COMMAND, voice_step)],
        },
        fallbacks=[CommandHandler("cancel", cancel_command)],
        allow_reentry=True,
    )

    application = ApplicationBuilder().token(token).post_init(post_init).build()
    application.add_handler(conversation)
    application.add_handler(CommandHandler("brief", brief_command))
    application.add_handler(CommandHandler("test", test_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, unknown_message))

    application.run_polling()


if __name__ == "__main__":
    main()
