"""Deterministic long-only, single-instrument research with next-bar execution."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from datetime import datetime
from statistics import mean, stdev
from typing import Callable, Sequence


@dataclass(frozen=True)
class Bar:
    timestamp: datetime
    open: float
    close: float
    currency: str = "KRW"
    fx_rate: float | None = None  # Base-currency units per quote-currency unit.
    tradable: bool = True  # Caller supplies exchange session/holiday calendar.


@dataclass(frozen=True)
class Signal:
    target_fraction: float
    ai_cost: float = 0.0  # Actual or conservatively estimated cost in base currency.


@dataclass(frozen=True)
class Fill:
    timestamp: datetime
    side: str
    quantity: float
    price_base: float
    fee: float
    slippage_cost: float


@dataclass(frozen=True)
class Trade:
    timestamp: datetime
    quantity: float
    pnl: float  # Realized PnL including execution costs, excluding shared AI costs.


@dataclass(frozen=True)
class Metrics:
    cumulative_return: float
    max_drawdown: float
    sharpe: float | None
    sortino: float | None
    profit_factor: float | None
    win_rate: float
    average_pnl: float
    closed_trades: int
    trade_frequency: float  # Number of fills per input bar.
    fills: int
    fees: float
    slippage: float
    ai_cost: float
    net_profit: float
    final_equity: float


@dataclass(frozen=True)
class BacktestResult:
    metrics: Metrics
    buy_hold_metrics: Metrics
    equity: tuple[float, ...]  # Initial capital followed by each bar's net close equity.
    fills: tuple[Fill, ...]
    trades: tuple[Trade, ...]
    limitations: tuple[str, ...] = (
        "Single instrument, fractional units, no dividends, splits, taxes or liquidity impact.",
        "Caller must supply point-in-time FX and verified market sessions/holidays.",
        "Historical news and model versions are not reconstructed; price-only evidence is insufficient for news strategies.",
        "Open positions are marked to market, not forcibly liquidated; exit costs on open positions are not charged.",
    )

    def to_dict(self) -> dict:
        result = asdict(self)
        for collection in ("fills", "trades"):
            result[collection] = [dict(row, timestamp=row["timestamp"].isoformat()) for row in result[collection]]
        return result


Strategy = Callable[[tuple[Bar, ...]], Signal | float]


def _positive(value: float, name: str, allow_zero: bool = False) -> float:
    value = float(value)
    if not math.isfinite(value) or value < 0 or (not allow_zero and value == 0):
        raise ValueError(f"{name} must be finite and {'nonnegative' if allow_zero else 'positive'}")
    return value


class Backtester:
    def __init__(self, initial_cash=1_000_000, base_currency="KRW", fee_bps=5, slippage_bps=5, periods_per_year=252):
        self.initial_cash = _positive(initial_cash, "initial_cash")
        self.base_currency = base_currency
        self.fee = _positive(fee_bps, "fee_bps", True) / 10000
        self.slip = _positive(slippage_bps, "slippage_bps", True) / 10000
        self.periods_per_year = _positive(periods_per_year, "periods_per_year")
        if self.fee >= 1 or self.slip >= 1:
            raise ValueError("Execution costs must be below 100%")

    def run(self, bars: Sequence[Bar], strategy: Strategy) -> BacktestResult:
        series = tuple(bars)
        self._validate(series)
        metrics, equity, fills, trades = self._simulate(series, strategy)
        baseline, _, _, _ = self._simulate(series, lambda history: 1.0)
        return BacktestResult(metrics, baseline, tuple(equity), tuple(fills), tuple(trades))

    def _validate(self, series):
        if len(series) < 2:
            raise ValueError("At least two bars are required")
        currency = series[0].currency
        previous = None
        for bar in series:
            if bar.timestamp.tzinfo is None or bar.timestamp.utcoffset() is None:
                raise ValueError("Bar timestamps must be timezone-aware")
            if previous is not None and bar.timestamp <= previous:
                raise ValueError("Bars must be strictly chronological")
            previous = bar.timestamp
            _positive(bar.open, "open")
            _positive(bar.close, "close")
            if type(bar.tradable) is not bool:
                raise ValueError("tradable must be a boolean from the market calendar")
            if bar.currency != currency:
                raise ValueError("A run must use one quote currency and one instrument")
            if bar.currency != self.base_currency and bar.fx_rate is None:
                raise ValueError("Explicit point-in-time FX is required")
            if bar.fx_rate is not None:
                _positive(bar.fx_rate, "FX")
            if bar.currency == self.base_currency and bar.fx_rate not in (None, 1, 1.0):
                raise ValueError("Same-currency FX must be one")
            _positive(float(bar.open) * float(bar.fx_rate or 1), "converted open")
            _positive(float(bar.close) * float(bar.fx_rate or 1), "converted close")

    def _simulate(self, series, strategy):
        cash, quantity, basis = self.initial_cash, 0.0, 0.0
        equity, fills, trades = [cash], [], []
        total_fees = total_slip = ai_cost = 0.0
        pending = None
        last_target = 0.0
        for i, bar in enumerate(series):
            fx = float(bar.fx_rate or 1)
            opening, closing = float(bar.open) * fx, float(bar.close) * fx
            if pending is not None and bar.tradable and pending != last_target:
                portfolio = cash + quantity * opening
                target_value = max(0.0, portfolio) * pending
                change = target_value / opening - quantity
                if change > 1e-12:
                    execution_price = opening * (1 + self.slip)
                    bought = min(change, max(0, cash) / (execution_price * (1 + self.fee)))
                    if bought > 1e-12:
                        fee = bought * execution_price * self.fee
                        slip = bought * opening * self.slip
                        cost = bought * execution_price + fee
                        cash -= cost
                        basis += cost
                        quantity += bought
                        fills.append(Fill(bar.timestamp, "buy", bought, execution_price, fee, slip))
                        total_fees += fee
                        total_slip += slip
                elif change < -1e-12:
                    sold = min(quantity, -change)
                    execution_price = opening * (1 - self.slip)
                    fee = sold * execution_price * self.fee
                    slip = sold * opening * self.slip
                    allocated_basis = basis * sold / quantity
                    proceeds = sold * execution_price - fee
                    trades.append(Trade(bar.timestamp, sold, proceeds - allocated_basis))
                    basis -= allocated_basis
                    quantity -= sold
                    cash += proceeds
                    fills.append(Fill(bar.timestamp, "sell", sold, execution_price, fee, slip))
                    total_fees += fee
                    total_slip += slip
                last_target = pending
            # The callback sees only data available through this close.
            decision = strategy(series[: i + 1])
            decision = decision if isinstance(decision, Signal) else Signal(float(decision))
            target = _positive(decision.target_fraction, "target_fraction", True)
            if target > 1:
                raise ValueError("Only unleveraged target fractions between zero and one are supported")
            cost = _positive(decision.ai_cost, "ai_cost", True)
            cash -= cost
            ai_cost += cost
            pending = target
            net_equity = cash + quantity * closing
            if not math.isfinite(net_equity) or net_equity <= 0:
                raise ValueError("Strategy exhausted equity including AI expenses")
            equity.append(net_equity)
        returns = [right / left - 1 for left, right in zip(equity, equity[1:], strict=False)]
        deviation = stdev(returns) if len(returns) > 1 else 0
        downside = math.sqrt(mean(min(0, r) ** 2 for r in returns))
        annual = math.sqrt(self.periods_per_year)
        sharpe = mean(returns) / deviation * annual if deviation else None
        sortino = mean(returns) / downside * annual if downside else None
        peak, drawdown = equity[0], 0.0
        for value in equity:
            peak = max(peak, value)
            drawdown = max(drawdown, 1 - value / peak)
        wins = sum(t.pnl > 0 for t in trades)
        profit = sum(max(0, t.pnl) for t in trades)
        loss = -sum(min(0, t.pnl) for t in trades)
        metrics = Metrics(
            equity[-1] / self.initial_cash - 1,
            drawdown,
            sharpe,
            sortino,
            profit / loss if loss else None,
            wins / len(trades) if trades else 0,
            mean(t.pnl for t in trades) if trades else 0,
            len(trades),
            len(fills) / len(series),
            len(fills),
            total_fees,
            total_slip,
            ai_cost,
            equity[-1] - self.initial_cash,
            equity[-1],
        )
        return metrics, equity, fills, trades


@dataclass(frozen=True)
class WalkForwardFold:
    train_start: datetime
    train_end: datetime
    test_start: datetime
    test_end: datetime
    result: BacktestResult


def walk_forward(
    bars: Sequence[Bar],
    fit: Callable[[tuple[Bar, ...]], Strategy],
    train_size: int,
    test_size: int,
    backtester: Backtester | None = None,
) -> list[WalkForwardFold]:
    """Rolling train window, disjoint untouched test windows; drop incomplete last fold."""
    if train_size < 2 or test_size < 2:
        raise ValueError("Train and test windows require at least two bars")
    engine = backtester or Backtester()
    series = tuple(bars)
    engine._validate(series)
    folds = []
    for split in range(train_size, len(series) - test_size + 1, test_size):
        train = series[split - train_size : split]
        test = series[split : split + test_size]
        if train[-1].timestamp >= test[0].timestamp:
            raise ValueError("Training must precede testing")
        strategy = fit(train)
        result = engine.run(test, strategy)
        folds.append(
            WalkForwardFold(train[0].timestamp, train[-1].timestamp, test[0].timestamp, test[-1].timestamp, result)
        )
    return folds
