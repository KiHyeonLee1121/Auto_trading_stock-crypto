from datetime import timedelta

import httpx
import pytest
from test_risk import NOW, tick

from trader.decision import Budget, BudgetExceeded, DecisionEngine, LocalDecisionProvider, ResponsesProvider
from trader.domain import Event
from trader.events import AdaptiveDetector, EventQueue
from trader.store import Store


def test_normal_market_warmup_and_anomaly_cooldown():
    d = AdaptiveDetector(warmup=20, cooldown_seconds=30)
    for i in range(30):
        assert d.update(tick().model_copy(update={"ts": NOW + timedelta(seconds=i)})) is None
    e = d.update(tick().model_copy(update={"price": 110000, "volume": 100, "ts": NOW + timedelta(seconds=31)}))
    assert e and e.score >= 60
    assert (
        d.update(tick().model_copy(update={"price": 120000, "volume": 100, "ts": NOW + timedelta(seconds=32)})) is None
    )


def test_queue_merges_symbol_and_returns_priority():
    q = EventQueue()
    q.push(Event(symbol="A", market="US", kind="move", score=60, reason="a", ts=NOW))
    q.push(Event(symbol="A", market="US", kind="book", score=80, reason="b", ts=NOW))
    q.push(Event(symbol="B", market="US", kind="move", score=70, reason="c", ts=NOW))
    assert len(q) == 2
    e = q.pop()
    assert e.symbol == "A" and "b" in e.reason


def test_budget_reserves_before_calls_and_persists(tmp_path):
    s = Store(tmp_path / "cost.db")
    b = Budget(s, hour_usd=0.1, day_usd=0.2, month_usd=1)
    reservation = b.reserve(1000, 0.08, NOW)
    with pytest.raises(BudgetExceeded):
        b.reserve(1000, 0.08, NOW)
    b.settle(reservation, 800, 0.02)
    b.reserve(1000, 0.08, NOW)
    assert b.summary(NOW)["hour"]["calls"] == 2
    assert Budget(s, hour_usd=0.1).summary(NOW)["hour"]["tokens"] == 1800
    s.close()


async def test_unlicensed_market_context_never_leaves_process(tmp_path):
    class External:
        external = True

        async def analyze(self, context):
            raise AssertionError("must not be called")

    s = Store(tmp_path / "dec.db")
    e = DecisionEngine(s, External(), Budget(s))
    event = Event(symbol="KRW-BTC", market="CRYPTO", kind="move", score=90, reason="x", ts=NOW)
    result = await e.decide(event, tick(), {}, NOW)
    assert result.action == "HOLD" and "license" in result.reason
    s.close()


async def test_local_provider_costs_no_tokens(tmp_path):
    s = Store(tmp_path / "local.db")
    e = DecisionEngine(s, LocalDecisionProvider(), Budget(s))
    event = Event(
        symbol="KRW-BTC", market="CRYPTO", kind="move", score=90, reason="x", ts=NOW, features={"return": 0.02}
    )
    d = await e.decide(event, tick(), {}, NOW)
    assert d.provider == "local-rule"
    assert e.budget.summary(NOW)["day"]["calls"] == 0
    s.close()


async def test_responses_strict_schema_and_refusal():
    def handler(request):
        import json

        data = json.loads(request.content)
        assert data["text"]["format"]["strict"] is True
        assert data["store"] is False
        assert "tools" not in data
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "output": [{"type": "message", "content": [{"type": "refusal", "refusal": "no"}]}],
                "usage": {"input_tokens": 10, "output_tokens": 5},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        p = ResponsesProvider(client, "test-key", "configured-model", input_usd_per_million=1, output_usd_per_million=2)
        with pytest.raises(ValueError, match="refusal"):
            await p.analyze({"event": {}, "now": NOW.isoformat()})
