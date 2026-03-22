import html
import json
import logging
import math
import os
import re
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from email.utils import parsedate_to_datetime
from time import struct_time
from typing import Any, Dict, List, Optional
from urllib.parse import quote_plus

import feedparser
import requests
from anthropic import Anthropic

LOGGER = logging.getLogger(__name__)

# ─── Curated source library ───────────────────────────────────────────────────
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

# ─── Source authority tiers ───────────────────────────────────────────────────
SOURCE_TIERS: Dict[str, float] = {
    # Tier 1 — 1.0 — Primary wire / top editorial
    "BBC": 1.0, "BBC News": 1.0, "BBC Technology": 1.0, "BBC Sport": 1.0,
    "Bloomberg": 1.0, "Reuters": 1.0, "Associated Press": 1.0, "AP News": 1.0,
    "Financial Times": 1.0, "The Wall Street Journal": 1.0,
    # Tier 2 — 0.8 — Major quality outlets
    "The Guardian": 0.8, "Guardian": 0.8, "CNBC": 0.8, "Axios": 0.8,
    "Al Jazeera": 0.8, "NPR": 0.8, "Politico": 0.8, "The Hill": 0.8,
    "Vox": 0.8, "Forbes": 0.8, "MIT Technology Review": 0.8, "MIT Tech Review": 0.8,
    "MarketWatch": 0.8, "The Economist": 0.8, "The Independent": 0.8,
    # Tier 3 — 0.6 — Quality vertical / trade press
    "TechCrunch": 0.6, "The Verge": 0.6, "Wired": 0.6, "Ars Technica": 0.6,
    "VentureBeat": 0.6, "Engadget": 0.6, "9to5Mac": 0.6, "MacRumors": 0.6,
    "CoinDesk": 0.6, "CoinTelegraph": 0.6, "Cointelegraph": 0.6, "Decrypt": 0.6,
    "Bitcoin Magazine": 0.6, "New Scientist": 0.6, "Science Daily": 0.6,
    "ScienceDaily": 0.6, "ESPN": 0.6,
    # Tier 4 — 0.4 — Entertainment / niche
    "IGN": 0.4, "Kotaku": 0.4, "Polygon": 0.4, "Variety": 0.4,
    "Rolling Stone": 0.4, "Hacker News": 0.4,
}
DEFAULT_SOURCE_TIER = 0.4
DEDUP_THRESHOLD = 0.88

_DEFAULT_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; DailyBriefBot/1.0)"}
_GOOGLE_NEWS_RSS = "https://news.google.com/rss/search?q={query}&hl=en&gl=US&ceid=US:en"

_HAIKU_FILTER_SYSTEM = (
    "You are a ruthless news editor scoring story relevance. Return JSON only, no other text."
)

# Used as fallback when batch scoring fails
_HAIKU_FILTER_PROMPT = """\
Topic: {topic}
Source: {source}
Story title: {title}
Story summary: {summary}

Score this story's relevance to the topic.

Return this exact JSON:
{{
  "is_core_topic": true or false,
  "relevance_score": integer 0-10,
  "reason": "one sentence"
}}

Scoring guide:
- 8-10: The topic is the primary subject of the story
- 5-7: The topic is a significant but not primary subject
- 1-4: The topic is mentioned incidentally or in passing
- 0: No meaningful relevance

Set is_core_topic to true only if relevance_score >= 7."""

# Primary: score all stories for a topic in one comparative call
_HAIKU_BATCH_PROMPT = """\
Topic: {topic}
Score each of these {n} stories for relevance to the topic.
You can see all stories at once — use that to score them comparatively.

Return a JSON array in the same order as the input, each item:
{{"index": 0, "relevance_score": 8, "is_core_topic": true, "reason": "one sentence"}}

Scoring guide:
- 8-10: Topic is the primary subject
- 5-7: Topic is significant but not primary
- 1-4: Topic mentioned incidentally
- 0: No meaningful relevance

Set is_core_topic = true only if relevance_score >= 7.

Stories:
{stories}"""

_anthropic_client: Optional[Anthropic] = None


def _get_anthropic_client() -> Anthropic:
    global _anthropic_client
    if _anthropic_client is None:
        _anthropic_client = Anthropic()
    return _anthropic_client


# ─── Text utilities ───────────────────────────────────────────────────────────

def _clean_text(value: str) -> str:
    text = html.unescape(value or "")
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _normalize_title(title: str) -> str:
    title = _clean_text(title).lower()
    title = re.sub(r"[^a-z0-9\s]", "", title)
    return re.sub(r"\s+", " ", title).strip()


def age_label(published_dt: datetime) -> str:
    """Human-readable age string for use in spoken scripts and prompts."""
    if published_dt.tzinfo is None:
        published_dt = published_dt.replace(tzinfo=timezone.utc)
    delta = datetime.now(timezone.utc) - published_dt
    total_seconds = int(delta.total_seconds())
    if total_seconds < 3600:
        mins = max(1, total_seconds // 60)
        return f"{mins} minute{'s' if mins != 1 else ''} ago"
    if total_seconds < 86400:
        hrs = total_seconds // 3600
        return f"{hrs} hour{'s' if hrs != 1 else ''} ago"
    return "yesterday"


def _is_duplicate(title: str, existing_titles: List[str], threshold: float = DEDUP_THRESHOLD) -> bool:
    normalized = _normalize_title(title)
    for existing in existing_titles:
        if SequenceMatcher(None, normalized, existing).ratio() >= threshold:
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


# ─── Source authority ─────────────────────────────────────────────────────────

def get_source_tier(source_name: str) -> float:
    """Case-insensitive lookup with fallback to DEFAULT_SOURCE_TIER."""
    lower = source_name.lower()
    for key, value in SOURCE_TIERS.items():
        if key.lower() == lower:
            return value
    return DEFAULT_SOURCE_TIER


# ─── Haiku relevance pre-filter ───────────────────────────────────────────────

def _score_story_haiku(story: Dict, topic: str) -> Dict:
    """Single Haiku API call to score one story's relevance. Used as batch fallback."""
    client = _get_anthropic_client()
    source_val = story.get("source", "")
    source_name = source_val if isinstance(source_val, str) else source_val.get("title", "")
    try:
        response = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=150,
            system=_HAIKU_FILTER_SYSTEM,
            messages=[{
                "role": "user",
                "content": _HAIKU_FILTER_PROMPT.format(
                    topic=topic,
                    source=source_name,
                    title=story.get("title", ""),
                    summary=story.get("description", story.get("summary", ""))[:500],
                ),
            }],
        )
        text = response.content[0].text.strip()
        # Haiku sometimes wraps response in ```json ... ``` fences
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()
        scored = json.loads(text)
        story["haiku_relevance_score"] = int(scored["relevance_score"])
        story["haiku_reason"] = scored.get("reason", "")
    except Exception as exc:
        LOGGER.warning(
            "Haiku scoring failed for '%s': %s — keeping story (fail open).",
            story.get("title", ""), exc,
        )
        story["haiku_relevance_score"] = 7  # fail open: above threshold, story survives
    return story


def haiku_relevance_filter(stories: List[Dict], topic: str, threshold: int = 6) -> List[Dict]:
    """
    Score all stories for a topic in a single comparative Haiku API call.
    Falls back to individual scoring per-story if batch parse fails.
    Returns only stories with relevance_score >= threshold.
    """
    if not stories:
        return []

    # Build story list for batch prompt
    story_lines = []
    for i, s in enumerate(stories):
        source_val = s.get("source", "")
        source_name = source_val if isinstance(source_val, str) else source_val.get("title", "")
        title = s.get("title", "")
        summary = s.get("description", s.get("summary", ""))[:500]
        story_lines.append(f"{i}. [{source_name}] {title}: {summary}")

    prompt = _HAIKU_BATCH_PROMPT.format(
        topic=topic,
        n=len(stories),
        stories="\n".join(story_lines),
    )

    client = _get_anthropic_client()
    batch_ok = False
    try:
        response = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=max(500, len(stories) * 80),
            system=_HAIKU_FILTER_SYSTEM,
            messages=[{"role": "user", "content": prompt}],
        )
        text = response.content[0].text.strip()
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()
        scores = json.loads(text)

        for item in scores:
            idx = int(item["index"])
            if 0 <= idx < len(stories):
                stories[idx]["haiku_relevance_score"] = int(item["relevance_score"])
                stories[idx]["haiku_reason"] = item.get("reason", "")

        # Any story the batch didn't score gets fail-open
        for story in stories:
            if "haiku_relevance_score" not in story:
                story["haiku_relevance_score"] = 7
                story["haiku_reason"] = ""

        batch_ok = True

    except Exception as exc:
        LOGGER.warning(
            "Haiku batch scoring failed for topic '%s': %s — falling back to individual scoring.",
            topic, exc,
        )

    if not batch_ok:
        for story in stories:
            _score_story_haiku(story, topic)

    results = [s for s in stories if s.get("haiku_relevance_score", 0) >= threshold]
    LOGGER.info(
        "Haiku filter '%s': %d/%d stories kept (threshold=%d, batch=%s).",
        topic, len(results), len(stories), threshold, batch_ok,
    )
    return results


# ─── Story scoring and ranking ────────────────────────────────────────────────

def score_story(story: Dict, now: datetime, recency_half_life_hours: float) -> float:
    """Returns a composite quality score 0.0–1.0. Higher is better."""
    source_val = story.get("source", "")
    source_name = source_val if isinstance(source_val, str) else source_val.get("title", "")
    source_score = get_source_tier(source_name)

    haiku_score = story.get("haiku_relevance_score", 5) / 10.0

    recency_score = 0.5  # neutral for unknown age
    published = story.get("published_at", "")
    if published:
        try:
            pub_dt = datetime.fromisoformat(published)
            if pub_dt.tzinfo is None:
                pub_dt = pub_dt.replace(tzinfo=timezone.utc)
            hours_old = (now - pub_dt).total_seconds() / 3600
            recency_score = math.exp(-hours_old / recency_half_life_hours)
        except (ValueError, TypeError):
            pass

    return round((source_score * 0.30) + (haiku_score * 0.50) + (recency_score * 0.20), 4)


def score_and_rank(
    stories: List[Dict],
    topic: str,
    recency_half_life_hours: float = 6.0,
) -> List[Dict]:
    """Add 'quality_score' to each story and return sorted descending."""
    now = datetime.now(timezone.utc)
    for story in stories:
        story["quality_score"] = score_story(story, now, recency_half_life_hours)
    return sorted(stories, key=lambda s: s["quality_score"], reverse=True)


# ─── Curated feed → topic assignment ─────────────────────────────────────────

def haiku_classify_topic(story: Dict, user_topics: List[str]) -> Optional[str]:
    """Ask Haiku which topic a story primarily belongs to. Returns topic name or None."""
    client = _get_anthropic_client()
    prompt = (
        f"Story title: {story.get('title', '')}\n"
        f"Story summary: {story.get('description', story.get('summary', ''))[:300]}\n\n"
        f"Available topics: {', '.join(user_topics)}\n\n"
        "Which single topic from the list above is this story PRIMARILY about?\n"
        "If it does not primarily belong to any of them, answer \"none\".\n"
        "Answer with only the topic name or \"none\". No other text."
    )
    try:
        response = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=20,
            messages=[{"role": "user", "content": prompt}],
        )
        answer = response.content[0].text.strip()
        return answer if answer in user_topics else None
    except Exception as exc:
        LOGGER.warning("Haiku topic classification failed: %s", exc)
        return None


def assign_story_to_topic(story: Dict, user_topics: List[str]) -> Optional[str]:
    """
    Return the best-matching topic name, or None if the story fits no topic.
    Pass 1: keyword match on title+description (free).
    Pass 2: Haiku classification only when Pass 1 is ambiguous (multiple matches).
    """
    title = story.get("title", "").lower()
    description = story.get("description", story.get("summary", "")).lower()
    text = title + " " + description

    matches = [t for t in user_topics if t.lower() in text]

    if len(matches) == 1:
        return matches[0]
    elif len(matches) == 0:
        return None
    else:
        return haiku_classify_topic(story, user_topics)


# ─── Deduplication ────────────────────────────────────────────────────────────

def deduplicate_within_bucket(stories: List[Dict]) -> List[Dict]:
    """Remove near-duplicate stories within a single topic bucket."""
    seen_titles: List[str] = []
    unique: List[Dict] = []
    for story in stories:
        title = story.get("title", "")
        if not _is_duplicate(title, seen_titles):
            seen_titles.append(_normalize_title(title))
            unique.append(story)
    return unique


def remove_cross_topic_duplicates(topic_buckets: Dict[str, List[Dict]]) -> Dict[str, List[Dict]]:
    """
    Ensure the same story doesn't appear in two different topic segments.
    First topic in the user's list wins (preserves ordering preference).
    """
    seen_urls: set = set()
    seen_titles: List[str] = []

    for topic in topic_buckets:
        unique: List[Dict] = []
        for story in topic_buckets[topic]:
            url = story.get("link", story.get("url", ""))
            title = story.get("title", "")

            if (url and url in seen_urls) or _is_duplicate(title, seen_titles):
                continue

            if url:
                seen_urls.add(url)
            seen_titles.append(_normalize_title(title))
            unique.append(story)

        topic_buckets[topic] = unique

    return topic_buckets


# ─── Duration allocation ──────────────────────────────────────────────────────

def allocate_duration(topic_buckets: Dict[str, List[Dict]], total_seconds: int) -> Dict[str, int]:
    """
    Distribute total_seconds across topics, weighted by story count.
    Topics with zero stories are excluded.
    Min: 30s per topic. Max: 40% of total.
    """
    active = {t: stories for t, stories in topic_buckets.items() if stories}
    if not active:
        return {}

    total_stories = sum(len(s) for s in active.values())
    ceiling = total_seconds * 0.4

    return {
        t: int(max(30, min((len(stories) / total_stories) * total_seconds, ceiling)))
        for t, stories in active.items()
    }


# ─── Feed fetching ────────────────────────────────────────────────────────────

def _stories_from_feed(
    feed_url: str,
    source_label: str,
    max_stories: int,
    kept_titles: List[str],
    timeout_seconds: int,
    recency_hours: int = 24,
) -> List[Dict]:
    """Fetch an RSS/Atom feed and return deduplicated stories."""
    try:
        response = requests.get(feed_url, headers=_DEFAULT_HEADERS, timeout=timeout_seconds)
        response.raise_for_status()
    except requests.RequestException as exc:
        LOGGER.error("Failed to fetch %s (%s): %s", source_label, feed_url, exc)
        return []

    parsed = feedparser.parse(response.content)
    entries = _filter_recent_entries(list(parsed.entries), source_label, recency_hours)

    stories: List[Dict] = []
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

        stories.append({
            "title": title,
            "description": description,
            "source": source_label,
            "published_at": published_at.isoformat() if published_at else "",
        })
        kept_titles.append(_normalize_title(title))

    return stories


def _fetch_google_news_topic(
    topic: str,
    max_stories: int,
    kept_titles: List[str],
    timeout_seconds: int,
    recency_hours: int = 24,
) -> List[Dict]:
    """Fetch Google News RSS for a specific topic keyword."""
    url = _GOOGLE_NEWS_RSS.format(query=quote_plus(topic))

    try:
        response = requests.get(url, headers=_DEFAULT_HEADERS, timeout=timeout_seconds)
        response.raise_for_status()
    except requests.RequestException as exc:
        LOGGER.error("Google News topic fetch failed for '%s': %s", topic, exc)
        return []

    parsed = feedparser.parse(response.content)
    entries = _filter_recent_entries(list(parsed.entries), f"Google News ({topic})", recency_hours)

    stories: List[Dict] = []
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
        source_label = outlet if outlet else f"Google News ({topic})"

        stories.append({
            "title": title,
            "description": description,
            "source": source_label,
            "topic": topic,
            "published_at": published_at.isoformat() if published_at else "",
        })
        kept_titles.append(_normalize_title(title))

        if len(stories) >= max_stories:
            break

    LOGGER.info("Google News '%s': %d stories fetched.", topic, len(stories))
    return stories


# ─── New: per-topic aggregation pipeline ─────────────────────────────────────

def aggregate_stories_per_topic(
    topics: List[str],
    sources: Optional[List[str]],
    recency_hours: int,
    timeout_seconds: int = 15,
) -> Dict[str, List[Dict]]:
    """
    Aggregate news into topic-separated buckets with Haiku relevance filtering,
    source authority scoring, and two-pass deduplication.

    Returns {topic: [ranked stories]} — ready for allocate_duration() and
    generate_script_segmented().
    """
    topic_buckets: Dict[str, List[Dict]] = {topic: [] for topic in topics}
    half_life = max(1.0, recency_hours / 2.0)

    # Step 1: Google News per topic → Haiku filter → score and rank
    for topic in topics:
        raw = _fetch_google_news_topic(
            topic, max_stories=15, kept_titles=[], timeout_seconds=timeout_seconds,
            recency_hours=recency_hours,
        )
        filtered = haiku_relevance_filter(raw, topic)

        # Recency fallback: if too few pass the filter, expand the fetch pool
        if len(filtered) < 3 and recency_hours < 24:
            LOGGER.info(
                "Topic '%s': only %d stories after Haiku filter; expanding fetch to 30.",
                topic, len(filtered),
            )
            raw_extended = _fetch_google_news_topic(
                topic, max_stories=30, kept_titles=[], timeout_seconds=timeout_seconds,
                recency_hours=recency_hours,
            )
            filtered = haiku_relevance_filter(raw_extended, topic)

        topic_buckets[topic] = score_and_rank(filtered, topic, recency_half_life_hours=half_life)[:10]

    # Step 2: Curated feeds → route each story into the best-matching topic bucket
    selected_sources = sources if sources is not None else list(RSS_FEEDS.keys())
    curated_kept_titles: List[str] = []

    for source_name in selected_sources:
        feed_url = RSS_FEEDS.get(source_name)
        if not feed_url:
            LOGGER.warning("Unknown source '%s'; skipping.", source_name)
            continue
        source_stories = _stories_from_feed(
            feed_url, source_name, 2, curated_kept_titles, timeout_seconds, recency_hours,
        )
        for story in source_stories:
            best_topic = assign_story_to_topic(story, topics)
            if best_topic:
                topic_buckets[best_topic].append(story)

    # Step 3: Dedup within each bucket
    for topic in topic_buckets:
        topic_buckets[topic] = deduplicate_within_bucket(topic_buckets[topic])

    # Step 4: Cross-topic dedup — same story must not appear in two segments
    topic_buckets = remove_cross_topic_duplicates(topic_buckets)

    for topic, stories in topic_buckets.items():
        LOGGER.info("Bucket '%s': %d stories after full pipeline.", topic, len(stories))

    return topic_buckets


# ─── Legacy: flat aggregation (no-topics path) ───────────────────────────────

def aggregate_stories(
    stories_per_source: int = 5,
    sources: Optional[List[str]] = None,
    topics: Optional[List[str]] = None,
    recency_hours: int = 24,
    timeout_seconds: int = 15,
) -> List[Dict]:
    """
    Aggregate news stories from two layers:
    - Topic layer (Google News RSS): one query per user topic, pulls from across the web
    - Source layer (curated RSS feeds): adds authority from established outlets

    If topics are set, they drive primary coverage (4 stories/topic).
    Sources layer on top with 2–3 stories each for breadth.
    If no topics, sources are primary (stories_per_source each).
    """
    stories: List[Dict] = []
    kept_titles: List[str] = []

    # --- Topic layer (Google News) ---
    if topics:
        per_topic = max(3, stories_per_source)
        for topic in topics:
            topic_stories = _fetch_google_news_topic(
                topic, per_topic, kept_titles, timeout_seconds, recency_hours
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


def fetch_latest_for_breaking(topic: str, recency_minutes: int = 35) -> list:
    """
    Lightweight fetch for breaking alert checks. No Haiku pre-filter.
    Returns up to 5 recent stories for the topic.
    Each story dict: {title, url, source, published (datetime UTC-aware), summary}
    """
    url = _GOOGLE_NEWS_RSS.format(query=quote_plus(topic))
    try:
        resp = requests.get(url, headers=_DEFAULT_HEADERS, timeout=8)
        resp.raise_for_status()
        feed = feedparser.parse(resp.content)
    except Exception:
        LOGGER.warning("fetch_latest_for_breaking: fetch failed for topic=%s", topic)
        return []
    if getattr(feed, "bozo", False):
        LOGGER.warning(
            "fetch_latest_for_breaking: bozo feed for topic=%s: %s",
            topic, getattr(feed, "bozo_exception", "unknown")
        )

    cutoff = datetime.now(timezone.utc) - timedelta(minutes=recency_minutes)
    results = []
    for entry in feed.entries[:15]:
        published = _entry_published_datetime(entry)
        if not published:
            continue
        pub_utc = published if published.tzinfo else published.replace(tzinfo=timezone.utc)
        if pub_utc < cutoff:
            continue
        source_obj = getattr(entry, "source", None)
        source = (
            source_obj.get("title") if isinstance(source_obj, dict)
            else getattr(source_obj, "title", None)
        ) or "Unknown"
        title = _clean_text(getattr(entry, "title", "") or "")
        summary = _clean_text(getattr(entry, "summary", "") or "")[:400]
        link = getattr(entry, "link", "") or ""
        if not title:
            continue
        results.append({
            "title": title,
            "url": link,
            "source": source,
            "published": pub_utc,
            "summary": summary,
        })
        if len(results) >= 5:
            break
    return results
