"""Motor de señales causales para el radar Linux/Deriv.

Toma velas M1 cerradas de Deriv, construye las 30 features OHLC causales,
predice P(WIN) con el modelo logistico validado y arma la señal con la misma
geometria que el proyecto Windows: SL = risk_dist_atr * ATR M1, TP = SL * RR.
"""
from __future__ import annotations

import math
import time
from typing import Any

from modules.canonical_features import build_latest_features
from modules.deriv_signal_mapper import VOLATILITY


def _confidence(prob: float) -> str:
    if prob >= 0.70:
        return "HIGH"
    if prob >= 0.40:
        return "MEDIUM"
    return "LOW"


def candles_from_deriv(
    raw_candles: list[dict[str, Any]] | None,
    now: float | None = None,
    granularity: int = 60,
) -> list[dict[str, float]]:
    """Convierte velas de Deriv y excluye la vela en formacion.

    Deriv devuelve `epoch` como inicio de la vela. Solo se conservan velas
    cerradas (`epoch + granularity <= now`) ordenadas y sin duplicados.
    """
    now = time.time() if now is None else float(now)
    rows: dict[int, dict[str, float]] = {}
    for c in raw_candles or []:
        try:
            epoch = int(c["epoch"])
            o = float(c["open"])
            h = float(c["high"])
            l = float(c["low"])
            cl = float(c["close"])
        except (KeyError, TypeError, ValueError):
            continue
        if not all(math.isfinite(v) for v in (o, h, l, cl)):
            continue
        if o <= 0 or h <= 0 or l <= 0 or cl <= 0:
            continue
        if epoch + granularity > now + 0.01:
            continue  # vela en formacion
        rows[epoch] = {"time": epoch, "open": o, "high": h, "low": l, "close": cl}
    return [rows[t] for t in sorted(rows)]


def _entry_from_tick(tick: dict[str, Any] | None, direction: str) -> float:
    if not tick:
        return 0.0
    if direction == "BUY":
        raw = tick.get("ask") or tick.get("quote")
    else:
        raw = tick.get("bid") or tick.get("quote")
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 0.0


def evaluate_symbol(
    candles: list[dict[str, Any]],
    symbol_mt5: str,
    model: Any,
    body_threshold: float,
    tick: dict[str, Any] | None = None,
    entry: float | None = None,
    risk_amount: float = 50.0,
    now: float | None = None,
    max_bar_age_seconds: float = 120.0,
    sl_fallback_atr: float = 0.0,
) -> dict[str, Any]:
    """Evalua un simbolo en la ultima vela M1 cerrada.

    `sl_fallback_atr` define un piso de distancia de stop en unidades de ATR
    (`SL = max(risk_dist_atr, sl_fallback_atr) * ATR`). Con 0 se usa solo la
    mecha de la vela (comportamiento estricto). No modifica las features que
    recibe el modelo.

    Devuelve un diccionario con `signal` (dict o None) y diagnosticos
    (`reason`, `probability`, `bar_time`, `direction`, `sl_source`, ...).
    """
    now = time.time() if now is None else float(now)
    diagnostics: dict[str, Any] = {
        "symbol": symbol_mt5,
        "signal": None,
        "reason": "",
        "probability": None,
        "bar_time": None,
        "direction": None,
        "sl_source": None,
        "risk_dist_atr": None,
        "effective_risk_dist_atr": None,
        "sl_distance": None,
    }
    if not candles:
        diagnostics["reason"] = "no_candles"
        return diagnostics

    try:
        latest = build_latest_features(candles)
    except Exception as exc:  # historial insuficiente/huecos/features no finitas
        diagnostics["reason"] = f"features_invalid: {exc}"
        return diagnostics

    bar_time = int(latest["time"])
    direction = str(latest["direction"])
    diagnostics["bar_time"] = bar_time
    diagnostics["direction"] = direction
    diagnostics["body_atr_ratio"] = float(latest["body_atr_ratio"])
    diagnostics["atr"] = float(latest["atr"])
    diagnostics["risk_dist_atr"] = float(latest["risk_dist_atr"])

    # La vela debe ser reciente (recien cerrada), igual que en Windows.
    if now - (bar_time + 60.0) > max_bar_age_seconds:
        diagnostics["reason"] = "stale_bar"
        return diagnostics

    if float(latest["body_atr_ratio"]) < float(body_threshold):
        diagnostics["reason"] = "body_below_threshold"
        return diagnostics

    # Se predice siempre tras el filtro de cuerpo (aunque el SL resulte
    # invalido) para que los logs muestren la probabilidad real del modelo.
    prob = float(model.predict_probability(latest["features"]))
    diagnostics["probability"] = prob
    threshold = float(getattr(model, "threshold", 0.29))
    if prob < threshold:
        diagnostics["reason"] = "below_threshold"
        return diagnostics

    atr = float(latest["atr"])
    raw_risk_dist = float(latest["risk_dist_atr"])
    fallback = max(0.0, float(sl_fallback_atr))
    if fallback > 0.0 and raw_risk_dist < fallback:
        effective_risk_dist = fallback
        sl_source = "atr_fallback"
    else:
        effective_risk_dist = raw_risk_dist
        sl_source = "wick"
    sl_distance = effective_risk_dist * atr
    diagnostics["sl_source"] = sl_source
    diagnostics["risk_dist_atr"] = raw_risk_dist
    diagnostics["effective_risk_dist_atr"] = effective_risk_dist
    diagnostics["sl_distance"] = sl_distance if math.isfinite(sl_distance) else None
    if not math.isfinite(sl_distance) or sl_distance <= 0:
        diagnostics["reason"] = "invalid_sl_distance"
        return diagnostics

    price = float(entry) if entry is not None else _entry_from_tick(tick, direction)
    if not math.isfinite(price) or price <= 0:
        diagnostics["reason"] = "no_entry_price"
        return diagnostics

    rr = float(getattr(model, "rr", 1.5))
    tp_distance = sl_distance * rr
    if direction == "BUY":
        sl = price - sl_distance
        tp = price + tp_distance
    else:
        sl = price + sl_distance
        tp = price - tp_distance
    if sl <= 0 or tp <= 0:
        diagnostics["reason"] = "invalid_geometry"
        return diagnostics

    # El entrenamiento de v1 exigió mecha positiva. El piso no cambia esa condición.
    experiment = ("volatility" if symbol_mt5 in VOLATILITY else
                  "zero_wick" if raw_risk_dist <= 0 else None)
    signal = {
        "experiment": experiment,
        "created_at": now,
        "symbol": symbol_mt5,
        "direction": direction,
        "suggested_price": price,
        "sl": sl,
        "tp": tp,
        "probability": prob,
        "confidence": _confidence(prob),
        "risk_amount": float(risk_amount),
        "horizon": int(getattr(model, "horizon_bars", 60)),
        "sl_distance": sl_distance,
        "tp_distance": tp_distance,
        "atr_m1": atr,
        "body_atr_ratio": float(latest["body_atr_ratio"]),
        "risk_dist_atr": raw_risk_dist,
        "effective_risk_dist_atr": effective_risk_dist,
        "sl_source": sl_source,
        "signal_bar_time": bar_time,
        "model_version": str(getattr(model, "version", "")),
        "model_sha256": str(getattr(model, "artifact_sha256", "")),
    }
    diagnostics["signal"] = signal
    diagnostics["reason"] = "signal"
    return diagnostics
