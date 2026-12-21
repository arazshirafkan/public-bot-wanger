"""Links (spec §4), entities → HTML, caption and text limits, templates, send plans."""

from __future__ import annotations

import pytest

from tests.conftest import ROOT
from tests.fakes import parse_html, utf16_len
from wanger_rapnews.config.models import PublishConfig, TemplatesConfig
from wanger_rapnews.enums import CaptionOverflow
from wanger_rapnews.ingestion.extract import MediaItem
from wanger_rapnews.ingestion.links import parse_post_link, post_link
from wanger_rapnews.publishing.entities import entities_to_html
from wanger_rapnews.publishing.fit import fit_caption, fit_text, truncate_html, visible_len
from wanger_rapnews.publishing.planner import PlanInput, build_plan
from wanger_rapnews.publishing.render import Attribution, Renderer, TemplateError

# ---------------------------------------------------------------- links


def test_post_links() -> None:
    assert post_link(-1001234567890, "RapNews", 15) == "https://t.me/RapNews/15"
    assert post_link(-1001234567890, None, 15) == "https://t.me/c/1234567890/15"
    assert post_link(-12345, None, 15) is None  # neither public nor a -100 channel id
    assert post_link(-1001234567890, "RapNews", None) is None


@pytest.mark.parametrize(
    ("raw", "username", "chat_id", "message_id"),
    [
        ("https://t.me/rap_source/10", "rap_source", None, 10),
        ("t.me/s/Rap_Source/11?single", "rap_source", None, 11),
        ("https://t.me/c/1234567890/12", None, -1001234567890, 12),
        ("https://t.me/c/1234567890/5/13", None, -1001234567890, 13),  # a topic link
    ],
)
def test_parse_post_link(
    raw: str, username: str | None, chat_id: int | None, message_id: int
) -> None:
    ref = parse_post_link(raw)
    assert ref is not None
    assert (ref.username, ref.chat_id, ref.message_id) == (username, chat_id, message_id)


@pytest.mark.parametrize("raw", ["https://example.com/a/1", "t.me/rap_source", "hello"])
def test_bad_post_links(raw: str) -> None:
    assert parse_post_link(raw) is None


# ---------------------------------------------------------------- entities


def test_entities_use_utf16_offsets_and_escape_text() -> None:
    text = "😀 <b> & رپ"
    entities = [
        {"type": "bold", "offset": 3, "length": 3},
        {"type": "italic", "offset": 0, "length": 2},
    ]
    html = entities_to_html(text, entities)
    assert html == "<i>😀</i> <b>&lt;b&gt;</b> &amp; رپ"
    assert parse_html(html) == text


def test_overlapping_entities_stay_valid_html() -> None:
    text = "abcdef"
    entities = [
        {"type": "bold", "offset": 0, "length": 4},
        {"type": "italic", "offset": 2, "length": 4},
    ]
    html = entities_to_html(text, entities)
    assert parse_html(html) == text


def test_unsafe_links_are_not_kept() -> None:
    html = entities_to_html(
        "click", [{"type": "text_link", "offset": 0, "length": 5, "url": "javascript:alert(1)"}]
    )
    assert "javascript" not in html and parse_html(html) == "click"


# ---------------------------------------------------------------- limits


FOOTER = (
    "📰 منبع: @rap_source\n🔗 پست اصلی: https://t.me/rap_source/1\n📢 اخبار رپ فارسی\n@rap_dest"
)


def test_caption_fits_truncates_or_moves_to_text() -> None:
    body = "خ" * 2000
    fit = fit_caption(
        body,
        FOOTER,
        caption_limit=1024,
        text_limit=4096,
        overflow=CaptionOverflow.SEPARATE_TEXT,
        can_truncate=True,
    )
    assert fit.layout == "separate_text" and FOOTER in fit.caption
    assert visible_len(fit.caption) <= 1024
    assert len(fit.follow_up) == 1 and fit.follow_up[0].endswith(FOOTER)
    fit = fit_caption(
        body,
        FOOTER,
        caption_limit=1024,
        text_limit=4096,
        overflow=CaptionOverflow.TRUNCATE,
        can_truncate=True,
    )
    assert fit.layout == "truncated" and visible_len(fit.caption) <= 1024
    assert fit.caption.endswith(FOOTER) and "…" in fit.caption
    # without a link to the original, a cut text would hide the rest: separate text instead
    fit = fit_caption(
        body,
        FOOTER,
        caption_limit=1024,
        text_limit=4096,
        overflow=CaptionOverflow.TRUNCATE,
        can_truncate=False,
    )
    assert fit.layout == "separate_text"


def test_truncate_html_never_breaks_tags_or_entities() -> None:
    markup = "<b>" + "ab &amp; " * 50 + "</b>"
    cut = truncate_html(markup, 30)
    assert visible_len(cut) <= 30
    parse_html(cut)


def test_text_split_keeps_every_chunk_valid() -> None:
    body = "<b>" + ("کلمه " * 1500) + "</b>"
    chunks = fit_text(body, FOOTER, limit=4096)
    assert len(chunks) >= 2 and chunks[-1].endswith(FOOTER)
    for chunk in chunks:
        assert utf16_len(parse_html(chunk)) <= 4096


# ---------------------------------------------------------------- templates


def _renderer() -> Renderer:
    return Renderer(ROOT / "templates", TemplatesConfig())


def test_template_escapes_every_value() -> None:
    renderer = _renderer()
    body = renderer.body(body_html="متن", headline="<script>x</script>", status_label="تأییدنشده")
    assert "&lt;script&gt;" in body and "📌 وضعیت: تأییدنشده" in body
    footer = renderer.footer(
        Attribution(
            source_username=None,
            source_title="<b>کانال</b>",
            source_url="https://t.me/c/1/2",
            cta_text="CTA & co",
            destination_username="rap_dest",
        )
    )
    assert "📰 منبع: &lt;b&gt;کانال&lt;/b&gt;" in footer and "CTA &amp; co" in footer
    assert "🔗 پست اصلی: https://t.me/c/1/2" in footer and footer.endswith("@rap_dest")


def test_an_attribution_that_could_not_fit_is_refused() -> None:
    renderer = Renderer(ROOT / "templates", TemplatesConfig(attribution_max_chars=50))
    with pytest.raises(TemplateError):
        renderer.footer(
            Attribution(
                source_username="a" * 30,
                source_title="x",
                source_url="https://t.me/" + "a" * 30 + "/1",
                cta_text="📢 اخبار رپ فارسی",
                destination_username="d",
            )
        )


# ---------------------------------------------------------------- plans


def _item(mid: int, kind: str = "photo", *, caption: bool = False, known: bool = True) -> MediaItem:
    return MediaItem(
        message_id=mid,
        type=kind,
        file_id=f"F{mid}",
        file_unique_id=f"U{mid}",
        known=known,
        has_caption=caption,
    )


def _plan(media: list[MediaItem], body: str = "خبر") -> tuple[str, list[str]]:
    plan = build_plan(
        PlanInput(
            chat_id=-1,
            source_chat_id=-2,
            media=media,
            body=body,
            footer=FOOTER,
            head=None,
            preserve_media=True,
            overflow=CaptionOverflow.SEPARATE_TEXT,
            can_truncate=True,
            show_caption_above_media=False,
            link_preview={"is_disabled": True},
        ),
        PublishConfig(),
    )
    return plan.layout, [op.method for op in plan.ops]


def test_plans_by_content() -> None:
    assert _plan([]) == ("text", ["sendMessage"])
    assert _plan([_item(1)]) == ("media", ["sendPhoto"])
    assert _plan([_item(1, "audio")]) == ("media", ["sendAudio"])
    assert _plan([_item(1, "sticker")]) == ("media", ["sendSticker", "sendMessage"])
    assert _plan([_item(1, "hologram", known=False)]) == ("copy", ["copyMessage"])
    assert _plan([_item(1), _item(2, "video", caption=True)]) == ("album", ["sendMediaGroup"])
    assert _plan([_item(1), _item(2, "animation")]) == (
        "copy_album",
        ["copyMessages", "sendMessage"],
    )
    layout, methods = _plan([_item(1)], body="ب" * 3000)
    assert layout == "media" and methods == ["sendPhoto", "sendMessage"]
