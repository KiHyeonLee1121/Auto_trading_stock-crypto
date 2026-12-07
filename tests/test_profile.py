import json
from datetime import timedelta
from decimal import Decimal

from trader.domain import utcnow
from trader.runtime import Runtime, rotating_batch


async def test_profile_persists_account_and_latches_loss(tmp_path):
    (tmp_path / "settings.json").write_text(json.dumps({"profile": "krw-us-1m"}))
    rt = Runtime(tmp_path)
    now = utcnow()
    tick = rt.synthetic_batch(now - timedelta(seconds=2))[0]
    await rt.ingest(tick)
    p = rt.store.portfolio()
    assert p.cash_krw == p.day_start_equity_krw == 1000000
    assert rt.policy.enabled_markets == {"CRYPTO": True, "US": True, "KR": False}
    assert rt.policy.max_investment_krw is None and rt.policy.max_order_krw == 50000
    p.cash_krw = Decimal(980000)
    rt.store.save_portfolio(p)
    await rt.ingest(tick.model_copy(update={"ts": now - timedelta(seconds=1)}))
    p = rt.store.portfolio()
    assert p.daily_buy_stop
    p.cash_krw = Decimal(990000)
    rt.store.save_portfolio(p)
    await rt.ingest(tick.model_copy(update={"ts": now}))
    await rt.close()
    rt = Runtime(tmp_path)
    assert rt.store.portfolio().daily_buy_stop and rt.store.portfolio().cash_krw == 990000
    await rt.close()


def test_rotation_covers_tail_without_duplicate_names():
    universe = list(range(451))
    cursor = 0
    seen = set()
    for _ in range(3):
        batch, cursor = rotating_batch(universe, cursor, 200)
        assert len(set(batch)) == 200
        seen.update(batch)
    assert seen == set(universe)
