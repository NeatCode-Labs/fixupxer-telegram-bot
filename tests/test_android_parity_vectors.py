"""Cross-platform Android <-> Bot cleaner parity test vectors (BOT-07)."""
from __future__ import annotations

import pytest

from cleaners import deep_clean


@pytest.mark.parametrize(("url", "expected"), [
    # GeneralTrackingCleaner parity (21 Android keys, wt_, #Echobox=, no aggressive prefixes)
    (
        "https://example.com/news?gad_campaignid=1&srsltid=2&ttclid=3&li_fat_id=4"
        "&rdt_cid=5&wt_mc=6&guccounter=1&mkt_tok=abc&keep=1#Echobox=1700000000",
        "https://example.com/news?keep=1",
    ),
    (
        "https://example.com/article#Echobox=1700000000",
        "https://example.com/article",
    ),
    (
        "https://example.com/page?ref=keep&source=keep&itok=abc&campaign_title=spring"
        "&clk_mode=1&sc_page=2&dm_view=3&cx_tab=4&trkInfo=keep",
        "https://example.com/page?ref=keep&source=keep&itok=abc&campaign_title=spring"
        "&clk_mode=1&sc_page=2&dm_view=3&cx_tab=4&trkInfo=keep",
    ),
    # Netflix: preserve jbv (modal ID), remove trkid and tctx
    (
        "https://www.netflix.com/browse?jbv=80057281&trkid=123&tctx=abc&jb=1&dgs=2",
        "https://www.netflix.com/browse?jbv=80057281&jb=1&dgs=2",
    ),
    # DuckDuckGo: remove t, atb; preserve ia, iax
    (
        "https://duckduckgo.com/?q=fixupxer&ia=web&iax=images&t=ffab&atb=v1&v7-it=1",
        "https://duckduckgo.com/?q=fixupxer&ia=web&iax=images&v7-it=1",
    ),
    # eBay: _trksid, _trkparms, ssspo, sssrc, ssuid, widget_ver, media removed; var/epid kept
    (
        "https://www.ebay.com/itm/123?_trksid=p1&_trkparms=a&ssspo=b&sssrc=c&ssuid=d"
        "&widget_ver=artemis&media=COPY&var=1&epid=2&trksid=keep",
        "https://www.ebay.com/itm/123?var=1&epid=2&trksid=keep",
    ),
    # AliExpress: preserve pvid, pdp_ext_f, sku_id, title, image; remove algo_pvid, pdp_npi, etc.
    (
        "https://www.aliexpress.com/item/1005.html?sku_id=12&pvid=keep&pdp_ext_f=keep"
        "&title=keep&algo_pvid=drop&pdp_npi=drop&ws_ab_test=drop&btsid=drop&curPageLogUid=drop",
        "https://www.aliexpress.com/item/1005.html?sku_id=12&pvid=keep&pdp_ext_f=keep&title=keep",
    ),
    # Pinterest: only 5 Android keys removed; keep cid, dpi, i, w, m, n
    (
        "https://www.pinterest.com/pin/123/?e_t=1&e_t_s=2&e_t_cs=3&ouuid=4&pin_unauth=5&cid=keep&w=800",
        "https://www.pinterest.com/pin/123/?cid=keep&w=800",
    ),
    # Snapchat: only share_id removed; keep locale, attachment_url
    (
        "https://www.snapchat.com/add/user?share_id=drop&locale=en_US&attachment_url=https%3A%2F%2Fa.example",
        "https://www.snapchat.com/add/user?locale=en_US&attachment_url=https%3A%2F%2Fa.example",
    ),
    # Spotify: remove si, dl_branch, dl_mobileapp; keep context, uri, go, nd
    (
        "https://open.spotify.com/track/123?si=drop&dl_branch=1&dl_mobileapp=1&context=keep&uri=keep&go=1&nd=1",
        "https://open.spotify.com/track/123?context=keep&uri=keep&go=1&nd=1",
    ),
    # WhatsApp: remove link_source, link_medium; preserve app_absent
    (
        "https://wa.me/123456?text=hi&app_absent=0&link_source=drop&link_medium=drop",
        "https://wa.me/123456?text=hi&app_absent=0",
    ),
    # Bing: only cvid removed; preserve FORM, qs, pq
    (
        "https://www.bing.com/search?q=kotlin&FORM=QBLH&cvid=drop&qs=n",
        "https://www.bing.com/search?q=kotlin&FORM=QBLH&qs=n",
    ),
    # Medium: only source, sk removed; preserve source_user_id, source_post_link
    (
        "https://medium.com/@u/post?source=drop&sk=drop&source_user_id=keep",
        "https://medium.com/@u/post?source_user_id=keep",
    ),
    # YouTube / YouTube Music: remove is and si; preserve radio, t, list
    (
        "https://music.youtube.com/watch?v=abc&list=PL1&radio=1&si=drop&is=drop&t=30",
        "https://music.youtube.com/watch?v=abc&list=PL1&radio=1&t=30",
    ),
    # Facebook: remove _rdr and fb_* prefix; preserve fbid, ref
    (
        "https://www.facebook.com/photo.php?fbid=123&ref=keep&_rdr=1&fb_custom_track=drop&fb_action_ids=drop",
        "https://www.facebook.com/photo.php?fbid=123&ref=keep",
    ),
    # Reddit: canonicalize /comments/... permalinks with allowed controls and preserve fragment
    (
        "https://www.reddit.com/r/android/comments/abc123/my_post/?context=3&sort=new&opaque_share=drop&ref=drop#comment",
        "https://www.reddit.com/r/android/comments/abc123/my_post/?context=3&sort=new#comment",
    ),
    (
        "https://old.reddit.com/r/android/comments/abc123/my_post/def456/?tl=en&devvitshare=1&utm_source=drop&foo=drop",
        "https://old.reddit.com/r/android/comments/abc123/my_post/def456/?tl=en&devvitshare=1",
    ),
    # Reddit non-permalink route removes ref but preserves unknown functional params
    (
        "https://www.reddit.com/r/android/search?q=kotlin&ref=drop&custom=keep",
        "https://www.reddit.com/r/android/search?q=kotlin&custom=keep",
    ),
    # X/Twitter fxtwitter & vxtwitter canonicalization (including leading-zero default ports)
    (
        "https://fxtwitter.com/user/status/12345?horizon=1&s=20&random=drop#frag",
        "https://fxtwitter.com/user/status/12345?horizon=1#frag",
    ),
    (
        "https://fxtwitter.com:0443/alice/status/123?horizon=1&opaque=drop#media",
        "https://fxtwitter.com:0443/alice/status/123?horizon=1#media",
    ),
    (
        "https://vxtwitter.com/user/status/12345?lang=en&s=20&random=drop#frag",
        "https://vxtwitter.com/user/status/12345?lang=en#frag",
    ),
    (
        "https://vxtwitter.com:0443/alice/status/123?lang=en&opaque=drop#media",
        "https://vxtwitter.com:0443/alice/status/123?lang=en#media",
    ),
])
def test_android_bot_cleaner_parity_vectors(url: str, expected: str) -> None:
    assert deep_clean(url) == expected
    assert deep_clean(expected) == expected
