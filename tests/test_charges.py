"""Charges against hand-computed examples, including every STT change date."""
import datetime as dt

import pytest

from fno_paper import exercise_stt, futures_charges, option_charges, rate_on
from fno_paper.charges import OPTION_STT_SALE

D = dt.date
PREMIUM = 10_000.0          # Rs 10,000 of option premium (price x quantity)


def approx(x):
    return pytest.approx(x, abs=1e-6)


def test_rate_table_lookup():
    assert rate_on(OPTION_STT_SALE, D(2023, 3, 31)) == 0.0005
    assert rate_on(OPTION_STT_SALE, D(2023, 4, 1)) == 0.000625
    assert rate_on(OPTION_STT_SALE, D(2024, 9, 30)) == 0.000625
    assert rate_on(OPTION_STT_SALE, D(2024, 10, 1)) == 0.001
    assert rate_on(OPTION_STT_SALE, D(2026, 3, 31)) == 0.001
    assert rate_on(OPTION_STT_SALE, D(2026, 4, 1)) == 0.0015


def test_option_sell_before_april_2023():
    # STT 0.05% = 5.00; NSE 0.053% = 5.30; SEBI 0.01; GST 18% of (20 + 5.30 + 0.01) = 4.5558
    c = option_charges(D(2023, 3, 15), "sell", PREMIUM)
    assert (c.stt, c.exchange, c.sebi, c.stamp) == (approx(5.0), approx(5.3), approx(0.01), 0.0)
    assert c.gst == approx(4.5558)
    assert c.total == approx(34.8658)


def test_option_sell_from_april_2023():
    c = option_charges(D(2023, 4, 1), "sell", PREMIUM)
    assert c.stt == approx(6.25) and c.exchange == approx(5.05)
    assert c.total == approx(20 + 6.25 + 5.05 + 0.01 + 0.18 * 25.06)


def test_option_sell_from_october_2024():
    c = option_charges(D(2024, 10, 1), "sell", PREMIUM)
    assert c.stt == approx(10.0) and c.exchange == approx(3.553)
    assert c.total == approx(37.80434)


def test_option_sell_from_april_2026():
    before = option_charges(D(2026, 3, 31), "sell", PREMIUM)
    after = option_charges(D(2026, 4, 1), "sell", PREMIUM)
    assert before.stt == approx(10.0) and after.stt == approx(15.0)
    assert after.total - before.total == approx(5.0)
    assert after.total == approx(42.80434)


def test_option_buy_pays_stamp_not_stt():
    c = option_charges(D(2024, 10, 1), "buy", PREMIUM)
    assert c.stt == 0.0 and c.stamp == approx(0.30)
    assert c.total == approx(20 + 3.553 + 0.01 + 0.30 + 0.18 * 23.563)


def test_bse_option_zero_brokerage():
    c = option_charges(D(2026, 6, 1), "sell", PREMIUM, exchange="BSE", brokerage=0.0)
    assert c.brokerage == 0.0 and c.exchange == approx(3.25)
    assert c.gst == approx(0.18 * 3.26)
    assert c.total == approx(15 + 3.25 + 0.01 + 0.5868)


def test_index_futures():
    value = 1_500_000.0      # e.g. 65 x 23,076.92
    sell = futures_charges(D(2026, 4, 1), "sell", value)
    assert sell.stt == approx(750.0) and sell.exchange == approx(27.45) and sell.sebi == approx(1.5)
    assert sell.total == approx(20 + 750 + 27.45 + 1.5 + 0.18 * 48.95)
    buy = futures_charges(D(2025, 6, 1), "buy", value)
    assert buy.stt == 0.0 and buy.stamp == approx(30.0)
    assert buy.total == approx(87.761)
    assert futures_charges(D(2025, 6, 1), "sell", value).stt == approx(300.0)     # 0.02% before Apr 2026
    assert futures_charges(D(2026, 6, 1), "buy", value, exchange="BSE").exchange == 0.0


def test_exercise_stt():
    assert exercise_stt(D(2026, 3, 31), 10_000) == approx(12.5)    # 0.125%
    assert exercise_stt(D(2026, 4, 7), 10_000) == approx(15.0)     # 0.15%
    assert exercise_stt(D(2026, 4, 7), -50) == 0.0


def test_charges_add_up():
    a = option_charges(D(2026, 6, 1), "buy", PREMIUM)
    b = option_charges(D(2026, 6, 1), "sell", PREMIUM)
    assert (a + b).total == approx(a.total + b.total)
    assert set((a + b).as_dict()) == {"brokerage", "stt", "exchange", "sebi", "stamp", "gst", "total"}


@pytest.mark.parametrize("kwargs", [dict(side="hold"), dict(exchange="MCX"), dict(premium_rs=-1.0)])
def test_bad_inputs(kwargs):
    args = dict(day=D(2026, 6, 1), side="buy", premium_rs=100.0, exchange="NSE") | kwargs
    with pytest.raises(ValueError):
        option_charges(**args)
