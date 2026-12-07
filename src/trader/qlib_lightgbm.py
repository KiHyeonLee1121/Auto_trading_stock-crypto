"""Point-in-time inputs and local inference for the Qlib-trained paper model."""

import json
import logging
from datetime import datetime, timedelta
from math import isfinite, log1p
from statistics import mean, median, pstdev

MODEL_FILE = "qlib-lightgbm.json"
INPUT_BARS = 16
MINUTE = timedelta(minutes=1)
FEATURE_NAMES = (
    "return_1", "return_4", "return_8", "return_15", "mean_4", "mean_8", "mean_16",
    "high_16", "low_16", "volatility_15", "volume_ratio", "range_1", "close_location",
)


def feature_vector(bars):
    window = bars[-INPUT_BARS:]
    if len(window) < INPUT_BARS or any(b.start - a.start != MINUTE for a, b in zip(window, window[1:], strict=False)):
        return None
    current = window[-1]
    volume = median(bar.volume for bar in window[:-1])
    if volume <= 0:
        return None
    close = current.close
    returns = [b.close / a.close - 1 for a, b in zip(window, window[1:], strict=False)]
    return (
        returns[-1], close / window[-5].close - 1, close / window[-9].close - 1,
        close / window[0].close - 1, *(mean(bar.close for bar in window[-n:]) / close - 1 for n in (4, 8, 16)),
        max(bar.high for bar in window) / close - 1, min(bar.low for bar in window) / close - 1,
        pstdev(returns), log1p(current.volume / volume), (current.high - current.low) / close,
        (close - current.low) / (current.high - current.low) if current.high > current.low else .5,
    )


class LocalLightGBM:
    def __init__(self, data_dir):
        self.booster = None
        self.symbols = frozenset()
        self.through = None
        self.status = "로컬 학습 파일 필요"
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
            bundle = json.loads(path.read_text(encoding="utf-8"))
            through = datetime.fromisoformat(bundle["data_through"])
            symbols = frozenset(bundle["symbols"])
            if (
                bundle["format"] != 1 or tuple(bundle["features"]) != FEATURE_NAMES or through.utcoffset() is None
                or not symbols or not all(isinstance(s, str) and s.startswith("KRW-") for s in symbols)
            ):
                raise ValueError("Incompatible model schema")
            booster = Booster(model_str=bundle["lightgbm"])
            if booster.num_feature() != len(FEATURE_NAMES):
                raise ValueError("Incompatible model feature count")
        except (KeyError, TypeError, ValueError, OSError, LightGBMError) as exc:
            logging.getLogger(__name__).warning("Could not load local Qlib model: %s", type(exc).__name__)
            self.status = "로컬 학습 파일 확인 필요"
            return
        self.booster, self.symbols, self.through = booster, symbols, through
        self.status = "준비 · " + ", ".join(sorted(symbols))

    def score(self, symbol, bars):
        if self.booster is None or symbol not in self.symbols or not bars or bars[-1].start <= self.through:
            return None
        values = feature_vector(bars)
        if values is None:
            return None
        score = float(self.booster.predict([list(values)], num_threads=1)[0])
        return score if isfinite(score) else None
