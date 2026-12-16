#!/usr/bin/env python3
"""Integracion ML causal para SignalGenerator.

El modelo solo se usa si existe un modelo activo ``logistic_causal_v1`` en
model_registry con el mismo esquema de features y scaler. Los modelos
historicos ``logistic_normalized`` no se cargan: sus features de ticks no se
pueden reproducir en vivo y su normalizacion no se aplicaba.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import numpy as np

from modules.canonical_features import FEATURE_NAMES, build_latest_features
from modules.logger import Logger

MODEL_TYPE = "logistic_causal_v1"


def confidence_for_win_probability(prob: float) -> str:
    """Confianza de senal segun P(WIN), no segun distancia a 0.5."""
    if prob >= 0.70:
        return "HIGH"
    if prob >= 0.40:
        return "MEDIUM"
    return "LOW"


class MLSignalIntegrator:
    """Carga el modelo causal activo y predice P(WIN) con features identicas
    a las usadas en entrenamiento/backtest."""

    FEATURE_ORDER = FEATURE_NAMES

    def __init__(self, config: Any, storage: Any,
                 analyzer: Any = None, data_capture: Any = None,
                 min_probability: float = 0.29):
        self.cfg = config
        self.storage = storage
        self.analyzer = analyzer
        self.dc = data_capture
        self.min_probability = float(min_probability)
        self.log = Logger.get_logger("ml_signal_integrator")

        self.model_weights = None
        self.model_bias = None
        self.feature_names = list(FEATURE_NAMES)
        self.clip_lo = None
        self.clip_hi = None
        self.means = None
        self.scales = None
        self.version = None
        self.metrics = {}
        self.artifact_threshold = None
        self.artifact_sha256 = None
        self._load_model_from_registry()
        if (self.is_ready() and self.artifact_threshold is not None
                and abs(self.min_probability - self.artifact_threshold) > 1e-9):
            self.log.warning(
                f"Umbral configurado {self.min_probability:.3f} difiere del umbral "
                f"validado del artefacto {self.artifact_threshold:.3f}")

    def _load_model_from_registry(self) -> bool:
        try:
            with self.storage._lock, self.storage._connect() as conn:
                row = conn.execute(
                    "SELECT version, model_binary, metrics_json FROM model_registry "
                    "WHERE model_type=? AND is_active=1 "
                    "ORDER BY created_at DESC LIMIT 1", (MODEL_TYPE,)
                ).fetchone()
            if row is None:
                self.log.warning("No hay modelo causal activo; se usara el heuristico")
                return False

            metrics = json.loads(row["metrics_json"] or "{}")
            names = metrics.get("feature_names")
            metadata_key = "deployment" if "deployment" in metrics else None
            deployment = metrics.get(metadata_key, {}) if metadata_key else metrics
            if names != self.FEATURE_ORDER:
                names = deployment.get("feature_names")
            if names != self.FEATURE_ORDER:
                self.log.error("Modelo causal rechazado: esquema de features distinto")
                return False

            def vec(key: str) -> np.ndarray:
                value = deployment.get(key)
                arr = np.asarray(value, dtype=np.float64)
                if arr.shape != (len(self.FEATURE_ORDER),) or not np.all(np.isfinite(arr)):
                    raise ValueError(f"metadata invalida: {key}")
                return arr

            data = np.frombuffer(row["model_binary"], dtype=np.float64)
            if len(data) != len(self.FEATURE_ORDER) + 1 or not np.all(np.isfinite(data)):
                self.log.error("Modelo causal rechazado: pesos invalidos")
                return False
            self.model_weights = data[:-1].copy()
            self.model_bias = float(data[-1])
            self.clip_lo, self.clip_hi = vec("clip_lo"), vec("clip_hi")
            self.means, self.scales = vec("means"), vec("scales")
            if np.any(self.scales <= 0) or np.any(self.clip_lo > self.clip_hi):
                raise ValueError("scaler invalido")
            self.feature_names = list(names)
            self.version = row["version"]
            self.metrics = metrics
            threshold = deployment.get("threshold", metrics.get("threshold"))
            self.artifact_threshold = float(threshold) if threshold is not None else None
            self.artifact_sha256 = (deployment.get("artifact_sha256")
                                    or metrics.get("artifact_sha256"))
            sha_txt = f" sha256={str(self.artifact_sha256)[:12]}..." if self.artifact_sha256 else ""
            self.log.info(f"Modelo causal cargado: {self.version}{sha_txt}")
            return True
        except Exception as exc:
            self.model_weights = None
            self.log.error(f"Modelo causal no disponible: {exc}")
            return False

    def is_ready(self) -> bool:
        return self.model_weights is not None

    def _closed_m1(self, symbol: str) -> list:
        candles = self.dc.get_candles(symbol, "M1") if self.dc is not None else []
        now = time.time()
        # dc contiene tambien la vela en formacion; no debe entrar al modelo.
        return [c for c in candles if float(c.time) + 60.0 <= now + 0.01]

    def build_features(self, symbol: str, event: dict | None = None,
                       trend: dict | None = None) -> dict:
        """Construye features causales de la ultima vela M1 cerrada."""
        return build_latest_features(self._closed_m1(symbol))

    def normalize_features(self, features_dict: dict) -> np.ndarray:
        x = np.asarray([features_dict[k] for k in self.FEATURE_ORDER], dtype=np.float64)
        x = np.clip(x, self.clip_lo, self.clip_hi)
        return ((x - self.means) / self.scales).reshape(1, -1)

    def predict(self, symbol: str, event: dict | None = None,
                trend: dict | None = None) -> dict:
        if not self.is_ready():
            return {"prob_win": 0.0, "model_ready": False, "valid_signal": False,
                    "error": "model_not_loaded"}
        try:
            latest = self.build_features(symbol, event, trend)
            x = self.normalize_features(latest["features"])
            linear = float(np.dot(x, self.model_weights)[0] + self.model_bias)
            prob = float(1.0 / (1.0 + np.exp(-np.clip(linear, -500.0, 500.0))))
            return {
                "prob_win": prob,
                "pred_class": "WIN" if prob >= 0.5 else "LOSS",
                "confidence": confidence_for_win_probability(prob),
                "model_ready": True,
                "valid_signal": True,
                "model_version": self.version,
                "features": latest["features"],
                "direction": latest["direction"],
                "atr": latest["atr"],
                "body_atr_ratio": latest["body_atr_ratio"],
                "range_atr_ratio": latest["range_atr_ratio"],
                "risk_dist_atr": latest["risk_dist_atr"],
                "time": latest["time"],
            }
        except Exception as exc:
            self.log.info(f"Sin senal causal para {symbol}: {exc}")
            return {"prob_win": 0.0, "model_ready": True, "valid_signal": False,
                    "error": str(exc)}


def integrate_with_signal_generator(signal_gen: Any, ml_integrator: MLSignalIntegrator) -> None:
    signal_gen.ml_integrator = ml_integrator
    signal_gen.log.info(
        f"MLSignalIntegrator integrado (modelo: {ml_integrator.version}, "
        f"min_prob: {ml_integrator.min_probability})"
    )


def process_with_ml(signal_gen: Any, symbol: str) -> dict:
    """Pipeline ML causal, alineado con train_causal_model.py.

    Senal: vela M1 cerrada con cuerpo >= umbral del simbolo; probabilidad del
    modelo >= ml.min_probability. SL = risk_dist_atr * ATR M1; TP = SL * RR.
    """
    now = time.time()
    if now - signal_gen._last_signal_time.get(symbol, 0) < signal_gen._general_cooldown:
        return {}
    if signal_gen._rate_limited(symbol):
        return {}

    integrator = getattr(signal_gen, "ml_integrator", None)
    if integrator is None or not integrator.is_ready():
        return {}
    result = integrator.predict(symbol)
    if not result.get("valid_signal"):
        return {}

    # Evitar operar con una vela cerrada hace demasiado tiempo.
    if now - (float(result["time"]) + 60.0) > 120.0:
        return {}
    feats = result["features"]
    direction = result["direction"]
    det = signal_gen.cfg.get("detection")
    symbol_threshold = det.get("body_atr_threshold", {}).get(symbol, 0.3)
    if feats["body_atr_ratio"] < float(symbol_threshold):
        return {}

    prob_win = float(result["prob_win"])
    if prob_win < integrator.min_probability:
        return {}
    probability = prob_win * 100.0
    if probability < signal_gen._get_min_probability(symbol):
        return {}

    strength = float(feats["trend_strength"])
    if strength <= 0:
        trend_name, aligned = "NEUTRAL", 0
    else:
        aligned = int(feats["trend_aligned"] >= 0.5)
        trend_name = ("BULLISH" if direction == "BUY" else "BEARISH") if aligned else (
            "BEARISH" if direction == "BUY" else "BULLISH")
    trend = {"trend": trend_name, "strength": strength, "aligned": bool(aligned)}
    if (signal_gen._trend_filter_mode == "hard" and trend_name != "NEUTRAL"
            and not aligned):
        return {}

    event = {
        "direction": direction,
        "event_type": "BULLISH_SETUP" if direction == "BUY" else "BEARISH_SETUP",
        "body_atr_ratio": feats["body_atr_ratio"],
        "body_ratio": feats["body_ratio"],
        "range_atr_ratio": feats["range_atr_ratio"],
        "remaining_room_atr": feats["remaining_room_atr"],
        "upper_shadow_atr": feats["upper_shadow_atr"],
        "lower_shadow_atr": feats["lower_shadow_atr"],
        "close_position": feats["close_position"],
        "risk_dist_atr": feats["risk_dist_atr"],
        "atr": result["atr"],
        "pre_avg_body_atr": feats["pre_avg_body_atr"],
        "pre_avg_range_atr": feats["pre_avg_range_atr"],
        "pre_green_pct": feats["pre_green_pct"],
        "pre_consec_green": feats["pre_consec_green"],
        "pre_close_slope": feats["pre_close_slope"],
        "bars_since_spike": feats["bars_since_spike"],
    }

    info = signal_gen.dc.mt5.get_symbol_info(symbol)
    if info is None:
        return {}
    entry = float(info.ask if direction == "BUY" else info.bid)
    if entry <= 0:
        return {}
    if not signal_gen.risk_manager.check_correlated_exposure(
            symbol, direction, signal_gen.storage):
        return {}
    if int(signal_gen.risk_manager.check_open_trades(symbol, signal_gen.storage)) >= int(
            signal_gen.cfg.get("safety.max_open_trades", 1)):
        return {}

    # Gestion de salida alineada con el simulador: distancia de riesgo de la
    # vela * ATR previo, objetivo RR fijo. No se redondea al nivel del broker
    # aqui porque cada simbolo tiene su propio digits.
    sl_distance = float(feats["risk_dist_atr"]) * float(result["atr"])
    if not np.isfinite(sl_distance) or sl_distance <= 0:
        return {}
    rr = float(signal_gen.cfg.get("risk.tp_rr_ratio", 1.5))
    tp_distance = sl_distance * rr
    sl = entry - sl_distance if direction == "BUY" else entry + sl_distance
    tp = entry + tp_distance if direction == "BUY" else entry - tp_distance
    risk_params = {
        "sl": sl, "tp": tp, "sl_distance": sl_distance, "tp_distance": tp_distance,
        "atr_m1": result["atr"], "atr_m5": feats["atr_m5"],
        "risk_percent": sl_distance / entry * 100.0, "rr_ratio": rr,
    }

    signal = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "symbol": symbol, "direction": direction,
        "probability": probability, "raw_probability": probability,
        "ml_probability": probability, "ml_confidence": result["confidence"],
        "ml_active": True, "ml_blend_mode": "ml_causal_primary",
        "confidence": result["confidence"], "suggested_price": entry,
        "sl": sl, "tp": tp, "atr_m1": result["atr"], "atr_m5": feats["atr_m5"],
        "status": "PENDING",
        "expires_at": (datetime.now(timezone.utc) + timedelta(
            seconds=signal_gen._expiry_seconds)).isoformat(),
        "risk_percent": round(risk_params["risk_percent"], 4),
        "rr_ratio": rr, "scores": {"ml_prob_win": prob_win},
        "body_atr_ratio": feats["body_atr_ratio"],
        "range_atr_ratio": feats["range_atr_ratio"],
        "upper_shadow_atr": feats["upper_shadow_atr"],
        "lower_shadow_atr": feats["lower_shadow_atr"],
        "body_ratio": feats["body_ratio"],
        "remaining_room_atr": feats["remaining_room_atr"],
        "risk_dist_atr": feats["risk_dist_atr"],
        "atr": result["atr"], "event_type": event["event_type"],
        "trend": trend_name, "trend_strength": strength,
        "canonical_features": feats,
        "model_version": integrator.version,
        "model_sha256": integrator.artifact_sha256,
        "signal_bar_time": int(result["time"]),
    }

    signal_id = signal_gen.storage.save_signal(signal)
    signal["id"] = signal_id
    signal_gen._last_signal_time[symbol] = now
    signal_gen._increment_rate(symbol)
    if signal_gen.feature_logger:
        signal_gen.feature_logger.log_signal(
            symbol, direction, event, {"probability": probability, "confidence": result["confidence"]},
            trend, signal, signal_gen.dc)
    signal_gen.log.info(
        f"Signal #{signal_id} {symbol} {direction} prob={probability:.1f}% "
        f"model={integrator.version}"
    )
    return signal
