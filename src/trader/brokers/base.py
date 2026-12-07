"""Small transport contract shared by the official broker adapters."""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import AsyncIterator, Protocol

import httpx
from pydantic import SecretStr
from websockets.exceptions import ConnectionClosed


class BrokerError(RuntimeError):
    """Sanitized remote error; deliberately excludes response body and credentials."""

    def __init__(self, status: int, code: str = "broker_error"):
        self.status = status
        self.code = code if re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", str(code)) else "broker_error"
        super().__init__(f"Broker request failed: HTTP {status}, {self.code}")


class WritesDisabled(PermissionError):
    pass


class AuthenticationRequired(PermissionError):
    pass


class ReconciliationRequired(RuntimeError):
    pass


class StreamDisconnected(ConnectionError):
    pass


class Broker(Protocol):
    async def submit(self, order: dict) -> dict: ...
    async def lookup(self, client_id: str, broker_id: str | None = None) -> dict | None: ...
    async def cancel(self, broker_id: str) -> dict: ...


def secret(value: str | SecretStr) -> SecretStr:
    return value if isinstance(value, SecretStr) else SecretStr(value)


def clean(params: dict | None) -> dict:
    return {k: v for k, v in (params or {}).items() if v is not None}


def bounded_count(value: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise ValueError(f"count must be an integer in 1..{maximum}")
    return value


def positive_decimal(value, field: str):
    from decimal import Decimal, InvalidOperation

    if not isinstance(value, str) or not re.fullmatch(r"\d+(\.\d+)?", value):
        raise ValueError(f"{field} must be a positive decimal string")
    try:
        number = Decimal(value)
        if not number.is_finite() or number <= 0:
            raise ValueError(f"{field} must be positive and finite")
    except InvalidOperation:
        raise ValueError(f"Invalid {field}") from None
    return number


class RateLimiter:
    """Conservative per-adapter budget; share the instance across clients using one account/IP.

    Defaults to one request per second across all endpoint groups. No request is retried.
    A server limit pauses future requests; 418 without Retry-After locks until process restart.
    """

    def __init__(self, interval: float = 1.0, *, clock=time.monotonic, sleep=asyncio.sleep):
        if not math.isfinite(interval) or interval < 0:
            raise ValueError("interval must be nonnegative and finite")
        self.interval = interval
        self._clock = clock
        self._sleep = sleep
        self._next = 0.0
        self._blocked = False
        self._lock = asyncio.Lock()

    async def acquire(self):
        async with self._lock:
            if self._blocked:
                raise BrokerError(418, "ip_blocked_operator_action_required")
            while self._next > self._clock():
                await self._sleep(self._next - self._clock())
            self._next = self._clock() + self.interval

    def observe(self, response: httpx.Response):
        delay = 0.0
        retry = response.headers.get("Retry-After")
        if retry:
            try:
                delay = float(retry)
            except ValueError:
                try:
                    delay = (parsedate_to_datetime(retry) - datetime.now(timezone.utc)).total_seconds()
                except (ValueError, TypeError, OverflowError):
                    delay = 0.0
        if not math.isfinite(delay) or delay < 0:
            delay = 0.0
        if response.status_code == 418 and not delay:
            self._blocked = True
        if response.status_code == 429:
            delay = max(delay, 1.0)
        if re.search(r"(?:^|;)\s*sec=0(?:;|$)", response.headers.get("Remaining-Req", "")):
            delay = max(delay, 1.0)
        if response.headers.get("X-RateLimit-Remaining") == "0":
            try:
                reset = float(response.headers.get("X-RateLimit-Reset", "1"))
                delay = max(delay, reset if math.isfinite(reset) else 1.0)
            except ValueError:
                delay = max(delay, 1.0)
        self._next = max(self._next, self._clock() + delay)


class HTTPBroker:
    def __init__(self, client: httpx.AsyncClient, *, write_enabled=False, limiter=None):
        self._client = client
        self.write_enabled = bool(write_enabled)
        self.limiter = limiter or RateLimiter()

    def _write_gate(self):
        if not self.write_enabled:
            raise WritesDisabled("Real broker writes are disabled")

    async def _send(self, method: str, url: str, **kwargs):
        await self.limiter.acquire()
        # Keep transport exceptions intact: a timeout after an order send is uncertain.
        response = await self._client.request(method, url, timeout=15.0, follow_redirects=False, **kwargs)
        self.limiter.observe(response)
        try:
            data = response.json()
        except ValueError:
            raise BrokerError(response.status_code, "invalid_json_response") from None
        error = data.get("error") if isinstance(data, dict) else None
        if response.status_code >= 300 or error:
            code = (error.get("code") or error.get("name") or "broker_error") if isinstance(error, dict) else error
            raise BrokerError(response.status_code, code or "broker_error")
        if not isinstance(data, (dict, list)):
            raise BrokerError(response.status_code, "invalid_response_shape")
        return data


async def receive_stream(socket) -> AsyncIterator[dict | list]:
    """Never silently return on a dropped stream; caller must stop trading and reconcile."""
    try:
        async for raw in socket:
            try:
                item = json.loads(raw)
            except (ValueError, TypeError):
                raise BrokerError(0, "invalid_websocket_json") from None
            if not isinstance(item, (dict, list)):
                raise BrokerError(0, "invalid_websocket_shape")
            if isinstance(item, dict):
                err = item.get("error")
                if err:
                    code = err.get("code") or err.get("name") if isinstance(err, dict) else "stream_error"
                    raise BrokerError(0, code or "stream_error")
                if item.get("type") == "subscriptions" and item.get("rejected"):
                    raise BrokerError(0, "subscription_rejected")
            yield item
    except ConnectionClosed:
        raise StreamDisconnected("Broker WebSocket disconnected; reconcile before resuming") from None
    raise StreamDisconnected("Broker WebSocket closed; reconcile before resuming")
