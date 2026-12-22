#!/usr/bin/env python3
import asyncio
import collections
import collections.abc
import concurrent.futures
import contextlib
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import sqlite3
import threading
import time
import urllib.parse
import weakref
from dataclasses import dataclass, replace
from html import escape as html_escape
from html import unescape as html_unescape

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Update,
)
from telegram.error import (
    BadRequest,
    Conflict,
    Forbidden,
    NetworkError,
    RetryAfter,
    TelegramError,
)
from telegram.ext import (
    Application,
    BaseUpdateProcessor,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import cleaners as cleaner_engine

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=os.environ.get("FIXUPXER_LOG_LEVEL", "INFO").upper(),
)
logger = logging.getLogger(__name__)
# HTTP request URLs include the Telegram token and may include private link data.
for _http_logger in ("httpx", "httpcore"):
    logging.getLogger(_http_logger).setLevel(logging.WARNING)
# PTB's DEBUG output includes complete Updates and request/response payloads.
logging.getLogger("telegram").setLevel(logging.INFO)

# Soft imports for optional health-check stack. If httpx or cachetools is
# missing, the bot still runs — embed verification is silently disabled and
# the original (string-only) Instagram conversion path is used instead.
try:
    import httpx as _httpx
except ImportError:
    _httpx = None

try:
    import httpcore as _httpcore
except ImportError:
    _httpcore = None

try:
    import cachetools as _cachetools
except ImportError:
    _cachetools = None


def _parse_int_csv(raw: str | None, label: str) -> list[int]:
    """Parse a comma-separated list of integers from an env var.

    Whitespace around tokens is trimmed; empty tokens are skipped; non-integer
    tokens emit a warning and are skipped (start-up does not abort).
    """
    if not raw:
        return []
    out: list[int] = []
    for token in raw.split(","):
        token = token.strip()
        if not token:
            continue
        try:
            out.append(int(token))
        except ValueError:
            logger.warning("Invalid %s id ignored", label)
    return out


def _parse_str_csv(raw: str | None, default: tuple[str, ...]) -> list[str]:
    """Parse a comma-separated list of strings; falls back to default if empty."""
    if not raw or not raw.strip():
        return list(default)
    out = [token.strip() for token in raw.split(",") if token.strip()]
    return out or list(default)


_RETIRED_PROXY_DOMAINS = ("facebookez.com", "kkinstagram.com")
_LOCAL_BLOCKED_HOSTS = frozenset({"localhost"})
_LOCAL_BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa")
_PROXY_ORIGIN_DOMAINS = (
    "instagram.com", "tiktok.com", "twitter.com", "x.com", "facebook.com",
    "fb.com", "fb.watch", "youtube.com", "youtu.be", "reddit.com", "redd.it",
    "threads.net", "threads.com", "bsky.app", "pinterest.com", "pin.it",
    "fixupx.com", "fxtwitter.com", "vxtwitter.com",
)
_TIKTOK_PROXY_DOMAINS = ("tnktok.com", "tfxktok.com", "tiktokez.com", "kktiktok.com")
_TIKTOK_LEGACY_PROXIES = ("vxtiktok.com", "tiktxk.com")
_ALLOWED_TIKTOK_PREFIXES = frozenset({"", "www.", "m.", "vm.", "vt."})
_IG_ORIGIN_HOSTS = frozenset({"instagram.com", "www.instagram.com", "m.instagram.com"})
_TIKTOK_ORIGIN_HOSTS = frozenset({
    "tiktok.com", "www.tiktok.com", "m.tiktok.com", "vm.tiktok.com", "vt.tiktok.com",
})
_IG_BLOCKED_DEST_PREFIXES = ("/accounts", "/login", "/challenge", "/oauth", "/error")
_TT_BLOCKED_DEST_PREFIXES = ("/login", "/signup", "/404", "/notfound", "/verify")
_IG_RESERVED_USERNAMES = frozenset({
    ".", "..", "share", "accounts", "oauth", "explore", "direct", "stories",
})
_IG_POST_PATH_RE = re.compile(
    r"^/(?:(?P<username>[A-Za-z0-9._]+)/)?(?:p|reel|reels|tv)/(?P<shortcode>[A-Za-z0-9_-]+)/?$"
)
_IG_STORY_PATH_RE = re.compile(
    r"^/stories/(?P<username>[A-Za-z0-9._]+)/(?P<story_id>[1-9][0-9]*)/?$"
)
_TT_MEDIA_PATH_RE = re.compile(r"^/@[^/]+/(?:video|photo)/(?P<media_id>[0-9]+)/?$")
_TT_SHORT_T_PATH_RE = re.compile(r"^/t/(?P<short_id>[A-Za-z0-9_-]+)/?$")
_NEGATIVE_CACHE_TTL_SECONDS: float = 60.0


def _parse_proxy_order(
    raw: str | None, default: tuple[str, ...], *, reserved: tuple[str, ...] = (),
    platform: str | None = None,
) -> list[str]:
    """Accept bare DNS names; retired frontends cannot be re-enabled by config."""
    proxies = []
    validator = cleaner_engine.CleanerRegistry()
    validator.register_all(cleaner_engine.DEFAULT_REGISTRY.all_cleaners())
    for value in _parse_str_csv(raw, default):
        domain = value.lower().rstrip(".")
        valid = len(domain) <= 253 and re.fullmatch(
            r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
            r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?", domain,
        )
        blocked = (
            domain in _LOCAL_BLOCKED_HOSTS
            or domain.endswith(_LOCAL_BLOCKED_SUFFIXES)
            or any(domain == p or domain.endswith("." + p) or p.endswith("." + domain)
                   for p in _RETIRED_PROXY_DOMAINS + _PROXY_ORIGIN_DOMAINS + reserved)
        )
        if valid and not blocked and platform is not None:
            try:
                validator.configure_proxy_domains(**{platform: [*proxies, domain]})
            except ValueError:
                blocked = True
        if valid and not blocked and domain not in proxies:
            proxies.append(domain)
        elif not valid or blocked:
            logger.warning("Ignored an invalid or reserved proxy configuration entry")
    return proxies or list(default)


_DELETE_TOKEN_TTL_SECONDS = 24 * 60 * 60


def _monotonic() -> float:
    """Monotonic clock hook so tests can advance bot timers without freezing asyncio."""
    return time.monotonic()


class _FallbackTTLDict(collections.abc.MutableMapping):
    """Bounded in-memory TTL dict exposing plain values when cachetools is absent."""

    def __init__(self, maxsize: int, ttl: float) -> None:
        self.maxsize = maxsize
        self.ttl = ttl
        self._data: collections.OrderedDict = collections.OrderedDict()

    def _prune(self, now: float | None = None) -> None:
        now = _monotonic() if now is None else now
        expired = [k for k, (_, exp) in self._data.items() if exp <= now]
        for k in expired:
            self._data.pop(k, None)

    def __getitem__(self, key):
        now = _monotonic()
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
        now = _monotonic()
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


# In-memory read-cache for /delete authorisation. SQLite (delete_tokens
# table) is the source of truth; this map avoids a DB hit on every /delete
# while matching the 24-hour SQLite token lifetime. Values remain plain int
# user_ids.
if _cachetools is not None:
    user_message_map: collections.abc.MutableMapping = _cachetools.TTLCache(
        maxsize=5000, ttl=_DELETE_TOKEN_TTL_SECONDS,
    )
else:
    user_message_map = _FallbackTTLDict(maxsize=5000, ttl=_DELETE_TOKEN_TTL_SECONDS)

BOT_ADMINS: list[int] = _parse_int_csv(os.environ.get("FIXUPXER_ADMINS"), "FIXUPXER_ADMINS")

# When True, init_db / track_* / /stats are no-ops (per README).
STATS_DISABLED: bool = os.environ.get("FIXUPXER_DISABLE_STATS") == "1"

# ---- Instagram proxy configuration --------------------------------------
# Default order follows the Android app's active roster: toinstagram.com and
# adamlikes.men (primaries — full OG meta tags: media + post/reel title &
# description), then instagram7.com (backup). Retired frontends are excluded.
# _ig_probe accepts both styles (full og:image/og:video HTML and image/* or
# video/* CDN redirects).
# All proxies are addressed on the bare host (no `www.` prefix). Adamlikes
# requires it (no DNS record for `www.`), and the others accept either form
# — so the consistent bare-host policy keeps the URL shape uniform.
# _HISTORICAL_IG_HOSTS lists hosts the bot recognises as Instagram so pasted
# URLs on those (dead/passthrough) proxies still get cleaned and re-hosted
# onto an active proxy.
_DEFAULT_IG_PROXIES = (
    "toinstagram.com", "adamlikes.men", "instagram7.com",
)
_HISTORICAL_IG_HOSTS = (
    "eeinstagram.com",
    "ddinstagram.com",
)
IG_PROXY_ORDER: list[str] = _parse_proxy_order(
    os.environ.get("FIXUPXER_IG_PROXY_ORDER"), _DEFAULT_IG_PROXIES,
    platform="instagram",
    reserved=_TIKTOK_PROXY_DOMAINS + _TIKTOK_LEGACY_PROXIES + tuple(
        domain.lower().rstrip(".") for domain in _parse_str_csv(
            os.environ.get("FIXUPXER_TIKTOK_PROXY_ORDER"), _TIKTOK_PROXY_DOMAINS,
        ) if domain.lower().rstrip(".") not in _DEFAULT_IG_PROXIES
    ),
)
IG_HEALTH_TTL_SECONDS: int = int(os.environ.get("FIXUPXER_IG_HEALTH_TTL_SECONDS", "600"))
IG_PROBE_INTERVAL_SECONDS: int = int(
    os.environ.get("FIXUPXER_IG_PROBE_INTERVAL_SECONDS", "120")
)
IG_VERIFY_EMBED: bool = os.environ.get("FIXUPXER_IG_VERIFY_EMBED", "1") == "1"
IG_CACHE_BUST: bool = os.environ.get("FIXUPXER_IG_CACHE_BUST") == "1"

# Disable embed verification if dependencies are missing — log once at startup.
if IG_VERIFY_EMBED and (_httpx is None or _httpcore is None):
    logger.warning(
        "httpx/httpcore is not installed; FIXUPXER_IG_VERIFY_EMBED disabled. "
        "Install with: pip install httpx"
    )
    IG_VERIFY_EMBED = False
if IG_VERIFY_EMBED and _cachetools is None:
    logger.warning(
        "cachetools is not installed; FIXUPXER_IG_VERIFY_EMBED disabled. "
        "Install with: pip install cachetools"
    )
    IG_VERIFY_EMBED = False

_IG_HTTP_TIMEOUT: float = 3.0
# One budget for redirects, streamed HTML and any follow-up video validation.
_IG_PROBE_TOTAL_TIMEOUT: float = 6.0
_IG_USER_AGENT: str = "TelegramBot (like TwitterBot)"
_IG_MAX_BYTES: int = 65536
# Path used by the background probe to keep proxy health current. Must be a
# real, public post that all configured proxies can serve. Configurable via
# env var so operators can swap it if the chosen post is ever deleted.
_IG_BG_PROBE_PATH: str = os.environ.get(
    "FIXUPXER_IG_BG_PROBE_PATH", "/p/DXKIQo0CPjX/",
)
_IG_CIRCUIT_OPEN_SECONDS: int = 300
_IG_CIRCUIT_FAIL_THRESHOLD: int = 5
_IG_CIRCUIT_FAIL_WINDOW: int = 60

# Message divider used in templates
DIVIDER = '───────────────────────'

# Supported platforms enumeration
PLATFORM_X = 'x'
PLATFORM_INSTAGRAM = 'instagram'
PLATFORM_FACEBOOK = 'facebook'
PLATFORM_TIKTOK = 'tiktok'
# Used for any host that the cleaner engine touched but for which we don't
# do a domain rewrite (YouTube, Reddit, Amazon, Substack, …).
PLATFORM_OTHER = 'other'

# ---- TikTok proxy configuration (mirrors app v1.7.0 Constants.kt) --------
# Primary proxies embed video + description; backups are fallbacks. Legacy
# proxies are recognised only so pasted URLs on them get migrated to the
# active proxy. Unlike Instagram, subdomain prefixes (vm./vt./m./www.) are
# preserved on rewrite — short-link resolution happens on the same prefix.
TIKTOK_PROXY_ORDER: list[str] = _parse_proxy_order(
    os.environ.get("FIXUPXER_TIKTOK_PROXY_ORDER"), _TIKTOK_PROXY_DOMAINS,
    platform="tiktok",
    reserved=tuple(IG_PROXY_ORDER) + _DEFAULT_IG_PROXIES + _HISTORICAL_IG_HOSTS,
)
# TikTok embed verification reuses the Instagram probe machinery. Defaults
# to the FIXUPXER_IG_VERIFY_EMBED setting so one env var disables both
# (tests/CI only set the IG flag).
TIKTOK_VERIFY_EMBED: bool = os.environ.get(
    "FIXUPXER_TIKTOK_VERIFY_EMBED",
    os.environ.get("FIXUPXER_IG_VERIFY_EMBED", "1"),
) == "1"
if TIKTOK_VERIFY_EMBED and (_httpx is None or _httpcore is None or _cachetools is None):
    TIKTOK_VERIFY_EMBED = False  # same dependency requirement as the IG check
# Background-probe path: must be a real, public video every proxy can serve.
_TT_BG_PROBE_PATH: str = os.environ.get(
    "FIXUPXER_TIKTOK_BG_PROBE_PATH", "/@cwknix/video/7529264180000509202",
)

# Grab every http(s) run of non-space characters; trailing prose punctuation
# ("see https://x.com/foo.") is stripped afterwards by _trim_url_trail.
URL_PATTERN = re.compile(r'https?://\S+')

# Characters that must be stripped from the end of a captured URL because
# they almost always belong to surrounding prose, not the URL itself.
_URL_TRAIL_STRIP = '.,;:!?\'")]}>'


def _trim_url_trail(url: str) -> str:
    """Strip trailing prose punctuation from a captured URL.

    Closing brackets/parens/quotes/dots etc. are stripped, but balanced
    closing parens are kept (e.g. Wikipedia URLs).
    """
    while url and url[-1] in _URL_TRAIL_STRIP:
        if url[-1] == ')' and url.count('(') > url.count(')') - 1:
            break
        url = url[:-1]
    return url

# ------------------------ DATABASE LAYER -----------------------------

# Serializes SQLite writer/DDL operations inside sync functions executed via
# asyncio.to_thread. Never acquired across awaits or Telegram API calls.
_DB_LOCK = threading.Lock()
_DB_SCHEMA_VERSION = 1


def _db_path() -> str:
    # FIXUPXER_DB_PATH lets Docker/compose mount a volume at e.g. /data/bot_stats.db
    # without baking that path into the image.
    override = os.environ.get("FIXUPXER_DB_PATH")
    if override:
        return override
    return os.path.join(os.path.dirname(__file__), "bot_stats.db")


def _db_connect():
    """Open a fresh SQLite connection with busy timeout and foreign keys.

    WAL mode and initial file permissions (0o600) are applied once in
    init_db() rather than on every per-operation connection.
    """
    conn = sqlite3.connect(_db_path(), timeout=15.0)
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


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


def init_db() -> None:
    """Create / migrate the SQLite schema (no-op if FIXUPXER_DISABLE_STATS)."""
    if STATS_DISABLED:
        logger.info("FIXUPXER_DISABLE_STATS=1 — skipping database initialization")
        return
    with _DB_LOCK:
        # New databases get private permissions; existing databases are preserved.
        descriptor = os.open(_db_path(), os.O_CREAT | os.O_RDWR, 0o600)
        os.close(descriptor)
        conn = _db_connect()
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
    logger.info("Database initialised at %s", _db_path())


def _track_user_sync(user_id, username, first_name, last_name) -> None:
    with _DB_LOCK:
        conn = _db_connect()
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


def _track_chat_sync(chat_id, chat_title, chat_type) -> None:
    with _DB_LOCK:
        conn = _db_connect()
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


def _track_conversion_sync(user_id, chat_id, original_url, converted_url) -> None:
    with _DB_LOCK:
        conn = _db_connect()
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


def _delete_token_save_sync(bot_msg_id, chat_id, user_id) -> None:
    with _DB_LOCK:
        conn = _db_connect()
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


def _delete_token_lookup_sync(chat_id, bot_msg_id) -> int | None:
    conn = _db_connect()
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


def _delete_token_remove_sync(chat_id, bot_msg_id) -> None:
    with _DB_LOCK:
        conn = _db_connect()
        try:
            conn.execute(
                "DELETE FROM delete_tokens WHERE chat_id = ? AND bot_message_id = ?",
                (chat_id, bot_msg_id),
            )
            conn.commit()
        finally:
            conn.close()


async def track_user(user) -> None:
    if STATS_DISABLED or not user:
        return
    await asyncio.to_thread(
        _track_user_sync, user.id, user.username, user.first_name, user.last_name,
    )


async def track_chat(chat) -> None:
    if STATS_DISABLED or not chat:
        return
    await asyncio.to_thread(_track_chat_sync, chat.id, chat.title, chat.type)


async def track_conversion(user_id, chat_id, original_url, converted_url) -> None:
    if STATS_DISABLED:
        return
    await asyncio.to_thread(
        _track_conversion_sync, user_id, chat_id, original_url, converted_url,
    )


async def _save_delete_token(bot_msg_id: int, chat_id: int, user_id: int) -> None:
    if STATS_DISABLED:
        return  # Token persistence requires the DB; in-memory map is the only record.
    await asyncio.to_thread(_delete_token_save_sync, bot_msg_id, chat_id, user_id)


async def _lookup_delete_token(chat_id: int, bot_msg_id: int) -> int | None:
    if STATS_DISABLED:
        return None
    return await asyncio.to_thread(_delete_token_lookup_sync, chat_id, bot_msg_id)


async def _remove_delete_token(chat_id: int, bot_msg_id: int) -> None:
    if STATS_DISABLED:
        return
    await asyncio.to_thread(_delete_token_remove_sync, chat_id, bot_msg_id)

# ------------------------ PROXY EMBED HEALTH -------------------------

# All runtime state below is single-event-loop: no thread synchronization
# needed because cachetools mutations occur between awaits, never inside
# preemptive threads.
_ig_proxy_override: str | None = None  # set by /setproxy <domain>; None means auto

# httpx async client shared by all probes; lazily created so unit tests
# don't open sockets.
_probe_http_client: "object | None" = None

# OG meta tag matcher (handles both attribute orderings: property first OR content first).
_OG_META_PROP_FIRST = re.compile(
    r"""<meta[^>]+?property=["'](og:(?:image|video)(?::url|:secure_url)?)["'][^>]*?content=["']([^"']+)["']""",
    re.IGNORECASE,
)
_OG_META_CONTENT_FIRST = re.compile(
    r"""<meta[^>]+?content=["']([^"']+)["'][^>]*?property=["'](og:(?:image|video)(?::url|:secure_url)?)["']""",
    re.IGNORECASE,
)

# Video-specific extractors: used to double-check that a page claiming a video
# embed actually links to playable video content (see _media_is_video).
_OG_VIDEO_PROP_FIRST = re.compile(
    r"""<meta[^>]+?(?:property|name)=["'](?:og:video(?::url|:secure_url)?|twitter:player:stream)["'][^>]*?content=["']([^"']+)["']""",
    re.IGNORECASE,
)
_OG_VIDEO_CONTENT_FIRST = re.compile(
    r"""<meta[^>]+?content=["']([^"']+)["'][^>]*?(?:property|name)=["'](?:og:video(?::url|:secure_url)?|twitter:player:stream)["']""",
    re.IGNORECASE,
)


def _log_evt(evt: str, **fields) -> None:
    """Operational events deliberately omit link paths, URLs and user data."""
    allowed = {"proxy", "tried", "override", "served_by_proxy", "error_type"}
    safe = {key: value for key, value in fields.items() if key in allowed}
    logger.info("%s", json.dumps({"evt": evt, **safe}, default=str))


# Separate bounded executor for DNS resolution so stalled DNS lookups cannot
# starve SQLite asyncio.to_thread calls on the default thread pool.
_DNS_EXECUTOR: concurrent.futures.ThreadPoolExecutor | None = None

_ALLOWED_PROBE_PORTS = frozenset({80, 443})
_NON_PUBLIC_V4_NETWORKS = (
    ipaddress.IPv4Network("0.0.0.0/8"),
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("100.64.0.0/10"),      # CGNAT (RFC 6598)
    ipaddress.IPv4Network("127.0.0.0/8"),
    ipaddress.IPv4Network("169.254.0.0/16"),     # Link-local / cloud metadata
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.0.0.0/24"),       # IETF protocol assignments
    ipaddress.IPv4Network("192.0.2.0/24"),       # TEST-NET-1
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv4Network("198.18.0.0/15"),      # Benchmarking
    ipaddress.IPv4Network("198.51.100.0/24"),    # TEST-NET-2
    ipaddress.IPv4Network("203.0.113.0/24"),     # TEST-NET-3
    ipaddress.IPv4Network("224.0.0.0/4"),        # Multicast
    ipaddress.IPv4Network("240.0.0.0/4"),        # Reserved / broadcast
)
_NON_PUBLIC_V6_NETWORKS = (
    ipaddress.IPv6Network("::/128"),             # Unspecified
    ipaddress.IPv6Network("::1/128"),            # Loopback
    ipaddress.IPv6Network("64:ff9b::/96"),       # NAT64 well-known (RFC 6052)
    ipaddress.IPv6Network("64:ff9b:1::/48"),     # NAT64 local-use (RFC 8215)
    ipaddress.IPv6Network("100::/64"),           # Discard-only
    ipaddress.IPv6Network("2001:db8::/32"),      # Documentation
    ipaddress.IPv6Network("fc00::/7"),           # Unique local
    ipaddress.IPv6Network("fe80::/10"),          # Link-local
    ipaddress.IPv6Network("fec0::/10"),          # Deprecated site-local (RFC 3879)
    ipaddress.IPv6Network("ff00::/8"),           # Multicast
)


def _get_dns_executor() -> concurrent.futures.ThreadPoolExecutor:
    global _DNS_EXECUTOR
    if _DNS_EXECUTOR is None:
        _DNS_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
            max_workers=4, thread_name_prefix="fixupxer-dns",
        )
    return _DNS_EXECUTOR


def _is_public_ip(raw_ip: str) -> bool:
    """Return True iff raw_ip is a strictly global, publicly routable IP."""
    cleaned = raw_ip.strip().split("%", 1)[0]
    if not cleaned:
        return False
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return _is_public_ip(str(ip.ipv4_mapped))
        if ip.sixtofour is not None and not _is_public_ip(str(ip.sixtofour)):
            return False
        if ip.teredo is not None:
            server, client = ip.teredo
            if not (_is_public_ip(str(server)) and _is_public_ip(str(client))):
                return False
        if any(ip in net for net in _NON_PUBLIC_V6_NETWORKS):
            return False
    else:
        if any(ip in net for net in _NON_PUBLIC_V4_NETWORKS):
            return False
    return bool(
        ip.is_global
        and not (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        )
    )


def _normalize_probe_host(host: str) -> str:
    """Normalize and validate a probe hostname before URL or TCP checks."""
    if not host or re.search(r"[\x00-\x20\x7f\\/%]", host):
        raise ValueError("Invalid probe host")
    normalized = host.strip().lower().rstrip(".")
    if not normalized:
        raise ValueError("Invalid probe host")
    if normalized in _LOCAL_BLOCKED_HOSTS or normalized.endswith(_LOCAL_BLOCKED_SUFFIXES):
        raise ValueError("Blocked local probe host")
    return normalized


def _validate_probe_url(url: str) -> tuple[urllib.parse.SplitResult, str]:
    """Enforce pre-flight SSRF policy on every probe URL and redirect hop."""
    if not url or re.search(r"[\x00-\x20\x7f\\]", url):
        raise ValueError("Invalid probe destination")
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    if (scheme not in ("http", "https") or not parsed.hostname
            or parsed.username is not None or parsed.password is not None):
        raise ValueError("Invalid probe destination")
    port = parsed.port  # raises ValueError on malformed/out-of-range port
    if port is not None and port not in _ALLOWED_PROBE_PORTS:
        raise ValueError("Blocked probe port")
    host = _normalize_probe_host(parsed.hostname)
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if not _is_public_ip(host):
            raise ValueError("Blocked non-public probe IP")
    return parsed, host


if _httpcore is not None:
    class _SafeAsyncNetworkBackend(_httpcore.AsyncNetworkBackend):
        """Resolve DNS at connect time, reject any non-public IP, and pin TCP to validated IPs."""

        def __init__(self, *, inner_backend=None, resolver=None) -> None:
            self._inner = inner_backend
            self._resolver = resolver

        def _backend(self):
            if self._inner is None:
                from httpcore._backends.auto import AutoBackend
                self._inner = AutoBackend()
            return self._inner

        async def _resolve(self, host: str, port: int, timeout: float | None):
            if self._resolver is not None:
                result = self._resolver(host, port)
                if asyncio.iscoroutine(result) or isinstance(result, asyncio.Future):
                    return await asyncio.wait_for(result, timeout=timeout)
                return result
            loop = asyncio.get_running_loop()
            fut = loop.run_in_executor(
                _get_dns_executor(),
                socket.getaddrinfo,
                host,
                port,
                0,
                socket.SOCK_STREAM,
            )
            return await asyncio.wait_for(fut, timeout=timeout)

        async def connect_tcp(
            self,
            host: str,
            port: int,
            timeout: float | None = None,
            local_address: str | None = None,
            socket_options=None,
        ):
            if port not in _ALLOWED_PROBE_PORTS:
                raise _httpcore.ConnectError("Blocked probe port")
            try:
                normalized = _normalize_probe_host(host)
            except ValueError as err:
                raise _httpcore.ConnectError(str(err)) from err

            deadline = None if timeout is None else time.monotonic() + timeout

            def _remaining() -> float | None:
                if deadline is None:
                    return None
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise _httpcore.ConnectTimeout("Probe connect timed out")
                return rem

            try:
                ipaddress.ip_address(normalized)
            except ValueError:
                is_literal = False
            else:
                is_literal = True

            if is_literal:
                if not _is_public_ip(normalized):
                    raise _httpcore.ConnectError("Blocked non-public probe IP")
                validated_ips = [normalized]
            else:
                try:
                    infos = await self._resolve(normalized, port, _remaining())
                except asyncio.TimeoutError as err:
                    raise _httpcore.ConnectTimeout("Probe DNS resolution timed out") from err
                except _httpcore.ConnectError:
                    raise
                except Exception as err:  # noqa: BLE001
                    raise _httpcore.ConnectError("Probe DNS resolution failed") from err

                validated_ips: list[str] = []
                for info in infos or ():
                    sockaddr = info[4] if isinstance(info, (tuple, list)) and len(info) >= 5 else None
                    ip_raw = sockaddr[0] if isinstance(sockaddr, (tuple, list)) and sockaddr else None
                    if not isinstance(ip_raw, str):
                        raise _httpcore.ConnectError("Invalid DNS record for probe")
                    ip_clean = ip_raw.split("%", 1)[0]
                    if not _is_public_ip(ip_clean):
                        raise _httpcore.ConnectError("Blocked non-public probe IP")
                    if ip_clean not in validated_ips:
                        validated_ips.append(ip_clean)
                if not validated_ips:
                    raise _httpcore.ConnectError("Empty DNS result for probe")

            inner = self._backend()
            last_error: Exception | None = None
            for ip_addr in validated_ips:
                try:
                    return await inner.connect_tcp(
                        ip_addr,
                        port,
                        timeout=_remaining(),
                        local_address=local_address,
                        socket_options=socket_options,
                    )
                except Exception as err:  # noqa: BLE001 - try next validated IP (e.g. IPv4 after IPv6)
                    last_error = err
            if isinstance(last_error, _httpcore.ConnectError):
                raise last_error
            raise _httpcore.ConnectError("Failed to connect to validated probe IP") from last_error

        async def connect_unix_socket(
            self, path: str, timeout: float | None = None, socket_options=None,
        ):
            raise _httpcore.ConnectError("Unix sockets are disabled for probes")

        async def sleep(self, seconds: float) -> None:
            await asyncio.sleep(seconds)


if _httpx is not None and _httpcore is not None:
    class _SafeAsyncHTTPTransport(_httpx.AsyncHTTPTransport):
        """AsyncHTTPTransport pinned to _SafeAsyncNetworkBackend without overriding handle_async_request."""

        def __init__(self, *, verify=True, network_backend=None, **kwargs) -> None:
            kwargs["trust_env"] = False
            super().__init__(verify=verify, **kwargs)
            backend = network_backend if network_backend is not None else _SafeAsyncNetworkBackend()
            old_pool = self._pool
            limits = kwargs.get("limits")
            max_connections = (
                limits.max_connections if limits is not None else old_pool._max_connections
            )
            max_keepalive = (
                limits.max_keepalive_connections
                if limits is not None
                else old_pool._max_keepalive_connections
            )
            keepalive_expiry = limits.keepalive_expiry if limits is not None else 5.0
            self._pool = _httpcore.AsyncConnectionPool(
                ssl_context=old_pool._ssl_context,
                max_connections=max_connections,
                max_keepalive_connections=max_keepalive,
                keepalive_expiry=keepalive_expiry,
                http1=kwargs.get("http1", True),
                http2=kwargs.get("http2", False),
                network_backend=backend,
            )


async def _get_probe_http_client():
    global _probe_http_client
    if _probe_http_client is not None:
        return _probe_http_client
    if _httpx is None or _httpcore is None:
        return None
    limits = _httpx.Limits(max_connections=32, max_keepalive_connections=16)
    transport = _SafeAsyncHTTPTransport(verify=True, limits=limits)
    _probe_http_client = _httpx.AsyncClient(
        transport=transport,
        timeout=_IG_HTTP_TIMEOUT,
        follow_redirects=False,
        trust_env=False,
        headers={"User-Agent": _IG_USER_AGENT},
    )
    return _probe_http_client


def _has_og_media(text: str) -> str | None:
    """Return the first og:image / og:video URL found, or None."""
    for m in _OG_META_PROP_FIRST.finditer(text):
        return m.group(2)
    for m in _OG_META_CONTENT_FIRST.finditer(text):
        return m.group(1)
    return None


def _og_video_url(text: str) -> str | None:
    """Return the single-pass HTML-unescaped og:video / twitter:player:stream URL if declared."""
    for m in _OG_VIDEO_PROP_FIRST.finditer(text):
        return html_unescape(m.group(1))
    for m in _OG_VIDEO_CONTENT_FIRST.finditer(text):
        return html_unescape(m.group(1))
    return None


async def _media_is_video(client, media_url: str) -> bool:
    """GET the declared video URL and verify it really serves ``video/*``.

    Catches half-dead proxies whose og:video endpoint redirects to a JPEG
    cover frame (Telegram then renders a file attachment instead of a video
    player) or errors out. Reads headers only — the body is never downloaded.
    """
    try:
        async with _probe_stream(
            client, media_url, headers={"Range": "bytes=0-1023"},
        ) as response:
            if response.status_code not in (200, 206):
                return False
            ct = response.headers.get("content-type", "").lower()
            return ct.startswith("video/")
    except Exception:  # noqa: BLE001 - any failure = endpoint can't serve video
        return False


@contextlib.asynccontextmanager
async def _probe_stream(client, url: str, *, headers: dict):
    """Follow at most three redirects, enforcing SSRF checks on every hop, and yield ``response``."""
    async with _probe_stream_with_meta(client, url, headers=headers) as (response, _redirected):
        yield response


@contextlib.asynccontextmanager
async def _probe_stream_with_meta(client, url: str, *, headers: dict):
    """Follow at most three redirects, yielding (response, was_redirected)."""
    redirected = False
    for redirects in range(4):
        _validate_probe_url(url)
        async with client.stream("GET", url, headers=headers, follow_redirects=False) as response:
            if response.status_code in (301, 302, 303, 307, 308) and response.headers.get("location"):
                if redirects == 3:
                    raise ValueError("Probe redirect limit exceeded")
                url = urllib.parse.urljoin(url, response.headers["location"])
                redirected = True
                continue
            yield response, redirected
            return


def _bare_host(host: str) -> str:
    h = host.lower().rstrip(".")
    return h[4:] if h.startswith("www.") else h


def _url_hostname(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def _path_has_blocked_prefix(path: str, prefixes: tuple[str, ...]) -> bool:
    low = (path or "/").lower()
    return any(low == p or low.startswith(p + "/") for p in prefixes)


def _extract_platform_resource_id(platform_name: str, path: str) -> tuple[str, str] | None:
    """Return canonical resource identity for known permalinks, or None for opaque/other paths."""
    clean_path = path or "/"
    if platform_name == "ig":
        story_m = _IG_STORY_PATH_RE.fullmatch(clean_path)
        if story_m is not None:
            user = story_m.group("username").lower()
            if user not in _IG_RESERVED_USERNAMES and user != "highlights":
                return ("story", story_m.group("story_id"))
            return None
        post_m = _IG_POST_PATH_RE.fullmatch(clean_path)
        if post_m is not None:
            user = post_m.group("username")
            if user is not None and user.lower() in _IG_RESERVED_USERNAMES:
                # e.g. /share/reel/<token> or /share/p/<token> — opaque share token, not a username.
                return None
            return ("post", post_m.group("shortcode"))
        return None
    if platform_name == "tiktok":
        media_m = _TT_MEDIA_PATH_RE.fullmatch(clean_path)
        if media_m is not None:
            return ("media", media_m.group("media_id"))
        return None
    return None


def _is_allowed_proxy_host(platform_name: str, proxy: str, final_host: str) -> bool:
    """Finite allowlist of hostnames allowed to serve HTML directly for a proxy."""
    proxy_bare = _bare_host(proxy)
    final_low = final_host.lower().rstrip(".")
    if platform_name == "tiktok":
        return final_low in {f"{pfx}{proxy_bare}" for pfx in _ALLOWED_TIKTOK_PREFIXES}
    return final_low in (proxy_bare, f"www.{proxy_bare}")


def _is_valid_html_destination(
    platform_name: str,
    proxy: str,
    request_host: str,
    input_path: str,
    final_url: str,
    *,
    redirected: bool = False,
) -> bool:
    """Verify final HTML destination host, path, and resource identity (proxy and origin)."""
    try:
        parsed = urllib.parse.urlsplit(final_url)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    final_host = (parsed.hostname or "").lower().rstrip(".")
    if not final_host:
        return False
    served_by_proxy = _is_allowed_proxy_host(platform_name, proxy, final_host)
    if platform_name == "ig":
        allowed_origin = final_host in _IG_ORIGIN_HOSTS
        blocked_prefixes = _IG_BLOCKED_DEST_PREFIXES
    elif platform_name == "tiktok":
        allowed_origin = final_host in _TIKTOK_ORIGIN_HOSTS
        blocked_prefixes = _TT_BLOCKED_DEST_PREFIXES
    else:
        return served_by_proxy

    if not (served_by_proxy or allowed_origin):
        return False

    final_path = parsed.path or "/"
    if _path_has_blocked_prefix(final_path, blocked_prefixes):
        return False
    if final_path == "/" and (input_path or "/").strip("/"):
        return False

    req_id = _extract_platform_resource_id(platform_name, input_path)
    fin_id = _extract_platform_resource_id(platform_name, final_path)
    if req_id is not None and fin_id != req_id:
        return False

    if platform_name == "tiktok" and req_id is None:
        # Short TikTok links (vm./vt. or /t/...) that redirect (even on the same
        # host/path with a new query/fragment) must land on a canonical media
        # resource (/@user/video/<id> or /photo/<id>). Only direct non-redirected
        # 200 responses at the exact requested short URL pass without fin_id.
        req_low = request_host.lower().rstrip(".")
        is_short = req_low.startswith(("vm.", "vt.")) or bool(
            _TT_SHORT_T_PATH_RE.fullmatch(input_path or "")
        )
        direct_same_url = (
            not redirected
            and final_host == req_low
            and final_path == (input_path or "/")
            and not parsed.query
            and not parsed.fragment
        )
        if is_short and not direct_same_url and fin_id is None:
            return False
    return True


class _ProxyHealthChecker:
    """Embed-health state for one platform's proxy roster.

    Bundles the probe result cache (TTL), per-proxy circuit breakers, a 1h
    event log and thundering-herd dedup. One instance per platform (IG,
    TikTok) so their health states never interfere.
    """

    def __init__(self, name: str, ttl_seconds: int) -> None:
        self._name = name  # used in log lines and probe-error events
        if _cachetools is not None:
            self._url_health = _cachetools.TTLCache(maxsize=2000, ttl=ttl_seconds)
        else:
            self._url_health = {}  # fallback: only used when verify disabled
        # Bounded negative-entry TTL tracker so failed/rejected probes expire
        # after _NEGATIVE_CACHE_TTL_SECONDS without polluting cached dict shape
        # or growing without bound when _url_health evicts entries.
        self._neg_expires: _FallbackTTLDict = _FallbackTTLDict(
            maxsize=2000, ttl=_NEGATIVE_CACHE_TTL_SECONDS,
        )
        # Per-proxy circuit state: {proxy: {state, opened_ts, fails: list[ts]}}
        self._circuit: dict[str, dict] = {}
        # Per-(host, path) inflight probe Events for thundering-herd dedup.
        self._inflight: dict[tuple[str, str], asyncio.Event] = {}
        # Per-proxy event log for /setproxy status (1h window).
        self._events: dict[str, collections.deque] = {}

    # ---- circuit breaker ----

    def circuit_get(self, proxy: str) -> dict:
        return self._circuit.setdefault(
            proxy,
            {
                "state": "closed",
                "opened_ts": 0.0,
                "fails": [],
                "probe_in_flight": False,
                "last_transition_ts": 0.0,
                "last_fail_start_ts": 0.0,
                "last_ok_start_ts": 0.0,
            },
        )

    def circuit_record_fail(
        self, proxy: str, *, start_ts: float | None = None, is_half_open: bool = False,
    ) -> None:
        """Record a proxy failure; immediately re-open on half-open failure."""
        now = _monotonic()
        eff_start = now if start_ts is None else start_ts
        c = self.circuit_get(proxy)
        if c["state"] == "half_open" and not is_half_open and start_ts is not None:
            return
        if start_ts is not None and start_ts < max(c["last_transition_ts"], c["last_ok_start_ts"]):
            return
        if is_half_open or c["state"] == "half_open":
            c["state"] = "open"
            c["opened_ts"] = now
            c["fails"] = []
            c["probe_in_flight"] = False
            c["last_transition_ts"] = now
            c["last_fail_start_ts"] = max(c["last_fail_start_ts"], eff_start)
            logger.warning(
                "%s proxy %s circuit RE-OPENED (half-open probe failed)",
                self._name, proxy,
            )
            return
        c["fails"] = [t for t in c["fails"] if now - t <= _IG_CIRCUIT_FAIL_WINDOW]
        c["fails"].append(now)
        c["last_fail_start_ts"] = max(c["last_fail_start_ts"], eff_start)
        if len(c["fails"]) >= _IG_CIRCUIT_FAIL_THRESHOLD and c["state"] != "open":
            c["state"] = "open"
            c["opened_ts"] = now
            c["fails"] = []
            c["probe_in_flight"] = False
            c["last_transition_ts"] = now
            logger.warning(
                "%s proxy %s circuit OPEN (>=5 fails in 60s)", self._name, proxy,
            )

    def circuit_record_ok(
        self, proxy: str, *, start_ts: float | None = None, is_half_open: bool = False,
    ) -> None:
        now = _monotonic()
        eff_start = now if start_ts is None else start_ts
        c = self.circuit_get(proxy)
        state = c["state"]
        # An open breaker may never be closed directly by a stale in-flight
        # probe (even with identical monotonic tick resolution on Windows); it
        # must transition through an exclusive half-open probe after cooldown.
        if state == "open":
            return
        if state == "half_open":
            if not is_half_open and start_ts is not None:
                return
            if start_ts is not None and start_ts < c["last_transition_ts"]:
                return
            logger.info("%s proxy %s circuit CLOSED (recovered)", self._name, proxy)
            c["last_transition_ts"] = now
        else:
            if start_ts is not None:
                if start_ts < c["last_transition_ts"]:
                    return
                if c["last_fail_start_ts"] > 0.0 and start_ts <= c["last_fail_start_ts"]:
                    return
        c["state"] = "closed"
        c["opened_ts"] = 0.0
        c["fails"] = []
        c["probe_in_flight"] = False
        c["last_ok_start_ts"] = max(c["last_ok_start_ts"], eff_start)
        c["last_fail_start_ts"] = 0.0

    def circuit_should_skip(self, proxy: str) -> bool:
        """Read-only check whether the proxy is ineligible right now.

        Never mutates state; exclusive half-open ownership is acquired right
        before an actual network probe in _try_begin_probe().
        """
        c = self.circuit_get(proxy)
        state = c["state"]
        if state == "closed":
            return False
        if state == "half_open":
            return bool(c["probe_in_flight"])
        # state == "open"
        if c["probe_in_flight"]:
            return True
        return _monotonic() - c["opened_ts"] < _IG_CIRCUIT_OPEN_SECONDS

    def _try_begin_probe(self, proxy: str) -> tuple[bool, bool, float]:
        """Acquire probe eligibility and exclusive half-open ownership if due.

        Returns (allowed, is_half_open_owner, start_ts).
        """
        now = _monotonic()
        c = self.circuit_get(proxy)
        state = c["state"]
        if state == "closed":
            return True, False, now
        if state == "open":
            if now - c["opened_ts"] >= _IG_CIRCUIT_OPEN_SECONDS and not c["probe_in_flight"]:
                c["state"] = "half_open"
                c["probe_in_flight"] = True
                c["last_transition_ts"] = now
                return True, True, now
            return False, False, now
        # state == "half_open"
        if not c["probe_in_flight"]:
            c["probe_in_flight"] = True
            c["last_transition_ts"] = now
            return True, True, now
        return False, False, now

    # ---- event log ----

    def record_event(self, proxy: str, evt: str) -> None:
        now = time.time()
        dq = self._events.setdefault(proxy, collections.deque(maxlen=2000))
        dq.append((now, evt))
        while dq and now - dq[0][0] > 3600:
            dq.popleft()

    def event_counts_1h(self, proxy: str) -> tuple[int, int]:
        now = time.time()
        dq = self._events.get(proxy)
        if not dq:
            return 0, 0
        ok = fail = 0
        for ts, evt in dq:
            if now - ts > 3600:
                continue
            if evt == "ok":
                ok += 1
            else:
                fail += 1
        return ok, fail

    # ---- probe cache ----

    def _cache_get(self, cache_key: tuple[str, str]) -> dict | None:
        if _cachetools is None:
            return None
        entry = self._url_health.get(cache_key)
        if entry is None:
            self._neg_expires.pop(cache_key, None)
            return None
        if not entry.get("passed") and cache_key not in self._neg_expires:
            self._url_health.pop(cache_key, None)
            return None
        return entry

    def _cache_set(
        self,
        cache_key: tuple[str, str],
        passed: bool,
        og_url: str | None,
        final_url: str | None,
    ) -> None:
        if _cachetools is None:
            return
        self._url_health[cache_key] = {
            "passed": passed,
            "og_url": og_url,
            "final_url": final_url,
        }
        if passed:
            self._neg_expires.pop(cache_key, None)
        else:
            self._neg_expires[cache_key] = True

    # ---- probe ----

    async def probe(
        self, proxy: str, path: str, host: str | None = None, *, bypass_cache: bool = False,
    ) -> tuple[bool, str | None, str | None]:
        """Probe a proxy for embed availability at ``path``.

        ``host`` is the actual hostname to request (defaults to ``proxy``);
        TikTok passes e.g. ``vm.tnktok.com`` while the circuit breaker stays
        keyed on the bare proxy. Returns (passed, og_media_url_or_None,
        final_url_after_redirects_or_None). The final URL lets the caller
        detect when a proxy 302s away to the origin site so it can prefer a
        proxy that serves the embed itself. Result is cached for the checker's
        TTL. Concurrent callers for the same key share the probe via an
        asyncio.Event (thundering-herd dedup). When the circuit breaker is
        open/half_open, the cache is bypassed so stale hits never close it.
        """
        host = host or proxy
        cache_key = (host, path)
        circuit_state = self.circuit_get(proxy)["state"]
        needs_recovery_probe = circuit_state in ("open", "half_open")

        if not bypass_cache and not needs_recovery_probe:
            cached = self._cache_get(cache_key)
            if cached is not None:
                return cached["passed"], cached.get("og_url"), cached.get("final_url")

        # Keep in-flight thundering-herd dedup even when bypass_cache=True (e.g.
        # _background_probe) so a background refresh joins an active probe
        # instead of firing duplicate network traffic to the same proxy+path.
        if not needs_recovery_probe:
            inflight = self._inflight.get(cache_key)
            if inflight is not None:
                await inflight.wait()
                cached = self._cache_get(cache_key)
                if cached is not None:
                    return cached["passed"], cached.get("og_url"), cached.get("final_url")
                return False, None, None

        allowed, is_half_open_owner, start_ts = self._try_begin_probe(proxy)
        if not allowed:
            return False, None, None

        event = asyncio.Event()
        if cache_key not in self._inflight:
            self._inflight[cache_key] = event
        try:
            passed = False
            og_url: str | None = None
            final_url: str | None = None
            proxy_failed = True
            try:
                passed, og_url, final_url, proxy_failed = await asyncio.wait_for(
                    self._probe_uncached(proxy, path, host),
                    timeout=_IG_PROBE_TOTAL_TIMEOUT,
                )
            except Exception as e:  # noqa: BLE001 - any failure = proxy didn't serve
                proxy_failed = True
                _log_evt(
                    f"{self._name}_probe_error", proxy=proxy, error_type=type(e).__name__,
                )

            if passed:
                self.circuit_record_ok(
                    proxy, start_ts=start_ts, is_half_open=is_half_open_owner,
                )
                self.record_event(proxy, "ok")
            elif proxy_failed:
                self.circuit_record_fail(
                    proxy, start_ts=start_ts, is_half_open=is_half_open_owner,
                )
                self.record_event(proxy, "fail")

            self._cache_set(cache_key, passed, og_url, final_url)
            return passed, og_url, final_url
        finally:
            if is_half_open_owner:
                self.circuit_get(proxy)["probe_in_flight"] = False
            event.set()
            if self._inflight.get(cache_key) is event:
                self._inflight.pop(cache_key, None)

    async def _probe_uncached(
        self, proxy: str, path: str, host: str,
    ) -> tuple[bool, str | None, str | None, bool]:
        """Run the complete HTTP chain within ``probe``'s shared time budget.

        Returns (passed, og_url, final_url, proxy_failed). HTTP 404/410 signals
        missing/private user content rather than a proxy outage (proxy_failed=False).
        """
        url = f"https://{host}{path}"
        passed = False
        og_url: str | None = None
        final_url: str | None = None
        proxy_failed = True
        client = await _get_probe_http_client()
        if client is None:
            return False, None, None, True

        # Stream raw bytes with identity encoding: neither a large media body
        # nor a compressed HTML bomb is buffered in RAM. Cancellation unwinds
        # this context (and any nested video probe), closing their responses.
        async with _probe_stream_with_meta(
            client, url, headers={"Accept-Encoding": "identity"},
        ) as (response, redirected):
            final_url = str(response.url)
            if response.status_code in (404, 410):
                return False, None, final_url, False
            if response.status_code in (200, 206):
                ct = response.headers.get("content-type", "").lower()
                if ct.startswith(("image/", "video/")):
                    og_url = final_url
                    final_url = url
                    passed = True
                    proxy_failed = False
                elif response.headers.get("content-encoding", "identity").lower() in ("", "identity"):
                    body = bytearray()
                    async for chunk in response.aiter_raw(chunk_size=4096):
                        body.extend(chunk[:_IG_MAX_BYTES - len(body)])
                        if len(body) >= _IG_MAX_BYTES:
                            break
                    page = body.decode("utf-8", errors="replace")
                    og_url = _has_og_media(page)
                    passed = og_url is not None
                    if passed and not _is_valid_html_destination(
                        self._name, proxy, host, path, final_url, redirected=redirected,
                    ):
                        passed = False
                        og_url = None
                        _log_evt(f"{self._name}_probe_rejected_dest", proxy=proxy)
                    if passed and _is_allowed_proxy_host(
                        self._name, proxy, _url_hostname(final_url),
                    ):
                        video_url = _og_video_url(page)
                        if video_url is not None:
                            resolved = urllib.parse.urljoin(final_url, video_url)
                            if not await _media_is_video(client, resolved):
                                passed = False
                                og_url = None
                                _log_evt(f"{self._name}_probe_bad_video", proxy=proxy)
                    proxy_failed = not passed
        return passed, og_url, final_url, proxy_failed


_IG_HEALTH = _ProxyHealthChecker("ig", IG_HEALTH_TTL_SECONDS)
_TT_HEALTH = _ProxyHealthChecker("tiktok", IG_HEALTH_TTL_SECONDS)


# Module-level wrappers keep call sites (and test monkeypatching) simple.
async def _ig_probe(proxy: str, path: str) -> tuple[bool, str | None, str | None]:
    return await _IG_HEALTH.probe(proxy, path)


async def _ig_probe_fresh(proxy: str, path: str) -> tuple[bool, str | None, str | None]:
    return await _IG_HEALTH.probe(proxy, path, bypass_cache=True)


async def _tt_probe(
    proxy: str, path: str, host: str | None = None,
) -> tuple[bool, str | None, str | None]:
    return await _TT_HEALTH.probe(proxy, path, host=host)


async def _tt_probe_fresh(
    proxy: str, path: str, host: str | None = None,
) -> tuple[bool, str | None, str | None]:
    return await _TT_HEALTH.probe(proxy, path, host=host, bypass_cache=True)


def _instagram_url_with_proxy(
    clean_url: str, proxy: str, *, apply_cache_bust: bool = True,
) -> str:
    """Rewrite an IG URL's netloc to the chosen proxy via urlunparse.

    Uses urlunparse (not str.replace) so that the rewrite is robust against
    mixed-case input like https://WWW.Instagram.com/... . The netloc is set
    to the bare proxy host (any leading `www.` in the configured proxy is
    stripped) so the user-facing URL is uniform across all proxies.
    """
    parsed = urllib.parse.urlparse(clean_url)
    netloc = proxy[4:] if proxy.startswith("www.") else proxy
    query = parsed.query
    if apply_cache_bust and IG_CACHE_BUST:
        # Hour-bucketed value: changes once per hour without breaking proxy parsing.
        # Replace any existing fixupxer_v param so at most one parameter exists
        # and it always resides in the query string before any #fragment.
        bust = int(time.time()) // 3600
        kept_pairs = [
            pair for pair in query.split("&")
            if pair and urllib.parse.unquote(pair.split("=", 1)[0]).lower() != "fixupxer_v"
        ]
        kept_pairs.append(f"fixupxer_v={bust}")
        query = "&".join(kept_pairs)
    return urllib.parse.urlunparse((
        parsed.scheme or "https",
        netloc,
        parsed.path,
        parsed.params,
        query,
        parsed.fragment,
    ))


# ------------------------ URL HELPERS ----------------------------

# 1h TTL, 10k entries — matches CleanerCache.kt sizing.
if _cachetools is not None:
    _CLEAN_CACHE: "_cachetools.TTLCache" = _cachetools.TTLCache(maxsize=10_000, ttl=3600)
else:
    _CLEAN_CACHE = {}


def _cleaner_cache_get(url: str) -> str | None:
    return _CLEAN_CACHE.get(url) if _cachetools is not None else None


def _cleaner_cache_set(url: str, cleaned: str) -> None:
    if _cachetools is None:
        return
    _CLEAN_CACHE[url] = cleaned


# Wire the bot's cache callbacks into the cleaner engine's default service.
cleaner_engine.DEFAULT_REGISTRY.configure_proxy_domains(
    instagram=IG_PROXY_ORDER, tiktok=TIKTOK_PROXY_ORDER,
)
cleaner_engine._DEFAULT_SERVICE = cleaner_engine.CleanerService(
    cleaner_engine.DEFAULT_REGISTRY,
    cache_get=_cleaner_cache_get,
    cache_set=_cleaner_cache_set,
)


def _clean_query(url: str) -> str:
    """Run the modular cleaning engine (preprocess + multi-pass deep clean)."""
    return cleaner_engine.deep_clean(url)

def _convert_x(url: str):
    """Return (fixed_url, clean_url) for X / Twitter / fixupx / fxtwitter / vxtwitter links.

    Behaviour mirrors the Android app's TwitterCleaner: vxtwitter (and the
    other proxy domains) are recognised so tracking gets cleaned, but their
    domain is left intact — only twitter.com / x.com get rewritten to fixupx.
    """
    parsed = urllib.parse.urlparse(url)
    domain = (parsed.hostname or "").lower()

    clean_original = _clean_query(url)

    # Already a Twitter-family proxy domain → just cleaned, no rewrite.
    # clean_url=None signals to _build_message that there is no separate
    # "fallback" link to render (avoids a duplicate row pointing at the same URL).
    if any(host == domain or domain.endswith("." + host)
           for host in ("fixupx.com", "fxtwitter.com", "vxtwitter.com")):
        return clean_original, None

    parsed_clean = urllib.parse.urlparse(clean_original)

    def _swap_netloc(new_host: str) -> str:
        return urllib.parse.urlunparse((
            parsed_clean.scheme or "https",
            new_host,
            parsed_clean.path,
            parsed_clean.params,
            parsed_clean.query,
            parsed_clean.fragment,
        ))

    if domain == "x.com" or domain.endswith(".x.com"):
        return _swap_netloc("fixupx.com"), clean_original
    if domain == "twitter.com" or domain.endswith(".twitter.com"):
        return _swap_netloc("fxtwitter.com"), clean_original

    return clean_original, clean_original  # defensive fallback

async def _convert_instagram_async(url: str) -> tuple[str | None, str]:
    """Convert an Instagram URL using the healthiest available proxy.

    Returns (fixed_url, clean_url). If health checks are enabled and *all*
    candidate proxies fail to serve an OG embed, returns (None, clean_url) —
    the all-fail signal honoured by process_message (log + skip; do not send
    a replacement message; do not delete the original).
    """
    clean_original = _clean_query(url)
    parsed = urllib.parse.urlparse(clean_original)
    domain = (parsed.hostname or "").lower()
    path = parsed.path or "/"

    def _strip_ig_subdomain(host: str) -> str:
        """Drop a leading ``www.`` so the comparison matches IG_PROXY_ORDER tokens."""
        return host[4:] if host.startswith("www.") else host

    bare_host = _strip_ig_subdomain(domain)

    # Already on an *active* proxy — normalise via _instagram_url_with_proxy
    # so a pasted `www.toinstagram.com/...` (or any other proxy with www.)
    # becomes the canonical bare-host form we always emit. If the cleaned URL
    # was already canonical, the rewrite is a no-op and we still return it
    # so the caller short-circuits to the 2-link layout.
    matched_proxy = next(
        (p for p in IG_PROXY_ORDER if bare_host == p or bare_host.endswith("." + p)),
        None,
    )
    if matched_proxy is not None:
        # Never trigger a repost on an already-clean canonical proxy URL solely
        # because IG_CACHE_BUST is enabled.
        canonical_no_bust = _instagram_url_with_proxy(
            clean_original, matched_proxy, apply_cache_bust=False,
        )
        if canonical_no_bust == url:
            return canonical_no_bust, None
        canonical = _instagram_url_with_proxy(clean_original, matched_proxy)
        return canonical, None

    # On a HISTORICAL proxy (kk/ee/dd) that's no longer in IG_PROXY_ORDER →
    # re-host onto an active proxy, fall through to probing. First normalise
    # the URL back to instagram.com so the probe path is constructed cleanly.
    if any(bare_host == p or bare_host.endswith("." + p) for p in _HISTORICAL_IG_HOSTS):
        clean_original = urllib.parse.urlunparse((
            parsed.scheme or "https",
            "www.instagram.com",
            parsed.path,
            parsed.params,
            parsed.query,
            parsed.fragment,
        ))
        parsed = urllib.parse.urlparse(clean_original)
        domain = (parsed.hostname or "").lower()
        path = parsed.path or "/"

    # Snapshot override once so concurrent /setproxy changes don't cause mixed
    # candidates/logging inside a single conversion.
    override = _ig_proxy_override

    # Override forces a single proxy (admin escape hatch) — same all-fail
    # policy applies if it doesn't serve.
    if override is not None:
        candidates: list[str] = [override]
    else:
        candidates = [p for p in IG_PROXY_ORDER if not _IG_HEALTH.circuit_should_skip(p)]

    if not IG_VERIFY_EMBED:
        # Health checks disabled (deps missing or env opt-out).
        proxy = candidates[0] if candidates else IG_PROXY_ORDER[0]
        fixed = _instagram_url_with_proxy(clean_original, proxy)
        # When fixed equals clean_original the rewrite was a no-op (already on
        # the chosen proxy); signal that with clean_url=None so _build_message
        # collapses to the 2-link layout.
        return fixed, (None if fixed == clean_original else clean_original)

    if not candidates:
        # Every breaker is open with cooldown still active (or already has an
        # active half-open probe): fail closed without storming the roster.
        _log_evt(
            "ig_all_fail",
            tried=[],
            override=override,
            url=clean_original,
            last_error="circuit_open",
        )
        return None, clean_original

    last_error: str | None = None
    # A proxy that "passed" only via a redirect back to instagram.com is a
    # weak result: Telegram does not render embeds for plain instagram.com
    # links, so prefer any proxy that serves the embed itself and keep the
    # cleaned original URL only as a last-resort fallback (never publish raw
    # third-party redirect final_url).
    redirect_fallback: tuple[str, str, str | None] | None = None  # (clean_original, proxy, og)
    for proxy in candidates:
        try:
            passed, og_url, final_url = await _ig_probe(proxy, path)
            if not passed:
                continue
            # Detect whether the proxy actually served the embed itself or
            # 302'd back to instagram.com (common for /reel/ paths).
            if final_url and not _is_valid_html_destination("ig", proxy, proxy, path, final_url):
                continue
            served_by_proxy = True
            if final_url:
                served_by_proxy = _is_allowed_proxy_host("ig", proxy, _url_hostname(final_url))
            if served_by_proxy:
                fixed = _instagram_url_with_proxy(clean_original, proxy)
                _log_evt(
                    "ig_convert",
                    proxy=proxy,
                    og=og_url,
                    url=clean_original,
                    fixed=fixed,
                    served_by_proxy=True,
                )
                return fixed, clean_original
            if final_url and redirect_fallback is None:
                redirect_fallback = (clean_original, proxy, og_url)
        except Exception as e:  # noqa: BLE001
            last_error = type(e).__name__
            logger.warning("IG proxy %s probe failed (%s)", proxy, last_error)

    if redirect_fallback is not None:
        fixed, proxy, og_url = redirect_fallback
        _log_evt(
            "ig_convert",
            proxy=proxy,
            og=og_url,
            url=clean_original,
            fixed=fixed,
            served_by_proxy=False,
        )
        # Returning clean_url=None skips already-clean inputs (no self-replace
        # repost) and yields the clean 2-link layout when tracking was stripped.
        return fixed, None

    _log_evt(
        "ig_all_fail",
        tried=candidates,
        override=override,
        url=clean_original,
        last_error=last_error,
    )
    return None, clean_original

def _convert_facebook(url: str):
    """Facebook has no trusted built-in frontend; preserve its original host."""
    return _clean_query(url), None


async def _convert_tiktok_async(url: str) -> tuple[str | None, str]:
    """Return (fixed_url, clean_url) for TikTok links (app v1.7.0 parity).

    tiktok.com hosts are rewritten to the healthiest proxy from
    TIKTOK_PROXY_ORDER with the subdomain prefix preserved (vm.tiktok.com →
    vm.tnktok.com). Same health policy as Instagram: each candidate is probed
    (with the user's actual path) before the message is sent, a proxy that
    merely redirects back to tiktok.com is only a last-resort fallback, and
    if *every* proxy fails the caller gets (None, clean_url) — log + skip,
    original message stays.

    URLs already on a current proxy are cleaned only (clean_url=None); URLs
    on a legacy proxy (vxtiktok/tiktxk) are migrated to a healthy proxy,
    with the fallback link normalised back to tiktok.com.
    """
    cleaned_url = _clean_query(url)
    parsed = urllib.parse.urlparse(cleaned_url)
    domain = (parsed.hostname or "").lower()
    path = parsed.path or "/"

    known_proxies = tuple(TIKTOK_PROXY_ORDER) + _TIKTOK_PROXY_DOMAINS
    if any(domain == p or domain.endswith("." + p) for p in known_proxies):
        return cleaned_url, None

    source = next(
        (h for h in ("tiktok.com",) + _TIKTOK_LEGACY_PROXIES
         if domain == h or domain.endswith("." + h)),
        None,
    )
    if source is None:
        return cleaned_url, cleaned_url  # defensive fallback

    prefix = domain[: -len(source)]  # "" or "vm." / "vt." / "www." / "m."
    if prefix not in _ALLOWED_TIKTOK_PREFIXES:
        # Unknown TikTok subdomain: never generate outbound proxy probes or
        # invent arbitrary proxy subdomains; keep tracking cleanup only.
        return cleaned_url, None

    def _swap_host(new_host: str) -> str:
        return urllib.parse.urlunparse((
            parsed.scheme or "https",
            new_host,
            parsed.path,
            parsed.params,
            parsed.query,
            parsed.fragment,
        ))

    if source != "tiktok.com":
        # Legacy-proxy input: the fallback link must point at tiktok.com,
        # not at the dead legacy host.
        cleaned_url = _swap_host(prefix + "tiktok.com")

    candidates = [p for p in TIKTOK_PROXY_ORDER if not _TT_HEALTH.circuit_should_skip(p)]

    if not TIKTOK_VERIFY_EMBED:
        proxy = candidates[0] if candidates else TIKTOK_PROXY_ORDER[0]
        return _swap_host(prefix + proxy), cleaned_url

    if not candidates:
        _log_evt(
            "tiktok_all_fail",
            tried=[],
            url=cleaned_url,
            last_error="circuit_open",
        )
        return None, cleaned_url

    last_error: str | None = None
    redirect_fallback: tuple[str, str, str | None] | None = None
    for proxy in candidates:
        host = prefix + proxy
        try:
            passed, og_url, final_url = await _tt_probe(proxy, path, host=host)
            if not passed:
                continue
            if final_url and not _is_valid_html_destination("tiktok", proxy, host, path, final_url):
                continue
            served_by_proxy = True
            if final_url:
                served_by_proxy = _is_allowed_proxy_host("tiktok", proxy, _url_hostname(final_url))
            if served_by_proxy:
                fixed = _swap_host(host)
                _log_evt(
                    "tiktok_convert",
                    proxy=proxy,
                    og=og_url,
                    url=cleaned_url,
                    fixed=fixed,
                    served_by_proxy=True,
                )
                return fixed, cleaned_url
            if final_url and redirect_fallback is None:
                redirect_fallback = (cleaned_url, proxy, og_url)
        except Exception as e:  # noqa: BLE001
            last_error = type(e).__name__
            logger.warning("TikTok proxy %s probe failed (%s)", proxy, last_error)

    if redirect_fallback is not None:
        fixed, proxy, og_url = redirect_fallback
        _log_evt(
            "tiktok_convert",
            proxy=proxy,
            og=og_url,
            url=cleaned_url,
            fixed=fixed,
            served_by_proxy=False,
        )
        return fixed, None

    _log_evt(
        "tiktok_all_fail",
        tried=candidates,
        url=cleaned_url,
        last_error=last_error,
    )
    return None, cleaned_url

# ------------------------ MESSAGE BUILDER ----------------------------

# Helper to escape Telegram Markdown V2 special characters
def escape_markdown(text: str) -> str:
    if not text:
        return ''
    # Escape all Telegram MarkdownV2 special characters
    return re.sub(r'([\\_\*\[\]\(\)~`>#+\-=|{}.!])', r'\\\1', text)


def _escape_md_url(url: str) -> str:
    """Escape the two characters that break a MarkdownV2 inline-link URL.

    Without this, URLs containing ')' (e.g. Wikipedia article titles) make
    Telegram reject the whole message with BadRequest.
    """
    return url.replace("\\", "\\\\").replace(")", "\\)")

def _build_message(platform: str, username: str, fixed_url: str, clean_url: str | None, original_url: str, user_text: str = "") -> str:
    """Generate the final Telegram message according to platform template, escaping Markdown entities."""
    esc_username = escape_markdown(username)
    esc_divider = escape_markdown(DIVIDER)
    header = f'_Originally posted by {esc_username} on date and time of this message:_'

    # Build the message with user text if present
    if user_text:
        # Format user text as a blockquote - each line needs to start with >
        # Escape each line's content but not the > character
        quoted_lines = [f'> {escape_markdown(line)}' for line in user_text.split('\n')]
        quoted_text = '\n'.join(quoted_lines)
        header = f'{header}\n\n{quoted_text}'

    # Build MarkdownV2 hyperlink labels with proper escaping. When clean_url
    # is None we have no separate "fallback" link to render, so the primary
    # row drops the "& converted" suffix to read naturally. The 🔄 (loading)
    # icon signals "embed in progress" for converted links; for cleaned-only
    # URLs (no domain rewrite, no embed expected) we use ✅ to indicate the
    # URL is final and ready.
    if clean_url is None:
        label_fixed = escape_markdown("✅ Cleaned URL")
    else:
        label_fixed = escape_markdown("🔄 Cleaned & converted URL")
    label_clean = escape_markdown("✅ Clean URL (if embed isn't available)")
    label_original = escape_markdown("⛔ Original (dirty) URL")

    # Assemble hyperlink strings (URLs must escape only ')' and '\\' inside)
    fixed_link = f"[{label_fixed}]({_escape_md_url(fixed_url)})"
    clean_link = f"[{label_clean}]({_escape_md_url(clean_url)})" if clean_url else None
    original_link = f"[{label_original}]({_escape_md_url(original_url)})"

    # Combine links with single newline
    links = [fixed_link]
    if clean_link:
        links.append(clean_link)
    links.append(original_link)
    links_block = "\n".join(links)

    # Final composed message
    msg = (
        f"{header}\n\n{esc_divider}\n"
        f"{links_block}\n{esc_divider}"
    )
    return msg


# Retry controls are deliberately ephemeral.  The callback token never carries
# a URL or a target proxy; all routing data stays in this bounded in-memory
# record and disappears on restart or after one day.
_RETRY_CALLBACK_PREFIX = "fxr:"
_RETRY_STATE_TTL_SECONDS = 24 * 60 * 60
_RETRY_STATE_MAX = 5000
_RETRY_MIN_INTERVAL_SECONDS = 1.0
_RETRY_EDIT_RETRY_LIMIT = 1
_RETRY_MAX_RETRY_AFTER = 30.0
_X_PROXY_TARGETS = ("fixupx.com", "fxtwitter.com")


@dataclass
class _RetryState:
    token: str
    created_at: float
    chat_id: int
    bot_message_id: int | None
    owner_id: int
    platform: str
    username: str
    fixed_url: str
    clean_url: str | None
    original_url: str
    user_text: str
    proxy_targets: tuple[str, ...]
    last_click_at: float = 0.0
    in_flight: bool = False


_retry_states: "collections.OrderedDict[str, _RetryState]" = collections.OrderedDict()
_RETRY_UNAUTH_WINDOW_SECONDS = 10.0
_RETRY_UNAUTH_MAX_ATTEMPTS = 3
_retry_unauth_attempts: "collections.OrderedDict[tuple[int, int], list[float]]" = (
    collections.OrderedDict()
)


def _retry_target_key(platform: str, target: str) -> str:
    target = target.lower().rstrip(".")
    if platform == PLATFORM_INSTAGRAM and target.startswith("www."):
        return target[4:]
    return target


def _retry_proxy_targets(platform: str, fixed_url: str) -> tuple[str, ...]:
    """Return the configured alternatives while preserving TikTok prefixes."""
    if platform == PLATFORM_X:
        return _X_PROXY_TARGETS
    if platform == PLATFORM_INSTAGRAM:
        return tuple(
            proxy[4:] if proxy.lower().startswith("www.") else proxy
            for proxy in IG_PROXY_ORDER
        )
    if platform != PLATFORM_TIKTOK:
        return ()

    host = _url_hostname(fixed_url)
    for proxy in ("tiktok.com",) + tuple(TIKTOK_PROXY_ORDER) + _TIKTOK_PROXY_DOMAINS + _TIKTOK_LEGACY_PROXIES:
        proxy = proxy.lower().rstrip(".")
        if host == proxy:
            prefix = ""
            break
        if host.endswith("." + proxy):
            prefix = host[:-len(proxy)]
            break
    else:
        return ()
    if prefix not in _ALLOWED_TIKTOK_PREFIXES:
        return ()
    return tuple(prefix + proxy for proxy in TIKTOK_PROXY_ORDER)


def _new_retry_state(
    *, chat_id: int, bot_message_id: int | None, owner_id: int, platform: str,
    username: str, fixed_url: str, clean_url: str | None, original_url: str,
    user_text: str, token: str | None = None,
) -> _RetryState | None:
    targets = _retry_proxy_targets(platform, fixed_url)
    if len(targets) < 2:
        return None
    _prune_retry_states()
    token = token or _allocate_retry_token()
    return _RetryState(
        token=token,
        created_at=time.monotonic(),
        chat_id=chat_id,
        bot_message_id=bot_message_id,
        owner_id=owner_id,
        platform=platform,
        username=username,
        fixed_url=fixed_url,
        clean_url=clean_url,
        original_url=original_url,
        user_text=user_text,
        proxy_targets=targets,
    )


def _prune_retry_states(now: float | None = None) -> None:
    now = time.monotonic() if now is None else now
    expired = [
        token for token, state in _retry_states.items()
        if now - state.created_at >= _RETRY_STATE_TTL_SECONDS
    ]
    for token in expired:
        _retry_states.pop(token, None)
    while len(_retry_states) > _RETRY_STATE_MAX:
        _retry_states.popitem(last=False)


def _store_retry_state(state: _RetryState) -> None:
    _prune_retry_states()
    _retry_states[state.token] = state
    _retry_states.move_to_end(state.token)
    _prune_retry_states()


def _get_retry_state(token: str) -> _RetryState | None:
    _prune_retry_states()
    state = _retry_states.get(token)
    if state is not None:
        _retry_states.move_to_end(token)
    return state


def _clear_retry_states_for_message(chat_id: int, bot_message_id: int) -> None:
    for token, state in list(_retry_states.items()):
        if state.chat_id == chat_id and state.bot_message_id == bot_message_id:
            _retry_states.pop(token, None)


def _retry_alternative_targets(state: _RetryState) -> list[str]:
    """Cycle after the current proxy, including previously tried alternatives."""
    current_key = _retry_target_key(
        state.platform, urllib.parse.urlparse(state.fixed_url).hostname or "",
    )
    targets = state.proxy_targets
    current_index = next(
        (index for index, target in enumerate(targets)
         if _retry_target_key(state.platform, target) == current_key),
        None,
    )
    if current_index is not None:
        targets = targets[current_index + 1:] + targets[:current_index + 1]
    return [
        target for target in targets
        if _retry_target_key(state.platform, target) != current_key
    ]


def _retry_markup(state: _RetryState) -> InlineKeyboardMarkup | None:
    if not _retry_alternative_targets(state):
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton(
        "Try another proxy", callback_data=f"{_RETRY_CALLBACK_PREFIX}{state.token}",
    )]])


def _allocate_retry_token() -> str:
    _prune_retry_states()
    token = secrets.token_urlsafe(18)
    while token in _retry_states:
        token = secrets.token_urlsafe(18)
    return token


def _initial_retry_markup(platform: str, fixed_url: str) -> tuple[str | None, InlineKeyboardMarkup | None]:
    targets = _retry_proxy_targets(platform, fixed_url)
    if len(targets) < 2:
        return None, None
    current = _retry_target_key(
        platform, (urllib.parse.urlparse(fixed_url).hostname or ""),
    )
    if all(_retry_target_key(platform, target) == current for target in targets):
        return None, None
    token = _allocate_retry_token()
    return token, InlineKeyboardMarkup([[InlineKeyboardButton(
        "Try another proxy", callback_data=f"{_RETRY_CALLBACK_PREFIX}{token}",
    )]])


def _retry_url(state: _RetryState, target: str) -> str:
    parsed = urllib.parse.urlparse(state.fixed_url)
    return urllib.parse.urlunparse((
        parsed.scheme or "https",
        target,
        parsed.path,
        parsed.params,
        parsed.query,
        parsed.fragment,
    ))


def _is_message_not_modified(error: BadRequest) -> bool:
    """Telegram's no-op edit response can confirm an ambiguous earlier edit."""
    return "message is not modified" in str(error).lower()


def _is_message_not_found(error: BadRequest) -> bool:
    """Concurrent /delete calls can see Telegram's already-deleted response."""
    low = str(error).lower()
    return "message to delete not found" in low or "message not found" in low

# ------------------------ PLATFORM IDENTIFICATION --------------------

# Strict eTLD-aware match: a netloc matches if it is the host itself OR a
# subdomain (".host"). Avoids the substring false-positive where "x.com"
# matched "maxx.com" or "fakeinstagram.scam.com" matched Instagram.
_X_HOSTS = ("x.com", "twitter.com", "fixupx.com", "fxtwitter.com", "vxtwitter.com")
# Identification list intentionally includes both currently-active and
# historically-known proxies so URLs already on a dead proxy get re-routed
# to a working one in _convert_instagram_async.
_INSTAGRAM_HOSTS = ("instagram.com",) + tuple(IG_PROXY_ORDER) + _HISTORICAL_IG_HOSTS
_FACEBOOK_HOSTS = ("facebook.com", "fb.com", "fb.watch")
# NOTE: suffix matching means "kktiktok.com" does NOT accidentally match
# "tiktok.com" (no "." boundary) — each proxy must be listed explicitly.
_TIKTOK_HOSTS = ("tiktok.com",) + tuple(TIKTOK_PROXY_ORDER) + _TIKTOK_PROXY_DOMAINS + _TIKTOK_LEGACY_PROXIES


def _host_matches(domain: str, hosts: tuple[str, ...]) -> bool:
    return any(domain == host or domain.endswith("." + host) for host in hosts)


def _identify_platform(domain: str) -> str | None:
    domain = domain.lower()
    if _host_matches(domain, _X_HOSTS):
        return PLATFORM_X
    if _host_matches(domain, _INSTAGRAM_HOSTS):
        return PLATFORM_INSTAGRAM
    if _host_matches(domain, _FACEBOOK_HOSTS):
        return PLATFORM_FACEBOOK
    if _host_matches(domain, _TIKTOK_HOSTS):
        return PLATFORM_TIKTOK
    return None

# ------------------------ MAIN CONVERSION ENTRY ----------------------

async def convert_supported_url(url: str):
    """Detect platform and return (platform, fixed_url, clean_url).

    Mirrors the Android app's UrlProcessor: every URL is run through the
    cleaner engine; X / Instagram / Facebook / TikTok additionally get a
    domain rewrite. Other platforms (YouTube, Reddit, Amazon, Substack, …)
    fall into the PLATFORM_OTHER branch which only strips tracking.

    Return contract:
        (None, None, None)        — URL was already clean and not on a
                                    convert-platform; caller skips it.
        (PLATFORM_OTHER, c, None) — cleaning removed at least one param;
                                    the bot posts the cleaned URL.
        (PLATFORM_X|IG|FB|TIKTOK, f, c) — domain rewrite happened; ``c`` may
                                    be None when the input was already on the
                                    proxy (avoids duplicate links).
        (PLATFORM_INSTAGRAM|TIKTOK, None, c) — all-fail (every proxy failed
                                    the embed health check); caller logs and
                                    leaves the original message intact.
    """
    try:
        parsed = urllib.parse.urlparse(url)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or re.search(r"[\x00-\x20\x7f\\]", url)
                or re.search(r"%(?![0-9a-fA-F]{2})", url)):
            return None, None, None
        port = parsed.port  # validates malformed and out-of-range ports
    except ValueError:
        return None, None, None
    # Rewriting a non-default port could change the resource being requested.
    platform = _identify_platform(parsed.hostname) if port in (None, 80 if parsed.scheme == "http" else 443) else None
    if platform == PLATFORM_X:
        fixed, clean = _convert_x(url)
        if fixed == url and clean is None:
            return None, None, None
        return platform, fixed, clean
    if platform == PLATFORM_INSTAGRAM:
        fixed, clean = await _convert_instagram_async(url)
        if fixed == url and clean is None:
            return None, None, None
        return platform, fixed, clean
    if platform == PLATFORM_FACEBOOK:
        fixed, clean = _convert_facebook(url)
        if fixed == url and clean is None:
            return None, None, None
        return platform, fixed, clean
    if platform == PLATFORM_TIKTOK:
        fixed, clean = await _convert_tiktok_async(url)
        if fixed == url and clean is None:
            return None, None, None
        return platform, fixed, clean

    # Any other host: run the cleaner engine. If it didn't change the URL,
    # the bot has nothing useful to add → skip silently.
    cleaned = _clean_query(url)
    if cleaned == url:
        return None, None, None
    return PLATFORM_OTHER, cleaned, None

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send a message when the command /start is issued."""
    if update.message is None:
        return  # e.g. channel post or edited message
    await update.message.reply_text(
        "🤖 <b>FixupXer</b> cleans tracking links and converts supported social links for Telegram previews.\n\n"
        "🔄 X/Twitter → fixupx.com or fxtwitter.com\n"
        "📸 Instagram and 🎵 TikTok → a configured embed proxy\n"
        "📘 Facebook and other supported sites → tracking cleanup\n\n"
        "Functional parameters stay intact. Preview availability depends on Telegram and the selected proxy.\n"
        "When a repost has alternatives, use <b>Try another proxy</b> to edit that same repost.\n\n"
        "Add me to a group and send a link. The original poster or a group admin can remove my repost with /delete.",
        parse_mode="HTML"
    )

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send a message when the command /help is issued."""
    if update.message is None:
        return
    await update.message.reply_text(
        "📝 <b>FixupXer help</b>\n\n"
        "Send a supported URL in a chat. I clean known tracking parameters, convert X/Twitter, Instagram and TikTok links, and preserve functional parameters.\n\n"
        "Each repost keeps its topic and preview target. Preview availability depends on Telegram and the selected proxy. If alternatives are configured, <b>Try another proxy</b> edits the same repost; only the original poster or a chat admin may use it.\n\n"
        "I repost up to three links and delete the original only after complete delivery. Long or failed deliveries keep the original.\n\n"
        "<b>Commands</b>\n"
        "• /start – Welcome\n"
        "• /help – This help\n"
        "• /delete – Delete a repost (original poster/admin)\n"
        "• /stats – Usage statistics (admins)",
        parse_mode="HTML"
    )

def _stats_query_sync() -> dict:
    conn = _db_connect()
    try:
        cur = conn.cursor()
        # Private chats (DMs with the bot) have no title and are not groups;
        # count and rank them separately so the group stats stay meaningful.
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


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show bot usage statistics to authorized admins in private DMs only."""
    if update.message is None or update.message.from_user is None:
        return
    chat = update.effective_chat or update.message.chat
    if chat is None or getattr(chat, "type", None) != "private":
        return
    user_id = update.message.from_user.id
    if user_id not in BOT_ADMINS:
        await update.message.reply_text("You are not authorized to view bot statistics.")
        return
    if STATS_DISABLED:
        await update.message.reply_text(
            "Statistics collection is disabled (FIXUPXER_DISABLE_STATS=1)."
        )
        return

    data = await asyncio.to_thread(_stats_query_sync)

    parts = [
        "📊 *Bot Statistics*",
        "",
        f"*Total Groups:* {data['total_groups']}",
        f"*Total DMs:* {data['total_dms']}",
        f"*Total Users:* {data['total_users']}",
        f"*Total Conversions:* {data['total_conversions']}",
        "",
    ]
    if data["active_chats"]:
        parts.append("*Most Active Groups:*")
        for title, count in data["active_chats"]:
            label = escape_markdown(title or "Unknown")
            parts.append(f"\\- {label}: {count} conversions")
        parts.append("")
    if data["active_users"]:
        parts.append("*Most Active Users:*")
        for username, count in data["active_users"]:
            label = escape_markdown(username or "Unknown")
            parts.append(f"\\- @{label}: {count} conversions")

    await update.message.reply_text("\n".join(parts), parse_mode="MarkdownV2")

async def _delayed_delete(context: ContextTypes.DEFAULT_TYPE) -> None:
    """job_queue callback: delete a message after the scheduled delay.

    PTB v20+ requires an async callable; the previous lambda returned a
    coroutine that was never awaited (silent no-op).
    """
    chat_id, message_id = context.job.data
    try:
        await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception as e:  # noqa: BLE001 - best-effort cleanup
        logger.warning("Delayed delete failed (%s)", type(e).__name__)


async def delete_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /delete: original poster or chat admin can remove the bot's reply.

    Authorisation prefers the in-memory map (fast path) and falls back to the
    SQLite ``delete_tokens`` table so /delete keeps working across bot
    restarts.
    """
    if (update.message is None or update.message.from_user is None
            or not update.message.reply_to_message):
        return  # /delete must reply to a message.
    replied = update.message.reply_to_message
    if replied.from_user is None or replied.from_user.id != context.bot.id:
        return  # Only this bot's own reposts can be /delete'd.

    user_id = update.message.from_user.id
    chat_id = update.effective_chat.id
    bot_message_id = replied.message_id
    message_key = (chat_id, bot_message_id)

    try:
        is_original_poster = user_message_map.get(message_key) == user_id
        if not is_original_poster:
            db_user = await _lookup_delete_token(chat_id, bot_message_id)
            is_original_poster = db_user == user_id
        is_admin = False
        if not is_original_poster:
            chat_member = await context.bot.get_chat_member(chat_id, user_id)
            is_admin = chat_member.status in ("administrator", "creator")

        if is_original_poster or is_admin:
            try:
                await context.bot.delete_message(chat_id=chat_id, message_id=bot_message_id)
            except BadRequest as e:
                if not _is_message_not_found(e):
                    raise
                logger.info("Bot repost was already deleted concurrently")
            # The repost is gone even if Telegram rejects deletion of the
            # command itself; invalidate its retry token immediately.
            _clear_retry_states_for_message(chat_id, bot_message_id)
            try:
                await update.message.delete()
            except TelegramError as e:
                logger.warning("Failed to delete /delete command (%s)", type(e).__name__)
            user_message_map.pop(message_key, None)
            await _remove_delete_token(chat_id, bot_message_id)
            logger.info("Bot repost deleted by an authorized user")
        else:
            warn_msg = await update.message.reply_text(
                "You can only delete messages that were originally posted by you.",
                reply_to_message_id=update.message.message_id,
            )
            if context.job_queue is not None:
                context.job_queue.run_once(
                    _delayed_delete,
                    when=5,
                    data=(chat_id, update.message.message_id),
                )
                warn_id = getattr(warn_msg, "message_id", None)
                if isinstance(warn_id, int):
                    context.job_queue.run_once(
                        _delayed_delete,
                        when=5,
                        data=(chat_id, warn_id),
                    )
    except BadRequest as e:
        logger.error("BadRequest in /delete (%s)", type(e).__name__)
        await update.message.reply_text(
            "Failed to delete the message — I might not have admin rights.",
            reply_to_message_id=update.message.message_id,
        )
    except Forbidden as e:
        logger.warning("Forbidden in /delete (%s)", type(e).__name__)
    except TelegramError as e:
        logger.error("TelegramError in /delete (%s)", type(e).__name__)
    except Exception as error:
        logger.error("Unexpected error in /delete (%s)", type(error).__name__)

async def setproxy_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only Instagram proxy override.

    Usage (DM only):
      /setproxy <domain>   force a specific proxy (must be in IG_PROXY_ORDER)
      /setproxy auto       restore automatic fallback
      /setproxy status     show health table for all proxies
    """
    global _ig_proxy_override
    if update.message is None or update.message.from_user is None:
        return
    user_id = update.message.from_user.id
    if user_id not in BOT_ADMINS:
        return  # Silent no-op for non-admins.
    if update.effective_chat.type != "private":
        await update.message.reply_text(
            "Use /setproxy in a private chat with the bot."
        )
        return

    args = context.args or []
    if not args:
        await update.message.reply_text(
            "Usage: /setproxy <domain> | auto | status"
        )
        return
    sub = args[0].strip().lower()

    if sub == "status":
        def _status_row(hc: _ProxyHealthChecker, proxy: str) -> str:
            c = hc.circuit_get(proxy)
            ok, fail = hc.event_counts_1h(proxy)
            state = c["state"]
            if state == "open":
                remaining = max(
                    0,
                    _IG_CIRCUIT_OPEN_SECONDS - int(_monotonic() - c["opened_ts"]),
                )
                state = f"open({remaining}s)"
            return f"{proxy:<16}{state:<12}{ok}/{fail}"

        rows = ["Instagram       State       Last 1h ok/fail"]
        rows.extend(_status_row(_IG_HEALTH, p) for p in IG_PROXY_ORDER)
        rows.append(f"Override: {_ig_proxy_override or 'auto'}")
        rows.append("")
        rows.append("TikTok          State       Last 1h ok/fail")
        rows.extend(_status_row(_TT_HEALTH, p) for p in TIKTOK_PROXY_ORDER)
        body = "\n".join(rows)
        await update.message.reply_text(
            f"<pre>{html_escape(body)}</pre>", parse_mode="HTML",
        )
        return

    if sub == "auto":
        _ig_proxy_override = None
        await update.message.reply_text("Override cleared; auto-fallback active.")
        return

    if sub not in [p.lower() for p in IG_PROXY_ORDER]:
        allowed = ", ".join(IG_PROXY_ORDER)
        await update.message.reply_text(
            f"Unknown proxy: {sub}. Allowed: {allowed}"
        )
        return

    _ig_proxy_override = sub
    await update.message.reply_text(f"Override set to {sub}.")


async def _background_probe(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Periodic per-proxy probe used to keep health fresh and close circuit breakers proactively."""
    if IG_VERIFY_EMBED:
        for proxy in IG_PROXY_ORDER:
            try:
                await _ig_probe_fresh(proxy, _IG_BG_PROBE_PATH)
            except Exception as e:  # noqa: BLE001
                logger.warning("Background probe of %s failed (%s)", proxy, type(e).__name__)
    if TIKTOK_VERIFY_EMBED:
        for proxy in TIKTOK_PROXY_ORDER:
            try:
                await _tt_probe_fresh(proxy, _TT_BG_PROBE_PATH)
            except Exception as e:  # noqa: BLE001
                logger.warning("Background probe of %s failed (%s)", proxy, type(e).__name__)


_MAX_URLS_PER_MESSAGE = 3


_SEND_INTERVAL_GROUP = 3.1
_SEND_INTERVAL_PRIVATE = 1.05
_SEND_RETRY_LIMIT = 2
_SEND_MAX_RETRY_AFTER = 30.0
_last_repost_at: collections.OrderedDict = collections.OrderedDict()
_chat_send_locks: "weakref.WeakValueDictionary[int, asyncio.Lock]" = (
    weakref.WeakValueDictionary()
)


def _get_chat_send_lock(chat_id: int) -> asyncio.Lock:
    lock = _chat_send_locks.get(chat_id)
    if lock is None:
        lock = asyncio.Lock()
        _chat_send_locks[chat_id] = lock
    return lock


def _fits_telegram_message(text: str) -> bool:
    # Conservative: markup also counts here. UTF-16 covers emoji surrogate pairs.
    return len(text.encode("utf-16-le")) // 2 <= 4096


def _remember_poster(chat_id: int, message_id: int, user_id: int) -> None:
    key = (chat_id, message_id)
    if (not hasattr(user_message_map, "maxsize")
            and key not in user_message_map and len(user_message_map) >= 5000):
        user_message_map.pop(next(iter(user_message_map)))
    user_message_map[key] = user_id


async def _send_repost(
    bot, chat, text: str, thread_id: int | None, preview_url: str | None = None,
    reply_markup: InlineKeyboardMarkup | None = None,
):
    """Space reposts per chat under a weak lock and retry explicit flood control."""
    lock = _get_chat_send_lock(chat.id)
    async with lock:
        interval = _SEND_INTERVAL_PRIVATE if chat.type == "private" else _SEND_INTERVAL_GROUP
        elapsed = time.monotonic() - _last_repost_at.get(chat.id, -float("inf"))
        if elapsed < interval:
            await asyncio.sleep(interval - elapsed)
        kwargs = {
            "chat_id": chat.id, "text": text, "parse_mode": "MarkdownV2",
            "link_preview_options": LinkPreviewOptions(
                url=preview_url, is_disabled=False,
            ),
        }
        if thread_id is not None:
            kwargs["message_thread_id"] = thread_id
        if reply_markup is not None:
            kwargs["reply_markup"] = reply_markup
        for attempt in range(_SEND_RETRY_LIMIT + 1):
            try:
                result = await bot.send_message(**kwargs)
                _last_repost_at[chat.id] = time.monotonic()
                _last_repost_at.move_to_end(chat.id)
                if len(_last_repost_at) > 2000:
                    _last_repost_at.popitem(last=False)
                return result
            except RetryAfter as error:
                delay = error.retry_after
                seconds = delay.total_seconds() if hasattr(delay, "total_seconds") else float(delay)
                if attempt == _SEND_RETRY_LIMIT or seconds > _SEND_MAX_RETRY_AFTER:
                    raise
                logger.warning("Telegram flood control; retrying a repost")
                await asyncio.sleep(max(0, seconds) + 0.1)
        raise RuntimeError("Unreachable retry state")


async def _edit_repost(
    bot, *, chat_id: int, message_id: int, text: str, preview_url: str,
    reply_markup: InlineKeyboardMarkup | None,
):
    """Edit a retry repost, retrying only explicit bounded flood-control errors."""
    kwargs = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "parse_mode": "MarkdownV2",
        "link_preview_options": LinkPreviewOptions(
            url=preview_url, is_disabled=False,
        ),
        "reply_markup": reply_markup,
    }
    for attempt in range(_RETRY_EDIT_RETRY_LIMIT + 1):
        try:
            return await bot.edit_message_text(**kwargs)
        except RetryAfter as error:
            delay = error.retry_after
            seconds = delay.total_seconds() if hasattr(delay, "total_seconds") else float(delay)
            if attempt == _RETRY_EDIT_RETRY_LIMIT or seconds > _RETRY_MAX_RETRY_AFTER:
                raise
            logger.warning("Telegram flood control; retrying a proxy edit")
            await asyncio.sleep(max(0, seconds) + 0.1)
    raise RuntimeError("Unreachable retry edit state")


async def _answer_callback(query, text: str) -> None:
    try:
        await query.answer(text)
    except TelegramError:
        # A stale callback can outlive Telegram's answer window.  It must not
        # turn into a message edit or an unhandled update exception.
        logger.debug("Callback answer was no longer available")


def _is_retry_unauth_throttled(chat_id: int, user_id: int, now: float) -> bool:
    key = (chat_id, user_id)
    attempts = _retry_unauth_attempts.get(key)
    if not attempts:
        return False
    recent = [ts for ts in attempts if now - ts < _RETRY_UNAUTH_WINDOW_SECONDS]
    if recent:
        _retry_unauth_attempts[key] = recent
    else:
        _retry_unauth_attempts.pop(key, None)
    return len(recent) >= _RETRY_UNAUTH_MAX_ATTEMPTS


def _record_retry_unauth_attempt(chat_id: int, user_id: int, now: float) -> None:
    key = (chat_id, user_id)
    recent = [
        ts for ts in _retry_unauth_attempts.get(key, [])
        if now - ts < _RETRY_UNAUTH_WINDOW_SECONDS
    ]
    recent.append(now)
    _retry_unauth_attempts[key] = recent
    _retry_unauth_attempts.move_to_end(key)
    while len(_retry_unauth_attempts) > 2000:
        _retry_unauth_attempts.popitem(last=False)


async def retry_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Switch one repost to the next configured proxy in the same message."""
    query = update.callback_query
    if query is None:
        return
    data = query.data or ""
    if not data.startswith(_RETRY_CALLBACK_PREFIX):
        await _answer_callback(query, "This retry button is no longer valid.")
        return
    token = data[len(_RETRY_CALLBACK_PREFIX):]
    if not token or len(data) > 64 or len(token) > 64:
        await _answer_callback(query, "This retry button is no longer valid.")
        return

    state = _get_retry_state(token)
    if state is None:
        await _answer_callback(query, "This retry button has expired or the bot restarted.")
        return

    message = query.message
    query_chat = getattr(getattr(message, "chat", None), "id", None)
    query_message_id = getattr(message, "message_id", None)
    if message is None or query_chat != state.chat_id or not isinstance(query_message_id, int):
        await _answer_callback(query, "This retry button is no longer valid.")
        return
    if state.bot_message_id is not None and query_message_id != state.bot_message_id:
        await _answer_callback(query, "This retry button is no longer valid.")
        return
    if state.bot_message_id is None:
        msg_from_id = getattr(getattr(message, "from_user", None), "id", None)
        bot_id = getattr(context.bot, "id", None)
        if msg_from_id is not None and bot_id is not None and msg_from_id != bot_id:
            await _answer_callback(query, "This retry button is no longer valid.")
            return

    user = query.from_user
    if user is None:
        await _answer_callback(query, "This retry button is no longer valid.")
        return

    # Fast pre-checks before any network call (get_chat_member).
    if state.in_flight:
        await _answer_callback(query, "A proxy retry is already in progress.")
        return
    pre_now = _monotonic()
    if pre_now - state.last_click_at < _RETRY_MIN_INTERVAL_SECONDS:
        await _answer_callback(query, "Please wait before trying another proxy.")
        return

    authorised = user.id == state.owner_id
    if not authorised:
        if _is_retry_unauth_throttled(state.chat_id, user.id, pre_now):
            await _answer_callback(query, "Only the original poster or a chat admin can do that.")
            return
        try:
            member = await context.bot.get_chat_member(state.chat_id, user.id)
            authorised = member.status in ("administrator", "creator")
        except TelegramError:
            authorised = False
        if not authorised:
            _record_retry_unauth_attempt(state.chat_id, user.id, _monotonic())
    if not authorised:
        await _answer_callback(query, "Only the original poster or a chat admin can do that.")
        return

    # Re-check state identity, in_flight and throttle atomically after
    # awaiting get_chat_member so concurrent admin clicks cannot both enter.
    if _get_retry_state(token) is not state:
        await _answer_callback(query, "This retry button has expired or the bot restarted.")
        return
    if state.bot_message_id is None:
        state.bot_message_id = query_message_id
    elif query_message_id != state.bot_message_id:
        await _answer_callback(query, "This retry button is no longer valid.")
        return
    if state.in_flight:
        await _answer_callback(query, "A proxy retry is already in progress.")
        return
    now = _monotonic()
    if now - state.last_click_at < _RETRY_MIN_INTERVAL_SECONDS:
        await _answer_callback(query, "Please wait before trying another proxy.")
        return
    alternatives = _retry_alternative_targets(state)
    if not alternatives:
        await _answer_callback(query, "No other configured proxy is available.")
        return

    target = alternatives[0]
    new_fixed_url = _retry_url(state, target)
    new_text = _build_message(
        state.platform, state.username, new_fixed_url, state.clean_url,
        state.original_url, state.user_text,
    )
    if not _fits_telegram_message(new_text):
        await _answer_callback(query, "The repost is too long to edit safely.")
        return

    # Reserve in_flight synchronously before any await.
    state.in_flight = True
    try:
        await _edit_repost(
            context.bot,
            chat_id=state.chat_id,
            message_id=state.bot_message_id,
            text=new_text,
            preview_url=new_fixed_url,
            reply_markup=_retry_markup(replace(state, fixed_url=new_fixed_url)),
        )
    except RetryAfter:
        state.last_click_at = _monotonic()
        await _answer_callback(query, "Telegram is rate-limiting this retry; try again shortly.")
        state.last_click_at = _monotonic()
        return
    except BadRequest as error:
        if not _is_message_not_modified(error):
            state.last_click_at = _monotonic()
            await _answer_callback(query, "Telegram could not update this repost. Try again shortly.")
            state.last_click_at = _monotonic()
            return
        # A previous ambiguous request may already have been accepted by
        # Telegram.  A later explicit click returning this no-op response is
        # confirmation of the same target, so advance once without retrying
        # the ambiguous request automatically.
    except TelegramError:
        state.last_click_at = _monotonic()
        await _answer_callback(query, "Telegram could not update this repost. Try again shortly.")
        state.last_click_at = _monotonic()
        return
    except Exception as error:  # noqa: BLE001 - transport mocks may raise other errors
        state.last_click_at = _monotonic()
        logger.warning("Proxy retry edit failed (%s)", type(error).__name__)
        await _answer_callback(query, "Telegram could not update this repost. Try again shortly.")
        state.last_click_at = _monotonic()
        return
    finally:
        state.in_flight = False

    # Advance only after Telegram confirmed the edit.  A failed or ambiguous
    # request therefore leaves the same target available for an explicit retry.
    state.fixed_url = new_fixed_url
    state.last_click_at = _monotonic()
    if _retry_states.get(state.token) is state:
        _retry_states.move_to_end(state.token, last=True)
    await _answer_callback(query, "Reposted with another proxy.")
    # Refresh last_click_at after query.answer completes so a queued rapid
    # double-click released from the per-chat FIFO immediately after a slow
    # answer() still observes the throttle window.
    state.last_click_at = _monotonic()


async def process_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Repost up to three URLs; remove originals only after complete safe delivery."""
    incoming = update.message
    if incoming is None or not incoming.text or incoming.from_user is None:
        return
    user = incoming.from_user
    if user.is_bot:
        return
    message = incoming.text
    protected_entities = [entity for entity in (incoming.entities or ()) if entity.type != "url"]
    candidates = {}
    for match in URL_PATTERN.finditer(message):
        candidate = _trim_url_trail(match.group())
        start_utf16 = len(message[:match.start()].encode("utf-16-le")) // 2
        end_utf16 = start_utf16 + len(candidate.encode("utf-16-le")) // 2
        if any(start_utf16 < entity.offset + entity.length and end_utf16 > entity.offset
               for entity in protected_entities):
            continue  # Never expose a spoiler/code URL or replace a hidden link label.
        candidates.setdefault(candidate, match.start())
    if not candidates:
        return

    chat = update.effective_chat
    username = f"@{user.username}" if user.username else user.first_name
    sent_count = 0
    attempted_count = 0
    user_text_attached = False
    stats_tracked = False
    # Hidden link targets, spoilers and other Telegram formatting cannot be
    # faithfully recreated as a plain blockquote. Keep that original in place.
    rich_text = bool(protected_entities)
    preserve_original = rich_text
    for candidate, url_start in candidates.items():
        if attempted_count >= _MAX_URLS_PER_MESSAGE:
            preserve_original = True
            break
        try:
            platform, fixed_url, clean_url = await convert_supported_url(candidate)
        except Exception as error:  # a single malformed link must not lose other text
            logger.warning("URL conversion failed (%s)", type(error).__name__)
            preserve_original = True
            continue
        if platform is None:
            continue
        attempted_count += 1
        if fixed_url is None:
            logger.warning("%s proxies unavailable; keeping original message", platform)
            preserve_original = True
            continue

        user_text = ""
        if not user_text_attached and not rich_text:
            # Use the matched span, never a substring search which can hit a
            # shorter URL embedded in an earlier, unrelated candidate.
            user_text = message[:url_start] + message[url_start + len(candidate):]
        final_user_text = user_text
        final_message = _build_message(
            platform, username, fixed_url, clean_url, candidate, user_text,
        )
        attaches_text = not user_text_attached and not rich_text
        if not _fits_telegram_message(final_message):
            # The original carries the full text; send only a compact link reply.
            preserve_original = True
            attaches_text = False
            final_message = _build_message(
                platform, username, fixed_url, clean_url, candidate, "",
            )
            final_user_text = ""
        if not _fits_telegram_message(final_message):
            logger.warning("Link reply exceeds Telegram's message limit; keeping original")
            continue

        retry_token, retry_markup = _initial_retry_markup(platform, fixed_url)
        retry_state = None
        if retry_token is not None:
            retry_state = _new_retry_state(
                chat_id=chat.id,
                bot_message_id=None,
                owner_id=user.id,
                platform=platform,
                username=username,
                fixed_url=fixed_url,
                clean_url=clean_url,
                original_url=candidate,
                user_text=final_user_text,
                token=retry_token,
            )
            if retry_state is not None:
                _store_retry_state(retry_state)
        try:
            bot_message = await _send_repost(
                context.bot, chat, final_message, incoming.message_thread_id,
                preview_url=fixed_url,
                reply_markup=retry_markup,
            )
        except Forbidden:
            if retry_token is not None:
                _retry_states.pop(retry_token, None)
            logger.warning("Bot may not send messages in this chat")
            return
        except BadRequest as error:
            if retry_token is not None:
                _retry_states.pop(retry_token, None)
            logger.warning("Repost failed (%s); keeping original", type(error).__name__)
            preserve_original = True
            continue
        except Exception as error:
            # A timeout may mean Telegram accepted the message. Do not resend it;
            # keep any pre-registered retry state so a click on a delivered
            # message can still bind its message_id.
            logger.warning("Repost failed (%s); keeping original", type(error).__name__)
            preserve_original = True
            continue

        sent_count += 1
        user_text_attached = user_text_attached or attaches_text
        _remember_poster(chat.id, bot_message.message_id, user.id)
        if retry_state is not None:
            retry_state.bot_message_id = bot_message.message_id
            if _retry_states.get(retry_state.token) is retry_state:
                _retry_states.move_to_end(retry_state.token)
        try:
            await _save_delete_token(bot_message.message_id, chat.id, user.id)
            if not stats_tracked:
                await track_user(user)
                await track_chat(chat)
                stats_tracked = True
            await track_conversion(user.id, chat.id, clean_url or fixed_url, fixed_url)
        except Exception as error:
            logger.warning("Repost metadata could not be saved (%s)", type(error).__name__)
            preserve_original = True
        logger.info("URL processed (platform=%s)", platform)

    if sent_count == 0 or preserve_original or not user_text_attached:
        return
    try:
        await incoming.delete()
    except (BadRequest, Forbidden):
        logger.warning("Original message retained: deletion is not permitted or available")
    except TelegramError as error:
        logger.warning("Original message retained (%s)", type(error).__name__)


async def _on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Central PTB error handler.

    Exception types identify failures without leaking URLs, tokens or messages.
    """
    err = context.error
    if isinstance(err, (Conflict, NetworkError)):
        logger.warning("Telegram transport error (%s)", type(err).__name__)
        return
    logger.error("Unhandled update error (%s)", type(err).__name__)


async def _post_shutdown(_application) -> None:
    """Close httpx, DNS executor, and run a SQLite WAL checkpoint on shutdown."""
    global _probe_http_client, _DNS_EXECUTOR
    if _probe_http_client is not None:
        client, _probe_http_client = _probe_http_client, None
        try:
            await client.aclose()
        except Exception as e:  # noqa: BLE001
            logger.warning("Error closing httpx client (%s)", type(e).__name__)
    if _DNS_EXECUTOR is not None:
        executor, _DNS_EXECUTOR = _DNS_EXECUTOR, None
        executor.shutdown(wait=False, cancel_futures=True)
    if not STATS_DISABLED:
        try:
            await asyncio.to_thread(_wal_checkpoint_sync)
        except Exception as e:  # noqa: BLE001
            logger.warning("WAL checkpoint failed (%s)", type(e).__name__)


def _wal_checkpoint_sync() -> None:
    with _DB_LOCK:
        conn = _db_connect()
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.commit()
        finally:
            conn.close()


def _close_unawaited_coroutine(coroutine) -> None:
    close_fn = getattr(coroutine, "close", None)
    if callable(close_fn):
        close_fn()


def _extract_update_chat_id(update: object) -> int | None:
    eff = getattr(update, "effective_chat", None)
    cid = getattr(eff, "id", None)
    if isinstance(cid, int) and not isinstance(cid, bool):
        return cid
    msg = getattr(update, "message", None)
    cid = getattr(getattr(msg, "chat", None), "id", None)
    if isinstance(cid, int) and not isinstance(cid, bool):
        return cid
    cb = getattr(update, "callback_query", None)
    cid = getattr(getattr(getattr(cb, "message", None), "chat", None), "id", None)
    if isinstance(cid, int) and not isinstance(cid, bool):
        return cid
    return None


class _PerChatFairUpdateProcessor(BaseUpdateProcessor):
    """Per-chat FIFO scheduler placed BEFORE the inner 16-worker concurrency pool.

    PTB's BaseUpdateProcessor.process_update is @final and acquires its base
    semaphore before calling do_process_update. We configure the base class
    with a larger outer queue capacity (default 1024) and enforce the real
    concurrency limit (16 active updates, configurable via
    FIXUPXER_MAX_ACTIVE_UPDATES) inside do_process_update AFTER each chat's
    FIFO turn is granted — so 16+ slow updates from chat A queue in chat A's
    bounded deque and never starve chat B.

    Also deduplicates repeated Telegram update_ids in memory (LRU/TTL) so
    duplicate webhook redeliveries during a process lifetime do not double-repost.
    Note: update_id deduplication is in-memory and resets on process restart.
    """

    def __init__(
        self,
        *,
        max_active_updates: int = 16,
        max_queued_updates: int = 1024,
        max_per_chat_queue: int = 32,
        dedup_maxsize: int = 10_000,
        dedup_ttl_seconds: float = 3600.0,
    ) -> None:
        super().__init__(max_concurrent_updates=max_queued_updates)
        self._max_active_updates = max_active_updates
        self._max_per_chat_queue = max_per_chat_queue
        self._dedup_maxsize = dedup_maxsize
        self._dedup_ttl_seconds = dedup_ttl_seconds
        self._active_semaphore: asyncio.Semaphore | None = None
        self._chat_queues: dict[int, collections.deque[asyncio.Event]] = {}
        self._active_updates: set[int] = set()
        self._seen_updates: collections.OrderedDict[int, float] = collections.OrderedDict()
        self._shutting_down = False

    def _get_active_semaphore(self) -> asyncio.Semaphore:
        if self._active_semaphore is None:
            self._active_semaphore = asyncio.Semaphore(self._max_active_updates)
        return self._active_semaphore

    @staticmethod
    def _extract_update_id(update: object) -> int | None:
        update_id = getattr(update, "update_id", None)
        if isinstance(update_id, int) and not isinstance(update_id, bool):
            return update_id
        return None

    def _prune_seen_updates(self, now: float) -> None:
        cutoff = now - self._dedup_ttl_seconds
        while self._seen_updates:
            oldest_key, oldest_ts = next(iter(self._seen_updates.items()))
            if oldest_ts <= cutoff:
                self._seen_updates.pop(oldest_key, None)
            else:
                break

    def _is_duplicate_id(self, update_id: int | None) -> bool:
        if update_id is None:
            return False
        self._prune_seen_updates(time.monotonic())
        return update_id in self._active_updates or update_id in self._seen_updates

    def _record_completed_id(self, update_id: int | None) -> None:
        if update_id is None:
            return
        now = time.monotonic()
        self._prune_seen_updates(now)
        self._seen_updates[update_id] = now
        self._seen_updates.move_to_end(update_id)
        while len(self._seen_updates) > self._dedup_maxsize:
            self._seen_updates.popitem(last=False)

    async def initialize(self) -> None:
        self._shutting_down = False
        self._active_semaphore = asyncio.Semaphore(self._max_active_updates)

    async def shutdown(self) -> None:
        self._shutting_down = True
        for queue in list(self._chat_queues.values()):
            for turn in list(queue):
                turn.set()
        self._chat_queues.clear()

    async def do_process_update(self, update: object, coroutine) -> None:
        if self._shutting_down:
            _close_unawaited_coroutine(coroutine)
            return
        update_id = self._extract_update_id(update)
        if self._is_duplicate_id(update_id):
            _close_unawaited_coroutine(coroutine)
            return

        chat_id = _extract_update_chat_id(update)
        if chat_id is None:
            if update_id is not None:
                self._active_updates.add(update_id)
            started = False
            try:
                if self._shutting_down:
                    return
                async with self._get_active_semaphore():
                    if self._shutting_down:
                        return
                    started = True
                    await coroutine
            finally:
                if not started:
                    _close_unawaited_coroutine(coroutine)
                if update_id is not None:
                    self._active_updates.discard(update_id)
                    if started:
                        self._record_completed_id(update_id)
            return

        queue = self._chat_queues.get(chat_id)
        if queue is not None and len(queue) >= self._max_per_chat_queue:
            # Drop BEFORE recording update_id so a later redelivery after the
            # queue drains is not permanently suppressed.
            logger.warning("Per-chat update queue full; dropping update")
            _close_unawaited_coroutine(coroutine)
            return
        if queue is None:
            queue = collections.deque()
            self._chat_queues[chat_id] = queue

        if update_id is not None:
            self._active_updates.add(update_id)

        turn = asyncio.Event()
        queue.append(turn)
        if len(queue) == 1:
            turn.set()

        started = False
        try:
            await turn.wait()
            if self._shutting_down:
                return
            async with self._get_active_semaphore():
                if self._shutting_down:
                    return
                started = True
                await coroutine
        finally:
            if not started:
                _close_unawaited_coroutine(coroutine)
            if update_id is not None:
                self._active_updates.discard(update_id)
                if started:
                    self._record_completed_id(update_id)
            q = self._chat_queues.get(chat_id)
            if q is not None:
                if q and q[0] is turn:
                    q.popleft()
                    if q:
                        q[0].set()
                    else:
                        self._chat_queues.pop(chat_id, None)
                else:
                    with contextlib.suppress(ValueError):
                        q.remove(turn)
                    if not q:
                        self._chat_queues.pop(chat_id, None)


_TELEGRAM_WEBHOOK_PORTS = frozenset({None, 80, 88, 443, 8443})
_WEBHOOK_SECRET_RE = re.compile(r"[A-Za-z0-9_-]{1,256}\Z")
_WEBHOOK_PATH_RE = re.compile(r"(?:/?|/?[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*/?)\Z")
_MAX_ACTIVE_UPDATES_MIN = 1
_MAX_ACTIVE_UPDATES_MAX = 16


@dataclass(frozen=True)
class _RuntimeConfig:
    """Validated startup configuration for polling or webhook mode."""

    token: str
    mode: str
    max_active_updates: int = 16
    webhook_url: str | None = None
    webhook_listen: str = "127.0.0.1"
    webhook_port: int = 8443
    webhook_path: str = ""
    webhook_secret: str | None = None


def _has_forbidden_config_chars(value: str) -> bool:
    return any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch == "\\" for ch in value)


def _validate_webhook_path(raw_path: str, token: str) -> str:
    """Validate raw webhook path before stripping edge slashes.

    PTB interpolates url_path directly into a Tornado route regex, so regex
    metacharacters, traversal segments, repeated slashes, trailing newlines
    and bot tokens must be rejected before stripping.
    """
    if _WEBHOOK_PATH_RE.fullmatch(raw_path) is None:
        raise SystemExit(
            "Invalid webhook path: use only ASCII letters, digits, '_' and '-' "
            "segments separated by single '/' (no '..', '.', '//' or regex characters)."
        )
    normalized = raw_path.strip("/")
    if normalized and normalized == token.strip("/"):
        raise SystemExit(
            "Webhook path must not match TELEGRAM_BOT_TOKEN. Use a dedicated "
            "non-secret path and authenticate with FIXUPXER_WEBHOOK_SECRET."
        )
    return normalized


_WEBHOOK_LISTEN_HOST_RE = re.compile(
    r"(?:localhost|(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+"
    r"[A-Za-z](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)\Z"
)


def _validate_webhook_listen(raw_listen: str) -> str:
    """Validate FIXUPXER_WEBHOOK_LISTEN as an IPv4/IPv6 address or bare hostname (no port)."""
    if _has_forbidden_config_chars(raw_listen):
        raise SystemExit("Invalid FIXUPXER_WEBHOOK_LISTEN bind address.")
    try:
        ipaddress.ip_address(raw_listen)
        return raw_listen
    except ValueError:
        pass
    if len(raw_listen) <= 253 and _WEBHOOK_LISTEN_HOST_RE.fullmatch(raw_listen):
        return raw_listen
    raise SystemExit(
        "Invalid FIXUPXER_WEBHOOK_LISTEN bind address: expected an IP address "
        "(e.g. 127.0.0.1, 0.0.0.0, ::1) or bare hostname without a port."
    )


def _resolve_runtime_config(env: dict[str, str] | os._Environ[str] | None = None) -> _RuntimeConfig:
    """Validate mode and webhook settings before database or app startup."""
    source = os.environ if env is None else env
    token = source.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit(
            "TELEGRAM_BOT_TOKEN environment variable is required. "
            "Set it in your shell or in a .env file (see README)."
        )

    raw_max_active = source.get("FIXUPXER_MAX_ACTIVE_UPDATES")
    if raw_max_active is None or raw_max_active == "":
        max_active_updates = _MAX_ACTIVE_UPDATES_MAX
    else:
        if _has_forbidden_config_chars(raw_max_active):
            raise SystemExit(
                f"FIXUPXER_MAX_ACTIVE_UPDATES must be an integer between "
                f"{_MAX_ACTIVE_UPDATES_MIN} and {_MAX_ACTIVE_UPDATES_MAX}."
            )
        try:
            max_active_updates = int(raw_max_active)
        except ValueError as exc:
            raise SystemExit(
                f"FIXUPXER_MAX_ACTIVE_UPDATES must be an integer between "
                f"{_MAX_ACTIVE_UPDATES_MIN} and {_MAX_ACTIVE_UPDATES_MAX}."
            ) from exc
        if not (_MAX_ACTIVE_UPDATES_MIN <= max_active_updates <= _MAX_ACTIVE_UPDATES_MAX):
            raise SystemExit(
                f"FIXUPXER_MAX_ACTIVE_UPDATES must be between "
                f"{_MAX_ACTIVE_UPDATES_MIN} and {_MAX_ACTIVE_UPDATES_MAX}."
            )

    raw_mode = source.get("FIXUPXER_MODE", "")
    mode = (raw_mode.strip() or "polling").lower()
    if mode == "polling":
        return _RuntimeConfig(
            token=token,
            mode="polling",
            max_active_updates=max_active_updates,
        )
    if mode != "webhook":
        raise SystemExit(
            f"Unsupported FIXUPXER_MODE {raw_mode!r}; expected 'polling' or 'webhook'."
        )

    webhook_url = source.get("FIXUPXER_WEBHOOK_URL", "")
    if not webhook_url:
        raise SystemExit(
            "FIXUPXER_MODE=webhook requires FIXUPXER_WEBHOOK_URL "
            "(e.g. https://example.com/telegram)."
        )
    if _has_forbidden_config_chars(webhook_url):
        raise SystemExit(
            "FIXUPXER_WEBHOOK_URL contains forbidden whitespace, backslash or control characters."
        )
    try:
        parsed = urllib.parse.urlsplit(webhook_url)
    except ValueError as exc:
        raise SystemExit("FIXUPXER_WEBHOOK_URL is malformed.") from exc
    if parsed.scheme.lower() != "https":
        raise SystemExit("FIXUPXER_WEBHOOK_URL must use the https:// scheme.")
    if not parsed.hostname:
        raise SystemExit("FIXUPXER_WEBHOOK_URL must include a valid hostname.")
    if parsed.username is not None or parsed.password is not None:
        raise SystemExit("FIXUPXER_WEBHOOK_URL must not include credentials.")
    try:
        public_port = parsed.port
    except ValueError as exc:
        raise SystemExit("FIXUPXER_WEBHOOK_URL has an invalid port.") from exc
    if public_port not in _TELEGRAM_WEBHOOK_PORTS:
        raise SystemExit(
            "FIXUPXER_WEBHOOK_URL port must be omitted or one of Telegram's "
            "supported ports (80, 88, 443, 8443)."
        )
    if parsed.query or parsed.fragment:
        raise SystemExit("FIXUPXER_WEBHOOK_URL must not contain a query string or fragment.")
    decoded_public_path = urllib.parse.unquote(parsed.path)
    if token in parsed.path or token in decoded_public_path:
        raise SystemExit(
            "FIXUPXER_WEBHOOK_URL must not contain TELEGRAM_BOT_TOKEN in its path. "
            "Use a dedicated path and rotate the bot token via @BotFather if it was exposed."
        )
    derived_path = _validate_webhook_path(parsed.path, token)

    secret = source.get("FIXUPXER_WEBHOOK_SECRET", "")
    if not secret:
        raise SystemExit(
            "FIXUPXER_MODE=webhook requires FIXUPXER_WEBHOOK_SECRET "
            "(1-256 characters from [A-Za-z0-9_-]). Migration: set a random "
            "secret token, configure a non-secret webhook path, and rotate "
            "TELEGRAM_BOT_TOKEN via @BotFather if it was previously used as a URL path."
        )
    if _WEBHOOK_SECRET_RE.fullmatch(secret) is None:
        raise SystemExit(
            "Invalid FIXUPXER_WEBHOOK_SECRET: must be 1-256 characters using "
            "only ASCII letters, digits, '_' and '-'."
        )

    raw_listen = source.get("FIXUPXER_WEBHOOK_LISTEN")
    if raw_listen is None or raw_listen == "":
        listen = "127.0.0.1"
    else:
        listen = _validate_webhook_listen(raw_listen)

    raw_port = source.get("FIXUPXER_WEBHOOK_PORT")
    if raw_port is None or raw_port == "":
        port = 8443
    else:
        if _has_forbidden_config_chars(raw_port):
            raise SystemExit(
                "FIXUPXER_WEBHOOK_PORT must be an integer between 1 and 65535."
            )
        try:
            port = int(raw_port)
        except ValueError as exc:
            raise SystemExit(
                "FIXUPXER_WEBHOOK_PORT must be an integer between 1 and 65535."
            ) from exc
        if not (1 <= port <= 65535):
            raise SystemExit("FIXUPXER_WEBHOOK_PORT must be between 1 and 65535.")

    explicit_path = source.get("FIXUPXER_WEBHOOK_PATH")
    if explicit_path is not None and explicit_path != "":
        url_path = _validate_webhook_path(explicit_path, token)
    else:
        url_path = derived_path

    return _RuntimeConfig(
        token=token,
        mode="webhook",
        max_active_updates=max_active_updates,
        webhook_url=webhook_url,
        webhook_listen=listen,
        webhook_port=port,
        webhook_path=url_path,
        webhook_secret=secret,
    )


def main() -> None:
    """Start the bot."""
    config = _resolve_runtime_config()

    init_db()

    application = (
        Application.builder()
        .token(config.token)
        .concurrent_updates(
            _PerChatFairUpdateProcessor(max_active_updates=config.max_active_updates)
        )
        .connection_pool_size(32)
        .get_updates_connection_pool_size(4)
        .post_shutdown(_post_shutdown)
        .build()
    )

    application.add_error_handler(_on_error)
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("delete", delete_command))
    application.add_handler(CommandHandler("stats", stats_command))
    application.add_handler(CommandHandler("setproxy", setproxy_command))
    application.add_handler(CallbackQueryHandler(
        retry_callback, pattern=r"^fxr:[A-Za-z0-9_-]{1,64}$",
    ))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, process_message))

    # Periodic proxy probe (IG + TikTok) closes circuit breakers without
    # waiting for real traffic. Disabled when both verify flags are off.
    if (IG_VERIFY_EMBED or TIKTOK_VERIFY_EMBED) and IG_PROBE_INTERVAL_SECONDS > 0:
        if application.job_queue is not None:
            application.job_queue.run_repeating(
                _background_probe,
                interval=IG_PROBE_INTERVAL_SECONDS,
                first=10.0,
                name="proxy_background_probe",
            )
        else:
            logger.warning(
                "job_queue is unavailable; periodic background proxy probes are disabled"
            )

    if config.mode == "webhook":
        logger.info(
            "Starting in webhook mode on %s:%s",
            config.webhook_listen,
            config.webhook_port,
        )
        application.run_webhook(
            listen=config.webhook_listen,
            port=config.webhook_port,
            url_path=config.webhook_path,
            webhook_url=config.webhook_url,
            secret_token=config.webhook_secret,
        )
    else:
        application.run_polling()

if __name__ == "__main__":
    main()
