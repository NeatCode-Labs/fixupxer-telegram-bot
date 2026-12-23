"""Configuration parsing, proxy allowlist validation, and startup config checks."""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import urllib.parse
from dataclasses import dataclass

import cleaners as cleaner_engine
from cleaners.catalog import (
    RETIRED_UNSAFE_FRONTENDS,
    TIKTOK_LEGACY_PROXIES,
    TIKTOK_PROXY_DOMAINS,
    X_EMBED_DEFAULT,
    X_LEGACY_EMBED_DOMAINS,
)

logger = logging.getLogger("fixupxer_bot")

_RETIRED_PROXY_DOMAINS = RETIRED_UNSAFE_FRONTENDS
_LOCAL_BLOCKED_HOSTS = frozenset({"localhost"})
_LOCAL_BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa")
_PROXY_ORIGIN_DOMAINS = (
    "instagram.com", "tiktok.com", "twitter.com", "x.com", "facebook.com",
    "fb.com", "fb.watch", "youtube.com", "youtu.be", "reddit.com", "redd.it",
    "threads.net", "threads.com", "bsky.app", "pinterest.com", "pin.it",
    X_EMBED_DEFAULT, *X_LEGACY_EMBED_DOMAINS,
)
_TIKTOK_PROXY_DOMAINS = TIKTOK_PROXY_DOMAINS
_TIKTOK_LEGACY_PROXIES = TIKTOK_LEGACY_PROXIES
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

_TELEGRAM_WEBHOOK_PORTS = frozenset({None, 80, 88, 443, 8443})
_WEBHOOK_SECRET_RE = re.compile(r"[A-Za-z0-9_-]{1,256}\Z")
_WEBHOOK_PATH_RE = re.compile(r"(?:/?|/?[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*/?)\Z")
_WEBHOOK_LISTEN_HOST_RE = re.compile(
    r"(?:localhost|(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+"
    r"[A-Za-z](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)\Z"
)
_MAX_ACTIVE_UPDATES_MIN = 1
_MAX_ACTIVE_UPDATES_MAX = 16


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


def _parse_canary_paths(raw: str | None, default: tuple[str, ...]) -> tuple[str, ...]:
    """Parse relative URL paths for background canary probes safely."""
    valid: list[str] = []
    for token in _parse_str_csv(raw, default):
        if (
            token.startswith("/")
            and not token.startswith("//")
            and not _has_forbidden_config_chars(token)
            and token not in valid
        ):
            valid.append(token)
        else:
            logger.warning("Ignored an invalid canary path configuration entry")
    return tuple(valid) if valid else tuple(default)


def _parse_proxy_order(
    raw: str | None,
    default: tuple[str, ...],
    *,
    reserved: tuple[str, ...] = (),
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
            r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?",
            domain,
        )
        blocked = (
            domain in _LOCAL_BLOCKED_HOSTS
            or domain.endswith(_LOCAL_BLOCKED_SUFFIXES)
            or any(
                domain == p or domain.endswith("." + p) or p.endswith("." + domain)
                for p in _RETIRED_PROXY_DOMAINS + _PROXY_ORIGIN_DOMAINS + reserved
            )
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


def _resolve_runtime_config(
    env: dict[str, str] | os._Environ[str] | None = None,
) -> _RuntimeConfig:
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
