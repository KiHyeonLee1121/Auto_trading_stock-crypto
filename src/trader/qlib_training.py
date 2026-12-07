"""Train Qlib LGBModel on local Upbit minute candles in a separate Python 3.12 environment."""

import argparse
import json
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
from tempfile import NamedTemporaryFile

from trader.local_strategy import parse_broker_bars
from trader.qlib_lightgbm import FEATURE_NAMES, INPUT_BARS, MINUTE, MODEL_FILE, feature_vector

ENTRY_DELAY = 2
HOLD_MINUTES = 5
LABEL_END = ENTRY_DELAY + HOLD_MINUTES


def samples(payload, now):
    if not isinstance(payload, dict) or not payload:
        raise ValueError("Expected an object mapping Upbit KRW symbols to one-minute candle arrays")
    rows = []
    latest_times = []
    for symbol, candles in payload.items():
        if not symbol.startswith("KRW-") or not isinstance(candles, list) or not candles:
            raise ValueError("Expected nonempty one-minute candles for each KRW symbol")
        if any(bar.get("unit") != 1 or bar.get("market") != symbol for bar in candles):
            raise ValueError(f"Expected one-minute candles for {symbol}")
        bars = parse_broker_bars(candles, "CRYPTO", now)
        if not bars:
            raise ValueError(f"No completed bars for {symbol}")
        latest_times.append(bars[-1].start)
        opens = {
            datetime.fromisoformat(bar["candle_date_time_utc"]).replace(tzinfo=timezone.utc): float(bar["opening_price"])
            for bar in candles
        }
        if not all(isfinite(price) and price > 0 for price in opens.values()):
            raise ValueError(f"Invalid opening prices for {symbol}")
        for i in range(INPUT_BARS - 1, len(bars) - LABEL_END):
            at, entry, end = (bars[i + offset].start for offset in (0, ENTRY_DELAY, LABEL_END))
            if end - at != LABEL_END * MINUTE or entry - at != ENTRY_DELAY * MINUTE:
                continue
            values = feature_vector(bars[i + 1 - INPUT_BARS : i + 1])
            if values is not None:
                rows.append((at, end, symbol, *values, opens[end] / opens[entry] - 1))
    return rows, max(latest_times)


def train(payload, output):
    import numpy as np
    import pandas as pd
    import qlib
    from mlflow import MlflowClient
    from qlib.contrib.model.gbdt import LGBModel
    from qlib.data.dataset import DatasetH
    from qlib.data.dataset.handler import DataHandlerLP
    from qlib.workflow import R

    rows, data_through = samples(payload, datetime.now(timezone.utc))
    timestamps = sorted({row[0] for row in rows})
    if len(timestamps) < 1000:
        raise ValueError("At least 1,000 usable minute timestamps are required")
    valid_at, test_at = (timestamps[len(timestamps) * percent // 100] for percent in (65, 80))
    parts = {
        "train": [row for row in rows if row[1] < valid_at],
        "valid": [row for row in rows if row[0] >= valid_at and row[1] < test_at],
        "test": [row for row in rows if row[0] >= test_at],
    }
    frames, segments = {}, {}
    for name, part in parts.items():
        df = pd.DataFrame(part, columns=["datetime", "label_end", "instrument", *FEATURE_NAMES, "target"])
        if any((df["instrument"] == symbol).sum() < 100 for symbol in payload):
            raise ValueError(f"Each symbol must have at least 100 samples in {name}")
        df["datetime"] = df["datetime"].dt.tz_convert(None)
        df = df.drop(columns="label_end").set_index(["datetime", "instrument"]).sort_index()
        frames[name] = df
        times = df.index.get_level_values("datetime")
        segments[name] = (times.min(), times.max())
    joined = pd.concat(frames.values()).sort_index()
    grouped = pd.concat({"feature": joined[list(FEATURE_NAMES)], "label": joined[["target"]]}, axis=1)

    tracking = output.resolve() / "qlib-training"
    tracking.mkdir(parents=True, exist_ok=True)
    tracking_uri = "sqlite:///" + (tracking / "runs.db").as_posix()
    experiment = "pulsar-local"
    client = MlflowClient(tracking_uri=tracking_uri)
    if client.get_experiment_by_name(experiment) is None:
        client.create_experiment(experiment, artifact_location=(tracking / "artifacts").as_uri())
    qlib.init(provider_uri=str(tracking), expression_cache=None, dataset_cache=None)
    dataset = DatasetH(handler=DataHandlerLP.from_df(grouped), segments=segments)
    model = LGBModel(
        num_boost_round=220, early_stopping_rounds=25, learning_rate=.035, num_leaves=15,
        min_data_in_leaf=100, lambda_l2=1, num_threads=2, deterministic=True, force_col_wise=True, seed=42,
    )
    with R.start(experiment_name=experiment, uri=tracking_uri):
        model.fit(dataset, verbose_eval=0)
        predictions = model.predict(dataset).reindex(frames["test"].index).to_numpy()
    labels = frames["test"]["target"].to_numpy()
    if not np.isfinite(predictions).all():
        raise ValueError("Non-finite holdout predictions")
    bundle = {
        "format": 1,
        "features": FEATURE_NAMES,
        "symbols": sorted(payload),
        "data_through": data_through.isoformat(),
        "lightgbm": model.model.model_to_string(),
        "evaluation": {
            "observations": {name: len(frame) for name, frame in frames.items()},
            "holdout_mae": float(np.abs(predictions - labels).mean()),
            "holdout_zero_mae": float(np.abs(labels).mean()),
            "boosting_rounds": model.model.current_iteration(),
        },
    }
    with NamedTemporaryFile(mode="w", dir=output, encoding="utf-8", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(bundle, stream, allow_nan=False)
            stream.close()
            temporary.replace(output / MODEL_FILE)
        finally:
            stream.close()
            temporary.unlink(missing_ok=True)
    return {key: value for key, value in bundle.items() if key != "lightgbm"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--upbit-json", type=Path, required=True, help="Object mapping KRW symbols to Upbit candle arrays")
    args = parser.parse_args()
    payload = json.loads(args.upbit_json.read_text(encoding="utf-8-sig"))
    print(json.dumps(train(payload, args.data_dir), indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
