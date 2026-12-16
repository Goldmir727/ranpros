from typing import Any, Optional
import numpy as np


def calc_atr(
    candles: list,
    period: int = 14,
) -> float:
    if len(candles) < period + 1:
        return 0.0
    highs = np.array([c.high for c in candles[-period:]])
    lows = np.array([c.low for c in candles[-period:]])
    closes = np.array([c.close for c in candles[-(period + 1):-1]])
    tr = np.maximum(
        np.maximum(highs - lows, np.abs(highs - closes)),
        np.abs(lows - closes),
    )
    return float(np.mean(tr))


def measure_candle(current: Any, atr: float) -> Optional[dict]:
    total_range = current.high - current.low
    if total_range <= 0:
        return None

    body = abs(current.close - current.open)
    body_ratio = body / total_range
    upper_shadow = current.high - max(current.open, current.close)
    lower_shadow = min(current.open, current.close) - current.low

    if current.close > current.open:
        direction = "BUY"
        directional_body = current.close - current.open
        remaining_room = current.high - current.close
        risk_dist = current.open - current.low
    else:
        direction = "SELL"
        directional_body = current.open - current.close
        remaining_room = current.close - current.low
        risk_dist = current.high - current.open

    return {
        "direction": direction,
        "body": directional_body,
        "body_atr": directional_body / atr if atr > 0 else 0,
        "body_ratio": body_ratio,
        "total_range": total_range,
        "range_atr": total_range / atr if atr > 0 else 0,
        "upper_shadow_atr": upper_shadow / atr if atr > 0 else 0,
        "lower_shadow_atr": lower_shadow / atr if atr > 0 else 0,
        "remaining_room_atr": remaining_room / atr if atr > 0 else 0,
        "risk_dist_atr": risk_dist / atr if atr > 0 else 0,
        "close_position": (current.close - current.low) / total_range if total_range > 0 else 0.5,
        "atr": atr,
    }


def sym_setting(
    symbol: str,
    setting: Any,
    default: Any = None,
) -> Any:
    if isinstance(setting, dict):
        return setting.get(symbol, default)
    return setting
