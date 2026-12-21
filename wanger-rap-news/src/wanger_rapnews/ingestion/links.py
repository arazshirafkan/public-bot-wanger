"""Links to channel posts (spec §4). Pure.

- public channel: ``https://t.me/<username>/<id>``
- private channel: ``https://t.me/c/<chat_id without -100>/<id>`` (opens for its members only)
- neither possible → None, and the post is attributed by the channel's name.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_USERNAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
_PUBLIC = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/(?:s/)?"
    r"([A-Za-z][A-Za-z0-9_]{3,31})/(\d{1,12})/?(?:[?#].*)?$"
)
_PRIVATE = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/c/"
    r"(\d{1,16})/(?:\d{1,12}/)?(\d{1,12})/?(?:[?#].*)?$"
)


def post_link(chat_id: int, username: str | None, message_id: int | None) -> str | None:
    if message_id is None or message_id <= 0:
        return None
    if username and _USERNAME.match(username):
        return f"https://t.me/{username}/{message_id}"
    text = str(chat_id)
    if text.startswith("-100") and text[4:].isdigit():
        return f"https://t.me/c/{text[4:]}/{message_id}"
    return None


@dataclass(frozen=True, slots=True)
class PostLinkRef:
    """A parsed post link: a public username or a private chat id, and the message id."""

    message_id: int
    username: str | None = None  # lower-case
    chat_id: int | None = None


def parse_post_link(raw: str) -> PostLinkRef | None:
    text = raw.strip()
    match = _PUBLIC.match(text)
    if match:
        username = match.group(1)
        if username.lower() == "c":
            return None
        return PostLinkRef(message_id=int(match.group(2)), username=username.lower())
    match = _PRIVATE.match(text)
    if match:
        return PostLinkRef(message_id=int(match.group(2)), chat_id=int(f"-100{match.group(1)}"))
    return None
