"""Read-only dashboard quotes, separate from the order engine and AI context."""

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx

WATCHLIST = (
    ("KRW-BTC", "비트코인", "CRYPTO"),
    ("KRW-ETH", "이더리움", "CRYPTO"),
    ("KRW-SOL", "솔라나", "CRYPTO"),
    ("KRW-XRP", "리플", "CRYPTO"),
    ("SPCX", "SpaceX", "US"),
    ("AAPL", "Apple", "US"),
    ("NVDA", "NVIDIA", "US"),
    ("TSLA", "Tesla", "US"),
    ("GOOGL", "Alphabet (Google)", "US"),
    ("ANT", "Anthropic", "US"),
    ("IONQ", "IonQ", "US"),
    ("ORCL", "Oracle", "US"),
    ("005380", "현대차", "KR"),
    ("005930", "삼성전자", "KR"),
    ("003550", "LG", "KR"),
    ("000660", "SK하이닉스", "KR"),
)


def positive_price(value):
    price = Decimal(str(value))
    if not price.is_finite() or price <= 0:
        raise ValueError("invalid quote price")
    return price


def stock_quote(data, symbol, currency):
    chart = data["chart"]["result"][0]
    meta = chart["meta"]
    if meta["symbol"] != symbol or meta["currency"] != currency:
        raise ValueError("quote identity mismatch")
    price = positive_price(meta["regularMarketPrice"])
    stamp = datetime.fromtimestamp(meta["regularMarketTime"], timezone.utc)
    exchange_zone = ZoneInfo("America/New_York" if currency == "USD" else "Asia/Seoul")
    session_date = stamp.astimezone(exchange_zone).date()
    closes = chart.get("indicators", {}).get("quote", [{}])[0].get("close", [])
    prior = [
        (ts, close)
        for ts, close in zip(chart.get("timestamp", []), closes, strict=False)
        if close is not None and datetime.fromtimestamp(ts, exchange_zone).date() < session_date
    ]
    change = float((price / positive_price(max(prior)[1]) - 1) * 100) if prior else None
    return dict(price=str(price), ts=stamp.isoformat(), change_pct=change, volume=meta.get("regularMarketVolume"))


class PublicWatchlist:
    def __init__(self, client):
        self.client = client
        self.chart_cache = {}
        self.chart_lock = asyncio.Lock()
        self.quotes = {
            symbol: dict(
                symbol=symbol,
                name=name,
                market=market,
                currency="USD" if market == "US" else "KRW",
                source="Upbit" if market == "CRYPTO" else "Yahoo Finance",
                price=None,
                status="pending",
            )
            for symbol, name, market in WATCHLIST
        }

    async def chart(self, symbol, period, *, before=None):
        if symbol not in self.quotes or period not in CHART_INTERVALS:
            raise KeyError("unsupported chart")
        wall_now = int(datetime.now(timezone.utc).timestamp())
        if before is not None and not 0 < before <= wall_now:
            raise ValueError("invalid chart cursor")
        key = symbol, period, before
        async with self.chart_lock:
            now = asyncio.get_running_loop().time()
            cached = self.chart_cache.get(key)
            if cached and now - cached[0] < (30 if period == "live" else 90):
                return cached[1]
            item = self.quotes[symbol]
            interval, count, stock_interval, stock_range = CHART_INTERVALS[period]
            points = []
            if item["market"] == "CRYPTO":
                query = {"market": symbol, "count": count}
                if before is not None:
                    query["to"] = datetime.fromtimestamp(before, timezone.utc).isoformat()
                response = await self.client.get(
                    "https://api.upbit.com/v1/candles/" + interval,
                    params=query,
                    timeout=8,
                )
                response.raise_for_status()
                for row in reversed(response.json()):
                    ts = datetime.fromisoformat(row["candle_date_time_utc"]).replace(tzinfo=timezone.utc).timestamp()
                    points.append(
                        candle(
                            ts,
                            row["opening_price"],
                            row["high_price"],
                            row["low_price"],
                            row["trade_price"],
                            row.get("candle_acc_trade_volume"),
                        )
                    )
            else:
                ticker = symbol + ".KS" if item["market"] == "KR" else symbol
                query = {"interval": stock_interval, "includePrePost": "false"}
                if before is None:
                    query["range"] = stock_range
                else:
                    page_days, max_days = STOCK_HISTORY[stock_interval]
                    start = max(wall_now - max_days * 86400, before - page_days * 86400)
                    if start >= before:
                        return {"symbol": symbol, "currency": item["currency"], "source": item["source"], "points": []}
                    query.update(period1=start, period2=before)
                response = await self.client.get(
                    "https://query1.finance.yahoo.com/v8/finance/chart/" + quote(ticker, safe=""),
                    params=query,
                    headers={"User-Agent": "Mozilla/5.0"},
                    timeout=8,
                )
                response.raise_for_status()
                data = response.json()["chart"]["result"][0]
                meta = data["meta"]
                if meta["symbol"] != ticker or meta["currency"] != item["currency"]:
                    raise ValueError("chart identity mismatch")
                series = data["indicators"]["quote"][0]
                columns = [series[k] for k in ("open", "high", "low", "close", "volume")]
                for row in zip(data.get("timestamp", []), *columns, strict=True):
                    if all(value is not None for value in row[1:5]):
                        points.append(candle(*row))
            if before is not None:
                points = [point for point in points if point["t"] < before]
            elif not points:
                raise ValueError("no chart data")
            points = sorted({p["t"]: p for p in points}.values(), key=lambda p: p["t"])
            result = {"symbol": symbol, "currency": item["currency"], "source": item["source"], "points": points}
            if len(self.chart_cache) >= 160:
                self.chart_cache.pop(next(iter(self.chart_cache)))
            self.chart_cache[key] = (now, result)
            return result

    async def crypto(self):
        symbols = [symbol for symbol, _, market in WATCHLIST if market == "CRYPTO"]
        try:
            response = await self.client.get("https://api.upbit.com/v1/ticker", params={"markets": ",".join(symbols)})
            response.raise_for_status()
            rows = {row["market"]: row for row in response.json()}
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            rows = {}
        for symbol in symbols:
            try:
                row = rows[symbol]
                stamp = datetime.fromtimestamp(row["trade_timestamp"] / 1000, timezone.utc)
                self.quotes[symbol].update(
                    price=str(positive_price(row["trade_price"])),
                    ts=stamp.isoformat(),
                    change_pct=100 * row["signed_change_rate"],
                    volume=row.get("acc_trade_volume_24h"),
                    status="exchange",
                )
            except (ValueError, KeyError, TypeError, ArithmeticError, OSError):
                self.quotes[symbol]["status"] = "unavailable"

    async def stocks(self):
        limit = asyncio.Semaphore(3)

        async def fetch(symbol, market):
            item = self.quotes[symbol]
            key = symbol + ".KS" if market == "KR" else symbol
            async with limit:
                try:
                    response = await self.client.get(
                        "https://query1.finance.yahoo.com/v8/finance/chart/" + quote(key, safe=""),
                        params={"interval": "1d", "range": "5d"},
                        headers={"User-Agent": "Mozilla/5.0"},
                        timeout=8,
                    )
                    response.raise_for_status()
                    item.update(stock_quote(response.json(), key, item["currency"]), status="reference")
                except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError, ArithmeticError, OSError):
                    item["status"] = "unavailable"

        await asyncio.gather(*(fetch(symbol, market) for symbol, _, market in WATCHLIST if market != "CRYPTO"))


# Upbit/Yahoo intervals are fixed to avoid forwarding arbitrary request paths.
# Conservative lookback bounds for the display provider's intraday intervals.
STOCK_HISTORY = {"1m": (7, 14), "5m": (7, 59), "60m": (21, 180), "1d": (90, 3650)}

CHART_INTERVALS = {
    "live": ("minutes/1", 120, "1m", "1d"),
    "1d": ("minutes/15", 96, "5m", "1d"),
    "1w": ("minutes/60", 168, "60m", "5d"),
    "1m": ("days", 30, "1d", "1mo"),
    "3m": ("days", 90, "1d", "3mo"),
}


def candle(ts, o, h, low, close, volume):
    values = [float(positive_price(x)) for x in (o, h, low, close)]
    if not values[2] <= min(values[0], values[3]) <= max(values[0], values[3]) <= values[1]:
        raise ValueError("invalid OHLC")
    return {"t": int(ts), **dict(zip(("o", "h", "l", "c"), values, strict=True)), "v": volume}
