"""Phase 2: the pure parts of the admins' source commands — the static URL check, the
/addsource arguments, long replies in parts and the argument limit of link commands."""

from __future__ import annotations

from pathlib import Path

import pytest

from wanger_rapnews.bot.notify import REPLY_PART_LIMIT, split_reply
from wanger_rapnews.bot.parsing import LONG_ARGS_CHARS, MAX_ARGS_CHARS, parse_command
from wanger_rapnews.bot.sources import AddRequest, parse_add
from wanger_rapnews.core.telegram_html import utf16_len
from wanger_rapnews.enums import SourceKind
from wanger_rapnews.sources.ssrf import precheck

PORTS = (80, 443)
ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("https://news.example/feed.xml", None),
        ("http://news.example:80/rss", None),
        ("https://xn--mgbh0fb.xn--mgbai9azgqp6j/", None),  # an IDNA host
        ("https://8.8.8.8/feed", None),
        ("https://news.example./feed", None),  # the root dot
        ("http://127.0.0.1/feed", "internal"),
        ("http://[::1]/", "internal"),
        ("http://169.254.169.254/latest/meta-data", "internal"),  # cloud metadata
        ("http://10.0.0.5/", "internal"),
        ("http://192.168.1.1/", "internal"),
        ("http://localhost/", "internal"),
        ("http://router/", "internal"),  # no dot: a name inside a network
        ("http://2130706433/", "internal"),  # 127.0.0.1 as one number
        ("http://0x7f000001/", "internal"),
        ("https://printer.local/", "internal"),
        ("https://user:pw@news.example/", "credentials"),
        ("ftp://news.example/", "scheme"),
        ("javascript:alert(1)", "scheme"),
        ("news.example/feed", "scheme"),
        ("https://news.example:8443/", "port"),
        ("https://exa mple.com/", "malformed"),
        ("https:///path-only", "host"),
    ],
)
def test_precheck(url: str, reason: str | None) -> None:
    assert precheck(url, PORTS) == reason


def test_parse_add() -> None:
    languages = ["fa", "ru"]
    assert parse_add("https://a.example/rss", languages) == AddRequest(
        url="https://a.example/rss", kind=SourceKind.RSS, scene=None, name=None
    )
    assert parse_add("https://a.example/ web ru Рэп Сайт", languages) == AddRequest(
        url="https://a.example/", kind=SourceKind.WEB, scene="ru", name="Рэп Сайт"
    )
    assert parse_add("https://a.example/ RU WEB", languages) == AddRequest(
        url="https://a.example/", kind=SourceKind.WEB, scene="ru", name=None
    )
    # only the words right after the link are options: the name may contain them
    request = parse_add("https://a.example/ Rap fa Web News", languages)
    assert isinstance(request, AddRequest)
    assert (request.kind, request.scene, request.name) == (SourceKind.RSS, None, "Rap fa Web News")
    assert isinstance(parse_add("", languages), str)
    assert parse_add("https://a.example/ de", languages) == AddRequest(
        url="https://a.example/", kind=SourceKind.RSS, scene=None, name="de"
    )


def test_split_reply_keeps_lines_whole() -> None:
    assert split_reply("short") == ["short"]
    lines = [f"<b>{n}</b> " + "خبر " * 30 for n in range(200)]
    text = "\n".join(lines)
    parts = split_reply(text)
    assert len(parts) > 1
    assert all(utf16_len(part) <= REPLY_PART_LIMIT for part in parts)
    assert "\n".join(parts) == text
    assert all(part.count("<b>") == part.count("</b>") for part in parts)
    # one line longer than the limit stays one part (it is never cut inside)
    long_line = "x" * (REPLY_PART_LIMIT + 10)
    assert split_reply(f"a\n{long_line}\nb") == ["a", long_line, "b"]


def test_link_commands_keep_long_arguments() -> None:
    url = "https://news.example/" + "a" * 2100
    name, args = parse_command(f"/addsource {url}") or ("", "")
    assert name == "addsource" and args == url  # whole: refused later as too long
    name, args = parse_command(f"/publish {url} ru") or ("", "")
    assert name == "publish" and args == f"{url} ru"
    _, args = parse_command("/publish " + "a" * 5000) or ("", "")
    assert len(args) == LONG_ARGS_CHARS
    _, args = parse_command("/sources " + "a" * 900) or ("", "")
    assert len(args) == MAX_ARGS_CHARS  # Phase 1's limit for every other command


def test_ai_problem_says_why_there_is_no_ai(tmp_path: Path) -> None:
    from tests.conftest import make_settings
    from wanger_rapnews.config.loader import load_config
    from wanger_rapnews.runtime import ai_problem

    cfg = load_config(ROOT / "config")
    assert ai_problem(make_settings(), cfg) == "WANGER_RAPNEWS_GEMINI_API_KEY is not set"
    assert ai_problem(make_settings(gemini_api_key="test-key"), cfg) is None
    no_prompts = make_settings(gemini_api_key="test-key", prompts_dir=tmp_path)
    assert (ai_problem(no_prompts, cfg) or "").startswith("prompt files missing: ")
    ai = cfg.pipeline.ai.model_copy(update={"provider": "none"})
    off = cfg.model_copy(update={"pipeline": cfg.pipeline.model_copy(update={"ai": ai})})
    assert ai_problem(make_settings(gemini_api_key="test-key"), off) == "ai.provider is none"
