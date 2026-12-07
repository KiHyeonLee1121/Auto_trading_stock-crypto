"""Offline attribution. Suggestions are candidates, never automatic policy changes."""

import math
from datetime import datetime, timezone


def _date(value):
    result = datetime.fromisoformat(value) if isinstance(value, str) else value
    if result.tzinfo is None:
        raise ValueError("timezone required")
    return result


def _number(value):
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("finite value required")
    return result


def analyze_outcomes(decisions, outcomes, *, as_of=None):
    as_of = as_of or datetime.now(timezone.utc)
    report = {
        "evaluated": 0,
        "pending_ids": [],
        "net_pnl": 0.0,
        "total_cost": 0.0,
        "actionable": 0,
        "true_events": 0,
        "detected_events": 0,
        "missed_events": 0,
        "attribution": {"adverse_move": 0, "fees": 0, "false_alarm": 0, "missed_event": 0, "favorable_move": 0},
    }
    seen = set()
    for decision in decisions:
        identifier = decision["id"]
        if identifier in seen:
            continue
        seen.add(identifier)
        expiry = _date(decision["expires_at"])
        if expiry < _date(decision["timestamp"]):
            raise ValueError("invalid decision period")
        candidates = [
            x
            for x in outcomes
            if x.get("decision_id") == identifier
            and x.get("symbol") == decision["symbol"]
            and expiry < _date(x["timestamp"]) <= as_of
            and _date(x.get("received_at", x["timestamp"])) <= as_of
        ]
        if not candidates:
            report["pending_ids"].append(identifier)
            continue
        outcome = min(candidates, key=lambda x: _date(x["timestamp"]))
        reference = _number(decision["reference_price"])
        price = _number(outcome["price"])
        quantity = _number(decision.get("quantity", 1))
        if reference <= 0 or price <= 0 or quantity < 0:
            raise ValueError("invalid price/quantity")
        fees = _number(decision.get("fees", 0)) + _number(decision.get("ai_cost", 0))
        if fees < 0:
            raise ValueError("negative costs")
        action = decision["action"].upper()
        if action not in {"BUY", "SELL", "HOLD"}:
            raise ValueError("invalid action")
        # SELL attribution measures avoided adverse movement, not realized account PnL.
        directional = (price - reference) * quantity * (1 if action == "BUY" else -1 if action == "SELL" else 0)
        report["net_pnl"] += directional - fees
        report["total_cost"] += fees
        report["evaluated"] += 1
        if action != "HOLD":
            report["actionable"] += 1
            label = "adverse_move" if directional < 0 else "fees" if directional - fees < 0 else "favorable_move"
            report["attribution"][label] += 1
        detected = bool(decision.get("event_detected", True))
        occurred = outcome.get("event_occurred")
        if occurred is not None:
            if detected:
                report["detected_events"] += 1
            if detected and occurred:
                report["true_events"] += 1
            if detected and not occurred:
                report["attribution"]["false_alarm"] += 1
            if not detected and occurred:
                report["missed_events"] += 1
                report["attribution"]["missed_event"] += 1
    report["event_precision"] = report["true_events"] / report["detected_events"] if report["detected_events"] else None
    report["cost_per_actionable_decision"] = (
        report["total_cost"] / report["actionable"] if report["actionable"] else None
    )
    report["limitations"] = (
        "Directional mark attribution, not portfolio realized PnL. No causal inference; confidence is not calibrated probability."
    )
    return report


def propose_candidate(registry, report):
    low_precision = report.get("event_precision") is not None and report["event_precision"] < 0.5
    params = {
        "cooldown": 90 if low_precision else 60,
        "z_threshold": 4.0 if low_precision else 3.0,
        "evaluated_samples": int(report["evaluated"]),
        "requires_validation": True,
    }
    return registry.register("feedback-candidate", params)
