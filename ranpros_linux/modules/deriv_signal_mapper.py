"""Traducción de señales del modelo causal a contratos Deriv.

Este módulo es puro Python (no depende de MetaTrader5) y puede usarse en
Linux sin problemas. Mapea una señal del estilo MT5 (BUY/SELL con SL/TP)
a un contrato Deriv (call/put con barrera, duración y monto).

Véase ranpros_linux/spec_senal_a_contrato.md para la especificación completa.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

# Mapeo de símbolos MT5 -> identificadores de Deriv (synthetic indices)
# Nota (API Options v1, 2026): Boom/Crash 300 pasaron a llamarse BOOM300N / CRASH300N
SYMBOL_MAP_DERIV: dict[str, str] = {
    "Boom 500 Index": "BOOM500",
    "Boom 1000 Index": "BOOM1000",
    "Crash 500 Index": "CRASH500",
    "Crash 1000 Index": "CRASH1000",
    "Boom 300 Index": "BOOM300N",
    "Crash 300 Index": "CRASH300N",
}

# En la API v1 los índices Boom/Crash solo ofrecen ACCU, MULTUP y MULTDOWN.
# Los binarios CALL/PUT solo existen en índices de volatilidad (R_*, 1HZ*).
MULTIPLIER_ONLY_PREFIXES = ("BOOM", "CRASH")

# Multiplicador por defecto para contratos MULTUP/MULTDOWN (rango 100-400)
DEFAULT_MULTIPLIER = 100

# Umbral validado del modelo causal
MIN_PROBABILITY = 0.29

# Monto máximo por contrato (protección contra errores de cálculo)
MAX_AMOUNT_DEFAULT = 100.0
MIN_AMOUNT_DEFAULT = 1.0  # mínimo real de Deriv v1: stake >= 1.00 USD


@dataclass
class DerivContract:
    """Contrato Deriv listo para enviar a la API WebSocket."""

    symbol: str            # ej. "CRASH500"
    contract_type: str     # "call" | "put"
    amount: float          # monto de apuesta en USD
    duration: int          # duración en segundos (o ticks según duration_unit)
    duration_unit: str     # "s" | "m" | "t"
    barrier: float         # barrera de referencia (suggested_price)
    stop_barrier: float    # nivel de stop (sl) - monitoreado por el executor
    target_barrier: float  # nivel de objetivo (tp)
    entry_spot: float      # precio de entrada sugerido
    risk_amount: float     # monto en dólares que se arriesga
    probability: float     # P(win) del modelo
    created_at: str        # ISO UTC
    currency: str = "USD"  # divisa de la cuenta/apuesta
    multiplier: int = DEFAULT_MULTIPLIER  # solo MULTUP/MULTDOWN
    stop_loss_amount: float = 0.0    # USD de pérdida para stop en servidor (mult)
    take_profit_amount: float = 0.0  # USD de ganancia para target en servidor (mult)

    @property
    def is_long(self) -> bool:
        return self.contract_type in ("call", "multup")

    def to_api_dict(self) -> dict[str, Any]:
        """Devuelve el diccionario listo para la propuesta de Deriv (API v1).

        - `underlying_symbol` (no `symbol`) es el campo que espera la API v1.
        - `contract_type` va en MAYÚSCULAS ("CALL"/"PUT"/"MULTUP"/"MULTDOWN").
        - `basis: "stake"` indica que `amount` es el importe arriesgado.
        - MULTUP/MULTDOWN no llevan duración; CALL/PUT sí.
        - No se envía `barrier`: el SL/TP se gestiona en el executor.
        """
        payload: dict[str, Any] = {
            "proposal": 1,
            "underlying_symbol": self.symbol,
            "contract_type": self.contract_type.upper(),
            "amount": round(self.amount, 2),
            "basis": "stake",
            "currency": self.currency,
        }
        if self.contract_type.startswith("mult"):
            payload["multiplier"] = int(self.multiplier)
            # SL/TP en el servidor (en USD de P/L) para MULTUP/MULTDOWN.
            if self.stop_loss_amount > 0 and self.take_profit_amount > 0:
                payload["limit_order"] = {
                    "stop_loss": round(self.stop_loss_amount, 2),
                    "take_profit": round(self.take_profit_amount, 2),
                }
        else:
            payload["duration"] = self.duration
            payload["duration_unit"] = self.duration_unit
        return payload


class SignalMapper:
    """Convierte señales del modelo causal en contratos Deriv."""

    def __init__(
        self,
        min_probability: float = MIN_PROBABILITY,
        max_amount: float = MAX_AMOUNT_DEFAULT,
        min_amount: float = MIN_AMOUNT_DEFAULT,
        default_duration_minutes: int = 60,
        multiplier: int = DEFAULT_MULTIPLIER,
        use_server_sl: bool = True,
    ):
        self.min_probability = min_probability
        self.max_amount = max_amount
        self.min_amount = min_amount
        self.default_duration_minutes = default_duration_minutes
        self.multiplier = multiplier
        self.use_server_sl = use_server_sl

    def symbol_to_deriv(self, symbol_mt5: str) -> Optional[str]:
        """Devuelve el identificador de Deriv para un símbolo MT5."""
        return SYMBOL_MAP_DERIV.get(symbol_mt5)

    def size_stake(
        self,
        risk_amount: float,
        entry: float,
        sl_distance: float,
        is_multiplier: bool,
    ) -> float:
        """Calcula el stake en USD.

        - MULTUP/MULTDOWN: la pérdida al tocar SL es aproximadamente
          `stake * multiplier * (sl_distance / entry)`, por lo que
          `stake = risk_amount / (multiplier * sl_distance / entry)`.
        - CALL/PUT binario: la pérdida máxima es el stake completo,
          por lo que `stake = risk_amount`.
        El resultado se limita a [min_amount, max_amount].
        """
        if is_multiplier:
            risk_per_stake = self.multiplier * sl_distance / entry if entry > 0 else 0.0
            amount = risk_amount / risk_per_stake if risk_per_stake > 0 else self.min_amount
        else:
            amount = risk_amount
        return round(max(self.min_amount, min(self.max_amount, amount)), 2)

    def map_signal(self, signal: dict[str, Any]) -> Optional[DerivContract]:
        """Traduce una señal del modelo a un DerivContract.

        Devuelve None si la señal no cumple las reglas de seguridad
        (probabilidad baja, geometría inválida, símbolo desconocido, etc.).
        """
        # 1. Filtro de probabilidad
        probability = float(signal.get("probability", 0.0))
        if probability < self.min_probability:
            return None

        # 2. Símbolo conocido
        symbol_mt5 = signal.get("symbol", "")
        symbol_deriv = self.symbol_to_deriv(symbol_mt5)
        if symbol_deriv is None:
            return None

        # 3. Dirección válida
        direction = str(signal.get("direction", "")).upper()
        if direction not in ("BUY", "SELL"):
            return None

        # 4. Precios válidos y geometría coherente
        try:
            entry = float(signal["suggested_price"])
            sl = float(signal["sl"])
            tp = float(signal["tp"])
        except (KeyError, TypeError, ValueError):
            return None

        if entry <= 0 or sl <= 0 or tp <= 0:
            return None

        if direction == "BUY":
            if not (sl < entry < tp):
                return None
            long_side = True
        else:  # SELL
            if not (tp < entry < sl):
                return None
            long_side = False

        # Producto según el símbolo:
        # - Boom/Crash: solo MULTUP (alcista) / MULTDOWN (bajista), sin duración.
        # - Índices de volatilidad: CALL / PUT binario con duración.
        if symbol_deriv.startswith(MULTIPLIER_ONLY_PREFIXES):
            contract_type = "multup" if long_side else "multdown"
        else:
            contract_type = "call" if long_side else "put"

        # 5. Duración
        horizon = int(signal.get("horizon", self.default_duration_minutes))
        duration = max(1, horizon * 60)  # M1 -> segundos

        # 6. Monto (stake) para que la pérdida al tocar SL se aproxime a risk_amount
        risk_amount = float(signal.get("risk_amount", 50.0))
        sl_distance = abs(entry - sl)
        is_multiplier = contract_type.startswith("mult")
        amount = self.size_stake(
            risk_amount=risk_amount,
            entry=entry,
            sl_distance=sl_distance,
            is_multiplier=is_multiplier,
        )

        stop_loss_amount = 0.0
        take_profit_amount = 0.0
        if is_multiplier and self.use_server_sl and entry > 0:
            tp_distance = abs(tp - entry)
            stop_loss_amount = round(amount * self.multiplier * sl_distance / entry, 2)
            take_profit_amount = round(amount * self.multiplier * tp_distance / entry, 2)

        return DerivContract(
            symbol=symbol_deriv,
            contract_type=contract_type,
            amount=amount,
            duration=duration,
            duration_unit="s",
            barrier=round(entry, 3),
            stop_barrier=round(sl, 3),
            target_barrier=round(tp, 3),
            entry_spot=round(entry, 3),
            risk_amount=risk_amount,
            probability=probability,
            created_at=datetime.now(timezone.utc).isoformat(),
            multiplier=self.multiplier,
            stop_loss_amount=stop_loss_amount,
            take_profit_amount=take_profit_amount,
        )


def estimated_loss_at_stop(contract: DerivContract) -> float:
    """Pérdida estimada (USD) si el precio toca el stop (sin comisiones)."""
    if contract.stop_loss_amount > 0:
        return contract.stop_loss_amount
    entry = contract.entry_spot or contract.barrier
    sl_dist = abs(entry - contract.stop_barrier)
    if entry <= 0:
        return 0.0
    if contract.contract_type.startswith("mult"):
        return contract.amount * contract.multiplier * sl_dist / entry
    return contract.amount


def contract_to_log_line(contract: DerivContract) -> str:
    """Línea legible para logs de contrato Deriv."""
    loss = estimated_loss_at_stop(contract)
    if contract.contract_type.startswith("mult"):
        return (
            f"{contract.symbol} {contract.contract_type.upper()} "
            f"stake={contract.amount} mult={contract.multiplier}x "
            f"entry={contract.entry_spot} sl={contract.stop_barrier} "
            f"tp={contract.target_barrier} server_sl={contract.stop_loss_amount} "
            f"server_tp={contract.take_profit_amount} loss_at_sl~{loss:.2f} USD "
            f"prob={contract.probability:.1%}"
        )
    return (
        f"{contract.symbol} {contract.contract_type.upper()} "
        f"stake={contract.amount} entry={contract.entry_spot} "
        f"sl={contract.stop_barrier} tp={contract.target_barrier} "
        f"duration={contract.duration}s loss_at_sl~{loss:.2f} USD "
        f"prob={contract.probability:.1%}"
    )
