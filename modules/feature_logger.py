from datetime import datetime
from typing import Any, Optional
import json
import numpy as np
from modules.logger import Logger


class FeatureLogger:
    def __init__(self, storage: Any):
        self.storage = storage
        self.log = Logger.get_logger("feature_logger")

    def log_signal(
        self,
        symbol: str,
        direction: str,
        event: dict,
        prob_result: dict,
        trend: dict,
        signal: dict,
        dc: Any,
    ):
        now = datetime.utcnow().isoformat()
        tick_stats = dc.get_tick_stats(symbol, 30)
        candles_m1 = dc.get_candles(symbol, "M1")
        features = self._compute_features(
            symbol, direction, event, prob_result, trend, signal, tick_stats, candles_m1
        )
        features["detected_at"] = now
        features["signal_id"] = signal.get("id")
        features["result"] = None
        features["pnl"] = None
        features["mfe_atr"] = None
        features["bars_to_exit"] = None
        features["exit_reason"] = None
        self._insert(features)

    def update_trade_result(
        self,
        signal_id: int,
        trade_id: int,
        result: str,
        pnl: float,
        mfe_atr: Optional[float] = None,
        bars_to_exit: Optional[int] = None,
        exit_reason: Optional[str] = None,
    ):
        with self.storage._lock, self.storage._connect() as conn:
            conn.execute(
                """UPDATE feature_store
                   SET trade_id=?, result=?, pnl=?, mfe_atr=?,
                       bars_to_exit=?, exit_reason=?
                   WHERE signal_id=?""",
                (trade_id, result, pnl, mfe_atr, bars_to_exit, exit_reason, signal_id),
            )

    def _compute_features(
        self,
        symbol: str,
        direction: str,
        event: dict,
        prob_result: dict,
        trend: dict,
        signal: dict,
        tick_stats: dict,
        candles_m1: list,
    ) -> dict:
        scores = prob_result.get("scores", {})
        pre = self._pre_candle_context(candles_m1, event.get("atr", 0.001))
        spike_data = self._bars_since_spike(candles_m1, event.get("atr", 0.001))
        candle_hour = datetime.now().hour
        candle_dow = datetime.now().weekday()
        canonical = signal.get("canonical_features") or {}
        features = {
            "symbol": symbol,
            "direction": direction,
            "body_atr_ratio": event.get("body_atr_ratio"),
            "body_ratio": event.get("body_ratio"),
            "range_atr_ratio": event.get("range_atr_ratio"),
            "remaining_room_atr": event.get("remaining_room_atr"),
            "upper_shadow_atr": event.get("upper_shadow_atr"),
            "lower_shadow_atr": event.get("lower_shadow_atr"),
            "close_position": event.get("close_position"),
            "atr_m1": signal.get("atr_m1"),
            "atr_m5": signal.get("atr_m5"),
            "volatility_norm": tick_stats.get("volatility", 0),
            "trend_strength": trend.get("strength", 0),
            "trend_aligned": int(
                (direction == "BUY" and trend.get("trend") == "BULLISH")
                or (direction == "SELL" and trend.get("trend") == "BEARISH")
            ),
            "event_frequency": scores.get("frequency", 0),
            "time_since_last_sec": scores.get("time_since", 0),
            "tick_acceleration": tick_stats.get("acceleration", 0),
            "hour": candle_hour,
            "dow": candle_dow,
            "pre_avg_body_atr": pre["avg_body_atr"],
            "pre_avg_range_atr": pre["avg_range_atr"],
            "pre_green_pct": pre["green_pct"],
            "pre_consec_green": pre["consec_green"],
            "pre_close_slope": pre["close_slope"],
            "bars_since_spike": spike_data["bars_since"],
            "body_atr_score": scores.get("distance", 0) * 0.5 + scores.get("momentum", 0) * 0.5,
            "room_score": scores.get("room", 0),
            "prob_score": prob_result.get("probability", 0),
            "rr_ratio": signal.get("rr_ratio"),
        }
        if canonical:
            # La ruta ML causal registra exactamente las features que vio el
            # modelo. Las columnas de ticks sin dato quedan NULL, no en cero.
            for key in (
                "body_atr_ratio", "body_ratio", "range_atr_ratio",
                "remaining_room_atr", "upper_shadow_atr", "lower_shadow_atr",
                "close_position", "atr_m1", "atr_m5", "trend_strength",
                "trend_aligned", "hour", "dow", "pre_avg_body_atr",
                "pre_avg_range_atr", "pre_green_pct", "pre_consec_green",
                "pre_close_slope", "bars_since_spike",
            ):
                if key in canonical:
                    features[key] = canonical[key]
            features["volatility_norm"] = None
            features["event_frequency"] = None
            features["time_since_last_sec"] = None
            features["tick_acceleration"] = None
            features["canonical_features_json"] = json.dumps(
                canonical, sort_keys=True, separators=(",", ":"))
        return features

    def _pre_candle_context(self, candles: list, atr: float) -> dict:
        if len(candles) < 6:
            return {
                "avg_body_atr": 0, "avg_range_atr": 0,
                "green_pct": 50, "consec_green": 0, "close_slope": 0,
            }
        pre = candles[-6:-1]
        n = len(pre)
        green = sum(1 for c in pre if c.close > c.open)
        bodies = [abs(c.close - c.open) / max(atr, 1e-10) for c in pre]
        ranges = [(c.high - c.low) / max(atr, 1e-10) for c in pre]
        cg = 0
        for c in reversed(pre):
            if c.close > c.open:
                cg += 1
            else:
                break
        slope = 0.0
        if n >= 3:
            closes = np.array([c.close for c in pre], dtype=float)
            x = np.arange(len(closes))
            slope = np.polyfit(x, closes, 1)[0] / max(atr, 1e-10)
        return {
            "avg_body_atr": round(float(np.mean(bodies)), 2) if bodies else 0,
            "avg_range_atr": round(float(np.mean(ranges)), 2) if ranges else 0,
            "green_pct": round(green / n * 100, 0) if n > 0 else 50,
            "consec_green": cg,
            "close_slope": round(float(slope), 3),
        }

    def _bars_since_spike(self, candles: list, atr: float) -> dict:
        if len(candles) < 3:
            return {"bars_since": 99}
        spike_body = 0.4
        last_spike = None
        for i in range(len(candles) - 2, max(0, len(candles) - 20), -1):
            c = candles[i]
            body = abs(c.close - c.open)
            if atr > 0 and (body / atr) >= spike_body:
                last_spike = i
                break
        bars_since = (len(candles) - 1 - last_spike) if last_spike is not None else 99
        return {"bars_since": bars_since}

    def _insert(self, features: dict):
        cols = ", ".join(features.keys())
        placeholders = ", ".join("?" for _ in features)
        vals = tuple(
            float(v) if isinstance(v, (np.floating,)) else v
            for v in features.values()
        )
        sql = f"INSERT INTO feature_store ({cols}) VALUES ({placeholders})"
        with self.storage._lock, self.storage._connect() as conn:
            conn.execute(sql, vals)
        self.log.debug(f"Features logged for {features.get('symbol','?')} "
                       f"signal_id={features.get('signal_id','?')}")
