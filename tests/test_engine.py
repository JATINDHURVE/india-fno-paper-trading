"""Paper engine: fills at bid/ask, stale quotes, one fill per order, exits, square-off, settlement."""
import datetime as dt

import pytest

from fno_paper import (BUY, CANCELLED, COMPLETE, IOC, LIMIT, MIS, NRML, OPEN, REJECTED, SELL, SL, SL_M,
                       TRIGGER_PENDING, Instrument, PaperEngine, Quote, option_charges)

DAY1 = dt.date(2026, 6, 8)
EXPIRY = dt.date(2026, 6, 9)
LOT = 65
CALL = Instrument("NIFTY 09JUN26 24000 CE", "OPT", "NIFTY", EXPIRY, LOT, strike=24_000, right="C")
PUT = Instrument("NIFTY 09JUN26 23800 PE", "OPT", "NIFTY", EXPIRY, LOT, strike=23_800, right="P")
FUT = Instrument("NIFTY JUN26 FUT", "FUT", "NIFTY", EXPIRY, LOT)


def t(hhmmss: str, day: dt.date = DAY1) -> dt.datetime:
    return dt.datetime.combine(day, dt.time.fromisoformat(hhmmss))


@pytest.fixture
def eng() -> PaperEngine:
    e = PaperEngine()
    for ins in (CALL, PUT, FUT):
        e.add_instrument(ins)
    return e


def quote(e, ins, bid, ask, last=None, at="10:00:00", day=DAY1):
    return e.update_quote(ins.symbol, Quote(bid, ask, (bid + ask) / 2 if last is None else last, t(at, day)))


def test_market_orders_fill_at_the_touch(eng):
    quote(eng, CALL, 99.5, 100.5)
    buy = eng.place_order(CALL.symbol, BUY, LOT, t("10:00:01"))
    sell = eng.place_order(CALL.symbol, SELL, LOT, t("10:00:02"))
    assert (buy.status, buy.fill_price) == (COMPLETE, 100.5)
    assert (sell.status, sell.fill_price) == (COMPLETE, 99.5)
    assert eng.pnl()["realised"] == pytest.approx(-1.0 * LOT)        # paid the spread


def test_charges_on_each_fill(eng):
    quote(eng, CALL, 99.5, 100.5)
    eng.place_order(CALL.symbol, BUY, LOT, t("10:00:01"))
    expected = option_charges(DAY1, "buy", 100.5 * LOT)
    assert eng.fills[0].charges == expected


def test_limit_waits_then_fills_at_ask(eng):
    quote(eng, CALL, 99.5, 100.5)
    order = eng.place_order(CALL.symbol, BUY, LOT, t("10:00:01"), order_type=LIMIT, price=98.0)
    assert order.status == OPEN
    quote(eng, CALL, 97.0, 98.5, at="10:00:05")
    assert order.status == OPEN                                         # ask still above the limit
    quote(eng, CALL, 96.5, 97.5, at="10:00:09")
    assert (order.status, order.fill_price) == (COMPLETE, 97.5)        # fills at the better ask


def test_stale_quote_never_fills(eng):
    quote(eng, CALL, 99.5, 100.5, at="10:00:00")
    order = eng.place_order(CALL.symbol, BUY, LOT, t("10:00:30"))      # quote is 30 s old
    assert order.status == OPEN and "no fresh quote" in order.reason
    quote(eng, CALL, 101.0, 102.0, at="10:00:31")
    assert (order.status, order.fill_price) == (COMPLETE, 102.0)


def test_ioc_with_stale_quote_is_cancelled(eng):
    quote(eng, CALL, 99.5, 100.5, at="10:00:00")
    order = eng.place_order(CALL.symbol, BUY, LOT, t("10:01:00"), validity=IOC)
    assert order.status == CANCELLED and "IOC" in order.reason
    assert eng.fills == []


def test_ioc_limit_not_marketable_is_cancelled(eng):
    quote(eng, CALL, 99.5, 100.5)
    order = eng.place_order(CALL.symbol, BUY, LOT, t("10:00:01"), order_type=LIMIT, price=99.0, validity=IOC)
    assert order.status == CANCELLED


def test_quote_from_the_future_is_not_used(eng):
    quote(eng, CALL, 99.5, 100.5, at="10:05:00")
    assert eng.place_order(CALL.symbol, BUY, LOT, t("10:00:00")).status == OPEN


def test_one_fill_per_order(eng):
    quote(eng, CALL, 99.5, 100.5)
    order = eng.place_order(CALL.symbol, BUY, LOT, t("10:00:01"))
    quote(eng, CALL, 99.0, 100.0, at="10:00:02")
    quote(eng, CALL, 98.0, 99.0, at="10:00:03")
    assert len(eng.fills) == 1
    assert eng._fill(order, 50.0, t("10:00:04")) is None               # a second fill attempt is refused
    assert eng.positions[(CALL.symbol, NRML)].net_qty == LOT


@pytest.mark.parametrize("kwargs, why", [
    (dict(qty=100), "lot size"),
    (dict(qty=0), "lot size"),
    (dict(order_type=LIMIT, price=100.03), "tick"),
    (dict(order_type=SL_M, trigger=0.0), "trigger"),
    (dict(side="HOLD"), "side"),
])
def test_rejections(eng, kwargs, why):
    args = dict(symbol=CALL.symbol, side=BUY, qty=LOT, now=t("10:00:00")) | kwargs
    order = eng.place_order(**args)
    assert order.status == REJECTED and why in order.reason


def test_stop_loss_market_sell(eng):
    quote(eng, CALL, 99.5, 100.5)
    eng.place_order(CALL.symbol, BUY, LOT, t("10:00:01"))
    stop = eng.place_order(CALL.symbol, SELL, LOT, t("10:00:02"), order_type=SL_M, trigger=90.0)
    assert stop.status == TRIGGER_PENDING
    quote(eng, CALL, 91.0, 92.0, last=91.5, at="10:00:05")
    assert stop.status == TRIGGER_PENDING
    quote(eng, CALL, 88.0, 89.5, last=89.0, at="10:00:08")
    assert (stop.status, stop.fill_price) == (COMPLETE, 88.0)          # SL-M fills at the bid


def test_stop_loss_limit_buy(eng):
    quote(eng, CALL, 99.5, 100.5, last=100.0)
    order = eng.place_order(CALL.symbol, BUY, LOT, t("10:00:01"), order_type=SL, trigger=105.0, price=106.0)
    quote(eng, CALL, 105.0, 107.0, last=105.5, at="10:00:03")            # triggered, but ask > limit
    assert order.status == OPEN
    quote(eng, CALL, 105.0, 105.9, last=105.5, at="10:00:04")
    assert (order.status, order.fill_price) == (COMPLETE, 105.9)


def test_partial_exit_and_flip(eng):
    quote(eng, CALL, 99.5, 100.5)
    eng.place_order(CALL.symbol, BUY, 4 * LOT, t("10:00:01"))
    quote(eng, CALL, 110.0, 111.0, at="10:00:05")
    eng.place_order(CALL.symbol, SELL, LOT, t("10:00:06"))              # exit 1 of 4 lots
    pos = eng.positions[(CALL.symbol, NRML)]
    assert pos.net_qty == 3 * LOT and pos.avg_price == pytest.approx(100.5)
    assert pos.realised == pytest.approx((110.0 - 100.5) * LOT)
    eng.place_order(CALL.symbol, SELL, 5 * LOT, t("10:00:07"))          # close 3, open 2 short
    assert pos.net_qty == -2 * LOT and pos.avg_price == pytest.approx(110.0)
    assert pos.realised == pytest.approx((110.0 - 100.5) * 4 * LOT)
    assert pos.charges == pytest.approx(sum(f.charges.total for f in eng.fills))


def test_unrealised_marks_at_exit_side(eng):
    quote(eng, CALL, 99.5, 100.5)
    eng.place_order(CALL.symbol, BUY, LOT, t("10:00:01"))
    quote(eng, CALL, 104.0, 106.0, at="10:00:05")
    row = eng.position_rows(t("10:00:06"))[0]
    assert row["mark"] == 104.0 and row["unrealised"] == pytest.approx(3.5 * LOT)
    totals = eng.pnl(t("10:00:06"))
    assert totals["net"] == pytest.approx(3.5 * LOT - eng.fills[0].charges.total)


def test_mis_square_off_and_day_end(eng):
    quote(eng, CALL, 99.5, 100.5)
    quote(eng, PUT, 49.5, 50.5)
    eng.place_order(CALL.symbol, BUY, LOT, t("10:00:01"), product=MIS)
    eng.place_order(PUT.symbol, BUY, LOT, t("10:00:01"), product=NRML)
    working = eng.place_order(PUT.symbol, BUY, LOT, t("10:00:02"), order_type=LIMIT, price=10.0)
    assert eng.on_time(t("15:24:59")) == []
    quote(eng, CALL, 120.0, 121.0, at="15:25:00")
    placed = eng.on_time(t("15:25:00"))
    assert len(placed) == 1 and placed[0].status == COMPLETE and placed[0].fill_price == 120.0
    assert eng.positions[(CALL.symbol, MIS)].net_qty == 0
    assert eng.positions[(PUT.symbol, NRML)].net_qty == LOT              # NRML untouched
    assert eng.on_time(t("15:26:00")) == []                              # runs once per day
    late = eng.place_order(CALL.symbol, BUY, LOT, t("15:26:00"), product=MIS)
    assert late.status == REJECTED
    eng.on_time(t("15:30:00"))
    assert working.status == CANCELLED and working.reason == "end of day"


def test_expiry_settlement(eng):
    quote(eng, CALL, 99.5, 100.0)
    quote(eng, PUT, 30.0, 30.5)
    quote(eng, FUT, 24_049.0, 24_051.0)
    eng.place_order(CALL.symbol, BUY, LOT, t("10:00:01"))              # long call @ 100
    eng.place_order(PUT.symbol, SELL, LOT, t("10:00:01"))              # short put @ 30
    eng.place_order(FUT.symbol, SELL, LOT, t("10:00:01"))              # short future @ 24,049
    leftover = eng.place_order(PUT.symbol, BUY, LOT, t("10:00:02"), order_type=LIMIT, price=1.0)

    fills = eng.settle_expiry("NIFTY", EXPIRY, 24_150.0, t("15:30:00", EXPIRY))
    by_symbol = {f.symbol: f for f in fills}
    call_fill, put_fill, fut_fill = by_symbol[CALL.symbol], by_symbol[PUT.symbol], by_symbol[FUT.symbol]
    assert call_fill.price == 150.0 and call_fill.kind == "SETTLEMENT"
    assert call_fill.charges.stt == pytest.approx(0.0015 * 150.0 * LOT)   # exercise STT on the long ITM call
    assert call_fill.charges.brokerage == 0.0
    assert put_fill.price == 0.0 and put_fill.charges.total == 0.0      # OTM put expires worthless
    assert fut_fill.price == 24_150.0 and fut_fill.charges.total == 0.0
    assert leftover.status == CANCELLED and leftover.reason == "contract expired"

    call = eng.positions[(CALL.symbol, NRML)]
    assert call.net_qty == 0 and call.realised == pytest.approx(50.0 * LOT)
    # hand check of the call: Rs 3,250 gross - Rs 26.53 buy charges - Rs 14.63 exercise STT
    assert call.realised - call.charges == pytest.approx(3_208.847179, abs=1e-6)
    assert eng.positions[(PUT.symbol, NRML)].realised == pytest.approx(30.0 * LOT)
    assert eng.positions[(FUT.symbol, NRML)].realised == pytest.approx(-101.0 * LOT)


def test_orders_on_expired_contract_rejected(eng):
    quote(eng, CALL, 1.0, 1.1, day=dt.date(2026, 6, 10))
    order = eng.place_order(CALL.symbol, BUY, LOT, t("10:00:00", dt.date(2026, 6, 10)))
    assert order.status == REJECTED and "expired" in order.reason


def test_total_charges_and_blotter(eng):
    quote(eng, CALL, 99.5, 100.5)
    eng.place_order(CALL.symbol, BUY, LOT, t("10:00:01"))
    eng.place_order(CALL.symbol, SELL, LOT, t("10:00:02"))
    total = eng.total_charges()
    assert total.total == pytest.approx(sum(f.charges.total for f in eng.fills))
    rows = eng.blotter()
    assert [r["side"] for r in rows] == [BUY, SELL] and rows[0]["value"] == pytest.approx(100.5 * LOT)


def test_zero_brokerage_engine(eng):
    zero = PaperEngine(brokerage=0.0)
    zero.add_instrument(CALL)
    zero.update_quote(CALL.symbol, Quote(99.5, 100.5, 100.0, t("10:00:00")))
    zero.place_order(CALL.symbol, BUY, LOT, t("10:00:01"))
    assert zero.fills[0].charges.brokerage == 0.0
