"""Contract tests against official schemas; no authenticated network traffic."""

import hashlib
import json

import httpx
import jwt
import pytest

from trader.brokers.base import (
    AuthenticationRequired,
    BrokerError,
    RateLimiter,
    ReconciliationRequired,
    StreamDisconnected,
    WritesDisabled,
)
from trader.brokers.toss import TossBroker
from trader.brokers.upbit import UpbitBroker


class Clock:
    def __init__(self):
        self.now = 0.0
        self.waits = []

    async def sleep(self, seconds):
        self.waits.append(seconds)
        self.now += seconds

    def limiter(self):
        return RateLimiter(clock=lambda: self.now, sleep=self.sleep)


def upbit(client, **kwargs):
    return UpbitBroker(client, access_key="test-access", secret_key="s" * 64, limiter=Clock().limiter(), **kwargs)


def toss(client, **kwargs):
    return TossBroker(client, access_token="test-token", account_seq=3, limiter=Clock().limiter(), **kwargs)


@pytest.mark.parametrize("factory", [upbit, toss])
async def test_all_order_writes_fail_closed_before_network(factory):
    requests = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: requests.append(r))) as client:
        broker = factory(client)
        for call in [lambda: broker.submit({}), lambda: broker.cancel("id"), lambda: broker.modify("id", {})]:
            with pytest.raises(WritesDisabled):
                await call()
    assert requests == []


async def test_upbit_json_body_is_signed_with_sha512_and_fresh_nonce():
    requests = []

    def handle(req):
        requests.append(req)
        return httpx.Response(201, json={"uuid": "order-id", "identifier": "intent-1", "state": "wait"})

    body = {
        "market": "KRW-BTC",
        "side": "bid",
        "ord_type": "limit",
        "volume": "0.01",
        "price": "100000000",
        "identifier": "intent-1",
        "smp_type": "cancel_maker",
    }
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        broker = upbit(client, write_enabled=True)
        result = await broker.submit(body)
        await broker.lookup("intent-1")
    assert result["uuid"] == "order-id"
    assert str(requests[0].url) == "https://api.upbit.com/v1/orders"
    assert json.loads(requests[0].content) == body
    claims = [jwt.decode(r.headers["Authorization"][7:], "s" * 64, algorithms=["HS512"]) for r in requests]
    assert (
        claims[0]["query_hash"]
        == hashlib.sha512(
            b"market=KRW-BTC&side=bid&ord_type=limit&volume=0.01&price=100000000&identifier=intent-1&smp_type=cancel_maker"
        ).hexdigest()
    )
    assert claims[1]["query_hash"] == hashlib.sha512(b"identifier=intent-1").hexdigest()
    assert claims[0]["nonce"] != claims[1]["nonce"]
    assert claims[0]["access_key"] == "test-access"


@pytest.mark.parametrize(
    "method,args,kwargs,path,query",
    [
        ("instruments", [], {}, "/v1/market/all", {"is_details": "true"}),
        ("tickers", [["KRW-BTC", "KRW-ETH"]], {}, "/v1/ticker", {"markets": "KRW-BTC,KRW-ETH"}),
        ("orderbook", [["KRW-BTC"]], {}, "/v1/orderbook", {"markets": "KRW-BTC"}),
        (
            "trades",
            ["KRW-BTC"],
            {"count": 10, "cursor": "123"},
            "/v1/trades/ticks",
            {"market": "KRW-BTC", "count": "10", "cursor": "123"},
        ),
        (
            "candles",
            ["KRW-BTC", "minutes/1"],
            {"count": 10, "to": "2026-12-01T00:00:00Z"},
            "/v1/candles/minutes/1",
            {"market": "KRW-BTC", "count": "10", "to": "2026-12-01T00:00:00Z"},
        ),
        ("accounts", [], {}, "/v1/accounts", {}),
        ("order_chance", ["KRW-BTC"], {}, "/v1/orders/chance", {"market": "KRW-BTC"}),
        ("open_orders", [], {"states": ["wait", "watch"]}, "/v1/orders/open", {"states[]": "watch"}),
        (
            "closed_orders",
            [],
            {"start_time": "2026-12-01T00:00:00+09:00"},
            "/v1/orders/closed",
            {"start_time": "2026-12-01T00:00:00+09:00"},
        ),
    ],
)
async def test_upbit_official_query_paths(method, args, kwargs, path, query):
    requests = []

    def handle(req):
        requests.append(req)
        return httpx.Response(200, json=[])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        assert await getattr(upbit(client), method)(*args, **kwargs) == []
    assert requests[0].url.path == path
    for key, value in query.items():
        assert requests[0].url.params.get_list(key)[-1] == value
    if method == "open_orders":
        claims = jwt.decode(requests[0].headers["Authorization"][7:], "s" * 64, algorithms=["HS512"])
        assert claims["query_hash"] == hashlib.sha512(b"states[]=wait&states[]=watch").hexdigest()


async def test_upbit_cancel_and_replace_uses_actual_combined_endpoint():
    requests = []

    def handle(req):
        requests.append(req)
        return httpx.Response(200, json={"uuid": "old", "new_order_uuid": "new"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        broker = upbit(client, write_enabled=True)
        await broker.cancel("old")
        await broker.modify(
            "old",
            {"new_ord_type": "limit", "new_volume": "remain_only", "new_price": "70000", "new_identifier": "intent-2"},
        )
    assert requests[0].method == "DELETE"
    assert requests[0].url.params["uuid"] == "old"
    assert requests[1].url.path == "/v1/orders/cancel_and_new"
    assert json.loads(requests[1].content)["prev_order_uuid"] == "old"


async def test_toss_oauth_form_cached_and_account_header_scoped():
    requests = []

    def handle(req):
        requests.append(req)
        if req.url.path == "/oauth2/token":
            return httpx.Response(
                200, json={"access_token": "issued-token", "token_type": "Bearer", "expires_in": 86400}
            )
        return httpx.Response(200, json={"result": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        broker = TossBroker(
            client, client_id="test-client", client_secret="test-secret", account_seq=3, limiter=Clock().limiter()
        )
        await broker.accounts()
        await broker.holdings()
        assert "test-secret" not in repr(broker)
        assert "issued-token" not in repr(broker)
    assert len(requests) == 3
    assert requests[0].headers["content-type"] == "application/x-www-form-urlencoded"
    assert requests[0].content == b"grant_type=client_credentials&client_id=test-client&client_secret=test-secret"
    assert "Authorization" not in requests[0].headers
    assert requests[1].headers["Authorization"] == "Bearer issued-token"
    assert "X-Tossinvest-Account" not in requests[1].headers
    assert requests[2].headers["X-Tossinvest-Account"] == "3"


@pytest.mark.parametrize(
    "method,args,kwargs,path,query",
    [
        ("instruments", ["NASDAQ"], {}, "/api/v1/stocks/all", {"market": "NASDAQ"}),
        ("stocks", [["AAPL"]], {}, "/api/v1/stocks", {"symbols": "AAPL"}),
        ("tickers", [["005930", "AAPL"]], {}, "/api/v1/prices", {"symbols": "005930,AAPL"}),
        ("orderbook", ["AAPL"], {}, "/api/v1/orderbook", {"symbol": "AAPL"}),
        ("trades", ["AAPL"], {"count": 10}, "/api/v1/trades", {"symbol": "AAPL", "count": "10"}),
        (
            "candles",
            ["AAPL", "1m"],
            {"before": "2026-12-01T00:00:00Z"},
            "/api/v1/candles",
            {"symbol": "AAPL", "interval": "1m", "before": "2026-12-01T00:00:00Z"},
        ),
        ("accounts", [], {}, "/api/v1/accounts", {}),
        ("holdings", [], {}, "/api/v1/holdings", {}),
        (
            "orders",
            [],
            {"status": "CLOSED", "cursor": "opaque"},
            "/api/v1/orders",
            {"status": "CLOSED", "cursor": "opaque"},
        ),
        ("buying_power", ["USD"], {}, "/api/v1/buying-power", {"currency": "USD"}),
        ("exchange_rate", ["USD", "KRW"], {}, "/api/v1/exchange-rate", {"baseCurrency": "USD", "quoteCurrency": "KRW"}),
        ("market_calendar", ["US"], {}, "/api/v1/market-calendar/US", {}),
    ],
)
async def test_toss_query_contract_preserves_envelope(method, args, kwargs, path, query):
    requests = []

    def handle(req):
        requests.append(req)
        return httpx.Response(200, json={"result": {"futureField": "keep"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        assert await getattr(toss(client), method)(*args, **kwargs) == {"result": {"futureField": "keep"}}
    assert requests[0].url.host == "openapi.tossinvest.com"
    assert requests[0].url.path == path
    for key, value in query.items():
        assert requests[0].url.params[key] == value


async def test_toss_order_paths_and_unknown_submission_requires_reconciliation():
    requests = []

    def handle(req):
        requests.append(req)
        return httpx.Response(200, json={"result": {"orderId": "opaque-id", "clientOrderId": "intent-1"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        broker = toss(client, write_enabled=True)
        await broker.submit(
            {
                "clientOrderId": "intent-1",
                "symbol": "005930",
                "side": "BUY",
                "orderType": "LIMIT",
                "quantity": "10",
                "price": "70000",
            }
        )
        await broker.lookup("intent-1", "opaque-id")
        await broker.modify("opaque-id", {"orderType": "LIMIT", "quantity": "15", "price": "71000"})
        await broker.cancel("opaque-id")
        with pytest.raises(ReconciliationRequired):
            await broker.lookup("unknown-without-broker-id")
    assert [r.url.path for r in requests] == [
        "/api/v1/orders",
        "/api/v1/orders/opaque-id",
        "/api/v1/orders/opaque-id/modify",
        "/api/v1/orders/opaque-id/cancel",
    ]
    assert [r.method for r in requests] == ["POST", "GET", "POST", "POST"]


@pytest.mark.parametrize("factory", [upbit, toss])
async def test_timeout_does_not_retry_order(factory):
    requests = []

    def handle(req):
        requests.append(req)
        raise httpx.ReadTimeout("uncertain", request=req)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        broker = factory(client, write_enabled=True)
        body = (
            {"identifier": "i", "market": "KRW-BTC", "side": "bid", "ord_type": "price", "price": "5000"}
            if factory == upbit
            else {
                "clientOrderId": "i",
                "symbol": "AAPL",
                "side": "BUY",
                "orderType": "LIMIT",
                "quantity": "1",
                "price": "100",
            }
        )
        with pytest.raises(httpx.ReadTimeout):
            await broker.submit(body)
    assert len(requests) == 1


@pytest.mark.parametrize("status", [429, 418])
async def test_rate_limit_blocks_next_request_without_retrying(status):
    clock = Clock()
    requests = []

    def handle(req):
        requests.append(req)
        if len(requests) == 1:
            return httpx.Response(status, headers={"Retry-After": "7"}, json={"error": {"name": "too_many_requests"}})
        return httpx.Response(200, json=[])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        broker = UpbitBroker(client, limiter=clock.limiter())
        with pytest.raises(BrokerError) as err:
            await broker.tickers(["KRW-BTC"])
        assert err.value.status == status
        assert len(requests) == 1
        await broker.tickers(["KRW-BTC"])
    assert clock.now >= 7


async def test_upbit_empty_remaining_and_toss_reset_header_delay_next_request():
    for factory, headers in [
        (UpbitBroker, {"Remaining-Req": "group=ticker; min=1800; sec=0"}),
        (TossBroker, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "3"}),
    ]:
        clock = Clock()

        def handle(req, response_headers=headers):
            return httpx.Response(200, headers=response_headers, json=[])

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            kwargs = {"access_token": "t"} if factory == TossBroker else {}
            broker = factory(client, limiter=clock.limiter(), **kwargs)
            await broker.tickers(["AAPL"])
            await broker.tickers(["AAPL"])
        assert clock.now >= (3 if factory == TossBroker else 1)


async def test_toss_candles_and_orders_paginate_using_official_cursors():
    requests = []

    def handle(req):
        requests.append(req)
        if req.url.path.endswith("candles"):
            before = req.url.params.get("before")
            return httpx.Response(
                200,
                json={
                    "result": {
                        "candles": [
                            {
                                "timestamp": before or "2026-12-02T00:00:00Z",
                                "openPrice": "100",
                                "highPrice": "110",
                                "lowPrice": "90",
                                "closePrice": "105",
                                "volume": "10",
                                "currency": "USD",
                            }
                        ],
                        "nextBefore": None if before else "2026-12-01T00:00:00Z",
                    }
                },
            )
        cursor = req.url.params.get("cursor")
        return httpx.Response(
            200,
            json={
                "result": {
                    "orders": [{"orderId": "second" if cursor else "first"}],
                    "nextCursor": None if cursor else "page-two",
                    "hasNext": not bool(cursor),
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        broker = toss(client)
        candles = [x async for x in broker.iter_candles("AAPL", "1d")]
        orders = [x async for x in broker.iter_orders(status="CLOSED")]
    assert len(candles) == 2
    assert requests[1].url.params["before"] == "2026-12-01T00:00:00Z"
    assert [x["orderId"] for x in orders] == ["first", "second"]


class Socket:
    def __init__(self, frames):
        self.frames = iter(frames)
        self.sent = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def send(self, message):
        self.sent.append(json.loads(message))

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return json.dumps(next(self.frames)).encode()
        except StopIteration:
            raise StopAsyncIteration from None


@pytest.mark.parametrize(
    "factory,subscription,url",
    [
        (upbit, [{"type": "ticker", "codes": ["KRW-BTC"]}], "wss://api.upbit.com/websocket/v1"),
        (toss, [{"type": "trade:us", "codes": ["AAPL"]}], "wss://openapi-ws.tossinvest.com/ws/v1"),
    ],
)
async def test_websocket_sends_real_subscription_and_surfaces_disconnect(factory, subscription, url):
    socket = Socket([{"type": "message", "data": {"price": "100"}}])
    connections = []

    def connect(target, **kwargs):
        connections.append((target, kwargs))
        return socket

    async with httpx.AsyncClient() as client:
        broker = factory(client)
        stream = broker.stream(subscription, connect=connect)
        assert (await anext(stream))["data"]["price"] == "100"
        with pytest.raises(StreamDisconnected):
            await anext(stream)
    assert connections[0][0] == url
    assert subscription[0] in socket.sent[0]
    assert connections[0][1]["ping_interval"] <= 60


async def test_missing_credentials_fail_before_network():
    async with httpx.AsyncClient() as client:
        with pytest.raises(AuthenticationRequired):
            await UpbitBroker(client).accounts()
        with pytest.raises(AuthenticationRequired):
            await TossBroker(client).accounts()
