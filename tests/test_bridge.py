from decimal import Decimal

import pytest
from test_risk import intent

from trader.brokers.base import WritesDisabled
from trader.brokers.execution_bridge import LiveBrokerBridge, normalize_toss, normalize_upbit


def test_toss_partial_fill_exact_amount_and_fees():
    o = intent(symbol="AAPL", market="US", currency="USD", fx_rate=1400, quantity=5)
    raw = {
        "result": {
            "orderId": "remote1",
            "status": "PARTIAL_FILLED",
            "symbol": "AAPL",
            "side": "BUY",
            "currency": "USD",
            "execution": {
                "filledQuantity": "2",
                "filledAmount": "401",
                "averageFilledPrice": "200.5",
                "commission": "1",
                "tax": "0",
            },
        }
    }
    s = normalize_toss(o, raw)
    assert s.state == "PARTIAL" and s.average_price == Decimal("200.5")
    assert s.fee_krw == 1400 and s.broker_id == "remote1"


def test_unknown_toss_status_or_missing_fee_cannot_be_filled():
    o = intent()
    for status, fee in [("NEW_UNDOCUMENTED_STATE", "0"), ("FILLED", None)]:
        raw = {
            "result": {
                "orderId": "x",
                "status": status,
                "symbol": o.symbol,
                "side": "BUY",
                "currency": "KRW",
                "execution": {"filledQuantity": ".5", "filledAmount": "50000", "commission": fee, "tax": "0"},
            }
        }
        assert normalize_toss(o, raw).state == "UNKNOWN"


def test_upbit_cumulative_fills_and_cancel():
    raw = {
        "uuid": "x",
        "state": "cancel",
        "market": "KRW-BTC",
        "side": "bid",
        "executed_volume": ".2",
        "paid_fee": "10",
        "trades": [{"funds": "20000", "volume": ".2"}],
    }
    s = normalize_upbit(intent(), raw)
    assert s.state == "CANCELED" and s.filled_quantity == Decimal(".2") and s.average_price == 100000


async def test_bridge_requires_approval_and_independent_preflight():
    bridge = LiveBrokerBridge()
    with pytest.raises(WritesDisabled):
        await bridge.submit(intent())
    bridge = LiveBrokerBridge(enabled=True, manifest_acknowledged=True)
    with pytest.raises(WritesDisabled):
        await bridge.submit(intent())


async def test_bridge_preserves_remote_id_when_detail_fails():
    class Broker:
        async def submit(self, payload):
            assert payload["identifier"] == "order1" and payload["ord_type"] == "limit"
            return {"uuid": "saved-id"}

        async def lookup(self, *args):
            raise TimeoutError()

    async def preflight(o):
        return True

    bridge = LiveBrokerBridge(upbit=Broker(), enabled=True, manifest_acknowledged=True, preflight=preflight)
    result = await bridge.submit(intent())
    assert result.state == "UNKNOWN" and result.broker_id == "saved-id"


async def test_bridge_failed_preflight_never_submits():
    class Broker:
        async def submit(self, p):
            raise AssertionError("must not submit")

    async def preflight(o):
        return False

    bridge = LiveBrokerBridge(upbit=Broker(), enabled=True, manifest_acknowledged=True, preflight=preflight)
    with pytest.raises(WritesDisabled):
        await bridge.submit(intent())
