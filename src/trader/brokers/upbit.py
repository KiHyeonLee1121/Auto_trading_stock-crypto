"""Upbit Korea REST + WebSocket adapter. Official paths verified 2026-12-07."""

from __future__ import annotations

import hashlib
import json
import uuid
from urllib.parse import unquote, urlencode

import jwt
from websockets.asyncio.client import connect as ws_connect

from .base import (
    AuthenticationRequired,
    BrokerError,
    HTTPBroker,
    bounded_count,
    clean,
    positive_decimal,
    receive_stream,
    secret,
)


class UpbitBroker(HTTPBroker):
    REST_URL = "https://api.upbit.com"
    WS_URL = "wss://api.upbit.com/websocket/v1"

    def __init__(self, client, access_key="", secret_key="", *, write_enabled=False, limiter=None):
        super().__init__(client, write_enabled=write_enabled, limiter=limiter)
        self._access_key = secret(access_key)
        self._secret_key = secret(secret_key)

    def _authorization(self, params=None):
        if not self._access_key.get_secret_value() or not self._secret_key.get_secret_value():
            raise AuthenticationRequired("Upbit access key and secret key are required")
        payload = {"access_key": self._access_key.get_secret_value(), "nonce": str(uuid.uuid4())}
        if params:
            query = unquote(urlencode(params, doseq=True))
            payload.update(query_hash=hashlib.sha512(query.encode("utf-8")).hexdigest(), query_hash_alg="SHA512")
        return "Bearer " + jwt.encode(payload, self._secret_key.get_secret_value(), algorithm="HS512")

    async def _request(self, method, path, *, params=None, body=None, private=False, write=False):
        if write:
            self._write_gate()
        params, body = clean(params), clean(body)
        headers = {"Authorization": self._authorization(body or params)} if private else {}
        kwargs = {"headers": headers}
        if method == "POST":
            kwargs["json"] = body
        elif params:
            kwargs["params"] = list(
                (k, value) for k, v in params.items() for value in (v if isinstance(v, list) else [v])
            )
        return await self._send(method, self.REST_URL + path, **kwargs)

    async def instruments(self, *, is_details=True):
        return await self._request("GET", "/v1/market/all", params={"is_details": str(is_details).lower()})

    async def tickers(self, markets):
        return await self._request("GET", "/v1/ticker", params={"markets": ",".join(markets)})

    async def orderbook(self, markets, *, level=None):
        return await self._request("GET", "/v1/orderbook", params={"markets": ",".join(markets), "level": level})

    async def orderbook_instruments(self, markets):
        return await self._request("GET", "/v1/orderbook/instruments", params={"markets": ",".join(markets)})

    async def trades(self, market, *, count=100, cursor=None, to=None, days_ago=None):
        return await self._request(
            "GET",
            "/v1/trades/ticks",
            params={
                "market": market,
                "count": bounded_count(count, 500),
                "cursor": cursor,
                "to": to,
                "days_ago": days_ago,
            },
        )

    async def candles(self, market, interval="minutes/1", *, count=200, to=None):
        allowed = {"seconds", "days", "weeks", "months", "years"} | {
            f"minutes/{x}" for x in [1, 3, 5, 10, 15, 30, 60, 240]
        }
        if interval not in allowed:
            raise ValueError("Unsupported Upbit candle interval")
        return await self._request(
            "GET", "/v1/candles/" + interval, params={"market": market, "count": bounded_count(count, 200), "to": to}
        )

    async def iter_candles(self, market, interval="minutes/1", *, count=200, to=None, max_pages=100):
        seen = set()
        for _ in range(bounded_count(max_pages, 10000)):
            page = await self.candles(market, interval, count=count, to=to)
            if not isinstance(page, list):
                raise BrokerError(200, "invalid_candle_page")
            if not page:
                return
            for candle in page:
                key = candle["candle_date_time_utc"]
                if key not in seen:
                    seen.add(key)
                    yield candle
            cursor = min(c["candle_date_time_utc"] for c in page) + "Z"
            if cursor == to:
                raise BrokerError(200, "repeating_candle_cursor")
            to = cursor
            if len(page) < count:
                return

    async def accounts(self):
        return await self._request("GET", "/v1/accounts", private=True)

    async def holdings(self):
        return await self.accounts()

    async def order_chance(self, market):
        return await self._request("GET", "/v1/orders/chance", params={"market": market}, private=True)

    async def open_orders(self, *, market=None, state=None, states=None, page=None, limit=None, order_by=None):
        if state is not None and states is not None:
            raise ValueError("state and states are mutually exclusive")
        return await self._request(
            "GET",
            "/v1/orders/open",
            private=True,
            params={
                "market": market,
                "state": state,
                "states[]": states,
                "page": page,
                "limit": limit,
                "order_by": order_by,
            },
        )

    async def closed_orders(
        self, *, market=None, state=None, states=None, start_time=None, end_time=None, limit=None, order_by=None
    ):
        if state is not None and states is not None:
            raise ValueError("state and states are mutually exclusive")
        return await self._request(
            "GET",
            "/v1/orders/closed",
            private=True,
            params={
                "market": market,
                "state": state,
                "states[]": states,
                "start_time": start_time,
                "end_time": end_time,
                "limit": limit,
                "order_by": order_by,
            },
        )

    async def lookup(self, client_id, broker_id=None):
        if not (client_id or broker_id):
            raise ValueError("Order identifier is required")
        try:
            return await self._request(
                "GET", "/v1/order", private=True, params={"uuid": broker_id} if broker_id else {"identifier": client_id}
            )
        except BrokerError as err:
            if err.status == 404 and err.code == "order_not_found":
                return None
            raise

    async def submit(self, order: dict):
        self._write_gate()
        body = clean(order)
        if not body.get("identifier"):
            raise ValueError("Persistent identifier is required before submission")
        if not body.get("market") or body.get("side") not in {"bid", "ask"}:
            raise ValueError("market and valid side are required")
        kind, side = body.get("ord_type"), body["side"]
        if kind not in {"limit", "price", "market", "best"}:
            raise ValueError("Unsupported Upbit order type")
        if kind == "price" and side != "bid" or kind == "market" and side != "ask":
            raise ValueError("Upbit market buy uses price; market sell uses market")
        needs_volume = kind in {"limit", "market"} or kind == "best" and side == "ask"
        needs_price = kind in {"limit", "price"} or kind == "best" and side == "bid"
        for field, required in [("volume", needs_volume), ("price", needs_price)]:
            if required:
                positive_decimal(body.get(field), field)
            elif field in body:
                raise ValueError(f"{field} is not allowed for this order type")
        if kind == "best" and body.get("time_in_force") not in {"ioc", "fok"}:
            raise ValueError("best requires ioc or fok")
        if body.get("time_in_force") == "post_only" and body.get("smp_type") != "none":
            raise ValueError("post_only requires explicit smp_type=none under current API defaults")
        return await self._request("POST", "/v1/orders", body=body, private=True, write=True)

    async def cancel(self, broker_id):
        self._write_gate()
        if not broker_id:
            raise ValueError("broker_id is required")
        return await self._request("DELETE", "/v1/order", params={"uuid": broker_id}, private=True, write=True)

    async def cancel_by_identifier(self, client_id):
        self._write_gate()
        if not client_id:
            raise ValueError("client_id is required")
        return await self._request("DELETE", "/v1/order", params={"identifier": client_id}, private=True, write=True)

    async def modify(self, broker_id, changes):
        """Official cancel-and-new operation, NOT in-place amendment; returns old and new IDs."""
        self._write_gate()
        if not broker_id or not changes.get("new_identifier") or not changes.get("new_ord_type"):
            raise ValueError("broker_id, new_identifier and new_ord_type are required")
        if any(not key.startswith("new_") for key in changes):
            raise ValueError("Only new_* fields are allowed in changes")
        return await self._request(
            "POST",
            "/v1/orders/cancel_and_new",
            body={"prev_order_uuid": broker_id, **changes},
            private=True,
            write=True,
        )

    async def stream(self, subscriptions, *, private=False, connect=ws_connect):
        allowed = (
            {"myOrder", "myAsset"}
            if private
            else {"ticker", "trade", "orderbook"}
            | {f"candle.{unit}" for unit in ["1s", "1m", "3m", "5m", "10m", "15m", "30m", "60m", "240m"]}
        )
        if not subscriptions or any(s.get("type") not in allowed for s in subscriptions):
            raise ValueError("Unsupported subscription for selected Upbit endpoint")
        headers = {"Authorization": self._authorization()} if private else {}
        request = [{"ticket": str(uuid.uuid4())}, *subscriptions, {"format": "DEFAULT"}]
        async with connect(
            self.WS_URL + ("/private" if private else ""),
            additional_headers=headers,
            ping_interval=30,
            ping_timeout=15,
            open_timeout=15,
            max_queue=128,
        ) as socket:
            await socket.send(json.dumps(request))
            async for message in receive_stream(socket):
                yield message
