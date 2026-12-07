from datetime import datetime, timedelta, timezone

import pytest

from trader.domain import Tick
from trader.local_strategy import CHANNEL_VERSION, MinuteBar, OptionFlow, features, local_signal, parse_broker_bars

NOW = datetime(2026, 12, 4, 16, tzinfo=timezone.utc)
BASE = {
    "momentum": 0.005,
    "volume_ratio": 1.6,
    "vwap_gap": 0.003,
    "prior_gap": -0.006,
    "last_return": 0.001,
    "breakout": True,
    "breakdown": False,
    "book_pressure": 0.15,
    "relative_strength": 0.003,
}


def signal(market, data=BASE, **changes):
    state = dict(held=False, session_open=True, minutes_since_open=30, minutes_to_close=25)
    return local_signal(market, data, **(state | changes))[0]


def test_market_rules_use_different_conditions_and_volume():
    assert signal("CRYPTO") == signal("US") == "BUY"
    assert signal("KR", BASE | {"prior_gap": 0.001}) == "HOLD"
    assert signal("KR", BASE | {"vwap_gap": -0.004, "momentum": -0.004}) == "BUY"
    assert signal("CRYPTO", BASE | {"volume_ratio": 0.64}) == "HOLD"
    assert signal("US", BASE | {"relative_strength": None}) == "HOLD"
    assert signal("US", minutes_since_open=5) == "HOLD"
    assert signal("KR", BASE | {"vwap_gap": -0.004}, minutes_to_close=5) == "HOLD"
    assert signal("CRYPTO", BASE | {"book_pressure": -0.2}) == "HOLD"


def test_options_are_observed_and_can_veto_but_cannot_create_an_entry():
    option = OptionFlow(observed_at=NOW, source="test", put_buy_open=90, call_buy_open=20, ratio_percentile=0.95)
    assert option.usable(NOW) and not option.usable(NOW + timedelta(minutes=16))
    assert signal("US", option=option) == "HOLD"
    assert signal("US", None, option=option) == "HOLD"


@pytest.mark.parametrize(("market", "result"), [("CRYPTO", "HOLD"), ("US", "HOLD"), ("KR", "SELL")])
def test_market_specific_exits_and_position_risk(market, result):
    assert signal(market, held=True, position_return=0.003) == result
    assert signal(market, None, held=True, position_return=-0.03) == "SELL"
    assert signal(market, None, held=True, position_return=-0.03, session_open=False) == "HOLD"


def test_bars_exclude_incomplete_and_match_toss_minute_end_timestamps():
    row = {"highPrice": "110", "lowPrice": "90", "closePrice": "100", "volume": "32"}
    rows = [row | {"timestamp": (NOW + timedelta(minutes=i)).isoformat()} for i in range(-16, 1)]
    bars = parse_broker_bars(rows, "US", NOW)
    assert len(bars) == 16 and bars[-1].start == NOW - timedelta(minutes=2)
    tick = Tick(symbol="AAPL", market="US", currency="USD", price=100, ts=NOW, minutes_since_open=45)
    assert features(bars, [], tick, NOW)["volume_ratio"] == 1
    assert features(bars[:5] + bars[6:], [], tick, NOW) is None
    assert features(bars, bars, tick, NOW)["relative_strength"] == 0


def test_short_swing_adds_pullbacks_and_fast_exits():
    assert signal("CRYPTO", BASE | {"breakout": False, "volume_ratio": 0.85, "vwap_gap": 0.001}) == "BUY"
    assert signal("US", BASE | {"volume_ratio": 0.9, "vwap_gap": -0.0005}) == "BUY"
    assert signal("KR", BASE | {"volume_ratio": 0.9, "vwap_gap": 0.001}) == "BUY"
    assert signal("CRYPTO", None, held=True, position_return=0.019) == "SELL"
    assert signal("US", None, held=True, position_return=0, position_age_minutes=4320) == "SELL"
    assert (
        signal("CRYPTO", BASE | {"breakdown": True}, held=True, position_return=-0.003, position_age_minutes=1)
        == "HOLD"
    )
    assert (
        signal("CRYPTO", BASE | {"breakdown": True}, held=True, position_return=-0.012, position_age_minutes=1)
        == "SELL"
    )


def test_donchian_breakout_uses_prior_fifteen_bars_and_still_requires_price_confirmation():
    prior = [MinuteBar(NOW - timedelta(minutes=i), 100, 99, 99.9, 100) for i in range(16, 1, -1)]
    latest = MinuteBar(NOW - timedelta(minutes=1), 103, 99, 100.6, 130)
    tick = Tick(symbol="KRW-BTC", market="CRYPTO", currency="KRW", price=100.6, ts=NOW)
    assert features([*prior, latest], [], tick, NOW)["channel_breakout"]
    oldest_spike = MinuteBar(prior[0].start, 101, 99, 99.9, 100)
    extended = features([oldest_spike, *prior[1:], latest], [], tick, NOW)
    assert extended["breakout"] and not extended["channel_breakout"]
    assert not features([*prior, latest], [], tick.model_copy(update={"price": 99.9}), NOW)["channel_breakout"]


def test_donchian_signal_applies_market_filters_and_channel_exit():
    data = BASE | {"channel_breakout": True}
    assert signal("CRYPTO", data, version=CHANNEL_VERSION) == "BUY"
    assert signal("CRYPTO", data | {"volume_ratio": 1.19}, version=CHANNEL_VERSION) == "HOLD"
    assert signal("US", data | {"relative_strength": None}, version=CHANNEL_VERSION) == "HOLD"
    assert signal("KR", data | {"book_pressure": 0.07}, version=CHANNEL_VERSION) == "HOLD"
    assert signal("KR", data, version=CHANNEL_VERSION, minutes_since_open=19) == "HOLD"
    assert signal("KR", data, version=CHANNEL_VERSION, held=True, managed=True) == "HOLD"
    assert signal("KR", data | {"breakdown": True}, version=CHANNEL_VERSION, held=True, managed=True) == "SELL"
    assert signal("CRYPTO", None, version=CHANNEL_VERSION, held=True, managed=True, planned_exit="stop") == "SELL"


def test_volatility_and_spread_risk_plan_reduce_nominal_size():
    from decimal import Decimal

    from trader.domain import Portfolio, RiskPolicy
    from trader.local_strategy import build_trade_plan, managed_exit, size_for_trade

    policy = RiskPolicy()
    tick = Tick(
        symbol="KRW-BTC", market="CRYPTO", currency="KRW", price=10000, bid=9999, ask=10001, ts=NOW, source="upbit-live"
    )
    steady = {"atr_fraction": 0.002, "last_return": 0.001, "slow_trend": 0.004}
    base, why = build_trade_plan("CRYPTO", steady, tick, policy)
    volatile, _ = build_trade_plan("CRYPTO", steady | {"atr_fraction": 0.0045}, tick, policy)
    assert base and volatile and why is None
    p = Portfolio(cash_krw=1_000_000)
    assert size_for_trade(Decimal(300000), p, "CRYPTO", volatile) < size_for_trade(Decimal(300000), p, "CRYPTO", base)
    wide = tick.model_copy(update={"bid": 9800, "ask": 10200})
    assert build_trade_plan("CRYPTO", steady, wide, policy)[0] is None
    assert build_trade_plan("CRYPTO", steady | {"last_return": 0.035}, tick, policy)[0] is None
    assert managed_exit(base, -base.risk_fraction, 0, 0)
    assert managed_exit(base, base.target_return, 0, 0)
    assert managed_exit(base, 0, base.trail_start, 10)
    assert managed_exit(base, 0, 0, base.time_stop_minutes)
    assert not managed_exit(base, 0, 0, base.time_stop_minutes - 1)
