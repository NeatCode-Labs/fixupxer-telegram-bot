"""Core cleaner protocol, category enum and URL splitting utilities.

Mirrors `cleaners/UrlCleaner.kt` and `cleaners/utils/CleanerUtils.kt` from
the Android app.
"""
from __future__ import annotations

import re
import urllib.parse
from collections.abc import Iterable
from enum import Enum
from typing import Protocol, runtime_checkable


class CleanerCategory(Enum):
    SOCIAL_MEDIA = "Social Media"
    E_COMMERCE = "E-Commerce"
    SEARCH_ENGINES = "Search Engines"
    VIDEO_PLATFORMS = "Video Platforms"
    NEWS_MEDIA = "News & Media"
    GENERAL = "General"
    OTHER = "Other"


@runtime_checkable
class UrlCleaner(Protocol):
    id: str
    category: CleanerCategory

    def matches(self, url: str) -> bool: ...
    def clean(self, url: str) -> str: ...


class CleanerUtils:
    """Static helpers used by every cleaner.

    Mirrors CleanerUtils.kt: preprocess (fix `&` before `?`), splitUrl (base,
    query, fragment), rebuildUrl (with post-process), keep_or_drop semantics.
    """

    _DOUBLE_SLASH = re.compile(r"/+")
    _STRICT_PAIR_KEY_RE = re.compile(r"^[A-Za-z0-9._%\-]+$")
    # Conservative tracking keys/prefixes used only by preprocess() to fix
    # malformed `&tracking=value` links missing `?`, without corrupting genuine
    # path ampersands (e.g. /wiki/AT&T, /catalog/a&b=c, /H&M/shirt, itok=...).
    # Defined locally in base.py to avoid circular imports with impl/general.py.
    _PREPROCESS_TRACKING_KEYS = frozenset({
        "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
        "utm_id", "utm_name", "utm_reader", "utm_brand", "utm_pubreferrer",
        "utm_swu", "utm_viz_id", "utm_referrer", "utm_social", "utm_social-type",
        "fbclid", "gclid", "dclid", "twclid", "msclkid", "yclid", "gbraid",
        "wbraid", "ko_click_id", "epik", "gclsrc", "gad_source",
        "igsh", "igshid", "stkn", "igsi", "ig_rid",
        "_ga", "_gl", "_hsenc", "_hsmi", "__hssc", "__hstc", "mc_cid", "mc_eid",
        "_openstat", "vgo_ee", "hsctatracking", "_ke", "_kx", "rb_clickid",
        "irclickid", "irgwc", "sscid", "wickedid", "zanpid",
        "si", "spm", "trk", "trkinfo", "click_id", "clickid", "campaign_id",
        "soc_src", "soc_trk", "shared_by", "share_id", "share_token",
        "__twitter_impression", "fb_action_ids",
    })
    _PREPROCESS_TRACKING_PREFIXES = (
        "utm_", "wt.", "pk_", "at_", "sc_", "itm_", "matomo_", "mtm_", "piwik_",
    )

    @staticmethod
    def extract_host(url: str) -> str:
        """Return the lowercased hostname of ``url`` ('' when absent)."""
        try:
            parsed = urllib.parse.urlsplit(url if "://" in url else "//" + url)
            if parsed.scheme and parsed.scheme.lower() not in {"http", "https"}:
                return ""
            # Accessing port also rejects malformed or out-of-range ports.
            _ = parsed.port
            return (parsed.hostname or "").lower()
        except ValueError:
            return ""

    @staticmethod
    def host_matches(url: str, domains: Iterable[str]) -> bool:
        """True when the URL's *hostname* equals one of ``domains`` or is a
        subdomain of one.

        Substring checks like ``"x.com" in url`` false-positive on path text
        ("/story-about-x.com") and unrelated hosts ("maxx.com", "t.me" inside
        "about.meta.com"); this anchors the match at the host level.
        """
        host = CleanerUtils.extract_host(url)
        if host.startswith("www."):
            host = host[4:]
        return any(host == d or host.endswith("." + d) for d in domains)

    @staticmethod
    def preprocess(url: str) -> str:
        """Conservatively fix `https://example.com/page&utm_source=x` (missing `?`).

        Rewrites the first `&` to `?` ONLY when:
        (a) `?` is absent from the URL,
        (b) `&` is after `://` and before `#`,
        (c) the remaining segment up to `#` (or end) consists strictly of
            `key=value` pairs with no `/` anywhere in keys or values, and
        (d) at least one decoded key belongs to the conservative tracking set.
        """
        if "?" in url:
            return url
        before_frag, _, _ = url.partition("#")
        if "&" not in before_frag:
            return url
        scheme_idx = before_frag.find("://")
        if scheme_idx == -1:
            return url
        first_amp = before_frag.find("&")
        if first_amp <= scheme_idx + 3:
            return url
        tail = before_frag[first_amp + 1:]
        if not tail or "/" in tail:
            return url
        has_known_tracking = False
        for pair in tail.split("&"):
            if not pair or "=" not in pair:
                return url
            raw_key, _ = pair.split("=", 1)
            if not raw_key or not CleanerUtils._STRICT_PAIR_KEY_RE.fullmatch(raw_key):
                return url
            key_lc = CleanerUtils.decode_query_key(raw_key).lower()
            if (
                key_lc in CleanerUtils._PREPROCESS_TRACKING_KEYS
                or any(key_lc.startswith(p) for p in CleanerUtils._PREPROCESS_TRACKING_PREFIXES)
            ):
                has_known_tracking = True
        if not has_known_tracking:
            return url
        return url[:first_amp] + "?" + url[first_amp + 1:]

    @staticmethod
    def post_process(url: str) -> str:
        """Strip empty trailing query/fragment markers and collapse `//` in the path."""
        result = url.rstrip("?&#")
        if "://" in result:
            scheme_end = result.index("://") + 3
            head, tail = result[:scheme_end], result[scheme_end:]
            # Collapse duplicate slashes only up to the query/fragment —
            # query values may legitimately embed full URLs (?next=https://…).
            cut = len(tail)
            for ch in "?#":
                i = tail.find(ch)
                if i != -1 and i < cut:
                    cut = i
            tail = CleanerUtils._DOUBLE_SLASH.sub("/", tail[:cut]) + tail[cut:]
            result = head + tail
        return result

    @staticmethod
    def split_url(url: str) -> tuple[str, str, str]:
        """Return (base, query, fragment) — fragment includes the leading '#' if present."""
        fixed = CleanerUtils.preprocess(url)
        before_fragment, marker, fragment = fixed.partition("#")
        base, _, query = before_fragment.partition("?")
        return base, query, marker + fragment

    @staticmethod
    def rebuild_url(base: str, parameters: Iterable[str], fragment: str) -> str:
        params_list = list(parameters)
        return base + ("?" + "&".join(params_list) if params_list else "") + fragment

    @staticmethod
    def decode_query_key(key: str) -> str:
        """Decode a key for comparison without rewriting its original query pair."""
        if re.search(r"%(?![0-9a-fA-F]{2})", key):
            return key
        try:
            return urllib.parse.unquote(key, errors="strict")
        except UnicodeDecodeError:
            return key

    @staticmethod
    def filter_query(
        url: str,
        decide,
    ) -> str:
        """Generic per-pair filter.

        `decide(key, pair)` returns the pair to keep, or None to drop.
        Pairs without a value (e.g. `theater` on Facebook) are passed with
        the whole token as `key`.

        Always goes through ``split_url`` so the ``&`` → ``?`` malformation
        fix is applied (matches CleanerUtils.kt behaviour).
        """
        try:
            fixed = CleanerUtils.preprocess(url)
            base, query, fragment = CleanerUtils.split_url(fixed)
            if not query:
                return fixed
            kept: list[str] = []
            changed = False
            for pair in query.split("&"):
                if not pair:
                    kept.append(pair)
                    continue
                eq = pair.find("=")
                key = CleanerUtils.decode_query_key(pair if eq == -1 else pair[:eq])
                decision = decide(key, pair)
                if decision is not None:
                    kept.append(decision)
                changed = changed or decision != pair
            return CleanerUtils.rebuild_url(base, kept, fragment) if changed else fixed
        except Exception:  # noqa: BLE001 — match Kotlin "on error, return original"
            return url
