"""Replay one SYNTHETIC trading day through the paper engine (no market data needed).

What happens:
    - a random-walk index from 09:15 to 15:30, one quote per minute for a weekly
      call, a weekly put and the month's future (toy prices, 0.05 tick, a spread)
    - a few orders of every kind: market, limit target, stop-loss market, IOC,
      MIS (squared off at 15:25), NRML (one option held to expiry)
    - a frozen feed from 12:00 to 12:05: an IOC order in that gap is cancelled,
      because a stale quote never fills
    - next day: the remaining option settles at intrinsic value

It prints the orders, the trade blotter, the charges by component and the P&L,
and saves one chart: docs/paper_day.png

Run from the repository root:   python examples/demo.py
"""
from __future__ import annotations

import datetime as dt
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from fno_paper import (BUY, IOC, LIMIT, MIS, NRML, SELL, SL_M, Instrument, PaperEngine,  # noqa: E402
                       Quote)

DAY = dt.date(2026, 6, 8)
EXPIRY = dt.date(2026, 6, 9)
LOT = 65
TICK = 0.05
SEED = 16
CALL = Instrument("NIFTY 09JUN26 24100 CE", "OPT", "NIFTY", EXPIRY, LOT, strike=24_100, right="C")
PUT = Instrument("NIFTY 09JUN26 24000 PE", "OPT", "NIFTY", EXPIRY, LOT, strike=24_000, right="P")
FUT = Instrument("NIFTY JUN26 FUT", "FUT", "NIFTY", dt.date(2026, 6, 30), LOT)
FROZEN = (dt.time(12, 0), dt.time(12, 5))          # feed sends nothing in this window


def toy_option_price(index: float, strike: float, right: str, minutes_left: float, vol: float = 0.12) -> float:
    """Simple Black-style price (zero rate) used ONLY to make synthetic quotes."""
    t = max(minutes_left, 1.0) / 525_600
    sd = vol * math.sqrt(t)
    d1 = (math.log(index / strike) + 0.5 * sd * sd) / sd
    cdf = lambda x: 0.5 * (1 + math.erf(x / math.sqrt(2)))      # noqa: E731
    call = index * cdf(d1) - strike * cdf(d1 - sd)
    return call if right == "C" else call - (index - strike)


def make_quote(mid: float, now: dt.datetime, half_spread: float | None = None) -> Quote:
    """Bid/ask around a mid price on the tick grid.

    Options: half-spread 0.25% of the price (at least one tick). Futures pass a fixed half-spread.
    """
    half = half_spread if half_spread is not None else max(TICK, round(mid * 0.0025 / TICK) * TICK)
    mid = max(round(mid / TICK) * TICK, 2 * TICK)
    return Quote(bid=round(max(mid - half, TICK), 2), ask=round(mid + half, 2), last=round(mid, 2), time=now)


def index_path(rng: np.random.Generator) -> pd.Series:
    """One-minute index levels for the session (a plain random walk)."""
    times = pd.date_range(f"{DAY} 09:15", f"{DAY} 15:30", freq="1min")
    steps = rng.normal(0.0, 6.0, len(times))
    return pd.Series(24_050 + np.cumsum(steps), index=times)


def run_day(engine: PaperEngine, path: pd.Series) -> list[dict]:
    """Feed quotes minute by minute, place the scripted orders, record the P&L curve."""
    expiry_ts = dt.datetime.combine(EXPIRY, dt.time(15, 30))
    curve, orders = [], {}
    for ts, index in path.items():
        now = ts.to_pydatetime()
        if not (FROZEN[0] <= now.time() < FROZEN[1]):
            minutes_left = (expiry_ts - now).total_seconds() / 60
            engine.update_quote(CALL.symbol, make_quote(toy_option_price(index, CALL.strike, "C", minutes_left), now))
            engine.update_quote(PUT.symbol, make_quote(toy_option_price(index, PUT.strike, "P", minutes_left), now))
            engine.update_quote(FUT.symbol, make_quote(index + 60, now, half_spread=0.5))
        hm = now.strftime("%H:%M")
        if hm == "09:20":       # intraday call: 3 lots; a stop for one, a target for one, the third rides to 15:25
            entry = engine.place_order(CALL.symbol, BUY, 3 * LOT, now, product=MIS, tag="entry")
            stop = round((entry.fill_price - 25) / TICK) * TICK
            target = round((entry.fill_price + 30) / TICK) * TICK
            orders["stop"] = engine.place_order(CALL.symbol, SELL, LOT, now, order_type=SL_M, trigger=stop,
                                                product=MIS, tag="stop 1 lot")
            orders["target"] = engine.place_order(CALL.symbol, SELL, LOT, now, order_type=LIMIT, price=target,
                                                  product=MIS, tag="target 1 lot")
        elif hm == "09:30":     # a mistake the engine catches
            engine.place_order(CALL.symbol, BUY, 100, now, tag="wrong quantity")
        elif hm == "10:00":
            engine.place_order(FUT.symbol, BUY, LOT, now, product=NRML, tag="future in")
        elif hm == "12:03":     # feed frozen since 12:00
            engine.place_order(PUT.symbol, BUY, LOT, now, validity=IOC, tag="IOC in frozen feed")
        elif hm == "13:00":
            engine.place_order(PUT.symbol, BUY, LOT, now, product=NRML, tag="put held to expiry")
        elif hm == "14:00":
            engine.place_order(FUT.symbol, SELL, LOT, now, product=NRML, tag="future out")
        engine.on_time(now)     # 15:25 MIS square-off, 15:30 end of day
        curve.append({"time": now, **engine.pnl(now)})
    return curve


def main() -> None:
    rng = np.random.default_rng(SEED)
    engine = PaperEngine(brokerage=20.0, max_quote_age_s=10.0)
    for ins in (CALL, PUT, FUT):
        engine.add_instrument(ins)
    path = index_path(rng)
    curve = run_day(engine, path)

    settle = float(path.iloc[-1] + rng.normal(0, 60))
    settle_time = dt.datetime.combine(EXPIRY, dt.time(15, 30))
    engine.settle_expiry("NIFTY", EXPIRY, settle, settle_time)
    curve.append({"time": settle_time, **engine.pnl()})

    pd.set_option("display.width", 140)
    orders = pd.DataFrame([vars(o) for o in engine.orders.values()])
    print("Orders:")
    print(orders[["id", "tag", "symbol", "side", "qty", "order_type", "product", "validity", "status",
                  "fill_price", "reason"]].fillna("").to_string(index=False))

    blotter = pd.DataFrame(engine.blotter())
    blotter["order_id"] = blotter["order_id"].astype("Int64")      # settlements have no order
    blotter["time"] = pd.to_datetime(blotter["time"]).dt.strftime("%d-%b %H:%M")
    print("\nTrade blotter:")
    print(blotter.round(2).to_string(index=False))

    charges = engine.total_charges().as_dict()
    print("\nCharges by component (Rs):")
    for name, value in charges.items():
        print(f"  {name:<10} {value:>10,.2f}")

    print(f"\nIndex settlement for the {EXPIRY:%d %b} expiry: {settle:,.2f}")
    print("\nPositions:")
    print(pd.DataFrame(engine.position_rows()).drop(columns="mark").round(2).to_string(index=False))
    total = engine.pnl()
    print(f"\nGross P&L Rs {total['realised'] + total['unrealised']:,.2f}  |  charges Rs {total['charges']:,.2f}"
          f"  |  net P&L Rs {total['net']:,.2f}")
    save_chart(pd.DataFrame(curve), charges, ROOT / "docs" / "paper_day.png")


def save_chart(curve: pd.DataFrame, charges: dict[str, float], path: Path) -> None:
    """Left: net P&L through the day (marked at the exit side). Right: charges by component."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    intraday = curve.iloc[:-1]
    fig, (left, right) = plt.subplots(1, 2, figsize=(10, 4), dpi=120, gridspec_kw={"width_ratios": [2.2, 1]})
    left.plot(intraday["time"], intraday["net"], color="tab:blue", lw=1.4, label="net P&L, open positions at bid/ask")
    left.plot(intraday["time"], intraday["realised"] - intraday["charges"], color="0.4", lw=1, ls="--",
              label="closed trades only, net")
    left.axhline(0, color="0.7", lw=0.8)
    left.axvspan(pd.Timestamp(f"{DAY} 12:00"), pd.Timestamp(f"{DAY} 12:05"), color="tab:red", alpha=0.12,
                 label="feed frozen")
    left.set_title(f"Synthetic day {DAY:%d %b %Y}: account P&L (Rs)")
    left.legend(frameon=False, fontsize=8)
    left.xaxis.set_major_formatter(matplotlib.dates.DateFormatter("%H:%M"))
    left.grid(alpha=0.3)

    parts = {k: v for k, v in charges.items() if k != "total"}
    right.barh(list(parts), list(parts.values()), color="tab:orange")
    for i, value in enumerate(parts.values()):
        right.text(value, i, f" {value:,.2f}", va="center", fontsize=8)
    right.set_title("Charges by component (Rs)")
    right.set_xlabel(f"total Rs {charges['total']:,.2f}")
    right.invert_yaxis()
    right.set_xlim(0, max(parts.values()) * 1.35)
    right.grid(alpha=0.3, axis="x")
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path)
    plt.close(fig)
    print(f"\nChart saved: {path.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
