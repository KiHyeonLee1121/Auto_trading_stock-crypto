"""Adaptive local statistics. No model or network calls occur in this module."""

import math
import statistics
from collections import defaultdict, deque

from trader.domain import Event


class AdaptiveDetector:
    def __init__(self, warmup=30, cooldown_seconds=60):
        self.warmup, self.cooldown = warmup, cooldown_seconds
        self.prices = defaultdict(lambda: deque(maxlen=180))
        self.returns = defaultdict(lambda: deque(maxlen=180))
        self.volumes = defaultdict(lambda: deque(maxlen=180))
        self.last_event = {}
        self.last_ts = {}
        self.cusum = defaultdict(float)

    def update(self, tick, held=False):
        symbol, price = tick.symbol, float(tick.price)
        if symbol in self.last_ts and tick.ts <= self.last_ts[symbol]:
            return None
        self.last_ts[symbol] = tick.ts
        prices, returns, volumes = self.prices[symbol], self.returns[symbol], self.volumes[symbol]
        change = math.log(price / prices[-1]) if prices else 0.0
        event = None
        if len(returns) >= self.warmup:
            median = statistics.median(returns)
            mad = statistics.median(abs(r - median) for r in returns)
            # Volatility floor prevents stationary prices becoming infinitely significant.
            scale = max(mad * 1.4826, statistics.pstdev(returns) * 0.5, 0.0003)
            z = abs(change - median) / scale
            vbase = max(statistics.median(volumes), 1.0)
            volume_ratio = float(tick.volume) / vbase
            signed = (change - median) / scale
            self.cusum[symbol] = max(-20, min(20, self.cusum[symbol] * 0.85 + signed))
            shift = abs(self.cusum[symbol])
            score = min(
                100,
                max(0, z - 1) * 14 + max(0, volume_ratio - 1) * 7 + abs(tick.imbalance) * 15 + max(0, shift - 4) * 3,
            )
            if held and change < 0:
                score = min(100, score + min(20, abs(change) * 1000))
            threshold = 65 if scale > 0.01 else 60
            last = self.last_event.get(symbol)
            if score >= threshold and (last is None or (tick.ts - last).total_seconds() >= self.cooldown):
                self.last_event[symbol] = tick.ts
                kind = (
                    "position_risk"
                    if held and change < -0.01
                    else ("regime_shift" if shift > 8 else "multivariate_anomaly")
                )
                event = Event(
                    symbol=symbol,
                    market=tick.market,
                    kind=kind,
                    score=round(score, 2),
                    ts=tick.ts,
                    reason=f"수익률 이상점수 {z:.1f} · 거래량 {volume_ratio:.1f}배 · 호가 불균형 {tick.imbalance:+.2f}",
                    external_share_allowed=tick.external_share_allowed,
                    features={
                        "return": change,
                        "zscore": z,
                        "volume_ratio": volume_ratio,
                        "volatility": scale,
                        "imbalance": tick.imbalance,
                        "change_point": shift,
                    },
                )
        prices.append(price)
        returns.append(change)
        volumes.append(float(tick.volume))
        return event

    def market_summary(self):
        recent = [list(x)[-20:] for x in self.returns.values() if len(x) >= 20]
        breadth = sum(sum(x) > 0 for x in recent) / len(recent) if recent else 0.5
        # Equal-weight sample correlation over aligned synthetic/event steps only;
        # live irregular samples are not advertised as synchronized correlation.
        return {
            "breadth": breadth,
            "tracked_symbols": len(self.prices),
            "regime": "risk_on" if breadth > 0.65 else "risk_off" if breadth < 0.35 else "mixed",
        }


class EventQueue:
    def __init__(self, capacity=256):
        self.capacity = capacity
        self.pending = {}

    def __len__(self):
        return len(self.pending)

    def push(self, event):
        old = self.pending.get(event.symbol)
        if old:
            event = event.model_copy(
                update={
                    "score": max(old.score, event.score),
                    "reason": (old.reason + "; " + event.reason)[-1500:],
                    "external_share_allowed": old.external_share_allowed and event.external_share_allowed,
                    "features": old.features | event.features,
                }
            )
        self.pending[event.symbol] = event
        if len(self.pending) > self.capacity:
            key = min(self.pending, key=lambda k: self.pending[k].score)
            self.pending.pop(key)

    def pop(self):
        if not self.pending:
            return None
        key = max(self.pending, key=lambda k: self.pending[k].score)
        return self.pending.pop(key)
