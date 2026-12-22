"""Reddit cleaner — synchronized with Android RedditCleaner.kt.

Canonicalizes first-party `/comments/...` permalinks with allowed thread controls
and uses selective cleanup on searches, listings, and other routes.
"""
from __future__ import annotations

import re
import unicodedata
import urllib.parse

from ..base import CleanerCategory, CleanerUtils, UrlCleaner

_TRACKING = frozenset({
    "context", "correlator", "rdt_cid", "share_id",
    "ref", "ref_source", "ref_campaign", "ref_share",
    "_branch_match_id", "_branch_referrer", "_bta_tid",
    "app", "app_name", "app_id", "device_id",
    "utm_source", "utm_medium", "utm_campaign", "utm_term",
    "utm_content", "utm_id", "utm_name", "utm_reader",
    "session_id", "request_id", "correlation_id",
    "impression_id", "experiment_id", "variant_id",
    "share", "shared_via", "share_from", "share_source",
    "source", "medium", "campaign", "$deep_link",
    "nav_source", "entry_point", "surface", "trigger",
    "source_element", "action_source", "ref_ui",
    "variant", "experiment", "treatment", "bucket",
    "feature", "rollout_hash", "test_group",
    "notification_id", "message_id", "email_id",
    "push_id", "alert_id", "digest_id",
    "ad_id", "campaign_id", "creative_id", "placement_id",
    "promoted", "sponsor_id", "attribution_id",
    "feed_sort", "timeline_sort", "feed_position",
    "nsfw_reason", "quarantine_opt_in", "show_media",
    "award_id", "coin_reward_id", "coin_bonus_id",
    "gilding_detail", "award_type", "is_anonymous",
    "chat_id", "channel_id", "thread_id", "invite_code",
    "chat_subreddit_id", "member_count",
    "st", "sh", "s", "dest", "id_token", "state",
    "quicklink", "subredditName", "creation_source",
})

_PRESERVE = frozenset({
    "context", "sort", "t", "q", "type",
    "restrict_sr", "include_over_18",
    "after", "before", "limit", "count",
    "show", "raw_json", "depth", "showmore",
    "sr_detail", "sr", "is_multi",
})

_PERMALINK_HOSTS = frozenset({
    "reddit.com", "www.reddit.com", "old.reddit.com", "new.reddit.com", "sh.reddit.com",
})

_PERMALINK_CONTROLS = _PRESERVE | frozenset({
    "comment", "showedits", "showmedia", "showtitle", "theme", "threaded", "truncate",
    "tl", "lang", "p", "img_index", "comments_ad", "devvitshare", "already_submitted",
    "submit_url", "submit_title",
})

_SUBREDDIT_RE = re.compile(r"^[A-Za-z0-9_]+$")
_ID_RE = re.compile(r"^[a-z0-9]+$")


def _is_slug_segment(segment: str) -> bool:
    if not segment:
        return False
    return all(
        ch in ("_", "-") or unicodedata.category(ch)[0] in ("L", "M", "N")
        for ch in segment
    )


def _is_reddit_permalink_path(raw_path: str) -> bool:
    # Decoding an escaped slash must not turn a different route into a permalink.
    if "%2f" in raw_path.lower():
        return False
    decoded_path = urllib.parse.unquote(raw_path)
    if not decoded_path.startswith("/"):
        return False
    trimmed = decoded_path[1:]
    if trimmed.endswith("/"):
        trimmed = trimmed[:-1]
    parts = trimmed.split("/")
    idx = 0
    if len(parts) >= 2 and parts[0] == "r":
        if not _SUBREDDIT_RE.fullmatch(parts[1]):
            return False
        idx = 2
    if idx + 1 >= len(parts) or parts[idx] != "comments":
        return False
    if not _ID_RE.fullmatch(parts[idx + 1]):
        return False
    rem = parts[idx + 2:]
    if not rem:
        return True
    if len(rem) == 1:
        return _is_slug_segment(rem[0])
    if len(rem) == 2:
        return _is_slug_segment(rem[0]) and bool(_ID_RE.fullmatch(rem[1]))
    return False


def _is_first_party_permalink(url: str) -> bool:
    if re.search(r"[\x00-\x20\x7f\\]", url) or re.search(r"%(?![0-9a-fA-F]{2})", url):
        return False
    try:
        parsed = urllib.parse.urlsplit(url)
        scheme = parsed.scheme.lower()
        if (
            scheme not in {"http", "https"}
            or parsed.username is not None
            or parsed.password is not None
        ):
            return False
        host = (parsed.hostname or "").lower()
        if host not in _PERMALINK_HOSTS:
            return False
        default_port = 80 if scheme == "http" else 443
        port = parsed.port
        if port not in (None, default_port):
            return False
        authority = parsed.netloc.lower()
        expected_authority = f"{host}:{port}" if port is not None else host
        if authority != expected_authority:
            return False
    except ValueError:
        return False
    return _is_reddit_permalink_path(parsed.path)


class _RedditCleaner(UrlCleaner):
    id = "reddit"
    category = CleanerCategory.SOCIAL_MEDIA

    def matches(self, url: str) -> bool:
        return CleanerUtils.host_matches(url, ("reddit.com", "redd.it"))

    def preserves_query_key(self, url: str, key: str) -> bool:
        if _is_first_party_permalink(url):
            return key in _PERMALINK_CONTROLS
        return key in _PRESERVE

    def clean(self, url: str) -> str:
        if "?" not in url:
            return url
        if _is_first_party_permalink(url):
            def decide_permalink(key: str, pair: str) -> str | None:
                decoded = urllib.parse.unquote_plus(pair.partition("=")[0])
                return pair if decoded in _PERMALINK_CONTROLS else None
            return CleanerUtils.filter_query(url, decide_permalink)

        def decide(key: str, pair: str) -> str | None:
            if key in _PRESERVE:
                return pair
            if key in _TRACKING:
                return None
            return pair
        return CleanerUtils.filter_query(url, decide)


RedditCleaner = _RedditCleaner()
