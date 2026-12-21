from __future__ import annotations

from tests.conftest import DEST_ID, OWNER, SOURCE_ID, Harness


async def test_text_post_is_copied_with_attribution(ready: Harness) -> None:
    h = ready
    await h.deliver(h.u.post(h.source(), 10, text="آلبوم جدید منتشر شد"))
    await h.run()
    sent = h.destination()
    assert len(sent) == 1
    text = sent[0]["text"]
    assert "آلبوم جدید منتشر شد" in text
    assert "📰 منبع: @rap_source" in text
    assert "🔗 پست اصلی: https://t.me/rap_source/10" in text
    assert "@rap_dest" in text
    post = await h.post(SOURCE_ID, 10)
    assert post.processing_status == "published"
    assert DEST_ID in [m["chat"]["id"] for m in sent]
    assert OWNER
