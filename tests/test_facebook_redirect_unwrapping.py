"""Regression tests for Facebook Link Shim (/l.php) and warning (/flx/warn) unwrapping."""
from __future__ import annotations

import pytest

import cleaners as cleaner_engine
from cleaners.impl.facebook import FacebookCleaner


def test_real_pcekspert_flx_warn_unwraps_and_strips_nested_fbclid():
    raw = (
        "https://m.facebook.com/flx/warn/"
        "?u=https%3A%2F%2Fdizavikend.hr%2F%3Ffbclid%3DIwZXh0bgNhZW0CMTAAcGRvZgVicmlk"
        "ETA4N1ZUVUdyalhsMkV0UlU2c3J0YwZhcHBfaWQQMjIyMDM5MTc4ODIwMDg5MgABH4EZDlL7OesZ"
        "_2PxjDeE_5tI3J3xyHtKL0afbHQ0pZjnmna1YAQFQ5-rU59T_aem_aJQvswyGqAfuoH6qkR_w2Q"
        "&h=AUBtvqmPExwWzs3EKujufsCSWFYax2zj5qakM4IlHOGvdRRzc8DUQJtH3e4Dokug&cah=2&rwtsid=RbaT9gHLe1Fu6eN1h"
    )
    assert cleaner_engine.deep_clean(raw) == "https://dizavikend.hr/"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "https://l.facebook.com/l.php?u=https%3A%2F%2Fexample.com%2Fpath%3Futm_source%3Dfb&h=AT1",
            "https://example.com/path",
        ),
        (
            "https://lm.facebook.com/l.php?u=https%3A%2F%2Fexample.com%2Fmob%3Ffbclid%3Dabc&h=AT2",
            "https://example.com/mob",
        ),
        (
            "https://facebook.com/flx/warn?u=https%3A%2F%2Fexample.com%2Fa&h=AT3",
            "https://example.com/a",
        ),
        (
            "https://www.facebook.com/flx/warn/?u=https%3A%2F%2Fexample.com%2Fb&h=AT4",
            "https://example.com/b",
        ),
        (
            "https://web.facebook.com/flx/warn/?u=https%3A%2F%2Fexample.com%2Fc%3Fq%3Da+b#frag",
            "https://example.com/c?q=a+b",
        ),
    ],
)
def test_supported_facebook_redirect_wrappers_unwrap(raw: str, expected: str):
    assert cleaner_engine.deep_clean(raw) == expected


def test_unwrapped_external_target_keeps_non_facebook_params_like_s_and_variant():
    # Opus D1: FacebookCleaner must return immediately after unwrap so its own
    # tracking set (which includes `s` and `variant`) never touches the external target.
    raw = (
        "https://m.facebook.com/flx/warn/"
        "?u=https%3A%2F%2Fshop.example%2Fitem%3Fs%3Dlarge%26variant%3Dblue%26fbclid%3Ddropme"
        "&h=AT1"
    )
    assert FacebookCleaner.clean(raw) == "https://shop.example/item?s=large&variant=blue&fbclid=dropme"
    assert cleaner_engine.deep_clean(raw) == "https://shop.example/item?s=large&variant=blue"


@pytest.mark.parametrize(
    "raw",
    [
        # Lookalike / unsupported hosts & wrong paths
        "https://l.facebook.com.evil.com/l.php?u=https%3A%2F%2Fexample.com",
        "https://sub.facebook.com/flx/warn/?u=https%3A%2F%2Fexample.com",
        "https://m.facebook.com/flx/warn/extra?u=https%3A%2F%2Fexample.com",
        "https://m.facebook.com/flx/warnx?u=https%3A%2F%2Fexample.com",
        # Missing, empty, case-mismatched, encoded key
        "https://m.facebook.com/flx/warn/?x=https%3A%2F%2Fexample.com",
        "https://m.facebook.com/flx/warn/?u=",
        "https://m.facebook.com/flx/warn/?U=https%3A%2F%2Fexample.com",
        "https://m.facebook.com/flx/warn/?%75=https%3A%2F%2Fexample.com",
        # Unsafe first duplicate cannot be bypassed by second valid u=
        "https://m.facebook.com/flx/warn/?u=javascript%3Aalert%281%29&u=https%3A%2F%2Fexample.com",
        # Double-encoded, non-http, relative, userinfo, whitespace, bad port, bare host
        "https://m.facebook.com/flx/warn/?u=https%253A%252F%252Fexample.com",
        "https://m.facebook.com/flx/warn/?u=javascript%3Aalert%281%29",
        "https://m.facebook.com/flx/warn/?u=%2Frelative",
        "https://m.facebook.com/flx/warn/?u=https%3A%2F%2Ftrusted.com%40evil.com%2F",
        "https://m.facebook.com/flx/warn/?u=https%3A%2F%2Fexample.com%2Fbad%20space",
        "https://m.facebook.com/flx/warn/?u=%20https%3A%2F%2Fexample.com",
        "https://m.facebook.com/flx/warn/?u=https%3A%2F%2Fexample.com%3A0%2F",
        "https://m.facebook.com/flx/warn/?u=https%3A%2F%2Flocalhost%2F",
        "https://m.facebook.com/flx/warn/?u=https%3A%2F%2Flocalhost.%2F",
        "https://m.facebook.com/flx/warn/?u=https%3A%2F%2Fexample.com%2Fbad%C2%A0nbsp",
        "https://m.facebook.com/flx/warn/?u=https%3A%2F%2Fexample.com%2Fbad%C2%81ctrl",
    ],
)
def test_unsafe_or_malformed_facebook_wrappers_stay_wrapped(raw: str):
    assert FacebookCleaner.clean(raw) == raw
