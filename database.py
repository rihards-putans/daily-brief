import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

LOGGER = logging.getLogger(__name__)

_DATA_DIR = Path("/data") if Path("/data").exists() else Path("~/ClaudeWorkspace/audio-briefing").expanduser()
DB_PATH = _DATA_DIR / "users.db"


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _normalize_csv(value: Optional[Any]) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, list):
        return ",".join(item.strip() for item in value if item and str(item).strip())
    return str(value)


def _ensure_user_columns(conn: sqlite3.Connection) -> None:
    rows = conn.execute("PRAGMA table_info(users)").fetchall()
    columns = {row["name"] for row in rows}

    if "daily_brief_count" not in columns:
        conn.execute("ALTER TABLE users ADD COLUMN daily_brief_count INTEGER DEFAULT 0")

    if "last_brief_date" not in columns:
        conn.execute("ALTER TABLE users ADD COLUMN last_brief_date TEXT")

    if "recency_hours" not in columns:
        conn.execute("ALTER TABLE users ADD COLUMN recency_hours INTEGER DEFAULT 24")
        conn.execute("UPDATE users SET recency_hours = 24 WHERE recency_hours IS NULL")

    if "voice_name" not in columns:
        conn.execute("ALTER TABLE users ADD COLUMN voice_name TEXT DEFAULT 'Charon'")

    if "breaking_alerts_enabled" not in columns:
        conn.execute("ALTER TABLE users ADD COLUMN breaking_alerts_enabled INTEGER DEFAULT 1")

    if "breaking_alert_count" not in columns:
        conn.execute("ALTER TABLE users ADD COLUMN breaking_alert_count INTEGER DEFAULT 0")

    if "seen_story_ids" not in columns:
        conn.execute("ALTER TABLE users ADD COLUMN seen_story_ids TEXT DEFAULT '[]'")

    conn.execute(
        """
        UPDATE users
        SET daily_brief_count = 0
        WHERE daily_brief_count IS NULL
        """
    )


def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id TEXT PRIMARY KEY,
                username TEXT,
                topics TEXT,
                sources TEXT,
                duration_minutes INTEGER DEFAULT 10,
                delivery_time TEXT,
                email TEXT,
                created_at TEXT,
                daily_brief_count INTEGER DEFAULT 0,
                last_brief_date TEXT,
                recency_hours INTEGER DEFAULT 24,
                voice_name TEXT DEFAULT 'Charon',
                breaking_alerts_enabled INTEGER DEFAULT 1,
                breaking_alert_count INTEGER DEFAULT 0,
                seen_story_ids TEXT DEFAULT '[]'
            )
            """
        )
        _ensure_user_columns(conn)
        conn.commit()


def create_user(
    user_id: str,
    username: Optional[str] = None,
    topics: Optional[Any] = None,
    sources: Optional[Any] = None,
    duration_minutes: int = 10,
    delivery_time: Optional[str] = None,
    email: Optional[str] = None,
    recency_hours: int = 24,
    voice_name: str = "Charon",
    breaking_alerts_enabled: int = 1,
) -> None:
    init_db()
    created_at = datetime.now(timezone.utc).isoformat()
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO users (
                user_id, username, topics, sources, duration_minutes, delivery_time, email, created_at,
                daily_brief_count, last_brief_date, recency_hours, voice_name,
                breaking_alerts_enabled, breaking_alert_count, seen_story_ids
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(user_id),
                username,
                _normalize_csv(topics),
                _normalize_csv(sources),
                int(duration_minutes),
                delivery_time,
                email,
                created_at,
                0,
                None,
                int(recency_hours),
                voice_name,
                int(breaking_alerts_enabled),
                0,
                "[]",
            ),
        )
        conn.commit()


def get_user(user_id: str) -> Optional[Dict[str, Any]]:
    init_db()
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE user_id = ?",
            (str(user_id),),
        ).fetchone()
    return dict(row) if row else None


def update_user(user_id: str, **fields: Any) -> bool:
    init_db()
    allowed = {
        "username", "topics", "sources", "duration_minutes", "delivery_time",
        "email", "daily_brief_count", "last_brief_date", "recency_hours",
        "voice_name", "breaking_alerts_enabled", "breaking_alert_count",
        "seen_story_ids",
    }
    updates: Dict[str, Any] = {}

    for key, value in fields.items():
        if key not in allowed:
            continue
        if key in {"topics", "sources"}:
            updates[key] = _normalize_csv(value)
        elif key in {"duration_minutes", "recency_hours"} and value is not None:
            updates[key] = int(value)
        else:
            updates[key] = value

    if not updates:
        return False

    set_clause = ", ".join(f"{key} = ?" for key in updates.keys())
    values = list(updates.values()) + [str(user_id)]

    with _connect() as conn:
        cursor = conn.execute(
            f"UPDATE users SET {set_clause} WHERE user_id = ?",
            values,
        )
        conn.commit()
        return cursor.rowcount > 0


def list_users() -> List[Dict[str, Any]]:
    init_db()
    with _connect() as conn:
        rows = conn.execute("SELECT * FROM users ORDER BY created_at ASC").fetchall()
    return [dict(row) for row in rows]


def reset_daily_brief_count() -> int:
    init_db()
    with _connect() as conn:
        cursor = conn.execute(
            "UPDATE users SET daily_brief_count = 0, breaking_alert_count = 0"
        )
        conn.commit()
        return cursor.rowcount if cursor.rowcount >= 0 else 0


def get_seen_story_ids(user_id: str) -> list:
    """Return non-expired seen story entries for user. Prunes >48h entries on read."""
    init_db()
    with _connect() as conn:
        row = conn.execute(
            "SELECT seen_story_ids FROM users WHERE user_id = ?", (str(user_id),)
        ).fetchone()
    if not row:
        return []
    try:
        entries = json.loads(row["seen_story_ids"] or "[]")
    except (json.JSONDecodeError, TypeError):
        return []
    cutoff = datetime.now(timezone.utc) - timedelta(hours=48)
    # datetime.fromisoformat preserves tz info from the +00:00 suffix (Python 3.11+)
    # Do NOT call .replace(tzinfo=...) on an already-aware datetime — raises TypeError
    pruned = []
    for e in entries:
        try:
            ts = datetime.fromisoformat(e["ts"])
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            if ts > cutoff:
                pruned.append(e)
        except (ValueError, KeyError):
            continue
    return pruned


def add_seen_story_ids(user_id: str, new_entries: list) -> None:
    """Append new entries to seen_story_ids, prune >48h, enforce 200-entry cap, write back."""
    existing = get_seen_story_ids(user_id)  # already pruned
    combined = existing + new_entries
    if len(combined) > 200:
        combined = combined[-200:]  # keep most recent
    with _connect() as conn:
        cursor = conn.execute(
            "UPDATE users SET seen_story_ids = ? WHERE user_id = ?",
            (json.dumps(combined), str(user_id)),
        )
        conn.commit()
    if cursor.rowcount == 0:
        LOGGER.warning(
            "add_seen_story_ids: no row found for user_id=%s — entries not written", user_id
        )


init_db()
