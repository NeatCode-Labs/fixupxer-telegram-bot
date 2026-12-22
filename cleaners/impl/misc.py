"""Lightweight cleaners synchronized with Android ParameterRuleCatalog.kt (plus bot-only sites).

Unknown and functional parameters are preserved; only documented tracking keys are removed.
"""
from __future__ import annotations

from collections.abc import Sequence

from ..base import CleanerCategory, CleanerUtils, UrlCleaner


class _DomainBlocklistCleaner(UrlCleaner):
    """Match by domain set; remove any param in `tracking` unless in `preserve`; keep the rest."""

    def __init__(
        self,
        id: str,
        category: CleanerCategory,
        domains: Sequence[str],
        tracking: Sequence[str],
        preserve: Sequence[str] = (),
    ) -> None:
        self.id = id
        self.category = category
        self._domains = tuple(d.lower() for d in domains)
        self._tracking = frozenset(tracking)
        self._preserve = frozenset(preserve)

    def matches(self, url: str) -> bool:
        return CleanerUtils.host_matches(url, self._domains)

    def preserves_query_key(self, url: str, key: str) -> bool:
        return key in self._preserve

    def clean(self, url: str) -> str:
        if "?" not in url:
            return url
        tracking = self._tracking
        preserve = self._preserve

        def decide(key: str, pair: str) -> str | None:
            if key in preserve:
                return pair
            if key in tracking:
                return None
            return pair
        return CleanerUtils.filter_query(url, decide)


PinterestCleaner = _DomainBlocklistCleaner(
    id="pinterest",
    category=CleanerCategory.SOCIAL_MEDIA,
    domains=("pinterest.com", "pin.it"),
    tracking=("e_t", "e_t_s", "e_t_cs", "ouuid", "pin_unauth"),
)

SnapchatCleaner = _DomainBlocklistCleaner(
    id="snapchat",
    category=CleanerCategory.SOCIAL_MEDIA,
    domains=("snapchat.com", "snap.com"),
    tracking=("share_id",),
)

DiscordCleaner = _DomainBlocklistCleaner(
    id="discord",
    category=CleanerCategory.SOCIAL_MEDIA,
    domains=("discord.com", "discord.gg"),
    tracking=("utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content"),
)

TelegramWebCleaner = _DomainBlocklistCleaner(
    id="telegram_web",
    category=CleanerCategory.SOCIAL_MEDIA,
    domains=("t.me", "telegram.me"),
    tracking=("tgme",),  # leave start/startgroup/game/voicechat alone (they're functional)
)

WhatsAppCleaner = _DomainBlocklistCleaner(
    id="whatsapp",
    category=CleanerCategory.SOCIAL_MEDIA,
    domains=("wa.me", "whatsapp.com", "api.whatsapp.com"),
    tracking=("link_source", "link_medium"),
)

TwitchCleaner = _DomainBlocklistCleaner(
    id="twitch",
    category=CleanerCategory.VIDEO_PLATFORMS,
    domains=("twitch.tv",),
    tracking=("tt_medium", "tt_content"),
)

NetflixCleaner = _DomainBlocklistCleaner(
    id="netflix",
    category=CleanerCategory.VIDEO_PLATFORMS,
    domains=("netflix.com",),
    tracking=("trkid", "tctx"),
)

SpotifyCleaner = _DomainBlocklistCleaner(
    id="spotify",
    category=CleanerCategory.OTHER,
    domains=("spotify.com", "open.spotify.com", "spotify.link"),
    tracking=("si", "dl_branch", "dl_mobileapp"),
    preserve=("context", "uri"),
)

GitHubCleaner = _DomainBlocklistCleaner(
    id="github",
    category=CleanerCategory.OTHER,
    domains=("github.com",),
    tracking=("email_token", "email_source"),
)

StackOverflowCleaner = _DomainBlocklistCleaner(
    id="stackoverflow",
    category=CleanerCategory.OTHER,
    domains=("stackoverflow.com", "stackexchange.com"),
    tracking=("rq", "rv", "lq", "md"),
)

EbayCleaner = _DomainBlocklistCleaner(
    id="ebay",
    category=CleanerCategory.E_COMMERCE,
    domains=("ebay.com", "ebay.co.uk", "ebay.de"),
    tracking=(
        "mkevt", "mkcid", "mkrid", "campid", "customid", "toolid", "ssspo",
        "sssrc", "ssuid", "widget_ver", "media", "_trkparms", "_trksid",
    ),
    preserve=("var", "selected", "hash", "epid"),
)

ShopifyCleaner = _DomainBlocklistCleaner(
    id="shopify",
    category=CleanerCategory.E_COMMERCE,
    domains=("myshopify.com",),
    tracking=(
        "omnisendContactID", "sca_ref", "mc_cid", "mc_eid",
        "_pos", "_sid", "_ss", "_s", "_shopify_s",
        "_shopify_sa_t", "_shopify_sa_p", "_shopify_y", "cart_sig",
    ),
)

AliExpressCleaner = _DomainBlocklistCleaner(
    id="aliexpress",
    category=CleanerCategory.E_COMMERCE,
    domains=("aliexpress.com", "aliexpress.us", "ae.aliexpress.com"),
    tracking=(
        "spm", "srcSns", "businessType", "templateKey", "aff_fcid", "aff_fsk",
        "aff_platform", "aff_trace_key", "terminal_id", "afSmartRedirect",
        "utparam-url", "pdp_npi", "afTraceInfo", "algo_pvid",
        "algo_exp_id", "algo_expid", "curPageLogUid", "scm", "scm_id",
        "scm-url", "utparam", "aff_short_key", "aff_request_id", "gps-id",
        "ws_ab_test", "btsid", "mall_affr",
    ),
    preserve=("sku_id", "currency", "language", "gatewayAdapt"),
)

BingCleaner = _DomainBlocklistCleaner(
    id="bing",
    category=CleanerCategory.SEARCH_ENGINES,
    domains=("bing.com",),
    tracking=("cvid",),
)

DuckDuckGoCleaner = _DomainBlocklistCleaner(
    id="duckduckgo",
    category=CleanerCategory.SEARCH_ENGINES,
    domains=("duckduckgo.com",),
    tracking=("t", "atb"),
)

MediumCleaner = _DomainBlocklistCleaner(
    id="medium",
    category=CleanerCategory.NEWS_MEDIA,
    domains=("medium.com",),
    tracking=("source", "sk"),
)

ALL_MISC = (
    PinterestCleaner, SnapchatCleaner, DiscordCleaner, TelegramWebCleaner,
    WhatsAppCleaner, TwitchCleaner, NetflixCleaner, SpotifyCleaner,
    GitHubCleaner, StackOverflowCleaner, EbayCleaner, ShopifyCleaner,
    AliExpressCleaner, BingCleaner, DuckDuckGoCleaner, MediumCleaner,
)
