"""SQLite storage for bug reports, votes, DM reminders and notifications."""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import issues
from .util import is_email, parse_iso


# Set to use a directory other than DATA_DIR's.
DEFAULT_DATA_DIR: Optional[Path] = None


def data_dir() -> Path:
    """Where the database and diagnostic bundles live: DATA_DIR, else ./data."""
    return DEFAULT_DATA_DIR or Path(os.environ.get("DATA_DIR") or "data")


def db_path() -> Path:
    """debugarr.db in the data directory; a database named debuggarr.db
    that is already there is used instead."""
    other = data_dir() / "debuggarr.db"
    return other if other.exists() else data_dir() / "debugarr.db"


def bundles_dir(bug_id: str) -> Path:
    return data_dir() / "bundles" / bug_id


def get_connection() -> sqlite3.Connection:
    data_dir().mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path()), timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _add_column_if_missing(conn: sqlite3.Connection, column: str, coltype: str) -> None:
    try:
        conn.execute(f"ALTER TABLE bugs ADD COLUMN {column} {coltype}")
    except sqlite3.OperationalError as exc:
        if "duplicate column" not in str(exc).lower():
            raise


def init_db() -> None:
    conn = get_connection()
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bugs (
                id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                reporter_discord_id TEXT,
                reporter_label TEXT NOT NULL,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'open',
                container_hint TEXT,
                bundle_path TEXT,
                diagnostics_status TEXT NOT NULL DEFAULT 'pending',
                message_id TEXT,
                channel_id TEXT,
                created_at TEXT NOT NULL,
                resolved_at TEXT,
                upvote_user_ids TEXT NOT NULL DEFAULT '[]',
                downvote_user_ids TEXT NOT NULL DEFAULT '[]'
            )
            """
        )
        # Added later than the original schema - migrate existing DBs in place.
        _add_column_if_missing(conn, "fix_description", "TEXT")
        _add_column_if_missing(conn, "fixed_at", "TEXT")
        _add_column_if_missing(conn, "admin_dm_message_id", "TEXT")
        _add_column_if_missing(conn, "seerr_issue_id", "TEXT")
        _add_column_if_missing(conn, "reopen_reason", "TEXT")
        _add_column_if_missing(conn, "topic", "TEXT")
        _add_column_if_missing(conn, "triage", "TEXT")
        # Reporter names are shown publicly: an email address is never kept as one.
        for row in conn.execute("SELECT id, reporter_label FROM bugs WHERE reporter_label LIKE '%@%'").fetchall():
            if is_email(row[1]):
                conn.execute("UPDATE bugs SET reporter_label = 'Seerr user' WHERE id = ?", (row[0],))
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS dm_reminders (
                message_id TEXT PRIMARY KEY,
                expires_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS integration_reviews (
                review_id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                title TEXT NOT NULL,
                summary TEXT NOT NULL,
                details TEXT NOT NULL,
                actions TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                decision TEXT,
                decided_by TEXT,
                created_at TEXT NOT NULL,
                decided_at TEXT,
                dm_message_id TEXT,
                result TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS integration_notifications (
                source TEXT NOT NULL,
                notification_id TEXT NOT NULL,
                message_ids TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL,
                resolved_at TEXT,
                PRIMARY KEY (source, notification_id)
            )
            """
        )
        issues.init_table(conn)
        conn.commit()
    finally:
        conn.close()


def notification_code(source: str, notification_id: str) -> str:
    """Short code the admin types to dismiss an integration notification."""
    return "N" + hashlib.sha1(f"{source}/{notification_id}".encode()).hexdigest()[:6].upper()


def notification_reminder_ttl(payload: Dict[str, Any]) -> Optional[datetime.timedelta]:
    """Return a temporary notification lifetime, preserving the one-day default."""
    if not payload.get("transient"):
        if "expires_in_hours" in payload:
            raise ValueError("expires_in_hours requires transient=true")
        return None

    hours = payload.get("expires_in_hours", 24)
    if isinstance(hours, bool) or not isinstance(hours, int) or not 1 <= hours <= 720:
        raise ValueError("expires_in_hours must be an integer from 1 to 720")
    return datetime.timedelta(hours=hours)


def add_dm_reminder(message_id: str, expires_at: str) -> None:
    conn = get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO dm_reminders (message_id, expires_at) VALUES (?, ?)",
            (message_id, expires_at),
        )
        conn.commit()
    finally:
        conn.close()


def pop_expired_dm_reminders(now_iso: str) -> List[str]:
    conn = get_connection()
    try:
        rows = conn.execute("SELECT message_id FROM dm_reminders WHERE expires_at <= ?", (now_iso,)).fetchall()
        ids = [row[0] for row in rows]
        conn.execute("DELETE FROM dm_reminders WHERE expires_at <= ?", (now_iso,))
        conn.commit()
        return ids
    finally:
        conn.close()


def delete_bug(bug_id: str) -> None:
    conn = get_connection()
    try:
        conn.execute("DELETE FROM bugs WHERE id = ?", (bug_id,))
        conn.commit()
    finally:
        conn.close()


def insert_bug(bug: Dict[str, Any]) -> None:
    conn = get_connection()
    try:
        conn.execute(
            """
            INSERT INTO bugs (
                id, source, reporter_discord_id, reporter_label, title, description,
                status, created_at, upvote_user_ids, downvote_user_ids, diagnostics_status, topic
            ) VALUES (?, ?, ?, ?, ?, ?, 'open', ?, '[]', '[]', 'pending', ?)
            """,
            (
                bug["id"], bug["source"], bug.get("reporter_discord_id"),
                bug["reporter_label"], bug["title"], bug["description"], bug["created_at"],
                bug.get("topic"),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def get_bug(bug_id: str) -> Optional[Dict[str, Any]]:
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM bugs WHERE id = ?", (bug_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_bug_by_message_id(message_id: str) -> Optional[Dict[str, Any]]:
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM bugs WHERE message_id = ?", (message_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_bug_by_seerr_issue_id(seerr_issue_id: str) -> Optional[Dict[str, Any]]:
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM bugs WHERE seerr_issue_id = ?", (seerr_issue_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def list_open_bugs_ordered() -> List[Dict[str, Any]]:
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT * FROM bugs WHERE status = 'open' ORDER BY created_at ASC"
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def update_bug_fields(bug_id: str, **fields: Any) -> None:
    if not fields:
        return
    conn = get_connection()
    try:
        columns = ", ".join(f"{key} = ?" for key in fields)
        values = list(fields.values()) + [bug_id]
        conn.execute(f"UPDATE bugs SET {columns} WHERE id = ?", values)
        conn.commit()
    finally:
        conn.close()


def apply_vote(bug_id: str, user_id: str, direction: str) -> None:
    bug = get_bug(bug_id)
    if not bug:
        return
    up = set(json.loads(bug["upvote_user_ids"]))
    down = set(json.loads(bug["downvote_user_ids"]))
    if direction == "up":
        up.add(user_id)
        down.discard(user_id)
    else:
        down.add(user_id)
        up.discard(user_id)
    update_bug_fields(
        bug_id,
        upvote_user_ids=json.dumps(sorted(up)),
        downvote_user_ids=json.dumps(sorted(down)),
    )


def remove_vote(bug_id: str, user_id: str, direction: str) -> None:
    bug = get_bug(bug_id)
    if not bug:
        return
    up = set(json.loads(bug["upvote_user_ids"]))
    down = set(json.loads(bug["downvote_user_ids"]))
    if direction == "up":
        up.discard(user_id)
    else:
        down.discard(user_id)
    update_bug_fields(
        bug_id,
        upvote_user_ids=json.dumps(sorted(up)),
        downvote_user_ids=json.dumps(sorted(down)),
    )


def toggle_vote(bug_id: str, user_id: str, direction: str) -> None:
    """A vote button: pressing your current vote takes it back, pressing the
    other one switches it."""
    bug = get_bug(bug_id)
    if not bug:
        return
    voted = user_id in json.loads(bug["upvote_user_ids" if direction == "up" else "downvote_user_ids"])
    if voted:
        remove_vote(bug_id, user_id, direction)
    else:
        apply_vote(bug_id, user_id, direction)


def closed_at(bug: Dict[str, Any]) -> Optional[datetime.datetime]:
    return parse_iso(bug.get("fixed_at") if bug["status"] == "fixed" else bug.get("resolved_at"))


def closed_bug_visible(bug: Dict[str, Any], now: Optional[datetime.datetime] = None) -> bool:
    """A fixed or resolved bug stays on the board for FIXED_BUG_RETENTION."""
    if bug["status"] not in ("fixed", "resolved"):
        return False
    when = closed_at(bug)
    now = now or datetime.datetime.now(datetime.timezone.utc)
    return bool(when and now - when < FIXED_BUG_RETENTION)


DEFAULT_REPORT_TOPICS = ("Movies & TV", "Music", "Audiobooks", "Requests", "Something else")


def parse_report_topics(value: str) -> Dict[str, List[str]]:
    """REPORT_TOPICS, e.g. "Movies & TV=plex,sonarr,radarr;Music=lidarr;Other=":
    each topic a member can pick on /report-bug, with the containers whose
    logs it collects (Discord allows 25 choices)."""
    topics: Dict[str, List[str]] = {}
    for part in (value or "").split(";"):
        name, _, containers = part.partition("=")
        name = name.strip()[:100]
        if name and name not in topics:
            topics[name] = [c.strip() for c in containers.split(",") if c.strip()]
    if not topics:
        topics = {name: [] for name in DEFAULT_REPORT_TOPICS}
    return dict(list(topics.items())[:25])


def list_recent_closed_bugs(limit: int = 25) -> List[Dict[str, Any]]:
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT * FROM bugs WHERE status IN ('fixed', 'resolved', 'archived') "
            "ORDER BY COALESCE(fixed_at, resolved_at, created_at) DESC LIMIT ?", (limit,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def new_bug_id() -> str:
    for _ in range(5):
        candidate = uuid.uuid4().hex[:8]
        if not get_bug(candidate):
            return candidate
    return uuid.uuid4().hex[:12]


FIXED_BUG_RETENTION = datetime.timedelta(days=7)
