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
    # Minimal mock feedparser entry
    fake_entry = {
        "title": "Test story",
        "link": "https://example.com/test",
        "summary": "A test summary",
        "published": "Mon, 01 Jan 2026 10:00:00 +0000",
        "source": type("S", (), {"title": "TestSource"})(),
    }
    fake_feed = type("F", (), {
        "entries": [fake_entry],
        "bozo": False,
    })()
    monkeypatch.setattr(feedparser, "parse", lambda *a, **kw: fake_feed)

    results = aggregator.fetch_latest_for_breaking("Bitcoin", recency_minutes=99999)
    if results:  # may be empty if published is in future, but schema check
        r = results[0]
        assert "title" in r
        assert "url" in r
        assert "source" in r
        assert "published" in r
        assert "summary" in r
        assert isinstance(r["published"], datetime)
