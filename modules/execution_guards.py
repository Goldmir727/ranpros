"""Guardas previas al envío de órdenes: filling, stops mínimos y expiración.

Este módulo no importa MetaTrader5 a propósito: son comprobaciones puras que
pueden testearse sin terminal. `modules/mt5_connector.py` y `modules/executor.py`
las usan antes de llamar a `order_send`.

Motivo: el 2026-12-16 la primera orden demo fue rechazada con retcode 10030
("Unsupported filling mode") porque se enviaba ORDER_FILLING_RETURN a símbolos
que solo aceptan FOK. Con FOK el bróker habría respondido 10016 ("Invalid
stops"): el SL validado (0.38 x ATR M1) estaba por debajo de la distancia
mínima exigida. Ambas cosas se detectan ahora en local.
"""
from datetime import datetime, timezone
from typing import Any, Optional

# Valores de ENUM_ORDER_TYPE_FILLING de MQL5 (estables, no dependen del paquete).
ORDER_FILLING_FOK = 0
ORDER_FILLING_IOC = 1
ORDER_FILLING_RETURN = 2

# Bits de symbol_info.filling_mode (MQL5 no expone SYMBOL_FILLING_* en Python).
FILLING_FOK_BIT = 1
FILLING_IOC_BIT = 2


def filling_candidates(info: Any) -> list[int]:
    """Modos de filling soportados por el símbolo, en orden de preferencia."""
    modes = int(getattr(info, "filling_mode", 0) or 0)
    candidates: list[int] = []
    if modes & FILLING_FOK_BIT:
        candidates.append(ORDER_FILLING_FOK)
    if modes & FILLING_IOC_BIT:
        candidates.append(ORDER_FILLING_IOC)
    # Sin bits conocidos se deja el comportamiento antiguo como último recurso.
    return candidates or [ORDER_FILLING_RETURN]


def min_stop_distance(info: Any) -> float:
    """Distancia mínima (en precio) que el bróker exige para SL y TP."""
    if info is None:
        return 0.0
    try:
        return (float(info.trade_stops_level) + float(info.spread)) * float(info.point)
    except (AttributeError, TypeError, ValueError):
        return 0.0


def validate_stops(direction: str, price: float, sl: float, tp: float,
                   info: Any) -> tuple[bool, str]:
    """Comprueba geometría y distancia mínima de SL/TP. No envía nada.

    Devuelve (ok, motivo). `info` es un symbol_info de MT5 (o cualquier objeto
    con trade_stops_level, spread y point).
    """
    if info is None:
        return False, "symbol_info no disponible"
    try:
        price_f, sl_f, tp_f = float(price), float(sl), float(tp)
    except (TypeError, ValueError):
        return False, "precio/SL/TP no numéricos"
    if min(price_f, sl_f, tp_f) <= 0:
        return False, "precio/SL/TP no positivos"

    if str(direction).upper() == "BUY":
        if not (sl_f < price_f < tp_f):
            return False, (f"BUY mal formada: SL={sl_f} precio={price_f} TP={tp_f}")
    else:
        if not (tp_f < price_f < sl_f):
            return False, (f"SELL mal formada: TP={tp_f} precio={price_f} SL={sl_f}")

    min_dist = min_stop_distance(info)
    sl_dist = abs(price_f - sl_f)
    tp_dist = abs(tp_f - price_f)
    if sl_dist < min_dist:
        return False, (f"SL a {sl_dist:.4f} del precio y el bróker exige "
                       f">= {min_dist:.4f} (stops_level={info.trade_stops_level} "
                       f"+ spread={info.spread} puntos)")
    if tp_dist < min_dist:
        return False, (f"TP a {tp_dist:.4f} del precio y el bróker exige "
                       f">= {min_dist:.4f}")
    return True, ""


def _parse_deadline(signal: dict) -> Optional[datetime]:
    raw = signal.get("expires_at")
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None


def seconds_until_expiry(signal: dict) -> Optional[float]:
    """Segundos que le quedan a la señal (negativo si ya venció)."""
    deadline = _parse_deadline(signal)
    if deadline is None:
        return None
    now = datetime.now(timezone.utc) if deadline.tzinfo else datetime.utcnow()
    return (deadline - now).total_seconds()


def signal_expired(signal: dict) -> bool:
    """True si la señal ya pasó su `expires_at`."""
    remaining = seconds_until_expiry(signal)
    return remaining is not None and remaining <= 0
