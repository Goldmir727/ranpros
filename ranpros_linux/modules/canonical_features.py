"""Features causales compartidas por entrenamiento, backtest y ejecucion.

Solo se usa informacion disponible al cierre de cada vela M1. ``atr_m1`` usa
las 14 velas anteriores (igual que ``Analyzer.check_precursor``); M5 y M15 se
agregan desde M1 y solo se incorporan cuando el bloque esta completo. No se
usan ticks, hora actual ni valores de relleno.

Las features de ticks del modelo historico (volatilidad de bid, frecuencia de
eventos, etc.) no se pueden reconstruir desde rates. Se excluyen en lugar de
inventarlas.
"""

from __future__ import annotations

from typing import Any, Iterable

import numpy as np

FEATURE_NAMES = [
    "body_atr_ratio",
    "body_ratio",
    "range_atr_ratio",
    "remaining_room_atr",
    "upper_shadow_atr",
    "lower_shadow_atr",
    "close_position",
    "risk_dist_atr",
    "atr_m1",
    "atr_m5",
    "atr_m5_to_m1",
    "trend_strength",
    "trend_aligned",
    "hour",
    "dow",
    "pre_avg_body_atr",
    "pre_avg_range_atr",
    "pre_green_pct",
    "pre_consec_green",
    "pre_close_slope",
    "bars_since_spike",
    "body_atr_sq",
    "risk_to_body_atr",
    "log_atr_m1",
    "range_atr_sq",
    "trend_strength_sq",
    "trend_aligned_times_strength",
    "hour_sin",
    "hour_cos",
    "dow_weekend_flag",
]

MIN_HISTORY_BARS = 35
ATR_PERIOD = 14
PRE_WINDOW = 5
SPIKE_BODY_ATR = 0.4
EPS = 1e-12


def _get(candle: Any, key: str) -> Any:
    if isinstance(candle, dict):
        return candle[key]
    return getattr(candle, key)


def candles_to_arrays(candles: Iterable[Any]) -> tuple[np.ndarray, ...]:
    """Convierte velas dict/objetos a arrays float64 ordenados por tiempo."""
    rows = list(candles)
    if not rows:
        raise ValueError("Se requiere historial de velas M1")
    if isinstance(rows[0], (tuple, list, np.ndarray)):
        t = np.asarray([r[0] for r in rows], dtype=np.float64)
        o = np.asarray([r[1] for r in rows], dtype=np.float64)
        h = np.asarray([r[2] for r in rows], dtype=np.float64)
        l = np.asarray([r[3] for r in rows], dtype=np.float64)
        c = np.asarray([r[4] for r in rows], dtype=np.float64)
    else:
        t = np.asarray([float(_get(c, "time")) for c in rows], dtype=np.float64)
        o = np.asarray([float(_get(c, "open")) for c in rows], dtype=np.float64)
        h = np.asarray([float(_get(c, "high")) for c in rows], dtype=np.float64)
        l = np.asarray([float(_get(c, "low")) for c in rows], dtype=np.float64)
        c = np.asarray([float(_get(c, "close")) for c in rows], dtype=np.float64)
    if np.any(np.diff(t) <= 0):
        raise ValueError("Las velas deben estar ordenadas y sin timestamps duplicados")
    if not (np.all(np.isfinite(t)) and np.all(np.isfinite(o)) and
            np.all(np.isfinite(h)) and np.all(np.isfinite(l)) and
            np.all(np.isfinite(c))):
        raise ValueError("Las velas contienen valores no finitos")
    return t, o, h, l, c


def _prior_atr(high: np.ndarray, low: np.ndarray, close: np.ndarray,
               period: int = ATR_PERIOD) -> np.ndarray:
    """ATR de las ``period`` barras ANTERIORES a cada barra."""
    n = len(close)
    tr = np.empty(n, dtype=np.float64)
    tr[0] = high[0] - low[0]
    if n > 1:
        tr[1:] = np.maximum.reduce([
            high[1:] - low[1:],
            np.abs(high[1:] - close[:-1]),
            np.abs(low[1:] - close[:-1]),
        ])
    cs = np.concatenate(([0.0], np.cumsum(tr)))
    atr = np.full(n, np.nan, dtype=np.float64)
    if n > period:
        atr[period:] = (cs[period:n] - cs[0:n - period]) / period
    return atr


def _aggregate_timeframe(t: np.ndarray, o: np.ndarray, h: np.ndarray,
                         l: np.ndarray, c: np.ndarray, seconds: int,
                         expected_m1: int) -> dict[str, np.ndarray]:
    """Agrega M1 a bloques completos M5/M15 y calcula ATR/cierre por bloque."""
    bucket = np.floor_divide(t.astype(np.int64), seconds)
    starts = np.concatenate(([0], np.flatnonzero(np.diff(bucket)) + 1))
    ends = np.concatenate((starts[1:], [len(t)]))
    counts = ends - starts
    # Un bloque sirve solo si contiene todos sus minutos y el ultimo es el
    # cierre exacto del periodo. Los huecos no se rellenan.
    complete = (
        (counts == expected_m1)
        & (t[ends - 1] - t[starts] == (expected_m1 - 1) * 60)
        & ((t[ends - 1] + 60) % seconds == 0)
    )
    s = starts[complete]
    e = ends[complete]
    if len(s) < ATR_PERIOD + 1:
        empty = np.full(len(t), np.nan)
        return {"end": np.array([]), "atr": np.array([]),
                "trend_strength": empty, "trend_dir": empty}
    bh = np.maximum.reduceat(h, starts)[complete]
    bl = np.minimum.reduceat(l, starts)[complete]
    bc = c[e - 1]
    atr = _prior_atr(bh, bl, bc)
    b_end = (bucket[s] + 1) * seconds
    return {"end": b_end, "atr": atr, "close": bc, "full": True}


def _map_completed(m1_times: np.ndarray, agg: dict[str, np.ndarray]) -> np.ndarray:
    """Indice del ultimo bloque completado al cierre de cada vela M1, o -1."""
    ends = agg.get("end")
    if ends is None or len(ends) == 0:
        return np.full(len(m1_times), -1, dtype=np.int64)
    closes_at = m1_times + 60.0
    pos = np.searchsorted(ends, closes_at, side="right") - 1
    pos[pos < 0] = -1
    return pos


def _prev(arr: np.ndarray, k: int) -> np.ndarray:
    out = np.full(len(arr), np.nan, dtype=np.float64)
    if k < len(arr):
        out[k:] = arr[: len(arr) - k]
    return out


def build_feature_matrix(candles: Iterable[Any], trend_lookback: int = 3) -> dict[str, np.ndarray]:
    """Construye la matriz causal ``(n, n_features)`` para todo el historial M1.

    La fila ``i`` solo usa velas con indice <= i y conoce unicamente el cierre
    de la vela ``i``. Las filas con historial insuficiente tienen ``finite=False``.
    """
    t, o, h, l, c = candles_to_arrays(candles)
    n = len(t)
    atr_m1 = _prior_atr(h, l, c)
    body = np.abs(c - o)
    rng = h - l
    eq = c == o
    direc = np.where(c > o, 1.0, np.where(c < o, -1.0, 0.0))

    m5_agg = _aggregate_timeframe(t, o, h, l, c, 300, 5)
    m5_pos = _map_completed(t, m5_agg)
    atr_m5 = np.full(n, np.nan)
    ok5 = m5_pos >= 0
    if np.any(ok5):
        atr_m5[ok5] = m5_agg["atr"][m5_pos[ok5]]

    m15_agg = _aggregate_timeframe(t, o, h, l, c, 900, 15)
    trend_strength = np.zeros(n, dtype=np.float64)
    trend_dir = np.zeros(n, dtype=np.float64)
    m15_pos = _map_completed(t, m15_agg)
    ends = m15_agg.get("end", np.array([]))
    closes15 = m15_agg.get("close")
    if closes15 is not None and len(closes15) > trend_lookback:
        ok = m15_pos >= trend_lookback
        if np.any(ok):
            idx = m15_pos[ok]
            change = (closes15[idx] - closes15[idx - trend_lookback]) / np.maximum(
                np.abs(closes15[idx - trend_lookback]), EPS
            ) * 100.0
            trend_strength[ok] = np.abs(change)
            trend_dir[ok] = np.sign(change)

    safe_atr = np.where(atr_m1 > 0, atr_m1, np.nan)
    safe_range = np.where(rng > 0, rng, np.nan)
    directional_room = np.where(direc > 0, h - c, c - l)
    risk_wick = np.where(direc > 0, o - l, h - o)
    aligned = ((trend_dir != 0) & (trend_dir == direc)).astype(np.float64)

    abs_body_norm = body / safe_atr
    avg_body = np.zeros(n)
    avg_range = np.zeros(n)
    green_sum = np.zeros(n)
    slope_sum = np.zeros(n)
    consec_prev = np.zeros(n)
    for k in range(1, PRE_WINDOW + 1):
        avg_body += np.nan_to_num(_prev(abs_body_norm, k), nan=0.0)
        avg_range += np.nan_to_num(_prev(rng / safe_atr, k), nan=0.0)
        green_sum += np.nan_to_num(_prev((c > o).astype(float), k), nan=0.0)
        slope_sum += (3 - k) * np.nan_to_num(_prev(c, k), nan=0.0)
    avg_body /= PRE_WINDOW
    avg_range /= PRE_WINDOW
    green_pct = green_sum / PRE_WINDOW * 100.0

    run = np.zeros(n)
    for i in range(n):
        if c[i] > o[i]:
            run[i] = (run[i - 1] if i else 0.0) + 1.0
    consec_prev = np.r_[0.0, run[:-1]] if n > 1 else np.zeros(n)
    slope = np.where(atr_m1 > 0, (slope_sum / 10.0) / safe_atr, np.nan)

    # bars_since_spike: ultima vela previa (hasta 19 atras) con cuerpo >= .4 ATR.
    bars_since = np.full(n, 99.0)
    for k in range(19, 0, -1):
        if n <= k:
            continue
        cond = abs_body_norm[:-k] >= SPIKE_BODY_ATR
        bars_since[k:][cond] = float(k)

    hours = np.floor_divide(t.astype(np.int64), 3600) % 24
    days = (np.floor_divide(t.astype(np.int64), 86400) + 3) % 7  # lunes=0
    body_atr = body / safe_atr
    body_ratio = body / safe_range
    range_atr = rng / safe_atr
    cols = [
        body_atr,
        body_ratio,
        range_atr,
        directional_room / safe_atr,
        (h - np.maximum(o, c)) / safe_atr,
        (np.minimum(o, c) - l) / safe_atr,
        (c - l) / safe_range,
        risk_wick / safe_atr,
        atr_m1,
        atr_m5,
        atr_m5 / safe_atr,
        trend_strength,
        aligned,
        hours.astype(float),
        days.astype(float),
        avg_body,
        avg_range,
        green_pct,
        consec_prev,
        slope,
        bars_since,
        body_atr ** 2,
        (risk_wick / safe_atr) / np.where(body_atr > 0, body_atr, np.nan),
        np.log(np.where(atr_m1 > 0, atr_m1, np.nan)),
        range_atr ** 2,
        trend_strength ** 2,
        trend_strength * aligned,
        np.sin(2 * np.pi * hours / 24.0),
        np.cos(2 * np.pi * hours / 24.0),
        (days >= 5).astype(float),
    ]
    X = np.column_stack(cols).astype(np.float64)

    finite = np.all(np.isfinite(X), axis=1) & (atr_m1 > 0) & (rng > 0) & (~eq)
    finite[:MIN_HISTORY_BARS] = False
    # Un M5/M15 derivado de un hueco no debe parecer una observacion valida.
    if len(ends) == 0:
        finite[:] = False
    # Verifica que las barras previas necesarias para el contexto existan.
    for k in range(1, PRE_WINDOW + 1):
        finite[:k] = False

    return {
        "X": X,
        "finite": finite,
        "atr": atr_m1,
        "direction": direc,
        "body": body,
        "body_atr": body_atr,
        "range_atr": range_atr,
        "risk_dist_atr": risk_wick / safe_atr,
        "trend_dir": trend_dir,
        "atr_m5": atr_m5,
        "times": t,
    }


def build_latest_features(candles: Iterable[Any], trend_lookback: int = 3) -> dict[str, Any]:
    """Devuelve las features de la ultima vela M1; falla si no son validas."""
    result = build_feature_matrix(candles, trend_lookback=trend_lookback)
    if not bool(result["finite"][-1]):
        raise ValueError("Historial insuficiente o incompleto para construir features causales")
    row = result["X"][-1]
    return {
        "features": {name: float(row[j]) for j, name in enumerate(FEATURE_NAMES)},
        "direction": "BUY" if result["direction"][-1] > 0 else "SELL",
        "atr": float(result["atr"][-1]),
        "body_atr_ratio": float(result["body_atr"][-1]),
        "range_atr_ratio": float(result["range_atr"][-1]),
        "risk_dist_atr": float(result["risk_dist_atr"][-1]),
        "time": int(result["times"][-1]),
    }
