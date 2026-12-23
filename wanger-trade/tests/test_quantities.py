"""Numbers with their unit, sign and scale, in several languages and scripts."""

from __future__ import annotations

from decimal import Decimal

import pytest

from wanger_trade.domain import quantities as q


def one(text: str, language: str) -> q.Quantity:
    found = [n for line in q.read(text, language) for n in line.quantities]
    assert len(found) == 1, (text, found)
    return found[0]


@pytest.mark.parametrize(
    ("language", "text"),
    [
        ("en", "$1.25 billion"),
        ("en", "$1,250 million"),
        ("en", "$1.25bn"),
        ("fa", "۱٫۲۵ میلیارد دلار"),
        ("fa", "۱۲۵۰ میلیون دلار"),
        ("fa", "١٫٢٥ میلیارد دلار"),  # Arabic digits
        ("fa", "۱ میلیارد و ۲۵۰ میلیون دلار"),
        ("de", "1,25 Milliarden Dollar"),
        ("de", "1.250 Millionen Dollar"),
        ("ru", "1 250 млн долларов"),
        ("ru", "1,25 млрд долларов"),
        ("fr", "1,25 milliard de dollars"),
        ("zh", "12.5亿美元"),
        ("tr", "1,25 milyar dolar"),
        ("es", "1.250 millones de dólares"),
    ],
)
def test_the_same_amount_in_every_language(language: str, text: str) -> None:
    amount = one(text, language)
    reference = one("$1.25 billion", "en")
    assert amount.same_value(reference), (text, amount)
    assert amount.same_unit(reference), (text, amount)


def test_scale_unit_and_sign_are_told_apart() -> None:
    million, billion = one("$5 million", "en"), one("$5 billion", "en")
    assert not million.same_value(billion) and million.mantissa == billion.mantissa
    percent, points, bps = one("25%", "en"), one("25 percentage points", "en"), one("25 bps", "en")
    assert (percent.unit, points.unit, bps.unit) == (q.PERCENT, q.POINTS, q.BPS)
    assert not percent.same_unit(bps) and not points.same_unit(percent)
    assert one("-0.2%", "en").sign < 0 and one("−0.2%", "en").sign < 0
    assert one("-۰٫۲٪", "fa").sign < 0 and one("0.2%", "en").sign == 0
    assert one("۲۵ واحد پایه", "fa").same_unit(bps)
    assert one("۰٫۵ واحد درصد", "fa").unit == q.POINTS


def test_a_range_shares_its_unit_and_a_hyphen_is_no_minus() -> None:
    line = q.read_line("rates stay at 3.50%-3.75%", "en")
    assert [(n.mantissa, n.unit, n.sign) for n in line.quantities] == [
        (Decimal("3.50"), q.PERCENT, 0),
        (Decimal("3.75"), q.PERCENT, 0),
    ]


def test_an_unknown_notation_is_an_error_not_a_guess() -> None:
    with pytest.raises(q.UnknownNotation):
        q.read("1.250", "xx")
