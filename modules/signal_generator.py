import time
import os
from datetime import datetime, timedelta
from typing import Any

# Import Logger con fallback para entornos sin MetaTrader5
try:
    from modules.logger import Logger
except ImportError:
    class Logger:
        @staticmethod
        def get_logger(name: str):
            import logging
            logger = logging.getLogger(name)
            logger.setLevel(logging.INFO)
            if not logger.handlers:
                handler = logging.StreamHandler()
                handler.setFormatter(logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s'))
                logger.addHandler(handler)
            return logger

# Import ML integrator con fallback - usar import directo del archivo para evitar __init__.py
import importlib.util
MLSignalIntegrator = None
process_with_ml = None

ml_spec = importlib.util.spec_from_file_location(
    'ml_signal_integration',
    os.path.join(os.path.dirname(__file__), 'ml_signal_integration.py')
)
if ml_spec:
    try:
        ml_module = importlib.util.module_from_spec(ml_spec)
        ml_spec.loader.exec_module(ml_module)
        MLSignalIntegrator = ml_module.MLSignalIntegrator
        process_with_ml = ml_module.process_with_ml
    except Exception:
        pass


class SignalGenerator:
    def __init__(
        self,
        config: Any,
        analyzer: Any,
        prob_engine: Any,
        risk_manager: Any,
        data_capture: Any,
        storage: Any,
        feature_logger: Any = None,
    ):
        self.cfg = config
        self.analyzer = analyzer
        self.prob_engine = prob_engine
        self.risk_manager = risk_manager
        self.dc = data_capture
        self.storage = storage
        self.feature_logger = feature_logger
        self.log = Logger.get_logger("signal_gen")

        sig = config.get("signals")
        self._min_probability_default: float = sig.get("min_probability", 60.0)
        self._min_probability_per_symbol: dict = sig.get("min_probability_per_symbol", {})
        self._dedup_seconds: int = sig.get("dedup_seconds", 30)
        self._expiry_seconds: int = sig.get("expiry_seconds", 60)
        self._last_signal_time: dict = {}
        self._signal_count_hour: dict = {}
        self._last_signal_hour: dict = {}

        saf = config.get("safety", {})
        self._general_cooldown: int = saf.get("general_cooldown_sec", 180)
        self._max_signals_per_hour: int = saf.get("max_signals_per_hour", 8)
        self._trend_filter_mode: str = saf.get("trend_filter", "soft")

        # Inicializar ML integrator
        self.ml_integrator: MLSignalIntegrator | None = None
        self._ml_enabled = config.get("ml.enabled", False)

        if self._ml_enabled:
            try:
                self.ml_integrator = MLSignalIntegrator(
                    config=config,
                    storage=storage,
                    analyzer=analyzer,
                    data_capture=data_capture,
                    min_probability=config.get("ml.min_probability", 0.29),
                )
                self.log.info(
                    f"ML integrator inicializado (modelo: "
                    f"{self.ml_integrator.version if self.ml_integrator.is_ready() else 'N/A'})"
                )
            except Exception as e:
                self.log.warning(f"No se pudo inicializar ML integrator: {e}")
                self.ml_integrator = None

    def _get_min_probability(self, symbol: str) -> float:
        return self._min_probability_per_symbol.get(
            symbol, self._min_probability_default
        )

    def _rate_limited(self, symbol: str) -> bool:
        now_hour = int(time.time() / 3600)
        last_hour = self._last_signal_hour.get(symbol, -1)
        if now_hour != last_hour:
            self._signal_count_hour[symbol] = 0
            self._last_signal_hour[symbol] = now_hour
        count = self._signal_count_hour.get(symbol, 0)
        return count >= self._max_signals_per_hour

    def _increment_rate(self, symbol: str):
        self._signal_count_hour[symbol] = self._signal_count_hour.get(symbol, 0) + 1

    def process(self, symbol: str) -> dict:
        # Si ML está habilitado y listo, usar pipeline ML-first
        if self._ml_enabled and self.ml_integrator and self.ml_integrator.is_ready():
            return process_with_ml(self, symbol)

        # Pipeline heurístico original (fallback)
        return self._process_heuristic(symbol)

    def _process_heuristic(self, symbol: str) -> dict:
        """Pipeline heurístico original (mantiene compatibilidad)."""
        now = time.time()

        last_time = self._last_signal_time.get(symbol, 0)
        if now - last_time < self._general_cooldown:
            return {}

        if self._rate_limited(symbol):
            self.log.debug(f"Rate limit reached for {symbol}")
            return {}

        event = self.analyzer.check_precursor(symbol)
        if not event:
            return {}

        trend = self.analyzer.check_trend(symbol)
        direction = event.get("direction", "BUY")
        if trend["trend"] != "NEUTRAL":
            aligned = (direction == "BUY" and trend["trend"] == "BULLISH") or \
                      (direction == "SELL" and trend["trend"] == "BEARISH")
            if self._trend_filter_mode == "hard" and not aligned:
                return {}

        prob_result = self.prob_engine.calculate_probability(symbol, event)
        probability = prob_result["probability"]
        confidence = prob_result["confidence"]

        min_prob = self._get_min_probability(symbol)
        if probability < min_prob:
            return {}

        if prob_result.get("ml_blend_mode") == "ensemble":
            ml_prob = prob_result.get("ml_probability", 0)
            if ml_prob < min_prob:
                self.log.debug(f"Ensemble block: ML prob {ml_prob} < {min_prob}")
                return {}

        mt5 = self.dc.mt5
        info = mt5.get_symbol_info(symbol)
        if info is None:
            self.log.warning(f"Cannot get symbol info for {symbol}")
            return {}
        entry_price = info.ask if event["direction"] == "BUY" else info.bid

        if not self.risk_manager.check_correlated_exposure(
                symbol, event["direction"], self.storage):
            self.log.debug(f"Correlated exposure blocked {symbol} {event['direction']}")
            return {}

        risk_params = self.risk_manager.calculate_sl_tp(
            symbol, event["direction"], entry_price, confidence, self.dc
        )

        signal = {
            "created_at": datetime.utcnow().isoformat(),
            "symbol": symbol,
            "direction": event["direction"],
            "probability": probability,
            "raw_probability": prob_result.get("raw_probability", probability),
            "ml_probability": prob_result.get("ml_probability", 0),
            "ml_confidence": prob_result.get("ml_confidence", "LOW"),
            "ml_active": prob_result.get("ml_active", False),
            "ml_blend_mode": prob_result.get("ml_blend_mode", "heuristic_only"),
            "confidence": confidence,
            "suggested_price": entry_price,
            "sl": risk_params["sl"],
            "tp": risk_params["tp"],
            "atr_m1": risk_params.get("atr_m1"),
            "atr_m5": risk_params.get("atr_m5"),
            "status": "PENDING",
            "expires_at": (datetime.utcnow() + timedelta(
                seconds=self._expiry_seconds)).isoformat(),
            "risk_percent": risk_params.get("risk_percent"),
            "rr_ratio": risk_params.get("rr_ratio"),
            "scores": prob_result.get("scores", {}),
            "body_atr_ratio": event.get("body_atr_ratio"),
            "range_atr_ratio": event.get("range_atr_ratio"),
            "upper_shadow_atr": event.get("upper_shadow_atr"),
            "lower_shadow_atr": event.get("lower_shadow_atr"),
            "body_ratio": event.get("body_ratio"),
            "remaining_room_atr": event.get("remaining_room_atr"),
            "risk_dist_atr": event.get("risk_dist_atr"),
            "atr": event.get("atr"),
            "event_type": event.get("event_type"),
            "trend": trend.get("trend"),
            "trend_strength": trend.get("strength"),
        }

        signal_id = self.storage.save_signal(signal)
        signal["id"] = signal_id
        self._last_signal_time[symbol] = now
        self._increment_rate(symbol)
        if self.feature_logger:
            self.feature_logger.log_signal(symbol, event["direction"], event,
                                            prob_result, trend, signal, self.dc)
        self.log.info(f"Signal #{signal_id} {symbol} {event['direction']} "
                      f"prob={probability}% conf={confidence} trend={trend.get('trend','?')}")
        return signal

    def expire_pending(self):
        now = datetime.utcnow().isoformat()
        with self.storage._lock, self.storage._connect() as conn:
            conn.execute(
                "UPDATE signals SET status='EXPIRED' "
                "WHERE status='PENDING' AND expires_at<=?",
                (now,)
            )
