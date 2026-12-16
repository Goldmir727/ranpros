import json
from datetime import datetime
from typing import Any, Optional
import numpy as np
from modules.logger import Logger
from modules.ml_predictor import FEATURE_ORDER


FEATURE_DTYPES = {
    "body_atr_ratio": float, "body_ratio": float, "range_atr_ratio": float,
    "remaining_room_atr": float, "upper_shadow_atr": float,
    "lower_shadow_atr": float, "close_position": float,
    "atr_m1": float, "atr_m5": float, "volatility_norm": float,
    "trend_strength": float, "trend_aligned": int,
    "event_frequency": float, "time_since_last_sec": float,
    "tick_acceleration": float, "hour": int, "dow": int,
    "pre_avg_body_atr": float, "pre_avg_range_atr": float,
    "pre_green_pct": float, "pre_consec_green": int,
    "pre_close_slope": float, "bars_since_spike": int,
}


class MLTrainer:
    def __init__(self, storage: Any, symbol: Optional[str] = None):
        self.storage = storage
        self.symbol = symbol
        self.log = Logger.get_logger("ml_trainer")

    def train(self, min_samples: int = 100,
              test_size: float = 0.2,
              params: Optional[dict] = None) -> dict:
        try:
            import lightgbm as lgb
        except ImportError:
            return {"status": "error", "reason": "lightgbm not installed"}

        data = self._load_training_data()
        if len(data) < min_samples:
            self.log.warning(f"Solo {len(data)} muestras (mínimo {min_samples})")
            return {"status": "skipped", "reason": "insufficient_data",
                    "n": len(data)}

        X = np.array([[r[k] for k in FEATURE_ORDER] for r in data],
                     dtype=np.float32)
        y = np.array([r["target"] for r in data], dtype=np.float32)

        split = int(len(X) * (1 - test_size))
        X_train, X_test = X[:split], X[split:]
        y_train, y_test = y[:split], y[split:]

        default_params = {
            "objective": "binary",
            "metric": "binary_logloss",
            "boosting_type": "gbdt",
            "num_leaves": 31,
            "learning_rate": 0.05,
            "feature_fraction": 0.8,
            "bagging_fraction": 0.8,
            "bagging_freq": 5,
            "verbose": -1,
            "min_data_in_leaf": max(5, len(X_train) // 50),
        }
        if params:
            default_params.update(params)

        train_data = lgb.Dataset(X_train, label=y_train)
        test_data = lgb.Dataset(X_test, label=y_test, reference=train_data)

        model = lgb.train(
            default_params,
            train_data,
            num_boost_round=200,
            valid_sets=[test_data],
            callbacks=[lgb.early_stopping(20), lgb.log_evaluation(0)],
        )

        y_pred = model.predict(X_test)
        y_bin = (y_pred >= 0.5).astype(int)
        acc = float(np.mean(y_bin == y_test))
        tp = float(np.sum((y_bin == 1) & (y_test == 1)))
        fp = float(np.sum((y_bin == 1) & (y_test == 0)))
        tn = float(np.sum((y_bin == 0) & (y_test == 0)))
        fn = float(np.sum((y_bin == 0) & (y_test == 1)))
        precision = tp / max(tp + fp, 1)
        recall = tp / max(tp + fn, 1)
        f1 = 2 * precision * recall / max(precision + recall, 1e-10)
        avg_prob_win = float(np.mean(y_pred[y_test == 1])) if np.any(y_test == 1) else 0
        avg_prob_loss = float(np.mean(y_pred[y_test == 0])) if np.any(y_test == 0) else 0

        auc_roc = 0.0
        try:
            from sklearn.metrics import roc_auc_score
            if len(np.unique(y_test)) > 1:
                auc_roc = float(roc_auc_score(y_test, y_pred))
        except Exception:
            pass

        importance = dict(zip(
            FEATURE_ORDER,
            [float(v) for v in model.feature_importance("gain")],
        ))
        importance_sorted = dict(
            sorted(importance.items(), key=lambda x: -x[1])[:15]
        )

        model_str = model.model_to_string()
        version = f"lgb_v1_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}"
        self._save_registry(
            model_str.encode("utf-8"),
            version,
            importance,
            {"accuracy": round(acc, 4), "precision": round(precision, 4),
             "recall": round(recall, 4), "f1": round(f1, 4),
             "auc_roc": round(auc_roc, 4),
             "avg_prob_win": round(avg_prob_win, 4),
             "avg_prob_loss": round(avg_prob_loss, 4),
             "n_train": len(X_train), "n_test": len(X_test)},
        )

        self.log.info(f"Modelo {version} entrenado: acc={acc:.2%} "
                      f"f1={f1:.3f} auc={auc_roc:.3f} "
                      f"prec={precision:.2%} recall={recall:.2%}")
        self.log.info(f"Top features: {list(importance_sorted.keys())}")

        return {
            "status": "trained",
            "version": version,
            "n": len(data),
            "accuracy": round(acc, 4),
            "f1": round(f1, 4),
            "precision": round(precision, 4),
            "recall": round(recall, 4),
            "auc_roc": round(auc_roc, 4),
            "avg_prob_win": round(avg_prob_win, 4),
            "avg_prob_loss": round(avg_prob_loss, 4),
            "top_features": importance_sorted,
        }

    def _load_training_data(self) -> list:
        cols = ", ".join(f"f.{k}" for k in FEATURE_ORDER)
        where_sym = "AND f.symbol=?" if self.symbol else ""
        params = (self.symbol,) if self.symbol else ()
        sql = (
            f"SELECT {cols}, "
            f"CASE WHEN f.result='WIN' THEN 1 ELSE 0 END AS target "
            f"FROM feature_store f "
            f"WHERE f.result IN ('WIN','LOSS') {where_sym} "
            f"ORDER BY f.detected_at"
        )
        with self.storage._lock, self.storage._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        result = []
        for r in rows:
            try:
                row = {k: (float(r[k]) if r[k] is not None else 0.0)
                       for k in FEATURE_ORDER}
                row["target"] = 1 if r["target"] == 1 else 0
                result.append(row)
            except Exception:
                continue
        return result

    def _save_registry(self, model_binary: bytes, version: str,
                       importance: dict, metrics: dict):
        self._ensure_binary_column()
        with self.storage._lock, self.storage._connect() as conn:
            conn.execute(
                """UPDATE model_registry SET is_active=0
                   WHERE model_type='lightgbm' AND is_active=1"""
            )
            conn.execute(
                """INSERT INTO model_registry
                   (version, created_at, model_type, symbol,
                    model_binary, feature_importance_json,
                    metrics_json, is_active,
                    test_winrate, test_profit_factor, test_sharpe)
                   VALUES (?,?,?,?,?,?,?,1,NULL,NULL,NULL)""",
                (version, datetime.utcnow().isoformat(), "lightgbm",
                 self.symbol, model_binary, json.dumps(importance),
                 json.dumps(metrics)),
            )

    def _ensure_binary_column(self):
        with self.storage._lock, self.storage._connect() as conn:
            cols = [r["name"] for r in conn.execute("PRAGMA table_info(model_registry)").fetchall()]
            if "model_binary" not in cols:
                conn.execute("ALTER TABLE model_registry ADD COLUMN model_binary BLOB")
                self.log.info("Added model_binary column to model_registry")
