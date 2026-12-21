"""Normalization (spec §7), duplicate fingerprints, rule classification, verification labels."""

from __future__ import annotations

import pytest

from tests.conftest import ROOT
from wanger_rapnews.config.loader import load_config
from wanger_rapnews.config.models import ClassificationConfig, DedupConfig
from wanger_rapnews.core.fingerprint import from_signed64, hamming
from wanger_rapnews.enums import Verification
from wanger_rapnews.processing.classify import Classifier
from wanger_rapnews.processing.dedup import fingerprint
from wanger_rapnews.processing.normalize import normalize, tokens
from wanger_rapnews.processing.verification import decide


@pytest.fixture(scope="module")
def classifier() -> Classifier:
    return Classifier(load_config(ROOT / "config").classification)


# ---------------------------------------------------------------- normalize


def test_arabic_letters_and_digits_become_persian_forms() -> None:
    assert normalize("كيك علي") == normalize("کیک علی")
    assert normalize("سال ۱۴۰۳ و ١٤٠٣") == normalize("سال 1403 و 1403")
    assert "1403" in normalize("۱۴۰۳")


def test_tatweel_diacritics_control_and_zwnj() -> None:
    assert normalize("رپـــر") == normalize("رپر")
    assert normalize("مُوسیقی") == normalize("موسیقی")
    assert normalize("می\u200cخواند") == normalize("میخواند")  # ZWNJ ignored for comparison
    assert normalize("می\u200cخواند", zwnj=" ") == "می خواند"
    assert normalize("a\u200bb\u202ec\x07") == "abc"


def test_emoji_and_links_are_dropped_for_comparison() -> None:
    text = "🔥 آلبوم جدید https://t.me/x/1 منتشر شد 🎤 t.me/abc"
    assert normalize(text) == normalize("آلبوم جدید منتشر شد") == "البوم جدید منتشر شد"  # آ → ا
    assert tokens("NEW Album!") == ["new", "album"]


# ---------------------------------------------------------------- duplicates


CFG = DedupConfig()


def test_the_same_text_in_other_letters_has_the_same_hash() -> None:
    a = fingerprint("آلبوم جديد علي منتشر شد 🔥", [], drop=(), cfg=CFG)
    b = fingerprint("آلبوم جدید علی منتشر شد", [], drop=(), cfg=CFG)
    assert a.content_hash == b.content_hash and a.content_hash is not None


def test_media_is_part_of_the_hash() -> None:
    a = fingerprint("کاور", ["U1"], drop=(), cfg=CFG)
    b = fingerprint("کاور", ["U2"], drop=(), cfg=CFG)
    assert a.content_hash != b.content_hash


def test_near_duplicates_have_close_simhashes_and_short_texts_have_none() -> None:
    base = "آلبوم جدید این رپر امشب ساعت ده منتشر می‌شود و دوازده ترک دارد و چند همکاری هم دارد"
    near = base + " منتظر باشید"
    other = "کنسرت بزرگ هیپ هاپ در تهران به دلیل مشکلات فنی لغو شد و بلیت‌ها پس داده می‌شود"
    a, b, c = (fingerprint(t, [], drop=(), cfg=CFG) for t in (base, near, other))
    assert a.simhash is not None and b.simhash is not None and c.simhash is not None
    close = hamming(from_signed64(a.simhash), from_signed64(b.simhash))
    far = hamming(from_signed64(a.simhash), from_signed64(c.simhash))
    assert close < far
    assert fingerprint("خبر کوتاه", [], drop=(), cfg=CFG).simhash is None  # exact match only


# ---------------------------------------------------------------- classification


@pytest.mark.parametrize(
    ("text", "topic"),
    [
        ("خبر درگذشت یک رپر", "death"),
        ("رپر معروف فوت کرد", "death"),
        ("خواننده بازداشت شد", "legal"),
        ("ممنوع‌الخروج شد", "legal"),
        ("ممنوع الخروج شد", "legal"),
        ("اتهام آزار به یک رپر", "accusation"),
        ("در بیمارستان بستری شد", "medical"),
        ("خبر طلاق این رپر", "personal"),
        ("Rapper arrested in LA", "legal"),
        ("He died last night", "death"),
    ],
)
def test_sensitive_topics_are_found(classifier: Classifier, text: str, topic: str) -> None:
    assert topic in classifier.classify(text).sensitive


@pytest.mark.parametrize("text", ["نتیجهٔ فوتبال امشب", "انتخاب تصادفی ترک‌ها", "آلبوم جدید"])
def test_no_false_alarm(classifier: Classifier, text: str) -> None:
    assert not classifier.classify(text).is_sensitive


def test_builtin_sensitive_words_cannot_be_switched_off() -> None:
    empty = Classifier(ClassificationConfig())  # a config without any sensitive topic
    assert "death" in empty.classify("درگذشت خواننده").sensitive
    assert "legal" in empty.classify("بازداشت شد").sensitive


def test_rumor_categories_and_release_meanings(classifier: Classifier) -> None:
    rumor = classifier.classify("شايعه: كنسرت لغو شد")
    assert rumor.rumor and "concert" in rumor.categories
    release = classifier.classify("آهنگ جدید منتشر شد")
    assert "new_release" in release.categories
    assert "release_from_custody" not in release.categories
    custody = classifier.classify("این رپر با وثیقه آزاد شد")
    assert "release_from_custody" in custody.categories
    assert "new_release" not in custody.categories


def test_verification_is_conservative(classifier: Classifier) -> None:
    plain = classifier.classify("آلبوم جدید منتشر شد")
    rumor = classifier.classify("شایعه شده که آلبوم لغو شد")
    hedge = classifier.classify("گفته می‌شود آلبوم لغو شد")
    assert decide(plain, None) is Verification.UNVERIFIED  # default when unsure
    assert decide(rumor, Verification.CONFIRMED) is Verification.RUMOR  # never upgraded
    assert decide(hedge, Verification.CONFIRMED) is Verification.REPORTED
    assert decide(plain, Verification.UNVERIFIED) is Verification.UNVERIFIED
