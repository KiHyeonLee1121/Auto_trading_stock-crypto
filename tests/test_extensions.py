from datetime import timedelta

import httpx
import pytest
from test_risk import NOW

from trader.brokers.base import RateLimiter
from trader.brokers.toss import TossBroker
from trader.marketdata import normalize_toss_tick, regular_session_open


async def test_toss_order_information_endpoints():
    seen = []

    def handle(req):
        seen.append(req.url.path)
        assert req.headers["X-Tossinvest-Account"] == "123"
        return httpx.Response(200, json={"result": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as c:
        b = TossBroker(c, account_seq="123", access_token="test", limiter=RateLimiter(0))
        await b.commissions()
        await b.sellable_quantity("AAPL")
        await b.transactions(limit=10)
    assert seen == ["/api/v1/commissions", "/api/v1/sellable-quantity", "/api/v1/transactions"]


def test_calendar_missing_or_closed_never_opens_market():
    assert not regular_session_open({}, NOW)
    assert not regular_session_open({"today": {"regularMarket": None}}, NOW)
    assert regular_session_open(
        {
            "today": {
                "regularMarket": {
                    "startTime": (NOW - timedelta(hours=1)).isoformat(),
                    "endTime": (NOW + timedelta(hours=1)).isoformat(),
                }
            }
        },
        NOW,
    )


def test_toss_tick_requires_book_time_and_valid_fx():
    quote = {"symbol": "AAPL", "lastPrice": "100", "currency": "USD", "timestamp": NOW.isoformat()}
    book = {
        "currency": "USD",
        "timestamp": NOW.isoformat(),
        "asks": [{"price": "100.01", "volume": "100"}],
        "bids": [{"price": "99.99", "volume": "100"}],
    }
    fx = {
        "baseCurrency": "USD",
        "quoteCurrency": "KRW",
        "midRate": "1400",
        "validFrom": NOW.isoformat(),
        "validUntil": (NOW + timedelta(minutes=1)).isoformat(),
    }
    tick = normalize_toss_tick(quote, book, fx, {}, NOW)
    assert tick.fx_rate == 1400 and not tick.market_open
    assert tick.liquidity_krw == 14000000
    with pytest.raises(ValueError):
        normalize_toss_tick(quote, book, fx, {}, NOW + timedelta(hours=1))
