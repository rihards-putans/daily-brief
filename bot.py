import asyncio
import logging
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from telegram import Update
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from aggregator import RSS_FEEDS, aggregate_stories
from database import create_user, get_user, update_user
from player import PUBLIC_PLAYER_BASE_URL, start_player_server
from scheduler import start_scheduler
from scriptwriter import generate_script
from tts import generate_audio

LOGGER = logging.getLogger(__name__)
BASE_DIR = Path("~/ClaudeWorkspace/audio-briefing").expanduser()
RIGA_TZ = ZoneInfo("Europe/Riga")
ALL_SOURCES = ["BBC", "Bloomberg", "TechCrunch"]
VALID_DURATIONS = {5, 10, 15, 20, 30}
EMAIL_REGEX = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")

TOPICS, SOURCES, DURATION, DELIVERY_TIME, EMAIL = range(5)

WELCOME_PROMPT = (
    "Hey! I'm your personal news briefer. Let's get you set up. First — what topics "
    "matter to you? (e.g. tech, finance, world news, politics, crypto) — or just type "
    "'all' for everything"
)
SOURCES_PROMPT = (
    "Which sources do you want? Reply with any combination: BBC, Bloomberg, TechCrunch — "
    "or 'all'"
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
    "/brief — get your brief now (2x per day)\n"
    "/settings — update your preferences\n"
    "/start — redo onboarding"
)


def _parse_sources_input(value: str) -> Optional[List[str]]:
    cleaned = value.strip().lower()
    if not cleaned:
        return None
    if cleaned == "all":
        return list(ALL_SOURCES)

    selected: List[str] = []
    if "bbc" in cleaned:
        selected.append("BBC")
    if "bloomberg" in cleaned:
        selected.append("Bloomberg")
    if "techcrunch" in cleaned or "tech crunch" in cleaned:
        selected.append("TechCrunch")
    return selected or None


def _parse_sources_from_db(value: Optional[str]) -> List[str]:
    if not value:
        return list(ALL_SOURCES)

    parsed = [item.strip() for item in value.split(",") if item.strip()]
    valid_sources = [source for source in parsed if source in RSS_FEEDS]
    return valid_sources or list(ALL_SOURCES)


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
    context.user_data["onboarding"] = {}
    await update.message.reply_text(WELCOME_PROMPT)
    return TOPICS


async def settings_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["onboarding"] = {}
    await update.message.reply_text("Let's update your preferences.")
    await update.message.reply_text(WELCOME_PROMPT)
    return TOPICS


async def topics_step(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    topics = (update.message.text or "").strip()
    if not topics:
        await update.message.reply_text(WELCOME_PROMPT)
        return TOPICS

    onboarding = context.user_data.setdefault("onboarding", {})
    onboarding["topics"] = topics
    await update.message.reply_text(SOURCES_PROMPT)
    return SOURCES


async def sources_step(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    sources = _parse_sources_input(update.message.text or "")
    if not sources:
        await update.message.reply_text(
            "Please choose from BBC, Bloomberg, TechCrunch, or type 'all'."
        )
        await update.message.reply_text(SOURCES_PROMPT)
        return SOURCES

    onboarding = context.user_data.setdefault("onboarding", {})
    onboarding["sources"] = sources
    await update.message.reply_text(DURATION_PROMPT)
    return DURATION


async def duration_step(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    value = (update.message.text or "").strip()
    try:
        duration = int(value)
    except ValueError:
        duration = -1

    if duration not in VALID_DURATIONS:
        await update.message.reply_text(
            "Please reply with one of: 5, 10, 15, 20, 30."
        )
        await update.message.reply_text(DURATION_PROMPT)
        return DURATION

    onboarding = context.user_data.setdefault("onboarding", {})
    onboarding["duration_minutes"] = duration
    await update.message.reply_text(TIME_PROMPT)
    return DELIVERY_TIME


async def delivery_time_step(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    delivery_time = (update.message.text or "").strip()
    if not _valid_time(delivery_time):
        await update.message.reply_text("Please use HH:MM in 24h format, for example 08:00.")
        await update.message.reply_text(TIME_PROMPT)
        return DELIVERY_TIME

    onboarding = context.user_data.setdefault("onboarding", {})
    onboarding["delivery_time"] = delivery_time
    await update.message.reply_text(EMAIL_PROMPT)
    return EMAIL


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
    await update.message.reply_text("Onboarding cancelled. Use /start to begin again.")
    return ConversationHandler.END


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(HELP_TEXT)


async def brief_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    telegram_user = update.effective_user
    user_id = str(telegram_user.id)
    user = get_user(user_id)

    if not user:
        await update.message.reply_text("Please run /start first so I can set up your briefing.")
        return

    today = _today_iso()
    count_today = _daily_count_for_today(user, today)
    delivery_time = user.get("delivery_time") or "your scheduled time"

    if count_today >= 2:
        await update.message.reply_text(
            "You've already used your 2 on-demand briefs today. "
            f"Your next one arrives tomorrow at {delivery_time}."
        )
        return

    duration = int(user.get("duration_minutes") or 10)
    selected_sources = _parse_sources_from_db(user.get("sources"))

    await update.message.reply_text("Generating your brief... this takes about 30 seconds ⏳")

    try:
        stories = await asyncio.to_thread(
            aggregate_stories,
            stories_per_source=5,
            sources=selected_sources,
        )
        if not stories:
            raise RuntimeError("No stories returned from aggregator.")

        script = await asyncio.to_thread(
            generate_script,
            stories,
            duration,
        )
        audio_path = await asyncio.to_thread(generate_audio, script, user_id=user_id)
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

    update_user(
        user_id,
        daily_brief_count=count_today + 1,
        last_brief_date=today,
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
            TOPICS: [MessageHandler(filters.TEXT & ~filters.COMMAND, topics_step)],
            SOURCES: [MessageHandler(filters.TEXT & ~filters.COMMAND, sources_step)],
            DURATION: [MessageHandler(filters.TEXT & ~filters.COMMAND, duration_step)],
            DELIVERY_TIME: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, delivery_time_step)
            ],
            EMAIL: [MessageHandler(filters.TEXT & ~filters.COMMAND, email_step)],
        },
        fallbacks=[CommandHandler("cancel", cancel_command)],
        allow_reentry=True,
    )

    application = ApplicationBuilder().token(token).post_init(post_init).build()
    application.add_handler(conversation)
    application.add_handler(CommandHandler("brief", brief_command))
    application.add_handler(CommandHandler("help", help_command))

    application.run_polling()


if __name__ == "__main__":
    main()
