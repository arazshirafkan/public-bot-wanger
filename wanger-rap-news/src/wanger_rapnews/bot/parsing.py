"""Admin input parsing and validation (spec §8: every input is validated). Pure."""

from __future__ import annotations

import re

from wanger_rapnews.core.chatref import ChatRef, ChatRefError

_COMMAND = re.compile(r"^/([A-Za-z0-9_]{1,32})(?:@([A-Za-z0-9_]{3,64}))?(?:\s+(.*))?$", re.S)
MAX_ARGS_CHARS = 500
#: Phase 2: a command whose argument is a link keeps more, so a link up to the URL limit
#: (2048) arrives whole and a longer one is refused as too long, never cut into another link
LONG_ARGS_CHARS = 2400
#: D-58: /release … url; D-62: /addterm [language] term = form | note (its own limits, never cut)
LONG_ARGS_COMMANDS = frozenset({"addsource", "publish", "release", "addterm"})
#: Phase 5: /correct carries a whole corrected text, which is never cut: a Telegram message has
#: at most 4096 characters, and CorrectionService refuses one over corrections.max_text_chars
TEXT_ARGS_CHARS = 4096
TEXT_ARGS_COMMANDS = frozenset({"correct"})


def parse_command(text: str) -> tuple[str, str] | None:
    """``/name@bot args`` → (name, args). None when the text is not a command."""
    match = _COMMAND.match(text.strip())
    if match is None:
        return None
    name = match.group(1).lower()
    limit = LONG_ARGS_CHARS if name in LONG_ARGS_COMMANDS else MAX_ARGS_CHARS
    if name in TEXT_ARGS_COMMANDS:
        limit = TEXT_ARGS_CHARS
    args = (match.group(3) or "").strip()[:limit]
    return name, args


def split_args(args: str, limit: int) -> list[str]:
    """At most ``limit`` parts; the last one keeps the rest (a CTA text may have spaces)."""
    parts = args.split(maxsplit=limit - 1) if args else []
    return parts


def chat_ref(raw: str) -> ChatRef | str:
    """A channel reference or a Persian error message."""
    if not raw:
        return (
            "نام کاربری یا شناسهٔ کانال را بنویسید، مثل <code>@channel</code> یا <code>-100…</code>"
        )
    try:
        return ChatRef.parse(raw.split()[0])
    except ChatRefError:
        return (
            "نام کاربری یا شناسهٔ کانال معتبر نیست. نمونه: <code>@channel</code>، "
            "<code>https://t.me/channel</code> یا شناسهٔ عددی <code>-1001234567890</code>"
        )
