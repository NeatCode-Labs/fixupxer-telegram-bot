#!/usr/bin/env python3
import asyncio
import collections
import collections.abc
import contextlib
import json
import logging
import os
import re
import secrets
import sqlite3
import sys
import time
import urllib.parse
import weakref
from dataclasses import dataclass, replace
from html import escape as html_escape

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
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import cleaners as cleaner_engine
from bot_runtime import health as _health
from bot_runtime import network as _network
from bot_runtime import storage as _storage
from bot_runtime.config import (
    _ALLOWED_TIKTOK_PREFIXES,
    _IG_ORIGIN_HOSTS,
    _TIKTOK_LEGACY_PROXIES,
    _TIKTOK_ORIGIN_HOSTS,
    _TIKTOK_PROXY_DOMAINS,
    _parse_canary_paths,
    _parse_int_csv,
    _parse_proxy_order,
    _parse_str_csv,
    _resolve_runtime_config,
)
from bot_runtime.fairness import _PerChatFairUpdateProcessor
from bot_runtime.formatting import (
    DIVIDER as DIVIDER,
)
from bot_runtime.formatting import (
    URL_PATTERN,
    _build_message,
    _fits_telegram_message,
    _trim_url_trail,
    escape_markdown,
)
from bot_runtime.health import (
    EMBED_RANK_IMAGE_DEGRADED,
    EMBED_RANK_ORIGIN_REDIRECT,
    EMBED_RANK_UNKNOWN,
    ProbeKind,
    ProbeResult,
)
from bot_runtime.network import (
    _has_degraded_video_marker as _has_degraded_video_marker,
)
from bot_runtime.network import (
    _has_og_media as _has_og_media,
)
from bot_runtime.network import (
    _is_allowed_proxy_host,
    _is_valid_html_destination,
    _is_video_expected_path,
    _url_hostname,
    _validate_probe_url,
)
from bot_runtime.network import (
    _is_public_ip as _is_public_ip,
)
from bot_runtime.network import (
    _is_valid_media_destination as _is_valid_media_destination,
)
from bot_runtime.network import (
    _og_video_url as _og_video_url,
)
from bot_runtime.storage import _DELETE_TOKEN_TTL_SECONDS
from cleaners.catalog import (
    INSTAGRAM_DEFAULT_PROXIES,
    INSTAGRAM_HISTORICAL_HOSTS,
)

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

if _httpcore is not None:
    _SafeAsyncNetworkBackend = _network._SafeAsyncNetworkBackend
if _httpx is not None and _httpcore is not None:
    _SafeAsyncHTTPTransport = _network._SafeAsyncHTTPTransport

_NEGATIVE_CACHE_TTL_SECONDS: float = 60.0


def _monotonic() -> float:
    """Monotonic clock hook so tests can advance bot timers without freezing asyncio."""
    return time.monotonic()


class _FallbackTTLDict(_storage.FallbackTTLDict):
    """Bounded in-memory TTL dict using fixupxer_bot._monotonic for test control."""

    def __init__(self, maxsize: int, ttl: float) -> None:
        super().__init__(maxsize=maxsize, ttl=ttl, clock=lambda: _monotonic())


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
_DEFAULT_IG_PROXIES = INSTAGRAM_DEFAULT_PROXIES
_HISTORICAL_IG_HOSTS = INSTAGRAM_HISTORICAL_HOSTS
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
# Per-candidate cap inside multi-proxy selection so one slow host cannot exhaust the budget.
_IG_CANDIDATE_PROBE_TIMEOUT: float = 3.5
_CONVERSION_PROBE_BUDGET: float = 8.0
_RETRY_PROBE_BUDGET: float = 5.0
_RETRY_PROBE_MAX_CONCURRENCY: int = 4
_IG_USER_AGENT: str = "TelegramBot (like TwitterBot)"
_IG_MAX_BYTES: int = 65536
_IG_BG_PROBE_PATH: str = _parse_canary_paths(
    os.environ.get("FIXUPXER_IG_BG_PROBE_PATH"), ("/p/DXKIQo0CPjX/",),
)[0]
_IG_BG_PHOTO_PATHS: tuple[str, ...] = _parse_canary_paths(
    os.environ.get("FIXUPXER_IG_BG_PHOTO_PATHS"), (_IG_BG_PROBE_PATH,),
)
_IG_BG_VIDEO_PATHS: tuple[str, ...] = _parse_canary_paths(
    os.environ.get("FIXUPXER_IG_BG_VIDEO_PATHS"),
    ("/reel/DdZXEJWILU-/", "/reel/DbDJSfYqFSP/"),
)
_IG_CIRCUIT_OPEN_SECONDS: int = 300
_IG_CIRCUIT_FAIL_THRESHOLD: int = 5
_IG_CIRCUIT_FAIL_WINDOW: int = 60
_IG_BG_CIRCUIT_FAIL_THRESHOLD: int = 3
_BG_CANARY_STALE_THRESHOLD: int = 3

# Supported platforms enumeration
PLATFORM_X = "x"
PLATFORM_INSTAGRAM = "instagram"
PLATFORM_FACEBOOK = "facebook"
PLATFORM_TIKTOK = "tiktok"
PLATFORM_OTHER = "other"

# ---- TikTok proxy configuration (mirrors app v1.7.0 Constants.kt) --------
TIKTOK_PROXY_ORDER: list[str] = _parse_proxy_order(
    os.environ.get("FIXUPXER_TIKTOK_PROXY_ORDER"), _TIKTOK_PROXY_DOMAINS,
    platform="tiktok",
    reserved=tuple(IG_PROXY_ORDER) + _DEFAULT_IG_PROXIES + _HISTORICAL_IG_HOSTS,
)
TIKTOK_VERIFY_EMBED: bool = os.environ.get(
    "FIXUPXER_TIKTOK_VERIFY_EMBED",
    os.environ.get("FIXUPXER_IG_VERIFY_EMBED", "1"),
) == "1"
if TIKTOK_VERIFY_EMBED and (_httpx is None or _httpcore is None or _cachetools is None):
    TIKTOK_VERIFY_EMBED = False
_TT_BG_PROBE_PATH: str = _parse_canary_paths(
    os.environ.get("FIXUPXER_TIKTOK_BG_PROBE_PATH"),
    ("/@cwknix/video/7529264180000509202",),
)[0]
_TT_BG_PROBE_PATHS: tuple[str, ...] = _parse_canary_paths(
    os.environ.get("FIXUPXER_TIKTOK_BG_PROBE_PATHS"),
    (_TT_BG_PROBE_PATH, "/@tiktok/video/7106594312292453675"),
)
_IG_BG_CANARY_STATE: dict[str, int] = {
    "cycle": 0,
    "video_idx": 0,
    "video_inconclusive": 0,
    "photo_idx": 0,
    "photo_inconclusive": 0,
}
_TT_BG_CANARY_STATE: dict[str, int] = {
    "idx": 0,
    "inconclusive": 0,
}

# ------------------------ DATABASE LAYER -----------------------------


def _db_path() -> str:
    override = os.environ.get("FIXUPXER_DB_PATH")
    if override:
        return override
    return os.path.join(os.path.dirname(__file__), "bot_stats.db")


def _db_connect():
    """Open a fresh SQLite connection with busy timeout and foreign keys."""
    conn = sqlite3.connect(_db_path(), timeout=15.0)
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    """Create / migrate the SQLite schema (no-op if FIXUPXER_DISABLE_STATS)."""
    if STATS_DISABLED:
        logger.info("FIXUPXER_DISABLE_STATS=1 — skipping database initialization")
        return
    _storage.init_db_at(_db_path(), _db_connect)


def _track_user_sync(user_id, username, first_name, last_name) -> None:
    _storage.track_user_sync(_db_connect, user_id, username, first_name, last_name)


def _track_chat_sync(chat_id, chat_title, chat_type) -> None:
    _storage.track_chat_sync(_db_connect, chat_id, chat_title, chat_type)


def _track_conversion_sync(user_id, chat_id, original_url, converted_url) -> None:
    _storage.track_conversion_sync(_db_connect, user_id, chat_id, original_url, converted_url)


def _delete_token_save_sync(bot_msg_id, chat_id, user_id) -> None:
    _storage.delete_token_save_sync(_db_connect, bot_msg_id, chat_id, user_id)


def _delete_token_lookup_sync(chat_id, bot_msg_id) -> int | None:
    return _storage.delete_token_lookup_sync(_db_connect, chat_id, bot_msg_id)


def _delete_token_remove_sync(chat_id, bot_msg_id) -> None:
    _storage.delete_token_remove_sync(_db_connect, chat_id, bot_msg_id)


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
        return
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

_ig_proxy_override: str | None = None
_probe_http_client: "object | None" = None


def _log_evt(evt: str, **fields) -> None:
    """Operational events deliberately omit link paths, URLs and user data."""
    allowed = {
        "proxy", "tried", "override", "served_by_proxy", "error_type",
        "kind", "reason", "pool",
    }
    safe = {key: value for key, value in fields.items() if key in allowed}
    logger.info("%s", json.dumps({"evt": evt, **safe}, default=str))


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


async def _media_is_video(
    client,
    media_url: str,
    *,
    platform_name: str | None = None,
    proxy: str | None = None,
) -> bool:
    """GET the declared video URL and verify it serves ``video/*`` from a trusted host."""
    try:
        async with _probe_stream(
            client, media_url, headers={"Range": "bytes=0-1023"},
        ) as response:
            if response.status_code not in (200, 206):
                return False
            ct = response.headers.get("content-type", "").lower()
            if not ct.startswith("video/"):
                return False
            if platform_name is not None and proxy is not None:
                return _is_valid_media_destination(platform_name, proxy, str(response.url))
            return True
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


class _ProxyHealthChecker(_health.ProxyHealthChecker):
    """Per-platform health checker bound to fixupxer_bot runtime hooks."""

    def __init__(self, name: str, ttl_seconds: int) -> None:
        super().__init__(name, ttl_seconds, runtime=sys.modules[__name__])


_IG_HEALTH = _ProxyHealthChecker("ig", IG_HEALTH_TTL_SECONDS)
_TT_HEALTH = _ProxyHealthChecker("tiktok", IG_HEALTH_TTL_SECONDS)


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


_DEFAULT_IG_PROBE = _ig_probe
_DEFAULT_TT_PROBE = _tt_probe
_IMG_INDEX_VALUE_RE = re.compile(r"^[0-9]{1,4}$")
_retry_probe_semaphores: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = (
    weakref.WeakKeyDictionary()
)


def _get_retry_probe_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _retry_probe_semaphores.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(_RETRY_PROBE_MAX_CONCURRENCY)
        _retry_probe_semaphores[loop] = sem
    return sem


def _extract_probe_target(parsed: urllib.parse.ParseResult, platform_name: str) -> str:
    """Build probe path, preserving positive integer img_index for Instagram carousels."""
    path = parsed.path or "/"
    if platform_name == "ig" and parsed.query:
        for pair in parsed.query.split("&"):
            if "=" not in pair:
                continue
            key, val = pair.split("=", 1)
            if (
                key == "img_index"
                and _IMG_INDEX_VALUE_RE.fullmatch(val)
                and int(val) >= 1
            ):
                return f"{path}?img_index={val}"
    return path


def _coerce_probe_result(
    raw: ProbeResult | tuple[bool, str | None, str | None],
    platform_name: str,
    proxy: str,
    host: str,
    path: str,
) -> ProbeResult:
    """Convert a legacy 3-tuple probe return (e.g. from unit test mocks) into ProbeResult."""
    if isinstance(raw, ProbeResult):
        return raw
    passed, og_url, final_url = raw
    if not passed:
        return ProbeResult(ProbeKind.HARD_FAIL, "legacy_false", None, final_url)
    if final_url and not _is_valid_html_destination(platform_name, proxy, host, path, final_url):
        return ProbeResult(ProbeKind.HARD_FAIL, "rejected_dest", None, final_url)
    served_by_proxy = True
    if final_url:
        served_by_proxy = _is_allowed_proxy_host(platform_name, proxy, _url_hostname(final_url))
    if not served_by_proxy:
        return ProbeResult(
            kind=ProbeKind.ORIGIN_REDIRECT,
            reason="origin_redirect",
            media_url=og_url,
            final_url=final_url,
            served_by_proxy=False,
        )
    kind = (
        ProbeKind.VERIFIED_VIDEO
        if _is_video_expected_path(platform_name, path)
        else ProbeKind.IMAGE_ONLY
    )
    return ProbeResult(
        kind=kind,
        reason="legacy_true",
        media_url=og_url,
        final_url=final_url,
        served_by_proxy=True,
    )


async def _probe_candidate(
    platform_name: str,
    proxy: str,
    probe_path: str,
    host: str,
    *,
    timeout: float,
) -> ProbeResult:
    """Run one candidate probe, honoring monkeypatched _ig_probe/_tt_probe in tests."""
    if platform_name == "ig":
        if _ig_probe is not _DEFAULT_IG_PROBE:
            raw = await asyncio.wait_for(_ig_probe(proxy, probe_path), timeout=timeout)
            return _coerce_probe_result(raw, "ig", proxy, host, probe_path)
        return await _IG_HEALTH.probe_detailed(proxy, probe_path, host=host, timeout=timeout)
    if _tt_probe is not _DEFAULT_TT_PROBE:
        raw = await asyncio.wait_for(_tt_probe(proxy, probe_path, host=host), timeout=timeout)
        return _coerce_probe_result(raw, "tiktok", proxy, host, probe_path)
    return await _TT_HEALTH.probe_detailed(proxy, probe_path, host=host, timeout=timeout)


async def _select_best_proxy_candidate(
    platform_name: str,
    candidates: list[tuple[str, str]],
    probe_path: str,
    *,
    budget: float,
    min_rank: int = EMBED_RANK_IMAGE_DEGRADED,
) -> tuple[
    tuple[str, str, ProbeResult] | None,
    tuple[str, ProbeResult] | None,
    str | None,
]:
    """Select the highest-quality working proxy within a bounded total time budget.

    Returns ``(chosen, fallback_origin, last_error)`` where:
    - ``chosen`` is ``(proxy, host, ProbeResult)`` with ``embed_rank >= min_rank``
      (never ``invalid_video`` or ``origin_redirect``), preferring ``verified_video``
      on video-expected paths and degraded-marker pages;
    - ``fallback_origin`` is ``(proxy, ProbeResult)`` when at least one candidate
      returned ``origin_redirect`` or ``invalid_video`` (signals clean-original fallback);
    - ``last_error`` is the last exception type name encountered, if any.
    """
    video_expected = _is_video_expected_path(platform_name, probe_path)
    deadline = _monotonic() + budget
    candidate_sla = min(_IG_CANDIDATE_PROBE_TIMEOUT, _IG_PROBE_TOTAL_TIMEOUT)
    best_degraded: tuple[str, str, ProbeResult] | None = None
    fallback_origin: tuple[str, ProbeResult] | None = None
    last_error: str | None = None

    for proxy, host in candidates:
        remaining = deadline - _monotonic()
        if remaining <= 0.0:
            break
        try:
            coro = _probe_candidate(
                platform_name, proxy, probe_path, host, timeout=candidate_sla,
            )
            if remaining < candidate_sla:
                # Outer budget stop cancels _probe_core without penalizing the proxy's circuit.
                res = await asyncio.wait_for(coro, timeout=remaining)
            else:
                res = await coro
        except asyncio.TimeoutError:
            last_error = "TimeoutError"
            if deadline - _monotonic() <= 0.0:
                break
            continue
        except Exception as e:  # noqa: BLE001
            last_error = type(e).__name__
            logger.warning("%s proxy %s probe failed (%s)", platform_name.upper(), proxy, last_error)
            continue

        if res.kind == ProbeKind.VERIFIED_VIDEO and res.served_by_proxy:
            if res.embed_rank >= min_rank:
                return (proxy, host, res), fallback_origin, last_error
            continue

        if res.kind == ProbeKind.IMAGE_ONLY and res.served_by_proxy:
            if res.embed_rank < min_rank:
                continue
            if not video_expected and not res.degraded_marker:
                return (proxy, host, res), fallback_origin, last_error
            if best_degraded is None or res.embed_rank > best_degraded[2].embed_rank:
                best_degraded = (proxy, host, res)
            continue

        if (
            res.kind in (ProbeKind.ORIGIN_REDIRECT, ProbeKind.INVALID_VIDEO)
            and fallback_origin is None
        ):
            fallback_origin = (proxy, res)

    return best_degraded, fallback_origin, last_error


def _instagram_url_with_proxy(
    clean_url: str, proxy: str, *, apply_cache_bust: bool = True,
) -> str:
    """Rewrite an IG URL's netloc to the chosen proxy via urlunparse."""
    parsed = urllib.parse.urlparse(clean_url)
    netloc = proxy[4:] if proxy.startswith("www.") else proxy
    query = parsed.query
    if apply_cache_bust and IG_CACHE_BUST:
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
    """Return (fixed_url, clean_url) for X / Twitter / fixupx / fxtwitter / vxtwitter links."""
    parsed = urllib.parse.urlparse(url)
    domain = (parsed.hostname or "").lower()

    clean_original = _clean_query(url)

    if any(
        host == domain or domain.endswith("." + host)
        for host in ("fixupx.com", "fxtwitter.com", "vxtwitter.com")
    ):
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

    return clean_original, clean_original


async def _convert_instagram_async(url: str) -> tuple[str | None, str]:
    """Convert an Instagram URL using the healthiest available proxy."""
    clean_original = _clean_query(url)
    parsed = urllib.parse.urlparse(clean_original)
    domain = (parsed.hostname or "").lower()

    def _strip_ig_subdomain(host: str) -> str:
        return host[4:] if host.startswith("www.") else host

    bare_host = _strip_ig_subdomain(domain)

    matched_proxy = next(
        (p for p in IG_PROXY_ORDER if bare_host == p or bare_host.endswith("." + p)),
        None,
    )
    if matched_proxy is not None:
        canonical_no_bust = _instagram_url_with_proxy(
            clean_original, matched_proxy, apply_cache_bust=False,
        )
        if canonical_no_bust == url:
            return canonical_no_bust, None
        canonical = _instagram_url_with_proxy(clean_original, matched_proxy)
        return canonical, None

    if any(bare_host == p or bare_host.endswith("." + p) for p in _runtime_historical_ig_hosts()):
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

    probe_target = _extract_probe_target(parsed, "ig")
    override = _ig_proxy_override

    if override is not None:
        candidates: list[str] = [override]
    else:
        candidates = [p for p in IG_PROXY_ORDER if not _IG_HEALTH.circuit_should_skip(p)]

    if not IG_VERIFY_EMBED:
        proxy = candidates[0] if candidates else IG_PROXY_ORDER[0]
        fixed = _instagram_url_with_proxy(clean_original, proxy)
        return fixed, (None if fixed == clean_original else clean_original)

    if not candidates:
        _log_evt(
            "ig_all_fail",
            tried=[],
            override=override,
            url=clean_original,
            last_error="circuit_open",
        )
        return None, clean_original

    chosen, fallback_origin, last_error = await _select_best_proxy_candidate(
        "ig",
        [(p, _retry_target_key(PLATFORM_INSTAGRAM, p)) for p in candidates],
        probe_target,
        budget=_CONVERSION_PROBE_BUDGET,
        min_rank=EMBED_RANK_IMAGE_DEGRADED,
    )
    if chosen is not None:
        proxy, _host, res = chosen
        fixed = _instagram_url_with_proxy(clean_original, proxy)
        _remember_selected_embed_rank(PLATFORM_INSTAGRAM, fixed, res.embed_rank)
        _log_evt(
            "ig_convert",
            proxy=proxy,
            kind=res.kind,
            reason=res.reason,
            served_by_proxy=True,
        )
        return fixed, clean_original

    if fallback_origin is not None:
        proxy, res = fallback_origin
        _remember_selected_embed_rank(
            PLATFORM_INSTAGRAM, clean_original, EMBED_RANK_ORIGIN_REDIRECT,
        )
        _log_evt(
            "ig_convert",
            proxy=proxy,
            kind=res.kind,
            reason=res.reason,
            served_by_proxy=False,
        )
        return clean_original, None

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
    """Return (fixed_url, clean_url) for TikTok links (app v1.7.0 parity)."""
    cleaned_url = _clean_query(url)
    parsed = urllib.parse.urlparse(cleaned_url)
    domain = (parsed.hostname or "").lower()
    path = parsed.path or "/"

    active_proxies = tuple(TIKTOK_PROXY_ORDER)
    if any(domain == p or domain.endswith("." + p) for p in active_proxies):
        return cleaned_url, None

    removed_proxies = tuple(p for p in _TIKTOK_PROXY_DOMAINS if p not in TIKTOK_PROXY_ORDER)
    source = next(
        (h for h in ("tiktok.com",) + _TIKTOK_LEGACY_PROXIES + removed_proxies
         if domain == h or domain.endswith("." + h)),
        None,
    )
    if source is None:
        return cleaned_url, cleaned_url

    prefix = domain[: -len(source)]
    if prefix not in _ALLOWED_TIKTOK_PREFIXES:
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

    chosen, fallback_origin, last_error = await _select_best_proxy_candidate(
        "tiktok",
        [(p, prefix + p) for p in candidates],
        path,
        budget=_CONVERSION_PROBE_BUDGET,
        min_rank=EMBED_RANK_IMAGE_DEGRADED,
    )
    if chosen is not None:
        proxy, host, res = chosen
        fixed = _swap_host(host)
        _remember_selected_embed_rank(PLATFORM_TIKTOK, fixed, res.embed_rank)
        _log_evt(
            "tiktok_convert",
            proxy=proxy,
            kind=res.kind,
            reason=res.reason,
            served_by_proxy=True,
        )
        return fixed, cleaned_url

    if fallback_origin is not None:
        proxy, res = fallback_origin
        _remember_selected_embed_rank(
            PLATFORM_TIKTOK, cleaned_url, EMBED_RANK_ORIGIN_REDIRECT,
        )
        _log_evt(
            "tiktok_convert",
            proxy=proxy,
            kind=res.kind,
            reason=res.reason,
            served_by_proxy=False,
        )
        return cleaned_url, None

    _log_evt(
        "tiktok_all_fail",
        tried=candidates,
        url=cleaned_url,
        last_error=last_error,
    )
    return None, cleaned_url


# ------------------------ RETRY CONTROLS -----------------------------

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
    embed_rank: int = EMBED_RANK_UNKNOWN
    last_click_at: float = 0.0
    in_flight: bool = False


_retry_states: "collections.OrderedDict[str, _RetryState]" = collections.OrderedDict()
_selected_embed_ranks: "collections.OrderedDict[tuple[str, str], tuple[int, float]]" = (
    collections.OrderedDict()
)
_SELECTED_RANK_TTL_SECONDS = 30.0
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


def _bare_proxy_for_target(platform: str, target: str) -> str:
    """Resolve the configured proxy key (used by circuit breakers) for a retry target host."""
    norm = _retry_target_key(platform, target)
    if platform == PLATFORM_INSTAGRAM:
        for proxy in IG_PROXY_ORDER:
            if _retry_target_key(platform, proxy) == norm:
                return proxy
        return norm
    if platform == PLATFORM_TIKTOK:
        for proxy in tuple(TIKTOK_PROXY_ORDER) + _TIKTOK_PROXY_DOMAINS:
            p = proxy.lower().rstrip(".")
            if norm == p or norm.endswith("." + p):
                return p
    return norm


def _remember_selected_embed_rank(platform: str, fixed_url: str, rank: int) -> None:
    key = (platform, fixed_url)
    _selected_embed_ranks[key] = (rank, _monotonic())
    _selected_embed_ranks.move_to_end(key)
    while len(_selected_embed_ranks) > 256:
        _selected_embed_ranks.popitem(last=False)


def _initial_embed_rank_for_url(platform: str, fixed_url: str) -> int:
    """Look up the authoritative cached probe rank (falling back to recent selection)."""
    parsed = urllib.parse.urlparse(fixed_url)
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        return EMBED_RANK_UNKNOWN
    if platform == PLATFORM_INSTAGRAM:
        if host in _IG_ORIGIN_HOSTS:
            return EMBED_RANK_ORIGIN_REDIRECT
        probe_target = _extract_probe_target(parsed, "ig")
        for lookup_host in (host, f"www.{host}"):
            cached = _IG_HEALTH._cache_get_result((lookup_host, probe_target))
            if cached is not None:
                return cached.embed_rank
    elif platform == PLATFORM_TIKTOK:
        if host in _TIKTOK_ORIGIN_HOSTS:
            return EMBED_RANK_ORIGIN_REDIRECT
        cached = _TT_HEALTH._cache_get_result((host, parsed.path or "/"))
        if cached is not None:
            return cached.embed_rank

    recorded = _selected_embed_ranks.get((platform, fixed_url))
    if recorded is not None:
        rank, ts = recorded
        if _monotonic() - ts <= _SELECTED_RANK_TTL_SECONDS:
            return rank
        _selected_embed_ranks.pop((platform, fixed_url), None)
    return EMBED_RANK_UNKNOWN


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
        embed_rank=_initial_embed_rank_for_url(platform, fixed_url),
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

def _runtime_historical_ig_hosts() -> tuple[str, ...]:
    """Catalog historical IG hosts plus any built-in defaults disabled via config."""
    return tuple(dict.fromkeys((
        *_HISTORICAL_IG_HOSTS,
        *(p for p in _DEFAULT_IG_PROXIES if p not in IG_PROXY_ORDER),
    )))


_X_HOSTS = ("x.com", "twitter.com", "fixupx.com", "fxtwitter.com", "vxtwitter.com")
_INSTAGRAM_HOSTS = ("instagram.com",) + tuple(IG_PROXY_ORDER) + _runtime_historical_ig_hosts()
_FACEBOOK_HOSTS = ("facebook.com", "fb.com", "fb.watch")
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
    """Detect platform and return (platform, fixed_url, clean_url)."""
    try:
        parsed = urllib.parse.urlparse(url)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or re.search(r"[\x00-\x20\x7f\\]", url)
            or re.search(r"%(?![0-9a-fA-F]{2})", url)
        ):
            return None, None, None
        port = parsed.port
    except ValueError:
        return None, None, None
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

    cleaned = _clean_query(url)
    if cleaned == url:
        return None, None, None
    return PLATFORM_OTHER, cleaned, None


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send a message when the command /start is issued."""
    if update.message is None:
        return
    await update.message.reply_text(
        "🤖 <b>FixupXer</b> cleans tracking links and converts supported social links for Telegram previews.\n\n"
        "🔄 X/Twitter → fixupx.com or fxtwitter.com\n"
        "📸 Instagram and 🎵 TikTok → a configured embed proxy\n"
        "📘 Facebook and other supported sites → tracking cleanup\n\n"
        "Functional parameters stay intact. Preview availability depends on Telegram and the selected proxy.\n"
        "When a repost has alternatives, use <b>Try another proxy</b> to edit that same repost.\n\n"
        "Add me to a group and send a link. The original poster or a group admin can remove my repost with /delete.",
        parse_mode="HTML",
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
        parse_mode="HTML",
    )


def _stats_query_sync() -> dict:
    return _storage.stats_query_sync(_db_connect)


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
    """job_queue callback: delete a message after the scheduled delay."""
    chat_id, message_id = context.job.data
    try:
        await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception as e:  # noqa: BLE001 - best-effort cleanup
        logger.warning("Delayed delete failed (%s)", type(e).__name__)


async def delete_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /delete: original poster or chat admin can remove the bot's reply."""
    if (
        update.message is None
        or update.message.from_user is None
        or not update.message.reply_to_message
    ):
        return
    replied = update.message.reply_to_message
    if replied.from_user is None or replied.from_user.id != context.bot.id:
        return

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
    """Admin-only Instagram proxy override."""
    global _ig_proxy_override
    if update.message is None or update.message.from_user is None:
        return
    user_id = update.message.from_user.id
    if user_id not in BOT_ADMINS:
        return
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
            ok, deg, fail = hc.event_counts_detailed_1h(proxy)
            state = c["state"]
            if state == "open":
                remaining = max(
                    0,
                    _IG_CIRCUIT_OPEN_SECONDS - int(_monotonic() - c["opened_ts"]),
                )
                state = f"open({remaining}s)"
            return f"{proxy:<16}{state:<12}{ok}/{deg}/{fail}"

        rows = ["Instagram       State       Last 1h ok/deg/fail"]
        rows.extend(_status_row(_IG_HEALTH, p) for p in IG_PROXY_ORDER)
        rows.append(f"Override: {_ig_proxy_override or 'auto'}")
        rows.append("")
        rows.append("TikTok          State       Last 1h ok/deg/fail")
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


async def _run_canary_cycle(
    health: _ProxyHealthChecker,
    proxies: list[str],
    pool: tuple[str, ...],
    state: dict[str, int],
    *,
    platform: str,
    idx_key: str,
    inconclusive_key: str,
    pool_label: str,
    video_canary: bool,
) -> None:
    """Probe all proxies against the active canary and apply circuit health atomically."""
    if not proxies or not pool:
        return
    idx = state[idx_key] % len(pool)
    canary_path = pool[idx]
    results: dict[str, tuple[ProbeResult, bool, float]] = {}
    try:
        for proxy in proxies:
            probe_host = _retry_target_key(platform, proxy)
            try:
                results[proxy] = await health.probe_canary(proxy, canary_path, host=probe_host)
            except Exception as e:  # noqa: BLE001
                logger.warning("Background probe of %s failed (%s)", proxy, type(e).__name__)
                results[proxy] = (
                    ProbeResult(ProbeKind.HARD_FAIL, type(e).__name__),
                    False,
                    _monotonic(),
                )

        if results and all(res.kind == ProbeKind.SKIPPED for res, _ho, _ts in results.values()):
            return

        conclusive = health.record_canary_cycle(results, video_canary=video_canary)
        if conclusive:
            state[inconclusive_key] = 0
        else:
            state[inconclusive_key] = state.get(inconclusive_key, 0) + 1
            if state[inconclusive_key] >= _BG_CANARY_STALE_THRESHOLD:
                state[inconclusive_key] = 0
                if len(pool) > 1:
                    state[idx_key] = (idx + 1) % len(pool)
                _log_evt("canary_stale", pool=pool_label)
    finally:
        health.release_canary_probes(results)


async def _background_probe(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Periodic per-proxy probe alternating video and photo canaries with stale rotation."""
    if IG_VERIFY_EMBED:
        cycle = _IG_BG_CANARY_STATE["cycle"]
        _IG_BG_CANARY_STATE["cycle"] = cycle + 1
        use_video = (cycle % 2 == 0) and bool(_IG_BG_VIDEO_PATHS)
        if use_video:
            await _run_canary_cycle(
                _IG_HEALTH,
                list(IG_PROXY_ORDER),
                _IG_BG_VIDEO_PATHS,
                _IG_BG_CANARY_STATE,
                platform=PLATFORM_INSTAGRAM,
                idx_key="video_idx",
                inconclusive_key="video_inconclusive",
                pool_label="ig_video",
                video_canary=True,
            )
        else:
            await _run_canary_cycle(
                _IG_HEALTH,
                list(IG_PROXY_ORDER),
                _IG_BG_PHOTO_PATHS,
                _IG_BG_CANARY_STATE,
                platform=PLATFORM_INSTAGRAM,
                idx_key="photo_idx",
                inconclusive_key="photo_inconclusive",
                pool_label="ig_photo",
                video_canary=False,
            )
    if TIKTOK_VERIFY_EMBED:
        await _run_canary_cycle(
            _TT_HEALTH,
            list(TIKTOK_PROXY_ORDER),
            _TT_BG_PROBE_PATHS,
            _TT_BG_CANARY_STATE,
            platform=PLATFORM_TIKTOK,
            idx_key="idx",
            inconclusive_key="inconclusive",
            pool_label="tiktok_video",
            video_canary=True,
        )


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


def _remember_poster(chat_id: int, message_id: int, user_id: int) -> None:
    key = (chat_id, message_id)
    if (
        not hasattr(user_message_map, "maxsize")
        and key not in user_message_map
        and len(user_message_map) >= 5000
    ):
        user_message_map.pop(next(iter(user_message_map)))
    user_message_map[key] = user_id


_LARGE_PREVIEW_PLATFORMS = frozenset({
    PLATFORM_X, PLATFORM_INSTAGRAM, PLATFORM_TIKTOK,
})


def _build_link_preview_options(
    preview_url: str | None, *, prefer_large_media: bool = False,
) -> LinkPreviewOptions:
    if prefer_large_media:
        return LinkPreviewOptions(
            url=preview_url, is_disabled=False, prefer_large_media=True,
        )
    return LinkPreviewOptions(url=preview_url, is_disabled=False)


async def _send_repost(
    bot, chat, text: str, thread_id: int | None, preview_url: str | None = None,
    reply_markup: InlineKeyboardMarkup | None = None,
    *, prefer_large_media: bool = False,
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
            "link_preview_options": _build_link_preview_options(
                preview_url, prefer_large_media=prefer_large_media,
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


async def _await_with_timeout(coro, timeout: float):
    """Await ``coro`` within ``timeout`` without extra Task wrapping on Python 3.11+."""
    if sys.version_info >= (3, 11):
        async with asyncio.timeout(timeout):
            return await coro
    return await asyncio.wait_for(coro, timeout=timeout)


async def _edit_repost(
    bot, *, chat_id: int, message_id: int, text: str, preview_url: str,
    reply_markup: InlineKeyboardMarkup | None,
    prefer_large_media: bool = False,
    deadline: float | None = None,
):
    """Edit a retry repost, retrying only explicit flood-control errors within budget."""
    kwargs = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "parse_mode": "MarkdownV2",
        "link_preview_options": _build_link_preview_options(
            preview_url, prefer_large_media=prefer_large_media,
        ),
        "reply_markup": reply_markup,
    }
    for attempt in range(_RETRY_EDIT_RETRY_LIMIT + 1):
        try:
            if deadline is not None:
                rem = deadline - _monotonic()
                if rem <= 0.0:
                    raise asyncio.TimeoutError("Retry edit deadline exceeded")
                return await _await_with_timeout(bot.edit_message_text(**kwargs), rem)
            return await bot.edit_message_text(**kwargs)
        except RetryAfter as error:
            delay = error.retry_after
            seconds = delay.total_seconds() if hasattr(delay, "total_seconds") else float(delay)
            sleep_s = max(0.0, seconds) + 0.1
            max_allowed = _RETRY_MAX_RETRY_AFTER
            if deadline is not None:
                max_allowed = min(max_allowed, max(0.0, deadline - _monotonic()))
            if attempt == _RETRY_EDIT_RETRY_LIMIT or sleep_s > max_allowed:
                raise
            logger.warning("Telegram flood control; retrying a proxy edit")
            await asyncio.sleep(sleep_s)
    raise RuntimeError("Unreachable retry edit state")


async def _answer_callback(query, text: str, *, deadline: float | None = None) -> None:
    try:
        if deadline is not None:
            rem = max(0.01, deadline - _monotonic())
            await _await_with_timeout(query.answer(text), rem)
        else:
            await query.answer(text)
    except (TelegramError, asyncio.TimeoutError):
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
    click_start = _monotonic()
    retry_deadline = click_start + _RETRY_PROBE_BUDGET
    answer_reserve = min(0.5, _RETRY_PROBE_BUDGET * 0.25)
    work_deadline = retry_deadline - answer_reserve

    data = query.data or ""
    if not data.startswith(_RETRY_CALLBACK_PREFIX):
        await _answer_callback(
            query, "This retry button is no longer valid.", deadline=retry_deadline,
        )
        return
    token = data[len(_RETRY_CALLBACK_PREFIX):]
    if not token or len(data) > 64 or len(token) > 64:
        await _answer_callback(
            query, "This retry button is no longer valid.", deadline=retry_deadline,
        )
        return

    state = _get_retry_state(token)
    if state is None:
        await _answer_callback(
            query, "This retry button has expired or the bot restarted.",
            deadline=retry_deadline,
        )
        return

    message = query.message
    query_chat = getattr(getattr(message, "chat", None), "id", None)
    query_message_id = getattr(message, "message_id", None)
    if message is None or query_chat != state.chat_id or not isinstance(query_message_id, int):
        await _answer_callback(
            query, "This retry button is no longer valid.", deadline=retry_deadline,
        )
        return
    if state.bot_message_id is not None and query_message_id != state.bot_message_id:
        await _answer_callback(
            query, "This retry button is no longer valid.", deadline=retry_deadline,
        )
        return
    if state.bot_message_id is None:
        msg_from_id = getattr(getattr(message, "from_user", None), "id", None)
        bot_id = getattr(context.bot, "id", None)
        if msg_from_id is not None and bot_id is not None and msg_from_id != bot_id:
            await _answer_callback(
                query, "This retry button is no longer valid.", deadline=retry_deadline,
            )
            return

    user = query.from_user
    if user is None:
        await _answer_callback(
            query, "This retry button is no longer valid.", deadline=retry_deadline,
        )
        return

    if state.in_flight:
        await _answer_callback(
            query, "A proxy retry is already in progress.", deadline=retry_deadline,
        )
        return
    pre_now = _monotonic()
    if pre_now - state.last_click_at < _RETRY_MIN_INTERVAL_SECONDS:
        await _answer_callback(
            query, "Please wait before trying another proxy.", deadline=retry_deadline,
        )
        return

    authorised = user.id == state.owner_id
    if not authorised:
        if _is_retry_unauth_throttled(state.chat_id, user.id, pre_now):
            await _answer_callback(
                query, "Only the original poster or a chat admin can do that.",
                deadline=retry_deadline,
            )
            return
        try:
            auth_rem = work_deadline - _monotonic()
            if auth_rem <= 0.0:
                await _answer_callback(
                    query, "Telegram could not verify permissions right now. Try again shortly.",
                    deadline=retry_deadline,
                )
                return
            member = await _await_with_timeout(
                context.bot.get_chat_member(state.chat_id, user.id), auth_rem,
            )
            authorised = member.status in ("administrator", "creator")
        except asyncio.TimeoutError:
            await _answer_callback(
                query, "Telegram could not verify permissions right now. Try again shortly.",
                deadline=retry_deadline,
            )
            return
        except TelegramError:
            authorised = False
        if not authorised:
            _record_retry_unauth_attempt(state.chat_id, user.id, _monotonic())
    if not authorised:
        await _answer_callback(
            query, "Only the original poster or a chat admin can do that.",
            deadline=retry_deadline,
        )
        return

    if _get_retry_state(token) is not state:
        await _answer_callback(
            query, "This retry button has expired or the bot restarted.",
            deadline=retry_deadline,
        )
        return
    if state.bot_message_id is None:
        state.bot_message_id = query_message_id
    elif query_message_id != state.bot_message_id:
        await _answer_callback(
            query, "This retry button is no longer valid.", deadline=retry_deadline,
        )
        return
    if state.in_flight:
        await _answer_callback(
            query, "A proxy retry is already in progress.", deadline=retry_deadline,
        )
        return
    now = _monotonic()
    if now - state.last_click_at < _RETRY_MIN_INTERVAL_SECONDS:
        await _answer_callback(
            query, "Please wait before trying another proxy.", deadline=retry_deadline,
        )
        return
    alternatives = _retry_alternative_targets(state)
    if not alternatives:
        await _answer_callback(
            query, "No other configured proxy is available.", deadline=retry_deadline,
        )
        return

    verify_platform = (
        "ig" if state.platform == PLATFORM_INSTAGRAM and IG_VERIFY_EMBED
        else "tiktok" if state.platform == PLATFORM_TIKTOK and TIKTOK_VERIFY_EMBED
        else None
    )
    health_checker = (
        _IG_HEALTH if state.platform == PLATFORM_INSTAGRAM
        else _TT_HEALTH if state.platform == PLATFORM_TIKTOK
        else None
    )

    state.in_flight = True
    chosen_rank: int = state.embed_rank
    try:
        if verify_platform is not None and health_checker is not None:
            eligible: list[tuple[str, str]] = []
            for candidate_target in alternatives:
                bare_proxy = _bare_proxy_for_target(state.platform, candidate_target)
                if health_checker.circuit_should_skip(bare_proxy):
                    continue
                eligible.append((bare_proxy, candidate_target))
            if not eligible:
                state.last_click_at = _monotonic()
                await _answer_callback(
                    query, "No other working proxy is available right now.",
                    deadline=retry_deadline,
                )
                return

            parsed_fixed = urllib.parse.urlparse(state.fixed_url)
            probe_target = _extract_probe_target(parsed_fixed, verify_platform)
            min_rank = max(EMBED_RANK_IMAGE_DEGRADED, state.embed_rank)
            sem = _get_retry_probe_semaphore()
            acquired = False
            chosen = None
            try:
                wait_rem = work_deadline - _monotonic()
                if wait_rem > 0.0:
                    await asyncio.wait_for(sem.acquire(), timeout=wait_rem)
                    acquired = True
                    probe_rem = work_deadline - _monotonic()
                    if probe_rem > 0.0:
                        chosen, _fallback, _err = await _select_best_proxy_candidate(
                            verify_platform,
                            eligible,
                            probe_target,
                            budget=probe_rem,
                            min_rank=min_rank,
                        )
            except asyncio.TimeoutError:
                chosen = None
            finally:
                if acquired:
                    sem.release()

            if _get_retry_state(token) is not state:
                await _answer_callback(
                    query, "This retry button has expired or the bot restarted.",
                    deadline=retry_deadline,
                )
                return
            if chosen is None:
                state.last_click_at = _monotonic()
                await _answer_callback(
                    query, "No other working proxy is available right now.",
                    deadline=retry_deadline,
                )
                return
            _bare, target, chosen_res = chosen
            chosen_rank = chosen_res.embed_rank
        else:
            if health_checker is not None:
                non_open = [
                    t for t in alternatives
                    if not health_checker.circuit_should_skip(
                        _bare_proxy_for_target(state.platform, t)
                    )
                ]
                if not non_open:
                    state.last_click_at = _monotonic()
                    await _answer_callback(
                        query, "No other working proxy is available right now.",
                        deadline=retry_deadline,
                    )
                    return
                target = non_open[0]
            else:
                target = alternatives[0]

        new_fixed_url = _retry_url(state, target)
        effective_clean_url = state.clean_url
        if effective_clean_url is None:
            prev_host = _url_hostname(state.fixed_url)
            if (
                (state.platform == PLATFORM_INSTAGRAM and prev_host in _IG_ORIGIN_HOSTS)
                or (state.platform == PLATFORM_TIKTOK and prev_host in _TIKTOK_ORIGIN_HOSTS)
            ):
                effective_clean_url = state.fixed_url
        new_text = _build_message(
            state.platform, state.username, new_fixed_url, effective_clean_url,
            state.original_url, state.user_text,
        )
        if not _fits_telegram_message(new_text):
            await _answer_callback(
                query, "The repost is too long to edit safely.", deadline=retry_deadline,
            )
            return

        await _edit_repost(
            context.bot,
            chat_id=state.chat_id,
            message_id=state.bot_message_id,
            text=new_text,
            preview_url=new_fixed_url,
            reply_markup=_retry_markup(replace(state, fixed_url=new_fixed_url)),
            prefer_large_media=state.platform in _LARGE_PREVIEW_PLATFORMS,
            deadline=work_deadline,
        )
    except RetryAfter:
        state.last_click_at = _monotonic()
        await _answer_callback(
            query, "Telegram is rate-limiting this retry; try again shortly.",
            deadline=retry_deadline,
        )
        state.last_click_at = _monotonic()
        return
    except BadRequest as error:
        if not _is_message_not_modified(error):
            state.last_click_at = _monotonic()
            await _answer_callback(
                query, "Telegram could not update this repost. Try again shortly.",
                deadline=retry_deadline,
            )
            state.last_click_at = _monotonic()
            return
    except TelegramError:
        state.last_click_at = _monotonic()
        await _answer_callback(
            query, "Telegram could not update this repost. Try again shortly.",
            deadline=retry_deadline,
        )
        state.last_click_at = _monotonic()
        return
    except Exception as error:  # noqa: BLE001 - transport mocks may raise other errors
        state.last_click_at = _monotonic()
        logger.warning("Proxy retry edit failed (%s)", type(error).__name__)
        await _answer_callback(
            query, "Telegram could not update this repost. Try again shortly.",
            deadline=retry_deadline,
        )
        state.last_click_at = _monotonic()
        return
    finally:
        state.in_flight = False

    state.fixed_url = new_fixed_url
    state.clean_url = effective_clean_url
    state.embed_rank = chosen_rank
    state.last_click_at = _monotonic()
    if _retry_states.get(state.token) is state:
        _retry_states.move_to_end(state.token, last=True)
    await _answer_callback(query, "Reposted with another proxy.", deadline=retry_deadline)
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
        if any(
            start_utf16 < entity.offset + entity.length and end_utf16 > entity.offset
            for entity in protected_entities
        ):
            continue
        candidates.setdefault(candidate, match.start())
    if not candidates:
        return

    chat = update.effective_chat
    username = f"@{user.username}" if user.username else user.first_name
    sent_count = 0
    attempted_count = 0
    user_text_attached = False
    stats_tracked = False
    rich_text = bool(protected_entities)
    preserve_original = rich_text
    for candidate, url_start in candidates.items():
        if attempted_count >= _MAX_URLS_PER_MESSAGE:
            preserve_original = True
            break
        try:
            platform, fixed_url, clean_url = await convert_supported_url(candidate)
        except Exception as error:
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
            user_text = message[:url_start] + message[url_start + len(candidate):]
        final_user_text = user_text
        final_message = _build_message(
            platform, username, fixed_url, clean_url, candidate, user_text,
        )
        attaches_text = not user_text_attached and not rich_text
        if not _fits_telegram_message(final_message):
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
                prefer_large_media=platform in _LARGE_PREVIEW_PLATFORMS,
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
    """Central PTB error handler."""
    err = context.error
    if isinstance(err, (Conflict, NetworkError)):
        logger.warning("Telegram transport error (%s)", type(err).__name__)
        return
    logger.error("Unhandled update error (%s)", type(err).__name__)


async def _post_shutdown(_application) -> None:
    """Close httpx, DNS executor, and run a SQLite WAL checkpoint on shutdown."""
    global _probe_http_client
    if _probe_http_client is not None:
        client, _probe_http_client = _probe_http_client, None
        try:
            await client.aclose()
        except Exception as e:  # noqa: BLE001
            logger.warning("Error closing httpx client (%s)", type(e).__name__)
    _network._shutdown_dns_executor()
    if not STATS_DISABLED:
        try:
            await asyncio.to_thread(_wal_checkpoint_sync)
        except Exception as e:  # noqa: BLE001
            logger.warning("WAL checkpoint failed (%s)", type(e).__name__)


def _wal_checkpoint_sync() -> None:
    _storage.wal_checkpoint_sync(_db_connect)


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
