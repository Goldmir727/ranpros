import json
import struct
from typing import Any, Optional
import numpy as np
from modules.logger import Logger


FEATURE_ORDER = [
    "body_atr_ratio", "body_ratio", "range_atr_ratio", "remaining_room_atr",
    "upper_shadow_atr", "lower_shadow_atr", "close_position",
    "atr_m1", "atr_m5", "volatility_norm", "trend_strength",
    "trend_aligned", "event_frequency", "time_since_last_sec",
    "tick_acceleration", "hour", "dow",
    "pre_avg_body_atr", "pre_avg_range_atr", "pre_green_pct",
    "pre_consec_green", "pre_close_slope", "bars_since_spike",
]


class MLPredictor:
    def __init__(self, storage: Any):
        self.storage = storage
        self.log = Logger.get_logger("ml_predictor")
        self._model: Optional[Any] = None
        self._version: Optional[str] = None
        self._feature_importance: dict = {}

    @property
    def is_ready(self) -> bool:
        return self._model is not None

    @property
    def model_version(self) -> Optional[str]:
        return self._version

    def load_active(self) -> bool:
        with self.storage._lock, self.storage._connect() as conn:
            row = conn.execute(
                "SELECT version, model_binary, feature_importance_json "
                "FROM model_registry "
                "WHERE model_type='lightgbm' AND is_active=1 "
                "ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
        if row is None:
            return False
        try:
            blob = row["model_binary"]
            if not blob:
                return False
            booster = self._deserialize_model(blob)
            if booster is None:
                return False
            self._version = row["version"]
            fi = row["feature_importance_json"]
            if fi:
                self._feature_importance = json.loads(fi)
            self._model = booster
            self.log.info(f"ML model '{self._version}' loaded "
                          f"({len(self._feature_importance)} features)")
            return True
        except Exception as e:
            self.log.warning(f"Failed to load ML model: {e}")
            return False

    def predict(self, features: dict) -> float:
        if self._model is None:
            return 0.0
        try:
            vec = np.array([features.get(k, 0.0) for k in FEATURE_ORDER],
                           dtype=np.float32).reshape(1, -1)
            raw = self._model.predict(vec)[0]
            return round(float(np.clip(raw * 100, 0, 100)), 1)
        except Exception as e:
            self.log.warning(f"ML predict error: {e}")
            return 0.0

    def _deserialize_model(self, blob: bytes):
        try:
            import lightgbm as lgb
            return lgb.Booster(model_str=blob.decode("utf-8"))
        except Exception:
            pass
        try:
            import pickle
            return pickle.loads(blob)
        except Exception:
            return None
