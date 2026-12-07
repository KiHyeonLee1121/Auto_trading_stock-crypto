from datetime import datetime, timezone

import pytest

from trader.watchlist import stock_quote


def test_stock_quote_uses_previous_session_not_range_baseline():
    def at(day):
        return int(datetime(2026, 12, day, 20, tzinfo=timezone.utc).timestamp())

    data = {
        "chart": {
            "result": [
                {
                    "meta": {
                        "symbol": "ANT",
                        "currency": "USD",
                        "regularMarketPrice": 120,
                        "regularMarketTime": at(4),
                        "chartPreviousClose": 50,
                    },
                    "timestamp": [at(2), at(3), at(4)],
                    "indicators": {"quote": [{"close": [80, 100, 120]}]},
                }
            ]
        }
    }
    assert stock_quote(data, "ANT", "USD")["change_pct"] == 20
    with pytest.raises(ValueError, match="identity"):
        stock_quote(data, "SPCX", "USD")


async def test_daily_return_uses_kst_start_balance_before_first_new_mark(tmp_path, monkeypatch):
    from datetime import datetime
    from decimal import Decimal

    from trader.domain import Position, Tick
    from trader.runtime import Runtime

    now = datetime.fromisoformat("2026-12-07T00:00:10+09:00")
    monkeypatch.setattr("trader.runtime.utcnow", lambda: now)
    rt = Runtime(tmp_path)
    try:
        p = rt.store.portfolio()
        p.day = "2026-12-06"
        p.positions["KRW-BTC"] = Position(
            symbol="KRW-BTC", market="CRYPTO", currency="KRW", quantity=1, avg_price=100, last_price=100
        )
        rt.store.save_portfolio(p)
        await rt.ingest(Tick(symbol="KRW-BTC", market="CRYPTO", currency="KRW", price=120, ts=now))
        current = rt.store.portfolio()
        assert current.day_start_equity_krw == p.cash_krw + Decimal(100)
        assert rt.snapshot()["portfolio"]["day_pnl_krw"] == 20
    finally:
        await rt.close()


async def test_public_chart_previous_page_uses_exclusive_cursor():
    import httpx

    from trader.watchlist import PublicWatchlist

    def transport(request):
        assert request.url.params["to"] == "2026-11-01T00:00:00+00:00"
        row = {"opening_price": 100, "high_price": 105, "low_price": 99, "trade_price": 104}
        return httpx.Response(
            200,
            json=[
                row | {"candle_date_time_utc": "2026-11-01T00:00:00"},
                row | {"candle_date_time_utc": "2026-10-31T23:45:00"},
                row | {"candle_date_time_utc": "2026-10-31T23:30:00"},
            ],
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        chart = await PublicWatchlist(client).chart("KRW-BTC", "1d", before=1793491200)
    assert [p["t"] for p in chart["points"]] == [1793489400, 1793490300]
