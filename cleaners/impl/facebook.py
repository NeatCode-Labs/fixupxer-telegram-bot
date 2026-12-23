"""Facebook cleaner — synchronized with Android FacebookCleaner.kt (plus fb.watch and link-shim unwrap)."""
from __future__ import annotations

import unicodedata
import urllib.parse

from ..base import CleanerCategory, CleanerUtils
from ._base import AggressiveCleaner
from .google_search import _parse_http_url

_SHIM_HOSTS = frozenset({"l.facebook.com", "lm.facebook.com"})
_WARN_HOSTS = frozenset({
    "facebook.com", "www.facebook.com", "m.facebook.com", "web.facebook.com",
})
_WARN_PATHS = frozenset({"/flx/warn", "/flx/warn/"})

_TRACKING = frozenset({
    # Basic
    "fbclid", "__cft__", "__tn__", "mibextid", "epa", "_gl",
    "fb_action_ids", "fb_action_types", "fb_source", "fb_ref",
    # Share & referral
    "share_id", "share_source", "share_campaign", "share_medium",
    "_branch_match_id", "_branch_referrer", "branch_data",
    # Analytics & attribution
    "fb_comment_id", "fb_story_location", "fb_dtsg_ag",
    "attribution_id", "attribution_link", "click_id",
    # Feed & timeline
    "feed_story_type", "timeline_context_item_type",
    "timeline_context_item_source", "privacy_mutation_token",
    # Engagement
    "action_history", "action_type_map", "action_ref_map",
    "reaction_type", "reaction_surface", "like_source",
    # Navigation
    "nav_source", "entry_point", "surface", "trigger",
    "ref_type", "ref_component", "ref_page", "ref_module",
    # Mobile app
    "app_id", "app_data", "device_id", "install_id",
    "advertising_id", "limit_ad_tracking", "push_id",
    # A/B testing
    "variant", "experiment", "treatment", "bucket",
    "version_id", "rollout_hash", "test_group", "qe_info",
    # Session & request
    "session_id", "request_id", "query_id", "impression_id",
    "tracking_id", "correlation_id", "client_token",
    # Video & media
    "video_id", "media_id", "media_set", "media_type",
    "play_location", "video_time_position", "video_view_time",
    # Notification
    "notif_type", "alert_id",
    "push_campaign", "email_id", "sms_id",
    # Groups & pages
    "group_id", "page_id", "page_internal", "admin_panel_tab",
    "business_id", "asset_id", "content_id",
    # Ads & commerce
    "ad_id", "campaign_id", "creative_id", "placement_id",
    "audience_id", "boost_id", "promotion_id", "product_id",
    # Messenger
    "messaging_source", "source_id", "alert_message_id",
    "thread_id", "message_id", "mailbox_id",
    # Privacy
    "privacy_source", "privacy_mutation_source", "consent_id",
    "gdpr_consent", "data_policy_version",
    # Legacy & misc
    "sfnsn", "s", "hc", "hc_ref",
    "pn_ref", "aref", "medium", "linkshim", "next",
    "acontext", "paipv", "entrypoint", "fref", "rc",
    "_rdr",
})

_PRESERVE = frozenset({
    "id", "story_fbid", "fbid",
    "set", "type", "theater",
    "av", "v", "locale", "ref", "hc_location",
    "comment_id", "reply_comment_id",
    "notif_id", "notif_t",
    "tab", "sk", "filter", "section",
})


def _extract_facebook_redirect(url: str) -> str | None:
    """Strictly unwrap Facebook Link Shim (/l.php) and warning (/flx/warn) redirects."""
    parsed = _parse_http_url(url)
    if parsed is None:
        return None
    default_port = 80 if parsed.scheme.lower() == "http" else 443
    if parsed.port not in (None, default_port):
        return None
    host = (parsed.hostname or "").lower().rstrip(".")
    path = parsed.path or ""
    is_shim = host in _SHIM_HOSTS and path == "/l.php"
    is_warn = host in _WARN_HOSTS and path in _WARN_PATHS
    if not (is_shim or is_warn):
        return None
    if not parsed.query:
        return None
    # Exact, case-sensitive first `u` parameter (mirrors Android OfflineRedirectCleaner).
    raw_value: str | None = None
    for pair in parsed.query.split("&"):
        key, sep, value = pair.partition("=")
        if key == "u":
            raw_value = value if sep else ""
            break
    if not raw_value:
        return None
    try:
        decoded = urllib.parse.unquote(raw_value, errors="strict")
    except UnicodeDecodeError:
        return None
    if any(ch.isspace() or unicodedata.category(ch).startswith("C") for ch in decoded):
        return None
    target = _parse_http_url(decoded)
    target_host = (target.hostname or "").rstrip(".") if target is not None else ""
    if target is None or not target_host or "." not in target_host:
        return None
    return decoded


class _FacebookCleaner(AggressiveCleaner):
    def clean(self, url: str) -> str:
        unwrapped = _extract_facebook_redirect(url)
        if unwrapped is not None:
            # Return immediately so Facebook parameter rules never strip params from
            # the unwrapped external target; CleanerService.deep_clean runs pass 2.
            return unwrapped
        if "?" not in url:
            return url
        preserve = self._preserve
        tracking = self._tracking

        def decide(key: str, pair: str) -> str | None:
            if key in preserve:
                return pair
            if key in tracking or key.startswith("fb_"):
                return None
            return pair
        return CleanerUtils.filter_query(url, decide)


FacebookCleaner = _FacebookCleaner(
    id="facebook",
    category=CleanerCategory.SOCIAL_MEDIA,
    domains=(
        "facebook.com", "fb.com", "fb.watch", "m.facebook.com",
        "l.facebook.com", "lm.facebook.com", "web.facebook.com",
    ),
    tracking=_TRACKING,
    preserve=_PRESERVE,
)
