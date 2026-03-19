import html
import logging
import re
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from email.utils import parsedate_to_datetime
from time import struct_time
from typing import Any, Dict, List, Optional

import feedparser
import requests

LOGGER = logging.getLogger(__name__)

RSS_FEEDS = {
    "BBC": "https://feeds.bbci.co.uk/news/world/rss.xml",
    "Bloomberg": "https://feeds.bloomberg.com/markets/news.rss",
    "TechCrunch": "https://techcrunch.com/feed/",
}


def _clean_text(value: str) -> str:
    text = html.unescape(value or "")
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _normalize_title(title: str) -> str:
    title = _clean_text(title).lower()
    title = re.sub(r"[^a-z0-9\s]", "", title)
    return re.sub(r"\s+", " ", title).strip()


def _is_duplicate(title: str, existing_titles: List[str], threshold: float = 0.88) -> bool:
    normalized = _normalize_title(title)
    for existing in existing_titles:
        similarity = SequenceMatcher(None, normalized, existing).ratio()
        if similarity >= threshold:
            return True
    return False


def _entry_published_datetime(entry: Any) -> Optional[datetime]:
    published_parsed = getattr(entry, "published_parsed", None)
    if isinstance(published_parsed, struct_time):
        try:
            return datetime(*published_parsed[:6], tzinfo=timezone.utc)
        except (TypeError, ValueError):
            pass

    published = getattr(entry, "published", None) or getattr(entry, "updated", None)
    if published:
        try:
            parsed = parsedate_to_datetime(str(published))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
        except (TypeError, ValueError, IndexError):
            pass

    return None


def _filter_recent_entries(entries: List[Any], source_name: str) -> List[Any]:
    now_utc = datetime.now(timezone.utc)
    cutoff_24h = now_utc - timedelta(hours=24)
    cutoff_48h = now_utc - timedelta(hours=48)

    within_24h: List[Any] = []
    within_48h: List[Any] = []

    for entry in entries:
        published_at = _entry_published_datetime(entry)
        if not published_at:
            continue
        if published_at >= cutoff_48h:
            within_48h.append(entry)
            if published_at >= cutoff_24h:
                within_24h.append(entry)

    if len(within_24h) >= 3:
        LOGGER.info(
            "%s: %d stories passed recency filter (24h window).",
            source_name,
            len(within_24h),
        )
        return within_24h

    LOGGER.info(
        "%s: %d stories passed recency filter (24h window); falling back to 48h with %d stories.",
        source_name,
        len(within_24h),
        len(within_48h),
    )
    return within_48h


def aggregate_stories(
    stories_per_source: int = 5,
    sources: Optional[List[str]] = None,
    timeout_seconds: int = 15,
) -> List[Dict[str, str]]:
    selected_sources = sources or list(RSS_FEEDS.keys())
    stories: List[Dict[str, str]] = []
    kept_titles: List[str] = []

    for source_name in selected_sources:
        feed_url = RSS_FEEDS.get(source_name)
        if not feed_url:
            LOGGER.warning("Unknown source '%s'; skipping.", source_name)
            continue

        try:
            response = requests.get(feed_url, timeout=timeout_seconds)
            response.raise_for_status()
        except requests.RequestException as exc:
            LOGGER.error("Failed to fetch %s (%s): %s", source_name, feed_url, exc)
            continue

        parsed = feedparser.parse(response.content)
        entries = _filter_recent_entries(list(parsed.entries), source_name)

        for entry in entries[:stories_per_source]:
            title = _clean_text(getattr(entry, "title", ""))
            description = _clean_text(
                getattr(entry, "description", "")
                or getattr(entry, "summary", "")
                or getattr(entry, "subtitle", "")
            )
            published_at = _entry_published_datetime(entry)

            if not title:
                continue

            if _is_duplicate(title, kept_titles):
                continue

            stories.append(
                {
                    "title": title,
                    "description": description,
                    "source": source_name,
                    "published_at": published_at.isoformat() if published_at else "",
                }
            )
            kept_titles.append(_normalize_title(title))

    return stories
