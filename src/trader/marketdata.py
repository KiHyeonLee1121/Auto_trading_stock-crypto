"""Point-in-time normalization. Calendar and FX failure always close equity trading."""

from datetime import datetime
from decimal import Decimal

from trader.domain import Tick


def aware(value):
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError("timezone required")
    return result


def regular_session(calendar, now):
    for key in ("today", "previousBusinessDay", "nextBusinessDay"):
        day = calendar.get(key) or {}
        session = (day.get("integrated") or day).get("regularMarket")
        if not session:
            continue
        try:
            start, end = aware(session["startTime"]), aware(session["endTime"])
            # Exclude closing auction when its boundary is supplied.
            if session.get("singlePriceAuctionStartTime"):
                end = aware(session["singlePriceAuctionStartTime"])
            if start <= now < end:
                return start, end
        except (KeyError, ValueError, TypeError):
            continue
    return None


def regular_session_open(calendar, now):
    return regular_session(calendar, now) is not None


def normalize_toss_tick(quote, book, fx, calendar, now, *, name="", volume=0):
    ts = aware(quote["timestamp"])
    book_ts = aware(book["timestamp"])
    if not -2 <= (now - ts).total_seconds() <= 30 or not -2 <= (now - book_ts).total_seconds() <= 30:
        raise ValueError("stale quotation/orderbook")
    currency = quote["currency"]
    price = Decimal(quote["lastPrice"])
    if book["currency"] != currency:
        raise ValueError("currency mismatch")
    asks, bids = book["asks"], book["bids"]
    if not asks or not bids:
        raise ValueError("empty orderbook")
    fx_rate = Decimal(1)
    fx_ts = now
    if currency == "USD":
        if fx["baseCurrency"] != "USD" or fx["quoteCurrency"] != "KRW":
            raise ValueError("FX direction mismatch")
        if not aware(fx["validFrom"]) <= now < aware(fx["validUntil"]):
            raise ValueError("expired FX")
        fx_rate = Decimal(fx["midRate"])
        fx_ts = aware(fx["validFrom"])
    bid_volume = sum(Decimal(x["volume"]) for x in bids)
    ask_volume = sum(Decimal(x["volume"]) for x in asks)
    session = regular_session(calendar, now)
    return Tick(
        symbol=quote["symbol"],
        name=name or quote["symbol"],
        market="US" if currency == "USD" else "KR",
        currency=currency,
        price=price,
        ts=min(ts, book_ts),
        bid=bids[0]["price"],
        ask=asks[0]["price"],
        volume=volume,
        liquidity_krw=min(bid_volume, ask_volume) * price * fx_rate,
        imbalance=float((bid_volume - ask_volume) / (bid_volume + ask_volume)) if bid_volume + ask_volume else 0,
        fx_rate=fx_rate,
        fx_ts=fx_ts,
        market_open=session is not None,
        minutes_since_open=(now - session[0]).total_seconds() / 60 if session else None,
        minutes_to_close=(session[1] - now).total_seconds() / 60 if session else None,
        source="toss-live",
    )
