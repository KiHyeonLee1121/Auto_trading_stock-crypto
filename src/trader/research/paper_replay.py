"""Compare paper strategies using the same runtime, quotes, and starting account."""

import asyncio
from contextlib import suppress
from dataclasses import dataclass
from decimal import Decimal

from trader.domain import utcnow
from trader.execution import DepthPaperBroker
from trader.local_strategy import CHANNEL_VERSION, COST_SWING_VERSION, NET_FILTER_VERSION, VERSION
from trader.research.market_tape import MarketTape
from trader.runtime import Runtime


@dataclass
class ReplayLane:
    runtime: Runtime
    delay_ms: int
    peak: Decimal
    drawdown: Decimal = Decimal(0)

    async def step(self, seen_at, tick):
        rt = self.runtime
        await rt.ingest(tick, received_at=seen_at)
        while len(rt.queue):
            await rt.process_event(rt.queue.pop(), seen_at)
        self.mark(rt.store.portfolio().equity_krw)

    def mark(self, equity):
        self.peak = max(self.peak, equity)
        self.drawdown = max(self.drawdown, 1 - equity / self.peak)

    def result(self):
        rt = self.runtime
        p = rt.store.portfolio()
        orders = rt.store.orders(-1)
        # Mark the open inventory at its last observed bid with estimated exit fees.
        equity = p.cash_krw
        for pos in p.positions.values():
            tick = rt.ticks[pos.symbol]
            equity += pos.quantity * (tick.bid or tick.price) * pos.fx_rate * (1 - rt.execution.broker.fee)
        self.mark(equity)
        return {
            "version": rt.paper_strategy_version,
            "delay_ms": self.delay_ms,
            "slippage_bps": rt.policy.slippage_bps,
            "net_krw": float(equity - p.initial_equity_krw),
            "net_pct": float((equity / p.initial_equity_krw - 1) * 100),
            "drawdown_pct": float(self.drawdown * 100),
            "realized_krw": float(p.realized_pnl_krw),
            "fees_krw": float(p.total_fees_krw),
            "submitted": sum(order.state != "REJECTED" for order in orders),
            "filled": sum(order.filled_quantity > 0 for order in orders),
            "partial": sum(0 < order.filled_quantity < order.quantity for order in orders),
            "rejected": sum(order.state == "REJECTED" for order in orders),
            "open_positions": len(p.positions),
            "halt_reason": p.halt_reason,
        }

    def labels(self):
        """Match complete baseline round trips, including entries the model would pass over."""
        store = self.runtime.store
        active, rows = {}, []
        for order in reversed(store.orders(-1)):
            qty = order.filled_quantity
            if not qty:
                continue
            filled_krw = qty * order.average_price * order.fx_rate
            if order.side == "BUY":
                active[order.symbol] = (order, qty, filled_krw + order.fee_krw, Decimal(0))
            elif order.symbol in active:
                entry, remaining, basis, proceeds = active[order.symbol]
                remaining -= qty
                proceeds += filled_krw - order.fee_krw
                if remaining:
                    active[order.symbol] = (entry, remaining, basis, proceeds)
                    continue
                del active[order.symbol]
                values = store.get("replay_candidate:" + entry.id)
                if values:
                    rows.append(
                        {
                            "symbol": order.symbol,
                            "at": entry.created_at.isoformat(),
                            "label_end": DepthPaperBroker.deadline(order).isoformat(),
                            "features": values,
                            "net_return": float(proceeds / basis - 1),
                        }
                    )
        return rows


async def make_lane(data_dir, policy, capital, version, delay_ms=350, multiplier=1):
    rt = Runtime(data_dir, feed="upbit", replay=True)
    if version == NET_FILTER_VERSION and rt.net_filter.booster is None:
        await rt.close()
        return None
    rt.paper_strategy_version = version
    rt.policy = policy.model_copy(update={"slippage_bps": min(100, policy.slippage_bps * multiplier)})
    rt.execution.risk.policy = rt.policy
    rt.execution.broker = DepthPaperBroker(rt.policy.fee_bps, rt.policy.slippage_bps, delay_ms=delay_ms)
    p = rt.store.portfolio()
    p.cash_krw = p.initial_equity_krw = p.day_start_equity_krw = p.peak_equity_krw = capital
    rt.store.save_portfolio(p)
    return ReplayLane(rt, delay_ms, capital)


class PaperShadow:
    """Optional forward test with independent accounts and the same incoming tape."""

    def __init__(self, lanes):
        self.lanes = lanes
        self.queue = asyncio.Queue(maxsize=1024)
        self.report = {"running": True, "from": utcnow().isoformat(), "quotes": 0, "results": [], "error": ""}
        self.task = asyncio.create_task(self.run(), name="paper-shadow")

    @classmethod
    async def start(cls, source):
        capital = source.store.portfolio().initial_equity_krw
        lanes = []
        try:
            for version in (VERSION, CHANNEL_VERSION, COST_SWING_VERSION, NET_FILTER_VERSION):
                lane = await make_lane(source.data_dir, source.policy, capital, version)
                if lane:
                    lane.runtime.strategy_bars.update(source.strategy_bars)
                    lanes.append(lane)
            return cls(lanes)
        except BaseException:
            for lane in lanes:
                await lane.runtime.close()
            raise

    def offer(self, received, kind, symbol, observation):
        if not self.report["running"]:
            return
        try:
            self.queue.put_nowait((received, kind, symbol, observation))
        except asyncio.QueueFull:
            self.report.update(running=False, error="처리 지연으로 비교를 중단했습니다.")

    async def run(self):
        last_report = None
        try:
            while self.report["running"]:
                received, kind, symbol, observation = await self.queue.get()
                if kind == "bars":
                    for lane in self.lanes:
                        lane.runtime.strategy_bars[symbol] = observation
                else:
                    for lane in self.lanes:
                        await lane.step(received, observation)
                    self.report["quotes"] += 1
                    if last_report is None or (received - last_report).total_seconds() >= 3:
                        last_report = received
                        self.report.update(through=received.isoformat(), results=[lane.result() for lane in self.lanes])
        except Exception:
            self.report.update(running=False, error="독립 모의 계좌의 처리 오류로 비교를 중단했습니다.")
        finally:
            for lane in self.lanes:
                for order in lane.runtime.store.active_orders():
                    await lane.runtime.execution.cancel(order.id)
            self.report["results"] = [lane.result() for lane in self.lanes]
            for lane in self.lanes:
                await lane.runtime.close()

    async def stop(self):
        if self.report["running"]:
            self.report["running"] = False
            # Wake the worker so it can finish and release the research ledgers.
            if self.queue.empty():
                self.queue.put_nowait((utcnow(), "bars", "", []))
        with suppress(asyncio.CancelledError):
            await self.task
        return self.report


async def run_paper_replay(data_dir, policy, capital, start, end, *, training_only=False):
    tape = data_dir / MarketTape.filename
    if not tape.is_file():
        raise ValueError("업비트 호가 기록을 먼저 수집하세요.")
    lanes = []
    try:
        versions = (
            (COST_SWING_VERSION,)
            if training_only
            else (VERSION, CHANNEL_VERSION, COST_SWING_VERSION, NET_FILTER_VERSION)
        )
        scenarios = ((350, 1),) if training_only else ((350, 1), (1500, 1.5))
        for delay_ms, multiplier in scenarios:
            for version in versions:
                lane = await make_lane(data_dir, policy, capital, version, delay_ms, multiplier)
                if lane:
                    lanes.append(lane)
        first_tick = last_tick = None
        ticks, symbols = 0, set()
        for received, kind, symbol, observation in MarketTape.read(tape, start, end):
            if kind == "bars":
                for lane in lanes:
                    lane.runtime.strategy_bars[symbol] = observation
                continue
            for lane in lanes:
                await lane.step(received, observation)
            symbols.add(symbol)
            first_tick = first_tick or received
            last_tick = received
            ticks += 1
        if not ticks:
            raise ValueError("선택한 기간에 업비트 호가 기록이 없습니다.")
        for lane in lanes:
            for order in lane.runtime.store.active_orders():
                await lane.runtime.execution.cancel(order.id)
        rows = next(lane.labels() for lane in lanes if lane.runtime.paper_strategy_version == COST_SWING_VERSION)
        report = {
            "from": first_tick.isoformat(),
            "through": last_tick.isoformat(),
            "quotes": ticks,
            "symbols": sorted(symbols),
            "start_cash_krw": float(capital),
            "fee_bps": policy.fee_bps,
            "results": [lane.result() for lane in lanes],
            "labels": len(rows),
        }
        return report, rows
    finally:
        for lane in lanes:
            await lane.runtime.close()
