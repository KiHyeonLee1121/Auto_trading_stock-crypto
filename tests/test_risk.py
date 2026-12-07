from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

from trader.domain import Decision, OrderIntent, Portfolio, Position, RiskPolicy, Tick
from trader.risk import RiskEngine

NOW = datetime(2026, 12, 7, tzinfo=timezone.utc)


def tick(**kw):
    return Tick(
        symbol="KRW-BTC",
        market="CRYPTO",
        price=100000,
        currency="KRW",
        ts=NOW,
        bid=99990,
        ask=100010,
        liquidity_krw=10000000,
        **kw,
    )


def portfolio(**kw):
    return Portfolio(
        cash_krw=1000000, initial_equity_krw=1000000, day_start_equity_krw=1000000, peak_equity_krw=1000000, **kw
    )


def intent(**kw):
    args = dict(
        id="order1",
        decision_id="d1",
        symbol="KRW-BTC",
        market="CRYPTO",
        side="BUY",
        quantity="0.5",
        price=100000,
        currency="KRW",
        created_at=NOW,
        valid_until=NOW + timedelta(seconds=60),
    )
    return OrderIntent(**(args | kw))


def test_sensible_order_passes():
    assert RiskEngine(RiskPolicy()).check(intent(), tick(), portfolio(), NOW) == []


@pytest.mark.parametrize(
    "change,expected",
    [
        ({"ts": NOW - timedelta(seconds=31)}, "stale_market_data"),
        ({"ts": NOW + timedelta(seconds=10)}, "future_market_data"),
        ({"ask": 110000}, "spread_limit"),
        ({"fx_rate": None, "currency": "USD"}, "fx_unavailable"),
        ({"liquidity_krw": 1000}, "liquidity_limit"),
    ],
)
def test_bad_market_data_blocks_orders(change, expected):
    t = tick().model_copy(update=change)
    assert expected in RiskEngine(RiskPolicy()).check(intent(), t, portfolio(), NOW)


def test_reserved_cash_and_symbol_exposure_count():
    p = portfolio(
        reserved_cash_krw=980000,
        reserved_by_symbol={"KRW-BTC": Decimal("200000")},
        reserved_by_market={"CRYPTO": Decimal("200000")},
    )
    reasons = RiskEngine(RiskPolicy()).check(intent(), tick(), p, NOW)
    assert "cash_limit" in reasons
    assert "symbol_concentration" in reasons


def test_oversell_does_not_allow_short():
    assert "insufficient_position" in RiskEngine(RiskPolicy()).check(intent(side="SELL"), tick(), portfolio(), NOW)


def test_kill_and_disabled_market_block_both_sides():
    p = portfolio(kill_switch=True)
    r = RiskEngine(RiskPolicy(enabled_markets={"CRYPTO": False, "KR": True, "US": True}))
    assert {"kill_switch", "market_disabled"} <= set(r.check(intent(), tick(), p, NOW))


def test_loss_limits_still_allow_selling_owned_asset():
    pos = Position(symbol="KRW-BTC", market="CRYPTO", quantity=1, avg_price=200000, last_price=100000, currency="KRW")
    p = portfolio(positions={"KRW-BTC": pos}).model_copy(update={"cash_krw": Decimal("800000")})
    r = RiskEngine(RiskPolicy())
    assert "daily_loss_limit" in r.check(intent(), tick(), p, NOW)
    assert not r.check(intent(side="SELL"), tick(), p, NOW)


def test_stock_lot_and_expired_decision():
    i = intent(symbol="005930", market="KR", quantity="0.1", valid_until=NOW)
    assert {"integer_shares_required", "decision_expired"} <= set(
        RiskEngine(RiskPolicy()).check(i, tick(), portfolio(), NOW)
    )


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-1", "0"])
def test_invalid_money_cannot_enter_order(value):
    with pytest.raises(ValidationError):
        intent(price=value)


def test_model_cannot_insert_risk_override():
    with pytest.raises(ValidationError):
        Decision(
            id="d",
            event_id="e",
            symbol="KRW-BTC",
            action="BUY",
            reason="x",
            confidence=0.8,
            valid_until=NOW,
            position_fraction=0.03,
            override_risk=True,
        )
