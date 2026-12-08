"""Inference for a model fitted to net outcomes of the paper swing policy."""

import json
from datetime import datetime
from math import isfinite

FEATURES = (
    "slow_trend",
    "trend_30",
    "trend_60",
    "momentum",
    "volume_ratio",
    "atr_fraction",
    "vwap_gap",
    "book_pressure",
)
MODEL_FILE = "net-trade-filter.json"


def net_inputs(data, plan):
    if not data or not plan or any(data.get(name) is None for name in FEATURES):
        return None
    values = [float(data[name]) for name in FEATURES] + [float(plan.estimated_cost)]
    return values if all(isfinite(value) for value in values) else None


class NetTradeFilter:
    def __init__(self, data_dir):
        self.booster = None
        self.status = "순손익 학습·검증 대기"
        path = data_dir / MODEL_FILE
        if not path.is_file():
            return
        try:
            from lightgbm import Booster
            from lightgbm.basic import LightGBMError
        except (ImportError, OSError):
            self.status = "로컬 LightGBM 설치 필요"
            return
        try:
            model = json.loads(path.read_text(encoding="utf-8"))
            if model["format"] != 1 or model["features"] != [*FEATURES, "estimated_cost"]:
                raise ValueError("Incompatible feature schema")
            through = datetime.fromisoformat(model["through"])
            if through.tzinfo is None or not model["symbols"]:
                raise ValueError("Invalid model scope")
            booster = Booster(model_str=model["booster"])
            if booster.num_feature() != len(FEATURES) + 1:
                raise ValueError("Incompatible feature count")
        except (OSError, ValueError, TypeError, KeyError, LightGBMError):
            self.status = "순손익 모델 파일 확인 필요"
            return
        self.booster = booster
        self.symbols = frozenset(model["symbols"])
        self.through = through
        self.status = f"준비 · {len(self.symbols)}종목"

    def predict(self, symbol, observation_at, values):
        if self.booster is None or not values or symbol not in self.symbols or observation_at <= self.through:
            return None
        value = float(self.booster.predict([values], num_threads=1)[0])
        return value if isfinite(value) else None
