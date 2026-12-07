import json
from datetime import timedelta

import pytest
from test_risk import NOW, tick

from trader.domain import utcnow
from trader.research.news import NewsFilter, NewsItem
from trader.runtime import Runtime


def test_republished_old_event_is_not_new_signal():
    item = NewsItem(
        source="official",
        title="Old event republished",
        url="https://example.com/old",
        published_at=NOW,
        received_at=NOW,
        event_at=NOW - timedelta(days=10),
    )
    assert not NewsFilter(["official"]).accept(item, NOW).accepted


async def test_news_trust_and_dedup_survive_restart(tmp_path):
    (tmp_path / "settings.json").write_text(json.dumps({"trusted_news_sources": ["official"]}))
    r = Runtime(tmp_path)
    await r.ingest(tick().model_copy(update={"ts": utcnow()}))
    item = {
        "source": "official",
        "title": "기업 실적 발표",
        "url": "https://example.com/report",
        "symbols": ["KRW-BTC"],
        "published_at": NOW.isoformat(),
    }
    result = r.ingest_news(item, NOW)
    assert result["accepted"] and not result["external_llm_allowed"]
    assert len(r.queue) == 1
    await r.close()
    restarted = Runtime(tmp_path)
    assert not restarted.ingest_news(item, NOW)["accepted"]
    await restarted.close()


async def test_source_license_cannot_be_set_by_tick_input(tmp_path):
    r = Runtime(tmp_path)
    await r.ingest(tick().model_copy(update={"external_share_allowed": True, "ts": utcnow()}))
    assert not r.ticks["KRW-BTC"].external_share_allowed
    await r.close()


async def test_evicted_unlicensed_headline_still_blocks_external_model(tmp_path):
    from trader.domain import Event

    class External:
        external = True
        calls = 0

        def estimate(self, context):
            self.calls += 1
            return 10, 0.01

    provider = External()
    (tmp_path / "settings.json").write_text(
        json.dumps({"trusted_news_sources": ["official"], "licensed_market_sources": ["synthetic"]})
    )
    r = Runtime(tmp_path, provider=provider)
    now = utcnow()
    await r.ingest(tick().model_copy(update={"ts": now}))
    r.ingest_news(
        {
            "source": "official",
            "title": "Internal news",
            "url": "https://example.org/x",
            "symbols": ["KRW-BTC"],
            "published_at": now.isoformat(),
        },
        now,
    )
    for _ in range(31):
        r.store.record("news", {"symbols": ["OTHER"]})
    r.queue.push(
        Event(
            symbol="KRW-BTC", market="CRYPTO", kind="move", score=80, reason="move", ts=now, external_share_allowed=True
        )
    )
    await r.process_event(r.queue.pop(), now)
    assert provider.calls == 0
    assert "license" in r.store.records("decision", 1)[0]["reason"]
    await r.close()


@pytest.mark.parametrize("stale_fx", [False, True])
async def test_refreshes_portfolio_marks_after_model(tmp_path, monkeypatch, stale_fx):
    from trader.domain import Decision, Event, Position

    r = Runtime(tmp_path)
    moment = [NOW]
    monkeypatch.setattr("trader.runtime.utcnow", lambda: moment[0])
    r.ticks["KRW-BTC"] = tick()
    r.ticks["OTHER"] = tick().model_copy(
        update={
            "symbol": "OTHER",
            "currency": "USD",
            "ts": NOW - timedelta(seconds=0 if stale_fx else 15),
            "fx_ts": NOW - timedelta(seconds=3590 if stale_fx else 0),
        }
    )
    p = r.store.portfolio()
    p.positions["OTHER"] = Position(symbol="OTHER", market="US", currency="USD", last_price=1, avg_price=1, quantity=1)
    r.store.save_portfolio(p)
    event = Event(symbol="KRW-BTC", market="CRYPTO", kind="move", score=80, reason="move", ts=NOW)

    async def delayed(*args):
        moment[0] += timedelta(seconds=20)
        r.ticks["KRW-BTC"] = tick().model_copy(update={"ts": moment[0]})
        return Decision(
            event_id=event.id,
            symbol=event.symbol,
            action="BUY",
            position_fraction=0.03,
            confidence=0.8,
            reason="x",
            valid_until=NOW + timedelta(seconds=60),
        )

    r.decision.decide = delayed
    await r.process_event(event)
    assert not r.store.orders()
    assert (
        r.store.db.execute("SELECT kind FROM audit ORDER BY seq DESC LIMIT 1").fetchone()[0]
        == "stale_portfolio_valuation"
    )
    await r.close()
