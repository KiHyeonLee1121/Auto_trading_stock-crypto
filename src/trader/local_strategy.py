"""Point-in-time features and independently defined rules for each market."""

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from math import isfinite
from statistics import median

from pydantic import BaseModel, Field

from trader.domain import TradePlan

VERSION = "short-swing-v4"
CHANNEL_VERSION = "donchian-swing-v1"
QLIB_VERSION = "qlib-lightgbm-v1"
COST_SWING_VERSION = "cost-aware-swing-v5"
NET_FILTER_VERSION = "net-trade-filter-v1"
SWING_VERSION = "short-swing-v3"
MARKET_VERSION = "market-rules-v2"
COST_AWARE_VERSIONS = (COST_SWING_VERSION, NET_FILTER_VERSION)
MANAGED_VERSIONS = (VERSION, *COST_AWARE_VERSIONS, CHANNEL_VERSION, QLIB_VERSION)
PAPER_VERSIONS = (*MANAGED_VERSIONS, SWING_VERSION, MARKET_VERSION)
V2_STOPS = {"CRYPTO": -0.025, "US": -0.018, "KR": -0.015}

# Minimum volume ratio, minimum book pressure, and maximum distance above VWAP.
CHANNEL_FILTERS = {
    "CRYPTO": (1.20, 0.00, 0.010),
    "US": (1.10, -0.05, 0.008),
    "KR": (1.30, 0.08, 0.008),
}

TRADE_RISK_FRACTION = Decimal(".001")
PORTFOLIO_RISK_FRACTION = Decimal(".004")
MARKET_RISK_FRACTION = Decimal(".0025")
COOLDOWN_MINUTES = {"CRYPTO": 15, "US": 25, "KR": 20}
# Stop floor/ceiling, maximum spread, stalled-trade minutes and maximum hold.
MARKET_PLANS = {
    "CRYPTO": (".006", ".014", ".0022", 60, 720),
    "US": (".005", ".012", ".0016", 100, 2160),
    "KR": (".0055", ".011", ".0018", 75, 2160),
}

EXITS = {
    "CRYPTO": {"stop": -0.012, "target": 0.018, "hold_hours": 24, "min_minutes": 3},
    "US": {"stop": -0.012, "target": 0.016, "hold_hours": 72, "min_minutes": 8},
    "KR": {"stop": -0.010, "target": 0.014, "hold_hours": 72, "min_minutes": 5},
}
BENCHMARKS = {"US": "SPY"}
MAX_NEW_POSITIONS = 8


@dataclass(frozen=True)
class MinuteBar:
    start: datetime
    high: float
    low: float
    close: float
    volume: float

    def __post_init__(self):
        if self.start.tzinfo is None or not all(isfinite(x) for x in (self.high, self.low, self.close, self.volume)):
            raise ValueError("invalid bar")
        if not 0 < self.low <= self.close <= self.high or self.volume < 0:
            raise ValueError("invalid bar prices or volume")


def parse_broker_bars(rows, market, now):
    bars = {}
    for row in rows:
        if market == "CRYPTO":
            start = datetime.fromisoformat(row["candle_date_time_utc"]).replace(tzinfo=timezone.utc)
            fields = ("high_price", "low_price", "trade_price", "candle_acc_trade_volume")
        else:
            start = datetime.fromisoformat(row["timestamp"]) - timedelta(minutes=1)
            fields = ("highPrice", "lowPrice", "closePrice", "volume")
        bar = MinuteBar(start, *(float(row[key]) for key in fields))
        # Use a short buffer for a delayed report or an exchange boundary.
        if bar.start + timedelta(seconds=63) <= now:
            bars[start] = bar
    return sorted(bars.values(), key=lambda bar: bar.start)


class OptionFlow(BaseModel, extra="forbid"):
    observed_at: datetime
    source: str = Field(min_length=1, max_length=120)
    put_buy_open: int = Field(ge=0, strict=True)
    call_buy_open: int = Field(ge=0, strict=True)
    ratio_percentile: float = Field(ge=0, le=1, allow_inf_nan=False)

    def usable(self, now):
        return (
            self.observed_at.tzinfo is not None
            and 0 <= (now - self.observed_at).total_seconds() <= 900
            and self.put_buy_open + self.call_buy_open >= 100
        )

    @property
    def bearish(self):
        return self.ratio_percentile >= 0.85 and self.put_buy_open > self.call_buy_open


class SimulatedBars:
    """Warm up the same strategy from short synthetic buckets in the offline demo."""

    def __init__(self):
        self.active = {}
        self.completed = {}

    def add(self, tick):
        start = datetime.fromtimestamp(int(tick.ts.timestamp()) // 5 * 5, timezone.utc)
        price, volume = float(tick.price), float(tick.volume)
        symbol = tick.symbol
        old = self.active.get(symbol)
        target = self.completed.setdefault(symbol, deque(maxlen=60))
        if old and old.start < start:
            target.append(old)
        if old and old.start == start:
            self.active[symbol] = MinuteBar(
                start, max(old.high, price), min(old.low, price), price, old.volume + volume
            )
        else:
            self.active[symbol] = MinuteBar(start, price, price, price, volume)
        return list(target)


def features(bars, benchmark, tick, now, *, simulated=False):
    if len(bars) < 16:
        return None
    window = bars[-16:]
    interval = 5 if simulated else 60
    if not interval <= (now - window[-1].start).total_seconds() <= (20 if simulated else 150):
        return None
    if any((b.start - a.start).total_seconds() != interval for a, b in zip(window[:-1], window[1:], strict=True)):
        return None
    if not simulated and tick.market != "CRYPTO":
        since_open = tick.minutes_since_open
        if since_open is None or (tick.ts - window[0].start).total_seconds() > since_open * 60:
            return None
    current = window[-1]
    prior = window[:-1]
    channel_high = max(b.high for b in prior)
    normal_volume = median(b.volume for b in prior)
    volume = sum(b.volume for b in window)
    if normal_volume <= 0 or volume <= 0:
        return None
    vwap = sum((b.high + b.low + b.close) / 3 * b.volume for b in window) / volume
    price = float(tick.price)
    prev = window[-2]
    aligned = {b.start: b.close for b in benchmark}
    benchmark_start = aligned.get(window[-6].start)
    benchmark_end = aligned.get(current.start)
    momentum = current.close / window[-6].close - 1
    # Use the 14 prior true ranges so the signal bar cannot inflate its own volatility allowance.
    atr = (
        sum(
            max(b.high - b.low, abs(b.high - a.close), abs(b.low - a.close))
            for a, b in zip(window[:14], window[1:15], strict=True)
        )
        / 14
    )
    return {
        "atr_fraction": atr / prev.close,
        "slow_trend": current.close / window[0].close - 1,
        "trend_30": current.close / bars[-31].close - 1 if (
            len(bars) >= 31 and current.start - bars[-31].start == timedelta(seconds=30 * interval)
        ) else None,
        "trend_60": current.close / bars[-61].close - 1 if (
            len(bars) >= 61 and current.start - bars[-61].start == timedelta(seconds=60 * interval)
        ) else None,
        "bar_at": current.start.isoformat(),
        "momentum": momentum,
        "volume_ratio": current.volume / normal_volume,
        "vwap_gap": price / vwap - 1,
        "prior_gap": prev.close / vwap - 1,
        "last_return": current.close / prev.close - 1,
        "breakout": current.close > max(b.high for b in window[-9:-1]),
        "breakdown": current.close < min(b.low for b in window[-9:-1]),
        "channel_breakout": current.close > channel_high and price >= channel_high,
        "book_pressure": float(tick.imbalance),
        "relative_strength": momentum - (benchmark_end / benchmark_start - 1)
        if benchmark_start and benchmark_end
        else None,
    }


def build_trade_plan(market, data, tick, policy, *, version=VERSION):
    if not data or not tick.bid or not tick.ask or tick.ask < tick.bid:
        return None, "거래량·변동성·양방향 호가 확인 대기"
    atr = Decimal(str(data["atr_fraction"]))
    spread = (tick.ask - tick.bid) / tick.price
    floor, ceiling, max_spread, time_stop, hold = MARKET_PLANS[market]
    cost = spread + Decimal(str(policy.fee_bps + policy.slippage_bps)) * 2 / 10000
    stop = max(Decimal(floor), atr * Decimal("2.5"))
    if spread > Decimal(max_spread) or cost > stop * Decimal(".55"):
        return None, "예상 왕복 거래비용이 손절 폭 대비 큼"
    if atr <= 0:
        return None, "변동성 기준을 산출할 거래가 부족함"
    if stop > Decimal(ceiling):
        return None, "최근 변동성이 시장별 손절 폭 상한을 초과"
    last = Decimal(str(data["last_return"]))
    if tick.source != "synthetic" and abs(last) > max(Decimal(".007"), atr * 5):
        return None, "급격한 1분 변동 이후 추격 진입 보류"
    if market != "KR" and data["slow_trend"] < -max(float(atr) * 3, 0.0015):
        return None, "15봉 방향과 단기 반등 방향이 어긋남"
    if version in COST_AWARE_VERSIONS and cost > stop * Decimal(".35"):
        return None, "왕복 예상 비용이 변동성 손절 폭의 35%를 초과"
    risk = stop + cost
    return TradePlan(
        version=version,
        atr_fraction=atr,
        estimated_cost=cost,
        risk_fraction=risk,
        target_return=max(risk * Decimal("1.65"), cost * 3),
        trail_start=risk * Decimal(".9"),
        trail_distance=risk * Decimal(".65"),
        time_stop_minutes=time_stop,
        max_hold_minutes=hold,
    ), None


def size_for_trade(target_krw, portfolio, market, plan, *, pending=()):
    equity = portfolio.equity_krw

    def at_risk(p):
        # Include a conservative 30 bps friction reserve for positions entered under the previous strategy.
        risk = p.trade_plan.risk_fraction if p.trade_plan else Decimal(str(-EXITS[p.market]["stop"])) + Decimal(".003")
        return p.value_krw * risk

    total = sum((at_risk(p) for p in portfolio.positions.values()), Decimal(0))
    market_total = sum((at_risk(p) for p in portfolio.positions.values() if p.market == market), Decimal(0))
    for order in pending:
        risk = order.trade_plan.risk_fraction if order.trade_plan else Decimal(str(-EXITS[order.market]["stop"])) + Decimal(".003")
        amount = (order.quantity - order.filled_quantity) * order.price * order.fx_rate * risk
        total += amount
        if order.market == market:
            market_total += amount
    budget = max(
        Decimal(0),
        min(
            equity * TRADE_RISK_FRACTION,
            equity * PORTFOLIO_RISK_FRACTION - total,
            equity * MARKET_RISK_FRACTION - market_total,
        ),
    )
    return min(target_krw, budget / plan.risk_fraction)


def managed_exit(plan, position_return, peak_return, age):
    if position_return is not None:
        value = Decimal(str(position_return))
        peak = Decimal(str(peak_return))
        if value <= -plan.risk_fraction:
            return "진입 시 기록한 변동성 손절 기준 도달"
        if value >= plan.target_return:
            return "비용 차감 수익 목표 도달"
        if peak >= plan.trail_start and value <= max(Decimal(0), peak - plan.trail_distance):
            return "최고 평가수익 대비 하락으로 추적 청산"
        if age is not None and age >= plan.time_stop_minutes and value <= plan.risk_fraction * Decimal(".15"):
            return "시간 청산 · 설정 시간 동안 충분한 수익 진전 없음"
    if age is not None and age >= plan.max_hold_minutes:
        return "최대 보유 시간 도달"
    return None


def exit_reason(market, position_return, position_age_minutes, *, version=SWING_VERSION):
    rules = EXITS[market]
    if version == MARKET_VERSION:
        return (
            "시장별 단기 손절 기준 도달"
            if position_return is not None and position_return <= V2_STOPS[market]
            else None
        )
    if position_return is not None:
        if position_return <= rules["stop"]:
            return "매입 원가 대비 단기 손절 기준 도달"
        if position_return >= rules["target"]:
            return "매입 원가 대비 단기 차익 실현 기준 도달"
    if position_age_minutes is not None and position_age_minutes >= 60 * rules["hold_hours"]:
        return "최대 보유 시간 도달"
    return None


def local_signal(
    market,
    data,
    *,
    held,
    session_open,
    minutes_since_open,
    minutes_to_close,
    option=None,
    position_return=None,
    position_age_minutes=None,
    planned_exit=None,
    managed=False,
    version=VERSION,
    simulated=False,
):
    if not session_open:
        return "HOLD", 0, "정규장 밖 또는 장 캘린더 미확인"
    if held and (
        exit := planned_exit
        or (None if managed else exit_reason(market, position_return, position_age_minutes, version=version))
    ):
        return "SELL", 0.05, exit
    if not data:
        return "HOLD", 0, "완료 봉·거래량 데이터 대기"
    m, v, gap, book = (data[k] for k in ("momentum", "volume_ratio", "vwap_gap", "book_pressure"))
    detail = f"5봉 추세 {m:+.2%} · 거래량 {v:.2f}배 · VWAP 대비 {gap:+.2%} · 호가 압력 {book:+.2f}"
    if held:
        if (
            version != MARKET_VERSION
            and position_age_minutes is not None
            and position_age_minutes < EXITS[market]["min_minutes"]
            and not simulated
        ):
            return "HOLD", 0, "진입 직후 작은 흔들림 관망 · " + detail
        if version == CHANNEL_VERSION:
            if data["breakdown"]:
                return "SELL", 0.05, "돈치안 8봉 하단 이탈 · " + detail
            return "HOLD", 0, "돈치안 하단 유지 · " + detail
        if market == "CRYPTO" and (data["breakdown"] or (m < -0.003 and book < -0.12 and v >= 1.10)):
            return "SELL", 0.05, "코인 하단 이탈 또는 매도세 확인 · " + detail
        if market == "US" and gap < -0.002 and m < 0 and (v >= 1.10 or (option and option.bearish)):
            return "SELL", 0.05, "미국주식 VWAP 하회와 하락세 확인 · " + detail
        if market == "KR" and (
            (gap >= -0.0005 and (not managed or (position_return or 0) > 0)) or (gap < -0.012 and book < -0.12)
        ):
            return "SELL", 0.05, "국내주식 VWAP 회귀 목표 또는 반등 실패 · " + detail
        return "HOLD", 0, "보유 유지 · " + detail
    if market != "CRYPTO" and not simulated:
        open_buffer = 20 if market == "KR" else 15
        if (
            minutes_since_open is None
            or minutes_to_close is None
            or minutes_since_open < open_buffer
            or minutes_to_close < 10
        ):
            return "HOLD", 0, "정규장 초반·마감 직전 신규 진입 유보"
    if option and option.bearish:
        return "HOLD", 0, "신규 매수 보류 · 풋 옵션에 신규 매수 집중"
    if version in COST_AWARE_VERSIONS:
        if market != "CRYPTO" or not data.get("cost_swing_input"):
            return "HOLD", 0, "업비트 완결 분봉·호가 확인 대기"
        medium, longer = data["trend_30"], data["trend_60"]
        if medium is None or longer is None:
            return "HOLD", 0, "연속 61개 완료 분봉 대기"
        confirmed = data["breakout"] or (data["prior_gap"] <= .002 and data["last_return"] >= .0004)
        if not (data["slow_trend"] > 0 and medium > 0 and longer >= -.002
                and 0 <= gap <= .008 and v >= 1.10 and book >= .05 and confirmed):
            return "HOLD", 0, "15·30·60분 추세, 거래량 또는 진입 호가 미충족 · " + detail
        if version == NET_FILTER_VERSION:
            forecast = data.get("net_forecast")
            if forecast is None:
                return "HOLD", 0, "표본외 검증을 통과한 순손익 모델 대기"
            if forecast <= .0002:
                return "HOLD", 0, f"비용 차감 예상 순수익 {forecast:+.3%} · 진입 여유 미달"
            return "BUY", .05, f"추세 확인 · 비용 차감 예상 순수익 {forecast:+.3%}"
        return "BUY", .05, "15·30·60분 추세와 거래량·호가 확인 · " + detail
    if version == QLIB_VERSION:
        forecast = data.get("qlib_forecast")
        if forecast is None:
            return "HOLD", 0, "Qlib 예측 대기 · 학습된 업비트 종목과 학습 이후 분봉 필요"
        threshold = data["qlib_threshold"]
        if forecast >= threshold:
            return "BUY", 0.05, f"Qlib 5분 예상 수익 {forecast:+.3%} · 진입 기준 {threshold:.3%}"
        return "HOLD", 0, f"Qlib 5분 예상 수익 {forecast:+.3%} · 진입 기준 {threshold:.3%} 미달"
    if version == CHANNEL_VERSION:
        min_volume, min_book, max_gap = CHANNEL_FILTERS[market]
        if market == "US" and (data["relative_strength"] or 0) < 0.0005:
            return "HOLD", 0, "SPY 대비 5봉 상대강도 부족 · " + detail
        if data["channel_breakout"] and v >= min_volume and book >= min_book and 0 <= gap <= max_gap:
            return "BUY", 0.05, "돈치안 15봉 상단 돌파와 거래량·호가 확인 · " + detail
        return "HOLD", 0, "돈치안 돌파 또는 시장별 확인 조건 미충족 · " + detail
    if version == MARKET_VERSION:
        if market == "CRYPTO" and data["breakout"] and m >= 0.0025 and v >= 1.35 and book >= 0.10:
            return "BUY", 0.045, "코인 고점 돌파와 거래량·호가 동행 · " + detail
        if (
            market == "US"
            and (data["relative_strength"] or 0) >= 0.001
            and m > 0.001
            and 0.0005 <= gap <= 0.012
            and v >= 1.20
            and book >= -0.05
        ):
            return "BUY", 0.05, "미국주식 SPY 대비 강세와 VWAP 상회 · " + detail
        if (
            market == "KR"
            and -0.015 <= gap <= -0.0015
            and data["prior_gap"] <= -0.003
            and data["last_return"] >= 0.0008
            and v >= 1.25
            and book >= 0.12
        ):
            return "BUY", 0.05, "국내주식 VWAP 아래 거래량 동반 반등 · " + detail
        return "HOLD", 0, "v2 진입 조건 미충족 · " + detail
    last = data["last_return"]
    if market == "CRYPTO":
        if data["breakout"] and m >= 0.0015 and v >= 1.10 and book >= 0.02 and gap <= 0.012:
            return "BUY", 0.045, "코인 고점 돌파 확인 · " + detail
        if m >= 0.0007 and last >= 0.0004 and -0.002 <= gap <= 0.005 and v >= 0.70 and book >= 0.12:
            return "BUY", 0.04, "코인 단기 추세 속 눌림 반등 · " + detail
    elif market == "US":
        relative = data["relative_strength"]
        if (
            relative is not None
            and relative >= 0.0005
            and m >= 0.0007
            and 0 <= gap <= 0.010
            and v >= 1.05
            and book >= -0.08
        ):
            return "BUY", 0.05, "미국주식 SPY 대비 강세·VWAP 상회 · " + detail
        if (
            relative is not None
            and relative >= 0.0003
            and m >= 0
            and last >= 0.00035
            and -0.0015 <= gap <= 0.004
            and v >= 0.75
            and book >= 0.06
        ):
            return "BUY", 0.05, "미국주식 상대강도 유지·VWAP 부근 재상승 · " + detail
    elif market == "KR":
        if -0.015 <= gap <= -0.0008 and data["prior_gap"] <= -0.0015 and last >= 0.00045 and v >= 0.95 and book >= 0.07:
            return "BUY", 0.05, "국내주식 VWAP 아래에서 거래량 동반 반등 · " + detail
        if data["prior_gap"] < 0 and 0 <= gap <= 0.003 and last >= 0.00045 and v >= 0.80 and book >= 0.09:
            return "BUY", 0.05, "국내주식 VWAP 회복 확인 · " + detail
    return "HOLD", 0, "돌파·반등 조건 미충족 · " + detail
