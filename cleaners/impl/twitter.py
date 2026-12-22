"""Twitter/X cleaner with path-scoped canonical cleanup for first-party posts."""
from __future__ import annotations

import re
import urllib.parse

from ..base import CleanerCategory
from ._base import AggressiveCleaner

_TRACKING = frozenset({
    # Basic
    "s", "t", "ref_src", "ref_url", "via", "__twitter_impression", "cn", "src",
    # Share & referral
    "share", "shared_via", "ref", "referer",
    "twclid", "twgr", "twcamp", "twterm",
    # Analytics & attribution
    "impression_id", "promoted_content", "click_id",
    "attribution_id", "attribution_link", "source",
    # Timeline & feed
    "timeline_id", "tweet_mode", "tweet_result_type",
    "include_entities", "include_rts", "exclude_replies",
    # Engagement
    "like_source", "retweet_source", "reply_source",
    "follow_source", "unfollow_source", "block_source",
    # Navigation
    "nav_source", "entry_point", "surface", "trigger",
    "context", "mx", "mi", "mk", "mz",
    # Mobile app
    "app", "app_name", "app_id", "device_id",
    "install_id", "advertising_id", "limit_ad_tracking",
    # A/B testing
    "variant", "bucket", "experiment", "treatment",
    "version_id", "rollout_hash", "test_group",
    # Session & request
    "session_id", "request_id", "query_id",
    "cursor", "max_id", "since_id", "count",
    # Card & media
    "card_name", "card_url", "media_id",
    "media_tags", "tagged_users", "place_id",
    # Notification
    "notif_id", "notif_type", "notif_source",
    "push_id", "email_id", "sms_id",
    # Search & discovery
    "q_source", "result_type", "vertical",
    "f", "src_hashtag", "src_trend",
    # Ads & promoted
    "ad_id", "campaign_id", "creative_id",
    "advertiser_id", "placement_id", "targeting_criteria",
    # Twitter Blue / Premium
    "premium_source", "subscription_source", "feature_source",
    "blue_verified", "premium_tier",
    # Legacy
    "tw_p", "tw_i", "tw_u", "tw_o",
    "original_referer", "uprof",
})

_PRESERVE = frozenset({
    "lang", "theme", "display", "tz",
    "include_profile_interstitial_type",
    "include_blocking", "include_blocked_by",
    "include_followed_by", "include_want_retweets",
    "include_mute_edge", "include_can_dm",
})

_CANONICAL_POST_PATH = re.compile(
    r"^/(?:[A-Za-z0-9_]{1,15}/status|i/web/status)/[1-9][0-9]*"
    r"(?:/(?:photo|video)/[1-9][0-9]*)?/?$"
)
_CANONICAL_ORIGIN_HOSTS = frozenset({
    "x.com",
    "www.x.com",
    "mobile.x.com",
    "m.x.com",
    "twitter.com",
    "www.twitter.com",
    "mobile.twitter.com",
    "m.twitter.com",
})
_LEGACY_CANONICAL_HOSTS = frozenset({
    "fxtwitter.com",
    "vxtwitter.com",
})


class _TwitterCleaner(AggressiveCleaner):
    """Canonicalize complete first-party post links; selectively clean others."""

    def clean(self, url: str) -> str:
        canonical = self._clean_canonical_permalink(url)
        if canonical is not None:
            return canonical
        # Proxies, search/profile routes, malformed authorities, and incomplete
        # post paths keep the established exact-key cleanup and preserve fragments.
        return super().clean(url)

    def _clean_canonical_permalink(self, url: str) -> str | None:
        # Match the cleaner intake guard before applying a path-wide query policy.
        if re.search(r"[\x00-\x20\x7f\\]", url) or re.search(r"%(?![0-9a-fA-F]{2})", url):
            return None
        try:
            parsed = urllib.parse.urlsplit(url)
            scheme = parsed.scheme.lower()
            if (
                scheme not in {"http", "https"}
                or parsed.username is not None
                or parsed.password is not None
            ):
                return None
            host = (parsed.hostname or "").lower()
            is_legacy_frontend = host in _LEGACY_CANONICAL_HOSTS
            if not is_legacy_frontend and host not in _CANONICAL_ORIGIN_HOSTS:
                return None
            default_port = 80 if scheme == "http" else 443
            port = parsed.port
            if port not in (None, default_port):
                return None
            authority = parsed.netloc.lower()
            host_part, has_colon, port_part = authority.partition(":")
            if host_part != host or (has_colon and not (port_part.isascii() and port_part.isdigit())):
                return None
        except ValueError:
            return None

        if not _CANONICAL_POST_PATH.fullmatch(parsed.path):
            return None

        kept: list[str] = []
        if parsed.query:
            for pair in parsed.query.split("&"):
                raw_key = pair.partition("=")[0]
                key = urllib.parse.unquote_plus(raw_key) if is_legacy_frontend else raw_key
                if key in self._preserve or (host == "fxtwitter.com" and key == "horizon"):
                    kept.append(pair)
        base = url.split("?", 1)[0].split("#", 1)[0]
        query = f"?{'&'.join(kept)}" if kept else ""
        _, hash_marker, raw_fragment = url.partition("#")
        fragment = f"#{raw_fragment}" if (is_legacy_frontend and hash_marker) else ""
        return f"{base}{query}{fragment}"


TwitterCleaner = _TwitterCleaner(
    id="twitter",
    category=CleanerCategory.SOCIAL_MEDIA,
    domains=("twitter.com", "x.com", "fixupx.com", "fxtwitter.com", "vxtwitter.com"),
    tracking=_TRACKING,
    preserve=_PRESERVE,
)
