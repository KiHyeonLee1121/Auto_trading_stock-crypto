from datetime import datetime, timedelta, timezone

import pytest

from trader.research.backtest import Backtester, Bar, Signal, walk_forward
from trader.research.news import NewsFilter, NewsItem, parse_rss
from trader.research.strategies import StrategyRegistry

T0 = datetime(2026, 1, 5, tzinfo=timezone.utc)


def bars(prices, **kwargs):
    return [Bar(T0 + timedelta(days=i), p, p, **kwargs) for i, p in enumerate(prices)]


def test_signal_uses_only_prefix_and_executes_next_bar():
    seen = []

    def strategy(history):
        seen.append(len(history))
        return 1 if len(history) == 1 else 0

    result = Backtester(initial_cash=1000, fee_bps=0, slippage_bps=0).run(bars([10, 20, 30]), strategy)
    assert seen == [1, 2, 3]
    assert [f.timestamp for f in result.fills] == [T0 + timedelta(days=1), T0 + timedelta(days=2)]
    assert result.metrics.net_profit == pytest.approx(500)
    assert result.metrics.closed_trades == 1
    assert result.metrics.win_rate == 1
    assert result.buy_hold_metrics.net_profit == pytest.approx(500)
    assert result.to_dict()["fills"][0]["timestamp"].endswith("+00:00")


def test_fx_and_ai_and_execution_costs_are_deducted():
    series = bars([10, 10, 10], currency="USD", fx_rate=1000)
    result = Backtester(initial_cash=100_000, fee_bps=100, slippage_bps=100).run(
        series, lambda h: Signal(1 if len(h) == 1 else 0, ai_cost=100)
    )
    assert result.metrics.ai_cost == 300
    assert result.metrics.fees > 0
    assert result.metrics.slippage > 0
    assert result.metrics.net_profit < -300
    assert result.equity[-1] == pytest.approx(100_000 + result.metrics.net_profit)
    with pytest.raises(ValueError, match="FX"):
        Backtester().run(bars([10, 11], currency="USD"), lambda h: 1)


def test_closed_session_defers_fill_and_invalid_values_rejected():
    series = bars([10, 20, 30])
    series[1] = Bar(series[1].timestamp, 20, 20, tradable=False)
    result = Backtester(initial_cash=1000, fee_bps=0, slippage_bps=0).run(series, lambda h: 1)
    assert len(result.fills) == 1
    assert result.fills[0].timestamp == series[2].timestamp
    with pytest.raises(ValueError):
        Backtester().run(bars([10, float("nan")]), lambda h: 1)
    with pytest.raises(ValueError):
        Backtester().run(bars([10, 10]), lambda h: 2)
    with pytest.raises(ValueError):
        Backtester().run(list(reversed(bars([10, 11]))), lambda h: 1)


def test_walk_forward_fits_past_only_and_keeps_test_folds_disjoint():
    trained = []

    def fit(history):
        trained.append(history[-1].timestamp)
        return lambda h: 1

    folds = walk_forward(bars([10, 11, 12, 13, 14, 15, 16, 17]), fit, train_size=3, test_size=2)
    assert len(folds) == 2
    assert trained == [T0 + timedelta(days=2), T0 + timedelta(days=4)]
    assert all(f.train_end < f.test_start for f in folds)
    assert folds[0].test_end < folds[1].test_start


def test_walk_forward_rejects_disordered_training_before_fit():
    series = bars([10, 11, 12, 13, 14])
    series[0] = Bar(T0 + timedelta(days=20), 10, 10)
    trained = []
    with pytest.raises(ValueError):
        walk_forward(series, lambda h: trained.append(h) or (lambda h: 1), train_size=3, test_size=2)
    assert trained == []


def test_metrics_include_exact_roundtrip_fees_and_open_baseline_cost():
    result = Backtester(initial_cash=1000, fee_bps=100, slippage_bps=0).run(
        bars([10, 10, 10]), lambda h: 1 if len(h) == 1 else 0
    )
    assert result.metrics.net_profit == pytest.approx(-19.801980198)
    assert result.metrics.fees == pytest.approx(19.801980198)
    assert result.metrics.average_pnl == pytest.approx(-19.801980198)
    assert result.metrics.max_drawdown == pytest.approx(0.019801980198)
    assert result.metrics.profit_factor == 0
    assert result.metrics.win_rate == 0
    assert result.metrics.trade_frequency == pytest.approx(2 / 3)
    assert result.buy_hold_metrics.net_profit == pytest.approx(-9.900990099)


def test_nonfinite_fx_conversion_and_nonboolean_session_are_rejected():
    with pytest.raises(ValueError):
        Backtester().run(bars([1e308, 1e308], currency="USD", fx_rate=1e308), lambda h: 1)
    with pytest.raises(ValueError):
        Backtester().run(bars([10, 10], tradable="false"), lambda h: 1)


def item(**kwargs):
    values = dict(
        source="trusted",
        title="Samsung semiconductor earnings improve",
        url="https://news.example/a",
        published_at=T0,
        received_at=T0,
        event_at=T0,
        symbols=("005930",),
    )
    values.update(kwargs)
    return NewsItem(**values)


def test_news_rejects_future_stale_untrusted_and_deduplicates():
    nf = NewsFilter(trusted_sources={"trusted"}, ttl_seconds=3600, relevant_terms={"samsung", "semiconductor"})
    assert not nf.accept(item(published_at=T0 + timedelta(seconds=1)), T0).accepted
    assert not nf.accept(item(event_at=T0 + timedelta(seconds=1)), T0).accepted
    assert not nf.accept(item(received_at=T0 + timedelta(seconds=1)), T0).accepted
    assert not nf.accept(item(source="unknown"), T0).accepted
    assert not nf.accept(item(), T0 + timedelta(hours=2)).accepted
    accepted = nf.accept(item(), T0)
    assert accepted.accepted and accepted.relevance > 0
    assert not accepted.external_llm_allowed
    duplicate = item(title="SAMSUNG: semiconductor earnings improve!", url="https://news.example/b")
    assert not nf.accept(duplicate, T0).accepted


def test_news_explicit_license_gate_and_rss_safe_parser():
    nf = NewsFilter(trusted_sources={"trusted"}, license_approved_sources={"trusted"})
    assert nf.accept(item(), T0).external_llm_allowed
    xml = b"<rss><channel><item><title>Example</title><link>https://n.example/a</link><pubDate>Mon, 05 Jan 2026 00:00:00 GMT</pubDate></item></channel></rss>"
    parsed = parse_rss(xml, source="trusted", received_at=T0)
    assert parsed[0].published_at == T0
    assert parsed[0].event_at is None
    with pytest.raises(ValueError):
        parse_rss(
            b'<!DOCTYPE rss [<!ENTITY x SYSTEM "file:///secret">]><rss>&x;</rss>', source="trusted", received_at=T0
        )


@pytest.mark.asyncio
async def test_rss_fetch_requires_exact_allowlist_and_refuses_redirects():
    import httpx

    from trader.research.news import fetch_rss

    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(302, headers={"location": "https://other.example/feed"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(PermissionError):
            await fetch_rss("https://news.example/feed", source="trusted", received_at=T0, client=client)
        assert seen == []
        with pytest.raises(ValueError, match="redirect"):
            await fetch_rss(
                "https://news.example/feed",
                source="trusted",
                received_at=T0,
                allowed_endpoints={"https://news.example/feed"},
                client=client,
            )
        assert seen == ["https://news.example/feed"]


def test_strategy_versions_persist_and_promotion_requires_evidence_and_user(tmp_path):
    path = tmp_path / "registry.sqlite"
    registry = StrategyRegistry(path)
    a = registry.register("momentum", {"lookback": 20})
    b = registry.register("momentum", {"lookback": 30})
    assert (a.version, b.version) == (1, 2)
    with pytest.raises(ValueError):
        registry.promote_live(a.id, user_approved=True)
    registry.record_evidence(a.id, "backtest", passed=True, details={"sharpe": 1.2})
    registry.record_evidence(a.id, "paper", passed=False, details={"reason": "drawdown"})
    with pytest.raises(ValueError):
        registry.promote_live(a.id, user_approved=True)
    registry.record_evidence(a.id, "paper", passed=True, details={"days": 60})
    with pytest.raises(PermissionError):
        registry.promote_live(a.id, user_approved=False)
    registry.promote_live(a.id, user_approved=True)
    registry.close()
    reopened = StrategyRegistry(path)
    assert reopened.get(a.id).status == "live_approved"
    assert reopened.get(b.id).status == "candidate"
    assert len(reopened.list()) == 2
    reopened.record_evidence(a.id, "paper", passed=False, details={"reason": "new failed run"})
    assert reopened.get(a.id).status == "candidate"
    with pytest.raises(ValueError):
        reopened.promote_live(a.id, user_approved=True)
    reopened.close()
