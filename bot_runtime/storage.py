"""SQLite persistence helpers and bounded fallback TTL dictionary."""

from __future__ import annotations

import collections
import collections.abc
import logging
import os
import threading
import time
from collections.abc import Callable

logger = logging.getLogger("fixupxer_bot")

_DELETE_TOKEN_TTL_SECONDS = 24 * 60 * 60

# Serializes SQLite writer/DDL operations inside sync functions executed via
# asyncio.to_thread. Never acquired across awaits or Telegram API calls.
_DB_LOCK = threading.Lock()
_DB_SCHEMA_VERSION = 1

_DB_SCHEMA = """
CREATE TABLE IF NOT EXISTS chats (
    chat_id INTEGER PRIMARY KEY,
    chat_title TEXT,
    chat_type TEXT,
    member_count INTEGER DEFAULT 0,
    first_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    last_active TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    username TEXT,
    first_name TEXT,
    last_name TEXT,
    first_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    last_active TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS conversions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    user_id INTEGER,
    chat_id INTEGER,
    original_url TEXT,
    converted_url TEXT,
    FOREIGN KEY (user_id) REFERENCES users (user_id),
    FOREIGN KEY (chat_id) REFERENCES chats (chat_id)
);
CREATE TABLE IF NOT EXISTS delete_tokens (
    bot_message_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    ts INTEGER NOT NULL DEFAULT (strftime('%s','now')),
    PRIMARY KEY (chat_id, bot_message_id)
);
CREATE INDEX IF NOT EXISTS idx_delete_tokens_ts ON delete_tokens(ts);
CREATE INDEX IF NOT EXISTS idx_conversions_chat_id ON conversions(chat_id);
CREATE INDEX IF NOT EXISTS idx_conversions_user_id ON conversions(user_id);
"""


class FallbackTTLDict(collections.abc.MutableMapping):
    """Bounded in-memory TTL dict exposing plain values when cachetools is absent."""

    def __init__(
        self,
        maxsize: int,
        ttl: float,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.maxsize = maxsize
        self.ttl = ttl
        self._clock = time.monotonic if clock is None else clock
        self._data: collections.OrderedDict = collections.OrderedDict()

    def _prune(self, now: float | None = None) -> None:
        now = self._clock() if now is None else now
        expired = [k for k, (_, exp) in self._data.items() if exp <= now]
        for k in expired:
            self._data.pop(k, None)

    def __getitem__(self, key):
        now = self._clock()
        entry = self._data.get(key)
        if entry is None:
            raise KeyError(key)
        value, exp = entry
        if exp <= now:
            self._data.pop(key, None)
            raise KeyError(key)
        self._data.move_to_end(key)
        return value

    def __setitem__(self, key, value) -> None:
        now = self._clock()
        self._prune(now)
        self._data[key] = (value, now + self.ttl)
        self._data.move_to_end(key)
        while len(self._data) > self.maxsize:
            self._data.popitem(last=False)

    def __delitem__(self, key) -> None:
        del self._data[key]

    def __iter__(self):
        self._prune()
        return iter(list(self._data.keys()))

    def __len__(self) -> int:
        self._prune()
        return len(self._data)

    def clear(self) -> None:
        self._data.clear()


def init_db_at(path: str, connect_fn) -> None:
    with _DB_LOCK:
        # New databases get private permissions; existing databases are preserved.
        descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(descriptor)
        conn = connect_fn()
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_DB_SCHEMA)
            current_version = conn.execute("PRAGMA user_version").fetchone()[0]
            if current_version < _DB_SCHEMA_VERSION:
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_conversions_chat_id ON conversions(chat_id)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_conversions_user_id ON conversions(user_id)"
                )
                conn.execute(f"PRAGMA user_version = {_DB_SCHEMA_VERSION}")
            conn.commit()
        finally:
            conn.close()
    logger.info("Database initialised at %s", path)


def track_user_sync(connect_fn, user_id, username, first_name, last_name) -> None:
    with _DB_LOCK:
        conn = connect_fn()
        try:
            conn.execute(
                "INSERT INTO users (user_id, username, first_name, last_name) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET "
                "  username = excluded.username, "
                "  first_name = excluded.first_name, "
                "  last_name = excluded.last_name, "
                "  last_active = CURRENT_TIMESTAMP",
                (user_id, username, first_name, last_name),
            )
            conn.commit()
        finally:
            conn.close()


def track_chat_sync(connect_fn, chat_id, chat_title, chat_type) -> None:
    with _DB_LOCK:
        conn = connect_fn()
        try:
            conn.execute(
                "INSERT INTO chats (chat_id, chat_title, chat_type) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(chat_id) DO UPDATE SET "
                "  chat_title = excluded.chat_title, "
                "  last_active = CURRENT_TIMESTAMP",
                (chat_id, chat_title, chat_type),
            )
            conn.commit()
        finally:
            conn.close()


def track_conversion_sync(connect_fn, user_id, chat_id, _original_url, _converted_url) -> None:
    with _DB_LOCK:
        conn = connect_fn()
        try:
            conn.execute(
                "INSERT INTO conversions (user_id, chat_id, original_url, converted_url) "
                "VALUES (?, ?, ?, ?)",
                # Keep the schema and old rows compatible, but new statistics need
                # only identity/time/counts, not the contents of users' links.
                (user_id, chat_id, None, None),
            )
            conn.commit()
        finally:
            conn.close()


def delete_token_save_sync(connect_fn, bot_msg_id, chat_id, user_id) -> None:
    with _DB_LOCK:
        conn = connect_fn()
        try:
            # Opportunistic cleanup: drop tokens older than 24 hours.
            conn.execute(
                "DELETE FROM delete_tokens "
                "WHERE ts < CAST(strftime('%s','now') AS INTEGER) - ?",
                (_DELETE_TOKEN_TTL_SECONDS,),
            )
            conn.execute(
                "INSERT OR REPLACE INTO delete_tokens (bot_message_id, chat_id, user_id) "
                "VALUES (?, ?, ?)",
                (bot_msg_id, chat_id, user_id),
            )
            conn.commit()
        finally:
            conn.close()


def delete_token_lookup_sync(connect_fn, chat_id, bot_msg_id) -> int | None:
    conn = connect_fn()
    try:
        cursor = conn.execute(
            "SELECT user_id FROM delete_tokens "
            "WHERE chat_id = ? AND bot_message_id = ? "
            "AND ts >= CAST(strftime('%s','now') AS INTEGER) - ?",
            (chat_id, bot_msg_id, _DELETE_TOKEN_TTL_SECONDS),
        )
        row = cursor.fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def delete_token_remove_sync(connect_fn, chat_id, bot_msg_id) -> None:
    with _DB_LOCK:
        conn = connect_fn()
        try:
            conn.execute(
                "DELETE FROM delete_tokens WHERE chat_id = ? AND bot_message_id = ?",
                (chat_id, bot_msg_id),
            )
            conn.commit()
        finally:
            conn.close()


def stats_query_sync(connect_fn) -> dict:
    conn = connect_fn()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT COUNT(*) FROM chats WHERE chat_type IN ('group', 'supergroup')"
        )
        total_groups = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM chats WHERE chat_type = 'private'")
        total_dms = cur.fetchone()[0]
        cur.execute("SELECT COUNT(DISTINCT user_id) FROM users")
        total_users = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM conversions")
        total_conversions = cur.fetchone()[0]
        cur.execute(
            """SELECT c.chat_title, COUNT(*) AS count
               FROM conversions cv JOIN chats c ON cv.chat_id = c.chat_id
               WHERE c.chat_type IN ('group', 'supergroup')
               GROUP BY c.chat_id ORDER BY count DESC LIMIT 5"""
        )
        active_chats = cur.fetchall()
        cur.execute(
            """SELECT u.username, COUNT(*) AS count
               FROM conversions cv JOIN users u ON cv.user_id = u.user_id
               GROUP BY u.user_id ORDER BY count DESC LIMIT 5"""
        )
        active_users = cur.fetchall()
    finally:
        conn.close()
    return {
        "total_groups": total_groups,
        "total_dms": total_dms,
        "total_users": total_users,
        "total_conversions": total_conversions,
        "active_chats": active_chats,
        "active_users": active_users,
    }


def wal_checkpoint_sync(connect_fn) -> None:
    with _DB_LOCK:
        conn = connect_fn()
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.commit()
        finally:
            conn.close()
