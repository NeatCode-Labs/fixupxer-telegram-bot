"""Message formatting, MarkdownV2 escaping, and URL prose trimming helpers."""

from __future__ import annotations

import re

# Message divider used in templates
DIVIDER = "───────────────────────"

# Grab every http(s) run of non-space characters; trailing prose punctuation
# ("see https://x.com/foo.") is stripped afterwards by _trim_url_trail.
URL_PATTERN = re.compile(r"https?://\S+")

# Characters that must be stripped from the end of a captured URL because
# they almost always belong to surrounding prose, not the URL itself.
_URL_TRAIL_STRIP = ".,;:!?'\"])}>"


def _trim_url_trail(url: str) -> str:
    """Strip trailing prose punctuation from a captured URL.

    Closing brackets/parens/quotes/dots etc. are stripped, but balanced
    closing parens are kept (e.g. Wikipedia URLs).
    """
    while url and url[-1] in _URL_TRAIL_STRIP:
        if url[-1] == ")" and url.count("(") > url.count(")") - 1:
            break
        url = url[:-1]
    return url


def escape_markdown(text: str) -> str:
    if not text:
        return ""
    # Escape all Telegram MarkdownV2 special characters
    return re.sub(r"([\\_\*\[\]\(\)~`>#+\-=|{}.!])", r"\\\1", text)


def _escape_md_url(url: str) -> str:
    """Escape the two characters that break a MarkdownV2 inline-link URL.

    Without this, URLs containing ')' (e.g. Wikipedia article titles) make
    Telegram reject the whole message with BadRequest.
    """
    return url.replace("\\", "\\\\").replace(")", "\\)")


def _build_message(
    platform: str,
    username: str,
    fixed_url: str,
    clean_url: str | None,
    original_url: str,
    user_text: str = "",
) -> str:
    """Generate the final Telegram message according to platform template, escaping Markdown entities."""
    esc_username = escape_markdown(username)
    esc_divider = escape_markdown(DIVIDER)
    header = f"_Originally posted by {esc_username} on date and time of this message:_"

    if user_text:
        quoted_lines = [f"> {escape_markdown(line)}" for line in user_text.split("\n")]
        quoted_text = "\n".join(quoted_lines)
        header = f"{header}\n\n{quoted_text}"

    if clean_url is None:
        label_fixed = escape_markdown("✅ Cleaned URL")
    else:
        label_fixed = escape_markdown("🔄 Cleaned & converted URL")
    label_clean = escape_markdown("✅ Clean URL (if embed isn't available)")
    label_original = escape_markdown("⛔ Original (dirty) URL")

    fixed_link = f"[{label_fixed}]({_escape_md_url(fixed_url)})"
    clean_link = f"[{label_clean}]({_escape_md_url(clean_url)})" if clean_url else None
    original_link = f"[{label_original}]({_escape_md_url(original_url)})"

    links = [fixed_link]
    if clean_link:
        links.append(clean_link)
    links.append(original_link)
    links_block = "\n".join(links)

    return f"{header}\n\n{esc_divider}\n{links_block}\n{esc_divider}"


def _fits_telegram_message(text: str) -> bool:
    # Conservative: markup also counts here. UTF-16 covers emoji surrogate pairs.
    return len(text.encode("utf-16-le")) // 2 <= 4096
