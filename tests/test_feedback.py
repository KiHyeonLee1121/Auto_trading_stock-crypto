from datetime import timedelta

from test_risk import NOW

from trader.research.feedback import analyze_outcomes, propose_candidate
from trader.research.strategies import StrategyRegistry


def test_feedback_only_uses_mature_known_outcomes(tmp_path):
    d = {
        "id": "d",
        "symbol": "A",
        "timestamp": NOW.isoformat(),
        "expires_at": (NOW + timedelta(seconds=60)).isoformat(),
        "action": "BUY",
        "reference_price": 100,
        "quantity": 1,
        "fees": 1,
        "ai_cost": 0.5,
        "event_detected": True,
    }
    early = {
        "decision_id": "d",
        "symbol": "A",
        "timestamp": (NOW + timedelta(seconds=30)).isoformat(),
        "price": 200,
        "event_occurred": True,
    }
    late = {
        "decision_id": "d",
        "symbol": "A",
        "timestamp": (NOW + timedelta(seconds=120)).isoformat(),
        "price": 90,
        "event_occurred": False,
    }
    report = analyze_outcomes([d], [early, late], as_of=NOW + timedelta(seconds=150))
    assert report["evaluated"] == 1 and report["net_pnl"] == -11.5
    assert report["attribution"]["adverse_move"] == 1
    registry = StrategyRegistry(tmp_path / "s.db")
    c = propose_candidate(registry, report)
    assert c.status == "candidate"
    registry.close()


def test_future_outcome_is_pending():
    d = {
        "id": "d",
        "symbol": "A",
        "timestamp": NOW.isoformat(),
        "expires_at": (NOW + timedelta(seconds=60)).isoformat(),
        "action": "HOLD",
        "reference_price": 100,
    }
    assert analyze_outcomes([d], [], as_of=NOW)["pending_ids"] == ["d"]
