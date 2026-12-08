import asyncio
from datetime import timedelta
from decimal import Decimal

import pytest
from test_risk import NOW, tick

from trader.domain import RiskPolicy, Tick
from trader.local_strategy import COST_SWING_VERSION, MinuteBar
from trader.research.market_tape import MarketTape
from trader.research.net_filter import FEATURES, NetTradeFilter
from trader.research.net_training import train_net_filter
from trader.research.paper_replay import PaperShadow, run_paper_replay
from trader.runtime import Runtime


async def test_replay_uses_later_book_into_exit_and_publishes_closed_trade_label(tmp_path):
    tape = MarketTape(tmp_path)
    symbol = "KRW-BTC"
    bars = []
    for i in range(66):
        close = 100000 + i * 5 + (65 if i == 65 else 0)
        bars.append(MinuteBar(NOW - timedelta(minutes=67 - i), close + 15, close - 15, close, 150 if i == 65 else 100))
    tape.bars(NOW - timedelta(seconds=1), symbol, bars)
    for seconds, price in ((0, 100390), (1, 100390), (2, 100390), (600, 99000), (601, 99000), (602, 99000)):
        at = NOW + timedelta(seconds=seconds)
        tape.append(
            at,
            "tick",
            symbol,
            Tick(
                market="CRYPTO",
                currency="KRW",
                symbol=symbol,
                ts=at,
                price=price,
                bid=price - 5,
                ask=price + 5,
                book_ts=at,
                bid_levels=[(price - 5, 100)],
                ask_levels=[(price + 5, 100)],
                liquidity_krw=10_000_000,
                imbalance=0.2,
                source="upbit-live",
            ),
        )
    tape.close()
    args = (tmp_path, RiskPolicy(max_order_krw=50_000), Decimal(1_000_000), NOW, NOW + timedelta(seconds=603))
    report, labels = await run_paper_replay(*args)
    repeat, _ = await run_paper_replay(*args)
    assert report == repeat
    assert report["quotes"] == 6
    swing = next(row for row in report["results"] if row["version"] == COST_SWING_VERSION and row["delay_ms"] == 350)
    assert swing["filled"] == 2 and swing["open_positions"] == 0 and swing["net_krw"] < 0
    assert len(labels) == 1 and labels[0]["net_return"] < 0
    assert not (tmp_path / "trader.db").exists()


async def test_shadow_accounts_consume_quotes_without_touching_active_ledger(tmp_path):
    main = Runtime(tmp_path, feed="upbit")
    try:
        main.shadow = await PaperShadow.start(main)
        original = main.store.portfolio().cash_krw
        await main.ingest(tick(source="upbit-live", book_ts=NOW), received_at=NOW)
        await asyncio.sleep(0)
        report = await main.shadow.stop()
        assert report["quotes"] == 1 and len(report["results"]) == 3
        assert not report["running"] and not report["error"]
        assert main.store.portfolio().cash_krw == original and not main.store.orders()
    finally:
        await main.close()


def test_net_filter_writes_only_after_time_split_and_scores_future_observations(tmp_path):
    pytest.importorskip("lightgbm")
    rows = []
    for day in range(50):
        for hour, x in enumerate((-2, -1, 0, 0, 0, 1, 2)):
            at = NOW + timedelta(days=day, hours=hour)
            rows.append(
                {
                    "symbol": "KRW-BTC",
                    "at": at.isoformat(),
                    "label_end": (at + timedelta(minutes=30)).isoformat(),
                    "features": [x] + [0] * len(FEATURES),
                    "net_return": 0.005 if abs(x) == 2 else -0.01,
                }
            )
    report = train_net_filter(rows, tmp_path)
    assert report["passed"] and report["holdout_model_sum"] > report["holdout_linear_sum"]
    model = NetTradeFilter(tmp_path)
    assert model.predict("KRW-BTC", NOW, rows[0]["features"]) is None
    assert model.predict("KRW-BTC", NOW + timedelta(days=51), rows[0]["features"]) > 0.0002
