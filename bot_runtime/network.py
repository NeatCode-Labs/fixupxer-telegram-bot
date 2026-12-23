"""SSRF-hardened probe network backend, URL/IP checks, and HTML destination validation."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import ipaddress
import re
import socket
import time
import urllib.parse
from html.parser import HTMLParser

from bot_runtime.config import (
    _ALLOWED_TIKTOK_PREFIXES,
    _IG_BLOCKED_DEST_PREFIXES,
    _IG_ORIGIN_HOSTS,
    _IG_POST_PATH_RE,
    _IG_RESERVED_USERNAMES,
    _IG_STORY_PATH_RE,
    _LOCAL_BLOCKED_HOSTS,
    _LOCAL_BLOCKED_SUFFIXES,
    _TIKTOK_ORIGIN_HOSTS,
    _TT_BLOCKED_DEST_PREFIXES,
    _TT_MEDIA_PATH_RE,
    _TT_SHORT_T_PATH_RE,
)

try:
    import httpx as _httpx
except ImportError:
    _httpx = None

try:
    import httpcore as _httpcore
except ImportError:
    _httpcore = None

# Strict O(N) HTML <meta> tag extractor (stdlib HTMLParser, zero regex
# backtracking): tolerates spaces around `=`, any attribute ordering,
# apostrophes inside double-quoted attributes, and performs exact single-pass
# HTML character reference decoding on attribute values.
_OG_MEDIA_PROPS = frozenset({
    "og:image",
    "og:image:url",
    "og:image:secure_url",
    "og:video",
    "og:video:url",
    "og:video:secure_url",
})
_OG_VIDEO_KEYS = frozenset({
    "og:video",
    "og:video:url",
    "og:video:secure_url",
    "twitter:player:stream",
})
_OG_DESC_KEYS = frozenset({
    "og:description",
    "twitter:description",
})
_DEGRADED_VIDEO_MARKERS = (
    "[video blocked by instagram]",
)


class _MetaTagCollector(HTMLParser):
    """Collect attribute dicts for <meta> tags in linear time without close()."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.metas: list[dict[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "meta":
            return
        parsed: dict[str, str] = {}
        for key, value in attrs:
            if key is not None and value is not None:
                parsed.setdefault(key.lower(), value)
        if parsed:
            self.metas.append(parsed)

    handle_startendtag = handle_starttag

# Strict finite suffix allowlists for direct media CDN redirects (health.py).
_IG_MEDIA_CDN_SUFFIXES = (
    "cdninstagram.com",
    "fbcdn.net",
)
_TIKTOK_MEDIA_CDN_SUFFIXES = (
    "tiktokcdn.com",
    "tiktokcdn-us.com",
    "tiktokcdn-eu.com",
    "tiktokcdn-in.com",
    "tiktokv.com",
    "muscdn.com",
)
_IG_VIDEO_PATH_RE = re.compile(
    r"^/(?:(?:[A-Za-z0-9._]+/)?(?:reel|reels|tv)|share/reel)/[^/]+/?$",
    re.IGNORECASE,
)
_TT_VIDEO_PATH_RE = re.compile(
    r"^/@[^/]+/video/[0-9]+/?$",
    re.IGNORECASE,
)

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


def _shutdown_dns_executor() -> None:
    global _DNS_EXECUTOR
    if _DNS_EXECUTOR is not None:
        executor, _DNS_EXECUTOR = _DNS_EXECUTOR, None
        executor.shutdown(wait=False, cancel_futures=True)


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
    if (
        scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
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

                validated_ips = []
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


def _iter_meta_attrs(text: str) -> list[dict[str, str]]:
    """Return lowercased attribute dicts for each complete <meta ...> tag in HTML text."""
    collector = _MetaTagCollector()
    with contextlib.suppress(AssertionError):
        collector.feed(text)
    return collector.metas


def _has_og_media(text: str) -> str | None:
    """Return the first og:image / og:video URL found, or None."""
    for attrs in _iter_meta_attrs(text):
        prop = attrs.get("property", "").strip().lower()
        content = attrs.get("content", "")
        if prop in _OG_MEDIA_PROPS and content:
            return content
    return None


def _og_video_url(text: str) -> str | None:
    """Return the single-pass HTML-unescaped og:video / twitter:player:stream URL if declared."""
    for attrs in _iter_meta_attrs(text):
        prop = attrs.get("property", "").strip().lower()
        name = attrs.get("name", "").strip().lower()
        content = attrs.get("content", "")
        if content and (prop in _OG_VIDEO_KEYS or name in _OG_VIDEO_KEYS):
            return content
    return None


def _has_degraded_video_marker(text: str) -> bool:
    """True when an OG/Twitter description carries a known blocked-video fallback marker."""
    for attrs in _iter_meta_attrs(text):
        prop = attrs.get("property", "").strip().lower()
        name = attrs.get("name", "").strip().lower()
        if prop in _OG_DESC_KEYS or name in _OG_DESC_KEYS:
            desc = attrs.get("content", "").lower()
            if any(marker in desc for marker in _DEGRADED_VIDEO_MARKERS):
                return True
    return False


def _is_video_expected_path(platform_name: str, path: str) -> bool:
    """True when the URL path structure specifically identifies video content."""
    clean_path = urllib.parse.urlsplit(path or "/").path or "/"
    if platform_name == "ig":
        return bool(_IG_VIDEO_PATH_RE.fullmatch(clean_path))
    if platform_name == "tiktok":
        return bool(_TT_VIDEO_PATH_RE.fullmatch(clean_path))
    return False


def _host_matches_suffix(host: str, suffixes: tuple[str, ...]) -> bool:
    low = host.lower().rstrip(".")
    return any(low == s or low.endswith("." + s) for s in suffixes)


def _is_valid_media_destination(platform_name: str, proxy: str, final_url: str) -> bool:
    """Verify final host of a direct image/* or video/* media response."""
    try:
        parsed = urllib.parse.urlsplit(final_url)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    final_host = (parsed.hostname or "").lower().rstrip(".")
    if not final_host:
        return False
    if _is_allowed_proxy_host(platform_name, proxy, final_host):
        return True
    if platform_name == "ig":
        return (
            final_host in _IG_ORIGIN_HOSTS
            or _host_matches_suffix(final_host, _IG_MEDIA_CDN_SUFFIXES)
        )
    if platform_name == "tiktok":
        return (
            final_host in _TIKTOK_ORIGIN_HOSTS
            or _host_matches_suffix(final_host, _TIKTOK_MEDIA_CDN_SUFFIXES)
        )
    return False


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

    clean_input_path = urllib.parse.urlsplit(input_path or "/").path or "/"
    final_path = parsed.path or "/"
    if _path_has_blocked_prefix(final_path, blocked_prefixes):
        return False
    if final_path == "/" and clean_input_path.strip("/"):
        return False

    req_id = _extract_platform_resource_id(platform_name, clean_input_path)
    fin_id = _extract_platform_resource_id(platform_name, final_path)
    if req_id is not None and fin_id != req_id:
        return False

    if platform_name == "tiktok" and req_id is None:
        req_low = request_host.lower().rstrip(".")
        is_short = req_low.startswith(("vm.", "vt.")) or bool(
            _TT_SHORT_T_PATH_RE.fullmatch(clean_input_path)
        )
        direct_same_url = (
            not redirected
            and final_host == req_low
            and final_path == clean_input_path
            and not parsed.query
            and not parsed.fragment
        )
        if is_short and not direct_same_url and fin_id is None:
            return False
    return True
