"""Acceptance 3 (register source and destination; one chat never in both roles) and the admin
rules of spec §8 (admins only, «دسترسی ندارید», validated input, Persian replies)."""

from __future__ import annotations

import sqlalchemy as sa

from tests.conftest import ADMIN2, DEST_ID, OWNER, SOURCE2_ID, SOURCE_ID, STRANGER, Harness
from wanger_rapnews.bot.texts import ACCESS_DENIED
from wanger_rapnews.storage.models import Admin, Channel, SourceChannelSettings


async def _channels(h: Harness) -> dict[int, Channel]:
    async with h.rt.db.tx() as repos:
        rows = await repos.session.scalars(sa.select(Channel))
        return {row.chat_id: row for row in rows}


async def test_register_source_and_destination(h: Harness) -> None:
    h.tg.add_channel(SOURCE_ID, "rap_source", "Rap Source")
    h.tg.add_channel(DEST_ID, "rap_dest", "Rap Dest")
    reply = await h.command(OWNER, "/addsourcechannel @rap_source")
    assert reply and "✅ @rap_source به منابع اضافه شد" in reply[0]
    reply = await h.command(OWNER, "/setdestination https://t.me/rap_dest")
    assert reply and "✅ کانال مقصد: @rap_dest" in reply[0]
    channels = await _channels(h)
    assert channels[SOURCE_ID].role == "source"
    assert channels[DEST_ID].role == "destination"
    async with h.rt.db.tx() as repos:
        assert await repos.channels.source_settings(channels[SOURCE_ID].id) is not None
        assert await repos.channels.destination_settings(channels[DEST_ID].id) is not None
    listing = await h.command(OWNER, "/sourceschannels")
    assert "@rap_source" in listing[0]
    shown = await h.command(OWNER, "/destination")
    assert "@rap_dest" in shown[0]


async def test_one_chat_can_never_have_both_roles(ready: Harness) -> None:
    h = ready
    refused = await h.command(OWNER, "/setdestination @rap_source")
    assert refused and refused[0].startswith("⛔️")
    refused = await h.command(OWNER, "/addsourcechannel @rap_dest")
    assert refused and refused[0].startswith("⛔️")
    channels = await _channels(h)
    assert channels[SOURCE_ID].role == "source" and channels[SOURCE_ID].active
    assert channels[DEST_ID].role == "destination" and channels[DEST_ID].active


async def test_a_former_destination_stays_out_of_the_sources(ready: Harness) -> None:
    h = ready
    h.tg.add_channel(SOURCE2_ID, "new_dest", "New Dest")
    assert "✅" in (await h.command(OWNER, "/setdestination @new_dest"))[0]
    channels = await _channels(h)
    assert not channels[DEST_ID].active  # the old destination: inactive, still a destination
    refused = await h.command(OWNER, f"/addsourcechannel {DEST_ID}")
    assert refused[0].startswith("⛔️")


async def test_the_bot_must_be_admin_of_a_source(h: Harness) -> None:
    h.tg.add_channel(SOURCE_ID, "rap_source", "Rap Source", bot_status="member")
    reply = (await h.command(OWNER, "/addsourcechannel @rap_source"))[0]
    assert "✅" in reply and "ادمین این کانال نیست" in reply
    report = (await h.command(OWNER, "/testsourcechannel @rap_source"))[0]
    assert "عضو عادی ❌" in report and "ربات باید ادمین این کانال باشد" in report
    h.tg.add_channel(SOURCE_ID, "rap_source", "Rap Source")  # now an admin
    report = (await h.command(OWNER, "/testsourcechannel @rap_source"))[0]
    assert "ادمین ✅" in report and "✅ آماده" in report


async def test_unknown_or_bad_channel_references(h: Harness) -> None:
    reply = (await h.command(OWNER, "/addsourcechannel not a channel!"))[0]
    assert "معتبر نیست" in reply
    reply = (await h.command(OWNER, "/addsourcechannel @nobody_here"))[0]
    assert reply.startswith("❌") and "پیدا نشد" in reply
    h.tg.add_group(-1005555555555)
    reply = (await h.command(OWNER, "/addsourcechannel -1005555555555"))[0]
    assert "کانال نیست" in reply
    assert await _channels(h) == {}


async def test_strangers_get_access_denied_once(ready: Harness) -> None:
    h = ready
    assert await h.command(STRANGER, "/addsourcechannel @evil") == [ACCESS_DENIED]
    assert await h.command(STRANGER, "/pause") == []  # cooldown: no flood of answers
    async with h.rt.db.tx() as repos:
        assert not await repos.settings.get("publish.paused", False)
    # a stranger's button press is refused too (answered with an alert, nothing changes)
    card = {"message_id": 1, "chat": {"id": STRANGER, "type": "private"}}
    await h.click(STRANGER, "ds:auto_publish", card)
    answers = [p for m, p in h.tg.calls if m == "answerCallbackQuery"]
    assert answers and answers[-1].get("text") == ACCESS_DENIED


async def test_second_admin_and_owner_sync(ready: Harness) -> None:
    h = ready
    replies = await h.command(ADMIN2, "/status")
    assert replies and "وضعیت" in replies[0]
    async with h.rt.db.tx() as repos:
        admins = {a.telegram_id: a.role for a in await repos.session.scalars(sa.select(Admin))}
    assert admins == {OWNER: "owner", ADMIN2: "admin"}


async def test_group_messages_are_ignored(h: Harness) -> None:
    payload = h.u.private(OWNER, "/status")
    payload["message"]["chat"] = {"id": -100777, "type": "supergroup", "title": "g"}
    await h.deliver(payload)
    await h.run()
    assert h.tg.sent(-100777) == []
    assert h.tg.sent(OWNER) == []


async def test_help_and_unknown_command_are_persian(h: Harness) -> None:
    help_text = "\n".join(await h.command(OWNER, "/help"))  # long: sent in parts (split_reply)
    for command in ("/addsourcechannel", "/setdestination", "/pending", "/approve", "/pause",
                    "/resume", "/markdeleted", "/stats", "/test"):  # fmt: skip
        assert command in help_text
    assert "دستور" in (await h.command(OWNER, "/nonsense"))[0]


async def test_source_settings_are_validated(ready: Harness) -> None:
    h = ready
    reply = (await h.command(OWNER, "/sourcesettings @rap_source require_review maybe"))[0]
    assert reply.startswith("❌")
    reply = (await h.command(OWNER, "/sourcesettings @rap_source colour red"))[0]
    assert reply.startswith("❌") and "کلیدهای مجاز" in reply
    reply = (await h.command(OWNER, "/sourcesettings @rap_source require_review on"))[0]
    assert "require_review (بازبینی دستی): روشن" in reply
    async with h.rt.db.tx() as repos:
        row = await repos.session.scalar(sa.select(SourceChannelSettings))
    assert row is not None and row.require_review is True
    reply = (await h.command(OWNER, "/destination cta_text " + "x" * 201))[0]
    assert reply.startswith("❌")
    reply = (await h.command(OWNER, "/destination caption_overflow truncate"))[0]
    assert "کوتاه" in reply or "truncate" in reply


async def test_settings_buttons_change_the_setting(ready: Harness) -> None:
    h = ready
    message = (await h.command(OWNER, "/sourcesettings @rap_source")) and h.tg.sent(OWNER)[-1]
    keyboard = message["reply_markup"]["inline_keyboard"]
    data = next(
        b["callback_data"] for row in keyboard for b in row if b["callback_data"].endswith(
            ":require_review")
    )  # fmt: skip
    await h.click(OWNER, data, message)
    edited = h.tg.messages[OWNER][message["message_id"]]
    assert "require_review (بازبینی دستی): روشن" in edited["text"]


async def test_forwarding_a_channel_post_tells_its_id(h: Harness) -> None:
    origin = {"type": "channel", "chat": {"id": SOURCE2_ID, "type": "channel", "title": "X",
              "username": "x_channel"}, "message_id": 5, "date": 1}  # fmt: skip
    replies = await h.command(OWNER, "", forward_origin=origin)
    assert str(SOURCE2_ID) in replies[0] and "/addsourcechannel" in replies[0]
