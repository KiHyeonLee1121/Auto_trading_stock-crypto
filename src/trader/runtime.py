"""Single owner background service. The browser is never the scheduler."""

import asyncio
import contextlib
import json
import os
import random
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal
from pathlib import Path

import httpx

from trader.decision import MODEL_RATES, Budget, DecisionEngine, LocalDecisionProvider, ResponsesProvider
from trader.domain import Event, OrderIntent, RiskPolicy, Tick, uid, utcnow
from trader.events import AdaptiveDetector, EventQueue
from trader.execution import DepthPaperBroker, ExecutionEngine, PaperBroker
from trader.local_strategy import (
    BENCHMARKS,
    COOLDOWN_MINUTES,
    COST_AWARE_VERSIONS,
    COST_SWING_VERSION,
    MANAGED_VERSIONS,
    MARKET_RISK_FRACTION,
    MAX_NEW_POSITIONS,
    NET_FILTER_VERSION,
    PAPER_VERSIONS,
    PORTFOLIO_RISK_FRACTION,
    QLIB_VERSION,
    SWING_VERSION,
    TRADE_RISK_FRACTION,
    VERSION,
    OptionFlow,
    SimulatedBars,
    build_trade_plan,
    exit_reason,
    features,
    managed_exit,
    parse_broker_bars,
    size_for_trade,
)
from trader.qlib_lightgbm import LocalLightGBM
from trader.research.backtest import Backtester, Bar, Signal
from trader.research.market_tape import MarketTape
from trader.research.net_filter import NetTradeFilter, net_inputs
from trader.research.strategies import StrategyRegistry
from trader.store import Store
from trader.strategy_catalog import ARCHIVE_INFO, PAPER_CATALOG
from trader.watchlist import WATCHLIST, PublicWatchlist

FULL_EXIT_FRACTION = Decimal(".05")

INSTRUMENTS = [
    ("KRW-BTC", "비트코인", "CRYPTO", "KRW", 135000000),
    ("KRW-ETH", "이더리움", "CRYPTO", "KRW", 4800000),
    ("005930", "삼성전자", "KR", "KRW", 72000),
    ("000660", "SK하이닉스", "KR", "KRW", 185000),
    ("AAPL", "Apple", "US", "USD", 230),
    ("MSFT", "Microsoft", "US", "USD", 425),
]


def rotating_batch(symbols, cursor, size):
    if not symbols:
        return [], 0
    count = min(size, len(symbols))
    return [symbols[(cursor + i) % len(symbols)] for i in range(count)], (cursor + count) % len(symbols)


class Runtime:
    def __init__(self, data_dir, feed="synthetic", provider=None, budget_config=None, public_watchlist=False, *, replay=False):
        if feed not in {"synthetic", "upbit", "toss", "brokers"}:
            raise ValueError("Unsupported feed")
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        config_path = self.data_dir / "settings.json"
        self.settings = json.loads(config_path.read_text(encoding="utf-8")) if config_path.exists() else {}
        self.personal_profile = self.settings.get("profile") == "krw-us-1m"
        self.credentials = {}
        if feed in {"toss", "brokers"}:
            from trader.security import Vault

            master = os.environ.get("TRADER_MASTER_KEY")
            if not master:
                raise ValueError("TRADER_MASTER_KEY and encrypted Toss credentials required")
            self.credentials = Vault(self.data_dir / "credentials.enc", master.encode()).read()
            if not all(self.credentials.get(k) for k in ("toss_client_id", "toss_client_secret")):
                raise ValueError("Toss credentials missing from vault")
        self.replay = replay
        self.store = Store(":memory:" if replay else self.data_dir / "trader.db")
        old_feed = self.store.get("feed")
        if old_feed and old_feed != feed:
            self.store.close()
            raise ValueError("Use a separate data directory for each feed; mixed ledgers are forbidden")
        self.store.put("feed", feed)
        if not self.store.get("portfolio"):
            portfolio = self.store.portfolio()
            with self.store.transaction():
                if self.personal_profile:
                    capital = Decimal(1000000)
                    portfolio.cash_krw = portfolio.initial_equity_krw = capital
                    portfolio.day_start_equity_krw = portfolio.peak_equity_krw = capital
                    self.store.put(
                        "risk",
                        RiskPolicy(
                            max_investment_krw=None,
                            max_order_krw=50000,
                            max_daily_loss_fraction=0.02,
                            max_drawdown_fraction=0.08,
                            max_symbol_fraction=0.15,
                            enabled_markets={"CRYPTO": True, "US": True, "KR": False},
                        ),
                    )
                self.store.save_portfolio(portfolio)
        self.policy = RiskPolicy.model_validate(self.store.get("risk", {}))
        last_risk = self.store.db.execute(
            "SELECT ts FROM audit WHERE kind = 'operator_risk_update' ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        self.risk_applied_at = last_risk["ts"] if last_risk else None
        broker_class = DepthPaperBroker if feed in {"upbit", "brokers"} else PaperBroker
        self.execution = ExecutionEngine(self.store, broker_class(self.policy.fee_bps, self.policy.slippage_bps), self.policy)
        self.market_tape = MarketTape(self.data_dir) if feed in {"upbit", "brokers"} and not replay else None
        self.shadow = None
        self.budget = Budget(self.store, **((budget_config or {}) | self.store.get("budget_config", {})))
        self.default_provider = provider or LocalDecisionProvider()
        self.ai_key = os.environ.get("OPENAI_API_KEY")
        self.decision = DecisionEngine(self.store, self.default_provider, self.budget)
        self.detector = AdaptiveDetector()
        self.queue = EventQueue()
        self.feed = feed
        self.mode = "paper"
        self.ticks = {}
        self.strategy_bars = {}
        self.qlib_model = LocalLightGBM(self.data_dir)
        self.net_filter = NetTradeFilter(self.data_dir)
        self.synthetic_bars = SimulatedBars()
        self.evaluated_bar = {}
        self.last_exit_check = {}
        self.brokers = {}
        self.candidates = {}
        self.last_ingested = {}
        self.strategy_requests = {}
        self.health = {"feed": "starting", "decision": "local-rule", "worker": "idle"}
        self.registry = StrategyRegistry(":memory:" if replay else self.data_dir / "strategies.db")
        if not self.registry.list():
            self.registry.register("baseline-v1", {"warmup": 30, "cooldown": 60, "position_fraction": 0.03})
        registered = {c.name for c in self.registry.list()}
        for version in PAPER_VERSIONS:
            if version not in registered:
                markets = ["CRYPTO"] if version in COST_AWARE_VERSIONS or version == QLIB_VERSION else ["CRYPTO", "US", "KR"]
                self.registry.register(version, {"markets": markets, "version": version})
        selected = self.store.get("paper_strategy_version")
        self.paper_strategy_version = selected if selected in PAPER_VERSIONS else VERSION
        self.tasks = []
        self.rng = random.Random(42)
        self.step = 0
        self.prices = {s: Decimal(str(p)) for s, _, _, _, p in INSTRUMENTS}
        self.http = httpx.AsyncClient(timeout=15, follow_redirects=False)
        self.public_watchlist = (
            PublicWatchlist(self.http) if public_watchlist or self.settings.get("public_watchlist") else None
        )
        self.ai_model = self.store.get("ai_model", getattr(self.default_provider, "model", "local"))
        self.decision.provider = self.select_provider(self.ai_model)
        self.watchlist_only = (
            self.settings.get("paper_universe", "watchlist" if self.public_watchlist else "screened") == "watchlist"
        )
        self.stop = asyncio.Event()
        self.wake = asyncio.Event()
        self.last_equity_record = None
        from trader.research.news import NewsFilter

        self.news_filter = NewsFilter(
            self.settings.get("trusted_news_sources", []),
            license_approved_sources=self.settings.get("licensed_news_sources", []),
        )

    def select_provider(self, model, *, strict=False):
        if model == "local":
            if hasattr(self.default_provider, "model"):
                return LocalDecisionProvider()
            return self.default_provider
        if model == getattr(self.default_provider, "model", None):
            return self.default_provider
        if model in MODEL_RATES and self.ai_key:
            return ResponsesProvider(self.http, self.ai_key, model, *MODEL_RATES[model])
        if strict:
            raise ValueError("OPENAI_API_KEY가 설정되어 있지 않거나 지원하지 않는 모델입니다.")
        return LocalDecisionProvider()

    def ai_settings(self):
        return {
            "model": self.ai_model,
            "models": list(
                dict.fromkeys(
                    [
                        "local",
                        *MODEL_RATES,
                        *([self.default_provider.model] if hasattr(self.default_provider, "model") else []),
                    ]
                )
            ),
            "day_calls": self.budget.day_calls,
            "day_usd": self.budget.caps["day"],
            "month_usd": self.budget.caps["month"],
            "api_key_configured": bool(self.ai_key or isinstance(self.default_provider, ResponsesProvider)),
            "active_model": getattr(self.decision.provider, "model", "local"),
        }

    def strategy_catalog(self):
        specs = {c["id"]: c for c in PAPER_CATALOG}
        rows = []
        seen = set()
        for entry in self.registry.list():
            item = asdict(entry)
            spec = specs.get(entry.name)
            if spec:
                if entry.name in seen:
                    continue
                seen.add(entry.name)
            detail = (
                spec
                or ARCHIVE_INFO.get(entry.name)
                or {"title": entry.name, "summary": "연구용 후보 기록입니다.", "rules": {}}
            )
            if entry.name == QLIB_VERSION:
                detail = detail | {"rules": {"모델 상태": self.qlib_model.status} | detail["rules"]}
            if entry.name == NET_FILTER_VERSION:
                detail = detail | {"rules": {"모델 상태": self.net_filter.status} | detail["rules"]}
            rows.append(item | {"detail": detail, "selectable": bool(spec), "runtime_id": entry.name if spec else None})
        order = {v: i for i, v in enumerate(PAPER_VERSIONS)}
        return sorted(rows, key=lambda row: order.get(row["runtime_id"], len(order)))

    def live_ai_settings(self):
        defaults = {"model": "local", "day_calls": 100, "day_usd": 2, "month_usd": 20}
        return defaults | self.store.get("live_ai_settings", {}) | {"models": self.ai_settings()["models"]}

    async def start(self):
        await self.execution.reconcile()
        self.tasks = [
            asyncio.create_task(self._monitor(), name="market-monitor"),
            asyncio.create_task(self._decisions(), name="decision-worker"),
            asyncio.create_task(self._watchdog(), name="watchdog"),
        ]
        if self.feed != "synthetic":
            self.tasks.append(asyncio.create_task(self._update_strategy_bars(), name="strategy-bars"))
        if self.feed == "brokers":
            self.tasks.append(asyncio.create_task(self._toss_monitor(), name="toss-monitor"))

        if self.public_watchlist:
            self.tasks.extend(
                [
                    asyncio.create_task(
                        self._refresh_quotes(self.public_watchlist.crypto, 10), name="watchlist-crypto"
                    ),
                    asyncio.create_task(
                        self._refresh_quotes(self.public_watchlist.stocks, 60), name="watchlist-stocks"
                    ),
                ]
            )

    async def _update_strategy_bars(self):
        while not self.stop.is_set():
            now = utcnow()
            due = []
            held = self.store.portfolio().positions
            for market, symbols in self.candidates.items():
                symbols = list(symbols) + ([BENCHMARKS[market]] if market in BENCHMARKS else [])
                due.extend(
                    (s, market)
                    for s in symbols
                    if (now - self.strategy_requests.get(s, datetime.min.replace(tzinfo=timezone.utc))).total_seconds()
                    >= 60
                )
            due.sort(
                key=lambda item: (
                    self.strategy_requests.get(item[0], datetime.min.replace(tzinfo=timezone.utc)),
                    item[0] not in held and item[0] not in BENCHMARKS.values(),
                )
            )
            for group in ({"CRYPTO"}, {"US", "KR"}):
                for symbol, market in (item for item in due if item[1] in group):
                    if market not in self.brokers:
                        continue
                    try:
                        broker = self.brokers[market]
                        self.strategy_requests[symbol] = utcnow()
                        if market == "CRYPTO":
                            rows = await broker.candles(symbol, count=66)
                        else:
                            rows = (await broker.candles(symbol, count=21))["result"]["candles"]
                        received_at = utcnow()
                        bars = parse_broker_bars(rows, market, received_at)
                        if bars and bars != self.strategy_bars.get(symbol):
                            if self.market_tape and market == "CRYPTO":
                                self.market_tape.bars(received_at, symbol, bars)
                                if self.shadow:
                                    self.shadow.offer(received_at, "bars", symbol, bars)
                            self.strategy_bars[symbol] = bars
                    except (ArithmeticError, KeyError, ValueError, TypeError, httpx.HTTPError, RuntimeError):
                        self.health["strategy_bars"] = "일부 종목 봉 갱신 지연"
            await asyncio.sleep(3)

    def option_flow(self, symbol, now):
        flow = self.store.get("option_flow:" + symbol)
        if not flow:
            return None
        option = OptionFlow.model_validate(flow)
        return option if option.usable(now) else None

    def strategy_data(self, tick, now):
        return features(
            self.strategy_bars.get(tick.symbol, []),
            self.strategy_bars.get(BENCHMARKS.get(tick.market), []),
            tick,
            now,
            simulated=tick.source == "synthetic",
        )

    def position_stats(self, pos, now, tick):
        if not pos:
            return None, None
        value = pos.value_krw
        if pos.trade_plan and tick.bid:
            fee = Decimal(str(self.policy.fee_bps)) / 10000
            slip = Decimal(str(self.policy.slippage_bps)) / 10000
            value = pos.quantity * tick.bid * pos.fx_rate * (1 - slip) * (1 - fee)
        rate = float(value / pos.cost_krw - 1) if pos.cost_krw else None
        age = (now - pos.opened_at).total_seconds() / 60 if pos.opened_at else None
        return rate, age

    @staticmethod
    def position_exit(pos, rate, age):
        if pos.trade_plan:
            return managed_exit(pos.trade_plan, rate, pos.peak_return, age)
        return exit_reason(pos.market, rate, age, version=pos.strategy_version or SWING_VERSION)

    def entry_plan(self, tick, data, now, version):
        closed = self.store.get("position_closed:" + tick.symbol)
        if closed and tick.source != "synthetic":
            elapsed = (now - datetime.fromisoformat(closed)).total_seconds() / 60
            if elapsed < COOLDOWN_MINUTES[tick.market]:
                return None, "직전 청산 직후 재진입 대기"
        return build_trade_plan(tick.market, data, tick, self.policy, version=version)

    def local_trigger(self, tick, pos, now, *, protective_only=False):
        if not tick.market_open or not self.policy.enabled_markets.get(tick.market, False):
            return None
        single_entry_check = not pos and self.paper_strategy_version in COST_AWARE_VERSIONS
        data = None if protective_only else self.strategy_data(tick, now)
        last = self.evaluated_bar.get(tick.symbol)
        due = data and (not last or last[0] != data["bar_at"] or (
            not single_entry_check and (now - last[1]).total_seconds() >= 15
        ))
        position_return, age = self.position_stats(pos, now, tick)
        risk_check = bool(pos and self.position_exit(pos, position_return, age))
        previous_check = self.last_exit_check.get(tick.symbol)
        if risk_check and previous_check and (now - previous_check).total_seconds() < 15:
            risk_check = False
        if not (due or risk_check):
            return None
        if data:
            self.evaluated_bar[tick.symbol] = (data["bar_at"], now)
        if risk_check:
            self.last_exit_check[tick.symbol] = now
        return Event(
            symbol=tick.symbol,
            market=tick.market,
            kind="position_risk" if risk_check else "strategy_bar",
            score=90 if risk_check else 65,
            ts=tick.ts,
            reason="보유 위험 재평가" if risk_check else "완료 봉·최신 호가 기준 단기 신호 평가",
            features={key: value for key, value in (data or {}).items() if type(value) in (int, float)},
        )

    async def _refresh_quotes(self, fetch, interval):
        while not self.stop.is_set():
            await fetch()
            await asyncio.sleep(interval)

    async def close(self):
        self.stop.set()
        for task in self.tasks:
            task.cancel()
        for task in self.tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self.http.aclose()
        provider_client = getattr(self.default_provider, "client", None)
        if provider_client is not None and provider_client is not self.http:
            await provider_client.aclose()
        self.registry.close()
        if self.shadow:
            await self.shadow.stop()
        if self.market_tape:
            self.market_tape.close()
        self.store.close()

    def synthetic_batch(self, now):
        self.step += 1
        batch = []
        for index, (symbol, name, market, currency, base) in enumerate(INSTRUMENTS):
            delta = self.rng.gauss(0.000015, 0.00035)
            shock = (self.step + index * 7) % 45 == 0
            shock_step = self.step - (self.step + index * 7) % 45
            rising = bool((shock_step // 45 + index) % 2)
            if shock:
                delta += 0.018 if rising else -0.015
            old = self.prices[symbol]
            price = old * Decimal(str(1 + delta))
            self.prices[symbol] = price
            batch.append(
                Tick(
                    symbol=symbol,
                    name=name,
                    market=market,
                    currency=currency,
                    price=price,
                    ts=now,
                    bid=price * Decimal(".9998"),
                    ask=price * Decimal("1.0002"),
                    volume=1000 if shock else max(1, self.rng.gauss(100, 8)),
                    liquidity_krw=200000000,
                    imbalance=(0.7 if rising else -0.7) if self.step - shock_step <= 5 else self.rng.uniform(-0.2, 0.2),
                    change_pct=float(price / Decimal(str(base)) - 1) * 100,
                    fx_rate=1400 if currency == "USD" else 1,
                    fx_ts=now,
                    source="synthetic",
                    external_share_allowed=False,
                )
            )
        return batch

    async def ingest(self, tick, *, received_at=None):
        now = received_at or utcnow()
        prior = self.ticks.get(tick.symbol)
        if prior and (tick.ts, tick.book_ts or tick.ts) <= (prior.ts, prior.book_ts or prior.ts):
            return
        if (max(tick.ts, tick.book_ts or tick.ts) - now).total_seconds() > 2:
            return
        if self.market_tape and tick.source == "upbit-live":
            self.market_tape.append(now, "tick", tick.symbol, tick)
            if self.shadow:
                self.shadow.offer(now, "tick", tick.symbol, tick)
        tick = tick.model_copy(
            update={"external_share_allowed": tick.source in self.settings.get("licensed_market_sources", [])}
        )
        if not tick.external_share_allowed and not self.store.get("restricted_market_history", False):
            self.store.put("restricted_market_history", True)
        self.ticks[tick.symbol] = tick
        simulated = tick.source == "synthetic"
        if simulated:
            self.strategy_bars[tick.symbol] = self.synthetic_bars.add(tick)
        strategy_clock = tick.ts if simulated else now
        async with self.execution.lock:
            p = self.store.portfolio()
            day = now.astimezone(timezone(timedelta(hours=9))).date().isoformat()
            if p.day != day:
                p.day = day
                p.daily_buy_stop = False
                p.day_start_equity_krw = p.equity_krw
            if tick.symbol in p.positions:
                pos = p.positions[tick.symbol]
                pos.last_price = tick.price
                if tick.fx_rate:
                    pos.fx_rate = tick.fx_rate
                if (
                    pos.trade_plan
                    and tick.market_open
                    and 0 <= (now - tick.ts).total_seconds() <= self.policy.max_data_age_seconds
                ):
                    rate, _ = self.position_stats(pos, now, tick)
                    if rate is not None:
                        pos.peak_return = max(pos.peak_return, Decimal(str(rate)))
            if 1 - p.equity_krw / p.day_start_equity_krw >= Decimal(str(self.policy.max_daily_loss_fraction)):
                p.daily_buy_stop = True
            p.peak_equity_krw = max(p.peak_equity_krw, p.equity_krw)
            self.store.save_portfolio(p)
        if isinstance(self.execution.broker, DepthPaperBroker) and self.execution.broker.pending:
            await self.execution.advance_paper_book(tick, now)
            p = self.store.portfolio()
        event = None
        if p.reconciled and not (p.kill_switch or p.halt_reason):
            external = self.decision.provider.external
            event = self.local_trigger(tick, p.positions.get(tick.symbol), strategy_clock,
                                       protective_only=p.entries_paused or external)
            if not event and external and not p.entries_paused:
                event = self.detector.update(tick, held=tick.symbol in p.positions)
        if event:
            self.queue.push(event)
            self.store.record("event", event)
            self.wake.set()
        self.health["feed"] = "connected"
        if self.last_equity_record is None or (now - self.last_equity_record).total_seconds() >= 5:
            self.store.record("equity", {"ts": now.isoformat(), "equity": float(p.equity_krw)})
            self.last_equity_record = now

    async def process_event(self, event, now=None):
        simulation_time = now
        now = now or utcnow()
        tick = self.ticks.get(event.symbol)
        if event.symbol in self.policy.disabled_symbols or not self.policy.enabled_markets.get(event.market, False):
            return
        if not tick or (now - event.ts).total_seconds() > 60:
            return
        p = self.store.portfolio()
        if p.kill_switch or p.halt_reason or not p.reconciled:
            return
        pos = p.positions.get(event.symbol)
        position_return, age = self.position_stats(pos, now, tick)
        position_exit = self.position_exit(pos, position_return, age) if pos else None
        protective = bool(position_exit)
        if (p.entries_paused or event.kind == "position_risk") and not protective:
            return
        relevant_news = [
            x
            for x in self.store.records("news", 30)
            if event.symbol in x.get("symbols", [])
            and (now - datetime.fromisoformat(x["published_at"])).total_seconds() <= 3600
        ]
        if self.store.get("restricted_market_history", False) or any(
            not x.get("external_llm_allowed") for x in relevant_news
        ):
            tick = tick.model_copy(update={"external_share_allowed": False})
        if self.ai_model != "local" and not self.decision.provider.external and not protective:
            self.health["decision"] = "external_model_not_configured"
            return
        strategy_data = self.strategy_data(tick, now)
        using_local = protective or isinstance(self.decision.provider, LocalDecisionProvider)
        version = self.paper_strategy_version
        if pos:
            version = pos.trade_plan.version if pos.trade_plan else (pos.strategy_version or SWING_VERSION)
        planned_entry = using_local and version in MANAGED_VERSIONS and not pos
        plan, entry_block = self.entry_plan(tick, strategy_data, now, version) if planned_entry else (None, None)
        model_inputs = None
        if planned_entry and version in COST_AWARE_VERSIONS and strategy_data and tick.source == "upbit-live":
            model_inputs = net_inputs(strategy_data, plan)
            strategy_data = strategy_data | {"cost_swing_input": True}
            if version == NET_FILTER_VERSION:
                strategy_data["net_forecast"] = self.net_filter.predict(tick.symbol, now, model_inputs)
        if planned_entry and version == QLIB_VERSION and strategy_data and tick.source == "upbit-live":
            score = self.qlib_model.score(tick.symbol, self.strategy_bars.get(tick.symbol, ()))
            cost = float(plan.estimated_cost) if plan else 0
            strategy_data = strategy_data | {"qlib_forecast": score, "qlib_threshold": max(.002, cost + .0005)}
        option = self.option_flow(tick.symbol, now)
        decision = await self.decision.decide(
            event,
            tick,
            {
                "position_quantity": float(pos.quantity) if pos else 0,
                "local_strategy": {
                    "version": version,
                    "features": strategy_data,
                    "entry_block": entry_block,
                    "planned_exit": position_exit,
                    "managed": bool(pos and pos.trade_plan),
                    "options": option.model_dump(mode="json") if option else None,
                    "position_return": position_return,
                    "position_age_minutes": age,
                },
                "portfolio_summary": {
                    "equity_krw": float(p.equity_krw),
                    "invested_krw": float(p.equity_krw - p.cash_krw),
                },
                "market_summary": self.detector.market_summary(),
                "risk_policy": self.policy.model_dump(mode="json"),
                "news": [
                    {k: x[k] for k in ("title", "url", "published_at", "event_at") if k in x} for x in relevant_news[:5]
                ],
            },
            now,
        )
        self.health["decision"] = decision.provider
        if decision.action == "HOLD":
            return
        # Use refreshed state/price after potentially slow model inference.
        p = self.store.portfolio()
        tick = self.ticks[event.symbol]
        now = simulation_time or utcnow()

        def fresh(symbol):
            quote = self.ticks.get(symbol)
            if not quote or not -2 <= (now - quote.ts).total_seconds() <= self.policy.max_data_age_seconds:
                return False
            return quote.currency != "USD" or bool(
                quote.fx_rate
                and quote.fx_ts
                and -2 <= (now - quote.fx_ts).total_seconds() <= self.policy.max_fx_age_seconds
            )

        active_buys = [order for order in self.store.active_orders() if order.side == "BUY"] if decision.action == "BUY" else []
        held_or_pending = p.positions.keys() | {order.symbol for order in active_buys}
        if decision.action == "BUY" and tick.symbol not in held_or_pending and len(held_or_pending) >= MAX_NEW_POSITIONS:
            self.store.audit("position_count_limit", {"decision_id": decision.id})
            return
        if decision.action == "BUY" and not all(fresh(symbol) for symbol in p.positions):
            self.store.audit("stale_portfolio_valuation", {"decision_id": decision.id})
            return
        fraction = Decimal(str(decision.position_fraction))
        fx = tick.fx_rate or Decimal(1)
        depth_execution = isinstance(self.execution.broker, DepthPaperBroker) and tick.source == "upbit-live"
        if decision.action == "SELL":
            pos = p.positions.get(event.symbol)
            if not pos:
                return
            execution_price = tick.bid if (pos.trade_plan or depth_execution) and tick.bid else tick.price
            quantity = min(
                pos.quantity * min(Decimal(1), fraction / FULL_EXIT_FRACTION),
                self.policy.max_order_krw / (execution_price * fx),
            )
        else:
            fraction = min(fraction, self.policy.strategy_buy_fraction)
            execution_price = tick.ask if (plan or depth_execution) and tick.ask else tick.price
            planned_size = min(p.equity_krw * fraction, self.policy.max_order_krw)
            quoted_target = planned_size
            if planned_entry:
                if not plan:
                    return
                planned_size = size_for_trade(planned_size, p, tick.market, plan, pending=active_buys)
                self.store.audit(
                    "paper_trade_plan",
                    {
                        "decision_id": decision.id,
                        "planned_size_krw": str(planned_size),
                        "before_loss_limits_krw": str(quoted_target),
                        "plan": plan.model_dump(mode="json"),
                    },
                )
                if planned_size <= 0:
                    self.store.audit("local_open_risk_budget", {"decision_id": decision.id})
                    return
            quantity = planned_size / (execution_price * fx)
        unit = Decimal(".00000001") if tick.market == "CRYPTO" else Decimal(1)
        quantity = quantity.quantize(unit, rounding=ROUND_DOWN)
        if quantity <= 0:
            return
        order = OrderIntent(
            id=uid(),
            decision_id=decision.id,
            symbol=tick.symbol,
            market=tick.market,
            side=decision.action,
            quantity=quantity,
            price=execution_price,
            currency=tick.currency,
            fx_rate=fx,
            trade_plan=plan if decision.action == "BUY" else None,
            strategy_version=version if using_local else None,
            created_at=now,
            valid_until=decision.valid_until,
        )
        if self.replay and order.side == "BUY" and version == COST_SWING_VERSION and model_inputs:
            self.store.put("replay_candidate:" + order.id, model_inputs)
        await self.execution.execute(order, tick, now)

    async def simulate_steps(self, steps):
        start = utcnow() - timedelta(seconds=steps)
        for n in range(steps):
            now = start + timedelta(seconds=n)
            for t in self.synthetic_batch(now):
                await self.ingest(t)
            while len(self.queue):
                await self.process_event(self.queue.pop(), now)

    async def _monitor(self):
        if self.feed == "toss":
            await self._toss_monitor()
            return
        if self.feed == "synthetic":
            while not self.stop.is_set():
                for tick in self.synthetic_batch(utcnow()):
                    await self.ingest(tick)
                await asyncio.sleep(1)
            return
        # Live quotation, paper execution. Select top liquid KRW markets from all instruments.
        from trader.brokers.upbit import UpbitBroker

        broker = UpbitBroker(self.http)
        self.brokers["CRYPTO"] = broker
        cursor = 0
        retry = 1
        while not self.stop.is_set():
            try:
                all_markets = await broker.instruments()
                codes = [
                    x["market"]
                    for x in all_markets
                    if x["market"].startswith("KRW-")
                    and x.get("market_warning", "NONE") == "NONE"
                    and not (x.get("market_event") or {}).get("warning", False)
                ]
                held = [s for s in self.store.portfolio().positions if s.startswith("KRW-")]
                listed = {row["market"] for row in all_markets}
                held = [s for s in held if s in listed]
                if self.watchlist_only:
                    selected = [s for s, _, market in WATCHLIST if market == "CRYPTO" and s in codes]
                else:
                    snapshots = []
                    for i in range(0, len(codes), 100):
                        snapshots.extend(await broker.tickers(codes[i : i + 100]))
                    ranked = sorted(snapshots, key=lambda row: row.get("acc_trade_price_24h", 0), reverse=True)
                    selected = [row["market"] for row in ranked[:20]]
                    if self.personal_profile:
                        batch, cursor = rotating_batch(sorted(codes), cursor, 20)
                        selected += batch
                selected = list(dict.fromkeys(held + selected))
                self.candidates["CRYPTO"] = selected
                refresh_at = asyncio.get_running_loop().time() + 300
                self.health["universe"] = len(codes)
                self.health["selected"] = len(selected)
                names = {x["market"]: x.get("korean_name", x["market"]) for x in all_markets}
                books = {}
                latest = {}
                self.health["feed"] = "connecting"
                async for data in broker.stream(
                    [{"type": "ticker", "codes": selected}, {"type": "orderbook", "codes": selected}]
                ):
                    if (
                        self.personal_profile
                        and not self.watchlist_only
                        and asyncio.get_running_loop().time() >= refresh_at
                    ):
                        break
                    kind = data.get("type")
                    symbol = data.get("code")
                    if kind == "orderbook":
                        books[symbol] = data
                    elif kind == "ticker":
                        latest[symbol] = data
                    if symbol not in books or symbol not in latest:
                        continue
                    book = books[symbol]
                    raw = latest[symbol]
                    if abs(raw["timestamp"] - book["timestamp"]) > self.policy.max_data_age_seconds * 1000:
                        continue
                    units = book["orderbook_units"]
                    first = units[0]
                    price = Decimal(str(raw["trade_price"]))
                    bid_size = sum(Decimal(str(x["bid_size"])) for x in units)
                    ask_size = sum(Decimal(str(x["ask_size"])) for x in units)
                    liquidity = min(bid_size, ask_size) * price
                    tick = Tick(
                        symbol=symbol,
                        name=names.get(symbol, symbol),
                        market="CRYPTO",
                        currency="KRW",
                        price=price,
                        ts=datetime.fromtimestamp(raw["timestamp"] / 1000, timezone.utc),
                        bid=first["bid_price"],
                        ask=first["ask_price"],
                        book_ts=datetime.fromtimestamp(book["timestamp"] / 1000, timezone.utc),
                        bid_levels=[(level["bid_price"], level["bid_size"]) for level in units[:10]],
                        ask_levels=[(level["ask_price"], level["ask_size"]) for level in units[:10]],
                        volume=raw.get("trade_volume", 0),
                        liquidity_krw=liquidity,
                        imbalance=float((bid_size - ask_size) / (bid_size + ask_size)) if bid_size + ask_size else 0,
                        change_pct=raw.get("signed_change_rate", 0) * 100,
                        source="upbit-live",
                        external_share_allowed=False,
                    )
                    prior_ts = self.last_ingested.get(symbol)
                    quote_ts = max(tick.ts, tick.book_ts)
                    if not prior_ts or (quote_ts - prior_ts).total_seconds() >= 1:
                        await self.ingest(tick)
                        self.last_ingested[symbol] = quote_ts
                    retry = 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.health["feed"] = "disconnected:" + type(exc).__name__
                self.store.audit("feed_disconnect", {"error_class": type(exc).__name__})
                await asyncio.sleep(retry)
                retry = min(retry * 2, 30)

    async def _toss_monitor(self):
        from trader.brokers.toss import TossBroker
        from trader.marketdata import normalize_toss_tick

        broker = TossBroker(
            self.http,
            client_id=self.credentials["toss_client_id"],
            client_secret=self.credentials["toss_client_secret"],
            account_seq=self.credentials.get("toss_account"),
        )
        self.brokers.update(US=broker, KR=broker)
        watch = {s: m for s, _, m in WATCHLIST if m != "CRYPTO"}
        symbols = self.settings.get(
            "toss_symbols", list(watch) if self.watchlist_only else ["005930", "000660", "AAPL", "MSFT"]
        )
        if not isinstance(symbols, list) or not 1 <= len(symbols) <= 20:
            raise ValueError("toss_symbols must contain 1..20 symbols")
        universe = []
        cursor = 0
        refresh_at = 0
        rotate_at = 0
        sweep_cursor = 0
        observations = {}
        batch = []
        backoff = 2
        while not self.stop.is_set():
            try:
                if self.personal_profile and not self.watchlist_only:
                    clock = asyncio.get_running_loop().time()
                    if clock >= refresh_at:
                        catalog = set()
                        for exchange in ("NYSE", "NASDAQ", "AMEX", "US_ETC"):
                            rows = (await broker.instruments(exchange))["result"]
                            catalog.update(row["symbol"] for row in rows)
                        if not catalog:
                            raise ValueError("Empty US stock catalog")
                        universe = sorted(catalog)
                        refresh_at = clock + 86400
                        rotate_at = 0
                        self.health["us_universe"] = len(universe)
                    # Screen one official-size quote batch per poll. Only the focus list needs per-symbol books.
                    screen, sweep_cursor = rotating_batch(universe, sweep_cursor, 200)
                    for quote in (await broker.tickers(screen))["result"]:
                        try:
                            symbol = quote["symbol"]
                            price = Decimal(quote["lastPrice"])
                            stamp = datetime.fromisoformat(quote["timestamp"])
                            if price <= 0 or not -2 <= (utcnow() - stamp).total_seconds() <= 30:
                                continue
                            old = observations.get(symbol)
                            if old and stamp <= old[1]:
                                continue
                            move = abs(price / old[0] - 1) if old else Decimal(0)
                            observations[symbol] = (price, stamp, move)
                        except (ArithmeticError, ValueError, TypeError, KeyError):
                            continue
                    if clock >= rotate_at:
                        rotating, cursor = rotating_batch(universe, cursor, 6)
                        movers = sorted(
                            (
                                symbol
                                for symbol in universe
                                if symbol in observations
                                and (utcnow() - observations[symbol][1]).total_seconds() <= 300
                            ),
                            key=lambda symbol: observations[symbol][2],
                            reverse=True,
                        )
                        batch = list(dict.fromkeys(rotating + movers[:6]))
                        rotate_at = clock + 900
                    held = [s for s, p in self.store.portfolio().positions.items() if p.market == "US"]
                    symbols = list(dict.fromkeys(held + batch))
                fx = (await broker.exchange_rate("USD", "KRW"))["result"]
                if self.watchlist_only:
                    holdings = [s for s, p in self.store.portfolio().positions.items() if p.market in {"US", "KR"}]
                    symbols = list(dict.fromkeys(list(symbols) + holdings))
                calendars = {c: (await broker.market_calendar(c))["result"] for c in ("KR", "US")}
                quotes = (await broker.tickers(symbols))["result"]
                for market, currency in (("KR", "KRW"), ("US", "USD")):
                    self.candidates[market] = [q["symbol"] for q in quotes if q.get("currency") == currency]
                accepted = 0
                for quote in quotes:
                    try:
                        book = (await broker.orderbook(quote["symbol"]))["result"]
                        country = "US" if quote["currency"] == "USD" else "KR"
                        bars = self.strategy_bars.get(quote["symbol"], [])
                        volume = bars[-1].volume if bars else 0
                        tick = normalize_toss_tick(quote, book, fx, calendars[country], utcnow(), volume=volume)
                        await self.ingest(tick)
                        accepted += 1
                    except (ValueError, KeyError, TypeError):
                        self.health["toss"] = "stale_or_closed_data"
                        continue
                self.health["toss"] = "connected" if accepted else "no_valid_quotes"
                backoff = 2
                await asyncio.sleep(3)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.health["toss"] = "disconnected:" + type(exc).__name__
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)

    def ingest_news(self, payload, now=None):
        from trader.domain import Event
        from trader.research.news import NewsItem

        now = now or utcnow()
        item = NewsItem(
            source=payload["source"],
            title=payload["title"],
            url=payload["url"],
            published_at=datetime.fromisoformat(payload["published_at"]),
            received_at=now,
            event_at=datetime.fromisoformat(payload["event_at"]) if payload.get("event_at") else None,
            symbols=tuple(payload.get("symbols", [])),
            text=payload.get("text", ""),
        )
        assessment = self.news_filter.accept(item, now)
        if not assessment.accepted:
            return asdict(assessment)
        key = "news:" + assessment.fingerprint
        if self.store.get(key):
            return {"accepted": False, "reason": "duplicate_persisted"}
        record = {
            "source": item.source,
            "title": item.title,
            "url": item.url,
            "published_at": item.published_at.isoformat(),
            "event_at": item.event_at.isoformat() if item.event_at else None,
            "symbols": list(item.symbols),
            "external_llm_allowed": assessment.external_llm_allowed,
        }
        with self.store.transaction():
            self.store.put(key, True)
            self.store.record("news", record)
        for symbol in item.symbols:
            if symbol in self.ticks:
                self.queue.push(
                    Event(
                        symbol=symbol,
                        market=self.ticks[symbol].market,
                        kind="news",
                        external_share_allowed=assessment.external_llm_allowed,
                        score=70,
                        reason="검증된 출처의 신규 뉴스: " + item.title[:300],
                        ts=now,
                        features={"news_relevance": assessment.relevance},
                    )
                )
                self.wake.set()
        return asdict(assessment)

    async def _decisions(self):
        while not self.stop.is_set():
            await self.wake.wait()
            self.wake.clear()
            while len(self.queue):
                try:
                    self.health["worker"] = "analyzing"
                    await self.process_event(self.queue.pop())
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    p = self.store.portfolio()
                    p.halt_reason = "worker_failure"
                    self.store.save_portfolio(p)
                    self.store.audit("worker_error", {"error_class": type(exc).__name__})
                finally:
                    self.health["worker"] = "idle"

    async def _watchdog(self):
        while not self.stop.is_set():
            await asyncio.sleep(5)
            now = utcnow()
            if self.ticks and all(
                (now - t.ts).total_seconds() > self.policy.max_data_age_seconds for t in self.ticks.values()
            ):
                self.health["feed"] = "stale"
            for task in self.tasks:
                if task is not asyncio.current_task() and task.done():
                    p = self.store.portfolio()
                    p.halt_reason = "background_task_failed"
                    self.store.save_portfolio(p)
                    self.health[task.get_name()] = "failed"
            await self.execution.reconcile()

    def snapshot(self):
        p = self.store.portfolio()
        equity = p.equity_krw
        now = utcnow()
        today = now.astimezone(timezone(timedelta(hours=9))).date().isoformat()
        daily_base = p.day_start_equity_krw if p.day == today else None
        positions = []
        for pos in p.positions.values():
            positions.append(
                pos.model_dump(mode="json")
                | {"value_krw": float(pos.value_krw), "pnl_krw": float(pos.value_krw - pos.cost_krw)}
            )
        candidates = {s for symbols in self.candidates.values() for s in symbols}
        watchlist_quotes = None
        if self.public_watchlist:
            watchlist_quotes = []
            for symbol, item in self.public_watchlist.quotes.items():
                tick = self.ticks.get(symbol)
                if self.feed == "synthetic" or symbol not in candidates:
                    status = "reference"
                elif (
                    not self.policy.enabled_markets.get(item["market"], False) or symbol in self.policy.disabled_symbols
                ):
                    status = "disabled"
                elif not tick or (utcnow() - tick.ts).total_seconds() > self.policy.max_data_age_seconds:
                    status = "awaiting_quote"
                elif not tick.market_open:
                    status = "closed"
                elif self.strategy_data(tick, utcnow()) is None:
                    status = "warming"
                else:
                    status = "monitoring"
                watchlist_quotes.append(item | {"strategy_status": status})
        return {
            "mode": self.mode,
            "feed": self.feed,
            "time": now.isoformat(),
            "status": "stopped"
            if p.kill_switch
            else "degraded"
            if p.halt_reason or self.health["feed"] != "connected"
            else "running",
            "portfolio": {
                "equity_krw": float(equity),
                "cash_krw": float(p.cash_krw),
                "invested_krw": float(equity - p.cash_krw),
                "pnl_krw": float(equity - p.initial_equity_krw),
                "return_pct": float(equity / p.initial_equity_krw - 1) * 100,
                "day_pnl_krw": float(equity - daily_base) if daily_base else None,
                "day_return_pct": float(equity / daily_base - 1) * 100 if daily_base else None,
                "positions": positions,
                "fees_krw": float(p.total_fees_krw),
            },
            "ticks": [t.model_dump(mode="json", exclude={"bid_levels", "ask_levels"}) for t in self.ticks.values()],
            "strategy": {
                "version": self.paper_strategy_version,
                "local_active": isinstance(self.decision.provider, LocalDecisionProvider),
                "universe": "watchlist" if self.watchlist_only else "screened",
                "candidates": self.candidates,
                "options_sources": len(self.settings.get("trusted_option_sources", [])),
                "position_limit": MAX_NEW_POSITIONS,
                "uses_trade_plan": self.paper_strategy_version in MANAGED_VERSIONS,
                "planned_risk_pct": {
                    "trade": float(TRADE_RISK_FRACTION * 100),
                    "market": float(MARKET_RISK_FRACTION * 100),
                    "account": float(PORTFOLIO_RISK_FRACTION * 100),
                },
            },
            "watchlist_quotes": watchlist_quotes,
            "events": self.store.records("event", 100),
            "decisions": self.store.records("decision", 100),
            "orders": [o.model_dump(mode="json") for o in self.store.orders(100)],
            "usage": self.budget.summary(utcnow()),
            "ai_settings": self.ai_settings(),
            "live_ai_settings": self.live_ai_settings(),
            "risk": self.policy.model_dump(mode="json"),
            "paper_limits": {
                "applied_at": self.risk_applied_at,
                "strategy_buy_cap_krw": float(
                    min(equity * self.policy.strategy_buy_fraction, self.policy.max_order_krw)
                ),
                "strategy_buy_cap_pct": float(self.policy.strategy_buy_fraction * 100),
            },
            "controls": {
                "kill_switch": p.kill_switch, "halt_reason": p.halt_reason,
                "entries_paused": p.entries_paused, "reconciled": p.reconciled,
                "resume_allowed": p.reconciled and p.halt_reason in {"", "unresolved_order"},
            },
            "health": self.health,
            "equity_history": self.store.equity_history(now - timedelta(hours=24)),
            "capabilities": [
                {
                    "broker": "Upbit",
                    "market_data": "public REST / WebSocket",
                    "orders": "adapter, disabled",
                    "status": "live quotes"
                    if self.feed in {"upbit", "brokers"} and any(t.source == "upbit-live" for t in self.ticks.values())
                    else "not connected",
                },
                {
                    "broker": "Toss Securities",
                    "market_data": "OAuth required",
                    "orders": "adapter, disabled",
                    "status": self.health.get("toss", "not connected"),
                },
            ],
            "backtests": self.store.records("backtest", 10),
            "paper_replays": self.store.records("paper_replay", 1),
            "paper_shadow": self.shadow.report if self.shadow else None,
            "strategies": self.strategy_catalog(),
        }

    def backtest(self, symbol, count=300):
        start = datetime(2025, 1, 1, tzinfo=timezone.utc)
        rng = random.Random(8)
        market = next((x for x in INSTRUMENTS if x[0] == symbol), None)
        if not market:
            raise ValueError("unknown demo symbol")
        bars = []
        previous = market[4]
        for i in range(count):
            close = previous * (1 + rng.gauss(0.0004, 0.015))
            bars.append(
                Bar(
                    timestamp=start + timedelta(days=i),
                    open=previous,
                    close=close,
                    currency=market[3],
                    fx_rate=1400 if market[3] == "USD" else 1,
                )
            )
            previous = close

        def strategy(history):
            if len(history) < 20:
                return Signal(0)
            mean = sum(x.close for x in history[-20:]) / 20
            return Signal(0.2 if history[-1].close > mean else 0)

        result = Backtester(
            initial_cash=10000000,
            fee_bps=self.policy.fee_bps,
            slippage_bps=self.policy.slippage_bps,
            periods_per_year=365 if market[2] == "CRYPTO" else 252,
        ).run(bars, strategy)
        data = result.to_dict() | {
            "id": uid(),
            "symbol": symbol,
            "data_source": "synthetic",
            "bars": count,
            "created_at": utcnow().isoformat(),
        }
        self.store.record("backtest", data)
        return data
