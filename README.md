<div align="center">

# Indian F&O Paper Trading

[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![engine](https://img.shields.io/badge/engine-standard%20library%20only-0F766E)]()
[![tests](https://img.shields.io/badge/tests-35%20passing-2EA44F?logo=pytest&logoColor=white)](tests/)
[![market](https://img.shields.io/badge/market-NSE%20|%20BSE%20F&O-B8860B)]()
[![status](https://img.shields.io/badge/status-complete-147D64)]()
[![license](https://img.shields.io/badge/license-MIT-64748B)](LICENSE)

</div>

A small, deterministic paper-trading engine for Indian index options and
index futures, with a dated calculator for every statutory and exchange
charge (STT, exchange transaction charge, SEBI fee, stamp duty, GST) and a
brokerage parameter.

I built this because paper results that fill at the last traded price and
ignore charges look much better than real trading. On short-dated index
options the bid/ask spread and STT are a large share of the premium, and the
STT rate has changed three times since 2023. A paper record is only useful if
it fills where a real order would fill and charges what a contract note would
charge on that date.

![One synthetic day: P&L and charges by component](docs/paper_day.png)

## What it does

**Charges (`fno_paper.charges`)** for one executed order, using the rates in
force on the trade date:

| Component | Options (on premium) | Index futures (on contract value) |
|---|---|---|
| Brokerage | parameter, flat per order (default Rs 20; set 0 for zero-brokerage plans) | same |
| STT, sell side | 0.05% → 0.0625% (1 Apr 2023) → 0.10% (1 Oct 2024) → 0.15% (1 Apr 2026) | 0.01% → 0.0125% → 0.02% → 0.05% (same dates) |
| STT on exercise (long ITM at expiry, on intrinsic value) | 0.125% → 0.15% (1 Apr 2026) | n/a |
| Exchange charge | NSE or BSE, dated table | NSE dated table; BSE nil |
| SEBI fee | Rs 10 per crore | same |
| Stamp duty, buy side | 0.003% | 0.002% |
| GST | 18% of brokerage + exchange charge + SEBI fee | same |

An option held to expiry is not an order: no brokerage, sale STT or exchange
charge on that exit; a long option that ends in the money pays exercise STT.

**Paper engine (`fno_paper.engine`)**:

- Order types MARKET, LIMIT, SL, SL-M; validity DAY or IOC; products MIS
  (intraday) and NRML (carry forward).
- BUY fills at the ask, SELL at the bid, never at the mid or last price. A
  LIMIT buy fills only when the ask is at or below the limit (at the ask, so a
  better price is passed on). SL and SL-M trigger on the last price.
- **Stale-quote guard**: a quote older than `max_quote_age_s` (default 10 s)
  never fills anything. The order waits for a fresh quote; an IOC order is
  cancelled. A frozen feed cannot produce a fantasy fill.
- **One fill per order**: the status is checked and set before the fill is
  recorded, so a repeated quote or a second call cannot fill it twice.
- Lot-size and tick-size checks; orders on expired contracts are rejected.
- MIS square-off at 15:25 (configurable), MIS orders after that rejected,
  DAY orders cancelled at 15:30.
- Expiry settlement: options at intrinsic value, futures at the settlement
  price, with exercise STT on long in-the-money options.
- Positions by contract and product (average-cost method), realised and
  unrealised P&L (open positions marked at the price you could exit at: bid
  for a long, ask for a short), charges by component, a trade blotter.
- Time is always passed in by the caller, so a replay gives the same result
  every time. The engine uses only the Python standard library.

## Results

- 35 pytest cases, offline: charges against hand-computed examples on both
  sides of every STT change date, NSE and BSE, futures, exercise STT; engine
  fills, limit and stop logic, stale-quote refusal, one fill per order, partial
  exit and position flip, MIS square-off, end-of-day cancels, expiry
  settlement with a hand-checked net P&L.
- `examples/demo.py` replays one synthetic day (9 orders, 8 executions
  including one expiry settlement) in about a second. In that day the futures
  round trip paid Rs 784 of sale STT on Rs 15.7 lakh of contract value,
  more than all its other charges combined.
- In my own setup, on the days I reconciled, the paper journal's charges
  matched my broker's signed contract notes to within Rs 1. (That
  reconciliation used my own account records, which are not part of this
  repository.)

## Install and run

Python 3.11 or newer.

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt

python -m pytest                   # 35 tests, well under a second
python examples/demo.py            # orders, blotter, charges, P&L; writes docs/paper_day.png
```

Use it in your own code (add `src` to the path or `pip install -e .`):

```python
import datetime as dt
from fno_paper import PaperEngine, Instrument, Quote, option_charges, BUY, SELL, LIMIT, MIS

print(option_charges(dt.date(2026, 6, 8), "sell", premium_rs=6_500, exchange="NSE", brokerage=0).as_dict())

eng = PaperEngine(brokerage=20.0, max_quote_age_s=10)
call = Instrument("NIFTY 09JUN26 24100 CE", "OPT", "NIFTY", dt.date(2026, 6, 9), lot_size=65,
                  strike=24_100, right="C")
eng.add_instrument(call)
now = dt.datetime(2026, 6, 8, 10, 0)
eng.update_quote(call.symbol, Quote(bid=54.0, ask=54.4, last=54.2, time=now))
order = eng.place_order(call.symbol, BUY, 65, now, product=MIS)     # fills at 54.4
```

## Layout

```
src/fno_paper/
  charges.py   dated rate tables, option_charges(), futures_charges(), exercise_stt()
  engine.py    Instrument, Quote, Order, Fill, Position, PaperEngine
tests/         pytest: charges by date, engine behaviour
examples/demo.py  one synthetic day end to end + chart
```

## Data notes

- No market data is included or needed. The demo builds a random-walk index
  and toy option prices only to have something to trade.
- Rates come from public sources (Finance Acts 2023, 2024 and 2026, exchange
  circulars on transaction charges, SEBI and stamp-duty rules). Exchange
  charges before October 2024 depended on volume slabs; the top slab is used
  and is approximate. Brokers can differ by a few paise because of rounding.
  Check a recent contract note before relying on a number.
- Lot sizes, tick sizes and symbols are set by you when you create an
  `Instrument`; nothing is hard-coded.

## Limitations

- Orders fill in full at the best bid or ask. Order-book depth, partial
  fills, queue position and latency are not modelled, so large orders look
  cheaper than they would be.
- No margin, funds or risk checks.
- The settlement price is supplied by the caller; the engine does not
  compute the exchange's official settlement value.
- Naive datetimes are treated as exchange time; there is no holiday
  calendar.
- Brokerage is a flat amount per executed order; percentage-based brokerage
  plans are not modelled.

## License

MIT, see [LICENSE](LICENSE).
