import pytest
from fastapi.testclient import TestClient

from trader.api import create_app
from trader.security import InstanceLock, Vault

TOKEN = "test-admin-token-at-least-32-characters"
HEAD = {"Authorization": "Bearer " + TOKEN}


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path, TOKEN, start_background=False)) as c:
        yield c


def test_api_auth_and_cross_origin_denied(client):
    assert client.get("/api/state").status_code == 401
    assert client.get("/api/state", headers=HEAD).status_code == 200
    assert (
        client.post(
            "/api/control", headers=HEAD | {"Origin": "https://evil.example"}, json={"kill_switch": True}
        ).status_code
        == 403
    )


def test_emergency_stop_is_persistent_and_unknown_setting_rejected(client):
    assert client.post("/api/control", headers=HEAD, json={"kill_switch": True}).status_code == 200
    s = client.get("/api/state", headers=HEAD).json()
    assert s["controls"]["kill_switch"] is True
    assert client.patch("/api/risk", headers=HEAD, json={"max_order_krw": -1}).status_code == 422
    assert client.patch("/api/risk", headers=HEAD, json={"enable_margin": True}).status_code == 422


def test_risk_update_and_snapshot(client):
    r = client.patch("/api/risk", headers=HEAD, json={"max_order_krw": 10000})
    assert r.status_code == 200
    s = client.get("/api/state", headers=HEAD).json()
    assert float(s["risk"]["max_order_krw"]) == 10000
    assert s["feed"] == "synthetic" and s["mode"] == "paper"
    assert s["portfolio"]["equity_krw"] == 10000000


def test_equity_chart_retains_earlier_extremes_during_a_flat_balance(client, monkeypatch):
    from datetime import datetime, timedelta, timezone

    now = datetime(2026, 12, 7, 10, tzinfo=timezone.utc)
    earlier = now - timedelta(hours=2)
    earlier_marks = [
        (earlier + timedelta(seconds=5 * index), equity)
        for index, equity in enumerate((100, 110, 95, 100))
    ]
    recent_marks = [(now - timedelta(seconds=5 * index), 100) for index in reversed(range(240))]
    monkeypatch.setattr("trader.runtime.utcnow", lambda: now)
    monkeypatch.setattr("trader.store.utcnow", lambda: recorded_at)
    store = client.app.state.runtime.store
    for recorded_at, equity in [(now - timedelta(hours=25), 80), *earlier_marks, *recent_marks]:
        store.record("equity", {"ts": recorded_at.isoformat(), "equity": equity})

    response = client.get("/api/state", headers=HEAD)
    assert response.status_code == 200
    history = response.json()["equity_history"]
    assert history[:4] == [{"ts": at.isoformat(), "equity": equity} for at, equity in earlier_marks]
    assert history[-1] == {"ts": now.isoformat(), "equity": 100}
    assert len(history) < 20


def test_vault_roundtrip_wrong_key_and_no_plaintext(tmp_path):
    from cryptography.fernet import Fernet, InvalidToken

    path = tmp_path / "vault.enc"
    key = Fernet.generate_key()
    v = Vault(path, key)
    v.write({"api_key": "private-credential"})
    assert b"private-credential" not in path.read_bytes()
    assert v.read()["api_key"] == "private-credential"
    with pytest.raises(InvalidToken):
        Vault(path, Fernet.generate_key()).read()


def test_instance_lock_excludes_second_writer(tmp_path):
    one = InstanceLock(tmp_path / "writer.lock")
    one.acquire()
    try:
        with pytest.raises(RuntimeError):
            InstanceLock(tmp_path / "writer.lock").acquire()
    finally:
        one.release()
    two = InstanceLock(tmp_path / "writer.lock")
    two.acquire()
    two.release()


async def test_synthetic_full_pipeline(tmp_path):
    from trader.runtime import Runtime

    r = Runtime(tmp_path)
    await r.simulate_steps(300)
    state = r.snapshot()
    assert len(state["ticks"]) == 6
    assert state["events"] and state["decisions"] and state["orders"]
    assert any(o["state"] == "FILLED" for o in state["orders"])
    assert state["usage"]["day"]["calls"] == 0
    await r.close()


def test_call_limit_uses_rolling_window_and_survives_restart(tmp_path):
    from datetime import timedelta

    from test_risk import NOW

    from trader.decision import Budget, BudgetExceeded
    from trader.store import Store

    path = tmp_path / "calls.db"
    with pytest.raises(BudgetExceeded, match="daily_call_cap"):
        s = Store(path)
        try:
            Budget(s, day_calls=0).reserve(10, 0.001, NOW)
        finally:
            s.close()
    s = Store(path)
    Budget(s, day_calls=1).reserve(10, 0.001, NOW)
    s.close()
    s = Store(path)
    try:
        budget = Budget(s, day_calls=1)
        with pytest.raises(BudgetExceeded, match="daily_call_cap"):
            budget.reserve(10, 0.001, NOW + timedelta(hours=23))
        budget.reserve(10, 0.001, NOW + timedelta(hours=25))
    finally:
        s.close()


def test_ai_settings_saved_without_calling_provider(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with TestClient(create_app(tmp_path, TOKEN, start_background=False)) as c:
        assert (
            c.patch("/api/ai-settings", headers=HEAD, json={"model": "gpt-6-luna", "day_calls": 15}).status_code == 422
        )
    monkeypatch.setenv("OPENAI_API_KEY", "local-test-placeholder")
    with TestClient(create_app(tmp_path, TOKEN, start_background=False)) as c:
        response = c.patch("/api/ai-settings", headers=HEAD, json={"model": "gpt-6-luna", "day_calls": 15})
        assert response.status_code == 200
        assert response.json()["active_model"] == "gpt-6-luna"
        assert c.app.state.runtime.decision.provider.input_rate == 0.10
        assert (
            c.patch("/api/ai-settings", headers=HEAD, json={"model": "gpt-6.2-sol", "day_calls": True}).status_code
            == 422
        )
    with TestClient(create_app(tmp_path, TOKEN, start_background=False)) as c:
        state = c.get("/api/state", headers=HEAD).json()
        assert state["ai_settings"]["model"] == "gpt-6-luna"
        assert state["usage"]["day"]["cap_calls"] == 15
        assert state["usage"]["day"]["calls"] == 0
        assert (
            c.patch("/api/ai-settings", headers=HEAD, json={"model": "local", "day_calls": 0}).json()["active_model"]
            == "local"
        )


def test_option_ingest_requires_trusted_source_and_rejects_replay(tmp_path):
    import json

    from trader.domain import utcnow

    (tmp_path / "settings.json").write_text(json.dumps({"trusted_option_sources": ["local-vendor"]}))
    with TestClient(create_app(tmp_path, TOKEN, start_background=False)) as c:
        payload = {
            "observed_at": utcnow().isoformat(),
            "source": "other",
            "put_buy_open": 160,
            "call_buy_open": 30,
            "ratio_percentile": 0.92,
        }
        url = "/api/option-flow/AAPL"
        assert c.post(url, headers=HEAD, json=payload).status_code == 422
        payload["source"] = "local-vendor"
        assert c.post(url, headers=HEAD, json=payload).status_code == 200
        assert c.post(url, headers=HEAD, json=payload).status_code == 409
        option = c.app.state.runtime.option_flow("AAPL", utcnow())
        assert option and option.bearish


def test_live_ai_draft_is_persistent_and_isolated_from_paper(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    app = create_app(tmp_path, TOKEN, start_background=False)
    with TestClient(app) as c:
        live = c.patch(
            "/api/live-ai-settings",
            headers=HEAD,
            json={
                "model": "gpt-6-luna",
                "day_calls": 15,
                "day_usd": 0.3,
                "month_usd": 4,
            },
        )
        assert live.status_code == 200 and live.json()["model"] == "gpt-6-luna"
        assert (
            c.patch(
                "/api/live-ai-settings",
                headers=HEAD,
                json={
                    "model": "local",
                    "day_calls": 1,
                    "kill_switch": False,
                },
            ).status_code
            == 422
        )
        paper = c.patch(
            "/api/ai-settings",
            headers=HEAD,
            json={
                "model": "local",
                "day_calls": 7,
                "day_usd": 0.15,
                "month_usd": 3,
            },
        )
        assert paper.status_code == 200
        assert paper.json()["day_usd"] == 0.15
    with TestClient(app) as c:
        state = c.get("/api/state", headers=HEAD).json()
        assert state["live_ai_settings"]["day_calls"] == 15
        assert state["live_ai_settings"]["month_usd"] == 4
        assert state["ai_settings"]["active_model"] == "local"
        assert state["usage"]["day"]["cap_calls"] == 7 and state["usage"]["day"]["cap_usd"] == 0.15
        assert state["usage"]["month"]["cap_usd"] == 3 and state["mode"] == "paper"


def test_paper_reports_risk_application_and_strategy_size_separately(tmp_path):
    app = create_app(tmp_path, TOKEN, start_background=False)
    with TestClient(app) as c:
        assert (
            c.patch("/api/risk", headers=HEAD, json={"max_order_krw": 700001, "max_spread_bps": 30}).status_code == 200
        )
        state = c.get("/api/state", headers=HEAD).json()
        assert float(state["risk"]["max_order_krw"]) == 700001
        limits = state["paper_limits"]
        assert limits["strategy_buy_cap_krw"] == 500000
        assert c.app.state.runtime.execution.risk.policy.max_order_krw == 700001
        assert c.patch("/api/risk", headers=HEAD, json={"max_order_krw": 6999}).status_code == 200
    with TestClient(app) as c:
        state = c.get("/api/state", headers=HEAD).json()
        assert state["paper_limits"]["strategy_buy_cap_krw"] == 6999
        assert state["paper_limits"]["applied_at"] > limits["applied_at"]


@pytest.mark.parametrize(("version", "expected_krw"), [("short-swing-v4", 72000), ("donchian-swing-v1", 80000)])
def test_saved_strategy_buy_fraction_changes_actual_paper_size(tmp_path, monkeypatch, version, expected_krw):
    import json
    from datetime import timedelta
    from decimal import Decimal

    from test_risk import tick

    from trader.domain import Event, utcnow

    (tmp_path / "settings.json").write_text(json.dumps({"profile": "krw-us-1m"}))
    app = create_app(tmp_path, TOKEN, start_background=False)
    with TestClient(app) as c:
        assert c.patch("/api/paper-strategy", headers=HEAD, json={"version": version}).status_code == 200
        body = {"strategy_buy_fraction": ".08", "max_order_krw": 299000}
        assert c.patch("/api/risk", headers=HEAD, json=body).status_code == 200
        assert c.patch("/api/risk", headers=HEAD, json={"strategy_buy_fraction": 1.01}).status_code == 422
        rt = c.app.state.runtime
        now = utcnow()
        quote = tick().model_copy(update={"ts": now})
        rt.ticks[quote.symbol] = quote
        monkeypatch.setattr(
            rt,
            "strategy_data",
            lambda *args: {
                "momentum": 0.004,
                "atr_fraction": 0.001,
                "slow_trend": 0.004,
                "volume_ratio": 1.5,
                "vwap_gap": 0.001,
                "book_pressure": 0.2,
                "last_return": 0.002,
                "breakout": True,
                "breakdown": False,
                "channel_breakout": True,
            },
        )
        event = Event(symbol=quote.symbol, market=quote.market, kind="strategy_bar", score=70, reason="test", ts=now)
        c.portal.call(rt.process_event, event, now + timedelta(seconds=1))
        order = rt.store.orders(1)[0]
        assert order.state == "FILLED"
        assert expected_krw - Decimal(".01") <= order.quantity * order.price * order.fx_rate <= expected_krw
        assert order.price == quote.ask
        assert order.trade_plan and rt.store.portfolio().positions[quote.symbol].trade_plan == order.trade_plan
        assert rt.snapshot()["paper_limits"]["strategy_buy_cap_pct"] == 8
    with TestClient(app) as c:
        state = c.get("/api/state", headers=HEAD).json()
        assert state["paper_limits"]["strategy_buy_cap_pct"] == 8
        assert state["strategy"]["version"] == version and state["strategy"]["uses_trade_plan"]
        plan = state["portfolio"]["positions"][0]["trade_plan"]
        assert plan["version"] == version and float(plan["target_return"]) > 0


def test_paper_strategy_selection_changes_next_signal_and_preserves_existing_positions(tmp_path, monkeypatch):
    import json
    from datetime import timedelta

    from test_risk import tick

    from trader.domain import Event, utcnow

    (tmp_path / "settings.json").write_text(json.dumps({"profile": "krw-us-1m"}))
    app = create_app(tmp_path, TOKEN, start_background=False)
    with TestClient(app) as c:
        state = c.get("/api/state", headers=HEAD).json()
        assert state["strategy"]["version"] == "short-swing-v4"
        assert {x["runtime_id"] for x in state["strategies"] if x["selectable"]} == {
            "short-swing-v4",
            "cost-aware-swing-v5",
            "net-trade-filter-v1",
            "donchian-swing-v1",
            "qlib-lightgbm-v1",
            "short-swing-v3",
            "market-rules-v2",
        }
        assert c.patch("/api/paper-strategy", headers=HEAD, json={"version": "baseline-v1"}).status_code == 422
        now = utcnow()
        rt = c.app.state.runtime
        quote = tick().model_copy(update={"ts": now})
        rt.ticks[quote.symbol] = quote
        monkeypatch.setattr(
            rt,
            "strategy_data",
            lambda *args: {
                "momentum": 0.002,
                "atr_fraction": 0.002,
                "slow_trend": 0.003,
                "volume_ratio": 0.9,
                "vwap_gap": 0.001,
                "book_pressure": 0.2,
                "last_return": 0.001,
                "breakout": False,
                "breakdown": False,
            },
        )

        def evaluate():
            event = Event(
                symbol=quote.symbol, market=quote.market, kind="strategy_bar", score=70, reason="test", ts=now
            )
            c.portal.call(rt.process_event, event, now + timedelta(seconds=1))
            return rt.store.records("decision", 1)[0]

        assert c.patch("/api/paper-strategy", headers=HEAD, json={"version": "market-rules-v2"}).status_code == 200
        decision = evaluate()
        assert decision["action"] == "HOLD" and decision["reason"].startswith("market-rules-v2")
        assert c.patch("/api/paper-strategy", headers=HEAD, json={"version": "short-swing-v3"}).status_code == 200
        decision = evaluate()
        assert decision["action"] == "BUY" and decision["reason"].startswith("short-swing-v3")
        assert rt.store.portfolio().positions[quote.symbol].strategy_version == "short-swing-v3"
        assert c.patch("/api/paper-strategy", headers=HEAD, json={"version": "short-swing-v4"}).status_code == 200
        assert evaluate()["reason"].startswith("short-swing-v3")
        assert (
            c.patch("/api/paper-strategy", headers=HEAD, json={"version": "market-rules-v2"}).json()["mode"] == "paper"
        )
    with TestClient(app) as c:
        assert c.get("/api/state", headers=HEAD).json()["strategy"]["version"] == "market-rules-v2"


def test_qlib_paper_selection_requires_a_forecast_and_preserves_trade_plan(tmp_path, monkeypatch):
    from datetime import timedelta

    from test_risk import tick

    from trader.domain import Event, utcnow
    from trader.local_strategy import QLIB_VERSION

    app = create_app(tmp_path, TOKEN, start_background=False)
    with TestClient(app) as c:
        assert c.patch("/api/paper-strategy", headers=HEAD, json={"version": QLIB_VERSION}).status_code == 200
        assert c.patch("/api/risk", headers=HEAD, json={"max_order_krw": 50000}).status_code == 200
        rt = c.app.state.runtime
        now = utcnow()
        quote = tick(source="upbit-live").model_copy(update={"ts": now})
        rt.ticks[quote.symbol] = quote
        monkeypatch.setattr(rt, "strategy_data", lambda *_: {
            "momentum": .003, "atr_fraction": .001, "slow_trend": .004,
            "volume_ratio": 1.5, "vwap_gap": .001, "book_pressure": .2, "last_return": .001,
        })

        def evaluate():
            event = Event(symbol=quote.symbol, market=quote.market, kind="strategy_bar", score=70, reason="test", ts=now)
            c.portal.call(rt.process_event, event, now + timedelta(seconds=1))
            return rt.store.records("decision", 1)[0]

        assert evaluate()["action"] == "HOLD"
        assert not rt.store.orders(1)
        monkeypatch.setattr(rt.qlib_model, "score", lambda *_: .0019)
        assert evaluate()["action"] == "HOLD"
        monkeypatch.setattr(rt.qlib_model, "score", lambda *_: .005)
        assert evaluate()["action"] == "BUY"
        assert rt.store.portfolio().positions[quote.symbol].trade_plan.version == QLIB_VERSION


def test_entry_pause_is_distinct_from_reconciled_halt(client):
    rt = client.app.state.runtime
    assert client.patch("/api/paper-entries", headers=HEAD, json={"entries_paused": True}).status_code == 200
    p = rt.store.portfolio()
    assert p.entries_paused and not p.kill_switch
    p.reconciled, p.halt_reason = False, "unresolved_order"
    rt.store.save_portfolio(p)
    assert client.post("/api/control", headers=HEAD, json={"kill_switch": False}).status_code == 409
    client.portal.call(rt.execution.reconcile)
    state = client.get("/api/state", headers=HEAD).json()
    assert state["controls"]["resume_allowed"] and state["controls"]["halt_reason"] == "unresolved_order"
    assert client.post("/api/control", headers=HEAD, json={"kill_switch": False}).status_code == 200
    assert rt.store.portfolio().entries_paused
