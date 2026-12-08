"""Fit a local net-return filter and hold it back unless chronological validation passes."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

from trader.research.net_filter import FEATURES, MODEL_FILE


def train_net_filter(rows, data_dir):
    import lightgbm as lgb
    import numpy as np

    zone = timezone(timedelta(hours=9))
    parsed = [(datetime.fromisoformat(r["at"]), datetime.fromisoformat(r["label_end"]), r) for r in rows]
    if any(at.tzinfo is None or end.tzinfo is None or end <= at for at, end, _ in parsed):
        raise ValueError("모든 후보 표본에 유효한 진입·청산 시간이 필요합니다.")
    days = sorted({at.astimezone(zone).date() for at, _, _ in parsed})
    if len(days) < 30:
        raise ValueError("시간순 비교를 위해 청산 표본이 있는 날짜가 최소 30일 필요합니다.")
    valid_at, test_at = [
        datetime.combine(days[len(days) * ratio // 100], datetime.min.time(), zone) for ratio in (60, 80)
    ]
    parts = (
        [r for _, end, r in parsed if end < valid_at],
        [r for at, end, r in parsed if at >= valid_at and end < test_at],
        sorted((r for at, _, r in parsed if at >= test_at), key=lambda r: r["at"]),
    )
    if any(len(part) < minimum for part, minimum in zip(parts, (60, 20, 25), strict=True)):
        raise ValueError("학습 60건, 검증 20건, 표본외 25건 이상이 필요합니다.")
    trained_symbols = {row["symbol"] for row in parts[0]}
    if any(row["symbol"] not in trained_symbols for part in parts[1:] for row in part):
        raise ValueError("검증·표본외 종목마다 선행 학습 표본이 필요합니다.")
    x = [np.asarray([r["features"] for r in part], dtype=float) for part in parts]
    y = [np.asarray([r["net_return"] for r in part], dtype=float) for part in parts]
    if any(part.shape[1:] != (len(FEATURES) + 1,) or not np.isfinite(part).all() for part in x) or any(
        not np.isfinite(part).all() for part in y
    ):
        raise ValueError("학습 피처와 순수익률의 형식을 확인하세요.")
    train = lgb.Dataset(x[0], label=y[0], feature_name=[*FEATURES, "estimated_cost"])
    validation = lgb.Dataset(x[1], label=y[1], reference=train)
    model = lgb.train(
        {
            "objective": "regression",
            "verbosity": -1,
            "num_threads": 2,
            "num_leaves": 7,
            "min_data_in_leaf": 12,
            "learning_rate": 0.04,
            "deterministic": True,
            "force_col_wise": True,
            "seed": 42,
        },
        train,
        num_boost_round=120,
        valid_sets=[validation],
        callbacks=[lgb.early_stopping(15, verbose=False)],
    )
    center, scale = x[0].mean(axis=0), np.maximum(x[0].std(axis=0), 1e-9)
    scaled = (x[0] - center) / scale
    weight = np.linalg.solve(scaled.T @ scaled + np.eye(scaled.shape[1]), scaled.T @ (y[0] - y[0].mean()))
    linear = (x[2] - center) / scale @ weight + y[0].mean()
    selected = model.predict(x[2], num_threads=1) > 0.0002
    raw = y[2]
    filtered, linear_filtered = np.where(selected, raw, 0), np.where(linear > 0.0002, raw, 0)
    days_test = [datetime.fromisoformat(row["at"]).astimezone(zone).date() for row in parts[2]]
    first_day, last_day = min(days_test), max(days_test)
    calendar = [first_day + timedelta(days=i) for i in range((last_day - first_day).days + 1)]
    totals = {day: 0.0 for day in calendar}
    for day, value in zip(days_test, filtered - raw, strict=True):
        totals[day] += value
    daily = np.array(list(totals.values()))
    # Resample two-day blocks, keeping simultaneous and adjacent trades together.
    n = len(daily)
    starts = np.random.default_rng(42).integers(n, size=(1000, (n + 1) // 2))
    blocks = np.stack((starts, (starts + 1) % n), axis=-1).reshape(1000, -1)[:, :n]
    lower = float(np.quantile(daily[blocks].mean(axis=1), 0.025))
    passed = bool(
        len(set(days_test)) >= 6
        and selected.sum() >= 10
        and filtered.sum() > max(0, linear_filtered.sum())
        and lower > 0
    )
    report = {
        "passed": passed,
        "samples": [len(part) for part in parts],
        "holdout_selected": int(selected.sum()),
        "holdout_baseline_sum": float(raw.sum()),
        "holdout_linear_sum": float(linear_filtered.sum()),
        "holdout_model_sum": float(filtered.sum()),
        "daily_increment_lower_95": lower,
    }
    if passed:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=data_dir, delete=False) as stream:
            temp = Path(stream.name)
        try:
            bundle = {
                "format": 1,
                "features": [*FEATURES, "estimated_cost"],
                "symbols": sorted(trained_symbols),
                "through": max(end for _, end, _ in parsed).isoformat(),
                "booster": model.model_to_string(),
                "evidence": report,
            }
            temp.write_text(json.dumps(bundle, allow_nan=False), encoding="utf-8")
            temp.replace(data_dir / MODEL_FILE)
        finally:
            temp.unlink(missing_ok=True)
    return report
