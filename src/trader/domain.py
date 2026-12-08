"""Strict, provider-independent contracts. All monetary arithmetic uses Decimal."""

from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

Market = Literal["CRYPTO", "KR", "US"]
Money = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]
Positive = Annotated[Decimal, Field(gt=0, allow_inf_nan=False)]
Fraction = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]
State = Literal["SUBMITTING", "OPEN", "PARTIAL", "FILLED", "CANCELED", "REJECTED", "UNKNOWN"]
TERMINAL = {"FILLED", "CANCELED", "REJECTED"}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def uid() -> str:
    return uuid4().hex


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)


class Tick(Model):
    symbol: str
    name: str = ""
    market: Market
    currency: Literal["KRW", "USD"]
    price: Positive
    ts: AwareDatetime
    bid: Positive | None = None
    ask: Positive | None = None
    book_ts: AwareDatetime | None = None
    bid_levels: tuple[tuple[Positive, Money], ...] = Field(default=(), max_length=30)
    ask_levels: tuple[tuple[Positive, Money], ...] = Field(default=(), max_length=30)
    volume: Money = Decimal(0)
    liquidity_krw: Money = Decimal(0)
    imbalance: Annotated[float, Field(ge=-1, le=1)] = 0
    change_pct: float = 0
    fx_rate: Positive | None = Decimal(1)
    fx_ts: AwareDatetime | None = None
    market_open: bool = True
    minutes_since_open: float | None = None
    minutes_to_close: float | None = None
    source: str = "synthetic"
    external_share_allowed: bool = False


class TradePlan(Model):
    version: str
    atr_fraction: Positive
    estimated_cost: Positive
    risk_fraction: Positive
    target_return: Positive
    trail_start: Positive
    trail_distance: Positive
    time_stop_minutes: int = Field(gt=0)
    max_hold_minutes: int = Field(gt=0)


class Position(Model):
    symbol: str
    market: Market
    currency: Literal["KRW", "USD"]
    quantity: Money
    avg_price: Money
    last_price: Positive
    fx_rate: Positive = Decimal(1)
    cost_krw: Money = Decimal(0)
    opened_at: AwareDatetime | None = None
    strategy_version: str | None = None
    trade_plan: TradePlan | None = None
    peak_return: Money = Decimal(0)
    remaining_by_buy: dict[str, Decimal] = Field(default_factory=dict)

    @property
    def value_krw(self) -> Decimal:
        return self.quantity * self.last_price * self.fx_rate


class Portfolio(Model):
    cash_krw: Money = Decimal(10000000)
    initial_equity_krw: Positive = Decimal(10000000)
    day_start_equity_krw: Positive = Decimal(10000000)
    peak_equity_krw: Positive = Decimal(10000000)
    day: str = ""
    daily_buy_stop: bool = False
    positions: dict[str, Position] = Field(default_factory=dict)
    reserved_cash_krw: Money = Decimal(0)
    reserved_by_symbol: dict[str, Decimal] = Field(default_factory=dict)
    reserved_by_market: dict[str, Decimal] = Field(default_factory=dict)
    reserved_sell: dict[str, Decimal] = Field(default_factory=dict)
    kill_switch: bool = False
    entries_paused: bool = False
    halt_reason: str = ""
    reconciled: bool = True
    realized_pnl_krw: Decimal = Decimal(0)
    total_fees_krw: Money = Decimal(0)

    @property
    def equity_krw(self) -> Decimal:
        return self.cash_krw + sum((p.value_krw for p in self.positions.values()), Decimal(0))


DEFAULT_STRATEGY_BUY_FRACTION = Decimal(".05")


class RiskPolicy(Model):
    strategy_buy_fraction: Annotated[Decimal, Field(gt=0, le=1, allow_inf_nan=False)] = DEFAULT_STRATEGY_BUY_FRACTION
    max_investment_krw: Positive | None = Decimal(5000000)
    max_order_krw: Positive = Decimal(500000)
    max_symbol_fraction: Annotated[float, Field(gt=0, le=1)] = 0.2
    max_market_fraction: Annotated[float, Field(gt=0, le=1)] = 0.5
    max_daily_loss_fraction: Annotated[float, Field(gt=0, le=1)] = 0.03
    max_drawdown_fraction: Annotated[float, Field(gt=0, le=1)] = 0.1
    max_spread_bps: Annotated[float, Field(gt=0, le=500)] = 30
    max_data_age_seconds: Annotated[float, Field(gt=0, le=300)] = 30
    max_fx_age_seconds: Annotated[float, Field(gt=0, le=86400)] = 3600
    max_participation: Annotated[float, Field(gt=0, le=0.1)] = 0.01
    max_price_deviation_bps: Annotated[float, Field(gt=0, le=100)] = 30
    fee_bps: Annotated[float, Field(ge=0, le=100)] = 5
    slippage_bps: Annotated[float, Field(ge=0, le=100)] = 5
    enabled_markets: dict[Market, bool] = Field(default_factory=lambda: {"CRYPTO": True, "KR": True, "US": True})
    disabled_symbols: list[str] = Field(default_factory=list)


class Event(Model):
    id: str = Field(default_factory=uid)
    symbol: str
    market: Market
    kind: str
    score: Annotated[float, Field(ge=0, le=100)]
    reason: str
    ts: AwareDatetime
    external_share_allowed: bool = False
    features: dict[str, float] = Field(default_factory=dict)


class Decision(Model):
    id: str = Field(default_factory=uid)
    event_id: str
    symbol: str
    action: Literal["BUY", "SELL", "HOLD"]
    reason: str = Field(max_length=3000)
    confidence: Fraction
    valid_until: AwareDatetime
    position_fraction: Fraction = 0
    risks: list[str] = Field(default_factory=list, max_length=20)
    sources: list[str] = Field(default_factory=list, max_length=30)
    invalidation: list[str] = Field(default_factory=list, max_length=20)
    provider: str = "local-rule"


class OrderIntent(Model):
    id: str
    decision_id: str
    symbol: str
    market: Market
    side: Literal["BUY", "SELL"]
    quantity: Positive
    price: Positive
    currency: Literal["KRW", "USD"]
    fx_rate: Positive = Decimal(1)
    created_at: AwareDatetime
    valid_until: AwareDatetime
    strategy_version: str | None = None
    trade_plan: TradePlan | None = None


class OrderSnapshot(Model):
    id: str
    state: State
    broker_id: str | None = None
    filled_quantity: Money = Decimal(0)
    average_price: Money = Decimal(0)
    fee_krw: Money = Decimal(0)


class Order(OrderIntent):
    state: State = "SUBMITTING"
    broker_id: str | None = None
    filled_quantity: Money = Decimal(0)
    average_price: Money = Decimal(0)
    fee_krw: Money = Decimal(0)
    reasons: list[str] = Field(default_factory=list)
