import asyncio
import hmac
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.middleware.trustedhost import TrustedHostMiddleware

from trader.domain import RiskPolicy, utcnow
from trader.local_strategy import PAPER_VERSIONS, OptionFlow
from trader.research.dashboard_news import WatchlistNews
from trader.research.paper_replay import PaperShadow, run_paper_replay
from trader.runtime import Runtime
from trader.security import InstanceLock
from trader.watchlist import WATCHLIST


class ControlRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kill_switch: bool


class EntryControlRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entries_paused: bool


class AISettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    model: str = Field(min_length=1, max_length=150)
    day_calls: int = Field(ge=0, le=10000)
    day_usd: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    month_usd: float | None = Field(default=None, gt=0, allow_inf_nan=False)


class PaperStrategyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str = Field(min_length=1, max_length=80)


class BacktestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: str = "KRW-BTC"
    bars: int = Field(default=300, ge=30, le=5000)


class ReplayRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    minutes: int = Field(default=60, ge=5, le=180)


class ShadowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    running: bool


def create_app(
    data_dir,
    token,
    *,
    feed="synthetic",
    start_background=True,
    provider=None,
    budget_config=None,
    allowed_hosts=None,
    public_watchlist=False,
):
    if len(token) < 32:
        raise ValueError("Admin token must be at least 32 characters")
    lock = InstanceLock(Path(data_dir) / "writer.lock")

    @asynccontextmanager
    async def lifespan(app):
        lock.acquire()
        try:
            app.state.runtime = Runtime(
                data_dir, feed=feed, provider=provider, budget_config=budget_config, public_watchlist=public_watchlist
            )
            app.state.watchlist_news = WatchlistNews()
            app.state.replay_lock = asyncio.Lock()
            app.state.shadow_lock = asyncio.Lock()
            if start_background:
                await app.state.runtime.start()
            try:
                yield
            finally:
                await app.state.runtime.close()
        finally:
            lock.release()

    app = FastAPI(
        title="Multi-Asset Trader", version="0.1.0", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )
    app.add_middleware(
        TrustedHostMiddleware, allowed_hosts=allowed_hosts or ["localhost", "127.0.0.1", "[::1]", "testserver"]
    )

    @app.middleware("http")
    async def auth(request: Request, call_next):
        if request.url.path.startswith("/api/"):
            expected = "Bearer " + token
            if not hmac.compare_digest(request.headers.get("Authorization", ""), expected):
                return JSONResponse({"detail": "Authentication required"}, status_code=401)
            origin = request.headers.get("Origin")
            if origin and origin != f"{request.url.scheme}://{request.url.netloc}":
                return JSONResponse({"detail": "Cross-origin requests denied"}, status_code=403)
            if request.headers.get("Sec-Fetch-Site") == "cross-site":
                return JSONResponse({"detail": "Cross-site requests denied"}, status_code=403)
            if request.method in {"POST", "PATCH", "PUT"}:
                if "application/json" not in request.headers.get("Content-Type", ""):
                    return JSONResponse({"detail": "JSON required"}, status_code=415)
                # The application is localhost by default. Reverse proxy must also limit body sizes.
                try:
                    size = int(request.headers.get("Content-Length", "0"))
                except ValueError:
                    return JSONResponse({"detail": "Invalid content length"}, status_code=400)
                if size > 65536:
                    return JSONResponse({"detail": "Request too large"}, status_code=413)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'"
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/healthz")
    async def health():
        return {"service": "multi-asset-trader", "status": "ok"}

    @app.get("/api/state")
    async def state():
        return app.state.runtime.snapshot() | {"news_symbols": [{"symbol": s, "name": n} for s, n, _ in WATCHLIST]}

    @app.get("/api/watchlist-news/{symbol}")
    async def watchlist_news(symbol: str, background_tasks: BackgroundTasks, refresh: bool = False):
        research = app.state.watchlist_news
        try:
            snapshot = await research.latest(symbol, refresh=refresh)
        except KeyError:
            raise HTTPException(404, "관심 종목에 없는 자산입니다.") from None
        except (httpx.HTTPError, ValueError):
            raise HTTPException(502, "뉴스를 불러오지 못했습니다.") from None
        can_enrich = research.can_enrich(snapshot)
        if can_enrich:
            background_tasks.add_task(research.enrich, symbol, snapshot)
        return {
            "articles": snapshot.articles, "checked_at": snapshot.checked_at, "stale": snapshot.stale,
            "analysis_pending": can_enrich or snapshot.analyzing,
        }

    @app.get("/api/market-chart/{symbol}")
    async def market_chart(symbol: str, period: str = "1d", before: int | None = None):
        watch = app.state.runtime.public_watchlist
        if not watch:
            raise HTTPException(404, "공개 시세를 켜야 차트를 사용할 수 있습니다.")
        try:
            return await watch.chart(symbol, period, before=before)
        except KeyError:
            raise HTTPException(404, "지원하지 않는 종목 또는 기간입니다.") from None
        except (httpx.HTTPError, ValueError, TypeError, IndexError, ArithmeticError, OSError):
            raise HTTPException(502, "시세 제공처의 차트를 받지 못했습니다.") from None

    @app.post("/api/control")
    async def control(body: ControlRequest):
        rt = app.state.runtime
        async with rt.execution.lock:
            p = rt.store.portfolio()
            if not body.kill_switch:
                if not p.reconciled:
                    raise HTTPException(409, "미확정 주문 대조가 필요합니다.")
                if p.halt_reason not in {"", "unresolved_order"}:
                    raise HTTPException(409, "장애 원인을 해결하고 재시작해야 합니다.")
                p.halt_reason = ""
            p.kill_switch = body.kill_switch
            with rt.store.transaction():
                rt.store.save_portfolio(p)
                rt.store.audit("operator_control", body.model_dump())
        return {"kill_switch": p.kill_switch, "halt_reason": p.halt_reason}

    @app.patch("/api/paper-entries")
    async def paper_entries(body: EntryControlRequest):
        rt = app.state.runtime
        async with rt.execution.lock:
            p = rt.store.portfolio()
            if not body.entries_paused and (p.kill_switch or p.halt_reason or not p.reconciled):
                raise HTTPException(409, "모든 주문 정지를 먼저 해제하세요.")
            p.entries_paused = body.entries_paused
            with rt.store.transaction():
                rt.store.save_portfolio(p)
                rt.store.audit("operator_entries", body.model_dump())
        return body

    @app.patch("/api/risk")
    async def risk(body: dict):
        rt = app.state.runtime
        async with rt.execution.lock:
            try:
                policy = RiskPolicy.model_validate(rt.policy.model_dump() | body)
            except ValidationError:
                raise HTTPException(422, "유효하지 않은 위험 설정입니다.") from None
            with rt.store.transaction():
                rt.store.put("risk", policy)
                applied_at = rt.store.audit("operator_risk_update", policy.model_dump(mode="json"))
            rt.policy = policy
            rt.risk_applied_at = applied_at
            rt.execution.risk.policy = policy
            rt.execution.broker.fee = __import__("decimal").Decimal(str(policy.fee_bps)) / 10000
            rt.execution.broker.slippage = __import__("decimal").Decimal(str(policy.slippage_bps)) / 10000
        return policy.model_dump(mode="json")

    @app.patch("/api/ai-settings")
    async def ai_settings(body: AISettingsRequest):
        rt = app.state.runtime
        try:
            provider = rt.select_provider(body.model, strict=True)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        limits = body.model_dump(exclude={"model"}, exclude_none=True)
        with rt.store.transaction():
            rt.store.put("ai_model", body.model)
            rt.store.put("budget_config", rt.store.get("budget_config", {}) | limits)
            rt.store.audit("operator_ai_settings_update", body.model_dump())
        rt.ai_model = body.model
        rt.decision.provider = provider
        rt.budget.day_calls = body.day_calls
        if body.day_usd is not None:
            rt.budget.caps["day"] = body.day_usd
        if body.month_usd is not None:
            rt.budget.caps["month"] = body.month_usd
        return rt.ai_settings()

    @app.patch("/api/paper-strategy")
    async def paper_strategy(body: PaperStrategyRequest):
        rt = app.state.runtime
        if body.version not in PAPER_VERSIONS:
            raise HTTPException(422, "모의 엔진에서 실행 가능한 전략 버전만 적용할 수 있습니다.")
        with rt.store.transaction():
            rt.store.put("paper_strategy_version", body.version)
            rt.store.audit("operator_paper_strategy_update", body.model_dump())
        rt.paper_strategy_version = body.version
        return {"version": rt.paper_strategy_version, "mode": "paper"}

    @app.patch("/api/live-ai-settings")
    async def live_ai_settings(body: AISettingsRequest):
        rt = app.state.runtime
        if body.model not in rt.ai_settings()["models"]:
            raise HTTPException(422, "지원하지 않는 모델입니다.")
        draft = rt.live_ai_settings() | body.model_dump(exclude_none=True)
        # These values are draft configuration. There is no live executor in this service.
        stored = {k: draft[k] for k in ("model", "day_calls", "day_usd", "month_usd")}
        with rt.store.transaction():
            rt.store.put("live_ai_settings", stored)
            rt.store.audit("operator_live_ai_draft_update", stored)
        return rt.live_ai_settings()

    @app.patch("/api/budget")
    async def budget(body: dict):
        import math

        rt = app.state.runtime
        keys = {"hour_usd", "day_usd", "month_usd", "hour_tokens", "day_tokens", "month_tokens"}
        if (
            not body
            or set(body) - keys
            or any(type(v) not in {int, float} or not math.isfinite(v) or v <= 0 for v in body.values())
        ):
            raise HTTPException(422, "Positive finite budget values required")
        if any(k.endswith("_tokens") and int(v) != v for k, v in body.items()):
            raise HTTPException(422, "Integer tokens required")
        cfg = rt.store.get("budget_config", {}) | body
        for window in ("hour", "day", "month"):
            if window + "_usd" in cfg:
                rt.budget.caps[window] = cfg[window + "_usd"]
            if window + "_tokens" in cfg:
                rt.budget.token_caps[window] = cfg[window + "_tokens"]
        with rt.store.transaction():
            rt.store.put("budget_config", cfg)
            rt.store.audit("operator_budget_update", cfg)
        return rt.budget.summary(utcnow())

    @app.get("/api/audit")
    async def audit():
        import json

        rt = app.state.runtime
        return [
            dict(r) | {"payload": json.loads(r["payload"])}
            for r in rt.store.db.execute("SELECT * FROM audit ORDER BY seq DESC LIMIT 200")
        ]

    @app.post("/api/orders/{order_id}/cancel")
    async def cancel(order_id: str):
        try:
            return await app.state.runtime.execution.cancel(order_id)
        except KeyError:
            raise HTTPException(404, "Order not found") from None

    @app.post("/api/backtest")
    async def backtest(body: BacktestRequest):
        try:
            return app.state.runtime.backtest(body.symbol, body.bars)
        except ValueError:
            raise HTTPException(422, "Invalid backtest request") from None

    @app.post("/api/paper-replay")
    async def paper_replay(body: ReplayRequest):
        rt = app.state.runtime
        lock = app.state.replay_lock
        if lock.locked():
            raise HTTPException(409, "전략 비교가 진행 중입니다.")
        end = utcnow()
        args = (rt.data_dir, rt.policy, rt.store.portfolio().initial_equity_krw, end - timedelta(minutes=body.minutes), end)
        async with lock:
            try:
                report, _ = await asyncio.to_thread(lambda: asyncio.run(run_paper_replay(*args)))
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
            rt.store.record("paper_replay", report)
        return report

    @app.post("/api/paper-shadow")
    async def paper_shadow(body: ShadowRequest):
        rt = app.state.runtime
        if not rt.market_tape:
            raise HTTPException(409, "업비트 시세 연결이 필요합니다.")
        async with app.state.shadow_lock:
            if body.running:
                if rt.shadow and rt.shadow.report["running"]:
                    return rt.shadow.report
                if rt.shadow:
                    await rt.shadow.stop()
                rt.shadow = await PaperShadow.start(rt)
                return rt.shadow.report
            return await rt.shadow.stop() if rt.shadow else None

    @app.post("/api/option-flow/{symbol}")
    async def option_flow(symbol: str, body: OptionFlow):
        rt = app.state.runtime
        now = utcnow()
        if symbol not in rt.ticks and symbol not in {s for s, _, _ in WATCHLIST}:
            raise HTTPException(404, "등록된 종목의 옵션 흐름만 받을 수 있습니다.")
        if body.source not in rt.settings.get("trusted_option_sources", []):
            raise HTTPException(422, "설정한 옵션 공급사만 사용할 수 있습니다.")
        if not body.usable(now):
            raise HTTPException(422, "옵션 관측 시각 또는 거래량이 유효하지 않습니다.")
        prior = rt.option_flow(symbol, now)
        if prior and body.observed_at <= prior.observed_at:
            raise HTTPException(409, "기존보다 새로운 옵션 관측값을 입력하세요.")
        with rt.store.transaction():
            rt.store.put("option_flow:" + symbol, body)
            rt.store.audit(
                "option_flow_updated", {"symbol": symbol, "source": body.source, "ts": body.observed_at.isoformat()}
            )
        return {
            "accepted": True,
            "symbol": symbol,
            "expires_at": (body.observed_at + timedelta(minutes=15)).isoformat(),
        }

    @app.post("/api/news")
    async def news(body: dict):
        try:
            return app.state.runtime.ingest_news(body)
        except (KeyError, ValueError, TypeError):
            raise HTTPException(422, "Invalid news input") from None

    @app.post("/api/backup")
    async def backup():
        rt = app.state.runtime
        directory = rt.data_dir / "backups"
        directory.mkdir(exist_ok=True)
        name = "trader-" + utcnow().strftime("%Y%m%dT%H%M%S") + ".db"
        rt.store.backup(directory / name)
        rt.store.audit("backup", {"file": name})
        return {"file": name}

    @app.get("/")
    async def index():
        return FileResponse(Path(__file__).parent / "static" / "index.html")

    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
    return app
