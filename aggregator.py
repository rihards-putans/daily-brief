import html
import logging
import re
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from email.utils import parsedate_to_datetime
from time import struct_time
from typing import Any, Dict, List, Optional
from urllib.parse import quote_plus

import feedparser
import requests

LOGGER = logging.getLogger(__name__)

# Curated source library — reliable public RSS feeds
# Reuters and NYT: known to block server/cloud IPs — use topics (Google News) to reach them
RSS_FEEDS = {
    # General News
    "BBC": "https://feeds.bbci.co.uk/news/world/rss.xml",
    "BBC Tech": "https://feeds.bbci.co.uk/news/technology/rss.xml",
    "Guardian": "https://www.theguardian.com/world/rss",
    "Al Jazeera": "https://www.aljazeera.com/xml/rss/all.xml",
    "NPR": "https://feeds.npr.org/1001/rss.xml",
    "The Independent": "https://www.independent.co.uk/news/rss",
    "Axios": "https://api.axios.com/feed/",
    # Politics
    "Politico": "https://www.politico.com/rss/politicopicks.xml",
    "The Hill": "https://thehill.com/feed/",
    "Vox": "https://www.vox.com/rss/index.xml",
    # Tech
    "TechCrunch": "https://techcrunch.com/feed/",
    "The Verge": "https://www.theverge.com/rss/index.xml",
    "Wired": "https://www.wired.com/feed/rss",
    "Ars Technica": "https://feeds.arstechnica.com/arstechnica/index",
    "Hacker News": "https://news.ycombinator.com/rss",
    "MIT Tech Review": "https://www.technologyreview.com/feed/",
    "Engadget": "https://www.engadget.com/rss.xml",
    "VentureBeat": "https://feeds.feedburner.com/venturebeat/SZYF",
    "9to5Mac": "https://9to5mac.com/feed/",
    "MacRumors": "https://feeds.macrumors.com/MacRumors-All",
    # Finance
    "Bloomberg": "https://feeds.bloomberg.com/markets/news.rss",
    "CNBC": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100003114",
    "Forbes": "https://www.forbes.com/innovation/feed/",
    "MarketWatch": "https://feeds.content.dowjones.io/public/rss/mw_realtimeheadlines",
    # Crypto
    "CoinDesk": "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "CoinTelegraph": "https://cointelegraph.com/rss",
    "Decrypt": "https://decrypt.co/feed",
    "Bitcoin Magazine": "https://bitcoinmagazine.com/.rss/full/",
    # Science
    "Science Daily": "https://www.sciencedaily.com/rss/top/science.xml",
    "New Scientist": "https://www.newscientist.com/feed/home/",
    # Entertainment
    "Variety": "https://variety.com/feed/",
    "Rolling Stone": "https://www.rollingstone.com/feed/",
    # Gaming
    "IGN": "https://feeds.feedburner.com/ign/all",
    "Kotaku": "https://kotaku.com/rss",
    "Polygon": "https://www.polygon.com/rss/index.xml",
    # Sports
    "BBC Sport": "https://feeds.bbci.co.uk/sport/rss.xml",
    "ESPN": "https://www.espn.com/espn/rss/news",
}

_DEFAULT_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; DailyBriefBot/1.0)"}
_GOOGLE_NEWS_RSS = "https://news.google.com/rss/search?q={query}&hl=en&gl=US&ceid=US:en"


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


def _filter_recent_entries(entries: List[Any], source_name: str, recency_hours: int = 24) -> List[Any]:
    now_utc = datetime.now(timezone.utc)
    cutoff = now_utc - timedelta(hours=recency_hours)
    cutoff_fallback = now_utc - timedelta(hours=recency_hours * 2)

    within_window: List[Any] = []
    within_fallback: List[Any] = []

    for entry in entries:
        published_at = _entry_published_datetime(entry)
        if not published_at:
            continue
        if published_at >= cutoff_fallback:
            within_fallback.append(entry)
            if published_at >= cutoff:
                within_window.append(entry)

    if len(within_window) >= 3:
        return within_window

    LOGGER.info(
        "%s: only %d stories in %dh window; falling back to %dh (%d stories).",
        source_name, len(within_window), recency_hours, recency_hours * 2, len(within_fallback),
    )
    return within_fallback


def _stories_from_feed(
    feed_url: str,
    source_label: str,
    max_stories: int,
    kept_titles: List[str],
    timeout_seconds: int,
    recency_hours: int = 24,
) -> List[Dict[str, str]]:
    """Fetch an RSS/Atom feed and return deduplicated stories."""
    try:
        response = requests.get(feed_url, headers=_DEFAULT_HEADERS, timeout=timeout_seconds)
        response.raise_for_status()
    except requests.RequestException as exc:
        LOGGER.error("Failed to fetch %s (%s): %s", source_label, feed_url, exc)
        return []

    parsed = feedparser.parse(response.content)
    entries = _filter_recent_entries(list(parsed.entries), source_label, recency_hours)

    stories: List[Dict[str, str]] = []
    for entry in entries[:max_stories]:
        title = _clean_text(getattr(entry, "title", ""))
        description = _clean_text(
            getattr(entry, "description", "")
            or getattr(entry, "summary", "")
            or getattr(entry, "subtitle", "")
        )
        published_at = _entry_published_datetime(entry)

        if not title or _is_duplicate(title, kept_titles):
            continue

        stories.append(
            {
                "title": title,
                "description": description,
                "source": source_label,
                "published_at": published_at.isoformat() if published_at else "",
            }
        )
        kept_titles.append(_normalize_title(title))

    return stories


def _fetch_google_news_topic(
    topic: str,
    max_stories: int,
    kept_titles: List[str],
    timeout_seconds: int,
) -> List[Dict[str, str]]:
    """Fetch Google News RSS for a specific topic keyword."""
    url = _GOOGLE_NEWS_RSS.format(query=quote_plus(topic))

    try:
        response = requests.get(url, headers=_DEFAULT_HEADERS, timeout=timeout_seconds)
        response.raise_for_status()
    except requests.RequestException as exc:
        LOGGER.error("Google News topic fetch failed for '%s': %s", topic, exc)
        return []

    parsed = feedparser.parse(response.content)
    # Google News doesn't embed timestamps we can reliably filter by — take the top N directly
    entries = list(parsed.entries)

    stories: List[Dict[str, str]] = []
    for entry in entries[:max_stories * 2]:  # fetch extra to account for dedup losses
        title = _clean_text(getattr(entry, "title", ""))
        description = _clean_text(
            getattr(entry, "summary", "") or getattr(entry, "description", "")
        )
        published_at = _entry_published_datetime(entry)

        if not title or _is_duplicate(title, kept_titles):
            continue

        # Extract original outlet from Google News source element
        source_obj = getattr(entry, "source", None)
        if isinstance(source_obj, dict):
            outlet = source_obj.get("title", "")
        else:
            outlet = getattr(source_obj, "title", "") if source_obj else ""
        source_label = f"{outlet}" if outlet else f"Google News ({topic})"

        stories.append(
            {
                "title": title,
                "description": description,
                "source": source_label,
                "topic": topic,
                "published_at": published_at.isoformat() if published_at else "",
            }
        )
        kept_titles.append(_normalize_title(title))

        if len(stories) >= max_stories:
            break

    LOGGER.info("Google News '%s': %d stories fetched.", topic, len(stories))
    return stories


def aggregate_stories(
    stories_per_source: int = 5,
    sources: Optional[List[str]] = None,
    topics: Optional[List[str]] = None,
    recency_hours: int = 24,
    timeout_seconds: int = 15,
) -> List[Dict[str, str]]:
    """
    Aggregate news stories from two layers:
    - Topic layer (Google News RSS): one query per user topic, pulls from across the web
    - Source layer (curated RSS feeds): adds authority from established outlets

    If topics are set, they drive primary coverage (4 stories/topic).
    Sources layer on top with 2–3 stories each for breadth.
    If no topics, sources are primary (stories_per_source each).
    """
    stories: List[Dict[str, str]] = []
    kept_titles: List[str] = []

    # --- Topic layer (Google News) ---
    if topics:
        per_topic = max(3, stories_per_source)
        for topic in topics:
            topic_stories = _fetch_google_news_topic(
                topic, per_topic, kept_titles, timeout_seconds
            )
            stories.extend(topic_stories)

    # --- Source layer (curated RSS) ---
    source_limit = 2 if topics else stories_per_source
    selected_sources = sources if sources is not None else list(RSS_FEEDS.keys())

    for source_name in selected_sources:
        feed_url = RSS_FEEDS.get(source_name)
        if not feed_url:
            LOGGER.warning("Unknown source '%s'; skipping.", source_name)
            continue

        source_stories = _stories_from_feed(
            feed_url, source_name, source_limit, kept_titles, timeout_seconds, recency_hours
        )
        stories.extend(source_stories)

    LOGGER.info("Aggregator total: %d stories.", len(stories))
    return stories
