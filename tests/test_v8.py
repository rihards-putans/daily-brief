import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Point database at a temp file for all tests
_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
os.environ["TEST_DB_PATH"] = _tmp.name
_tmp.close()

sys.path.insert(0, str(Path(__file__).parent.parent))

import database
database.DB_PATH = Path(os.environ["TEST_DB_PATH"])


def _fresh_user(uid="test1"):
    database.init_db()
    try:
        database.create_user(uid, username="tester")
    except Exception:
        pass
    return uid


# ── seen_story_ids ─────────────────────────────────────────────────────────────

def test_get_seen_story_ids_empty():
    uid = _fresh_user("u_seen_empty")
    result = database.get_seen_story_ids(uid)
    assert result == []


def test_add_and_get_seen_story_ids():
    uid = _fresh_user("u_seen_add")
    now = datetime.now(timezone.utc).isoformat()
    entries = [{"url": "https://example.com/1", "norm": "story-one", "ts": now}]
    database.add_seen_story_ids(uid, entries)
    result = database.get_seen_story_ids(uid)
    assert len(result) == 1
    assert result[0]["norm"] == "story-one"


def test_get_seen_story_ids_prunes_old_entries():
    uid = _fresh_user("u_seen_prune")
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=49)).isoformat()
    fresh_ts = datetime.now(timezone.utc).isoformat()
    entries = [
        {"url": "https://example.com/old", "norm": "old-story", "ts": old_ts},
        {"url": "https://example.com/new", "norm": "new-story", "ts": fresh_ts},
    ]
    database.add_seen_story_ids(uid, entries)
    result = database.get_seen_story_ids(uid)
    assert len(result) == 1
    assert result[0]["norm"] == "new-story"


def test_add_seen_story_ids_cap():
    uid = _fresh_user("u_seen_cap")
    now = datetime.now(timezone.utc).isoformat()
    entries = [{"url": f"https://example.com/{i}", "norm": f"story-{i}", "ts": now} for i in range(210)]
    database.add_seen_story_ids(uid, entries)
    result = database.get_seen_story_ids(uid)
    assert len(result) <= 200


# ── breaking_alert_count reset ─────────────────────────────────────────────────

def test_reset_daily_counts_resets_breaking_alert_count():
    uid = _fresh_user("u_reset")
    database.update_user(uid, breaking_alert_count=2)
    database.reset_daily_brief_count()
    user = database.get_user(uid)
    assert user["breaking_alert_count"] == 0
    assert user["daily_brief_count"] == 0


# ── breaking_alerts_enabled in update_user ────────────────────────────────────

def test_update_user_breaking_alerts_enabled():
    uid = _fresh_user("u_alerts_toggle")
    database.update_user(uid, breaking_alerts_enabled=0)
    user = database.get_user(uid)
    assert user["breaking_alerts_enabled"] == 0


# ── age_label ──────────────────────────────────────────────────────────────────

import aggregator

def test_age_label_minutes():
    dt = datetime.now(timezone.utc) - timedelta(minutes=25)
    assert "minute" in aggregator.age_label(dt)

def test_age_label_hours():
    dt = datetime.now(timezone.utc) - timedelta(hours=3)
    assert "hour" in aggregator.age_label(dt)

def test_age_label_yesterday():
    dt = datetime.now(timezone.utc) - timedelta(hours=26)
    assert aggregator.age_label(dt) == "yesterday"


# ── fetch_latest_for_breaking return schema ────────────────────────────────────

def test_fetch_latest_for_breaking_returns_correct_schema(monkeypatch):
    import feedparser
    import time as _time
    from feedparser.util import FeedParserDict

    # Use a published_parsed tuple close to "now" so it passes the recency filter
    # struct_time: (year, month, day, hour, min, sec, weekday, yearday, dst)
    # Use a date that will be within recency_minutes=99999 (any date in 2026 works)
    fake_entry = FeedParserDict({
        "title": "BTC drops 15% in one hour",
        "link": "https://bloomberg.com/test",
        "summary": "Bitcoin fell sharply.",
        "published_parsed": _time.struct_time((2026, 3, 22, 10, 0, 0, 6, 81, 0)),
        "source": FeedParserDict({"title": "Bloomberg"}),
    })
    fake_feed = FeedParserDict({
        "entries": [fake_entry],
        "bozo": False,
    })
    monkeypatch.setattr(feedparser, "parse", lambda *a, **kw: fake_feed)

    results = aggregator.fetch_latest_for_breaking("Bitcoin", recency_minutes=99999)
    assert len(results) == 1, f"Expected 1 result, got {len(results)}"
    r = results[0]
    assert "title" in r
    assert "url" in r
    assert "source" in r
    assert "published" in r
    assert "summary" in r
    assert isinstance(r["published"], datetime)


# ── parse_script_output ────────────────────────────────────────────────────────

import scriptwriter

def test_parse_script_output_with_metadata():
    raw = "Hello this is the script.\n\n---METADATA---\n{\"clip_topic\": \"Bitcoin\", \"clip_headline\": \"BTC drops\"}"
    script, meta = scriptwriter.parse_script_output(raw)
    assert script == "Hello this is the script."
    assert meta["clip_topic"] == "Bitcoin"
    assert meta["clip_headline"] == "BTC drops"


def test_parse_script_output_without_metadata():
    raw = "Hello this is the script."
    script, meta = scriptwriter.parse_script_output(raw)
    assert script == "Hello this is the script."
    assert meta == {}


def test_parse_script_output_malformed_json():
    raw = "Script text.\n\n---METADATA---\n{not valid json"
    script, meta = scriptwriter.parse_script_output(raw)
    assert script == "Script text."
    assert meta == {}


# ── format_source_card ─────────────────────────────────────────────────────────

def test_format_source_card_with_topics():
    from datetime import datetime, timezone
    buckets = {
        "Bitcoin": [
            {"title": "BTC drops 12%", "url": "https://bloomberg.com/1", "source": "Bloomberg",
             "published": datetime(2026, 3, 22, 8, 0, tzinfo=timezone.utc)},
        ],
        "AI": [
            {"title": "GPT-5 leaked", "url": "https://techcrunch.com/1", "source": "TechCrunch",
             "published": datetime(2026, 3, 22, 7, 0, tzinfo=timezone.utc)},
        ],
    }
    card = scriptwriter.format_source_card(buckets)
    assert "Bitcoin" in card
    assert "Bloomberg" in card
    assert "BTC drops 12%" in card
    assert "AI" in card


def test_format_source_card_flat_list():
    from datetime import datetime, timezone
    stories = [
        {"title": "Story one", "url": "https://bbc.com/1", "source": "BBC",
         "published": datetime(2026, 3, 22, 9, 0, tzinfo=timezone.utc)},
    ]
    card = scriptwriter.format_source_card(None, flat_stories=stories)
    assert "BBC" in card
    assert "Story one" in card


# ── breaking alert significance scoring ───────────────────────────────────────

def test_score_story_significance_returns_int(monkeypatch):
    """score_story_significance should return int 1-10."""
    import scheduler

    # Mock Anthropic to avoid real API call
    class FakeContent:
        text = "9"
    class FakeResponse:
        content = [FakeContent()]
    class FakeMessages:
        def create(self, **kw):
            return FakeResponse()
    class FakeClient:
        messages = FakeMessages()

    monkeypatch.setattr(scheduler, "_get_haiku_client", lambda: FakeClient())
    score = scheduler.score_story_significance("Bitcoin", "BTC drops 20%", "Bloomberg")
    assert isinstance(score, int)
    assert 1 <= score <= 10
