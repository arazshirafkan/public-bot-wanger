"""Review cards, buttons, edits and admin commands, through the real inbox."""

from __future__ import annotations

from itertools import count
from typing import Any

import pytest
import sqlalchemy as sa

from wanger_gaming.db.tables import BaseTextRow, NameGlossary, ReviewRequest, TelegramUpdate
from wanger_gaming.domain.admin_settings import AdminState, apply

from .conftest import NOW, Harness, make_config, real_config
from .fake_ai import FakeAI
from .samples import DRAFT, SOURCE_TITLE, TRANSLATIONS
from .test_multilingual import again, item, news, queue, rows, with_languages

OWNER = 1111
STRANGER = 6666
UPDATE_IDS = count(1)
SENSITIVE = {**DRAFT, "event_type": "legal"}
EDITED = (
    "Fable slips to February 2027\nPlayground Games needs more time for Fable, the studio says."
)
EDITED_FA = ("عرضهٔ Fable به فوریهٔ ۲۰۲۷ رفت", "استودیوی Playground Games می‌گوید برای Fable به زمان بیشتری نیاز دارد.")  # fmt: skip
EDITED_RU = ("Fable перенесли на февраль 2027 года", "Студия Playground Games говорит, что ей нужно больше времени на Fable.")  # fmt: skip


def person(user: int) -> dict[str, Any]:
    return {"id": user, "is_bot": False, "first_name": "x"}


def write(h: Harness, text: str, user: int = OWNER, reply_to: int | None = None) -> None:
    message: dict[str, Any] = {
        "message_id": 5,
        "date": int(NOW.timestamp()),
        "chat": {"id": user, "type": "private"},
        "from": person(user),
        "text": text,
    }
    if reply_to is not None:
        chat = {"id": user, "type": "private"}
        message["reply_to_message"] = {"message_id": reply_to, "date": 1, "chat": chat}
    h.telegram.updates.append({"update_id": next(UPDATE_IDS), "message": message})


def tap(h: Harness, data: str, user: int = OWNER) -> None:
    query = {"id": "q", "from": person(user), "data": data}
    h.telegram.updates.append({"update_id": next(UPDATE_IDS), "callback_query": query})


def private(h: Harness, user: int = OWNER) -> list[dict[str, Any]]:
    return [p for p in h.telegram.sent() if p["chat_id"] == user]


def channel(h: Harness) -> list[str]:
    return [p["text"] for p in h.telegram.sent() if p["chat_id"] == -1001234567890]


async def ask(h: Harness, text: str) -> str:
    """One command, answered in the next run."""
    write(h, text)
    await again(h, minutes=1)
    return str(private(h)[-1]["text"])


@pytest.fixture
async def h(harness: Harness) -> Harness:
    harness.config = make_config(max_posts_per_run=20)
    harness.owner_id = OWNER
    harness.ai = FakeAI()
    harness.ai.drafts["Fable delayed"] = dict(SENSITIVE)
    harness.ai.translations[SOURCE_TITLE] = dict(TRANSLATIONS)
    harness.ai.translations["Fable slips to February 2027"] = {"fa": EDITED_FA, "ru": EDITED_RU}
    with_languages(harness, "fa", "en", "ru")
    await harness.run()
    return harness


# ------------------------------------------------------------------ cards and decisions


async def test_the_card_shows_everything_the_owner_needs(h: Harness) -> None:
    await news(h)
    (card,) = private(h)
    text = card["text"]
    assert "حساس — حقوقی" in text and SOURCE_TITLE in text
    assert 'href="https://platform.example/blog/fable"' in text
    assert "📌 Status: Official" in text and "فارسی، English، Русский" in text
    labels = [b["text"] for row in card["reply_markup"]["inline_keyboard"] for b in row]
    assert labels == ["✅ تأیید", "📤 انتشار فوری", "✏️ ویرایش", "❌ رد"]
    await again(h)
    assert len(private(h)) == 1 and channel(h) == []  # one card, nothing published


async def test_approve_translates_and_publishes_every_language(h: Harness) -> None:
    await news(h)
    tap(h, f"rv:a:{(await item(h)).id}")
    await again(h, minutes=1)
    assert len(channel(h)) == 3
    found = await item(h)
    assert found.status == "published" and found.approved_by == OWNER
    assert {r.status for r in await rows(h, ReviewRequest)} == {"closed"}
    assert any(m == "editMessageReplyMarkup" for m, _ in h.telegram.calls)
    tap(h, f"rv:a:{found.id}")  # a second tap changes nothing
    await again(h, minutes=1)
    assert len(channel(h)) == 3


async def test_reject_and_publish_now(h: Harness) -> None:
    await news(h)
    number = (await item(h)).id
    assert "رد شد" in await ask(h, f"/reject {number}")
    assert (await item(h)).status == "rejected" and channel(h) == []
    assert "منتظر تصمیم نیست" in await ask(h, f"/publish {number}")


async def test_strangers_get_no_answer_and_nothing_is_stored(h: Harness) -> None:
    await news(h)
    number = (await item(h)).id
    calls = len(h.telegram.calls)
    write(h, "/start my secret text", user=STRANGER)
    tap(h, f"rv:p:{number}", user=STRANGER)
    await again(h, minutes=1)
    assert private(h, STRANGER) == [] and channel(h) == []
    assert not any(m == "answerCallbackQuery" for m, _ in h.telegram.calls[calls:])
    assert (await item(h)).status == "pending_review"
    async with h.repos() as repos:
        stored = (await repos.session.scalars(sa.select(TelegramUpdate))).all()
    assert len(stored) == 2 and all(set(u.payload) == {"update_id"} for u in stored)


async def test_a_waiting_item_expires(h: Harness) -> None:
    await news(h)
    number = (await item(h)).id
    await again(h, hours=7)
    assert (await item(h)).status == "expired"
    assert "منتظر تصمیم نیست" in await ask(h, f"/approve {number}")


# ------------------------------------------------------------------ edits


async def edit(h: Harness, number: int, text: str) -> None:
    tap(h, f"rv:e:{number}")
    await again(h, minutes=1)
    prompt = next(r for r in await rows(h, ReviewRequest) if r.kind == "edit_prompt")
    write(h, text, reply_to=prompt.message_id)
    await again(h, minutes=1)


async def test_an_edit_reaches_every_language(h: Harness) -> None:
    await news(h)
    number = (await item(h)).id
    await edit(h, number, EDITED)
    assert channel(h) == []  # it still needs an approval, on a new card
    assert "ویرایش انسانی" in private(h)[-1]["text"] and "slips" in private(h)[-1]["text"]
    await ask(h, f"/approve {number}")
    posts = channel(h)
    assert len(posts) == 3
    for title in ("Fable slips to February 2027", EDITED_FA[0], EDITED_RU[0]):
        assert any(title in p for p in posts), title
    assert not any("delayed" in p for p in posts)


async def test_editing_a_queued_item_takes_it_out_of_every_queue(h: Harness) -> None:
    assert h.ai is not None
    h.ai.drafts["Fable delayed"] = dict(DRAFT)  # not sensitive: queued at once
    h.config = make_config(max_posts_per_run=0)
    with_languages(h, "fa", "en", "ru")
    await news(h)
    assert {s for s, _ in (await queue(h)).values()} == {"ready"}
    number = (await item(h)).id
    h.config = make_config(max_posts_per_run=20)
    with_languages(h, "fa", "en", "ru")
    await edit(h, number, EDITED)
    assert channel(h) == [] and await queue(h) == {}
    tap(h, f"rv:p:{number}")
    await again(h, minutes=1)
    assert len(channel(h)) == 3 and not any(TRANSLATIONS["fa"][0] in p for p in channel(h))


async def test_no_edit_after_a_language_has_the_item(h: Harness) -> None:
    assert h.ai is not None
    h.ai.drafts["Fable delayed"] = dict(DRAFT)
    h.ai.silent = {"ru"}
    await news(h)
    assert len(channel(h)) == 2
    number = (await item(h)).id
    assert "ویرایش دیگر به همه نمی‌رسد" in await ask(h, f"/edit {number}")
    assert (await queue(h))["ru"][0] == "translate"  # nothing was lost
    assert "متوقف" in await ask(h, f"/reject {number}")
    assert (await queue(h))["ru"] == ("rejected", "by_admin")
    assert (await item(h)).status == "published"


@pytest.mark.parametrize(
    ("text", "answer"),
    [
        ("عرضهٔ Fable عقب افتاد\nاستودیو به زمان بیشتری نیاز دارد.", "باید انگلیسی باشد"),
        ("Only a title", "حداقل یک خط متن"),
        ("Fable slips\nRead more at https://x.example/a", "لینک"),
    ],
)
async def test_an_unusable_edit_is_explained(h: Harness, text: str, answer: str) -> None:
    await news(h)
    await edit(h, (await item(h)).id, text)
    assert answer in private(h)[-1]["text"]
    assert len(await rows(h, BaseTextRow)) == 1


async def test_a_rumour_cannot_be_approved_or_edited_into_a_fact(h: Harness) -> None:
    assert h.ai is not None
    h.ai.drafts["Fable delayed"] = {**DRAFT, "rumor": True}  # the text itself has no doubt
    await news(h)
    found = await item(h)
    assert (found.status, found.certainty) == ("pending_review", "rumor")
    assert "شایعه" in await ask(h, f"/approve {found.id}")
    assert (await item(h)).status == "pending_review"
    await edit(h, found.id, EDITED)
    assert "شایعه" in private(h)[-1]["text"] and len(await rows(h, BaseTextRow)) == 1
    prompt = [r for r in await rows(h, ReviewRequest) if r.kind == "edit_prompt"][-1]
    write(h, "Fable is reportedly delayed\nThe game may slip, a leak says.", reply_to=prompt.message_id)  # fmt: skip
    await again(h, minutes=1)
    await ask(h, f"/approve {found.id}")
    (post,) = channel(h)  # English; the fake AI has no translation of this text
    assert post.split("\n")[1].startswith("🕵️") and "📌 Status: Rumor" in post


# ------------------------------------------------------------------ commands


async def test_languages_and_lang(h: Harness) -> None:
    await news(h)
    text = await ask(h, "/languages")
    assert "✅ <code>fa</code> فارسی — فعال" in text and "⏹ <code>de</code>" in text
    assert "روشن شد" in await ask(h, "/lang on de")
    assert "خاموش شد" in await ask(h, "/lang off fa")
    assert "نیست" in await ask(h, "/lang on xx")
    await ask(h, f"/approve {(await item(h)).id}")
    assert sorted(p.split("(")[1][:2] for p in channel(h)) == ["de", "en", "ru"]
    text = await ask(h, "/languages")
    assert "✅ <code>de</code> Deutsch — فعال\n   منتشرشده ۱" in text


async def test_game_and_releases(h: Harness) -> None:
    assert h.ai is not None
    h.ai.drafts["Fable delayed"] = dict(DRAFT)
    await news(h)
    text = await ask(h, "/game fable")
    assert SOURCE_TITLE in text and "انتشار بازی: ۱۸ فوریهٔ ۲۰۲۷" in text and "تأخیر" in text
    assert "ذخیره نشده" in await ask(h, "/game nosuchgame")
    assert "ذخیره نشده" in await ask(h, "/game 100%")
    releases = await ask(h, "/releases")
    assert "۱۸ فوریهٔ ۲۰۲۷ — <b>Fable</b> · PS5" in releases


async def test_pause_settings_and_the_rest(h: Harness) -> None:
    assert h.ai is not None
    h.ai.drafts["Fable delayed"] = dict(DRAFT)
    assert "متوقف شد" in await ask(h, "/pause")
    await news(h)
    assert channel(h) == []
    await ask(h, "/resume")
    assert len(channel(h)) == 3  # it applies from the same run on
    assert "بین 50 و 100" in await ask(h, "/settings min_confidence 20")
    assert "نیمه‌خودکار" not in await ask(h, "/settings mode semi")
    assert "✏️" in await ask(h, "/settings")
    assert "خاموش شد" in await ask(h, "/sources off test-games")
    for command in ("/help", "/status", "/pending", "/stats", "/ai", "/channel", "/names"):
        answer = await ask(h, command)
        assert len(answer) > 20 and "دستور ناشناخته" not in answer, command
    assert "دستور ناشناخته" in await ask(h, "/standings")


async def test_a_name_is_used_only_after_the_owner_verifies_it(h: Harness) -> None:
    async with h.repos() as repos:
        names = (await repos.session.scalars(sa.select(NameGlossary))).all()
    assert names and not any(n.verified for n in names)
    first = names[0]
    assert "تأیید شد" in await ask(h, f"/name {first.id} نام درست")
    await again(h)  # seeding again does not undo it
    async with h.repos() as repos:
        row = await repos.session.get(NameGlossary, first.id)
        verified = await repos.glossary.verified()
    assert row is not None and (row.verified, row.local_name) == (True, "نام درست")
    assert [v.id for v in verified] == [first.id]


def test_admin_settings_never_loosen_safety() -> None:
    state = AdminState.of(
        {
            "admin.overrides": {"min_confidence": 10, "mode": "auto", "unknown": 1},
            "admin.languages": {"de": True, "fa": False},
            "admin.sources_off": ["ign"],
        }
    )
    assert state.overrides == {"mode": "auto"}
    config = apply(real_config(), state)
    assert config.editorial.auto_publish.min_confidence >= 50
    assert "de" in config.languages.enabled and "fa" not in config.languages.enabled
