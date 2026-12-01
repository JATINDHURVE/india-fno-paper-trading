"""A small, deterministic paper-trading engine for Indian index options and futures.

You feed it quotes (bid / ask / last with a timestamp) and orders; it decides
fills the way a real order book would treat a small order:

    BUY  fills at the ASK, SELL fills at the BID (never at the mid or last price)
    LIMIT  BUY fills only if ask <= limit, SELL only if bid >= limit
    SL / SL-M  wait until the LAST price crosses the trigger (buy: last >= trigger,
           sell: last <= trigger); then SL works as a LIMIT order, SL-M as MARKET
    DAY    stays working until filled, cancelled or the end of the day
    IOC    tries once, right now; whatever is not filled is cancelled

Safety rules:
    - a quote older than `max_quote_age_s` never fills anything (the order waits;
      an IOC order is cancelled), so a frozen feed cannot give you a fantasy price
    - an order fills at most once (status is checked and set before recording)
    - quantity must be a whole number of lots; prices must sit on the tick grid
    - MIS (intraday) positions are squared off at `square_off_time`; MIS orders
      after that time are rejected; DAY orders are cancelled at `market_close`
    - expired option positions settle at intrinsic value (no order charges;
      a long in-the-money option pays exercise STT), futures at the settlement price

Positions use the average-cost method. P&L is reported gross and net of charges.
Time is always passed in by the caller (no wall clock), so replays and tests are
exactly repeatable. Naive datetimes are read as exchange time.

Not modelled: order-book depth (orders fill in full at the touch), partial fills,
margin, latency and slippage beyond the bid/ask spread.
"""
from __future__ import annotations

import datetime as dt
import itertools
from dataclasses import dataclass, field
from typing import Optional

from .charges import DEFAULT_BROKERAGE_RS, Charges, exercise_stt, futures_charges, option_charges

BUY, SELL = "BUY", "SELL"
MARKET, LIMIT, SL, SL_M = "MARKET", "LIMIT", "SL", "SL-M"
DAY, IOC = "DAY", "IOC"
MIS, NRML = "MIS", "NRML"
OPEN, TRIGGER_PENDING, COMPLETE, CANCELLED, REJECTED = "OPEN", "TRIGGER PENDING", "COMPLETE", "CANCELLED", "REJECTED"
WORKING = (OPEN, TRIGGER_PENDING)


class OrderError(ValueError):
    """Raised for an order the engine cannot accept."""


@dataclass(frozen=True)
class Instrument:
    """One tradable contract."""

    symbol: str
    kind: str                       # "OPT" or "FUT"
    underlying: str
    expiry: dt.date
    lot_size: int
    exchange: str = "NSE"           # "NSE" or "BSE"
    strike: Optional[float] = None  # options only
    right: Optional[str] = None     # "C" or "P", options only
    tick_size: float = 0.05

    def settlement_value(self, underlying_price: float) -> float:
        """Value per unit at expiry: intrinsic value for options, the price itself for futures."""
        if self.kind == "FUT":
            return underlying_price
        if self.right == "C":
            return max(underlying_price - self.strike, 0.0)
        return max(self.strike - underlying_price, 0.0)


@dataclass(frozen=True)
class Quote:
    """Top of the book at one moment."""

    bid: float
    ask: float
    last: float
    time: dt.datetime


@dataclass
class Order:
    """An order and its life cycle."""

    id: int
    symbol: str
    side: str
    qty: int
    order_type: str
    product: str
    validity: str
    price: float
    trigger: float
    placed_at: dt.datetime
    status: str = OPEN
    fill_price: Optional[float] = None
    fill_time: Optional[dt.datetime] = None
    reason: str = ""
    tag: str = ""


@dataclass(frozen=True)
class Fill:
    """One execution (an order fill or an expiry settlement)."""

    order_id: Optional[int]         # None for a settlement
    symbol: str
    product: str
    side: str
    qty: int
    price: float
    time: dt.datetime
    charges: Charges
    kind: str = "TRADE"             # "TRADE" or "SETTLEMENT"


@dataclass
class Position:
    """Net position in one contract and product (average-cost method)."""

    symbol: str
    product: str
    net_qty: int = 0                # > 0 long, < 0 short
    avg_price: float = 0.0
    realised: float = 0.0           # gross, before charges
    charges: float = 0.0

    def apply(self, side: str, qty: int, price: float) -> None:
        """Update the position with one execution."""
        signed = qty if side == BUY else -qty
        if self.net_qty == 0 or (self.net_qty > 0) == (signed > 0):          # open or add
            total = abs(self.net_qty) + qty
            self.avg_price = (self.avg_price * abs(self.net_qty) + price * qty) / total
            self.net_qty += signed
            return
        closing = min(qty, abs(self.net_qty))                                 # reduce, close or flip
        direction = 1 if self.net_qty > 0 else -1
        self.realised += (price - self.avg_price) * closing * direction
        self.net_qty += signed
        if self.net_qty == 0:
            self.avg_price = 0.0
        elif (self.net_qty > 0) != (direction > 0):                           # flipped: rest opens at price
            self.avg_price = price


@dataclass
class PaperEngine:
    """In-memory paper-trading engine. See the module docstring for the rules."""

    brokerage: float = DEFAULT_BROKERAGE_RS
    max_quote_age_s: float = 10.0
    square_off_time: dt.time = dt.time(15, 25)
    market_close: dt.time = dt.time(15, 30)
    instruments: dict[str, Instrument] = field(default_factory=dict)
    quotes: dict[str, Quote] = field(default_factory=dict)
    orders: dict[int, Order] = field(default_factory=dict)
    fills: list[Fill] = field(default_factory=list)
    positions: dict[tuple[str, str], Position] = field(default_factory=dict)
    _ids: itertools.count = field(default_factory=lambda: itertools.count(1), repr=False)
    _done: set[tuple[str, dt.date]] = field(default_factory=set, repr=False)

    # ------------------------------------------------------------ set-up and market data
    def add_instrument(self, instrument: Instrument) -> None:
        """Register a contract before trading it."""
        self.instruments[instrument.symbol] = instrument

    def update_quote(self, symbol: str, quote: Quote) -> list[Fill]:
        """Store a new quote and try every working order on that contract. Returns new fills."""
        self._instrument(symbol)
        self.quotes[symbol] = quote
        new: list[Fill] = []
        for order in [o for o in self.orders.values() if o.symbol == symbol and o.status in WORKING]:
            fill = self._try_fill(order, quote.time)
            if fill:
                new.append(fill)
        return new

    # ------------------------------------------------------------ orders
    def place_order(self, symbol: str, side: str, qty: int, now: dt.datetime, order_type: str = MARKET,
                    price: float = 0.0, trigger: float = 0.0, product: str = NRML, validity: str = DAY,
                    tag: str = "") -> Order:
        """Accept (or reject) an order and try to fill it straight away."""
        order = Order(next(self._ids), symbol, side.upper(), int(qty), order_type.upper(), product.upper(),
                      validity.upper(), float(price), float(trigger), now, tag=tag)
        self.orders[order.id] = order
        try:
            self._validate(order)
        except OrderError as exc:
            order.status, order.reason = REJECTED, str(exc)
            return order
        if order.order_type in (SL, SL_M):
            order.status = TRIGGER_PENDING
        self._try_fill(order, now)
        if order.validity == IOC and order.status in WORKING:
            why = f" ({order.reason})" if order.reason else ""
            order.status, order.reason = CANCELLED, f"IOC: not filled at once{why}"
        return order

    def cancel_order(self, order_id: int, reason: str = "cancelled by user") -> Order:
        """Cancel a working order (no effect on a finished one)."""
        order = self.orders[order_id]
        if order.status in WORKING:
            order.status, order.reason = CANCELLED, reason
        return order

    def _instrument(self, symbol: str) -> Instrument:
        if symbol not in self.instruments:
            raise OrderError(f"unknown instrument {symbol!r}")
        return self.instruments[symbol]

    def _validate(self, o: Order) -> None:
        ins = self._instrument(o.symbol)
        if o.side not in (BUY, SELL):
            raise OrderError(f"side must be BUY or SELL, got {o.side!r}")
        if o.order_type not in (MARKET, LIMIT, SL, SL_M):
            raise OrderError(f"unknown order type {o.order_type!r}")
        if o.product not in (MIS, NRML) or o.validity not in (DAY, IOC):
            raise OrderError("product must be MIS/NRML and validity DAY/IOC")
        if o.qty <= 0 or o.qty % ins.lot_size:
            raise OrderError(f"quantity must be a positive multiple of the lot size {ins.lot_size}")
        if o.placed_at.date() > ins.expiry:
            raise OrderError("contract has expired")
        if o.product == MIS and o.placed_at.time() >= self.square_off_time:
            raise OrderError("MIS orders are not accepted after the square-off time")
        if o.order_type in (LIMIT, SL) and not self._on_tick(o.price, ins.tick_size):
            raise OrderError(f"limit price must be > 0 and a multiple of the tick {ins.tick_size}")
        if o.order_type in (SL, SL_M) and not self._on_tick(o.trigger, ins.tick_size):
            raise OrderError(f"trigger must be > 0 and a multiple of the tick {ins.tick_size}")

    @staticmethod
    def _on_tick(value: float, tick: float) -> bool:
        steps = value / tick
        return value > 0 and abs(steps - round(steps)) < 1e-6

    # ------------------------------------------------------------ fills
    def fresh_quote(self, symbol: str, now: dt.datetime) -> Optional[Quote]:
        """The latest quote if it is not older than max_quote_age_s (and not from the future)."""
        quote = self.quotes.get(symbol)
        if quote is None:
            return None
        age = (now - quote.time).total_seconds()
        return quote if 0 <= age <= self.max_quote_age_s else None

    def _try_fill(self, order: Order, now: dt.datetime) -> Optional[Fill]:
        quote = self.fresh_quote(order.symbol, now)
        if quote is None:
            order.reason = "waiting: no fresh quote"
            return None
        if order.status == TRIGGER_PENDING:
            hit = quote.last >= order.trigger if order.side == BUY else quote.last <= order.trigger
            if not hit:
                return None
            order.status, order.reason = OPEN, f"triggered at {quote.last}"
        is_market = order.order_type in (MARKET, SL_M)
        if order.side == BUY and quote.ask > 0 and (is_market or quote.ask <= order.price + 1e-9):
            return self._fill(order, quote.ask, now)
        if order.side == SELL and quote.bid > 0 and (is_market or quote.bid >= order.price - 1e-9):
            return self._fill(order, quote.bid, now)
        return None

    def _charges(self, ins: Instrument, side: str, price: float, qty: int, day: dt.date) -> Charges:
        if ins.kind == "FUT":
            return futures_charges(day, side.lower(), price * qty, ins.exchange, self.brokerage)
        return option_charges(day, side.lower(), price * qty, ins.exchange, self.brokerage)

    def _fill(self, order: Order, price: float, now: dt.datetime) -> Optional[Fill]:
        if order.status not in WORKING:          # one fill per order, never two
            return None
        order.status, order.fill_price, order.fill_time = COMPLETE, price, now
        ins = self.instruments[order.symbol]
        fill = Fill(order.id, order.symbol, order.product, order.side, order.qty, price, now,
                    self._charges(ins, order.side, price, order.qty, now.date()))
        self._book(fill)
        return fill

    def _book(self, fill: Fill) -> None:
        pos = self.positions.setdefault((fill.symbol, fill.product), Position(fill.symbol, fill.product))
        pos.apply(fill.side, fill.qty, fill.price)
        pos.charges += fill.charges.total
        self.fills.append(fill)

    # ------------------------------------------------------------ end of day and expiry
    def on_time(self, now: dt.datetime) -> list[Order]:
        """Run the clock events once per day: MIS square-off, then end-of-day cancels.

        Returns the square-off orders placed (empty if none were due).
        """
        placed: list[Order] = []
        day = now.date()
        if now.time() >= self.square_off_time and ("squareoff", day) not in self._done:
            self._done.add(("squareoff", day))
            placed = self.square_off_mis(now)
        if now.time() >= self.market_close and ("close", day) not in self._done:
            self._done.add(("close", day))
            for order in self.orders.values():
                if order.status in WORKING and order.placed_at.date() <= day:
                    order.status, order.reason = CANCELLED, "end of day"
        return placed

    def square_off_mis(self, now: dt.datetime) -> list[Order]:
        """Cancel working MIS orders and close every open MIS position at market."""
        for order in self.orders.values():
            if order.product == MIS and order.status in WORKING:
                order.status, order.reason = CANCELLED, "MIS square-off"
        placed = []
        for pos in list(self.positions.values()):
            if pos.product == MIS and pos.net_qty != 0:
                side = SELL if pos.net_qty > 0 else BUY
                order = Order(next(self._ids), pos.symbol, side, abs(pos.net_qty), MARKET, MIS, DAY, 0.0, 0.0,
                              now, tag="auto square-off")
                self.orders[order.id] = order
                self._try_fill(order, now)
                placed.append(order)
        return placed

    def settle_expiry(self, underlying: str, expiry: dt.date, settlement_price: float,
                      now: dt.datetime) -> list[Fill]:
        """Close every open position of this underlying and expiry at its settlement value.

        Options settle at intrinsic value, futures at the settlement price. These are not
        orders: no brokerage, sale STT or exchange charge. A long option that ends in the
        money pays exercise STT on its intrinsic value.
        """
        settled: list[Fill] = []
        for (symbol, product), pos in list(self.positions.items()):
            ins = self.instruments[symbol]
            if ins.underlying != underlying or ins.expiry != expiry or pos.net_qty == 0:
                continue
            value = ins.settlement_value(settlement_price)
            qty, side = abs(pos.net_qty), (SELL if pos.net_qty > 0 else BUY)
            stt = exercise_stt(expiry, value * qty) if ins.kind == "OPT" and pos.net_qty > 0 else 0.0
            fill = Fill(None, symbol, product, side, qty, value, now, Charges(stt=stt), kind="SETTLEMENT")
            self._book(fill)
            settled.append(fill)
        for order in self.orders.values():
            ins = self.instruments.get(order.symbol)
            if order.status in WORKING and ins and ins.underlying == underlying and ins.expiry == expiry:
                order.status, order.reason = CANCELLED, "contract expired"
        return settled

    # ------------------------------------------------------------ reporting
    def mark_price(self, pos: Position, now: Optional[dt.datetime] = None) -> Optional[float]:
        """Price you could close at now: bid for a long, ask for a short (fresh quote), else last."""
        quote = self.quotes.get(pos.symbol)
        if quote is None:
            return None
        if now is None or self.fresh_quote(pos.symbol, now):
            exit_side = quote.bid if pos.net_qty > 0 else quote.ask
            if exit_side > 0:
                return exit_side
        return quote.last

    def position_rows(self, now: Optional[dt.datetime] = None) -> list[dict]:
        """One row per contract and product: quantities, prices and P&L."""
        rows = []
        for pos in self.positions.values():
            mark = self.mark_price(pos, now) if pos.net_qty else None
            unrealised = (mark - pos.avg_price) * pos.net_qty if mark is not None else 0.0
            rows.append({"symbol": pos.symbol, "product": pos.product, "net_qty": pos.net_qty,
                         "avg_price": round(pos.avg_price, 4), "mark": mark, "realised": pos.realised,
                         "unrealised": unrealised, "charges": pos.charges,
                         "net_pnl": pos.realised + unrealised - pos.charges})
        return rows

    def pnl(self, now: Optional[dt.datetime] = None) -> dict[str, float]:
        """Account totals: realised and unrealised (gross), charges, net."""
        rows = self.position_rows(now)
        out = {key: sum(r[key] for r in rows) for key in ("realised", "unrealised", "charges")}
        out["net"] = out["realised"] + out["unrealised"] - out["charges"]
        return out

    def total_charges(self) -> Charges:
        """All charges paid so far, by component."""
        total = Charges()
        for fill in self.fills:
            total = total + fill.charges
        return total

    def blotter(self) -> list[dict]:
        """Every execution as a plain dict (easy to turn into a DataFrame)."""
        return [{"time": f.time, "order_id": f.order_id, "kind": f.kind, "symbol": f.symbol,
                 "product": f.product, "side": f.side, "qty": f.qty, "price": f.price,
                 "value": f.price * f.qty, "charges": round(f.charges.total, 2)} for f in self.fills]
