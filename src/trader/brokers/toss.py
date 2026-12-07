"""Toss Securities OpenAPI v1.2.32 and canonical AsyncAPI adapter.

Only REST trading and data scopes are exposed. Responses retain the official result envelope.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from urllib.parse import quote

from websockets.asyncio.client import connect as ws_connect

from .base import (
    AuthenticationRequired,
    BrokerError,
    HTTPBroker,
    ReconciliationRequired,
    bounded_count,
    clean,
    positive_decimal,
    receive_stream,
    secret,
)


class TossBroker(HTTPBroker):
    REST_URL = "https://openapi.tossinvest.com"
    WS_URL = "wss://openapi-ws.tossinvest.com/ws/v1"

    def __init__(
        self,
        client,
        client_id="",
        client_secret="",
        account_seq=None,
        *,
        access_token="",
        token_expires_at=None,
        write_enabled=False,
        limiter=None,
    ):
        super().__init__(client, write_enabled=write_enabled, limiter=limiter)
        self._client_id = secret(client_id)
        self._client_secret = secret(client_secret)
        self._access_token = secret(access_token)
        self._token_expires_at = token_expires_at
        self._account_seq = account_seq
        self._auth_lock = asyncio.Lock()

    async def authenticate(self, *, force=False):
        """Cache one access token; minting another invalidates the prior token server-side."""
        async with self._auth_lock:
            if (
                not force
                and self._access_token.get_secret_value()
                and (self._token_expires_at is None or time.time() < self._token_expires_at - 60)
            ):
                return
            if not self._client_id.get_secret_value() or not self._client_secret.get_secret_value():
                raise AuthenticationRequired("Toss client credentials or unexpired access token are required")
            data = await self._send(
                "POST",
                self.REST_URL + "/oauth2/token",
                data={
                    "grant_type": "client_credentials",
                    "client_id": self._client_id.get_secret_value(),
                    "client_secret": self._client_secret.get_secret_value(),
                },
            )
            if not isinstance(data, dict) or data.get("token_type") != "Bearer" or not data.get("access_token"):
                raise BrokerError(200, "invalid_oauth_response")
            expires = data.get("expires_in")
            if not isinstance(expires, (int, float)) or expires <= 0:
                raise BrokerError(200, "invalid_oauth_expiry")
            self._access_token = secret(data["access_token"])
            self._token_expires_at = time.time() + expires

    async def _request(self, method, path, *, params=None, body=None, account=False, write=False):
        if write:
            self._write_gate()
        if account and (self._account_seq is None or not str(self._account_seq).isdigit()):
            raise AuthenticationRequired("Select accountSeq from accounts() first")
        await self.authenticate()
        headers = {"Authorization": "Bearer " + self._access_token.get_secret_value()}
        if account:
            headers["X-Tossinvest-Account"] = str(self._account_seq)
        kwargs = {"headers": headers, "params": clean(params)}
        if method == "POST":
            kwargs["json"] = clean(body)
        try:
            return await self._send(method, self.REST_URL + path, **kwargs)
        except BrokerError as err:
            # Never automatically refresh and repeat an order. A caller may retry a read explicitly.
            if err.status == 401:
                self._access_token = secret("")
                self._token_expires_at = 0
            raise

    @staticmethod
    def _order_path(broker_id):
        if not isinstance(broker_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", broker_id):
            raise ValueError("Invalid Toss order ID")
        return "/api/v1/orders/" + quote(broker_id, safe="")

    async def instruments(self, market, *, status="ACTIVE", security_type=None, common_share=None):
        if market not in {"KOSPI", "KOSDAQ", "NYSE", "NASDAQ", "AMEX", "KR_ETC", "US_ETC"}:
            raise ValueError("Unsupported Toss market")
        return await self._request(
            "GET",
            "/api/v1/stocks/all",
            params={"market": market, "status": status, "securityType": security_type, "commonShare": common_share},
        )

    async def stocks(self, symbols):
        return await self._request("GET", "/api/v1/stocks", params={"symbols": ",".join(symbols)})

    async def tickers(self, symbols):
        return await self._request("GET", "/api/v1/prices", params={"symbols": ",".join(symbols)})

    async def orderbook(self, symbol):
        return await self._request("GET", "/api/v1/orderbook", params={"symbol": symbol})

    async def trades(self, symbol, *, count=50):
        return await self._request(
            "GET", "/api/v1/trades", params={"symbol": symbol, "count": bounded_count(count, 50)}
        )

    async def price_limits(self, symbol):
        return await self._request("GET", "/api/v1/price-limits", params={"symbol": symbol})

    async def candles(self, symbol, interval="1m", *, count=200, before=None, adjusted=True):
        if interval not in {"1m", "1d"}:
            raise ValueError("Toss supports 1m and 1d candle intervals")
        return await self._request(
            "GET",
            "/api/v1/candles",
            params={
                "symbol": symbol,
                "interval": interval,
                "count": bounded_count(count, 200),
                "before": before,
                "adjusted": adjusted,
            },
        )

    async def iter_candles(self, symbol, interval="1m", *, count=200, before=None, adjusted=True, max_pages=100):
        seen = set()
        cursors = {before} if before else set()
        for _ in range(bounded_count(max_pages, 10000)):
            response = await self.candles(symbol, interval, count=count, before=before, adjusted=adjusted)
            result = response.get("result", {})
            if "candles" not in result or "nextBefore" not in result:
                raise BrokerError(200, "invalid_candle_page")
            for candle in result["candles"]:
                if candle["timestamp"] not in seen:
                    seen.add(candle["timestamp"])
                    yield candle
            before = result["nextBefore"]
            if not before:
                return
            if before in cursors:
                raise BrokerError(200, "repeating_candle_cursor")
            cursors.add(before)

    async def accounts(self):
        return await self._request("GET", "/api/v1/accounts")

    async def holdings(self, symbol=None):
        return await self._request("GET", "/api/v1/holdings", params={"symbol": symbol}, account=True)

    async def buying_power(self, currency):
        return await self._request("GET", "/api/v1/buying-power", params={"currency": currency}, account=True)

    async def commissions(self):
        return await self._request("GET", "/api/v1/commissions", account=True)

    async def sellable_quantity(self, symbol):
        return await self._request("GET", "/api/v1/sellable-quantity", params={"symbol": symbol}, account=True)

    async def transactions(self, *, transaction_types=None, from_date=None, to_date=None, cursor=None, limit=20):
        return await self._request(
            "GET",
            "/api/v1/transactions",
            account=True,
            params={
                "transactionTypes": ",".join(transaction_types) if transaction_types else None,
                "from": from_date,
                "to": to_date,
                "cursor": cursor,
                "limit": bounded_count(limit, 100),
            },
        )

    async def exchange_rate(self, base_currency, quote_currency, *, date_time=None):
        """Reference display FX only. It is NOT an executable FX quote."""
        return await self._request(
            "GET",
            "/api/v1/exchange-rate",
            params={"baseCurrency": base_currency, "quoteCurrency": quote_currency, "dateTime": date_time},
        )

    async def market_calendar(self, country, *, date=None):
        if country not in {"KR", "US"}:
            raise ValueError("country must be KR or US")
        return await self._request("GET", "/api/v1/market-calendar/" + country, params={"date": date})

    async def orders(self, *, status="OPEN", symbol=None, from_date=None, to_date=None, cursor=None, limit=100):
        if status not in {"OPEN", "CLOSED"}:
            raise ValueError("status must be OPEN or CLOSED")
        return await self._request(
            "GET",
            "/api/v1/orders",
            account=True,
            params={
                "status": status,
                "symbol": symbol,
                "from": from_date,
                "to": to_date,
                "cursor": cursor,
                "limit": bounded_count(limit, 100),
            },
        )

    async def iter_orders(self, *, status="OPEN", max_pages=100, **kwargs):
        cursors = set()
        seen = set()
        for _ in range(bounded_count(max_pages, 10000)):
            response = await self.orders(status=status, **kwargs)
            result = response.get("result", {})
            if "orders" not in result or "hasNext" not in result:
                raise BrokerError(200, "invalid_order_page")
            for order in result["orders"]:
                if order["orderId"] not in seen:
                    seen.add(order["orderId"])
                    yield order
            if not result["hasNext"]:
                return
            cursor = result.get("nextCursor")
            if not cursor or cursor in cursors:
                raise BrokerError(200, "repeating_order_cursor")
            cursors.add(cursor)
            kwargs["cursor"] = cursor

    async def lookup(self, client_id, broker_id=None):
        if not broker_id:
            raise ReconciliationRequired(
                "Toss has no clientOrderId lookup endpoint. Unknown submission requires account/order reconciliation; do not resubmit."
            )
        try:
            return await self._request("GET", self._order_path(broker_id), account=True)
        except BrokerError as err:
            if err.status == 404 and err.code == "order-not-found":
                return None
            raise

    async def submit(self, order: dict):
        self._write_gate()
        body = clean(order)
        if not isinstance(body.get("clientOrderId"), str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,36}", body["clientOrderId"]
        ):
            raise ValueError("Persistent clientOrderId (1..36 characters) is required")
        if not body.get("symbol") or body.get("side") not in {"BUY", "SELL"}:
            raise ValueError("symbol and side are required")
        if body.get("orderType") not in {"LIMIT", "MARKET"}:
            raise ValueError("Unsupported orderType")
        if ("quantity" in body) == ("orderAmount" in body):
            raise ValueError("Exactly one of quantity or orderAmount is required")
        positive_decimal(body.get("quantity", body.get("orderAmount")), "quantity/orderAmount")
        if body["orderType"] == "LIMIT":
            positive_decimal(body.get("price"), "price")
            if "orderAmount" in body:
                raise ValueError("orderAmount requires MARKET")
        elif "price" in body:
            raise ValueError("MARKET does not accept price")
        if body.get("timeInForce", "DAY") not in {"DAY", "CLS", "OPG"}:
            raise ValueError("Unsupported timeInForce")
        return await self._request("POST", "/api/v1/orders", body=body, account=True, write=True)

    async def cancel(self, broker_id):
        self._write_gate()
        return await self._request("POST", self._order_path(broker_id) + "/cancel", body={}, account=True, write=True)

    async def modify(self, broker_id, changes):
        """KR quantity required; US quantity unsupported. Venue-specific checks remain server-side."""
        self._write_gate()
        if changes.get("orderType") not in {"LIMIT", "MARKET"}:
            raise ValueError("orderType is required")
        if changes["orderType"] == "LIMIT":
            positive_decimal(changes.get("price"), "price")
        elif "price" in changes:
            raise ValueError("MARKET does not accept price")
        if "quantity" in changes:
            quantity = positive_decimal(changes["quantity"], "quantity")
            if quantity != quantity.to_integral_value():
                raise ValueError("Modify quantity must be integral")
        return await self._request(
            "POST", self._order_path(broker_id) + "/modify", body=changes, account=True, write=True
        )

    async def stream(self, subscriptions, *, connect=ws_connect):
        allowed = {"trade:us", "trade:kr", "orderbook:us", "orderbook:kr", "personal:order"}
        if not subscriptions or any(s.get("type") not in allowed for s in subscriptions):
            raise ValueError("Unsupported Toss subscription")
        if any(not s.get("codes") or not all(isinstance(c, str) for c in s["codes"]) for s in subscriptions):
            raise ValueError("codes must be nonempty string arrays (accountSeq strings for personal:order)")
        if sum(len(s["codes"]) for s in subscriptions) > 100:
            raise ValueError("Toss maximum is 100 channel/code subscriptions")
        await self.authenticate()
        headers = {"Authorization": "Bearer " + self._access_token.get_secret_value()}
        async with connect(
            self.WS_URL, additional_headers=headers, ping_interval=30, ping_timeout=15, open_timeout=15, max_queue=128
        ) as socket:
            await socket.send(json.dumps(subscriptions))
            async for message in receive_stream(socket):
                yield message
