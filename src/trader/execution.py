"""Persist intent before network. Uncertain outcomes are reconciled, never resent."""

import asyncio
from datetime import timedelta
from decimal import ROUND_DOWN, Decimal

from trader.domain import TERMINAL, Order, OrderSnapshot, Position, utcnow
from trader.risk import RiskEngine


class PaperBroker:
    def __init__(self, fee_bps=5, slippage_bps=5):
        self.fee = Decimal(str(fee_bps)) / 10000
        self.slippage = Decimal(str(slippage_bps)) / 10000

    async def submit(self, order):
        # Fill at bounded simulated execution price; never sends an external order.
        price = order.price * (1 + self.slippage if order.side == "BUY" else 1 - self.slippage)
        return OrderSnapshot(
            id=order.id,
            broker_id="paper-" + order.id,
            state="FILLED",
            filled_quantity=order.quantity,
            average_price=price,
            fee_krw=order.quantity * price * order.fx_rate * self.fee,
        )

    async def lookup(self, order):
        # A crash between paper submission and commit is safe to cancel, since no
        # external broker/ledger is affected. It is never automatically resubmitted.
        return OrderSnapshot(
            id=order.id,
            state="CANCELED",
            filled_quantity=order.filled_quantity,
            average_price=order.average_price,
            fee_krw=order.fee_krw,
        )

    async def cancel(self, order):
        return await self.lookup(order)


class DepthPaperBroker(PaperBroker):
    """Match Upbit limit orders once against a fresh book after simulated latency."""

    def __init__(self, fee_bps, slippage_bps, *, delay_ms=350, clock=utcnow):
        super().__init__(fee_bps, slippage_bps)
        self.delay = timedelta(milliseconds=delay_ms)
        self.clock = clock
        self.pending = set()

    @staticmethod
    def uses_depth(order):
        return order.market == "CRYPTO"

    @staticmethod
    def deadline(order):
        return min(order.valid_until, order.created_at + timedelta(seconds=5))

    async def submit(self, order):
        if not self.uses_depth(order):
            return await super().submit(order)
        self.pending.add(order.id)
        return OrderSnapshot(id=order.id, broker_id="paper-" + order.id, state="OPEN")

    async def lookup(self, order):
        if order.id in self.pending and self.clock() < self.deadline(order):
            return OrderSnapshot(id=order.id, broker_id=order.broker_id, state="OPEN")
        return await self.cancel(order)

    async def cancel(self, order):
        self.pending.discard(order.id)
        return await super().lookup(order)

    def match(self, order, tick, now, max_age):
        if now < order.created_at + self.delay or not tick.book_ts:
            return None
        if tick.book_ts < order.created_at or not -2 <= (now - tick.book_ts).total_seconds() <= max_age:
            return None
        buying = order.side == "BUY"
        levels = tick.ask_levels if buying else tick.bid_levels
        if not levels:
            return None
        remaining, gross = order.quantity, Decimal(0)
        for price, size in levels:
            if (buying and price > order.price) or (not buying and price < order.price):
                break
            adjusted = min(order.price, price * (1 + self.slippage)) if buying else max(
                order.price, price * (1 - self.slippage)
            )
            filled = min(remaining, size).quantize(Decimal(".00000001"), rounding=ROUND_DOWN)
            gross += filled * adjusted
            remaining -= filled
            if not remaining:
                break
        filled = order.quantity - remaining
        average = gross / filled if filled else Decimal(0)
        return OrderSnapshot(
            id=order.id, broker_id="paper-" + order.id, state="CANCELED" if remaining else "FILLED",
            filled_quantity=filled, average_price=average, fee_krw=filled * average * order.fx_rate * self.fee,
        )


class ExecutionEngine:
    def __init__(self, store, broker, policy):
        self.store, self.broker, self.risk = store, broker, RiskEngine(policy)
        self.lock = asyncio.Lock()
        unresolved = [o for o in store.active_orders() if o.state in {"SUBMITTING", "UNKNOWN"}]
        if unresolved:
            p = store.portfolio()
            p.halt_reason = "unresolved_order"
            p.reconciled = False
            store.save_portfolio(p)

    def _reservations(self, p):
        p.reserved_cash_krw = Decimal(0)
        p.reserved_by_symbol = {}
        p.reserved_by_market = {}
        p.reserved_sell = {}
        cushion = Decimal(str(1 + (self.risk.policy.fee_bps + self.risk.policy.slippage_bps) / 10000))
        for o in self.store.active_orders():
            remaining = o.quantity - o.filled_quantity
            if o.side == "SELL":
                p.reserved_sell[o.symbol] = p.reserved_sell.get(o.symbol, Decimal(0)) + remaining
            else:
                value = remaining * o.price * o.fx_rate * cushion
                p.reserved_cash_krw += value
                p.reserved_by_symbol[o.symbol] = p.reserved_by_symbol.get(o.symbol, Decimal(0)) + value
                p.reserved_by_market[o.market] = p.reserved_by_market.get(o.market, Decimal(0)) + value

    async def execute(self, intent, tick, now):
        async with self.lock:
            existing = self.store.order(intent.id) or self.store.order(intent.decision_id)
            if existing:
                return existing
            p = self.store.portfolio()
            reasons = self.risk.check(intent, tick, p, now)
            if isinstance(self.broker, DepthPaperBroker) and self.broker.uses_depth(intent):
                if any(o.symbol == intent.symbol for o in self.store.active_orders()):
                    return None
                if not tick.book_ts or not tick.bid_levels or not tick.ask_levels:
                    reasons.append("orderbook_depth_unavailable")
            o = Order(**intent.model_dump(), state="REJECTED" if reasons else "SUBMITTING", reasons=reasons)
            with self.store.transaction():
                self.store.save_order(o)
                self._reservations(p)
                self.store.save_portfolio(p)
                self.store.audit("risk_validation", {"id": o.id, "reasons": reasons})
            if reasons:
                return o
            try:
                snapshot = await self.broker.submit(intent)
                self._apply(o.id, snapshot)
            except Exception as exc:
                self._uncertain(o.id, type(exc).__name__)
            return self.store.order(o.id)

    def _uncertain(self, order_id, error):
        with self.store.transaction():
            o = self.store.order(order_id)
            o.state = "UNKNOWN"
            o.reasons = [error]
            self.store.save_order(o)
            p = self.store.portfolio()
            p.halt_reason = "unresolved_order"
            p.reconciled = False
            self._reservations(p)
            self.store.save_portfolio(p)
            self.store.audit("order_unknown", {"id": order_id, "error_class": error})

    def _apply(self, order_id, s):
        o = self.store.order(order_id)
        if s.id != o.id:
            raise ValueError("snapshot identity mismatch")
        if s.filled_quantity < o.filled_quantity or s.fee_krw < o.fee_krw:
            # Duplicate/stale updates cannot roll back ledger state.
            return
        if s.filled_quantity > o.quantity:
            raise ValueError("overfill")
        if o.state in TERMINAL and s.state != o.state:
            raise ValueError("terminal regression")
        if s.state == "FILLED" and s.filled_quantity != o.quantity:
            raise ValueError("incomplete filled state")
        if s.filled_quantity and not s.average_price:
            raise ValueError("missing fill price")
        delta = s.filled_quantity - o.filled_quantity
        gross = (s.filled_quantity * s.average_price - o.filled_quantity * o.average_price) * o.fx_rate
        fee = s.fee_krw - o.fee_krw
        if gross < 0:
            raise ValueError("invalid cumulative fill value")
        if not delta and gross:
            raise ValueError("fill price correction requires reconciliation")
        p = self.store.portfolio()
        position_closed = False
        if delta or fee:
            pos = p.positions.get(o.symbol)
            if o.side == "BUY":
                if gross + fee > p.cash_krw:
                    raise ValueError("fill exceeds cash")
                p.cash_krw -= gross + fee
                if not delta and fee and o.filled_quantity:
                    remaining = pos.remaining_by_buy.get(o.id, Decimal(0)) if pos else Decimal(0)
                    if pos and sum(pos.remaining_by_buy.values()) != pos.quantity and o.id not in pos.remaining_by_buy:
                        raise ValueError("legacy cost basis requires reconciliation")
                    allocated_fee = fee * remaining / o.filled_quantity
                    if pos:
                        pos.cost_krw += allocated_fee
                    p.realized_pnl_krw -= fee - allocated_fee
                elif pos is None:
                    pos = Position(
                        symbol=o.symbol,
                        market=o.market,
                        currency=o.currency,
                        quantity=0,
                        avg_price=0,
                        last_price=o.price,
                        fx_rate=o.fx_rate,
                        opened_at=o.created_at,
                        trade_plan=o.trade_plan,
                        strategy_version=o.strategy_version,
                    )
                if delta:
                    old_qty = pos.quantity
                    pos.quantity += delta
                    pos.remaining_by_buy[o.id] = pos.remaining_by_buy.get(o.id, Decimal(0)) + delta
                    pos.avg_price = (old_qty * pos.avg_price + gross / o.fx_rate) / pos.quantity
                    pos.cost_krw += gross + fee
                    p.positions[o.symbol] = pos
            else:
                if delta and (not pos or delta > pos.quantity):
                    raise ValueError("fill exceeds owned inventory")
                allocated = Decimal(0)
                if pos and pos.quantity:
                    allocated = pos.cost_krw if delta == pos.quantity else min(
                        pos.cost_krw, pos.cost_krw * (delta / pos.quantity)
                    )
                p.realized_pnl_krw += gross - fee - allocated
                if pos:
                    pos.cost_krw -= allocated
                    if delta:
                        pos.remaining_by_buy = {
                            k: q * (pos.quantity - delta) / pos.quantity for k, q in pos.remaining_by_buy.items()
                        }
                    pos.quantity -= delta
                p.cash_krw += gross - fee
                if pos and pos.quantity == 0:
                    p.positions.pop(o.symbol, None)
                    position_closed = bool(delta)
            p.total_fees_krw += fee
        o.state = s.state
        o.broker_id = s.broker_id or o.broker_id
        o.filled_quantity = s.filled_quantity
        o.average_price = s.average_price
        o.fee_krw = s.fee_krw
        if s.state == "UNKNOWN":
            p.halt_reason = "unresolved_order"
            p.reconciled = False
        with self.store.transaction():
            self.store.save_order(o)
            if position_closed:
                self.store.put("position_closed:" + o.symbol, o.created_at.isoformat())
            self._reservations(p)
            self.store.save_portfolio(p)
            self.store.audit("order_update", s.model_dump(mode="json"))

    async def apply_snapshot(self, order_id, snapshot):
        async with self.lock:
            self._apply(order_id, snapshot)

    async def advance_paper_book(self, tick, now):
        if not isinstance(self.broker, DepthPaperBroker) or not self.broker.pending:
            return
        async with self.lock:
            p = self.store.portfolio()
            for order in self.store.active_orders():
                if order.id not in self.broker.pending:
                    continue
                if p.kill_switch or p.halt_reason or (p.entries_paused and order.side == "BUY") or (
                    now >= self.broker.deadline(order)
                ):
                    snapshot = await self.broker.cancel(order)
                elif order.symbol == tick.symbol and tick.market_open:
                    snapshot = self.broker.match(order, tick, now, self.risk.policy.max_data_age_seconds)
                else:
                    continue
                if snapshot is not None:
                    try:
                        self._apply(order.id, snapshot)
                    except (ArithmeticError, ValueError) as exc:
                        self._uncertain(order.id, type(exc).__name__)
                        return
                    finally:
                        self.broker.pending.discard(order.id)

    async def cancel(self, order_id):
        async with self.lock:
            o = self.store.order(order_id)
            if not o:
                raise KeyError(order_id)
            if o.state in TERMINAL:
                return o
            try:
                self._apply(o.id, await self.broker.cancel(o))
            except Exception as exc:
                self._uncertain(o.id, type(exc).__name__)
            return self.store.order(o.id)

    async def reconcile(self):
        async with self.lock:
            for o in self.store.active_orders():
                try:
                    s = await self.broker.lookup(o)
                    if s:
                        self._apply(o.id, s)
                    else:
                        self._uncertain(o.id, "not_found_is_not_proof_of_absence")
                except Exception as exc:
                    self._uncertain(o.id, type(exc).__name__)
            # Keep halt latched until an operator explicitly resumes after reconciliation.
            p = self.store.portfolio()
            reconciled = not any(o.state in {"SUBMITTING", "UNKNOWN"} for o in self.store.active_orders())
            if p.reconciled != reconciled:
                p.reconciled = reconciled
                self.store.save_portfolio(p)
