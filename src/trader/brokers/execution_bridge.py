"""Opt-in live integration library; the shipped daemon never instantiates this bridge.

The caller must supply authenticated account/calendar/tick/fee checks as preflight,
plus a reconciled, separately persisted live ledger. A boolean flag alone is not enough.
"""

from decimal import Decimal

from trader.brokers.base import ReconciliationRequired, WritesDisabled
from trader.domain import OrderSnapshot


def _unknown(order, broker_id=None):
    return OrderSnapshot(
        id=order.id,
        state="UNKNOWN",
        broker_id=broker_id or getattr(order, "broker_id", None),
        filled_quantity=getattr(order, "filled_quantity", Decimal(0)),
        average_price=getattr(order, "average_price", Decimal(0)),
        fee_krw=getattr(order, "fee_krw", Decimal(0)),
    )


def _amount(value):
    number = Decimal(str(value))
    if not number.is_finite() or number < 0:
        raise ValueError("invalid remote amount")
    return number


def normalize_toss(order, response):
    data = response.get("result", {})
    remote = data.get("orderId")
    try:
        if data["symbol"] != order.symbol or data["side"] != order.side or data["currency"] != order.currency:
            raise ValueError("remote identity mismatch")
        states = {
            "PENDING": "OPEN",
            "PENDING_CANCEL": "OPEN",
            "PENDING_REPLACE": "OPEN",
            "PARTIAL_FILLED": "PARTIAL",
            "FILLED": "FILLED",
            "CANCELED": "CANCELED",
            "REJECTED": "REJECTED",
        }
        state = states.get(data["status"])
        if state is None or not remote:
            return _unknown(order, remote)
        execution = data["execution"]
        qty = _amount(execution["filledQuantity"])
        if qty:
            # filledAmount is authoritative; averageFilledPrice can be rounded by venue.
            average = _amount(execution["filledAmount"]) / qty
            fees = (_amount(execution["commission"]) + _amount(execution["tax"])) * order.fx_rate
        else:
            average = fees = Decimal(0)
        return OrderSnapshot(
            id=order.id, state=state, broker_id=remote, filled_quantity=qty, average_price=average, fee_krw=fees
        )
    except (KeyError, ValueError, ArithmeticError, TypeError):
        return _unknown(order, remote)


def normalize_upbit(order, data):
    remote = data.get("uuid")
    try:
        if data["market"] != order.symbol or data["side"] != ("bid" if order.side == "BUY" else "ask"):
            raise ValueError("remote identity mismatch")
        qty = _amount(data["executed_volume"])
        fees = _amount(data["paid_fee"]) * order.fx_rate
        states = {"wait": "PARTIAL" if qty else "OPEN", "watch": "OPEN", "done": "FILLED", "cancel": "CANCELED"}
        state = states.get(data["state"])
        if state is None or not remote:
            return _unknown(order, remote)
        average = Decimal(0)
        if qty:
            trades = data["trades"]
            if sum((_amount(t["volume"]) for t in trades), Decimal(0)) != qty:
                return _unknown(order, remote)
            average = sum((_amount(t["funds"]) for t in trades), Decimal(0)) / qty
        return OrderSnapshot(
            id=order.id, state=state, broker_id=remote, filled_quantity=qty, average_price=average, fee_krw=fees
        )
    except (KeyError, ValueError, ArithmeticError, TypeError):
        return _unknown(order, remote)


class LiveBrokerBridge:
    def __init__(self, upbit=None, toss=None, *, enabled=False, manifest_acknowledged=False, preflight=None):
        self.upbit, self.toss = upbit, toss
        self.enabled = enabled
        self.manifest_acknowledged = manifest_acknowledged
        self.preflight = preflight

    def _gate(self):
        if not self.enabled or not self.manifest_acknowledged or self.preflight is None:
            raise WritesDisabled("Live gate requires explicit approval and independent account preflight")

    def _broker(self, order):
        broker = self.upbit if order.market == "CRYPTO" else self.toss
        if broker is None:
            raise WritesDisabled("Broker not configured")
        return broker

    def _normalize(self, order, data):
        return normalize_upbit(order, data) if order.market == "CRYPTO" else normalize_toss(order, data)

    async def submit(self, order):
        self._gate()
        if await self.preflight(order) is not True:
            raise WritesDisabled("Preflight rejected")
        broker = self._broker(order)
        if order.market == "CRYPTO":
            body = {
                "identifier": order.id,
                "market": order.symbol,
                "side": "bid" if order.side == "BUY" else "ask",
                "ord_type": "limit",
                "volume": format(order.quantity, "f"),
                "price": format(order.price, "f"),
                "smp_type": "cancel_taker",
            }
        else:
            if order.quantity != order.quantity.to_integral_value():
                raise ValueError("Whole shares only")
            body = {
                "clientOrderId": order.id,
                "symbol": order.symbol,
                "side": order.side,
                "orderType": "LIMIT",
                "timeInForce": "DAY",
                "quantity": format(order.quantity, "f"),
                "price": format(order.price, "f"),
            }
        response = await broker.submit(body)
        remote = response.get("uuid") if order.market == "CRYPTO" else response.get("result", {}).get("orderId")
        if not remote:
            return _unknown(order)
        try:
            data = await broker.lookup(order.id, remote)
            return self._normalize(order, data) if data else _unknown(order, remote)
        except Exception:
            # Return the known remote ID even when the detail call fails.
            return _unknown(order, remote)

    async def lookup(self, order):
        data = await self._broker(order).lookup(order.id, order.broker_id)
        return self._normalize(order, data) if data else None

    async def cancel(self, order):
        self._gate()
        if not order.broker_id:
            raise ReconciliationRequired("Resolve remote order before cancellation")
        broker = self._broker(order)
        await broker.cancel(order.broker_id)
        data = await broker.lookup(order.id, order.broker_id)
        return self._normalize(order, data) if data else _unknown(order)
