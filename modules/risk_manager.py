import time
import numpy as np
from modules.logger import Logger
from modules.indicators import calc_atr


CORRELATED_GROUPS = [
    {"Boom 500 Index", "Boom 1000 Index"},
    {"Crash 500 Index", "Crash 1000 Index"},
]
BOOM_SYMBOLS = {"Boom 500 Index", "Boom 1000 Index"}
CRASH_SYMBOLS = {"Crash 500 Index", "Crash 1000 Index"}


class RiskManager:
    def __init__(self, config, regime_detector=None):
        self.cfg = config
        self.regime_detector = regime_detector
        self.log = Logger.get_logger("risk_manager")
        rsk = config.get("risk")
        self._sl_atr_factor = rsk.get("sl_atr_factor", 1.5)
        self._tp_rr_ratio = rsk.get("tp_rr_ratio", 2.0)
        self._tp_high_confidence_ratio = rsk.get("tp_high_confidence_ratio", 2.5)
        self._min_sl_points = rsk.get("min_sl_points", 5)
        self._point = rsk.get("point", 0.001)
        self._max_volume = rsk.get("max_volume", 1.0)
        self._confirm_above_volume = rsk.get("confirm_above_volume", 0.5)

        saf = config.get("safety")
        self._daily_loss_limit_pct = saf.get("daily_loss_limit_pct", 5.0)
        self._daily_loss_ref = saf.get("daily_loss_reference", "initial_balance")
        self._max_open_trades = saf.get("max_open_trades", 2)
        self._cooldown_after_loss = saf.get("cooldown_after_loss_sec", 120)
        self._last_loss_time = 0

        kelly_cfg = config.get("risk.kelly", {})
        self._kelly_fraction = kelly_cfg.get("fraction", 0.25)
        self._kelly_min_winrate = kelly_cfg.get("min_winrate", 0.30)
        self._kelly_max_balance_pct = kelly_cfg.get("max_balance_pct", 0.10)
        self._kelly_min_balance_pct = kelly_cfg.get("min_balance_pct", 0.01)
        self._kelly_min_trades = kelly_cfg.get("min_trades", 10)

    def _get_historical_winrate(self, symbol: str, storage) -> float:
        with storage._lock, storage._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) as cnt, "
                "SUM(CASE WHEN result='WIN' THEN 1 ELSE 0 END) as wins "
                "FROM trades WHERE symbol=? AND result IN ('WIN','LOSS')",
                (symbol,)
            ).fetchone()
        if not row or row["cnt"] < self._kelly_min_trades:
            return 0.0
        return row["wins"] / row["cnt"] if row["cnt"] > 0 else 0.0

    def _get_avg_r(self, symbol: str, storage) -> float:
        with storage._lock, storage._connect() as conn:
            row = conn.execute(
                "SELECT AVG(CASE WHEN result='WIN' THEN pnl ELSE NULL END) as avg_win, "
                "AVG(CASE WHEN result='LOSS' THEN ABS(pnl) ELSE NULL END) as avg_loss "
                "FROM trades WHERE symbol=? AND result IN ('WIN','LOSS')",
                (symbol,)
            ).fetchone()
        if not row or not row["avg_loss"] or row["avg_loss"] <= 0:
            return 1.0
        return abs(row["avg_win"] / row["avg_loss"]) if row["avg_win"] else 1.0

    def calculate_kelly_volume(self, signal: dict, storage, balance: float,
                               sl_distance: float, point_value: float) -> float:
        winrate = self._get_historical_winrate(signal["symbol"], storage)
        avg_r = self._get_avg_r(signal["symbol"], storage)
        if winrate <= 0 or winrate >= 1:
            return 0.0
        if winrate < self._kelly_min_winrate:
            return 0.0
        kelly = (winrate - (1 - winrate) / avg_r) * self._kelly_fraction
        kelly = max(self._kelly_min_balance_pct, min(kelly, self._kelly_max_balance_pct))
        volume = kelly * balance / max(sl_distance * point_value, 1e-10)
        return round(max(0.01, min(volume, self._max_volume)), 2)

    def confidence_volume_multiplier(self, signal: dict) -> float:
        prob = signal.get("probability", 0)
        if prob >= 80:
            return 1.0
        if prob >= 60:
            return 0.75
        if prob >= 40:
            return 0.50
        if prob >= 25:
            return 0.25
        return 0.0

    def check_correlated_exposure(self, symbol: str, direction: str, storage) -> bool:
        with storage._lock, storage._connect() as conn:
            open_trades = conn.execute(
                "SELECT symbol, direction FROM trades WHERE result='OPEN'"
            ).fetchall()
        for t in open_trades:
            other_sym = t["symbol"]
            other_dir = t["direction"]
            if other_sym == symbol:
                continue
            if symbol in BOOM_SYMBOLS and other_sym in BOOM_SYMBOLS:
                if direction == other_dir:
                    self.log.warning(f"Correlated BUY on {symbol} blocked — "
                                     f"already long on {other_sym}")
                    return False
            if symbol in CRASH_SYMBOLS and other_sym in CRASH_SYMBOLS:
                if direction == other_dir:
                    self.log.warning(f"Correlated SELL on {symbol} blocked — "
                                     f"already short on {other_sym}")
                    return False
        return True

    def calculate_sl_tp(self, symbol: str, direction: str,
                        entry_price: float, confidence: str,
                        data_capture) -> dict:
        atr_m1 = self._calc_atr(symbol, data_capture)
        atr_m5 = self._calc_atr(symbol, data_capture, "M5")
        atr = atr_m5 if atr_m5 > 0 else atr_m1 if atr_m1 > 0 else entry_price * 0.002

        from modules.indicators import sym_setting
        sym_sl_factor = sym_setting(symbol, self.cfg.get("risk.sl_atr_factor_per_symbol"), None)
        sl_factor = sym_sl_factor if sym_sl_factor is not None else self._sl_atr_factor
        if self.regime_detector:
            sl_factor *= self.regime_detector.get_factor(symbol, "sl_atr_factor", 1.0)
        min_sl_abs = self._min_sl_points * self._point
        sl_distance = max(atr * sl_factor, min_sl_abs)

        if confidence == "HIGH":
            rr = self._tp_high_confidence_ratio
        else:
            rr = self._tp_rr_ratio

        tp_distance = sl_distance * rr

        if direction == "BUY":
            sl = round(entry_price - sl_distance, 5)
            tp = round(entry_price + tp_distance, 5)
        else:
            sl = round(entry_price + sl_distance, 5)
            tp = round(entry_price - tp_distance, 5)

        risk_percent = round((sl_distance / entry_price) * 100, 2)

        return {
            "sl": sl,
            "tp": tp,
            "atr_m1": round(atr_m1, 5),
            "atr_m5": round(atr_m5, 5),
            "sl_distance": round(sl_distance, 5),
            "tp_distance": round(tp_distance, 5),
            "risk_percent": risk_percent,
            "rr_ratio": round(rr, 1),
        }

    def _calc_atr(self, symbol: str, data_capture, timeframe: str = "M1") -> float:
        candles = data_capture.get_candles(symbol, timeframe)
        period = self.cfg.get("engine.atr_period", 14)
        return calc_atr(candles, period)

    def validate_volume(self, volume: float) -> bool:
        if volume <= 0 or volume > self._max_volume:
            self.log.warning(f"Volume {volume} out of range (max: {self._max_volume})")
            return False
        return True

    def needs_double_confirm(self, volume: float) -> bool:
        return volume > self._confirm_above_volume

    def check_daily_limit(self, storage, initial_balance: float = 10000) -> bool:
        from datetime import date
        stats = storage.get_daily_stats()
        for s in stats:
            if s["daily_loss_limit_hit"]:
                return True
            if self._daily_loss_ref == "initial_balance":
                ref = initial_balance
            else:
                ref = initial_balance + (s["daily_pnl"] or 0)
            if ref <= 0:
                ref = 1
            balance_loss_pct = abs(s["daily_pnl"]) / ref * 100
            if balance_loss_pct >= self._daily_loss_limit_pct:
                self.log.warning(f"Daily loss limit reached "
                                 f"({balance_loss_pct:.1f}% of {self._daily_loss_ref})")
                return True
        return False

    def check_cooldown(self) -> bool:
        elapsed = time.time() - self._last_loss_time
        if elapsed < self._cooldown_after_loss:
            remaining = int(self._cooldown_after_loss - elapsed)
            self.log.debug(f"Cooldown active: {remaining}s remaining")
            return True
        return False

    def register_loss(self):
        self._last_loss_time = time.time()

    def check_open_trades(self, symbol: str, storage) -> int:
        from datetime import datetime
        open_count = 0
        with storage._lock, storage._connect() as conn:
            rows = conn.execute(
                "SELECT COUNT(*) as cnt FROM trades WHERE result='OPEN'",
            ).fetchone()
            if rows:
                open_count = rows["cnt"]
        return open_count
