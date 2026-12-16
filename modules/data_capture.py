import time
from collections import deque
from datetime import datetime
from types import SimpleNamespace
import MetaTrader5 as mt5
import numpy as np
from modules.logger import Logger

TIMEFRAME_MAP = {
    "M1": mt5.TIMEFRAME_M1,
    "M5": mt5.TIMEFRAME_M5,
    "M15": mt5.TIMEFRAME_M15,
    "M30": mt5.TIMEFRAME_M30,
    "H1": mt5.TIMEFRAME_H1,
    "H4": mt5.TIMEFRAME_H4,
    "D1": mt5.TIMEFRAME_D1
}


def _to_obj(arr):
    """Convierte numpy.void a SimpleNamespace para acceso con .high, .close, etc."""
    if arr is None:
        return None
    if isinstance(arr, np.void):
        return SimpleNamespace(**{k: arr[k] for k in arr.dtype.names})
    if isinstance(arr, np.ndarray):
        return [SimpleNamespace(**{k: r[k] for k in r.dtype.names}) for r in arr]
    return arr


class DataCapture:
    def __init__(self, config, mt5_connector):
        self.cfg = config
        self.mt5 = mt5_connector
        self.log = Logger.get_logger("data_capture")

        dc = config.get("data_capture")
        self._tick_buffer_size = dc.get("tick_buffer_size", 500)
        self._candles_history = dc.get("candles_history", 200)
        self._timeframes = dc.get("timeframes", ["M1", "M5", "M15", "M30", "H1", "H4", "D1"])
        self._tick_buffers = {}
        self._candle_buffers = {}
        self._last_candle_update = {}
        self._initialize_buffers()

    def _initialize_buffers(self):
        symbols = self.cfg.get("symbols.active", [])
        for sym in symbols:
            self._tick_buffers[sym] = deque(maxlen=self._tick_buffer_size)
            self._candle_buffers[sym] = {}
            for tf in self._timeframes:
                self._candle_buffers[sym][tf] = deque(maxlen=self._candles_history)
            self._last_candle_update[sym] = 0

    def add_symbol(self, symbol: str):
        if symbol not in self._tick_buffers:
            self._tick_buffers[symbol] = deque(maxlen=self._tick_buffer_size)
            self._candle_buffers[symbol] = {}
            for tf in self._timeframes:
                self._candle_buffers[symbol][tf] = deque(maxlen=self._candles_history)
            self._last_candle_update[symbol] = 0
            self.log.info(f"Added symbol: {symbol}")

    def update_ticks(self, symbol: str):
        tick = self.mt5.get_last_tick(symbol)
        if tick is not None:
            self._tick_buffers[symbol].append(_to_obj(tick))

    def update_candles(self, symbol: str):
        now = time.time()
        if now - self._last_candle_update.get(symbol, 0) < 1:
            return
        self._last_candle_update[symbol] = now
        for tf_name in self._timeframes:
            tf = TIMEFRAME_MAP.get(tf_name)
            if tf is None:
                continue
            rates = self.mt5.get_rates(symbol, tf, self._candles_history)
            if rates is None:
                continue
            buf = self._candle_buffers[symbol][tf_name]
            buf.clear()
            for r in rates:
                buf.append(_to_obj(r))

    def get_ticks(self, symbol: str):
        return list(self._tick_buffers.get(symbol, []))

    def get_recent_ticks(self, symbol: str, n: int = 30):
        buf = self._tick_buffers.get(symbol, [])
        return list(buf)[-n:]

    def get_candles(self, symbol: str, timeframe: str = "M1"):
        return list(self._candle_buffers.get(symbol, {}).get(timeframe, []))

    def get_last_candle(self, symbol: str, timeframe: str = "M1"):
        buf = self._candle_buffers.get(symbol, {}).get(timeframe, [])
        if buf:
            return buf[-1]
        return None

    def get_prev_candle(self, symbol: str, timeframe: str = "M1"):
        buf = self._candle_buffers.get(symbol, {}).get(timeframe, [])
        if len(buf) >= 2:
            return buf[-2]
        return None

    def update_all(self):
        symbols = self.cfg.get("symbols.active", [])
        for sym in symbols:
            try:
                self.update_ticks(sym)
                self.update_candles(sym)
            except Exception as e:
                self.log.error(f"Error updating {sym}: {e}")

    def get_tick_stats(self, symbol: str, window: int = 30) -> dict:
        ticks = self.get_recent_ticks(symbol, window)
        if len(ticks) < 2:
            return {"count": 0, "avg_spread": 0, "volatility": 0, "acceleration": 0}
        prices = np.array([t.bid for t in ticks])
        vols = np.array([t.volume for t in ticks])
        diffs = np.diff(prices)
        return {
            "count": len(ticks),
            "avg_spread": float(np.mean([t.ask - t.bid for t in ticks])),
            "volatility": float(np.std(diffs)),
            "acceleration": float(np.mean(np.diff(diffs[-20:])) if len(diffs) >= 3 else 0),
            "last_price": float(prices[-1]),
            "volume_profile": float(np.mean(vols)), 
        }
