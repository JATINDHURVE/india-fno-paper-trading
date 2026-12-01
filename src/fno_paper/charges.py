"""Statutory and exchange charges for Indian index options and index futures.

Every rate is stored with the first trade date it applies from, so a backtest
over several years is charged what was really payable on each day.

Charges on ONE executed order (premium or contract value = price x quantity):

    brokerage   flat amount per executed order (a parameter: Rs 20 is a common
                discount-broker rate, Rs 0 for zero-brokerage plans)
    STT         Securities Transaction Tax, SELL side only
    exchange    exchange transaction charge (NSE or BSE), both sides
    SEBI fee    Rs 10 per crore of turnover, both sides
    stamp duty  BUY side only
    GST         18% of (brokerage + exchange charge + SEBI fee)

An option held to expiry is not an order: no brokerage, sale STT or exchange
charge on that exit. A LONG option that expires in the money is exercised and
the buyer pays STT on its intrinsic value (`exercise_stt`).

Rates are public (Finance Acts, exchange and SEBI circulars). Older
exchange-charge slabs are approximate; always check a recent contract note.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import asdict, dataclass

RateTable = list[tuple[dt.date, float]]   # (first trade date, rate as a fraction), oldest first

DEFAULT_BROKERAGE_RS = 20.0
GST_RATE = 0.18
SEBI_RATE = 10 / 1e7                       # Rs 10 per crore

_START = dt.date(1900, 1, 1)

# ---------------------------------------------------------------- options (on premium)
OPTION_STT_SALE: RateTable = [
    (_START, 0.0005),                      # 0.05%
    (dt.date(2023, 4, 1), 0.000625),       # 0.0625%  Finance Act 2023
    (dt.date(2024, 10, 1), 0.001),         # 0.10%    Finance (No. 2) Act 2024
    (dt.date(2026, 4, 1), 0.0015),         # 0.15%    Finance Act 2026
]
OPTION_STT_EXERCISE: RateTable = [         # on intrinsic value of an exercised long option
    (_START, 0.00125),                     # 0.125%
    (dt.date(2026, 4, 1), 0.0015),         # 0.15%
]
OPTION_NSE_TXN: RateTable = [
    (_START, 0.0005),                      # Rs 50 per lakh (top slab)
    (dt.date(2021, 1, 1), 0.00053),        # Rs 53 per lakh (start date approximate)
    (dt.date(2023, 4, 1), 0.000505),       # Rs 50 + 0.50 investor protection fund
    (dt.date(2024, 4, 1), 0.0005),         # Rs 49.50 + 0.50
    (dt.date(2024, 10, 1), 0.0003553),     # Rs 35.53 all-in, uniform for all members
]
OPTION_BSE_TXN: RateTable = [
    (_START, 0.000375),                    # Rs 3,750 per crore (main slab, approximate)
    (dt.date(2024, 10, 1), 0.000325),      # Rs 3,250 per crore, uniform
]
OPTION_STAMP_BUY = 0.00003                 # 0.003%, uniform across states since 2020-07-01

# ---------------------------------------------------------------- index futures (on contract value)
FUTURES_STT_SALE: RateTable = [
    (_START, 0.0001),                      # 0.01%
    (dt.date(2023, 4, 1), 0.000125),       # 0.0125%
    (dt.date(2024, 10, 1), 0.0002),        # 0.02%
    (dt.date(2026, 4, 1), 0.0005),         # 0.05%
]
FUTURES_NSE_TXN: RateTable = [
    (_START, 0.000019),                    # about Rs 1.90 per lakh (approximate)
    (dt.date(2024, 10, 1), 0.0000183),     # Rs 1.73 + investor protection fund, about Rs 1.83 per lakh
]
FUTURES_BSE_TXN: RateTable = [(_START, 0.0)]   # no transaction charge on BSE index futures
FUTURES_STAMP_BUY = 0.00002                # 0.002%

EXCHANGES = ("NSE", "BSE")


@dataclass(frozen=True)
class Charges:
    """Charges of one order, in rupees."""

    brokerage: float = 0.0
    stt: float = 0.0
    exchange: float = 0.0
    sebi: float = 0.0
    stamp: float = 0.0
    gst: float = 0.0

    @property
    def total(self) -> float:
        """Sum of all components."""
        return self.brokerage + self.stt + self.exchange + self.sebi + self.stamp + self.gst

    def as_dict(self) -> dict[str, float]:
        """Components plus the total, handy for tables."""
        return {**asdict(self), "total": self.total}

    def __add__(self, other: "Charges") -> "Charges":
        return Charges(*(a + b for a, b in zip(asdict(self).values(), asdict(other).values())))


def rate_on(table: RateTable, day: dt.date) -> float:
    """Rate in force on `day`: the last entry whose start date is on or before it."""
    rate = table[0][1]
    for start, value in table:
        if day >= start:
            rate = value
    return rate


def _check(side: str, exchange: str, amount: float) -> str:
    side = side.lower()
    if side not in ("buy", "sell"):
        raise ValueError(f"side must be 'buy' or 'sell', got {side!r}")
    if exchange not in EXCHANGES:
        raise ValueError(f"exchange must be one of {EXCHANGES}, got {exchange!r}")
    if amount < 0:
        raise ValueError("amount must not be negative")
    return side


def _order_charges(side: str, amount: float, brokerage: float, stt_rate: float,
                   txn_rate: float, stamp_rate: float) -> Charges:
    stt = stt_rate * amount if side == "sell" else 0.0
    exchange = txn_rate * amount
    sebi = SEBI_RATE * amount
    stamp = stamp_rate * amount if side == "buy" else 0.0
    gst = GST_RATE * (brokerage + exchange + sebi)
    return Charges(brokerage, stt, exchange, sebi, stamp, gst)


def option_charges(day: dt.date, side: str, premium_rs: float, exchange: str = "NSE",
                   brokerage: float = DEFAULT_BROKERAGE_RS) -> Charges:
    """Charges for one executed index-OPTION order.

    premium_rs = option price x quantity (lot size x lots), in rupees.
    """
    side = _check(side, exchange, premium_rs)
    txn = OPTION_NSE_TXN if exchange == "NSE" else OPTION_BSE_TXN
    return _order_charges(side, premium_rs, brokerage, rate_on(OPTION_STT_SALE, day),
                          rate_on(txn, day), OPTION_STAMP_BUY)


def futures_charges(day: dt.date, side: str, value_rs: float, exchange: str = "NSE",
                    brokerage: float = DEFAULT_BROKERAGE_RS) -> Charges:
    """Charges for one executed index-FUTURES order (value_rs = price x quantity)."""
    side = _check(side, exchange, value_rs)
    txn = FUTURES_NSE_TXN if exchange == "NSE" else FUTURES_BSE_TXN
    return _order_charges(side, value_rs, brokerage, rate_on(FUTURES_STT_SALE, day),
                          rate_on(txn, day), FUTURES_STAMP_BUY)


def exercise_stt(expiry: dt.date, intrinsic_rs: float) -> float:
    """STT on a LONG option exercised at expiry; intrinsic_rs = intrinsic value x quantity."""
    return rate_on(OPTION_STT_EXERCISE, expiry) * max(0.0, intrinsic_rs)
