#!/usr/bin/env python3
"""Punto de entrada del radar en Linux (Deriv).

Diseñado para ejecutarse en un contenedor Docker gestionado por Coolify.
Lee la configuración de variables de entorno (con valores por defecto).

Ejecutar localmente:
    python scripts/run_deriv_radar.py

En Coolify se ejecuta automáticamente al desplegar el contenedor.

Modos:
- EXECUTE_ENABLED=false (por defecto): solo conecta, mapea y registra en log.
  NO envía ninguna orden a Deriv.
- EXECUTE_ENABLED=true: permite enviar contratos (requiere API token válido).
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from modules.deriv_connector import DerivConnector, WS_URL_PUBLIC  # noqa: E402
from modules.deriv_executor import DerivExecutor  # noqa: E402
from modules.deriv_signal_mapper import SignalMapper, contract_to_log_line  # noqa: E402


logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)
logger = logging.getLogger("run_deriv_radar")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on", "si", "sí")


async def connect_with_retry(
    connector: DerivConnector,
    retry_seconds: int = 30,
    account_id: str | None = None,
    token: str | None = None,
    environment: str = "demo",
) -> bool:
    """Intenta conectar a Deriv reintentando con backoff fijo.

    - Si hay account_id + token: conexión autenticada (OTP) demo/real.
    - Si no: WebSocket público (solo datos, sin capacidad de operar).

    Mantener el proceso vivo evita que el contenedor entre en crash-loop.
    """
    attempt = 0
    while True:
        attempt += 1
        if account_id and token:
            ok = await connector.connect_account(account_id, token, environment)
        else:
            ok = await connector.connect()
        if ok:
            return True
        logger.error(
            "No se pudo conectar a Deriv (intento %d). Reintento en %ds...",
            attempt,
            retry_seconds,
        )
        await asyncio.sleep(retry_seconds)


async def main() -> None:
    logger.info("Iniciando RanProS Linux / Deriv...")

    app_id = _env_int("DERIV_APP_ID", 1089)
    ws_url = os.getenv("DERIV_WS_URL", WS_URL_PUBLIC)
    execute_enabled = _env_bool("EXECUTE_ENABLED", False)
    account_id = os.getenv("DERIV_ACCOUNT_ID", "").strip() or None
    token = os.getenv("DERIV_TOKEN", "").strip() or None
    environment = os.getenv("DERIV_ENVIRONMENT", "demo").strip().lower()

    connector = DerivConnector(app_id=app_id, ws_url=ws_url)

    await connect_with_retry(
        connector,
        _env_int("RECONNECT_SECONDS", 30),
        account_id=account_id,
        token=token,
        environment=environment,
    )
    logger.info(
        "Conectado a Deriv (%s)",
        f"cuenta {account_id} [{environment}]" if account_id and token else "WebSocket público",
    )

    executor = DerivExecutor(connector)
    mapper = SignalMapper(
        min_probability=_env_float("MIN_PROBABILITY", 0.29),
        max_amount=_env_float("MAX_AMOUNT", 100.0),
        min_amount=_env_float("MIN_AMOUNT", 0.35),
        default_duration_minutes=_env_int("DEFAULT_DURATION_MINUTES", 60),
        multiplier=_env_int("DERIV_MULTIPLIER", 100),
    )

    # Señal de ejemplo para validar la tubería señal -> contrato.
    # Se reemplazará por las señales reales del modelo causal.
    ejemplo_signal = {
        "symbol": "Crash 500 Index",
        "direction": "BUY",
        "suggested_price": 3027.503,
        "sl": 3027.334,
        "tp": 3027.7565,
        "probability": 0.395,
        "confidence": "LOW",
        "risk_amount": 50.0,
        "horizon": 60,
    }

    contract = mapper.map_signal(ejemplo_signal)
    if contract is None:
        logger.warning("Señal de ejemplo rechazada por el mapper")
    elif not execute_enabled:
        logger.info(
            "Modo seguro (EXECUTE_ENABLED=false). Contrato calculado: %s",
            contract_to_log_line(contract),
        )
    else:
        logger.info("Señal mapeada: %s", contract_to_log_line(contract))
        result = await executor.execute(contract)
        logger.info("Resultado ejecución: %s", result)

    logger.info("Radar en ejecución. Ctrl+C para detener.")
    try:
        while True:
            await asyncio.sleep(60)
    except (asyncio.CancelledError, KeyboardInterrupt):
        pass
    finally:
        await connector.disconnect()
        logger.info("Desconectado de Deriv")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
