import time
from datetime import datetime, timedelta
from typing import Any, Optional
from modules.logger import Logger
from modules.indicators import calc_atr, measure_candle, sym_setting


class Analyzer:
    def __init__(self, config: Any, data_capture: Any, storage: Any,
                 regime_detector: Any = None):
        self.cfg = config
        self.dc = data_capture
        self.storage = storage
        self.regime_detector = regime_detector
        self.log = Logger.get_logger("analyzer")

        det = config.get("detection")
        self._body_atr_thresh: Any = det.get("body_atr_threshold", {})
        self._max_body_ratio: Any = det.get("max_body_ratio", {})
        self._min_remaining_room: Any = det.get("min_remaining_room_atr", {})
        self._atr_period: int = config.get("engine.atr_period", 14)
        self._confirm_ticks: int = det.get("confirm_ticks", 2)
        self._last_event_time: dict = {}
        self._last_event_bar: float = 0
        self._regime_enabled: bool = config.get("regime.enabled", True)

    def check_trend(self, symbol: str) -> dict:
        candles_m15 = self.dc.get_candles(symbol, "M15")
        n = self.cfg.get("engine.trend_lookback_m15", 3)
        if len(candles_m15) < n + 1:
            return {"trend": "NEUTRAL", "strength": 0.0}
        current_close = candles_m15[-1].close
        prev_close = candles_m15[-(n + 1)].close
        change_pct = (current_close - prev_close) / prev_close * 100 if prev_close else 0
        trend = "BULLISH" if change_pct > 0 else "BEARISH"
        return {"trend": trend, "strength": round(abs(change_pct), 3)}

    def _regime_factor(self, symbol: str, param: str, default: float = 1.0) -> float:
        if self.regime_detector and self._regime_enabled:
            return self.regime_detector.get_factor(symbol, param, default)
        return default

    def check_precursor(self, symbol: str) -> dict:
        candles = self.dc.get_candles(symbol, "M1")
        if len(candles) < self._atr_period + 2:
            return {}

        atr = calc_atr(candles[:-1], self._atr_period)
        if atr <= 0:
            return {}

        current = candles[-1]
        c = measure_candle(current, atr)
        if c is None:
            return {}

        body_thresh = sym_setting(symbol, self._body_atr_thresh, 0.8)
        ratio_thresh = sym_setting(symbol, self._max_body_ratio, 0.6)
        room_thresh = sym_setting(symbol, self._min_remaining_room, 0.6)

        body_factor = self._regime_factor(symbol, "body_atr_threshold", 1.0)
        room_factor = self._regime_factor(symbol, "min_remaining_room", 1.0)

        if c["body_atr"] < body_thresh * body_factor:
            return {}
        if c["body_ratio"] > ratio_thresh:
            return {}
        if c["remaining_room_atr"] < room_thresh * room_factor:
            return {}

        direction = c["direction"]
        shadow_thresh = sym_setting(symbol, self.cfg.get("detection.max_lower_shadow_atr"), 0.05)
        if direction == "BUY":
            if c.get("lower_shadow_atr", 1) >= shadow_thresh:
                return {}
            close_pos_thresh = sym_setting(symbol, self.cfg.get("detection.max_close_position"), 0.60)
            if c.get("close_position", 1) >= close_pos_thresh:
                return {}
        else:
            if c.get("upper_shadow_atr", 1) >= shadow_thresh:
                return {}
            close_pos_min = sym_setting(symbol, self.cfg.get("detection.min_close_position_sell"), 0.40)
            if c.get("close_position", 0) <= close_pos_min:
                return {}

        allowed = self.cfg.get("detection.allowed_hours_utc", list(range(24)))
        candle_hour = datetime.fromtimestamp(current.time).hour
        if candle_hour not in allowed:
            return {}
        event_type = "BULLISH_SETUP" if direction == "BUY" else "BEARISH_SETUP"

        now = datetime.now()
        event = {
            "detected_at": now.isoformat(),
            "symbol": symbol,
            "event_type": event_type,
            "direction": direction,
            "price_before": float(candles[-2].close),
            "price_event": float(current.close),
            "body_atr_ratio": round(c["body_atr"], 2),
            "range_atr_ratio": round(c["range_atr"], 2),
            "body_ratio": round(c["body_ratio"], 2),
            "upper_shadow_atr": round(c["upper_shadow_atr"], 2),
            "lower_shadow_atr": round(c["lower_shadow_atr"], 2),
            "remaining_room_atr": round(c["remaining_room_atr"], 2),
            "risk_dist_atr": round(c["risk_dist_atr"], 2),
            "close_position": round(c["close_position"], 2),
            "atr": round(atr, 4),
            "confirmed": False,
        }

        if self._confirm_with_ticks(symbol, direction):
            event["confirmed"] = True
            self.storage.save_event(event)
            self._last_event_time[symbol] = time.time()
            self._last_event_bar = int(time.time() / 60)
            self.log.info(f"{event_type} on {symbol} -> {direction} "
                          f"body_atr={c['body_atr']:.2f} "
                          f"room={c['remaining_room_atr']:.2f}xATR "
                          f"ratio={c['body_ratio']:.0%}")
            return event

        return {}

    def _confirm_with_ticks(self, symbol: str, direction: str) -> bool:
        ticks = self.dc.get_recent_ticks(symbol, self._confirm_ticks + 1)
        if len(ticks) < self._confirm_ticks + 1:
            return False
        confirm_ticks = ticks[-self._confirm_ticks:]
        ref_tick = ticks[-(self._confirm_ticks + 1)]
        if direction == "BUY":
            return all(t.ask >= ref_tick.ask for t in confirm_ticks)
        else:
            return all(t.bid <= ref_tick.bid for t in confirm_ticks)

    def get_recent_events(self, symbol: str, hours: int = 24) -> list:
        since = (datetime.utcnow() - timedelta(hours=hours)).isoformat()
        with self.storage._lock, self.storage._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM events WHERE symbol=? AND detected_at>=? ORDER BY detected_at",
                (symbol, since)
            ).fetchall()
        return [dict(r) for r in rows]

    def get_event_frequency(self, symbol: str, hours: int = 24) -> float:
        events = self.get_recent_events(symbol, hours)
        if not events:
            return 0
        return len(events) / max(hours, 1)

    def get_last_event_time(self) -> float:
        return self._last_event_bar
