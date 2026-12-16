"""
Spike Distribution Analyzer.
Models statistical properties of synthetic indices for data-driven trading.
Provides: volatility regime, spike density, mean reversion bias, ATR-based SL/TP.
"""
import numpy as np
from typing import Any, Optional


def _get_price(obj: Any, attr: str) -> float:
    """Get price attribute from SimpleNamespace, numpy void/record, sqlite3.Row, or dict."""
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


class SpikeAnalyzer:
    """Analyzes historical M1 data for statistical market properties."""

    def __init__(self, atr_period: int = 14, window: int = 100):
        self.atr_period = atr_period
        self.window = window

    def compute_atr(self, rates_list: list, index: int) -> float:
        """Compute ATR from a slice of rates_list ending at index."""
        if index < self.atr_period + 1:
            return 0.0
        seg = rates_list[index - self.atr_period:index]
        if len(seg) < 2:
            return 0.0
        try:
            highs = np.array([_get_price(r, "high") for r in seg])
            lows = np.array([_get_price(r, "low") for r in seg])
            closes = np.array([_get_price(seg[i], "close") if i > 0 else _get_price(seg[0], "open")
                               for i in range(len(seg))])
            prev = np.roll(closes, 1)
            tr = np.maximum(highs - lows, np.abs(highs - prev), np.abs(lows - prev))
            return float(np.mean(tr[1:]))
        except Exception:
            return 0.0

    def compute_sl_tp(
        self, atr: float, direction: str,
        sl_multiple: float = 0.8, tp_rr: float = 1.5,
    ) -> dict:
        """
        Compute SL/TP distances using ATR-based multiples.
        SL = atr * sl_multiple
        TP = SL * tp_rr
        These can be tuned per symbol based on backtest results.
        """
        sl_dist = max(atr * sl_multiple, atr * 0.1)
        tp_dist = sl_dist * tp_rr
        return {"sl_dist": sl_dist, "tp_dist": tp_dist, "rr": tp_rr}

    def compute_mfe_percentiles(
        self, rates_list: list, index: int, atr: float,
        window: Optional[int] = None, max_bars: int = 5,
    ) -> dict:
        """
        Diagnostic: compute distribution of max excursions over N bars.
        Not used for SL/TP placement but for understanding market behavior.
        """
        if atr <= 0 or index < 2 or index >= len(rates_list):
            return self._zero_mfe()
        w = min(window or self.window, index)
        start = index - w
        up_exc = []
        dn_exc = []
        for j in range(start, index):
            entry = _get_price(rates_list[j], "close")
            j_end = min(j + max_bars + 1, len(rates_list))
            if j_end <= j + 1:
                continue
            mu = 0.0
            md = 0.0
            for k in range(j + 1, j_end):
                hi = _get_price(rates_list[k], "high")
                lo = _get_price(rates_list[k], "low")
                mu = max(mu, hi - entry)
                md = max(md, entry - lo)
            up_exc.append(mu / atr)
            dn_exc.append(md / atr)
        if not up_exc:
            return self._zero_mfe()
        up = np.array(up_exc)
        dn = np.array(dn_exc)
        return {
            "up_median": float(np.median(up)),
            "up_p75": float(np.percentile(up, 75)),
            "up_p90": float(np.percentile(up, 90)),
            "down_median": float(np.median(dn)),
            "down_p75": float(np.percentile(dn, 75)),
            "down_p90": float(np.percentile(dn, 90)),
            "n_samples": len(up),
        }

    def compute_volatility_regime(
        self, rates_list: list, index: int,
    ) -> dict:
        """
        Classify current volatility regime from recent ATR history.
        Returns LOW/MED/HIGH and percentile rank.
        """
        if index < self.atr_period * 3:
            return {"regime": "MED", "atr_percentile": 50.0}
        recent_atrs = []
        for i in range(max(self.atr_period, index - self.window), index):
            a = self.compute_atr(rates_list, i)
            if a > 0:
                recent_atrs.append(a)
        if len(recent_atrs) < 10:
            return {"regime": "MED", "atr_percentile": 50.0}
        current_atr = self.compute_atr(rates_list, index)
        pct = float(np.sum(np.array(recent_atrs) < current_atr) / len(recent_atrs) * 100)
        if pct >= 80:
            regime = "HIGH"
        elif pct >= 60:
            regime = "MED_HIGH"
        elif pct >= 40:
            regime = "MED"
        elif pct >= 20:
            regime = "MED_LOW"
        else:
            regime = "LOW"
        return {"regime": regime, "atr_percentile": round(pct, 1),
                "current_atr": current_atr, "n_samples": len(recent_atrs)}

    def compute_spike_density(
        self, rates_list: list, index: int, atr: float,
        window: int = 200, body_threshold: float = 0.4,
    ) -> float:
        """Fraction of recent candles that are 'spikes' (body/atr > threshold)."""
        if atr <= 0 or index < window:
            return 0.0
        start = index - window
        spikes = 0
        for i in range(start, index):
            r = rates_list[i]
            body = abs(_get_price(r, "close") - _get_price(r, "open"))
            if body / atr > body_threshold:
                spikes += 1
        return spikes / window

    def compute_mean_reversion_bias(
        self, rates_list: list, index: int, atr: float,
        lookback: int = 100, spike_threshold: float = 0.4,
    ) -> dict:
        """
        After spike candles, does price tend to revert or continue?
        Returns probability of reversal and average distances.
        """
        if atr <= 0 or index < lookback + 10:
            return {"reversal_prob": 0.5, "avg_reversal_atr": 0.0,
                    "avg_continuation_atr": 0.0, "n_spikes": 0}
        start = index - min(lookback, index - 10)
        reversals = 0
        continuations = 0
        rev_dist = []
        con_dist = []
        for i in range(start, index - 5):
            r = rates_list[i]
            body = abs(_get_price(r, "close") - _get_price(r, "open"))
            if body / atr <= spike_threshold:
                continue
            direction = "UP" if _get_price(r, "close") > _get_price(r, "open") else "DOWN"
            close_price = _get_price(r, "close")
            same = 0.0
            opp = 0.0
            for j in range(i + 1, min(i + 6, index)):
                rj = rates_list[j]
                if direction == "UP":
                    same = max(same, _get_price(rj, "high") - close_price)
                    opp = max(opp, close_price - _get_price(rj, "low"))
                else:
                    same = max(same, close_price - _get_price(rj, "low"))
                    opp = max(opp, _get_price(rj, "high") - close_price)
            if opp > same:
                reversals += 1
                rev_dist.append(opp / atr)
            else:
                continuations += 1
                con_dist.append(same / atr)
        total = reversals + continuations
        if total == 0:
            return {"reversal_prob": 0.5, "avg_reversal_atr": 0.0,
                    "avg_continuation_atr": 0.0, "n_spikes": 0}
        return {
            "reversal_prob": reversals / total,
            "avg_reversal_atr": float(np.mean(rev_dist)) if rev_dist else 0.0,
            "avg_continuation_atr": float(np.mean(con_dist)) if con_dist else 0.0,
            "n_spikes": total,
        }

    def _zero_mfe(self) -> dict:
        return {k: 0.0 for k in
                ["up_median", "up_p75", "up_p90",
                 "down_median", "down_p75", "down_p90", "n_samples"]}
