import asyncio
from datetime import timedelta
from decimal import Decimal

import pytest
from test_risk import NOW, intent, portfolio, tick

from trader.domain import OrderSnapshot, Position, RiskPolicy
from trader.execution import DepthPaperBroker, ExecutionEngine, PaperBroker
from trader.store import Store


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "test.db")
    s.save_portfolio(portfolio())
    yield s
    s.close()


async def test_concurrent_duplicate_only_fills_once(store):
    engine = ExecutionEngine(store, PaperBroker(), RiskPolicy())
    a, b = await asyncio.gather(engine.execute(intent(), tick(), NOW), engine.execute(intent(), tick(), NOW))
    assert a.id == b.id
    assert store.portfolio().positions["KRW-BTC"].quantity == Decimal("0.5")
    assert len(store.orders()) == 1
    assert store.portfolio().cash_krw < 950000


async def test_timeout_is_persisted_and_never_blindly_retried(store):
    class LostResponse:
        calls = 0

        async def submit(self, order):
            self.calls += 1
            raise TimeoutError("lost response")

        async def lookup(self, order):
            return None

    broker = LostResponse()
    engine = ExecutionEngine(store, broker, RiskPolicy())
    result = await engine.execute(intent(), tick(), NOW)
    assert result.state == "UNKNOWN"
    assert store.portfolio().halt_reason
    restarted = ExecutionEngine(store, broker, RiskPolicy())
    await restarted.execute(intent(), tick(), NOW)
    await restarted.reconcile()
    assert broker.calls == 1
    assert store.orders()[0].state == "UNKNOWN"


async def test_partial_fill_updates_only_delta_and_cancel_releases_reservation(store):
    class Partial:
        async def submit(self, order):
            return OrderSnapshot(id=order.id, state="PARTIAL", filled_quantity=".2", average_price=100000, fee_krw=10)

        async def cancel(self, order):
            return OrderSnapshot(id=order.id, state="CANCELED", filled_quantity=".2", average_price=100000, fee_krw=10)

    e = ExecutionEngine(store, Partial(), RiskPolicy())
    o = await e.execute(intent(), tick(), NOW)
    await e.apply_snapshot(
        o.id, OrderSnapshot(id=o.id, state="PARTIAL", filled_quantity=".2", average_price=100000, fee_krw=10)
    )
    assert store.portfolio().positions[o.symbol].quantity == Decimal(".2")
    assert store.portfolio().reserved_cash_krw > 0
    await e.cancel(o.id)
    assert store.portfolio().reserved_cash_krw == 0
    assert store.portfolio().cash_krw == Decimal("979990")


async def test_full_exit_preserves_exact_cost_and_can_repeat_snapshot(store):
    p = store.portfolio()
    basis = Decimal("1.234567890123456789012345678")
    p.positions["KRW-BTC"] = Position(
        symbol="KRW-BTC", market="CRYPTO", currency="KRW", quantity=".084", cost_krw=basis,
        avg_price=100000, last_price=100000,
    )
    p.entries_paused = True
    store.save_portfolio(p)
    broker = PaperBroker()
    engine = ExecutionEngine(store, broker, RiskPolicy())
    sell = intent(side="SELL", quantity=".084")
    order = await engine.execute(sell, tick(), NOW)
    assert order.state == "FILLED" and order.symbol not in store.portfolio().positions
    await engine.apply_snapshot(order.id, await broker.submit(sell))
    assert store.portfolio().realized_pnl_krw == order.filled_quantity * order.average_price - order.fee_krw - basis


async def test_depth_fill_waits_then_releases_unfilled_quantity(store):
    engine = ExecutionEngine(store, DepthPaperBroker(5, 5), RiskPolicy())
    quote = tick(book_ts=NOW, bid_levels=[(99990, 1)], ask_levels=[(100010, ".06"), (100020, 1)])
    order = await engine.execute(intent(quantity=".1", price=100010), quote, NOW)
    assert order.state == "OPEN" and store.portfolio().reserved_cash_krw > 0
    early = NOW + timedelta(milliseconds=100)
    await engine.advance_paper_book(quote.model_copy(update={"book_ts": early}), early)
    assert store.order(order.id).state == "OPEN"
    late = NOW + timedelta(milliseconds=400)
    await engine.advance_paper_book(quote.model_copy(update={"book_ts": late}), late)
    result = store.order(order.id)
    assert result.state == "CANCELED" and result.filled_quantity == Decimal(".06")
    assert result.average_price == Decimal(100010) and store.portfolio().reserved_cash_krw == 0


async def test_risk_rejection_has_no_broker_side_effect(store):
    e = ExecutionEngine(store, PaperBroker(), RiskPolicy(max_order_krw=10000))
    o = await e.execute(intent(), tick(), NOW)
    assert o.state == "REJECTED"
    assert store.portfolio().cash_krw == 1000000


def test_restart_persists_kill_and_portfolio(store):
    p = store.portfolio()
    p.kill_switch = True
    store.save_portfolio(p)
    other = Store(store.path)
    assert other.portfolio().kill_switch
    other.close()


def test_audit_hash_chain_detects_tamper(store):
    store.audit("test", {"symbol": "BTC"})
    assert store.verify_audit()
    store.db.execute("UPDATE audit SET payload='{}'")
    assert not store.verify_audit()


async def test_explicit_unknown_response_latches_halt(store):
    class Unknown:
        async def submit(self, order):
            return OrderSnapshot(id=order.id, state="UNKNOWN", broker_id="remote123")

    e = ExecutionEngine(store, Unknown(), RiskPolicy())
    o = await e.execute(intent(), tick(), NOW)
    assert o.broker_id == "remote123"
    assert store.portfolio().halt_reason == "unresolved_order"
    assert not store.portfolio().reconciled


async def test_fee_only_update_after_full_sell_updates_cash(store):
    e = ExecutionEngine(store, PaperBroker(), RiskPolicy())
    await e.execute(intent(), tick(), NOW)
    sell = intent(id="sell1", decision_id="sell-d", side="SELL")
    o = await e.execute(sell, tick(), NOW)
    before = store.portfolio().cash_krw
    await e.apply_snapshot(
        o.id,
        OrderSnapshot(
            id=o.id,
            state="FILLED",
            filled_quantity=o.filled_quantity,
            average_price=o.average_price,
            fee_krw=o.fee_krw + Decimal("10"),
        ),
    )
    assert store.portfolio().cash_krw == before - 10


async def test_late_buy_fee_after_partial_exit_and_repurchase(store):
    engine = ExecutionEngine(store, PaperBroker(), RiskPolicy())
    original = await engine.execute(intent(), tick(), NOW)
    await engine.execute(intent(id="s", decision_id="ds", side="SELL", quantity=".25"), tick(), NOW)
    await engine.execute(intent(id="b", decision_id="db"), tick(), NOW)
    before = store.portfolio()
    await engine.apply_snapshot(
        original.id,
        OrderSnapshot(
            id=original.id,
            state="FILLED",
            filled_quantity=original.filled_quantity,
            average_price=original.average_price,
            fee_krw=original.fee_krw + 10,
        ),
    )
    after = store.portfolio()
    assert after.cash_krw == before.cash_krw - 10
    assert after.realized_pnl_krw == before.realized_pnl_krw - 5
    assert after.positions[original.symbol].cost_krw == before.positions[original.symbol].cost_krw + 5
