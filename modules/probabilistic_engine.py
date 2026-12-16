import numpy as np
from datetime import datetime, timedelta
from modules.logger import Logger
from modules.indicators import calc_atr


class ProbabilisticEngine:
    def __init__(self, config, analyzer, data_capture, storage,
                 calibrator=None, regime_detector=None, ml_predictor=None):
        self.cfg = config
        self.analyzer = analyzer
        self.dc = data_capture
        self.storage = storage
        self.calibrator = calibrator
        self.regime_detector = regime_detector
        self.ml_predictor = ml_predictor
        self.log = Logger.get_logger("prob_engine")

        eng = config.get("engine")
        self._atr_period = eng.get("atr_period", 14)
        self._momentum_candles = eng.get("momentum_candles", 5)
        self._tick_window = eng.get("tick_window", 30)
        self._history_window_hours = eng.get("history_window_hours", 24)
        self._trend_lookback = eng.get("trend_lookback_m15", 3)
        self._trend_bonus = eng.get("trend_bonus", 10)
        self._trend_penalty = eng.get("trend_penalty", 20)
        self._thresholds = config.get("signals.confidence_thresholds", {})
        self._baseline = config.get("probability.baseline_score", 15)

        ml_cfg = config.get("ml", {})
        self._ml_enabled = ml_cfg.get("enabled", False)
        self._ml_blend_mode = ml_cfg.get("blend_mode", "blend")
        self._ml_weights = ml_cfg.get("blend_weights", {"heuristic": 0.3, "ml": 0.7})

    def _predict_ml(self, symbol: str, event: dict, scores: dict,
                    trend: dict) -> float:
        if not self.ml_predictor or not self.ml_predictor.is_ready:
            return 0.0
        features = self._build_ml_features(symbol, event, scores, trend)
        return self.ml_predictor.predict(features)

    def _build_ml_features(self, symbol: str, event: dict, scores: dict,
                           trend: dict) -> dict:
        tick_stats = self.dc.get_tick_stats(symbol, 30)
        candles_m1 = self.dc.get_candles(symbol, "M1")
        atr = event.get("atr", 0.001)
        pre = self._pre_ml_context(candles_m1, atr)
        spike_data = self._bars_since_spike_ml(candles_m1, atr)
        trend_str = trend.get("trend", "NEUTRAL")
        direction = event.get("direction", "BUY")
        return {
            "body_atr_ratio": event.get("body_atr_ratio", 0),
            "body_ratio": event.get("body_ratio", 0),
            "range_atr_ratio": event.get("range_atr_ratio", 0),
            "remaining_room_atr": event.get("remaining_room_atr", 0),
            "upper_shadow_atr": event.get("upper_shadow_atr", 0),
            "lower_shadow_atr": event.get("lower_shadow_atr", 0),
            "close_position": event.get("close_position", 0),
            "atr_m1": event.get("atr", 0),
            "atr_m5": self._get_atr_m5(symbol),
            "volatility_norm": tick_stats.get("volatility", 0),
            "trend_strength": trend.get("strength", 0),
            "trend_aligned": int(
                (direction == "BUY" and trend_str == "BULLISH") or
                (direction == "SELL" and trend_str == "BEARISH")
            ),
            "event_frequency": scores.get("frequency", 0),
            "time_since_last_sec": scores.get("time_since", 0),
            "tick_acceleration": tick_stats.get("acceleration", 0),
            "hour": datetime.now().hour,
            "dow": datetime.now().weekday(),
            "pre_avg_body_atr": pre["avg_body_atr"],
            "pre_avg_range_atr": pre["avg_range_atr"],
            "pre_green_pct": pre["green_pct"],
            "pre_consec_green": pre["consec_green"],
            "pre_close_slope": pre["close_slope"],
            "bars_since_spike": spike_data["bars_since"],
        }

    def _get_atr_m5(self, symbol: str) -> float:
        c5 = self.dc.get_candles(symbol, "M5")
        return calc_atr(c5, self._atr_period)

    def _pre_ml_context(self, candles: list, atr: float) -> dict:
        if len(candles) < 6:
            return {"avg_body_atr": 0, "avg_range_atr": 0,
                    "green_pct": 50, "consec_green": 0, "close_slope": 0}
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
            slope = np.polyfit(np.arange(len(closes)), closes, 1)[0] / max(atr, 1e-10)
        return {
            "avg_body_atr": round(float(np.mean(bodies)), 2) if bodies else 0,
            "avg_range_atr": round(float(np.mean(ranges)), 2) if ranges else 0,
            "green_pct": round(green / n * 100, 0) if n > 0 else 50,
            "consec_green": cg,
            "close_slope": round(float(slope), 3),
        }

    def _bars_since_spike_ml(self, candles: list, atr: float) -> dict:
        if len(candles) < 3:
            return {"bars_since": 99}
        last_spike = None
        for i in range(len(candles) - 2, max(0, len(candles) - 20), -1):
            c = candles[i]
            body = abs(c.close - c.open)
            if atr > 0 and (body / atr) >= 0.4:
                last_spike = i
                break
        bars_since = (len(candles) - 1 - last_spike) if last_spike is not None else 99
        return {"bars_since": bars_since}

    def calculate_probability(self, symbol: str, event: dict) -> dict:
        if not event:
            return {"probability": 0, "confidence": "LOW"}

        score_dist = self._score_distance_to_last(symbol)
        score_vol = self._score_volatility(symbol)
        score_freq = self._score_historical_frequency(symbol)
        score_mom = self._score_momentum(symbol, event)
        score_ticks = self._score_tick_behavior(symbol)
        score_trend = self._score_trend_alignment(symbol, event)
        score_room = self._score_remaining_room(event)
        score_time = self._score_time_since_last(symbol, event)

        w = self.cfg.get("probability.weights", {})
        weights = {
            "distance": w.get("distance", 0.10),
            "volatility": w.get("volatility", 0.15),
            "frequency": w.get("frequency", 0.10),
            "momentum": w.get("momentum", 0.10),
            "ticks": w.get("ticks", 0.05),
            "trend": w.get("trend", 0.15),
            "room": w.get("room", 0.20),
            "time_since": w.get("time_since", 0.15),
        }

        prob = (
            score_dist * weights["distance"]
            + score_vol * weights["volatility"]
            + score_freq * weights["frequency"]
            + score_mom * weights["momentum"]
            + score_ticks * weights["ticks"]
            + score_trend * weights["trend"]
            + score_room * weights["room"]
            + score_time * weights["time_since"]
        )

        prob = max(0, min(100, round(prob, 1)))
        confidence = self._get_confidence(prob)

        raw_prob = prob
        if self.calibrator and self.calibrator.is_trained:
            prob = self.calibrator.transform(raw_prob)
            confidence = self._get_confidence(prob)

        ml_prob = 0.0
        ml_confidence = "LOW"
        ml_active = False
        ml_ready = (self._ml_enabled and self.ml_predictor
                    and self.ml_predictor.is_ready)
        if ml_ready:
            trend = self.analyzer.check_trend(symbol)
            ml_raw = self._predict_ml(symbol, event, {
                "frequency": score_freq, "time_since": score_time}, trend)
            if ml_raw > 0:
                ml_prob = ml_raw
                ml_confidence = self._get_confidence(ml_prob)
                ml_active = True

                if self._ml_blend_mode == "replace":
                    prob = ml_prob
                elif self._ml_blend_mode == "blend":
                    wh = self._ml_weights.get("heuristic", 0.3)
                    wm = self._ml_weights.get("ml", 0.7)
                    prob = round(prob * wh + ml_prob * wm, 1)

                confidence = self._get_confidence(prob)

        return {
            "probability": prob,
            "confidence": confidence,
            "raw_probability": raw_prob,
            "ml_probability": ml_prob,
            "ml_confidence": ml_confidence,
            "ml_active": ml_active,
            "ml_blend_mode": self._ml_blend_mode if ml_active else "heuristic_only",
            "scores": {
                "distance": round(score_dist, 1),
                "volatility": round(score_vol, 1),
                "frequency": round(score_freq, 1),
                "momentum": round(score_mom, 1),
                "ticks": round(score_ticks, 1),
                "trend": round(score_trend, 1),
                "room": round(score_room, 1),
                "time_since": round(score_time, 1),
            }
        }

    def _score_time_since_last(self, symbol: str, event: dict) -> float:
        """Time-since-last-spike: probability increases with bars elapsed.
           Boom/Crash have pseudo-Poisson spike distribution."""
        events = self.analyzer.get_recent_events(symbol, 48)
        if len(events) < 2:
            return self._baseline + 10
        last_time = datetime.fromisoformat(events[-2]["detected_at"])
        now = datetime.now()
        hours_elapsed = (now - last_time).total_seconds() / 3600
        score = min(70, max(self._baseline, hours_elapsed * 12))
        return score

    def _score_remaining_room(self, event: dict) -> float:
        remaining = event.get("remaining_room_atr", 0)
        if remaining <= 0:
            return self._baseline
        raw = min(80, remaining * 25)
        return max(self._baseline, raw)

    def _score_distance_to_last(self, symbol: str) -> float:
        events = self.analyzer.get_recent_events(symbol, 48)
        if len(events) < 2:
            return self._baseline + 10
        try:
            last_time = datetime.fromisoformat(events[-2]["detected_at"])
            elapsed = (datetime.now() - last_time).total_seconds()
        except Exception:
            return self._baseline
        if elapsed < 30:
            return 50
        elif elapsed < 120:
            return 45
        elif elapsed < 600:
            return 35
        else:
            return max(self._baseline, 10)

    def _score_volatility(self, symbol: str) -> float:
        candles = self.dc.get_candles(symbol, "M1")
        if len(candles) < self._atr_period + 1:
            return self._baseline
        closes = np.array([c.close for c in candles[-self._atr_period:]])
        highs = np.array([c.high for c in candles[-self._atr_period:]])
        lows = np.array([c.low for c in candles[-self._atr_period:]])
        prev_closes = np.array([c.close for c in candles[-(self._atr_period + 1):-1]])
        tr = np.maximum(np.maximum(highs - lows, np.abs(highs - prev_closes)), np.abs(lows - prev_closes))
        atr = np.mean(tr)
        mean_price = np.mean(closes)
        norm_atr = (atr / mean_price) * 100 if mean_price > 0 else 0

        if norm_atr > 0.15:
            return 50
        elif norm_atr > 0.10:
            return 40
        elif norm_atr > 0.06:
            return 30
        else:
            return self._baseline

    def _score_historical_frequency(self, symbol: str) -> float:
        events = self.analyzer.get_recent_events(symbol, self._history_window_hours)
        if not events:
            return self._baseline
        freq = len(events) / max(self._history_window_hours, 1)
        if freq >= 2:
            return 40
        elif freq >= 1:
            return 30
        elif freq >= 0.3:
            return 20
        else:
            return self._baseline

    def _score_momentum(self, symbol: str, event: dict) -> float:
        candles = self.dc.get_candles(symbol, "M1")
        if len(candles) < self._momentum_candles:
            return self._baseline

        recent = candles[-self._momentum_candles:]
        direction = event.get("direction", "BUY")
        if direction == "BUY":
            aligned = recent[-1].close > recent[-2].close if len(recent) >= 2 else True
        else:
            aligned = recent[-1].close < recent[-2].close if len(recent) >= 2 else True

        base = self._baseline
        if aligned:
            base += 8
        return max(self._baseline, min(40, base))

    def _score_trend_alignment(self, symbol: str, event: dict) -> float:
        trend_data = self.analyzer.check_trend(symbol)
        if trend_data["trend"] == "NEUTRAL" or trend_data["strength"] < 0.01:
            return self._baseline

        direction = event.get("direction", "BUY")
        aligned = (direction == "BUY" and trend_data["trend"] == "BULLISH") or \
                  (direction == "SELL" and trend_data["trend"] == "BEARISH")

        bonus = self._trend_bonus
        penalty = self._trend_penalty
        if self.regime_detector:
            bonus = self.regime_detector.get_factor(symbol, "trend_bonus", bonus)
            penalty = self.regime_detector.get_factor(symbol, "trend_penalty", penalty)

        if aligned:
            return min(100, self._baseline + bonus + trend_data["strength"] * 3)
        else:
            return max(0, self._baseline - penalty)

    def _score_tick_behavior(self, symbol: str) -> float:
        stats = self.dc.get_tick_stats(symbol, self._tick_window)
        if stats["count"] < 2:
            return self._baseline

        accel = abs(stats.get("acceleration", 0))
        if accel > 0.001:
            return 40
        elif accel > 0.0005:
            return 30
        elif accel > 0.0001:
            return 20
        else:
            return self._baseline

    def _get_confidence(self, probability: float) -> str:
        if probability >= self._thresholds.get("high", 70):
            return "HIGH"
        elif probability >= self._thresholds.get("medium", 40):
            return "MEDIUM"
        return "LOW"
