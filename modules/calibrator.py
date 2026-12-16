import json
from datetime import datetime
from typing import Any, Optional
import numpy as np
from modules.logger import Logger


class Calibrator:
    def __init__(self, storage: Any, symbol: Optional[str] = None):
        self.storage = storage
        self.symbol = symbol
        self.log = Logger.get_logger("calibrator")
        self._coeff: Optional[float] = None
        self._intercept: Optional[float] = None
        self._decile_map: dict = {}
        self._brier: Optional[float] = None
        self._n_trades: int = 0
        self._version: Optional[str] = None

    def train(self, min_samples: int = 30) -> dict:
        data = self._load_training_data()
        if len(data) < min_samples:
            self.log.warning(f"Solo {len(data)} trades para calibración "
                             f"(mínimo {min_samples}). Usando raw score.")
            return {"status": "skipped", "reason": "insufficient_data", "n": len(data)}

        prob_scores = np.array([r["prob_score"] for r in data], dtype=float)
        results = np.array([1 if r["result"] == "WIN" else 0 for r in data], dtype=float)

        self._n_trades = len(data)
        prob_scores_norm = np.clip(prob_scores / 100.0, 0.001, 0.999)

        self._fit_logistic(prob_scores_norm, results)
        self._build_decile_map(prob_scores, results)
        self._brier = self._calc_brier(prob_scores_norm, results)

        metrics = self._save_registry()
        decile_report = self._format_decile_report()

        self.log.info(f"Calibración completada: {self._n_trades} trades, "
                      f"Brier={self._brier:.4f}, coeff={self._coeff:.2f}, "
                      f"intercept={self._intercept:.2f}")
        self.log.info(f"Deciles:\n{decile_report}")

        return {
            "status": "trained",
            "n": self._n_trades,
            "brier": self._brier,
            "coeff": self._coeff,
            "intercept": self._intercept,
            "version": self._version,
        }

    def transform(self, raw_prob: float) -> float:
        if self._coeff is None or self._intercept is None:
            return raw_prob
        x = np.clip(raw_prob / 100.0, 0.001, 0.999)
        logit = self._coeff * x + self._intercept
        calibrated = 1.0 / (1.0 + np.exp(-logit))
        return round(float(np.clip(calibrated * 100, 0, 100)), 1)

    def get_decile_winrate(self, raw_prob: float) -> Optional[float]:
        if not self._decile_map:
            return None
        decile = int(raw_prob) // 10 * 10
        closest = min(self._decile_map.keys(), key=lambda d: abs(d - decile))
        return self._decile_map[closest]

    def load_active(self) -> bool:
        with self.storage._lock, self.storage._connect() as conn:
            row = conn.execute(
                "SELECT version, params_json, metrics_json FROM model_registry "
                "WHERE model_type='calibration_logistic' AND is_active=1 "
                "ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
        if row is None:
            return False
        try:
            params = json.loads(row["params_json"])
            metrics = json.loads(row["metrics_json"])
            self._coeff = params["coeff"]
            self._intercept = params["intercept"]
            self._decile_map = metrics.get("decile_map", {})
            self._brier = metrics.get("brier")
            self._n_trades = metrics.get("n_trades", 0)
            self._version = row["version"]
            self.log.info(f"Loaded calibration model '{self._version}' "
                          f"({self._n_trades} trades, Brier={self._brier})")
            return True
        except Exception as e:
            self.log.warning(f"Failed to load calibration model: {e}")
            return False

    @property
    def is_trained(self) -> bool:
        return self._coeff is not None

    @property
    def brier_score(self) -> Optional[float]:
        return self._brier

    @property
    def model_version(self) -> Optional[str]:
        return self._version

    def _load_training_data(self) -> list:
        with self.storage._lock, self.storage._connect() as conn:
            if self.symbol:
                rows = conn.execute(
                    "SELECT prob_score, result FROM feature_store "
                    "WHERE result IN ('WIN','LOSS') AND prob_score IS NOT NULL "
                    "AND symbol=? ORDER BY detected_at",
                    (self.symbol,)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT prob_score, result FROM feature_store "
                    "WHERE result IN ('WIN','LOSS') AND prob_score IS NOT NULL "
                    "ORDER BY detected_at"
                ).fetchall()
        return [dict(r) for r in rows]

    def _fit_logistic(self, X: np.ndarray, y: np.ndarray):
        from scipy.special import expit
        from scipy.optimize import minimize

        def neg_log_likelihood(params):
            w, b = params
            p = expit(w * X + b)
            p = np.clip(p, 1e-15, 1 - 1e-15)
            return -np.sum(y * np.log(p) + (1 - y) * np.log(1 - p))

        result = minimize(neg_log_likelihood, [1.0, 0.0], method="Nelder-Mead")
        self._coeff = result.x[0]
        self._intercept = result.x[1]

    def _build_decile_map(self, scores: np.ndarray, results: np.ndarray):
        self._decile_map = {}
        for decile_start in range(0, 100, 10):
            decile_end = decile_start + 10
            mask = (scores >= decile_start) & (scores < decile_end)
            if np.any(mask):
                winrate = float(np.mean(results[mask])) * 100
                self._decile_map[decile_start] = round(winrate, 1)

    def _calc_brier(self, prob: np.ndarray, outcome: np.ndarray) -> float:
        return float(np.mean((prob - outcome) ** 2))

    def _save_registry(self) -> str:
        metrics = {
            "brier": self._brier,
            "n_trades": self._n_trades,
            "coeff": self._coeff,
            "intercept": self._intercept,
            "decile_map": self._decile_map,
        }
        version = f"cal_v1_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}"
        self._version = version
        with self.storage._lock, self.storage._connect() as conn:
            conn.execute(
                """INSERT INTO model_registry
                   (version, created_at, model_type, symbol, params_json,
                    metrics_json, is_active, test_winrate, test_profit_factor)
                   VALUES (?,?,?,?,?,?,1,NULL,NULL)""",
                (version, datetime.utcnow().isoformat(), "calibration_logistic",
                 self.symbol, json.dumps({"coeff": self._coeff, "intercept": self._intercept}),
                 json.dumps(metrics)),
            )
        return version

    def _format_decile_report(self) -> str:
        lines = []
        for d in range(0, 100, 10):
            wr = self._decile_map.get(d)
            if wr is not None:
                cal = self.transform(d + 5)
                lines.append(f"  {d:>2}-{d+9:<2}% raw -> winrate {wr:>5.1f}% (calibrado {cal:>5.1f}%)")
        return "\n".join(lines)
