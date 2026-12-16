"""
Regime Detector.
Classifies market regime from recent M1 data:
  - SPIKE: recent large candles, elevated volatility
  - TRENDING: sustained directional movement
  - CHOP: frequent reversals, no clear direction
  - QUIET: low volatility, small candles
Provides suitability scores for regime-adaptive trading.
"""
import numpy as np
from typing import Any, Optional

from modules.indicators import calc_atr

REGIMES = ["SPIKE", "TRENDING", "CHOP", "QUIET"]

_FACTOR_MAP = {
    "SPIKE": {
        "sl_atr_factor": 1.5,
        "trend_bonus": 0.0,
        "trend_penalty": 15.0,
        "body_atr_threshold": 1.2,
        "min_remaining_room": 1.2,
    },
    "TRENDING": {
        "sl_atr_factor": 0.8,
        "trend_bonus": 15.0,
        "trend_penalty": 5.0,
        "body_atr_threshold": 0.9,
        "min_remaining_room": 0.9,
    },
    "CHOP": {
        "sl_atr_factor": 0.8,
        "trend_bonus": 0.0,
        "trend_penalty": 10.0,
        "body_atr_threshold": 0.7,
        "min_remaining_room": 0.7,
    },
    "QUIET": {
        "sl_atr_factor": 1.0,
        "trend_bonus": 5.0,
        "trend_penalty": 8.0,
        "body_atr_threshold": 1.0,
        "min_remaining_room": 1.0,
    },
}


def _get_price(obj: Any, attr: str) -> float:
    """Get price attribute from numpy void, dict, or object."""
    if isinstance(obj, np.void):
        return float(obj[attr])
    if isinstance(obj, dict):
        return float(obj.get(attr, 0.0))
    if hasattr(obj, "__getitem__"):
        try:
            return float(obj[attr])
        except (KeyError, IndexError, TypeError):
            pass
    return float(getattr(obj, attr, 0.0))


class RegimeDetector:
    """Classifies market regime and computes trading suitability."""

    def __init__(self, dc: Any = None, storage: Any = None,
                 spike_body_threshold: float = 0.8,
                 trend_min_consecutive: int = 4,
                 volatility_window: int = 100,
                 chop_lookback: int = 20):
        self.dc = dc
        self.storage = storage
        self.spike_body_threshold = spike_body_threshold
        self.trend_min_consecutive = trend_min_consecutive
        self.volatility_window = volatility_window
        self.chop_lookback = chop_lookback

    def classify(self, rates_list: list, index: int, atr: float) -> dict:
        """
        Classify the current market regime.

        Returns dict with:
          - regime: str (SPIKE|TRENDING|CHOP|QUIET)
          - suitability: float 0-1 (how favorable for pattern trading)
          - metrics: dict of detailed signals
        """
        if atr <= 0 or index < 20:
            return {"regime": "QUIET", "suitability": 0.5,
                    "metrics": self._blank_metrics()}

        metrics = self._compute_metrics(rates_list, index, atr)
        regime = self._classify(metrics)
        suitability = self._suitability(regime, metrics)
        return {"regime": regime, "suitability": suitability,
                "metrics": metrics}

    def _compute_metrics(self, rates_list: list, index: int,
                         atr: float) -> dict:
        """Compute all regime-relevant metrics from recent data."""
        start = max(0, index - self.volatility_window)
        seg = rates_list[start:index]
        if len(seg) < 10:
            return self._blank_metrics()

        closes = np.array([_get_price(r, "close") for r in seg])
        opens = np.array([_get_price(r, "open") for r in seg])
        highs = np.array([_get_price(r, "high") for r in seg])
        lows = np.array([_get_price(r, "low") for r in seg])

        bodies = np.abs(closes - opens)
        ranges = highs - lows

        recent_bodies = bodies[-min(20, len(bodies)):]
        recent_ranges = ranges[-min(20, len(ranges)):]

        spike_count = int(np.sum(recent_bodies / atr > self.spike_body_threshold))
        spike_density = spike_count / len(recent_bodies) if len(recent_bodies) > 0 else 0.0

        avg_body_atr = float(np.mean(bodies[-20:]) / atr) if len(bodies) >= 20 else 0.0
        avg_range_atr = float(np.mean(ranges[-20:]) / atr) if len(ranges) >= 20 else 0.0

        directions = np.sign(closes - opens)
        recent_dirs = directions[-min(self.chop_lookback, len(directions)):]
        direction_changes = int(np.sum(np.abs(np.diff(recent_dirs)) > 0)) if len(recent_dirs) > 1 else 0
        chop_freq = direction_changes / (len(recent_dirs) - 1) if len(recent_dirs) > 1 else 0.5

        last_n = min(10, len(directions))
        cons = 0
        for i in range(len(directions) - last_n, len(directions)):
            if directions[i] == 0:
                continue
            if i == len(directions) - last_n:
                cons = 1
                prev_same = directions[i]
            elif directions[i] == prev_same:
                cons += 1
            else:
                break
            prev_same = directions[i]

        trend_run = cons if cons >= self.trend_min_consecutive else 0
        trend_dir = "UP" if trend_run > 0 and prev_same > 0 else \
                    "DOWN" if trend_run > 0 else "NONE"

        price_change_20 = (closes[-1] - closes[-min(21, len(closes))]) / max(closes[-min(21, len(closes))], 1)
        price_velocity = float(price_change_20 * 100)

        vol_pct = 50.0
        if len(bodies) >= 20:
            vol_pct = float(np.sum(bodies / atr > np.median(bodies / atr)) / len(bodies) * 100)

        return {
            "spike_count": spike_count,
            "spike_density": round(spike_density, 3),
            "avg_body_atr": round(avg_body_atr, 2),
            "avg_range_atr": round(avg_range_atr, 2),
            "chop_freq": round(chop_freq, 2),
            "direction_changes": direction_changes,
            "trend_run": trend_run,
            "trend_dir": trend_dir,
            "price_velocity": round(price_velocity, 2),
            "vol_percentile": round(vol_pct, 1),
        }

    def _classify(self, m: dict) -> str:
        """Classify regime from metrics."""
        if m["spike_density"] >= 0.15 or m["avg_body_atr"] >= 3.0:
            return "SPIKE"
        if m["trend_run"] >= self.trend_min_consecutive:
            return "TRENDING"
        if m["chop_freq"] >= 0.6 and m["avg_body_atr"] < 2.0:
            return "CHOP"
        return "QUIET"

    def _suitability(self, regime: str, m: dict) -> float:
        """
        Compute trading suitability (0-1) for pattern-based signals.
        Higher = more favorable for the current candle-pattern strategy.
        """
        if regime == "SPIKE":
            return round(max(0.0, 0.4 - m["spike_density"]), 2)
        if regime == "TRENDING":
            return 0.75
        if regime == "CHOP":
            return round(max(0.1, 0.5 - m["chop_freq"] * 0.4), 2)
        if regime == "QUIET":
            return round(min(0.9, 0.5 + m["avg_range_atr"] * 0.15), 2)
        return 0.5

    def regime_adjustment(self, regime: str, direction: str,
                          trend_dir: str, suitability: float) -> dict:
        """
        Compute score adjustments and position sizing based on regime.
        Returns:
          - score_mult: multiplier on probability score
          - sl_adjust: multiplier on SL distance (1.0 = no change)
          - volume_mult: multiplier on position size
          - skip: bool (True = don't trade this signal)
        """
        if regime == "SPIKE":
            return {"score_mult": 0.5, "sl_adjust": 1.5,
                    "volume_mult": 0.5, "skip": True}

        if regime == "TRENDING":
            if trend_dir != "NONE":
                aligned = (direction == "BUY" and trend_dir == "UP") or \
                          (direction == "SELL" and trend_dir == "DOWN")
                if aligned:
                    return {"score_mult": 1.3, "sl_adjust": 0.8,
                            "volume_mult": 1.2, "skip": False}
            return {"score_mult": 0.7, "sl_adjust": 1.0,
                    "volume_mult": 0.7, "skip": False}

        if regime == "CHOP":
            return {"score_mult": 0.6, "sl_adjust": 0.8,
                    "volume_mult": 0.5, "skip": True}

        if regime == "QUIET":
            return {"score_mult": 1.2, "sl_adjust": 1.0,
                    "volume_mult": 1.0, "skip": False}

        return {"score_mult": 1.0, "sl_adjust": 1.0,
                "volume_mult": 1.0, "skip": False}

    def detect(self, symbol: str) -> dict:
        """
        Detect the current market regime for a symbol.

        Returns dict with:
          - regime: str (SPIKE|TRENDING|CHOP|QUIET)
          - volatility_percentile: float 0-1
          - trend_direction: str (UP|DOWN|NONE)
          - confidence: float 0-1 (suitability score)
        """
        candles = self.dc.get_candles(symbol, "M1") if self.dc else []
        if len(candles) < 20:
            return {"regime": "QUIET", "volatility_percentile": 0.5,
                    "trend_direction": "NONE", "confidence": 0.0}

        atr = calc_atr(candles, 14)
        result = self.classify(candles, len(candles) - 1, atr)
        metrics = result.get("metrics", {})

        trend_dir = metrics.get("trend_dir", "NONE")
        vol_pct = metrics.get("vol_percentile", 50.0) / 100.0
        vol_pct = min(1.0, max(0.0, vol_pct))

        return {
            "regime": result["regime"],
            "volatility_percentile": vol_pct,
            "trend_direction": trend_dir,
            "confidence": result["suitability"],
        }

    def get_factor(self, symbol: str, param: str, default: float = 1.0) -> float:
        """Look up a regime-dependent factor for the given symbol."""
        regime_info = self.detect(symbol)
        regime = regime_info.get("regime", "QUIET")
        return _FACTOR_MAP.get(regime, {}).get(param, default)

    def _blank_metrics(self) -> dict:
        return {k: 0.0 for k in [
            "spike_count", "spike_density", "avg_body_atr", "avg_range_atr",
            "chop_freq", "direction_changes", "trend_run", "trend_dir",
            "price_velocity", "vol_percentile",
        ]}
