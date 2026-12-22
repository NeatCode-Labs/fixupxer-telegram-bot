"""General fallback cleaner — synchronized with Android GeneralTrackingCleaner.kt.

Removes universal tracking parameters, tracking prefixes, and `#Echobox=` fragments
while preserving unknown parameters and domain-specific functional exceptions.
"""
from __future__ import annotations

from collections.abc import Callable

from ..base import CleanerCategory, CleanerUtils, UrlCleaner

_COMMON_TRACKING = frozenset({
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "utm_id", "utm_name", "utm_reader", "utm_brand", "utm_pubreferrer",
    "utm_swu", "utm_viz_id", "utm_referrer", "utm_social", "utm_social-type",
    "utm_source_platform", "utm_creative_format", "utm_marketing_tactic",
    "fbclid", "gclid", "gclsrc", "gad_source", "dclid", "twclid", "msclkid",
    "gad_campaignid", "srsltid", "ttclid", "li_fat_id", "sccid", "rdt_cid",
    "ef_id", "s_kwcid",
    "yclid", "gbraid", "wbraid", "ko_click_id", "epik", "_ga", "_gl",
    "_hsenc", "_hsmi", "__hssc", "__hstc", "__hsfp", "hsctatracking", "mc_cid", "mc_eid",
    "_openstat", "_ke", "_kx", "__s", "vgo_ee", "rb_clickid", "_bta_tid",
    "_bta_c", "ml_subscriber", "ml_subscriber_hash", "oly_anon_id", "oly_enc_id",
    "vero_conv", "vero_id", "wickedid", "irclickid", "irgwc", "sscid", "zanpid",
    "sharedid", "ranmid", "raneaid", "ransiteid", "shareasale_site_id",
    "shareasale_user_id", "spjobid", "spmailingid", "spreportid", "spuserid",
    "__twitter_impression", "mkt_tok", "sfmc_activityid",
    "guccounter", "guce_referrer", "guce_referrer_sig",
})

# Lowercase prefixes that mark a parameter as tracking regardless of suffix.
_PREFIXES = (
    "pk_", "mtm_", "matomo_", "piwik_", "wt.", "wt_", "itm_", "elq", "xtor", "at_",
)


class _GeneralCleaner(UrlCleaner):
    id = "general"
    category = CleanerCategory.GENERAL

    def matches(self, url: str) -> bool:
        return True  # opt-in everywhere; runs last per priority

    def clean(self, url: str) -> str:
        return self.clean_with_preserved(url, lambda key: False)

    def clean_with_preserved(self, url: str, preserve: Callable[[str], bool]) -> str:
        def decide(key: str, pair: str) -> str | None:
            if preserve(key):
                return pair
            lc = key.lower()
            if lc in _COMMON_TRACKING or any(lc.startswith(p) for p in _PREFIXES):
                return None
            return pair

        # Always run filter_query so it can fix `&-without-?` malformations.
        cleaned = CleanerUtils.filter_query(url, decide)
        # Strip `#Echobox=...` fragment suffix (Android GeneralTrackingCleaner parity).
        before_frag, marker, frag = cleaned.partition("#")
        if marker and frag.startswith("Echobox="):
            return before_frag
        return cleaned


GeneralTrackingCleaner = _GeneralCleaner()
