#!/usr/bin/env python3
"""Punto de entrada del radar en Linux (Deriv) con el modelo causal real.

Diseñado para ejecutarse en un contenedor Docker gestionado por Coolify.
Lee la configuración de variables de entorno (con valores por defecto).

Ejecutar localmente:
    python scripts/run_deriv_radar.py

En Coolify se ejecuta automáticamente al desplegar el contenedor.

Cada minuto (vela M1 cerrada):
1. Descarga velas M1 de Deriv para los símbolos activos.
2. Construye las 30 features OHLC causales (`canonical_features`).
3. Predice P(WIN) con `logistic_causal_v1` (umbral validado 0.29).
4. Mapea la señal a contrato Deriv (MULTUP/MULTDOWN en Boom/Crash).

Modos:
- EXECUTE_ENABLED=false (por defecto): solo registra señales/contratos en log.
  NO envía ninguna orden a Deriv.
- EXECUTE_ENABLED=true: requiere DERIV_TOKEN (cuenta demo/real) y envía
  contratos según la señal.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from modules.causal_model import CausalModel  # noqa: E402
from modules.causal_signal_engine import candles_from_deriv, evaluate_symbol  # noqa: E402
from modules.deriv_connector import (  # noqa: E402
    DEFAULT_APP_ID,
    DerivConnector,
    WS_URL_PUBLIC,
)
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


def _load_symbols(mapper: SignalMapper) -> list[dict[str, Any]]:
    cfg_path = ROOT / "config" / "radar_symbols.json"
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    entries = list(data.get("symbols", []))
    raw_filter = os.getenv("RADAR_SYMBOLS", "").strip()
    if raw_filter:
        wanted = {s.strip() for s in raw_filter.split(",") if s.strip()}
        entries = [e for e in entries if e["symbol"] in wanted]
    result = []
    for e in entries:
        symbol = str(e["symbol"])
        if mapper.symbol_to_deriv(symbol) is None:
            logger.warning("Símbolo sin mapeo a Deriv, se omite: %s", symbol)
            continue
        result.append({
            "symbol": symbol,
            "body_atr_threshold": float(e.get("body_atr_threshold", 0.20)),
        })
    return result


def _seconds_until_next_scan(offset_seconds: int = 5) -> float:
    now = time.time()
    return max(1.0, 60.0 - (now % 60.0) + offset_seconds)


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


async def scan_once(
    connector: DerivConnector,
    executor: DerivExecutor,
    mapper: SignalMapper,
    model: CausalModel,
    symbols: list[dict[str, Any]],
    *,
    execute_enabled: bool,
    risk_amount: float,
    history_bars: int,
    cooldown_seconds: int,
    max_open_contracts: int,
    last_bar_by_symbol: dict[str, int],
    last_signal_by_symbol: dict[str, float],
    now: float | None = None,
    sl_fallback_atr: float = 0.0,
) -> dict[str, Any]:
    """Escanea los símbolos una vez (vela M1 cerrada) y devuelve un resumen."""
    now = time.time() if now is None else float(now)
    end = int(now)
    start = ((end // 60) - int(history_bars)) * 60
    evaluated = 0
    signals = 0
    max_prob = 0.0
    reasons: dict[str, int] = {}

    for entry in symbols:
        symbol = entry["symbol"]
        deriv_symbol = mapper.symbol_to_deriv(symbol)
        if deriv_symbol is None:
            continue
        try:
            raw = await connector.get_candles(deriv_symbol, start, end, 60)
            if raw is None:
                logger.warning("%s: sin velas de Deriv", deriv_symbol)
                continue
            candles = candles_from_deriv(raw, now=now)
            if not candles:
                logger.warning("%s: sin velas cerradas", deriv_symbol)
                continue
            last_bar = int(candles[-1]["time"])
            if last_bar_by_symbol.get(symbol) == last_bar:
                continue  # ya evaluada esta vela

            tick = await connector.get_tick(deriv_symbol)
            if tick is None:
                logger.warning("%s: sin tick para entrada", deriv_symbol)
                continue

            diagnostics = evaluate_symbol(
                candles,
                symbol,
                model,
                entry["body_atr_threshold"],
                tick=tick,
                risk_amount=risk_amount,
                now=now,
                sl_fallback_atr=sl_fallback_atr,
            )
            last_bar_by_symbol[symbol] = last_bar
            evaluated += 1
            prob = diagnostics.get("probability")
            if prob is not None:
                max_prob = max(max_prob, float(prob))

            signal = diagnostics.get("signal")
            if signal is None:
                reason = str(diagnostics.get("reason") or "unknown")
                reasons[reason] = reasons.get(reason, 0) + 1
                logger.debug(
                    "%s (%s) sin señal: %s prob=%s",
                    symbol, deriv_symbol, reason, prob,
                )
                continue

            logger.info(
                "Señal causal %s (%s): %s prob=%.1f%% conf=%s body=%.3f "
                "sl_src=%s sl_atr=%.3f model=%s sha=%s",
                symbol, deriv_symbol, signal["direction"],
                signal["probability"] * 100.0, signal["confidence"],
                signal["body_atr_ratio"], signal["sl_source"],
                signal["effective_risk_dist_atr"],
                signal["model_version"],
                signal["model_sha256"][:12],
            )

            if now - last_signal_by_symbol.get(symbol, 0.0) < cooldown_seconds:
                logger.info("%s: señal en cooldown (%ds), omitida", symbol, cooldown_seconds)
                continue
            if execute_enabled and len(executor.list_active()) >= max_open_contracts:
                logger.warning(
                    "%s: máximo de contratos abiertos alcanzado (%d), señal omitida",
                    symbol, max_open_contracts,
                )
                continue

            contract = mapper.map_signal(signal)
            if contract is None:
                logger.warning("%s: el mapper rechazó la señal", symbol)
                continue

            line = contract_to_log_line(contract)
            if not execute_enabled:
                logger.info("Modo seguro (EXECUTE_ENABLED=false). Contrato: %s", line)
            else:
                logger.info("Ejecutando contrato: %s", line)
                result = await executor.execute(contract)
                logger.info("Resultado ejecución %s: %s", symbol, result)
                if not result.get("success"):
                    continue
            last_signal_by_symbol[symbol] = now
            signals += 1
        except Exception as exc:  # noqa: BLE001
            logger.exception("Error evaluando %s: %s", symbol, exc)

    reason_text = ", ".join(f"{k}={v}" for k, v in sorted(reasons.items())) or "ninguno"
    logger.info(
        "Escaneo M1: %d símbolos evaluados, %d señales, prob_max=%s, motivos=[%s]",
        evaluated, signals, f"{max_prob:.1%}" if evaluated else "n/a", reason_text,
    )
    return {
        "evaluated": evaluated,
        "signals": signals,
        "max_probability": max_prob,
        "reasons": reasons,
    }


async def main() -> None:
    logger.info("Iniciando RanProS Linux / Deriv...")

    app_id = os.getenv("DERIV_APP_ID", DEFAULT_APP_ID).strip() or DEFAULT_APP_ID
    ws_url = os.getenv("DERIV_WS_URL", WS_URL_PUBLIC)
    execute_enabled = _env_bool("EXECUTE_ENABLED", False)
    account_id = os.getenv("DERIV_ACCOUNT_ID", "").strip() or None
    token = os.getenv("DERIV_TOKEN", "").strip() or None
    environment = os.getenv("DERIV_ENVIRONMENT", "demo").strip().lower()
    if environment not in ("demo", "real"):
        logger.warning("DERIV_ENVIRONMENT=%s inválido; usando 'demo'", environment)
        environment = "demo"

    if execute_enabled and not token:
        logger.error(
            "EXECUTE_ENABLED=true requiere DERIV_TOKEN (cuenta demo/real). "
            "Se fuerza modo seguro."
        )
        execute_enabled = False

    # Cargar y verificar el modelo causal (SHA-256, features, umbral 0.29)
    manifest_path = ROOT / "config" / "model_manifest.json"
    try:
        model = CausalModel.from_files(manifest_path)
    except Exception as exc:  # noqa: BLE001
        logger.critical("No se pudo cargar el modelo causal: %s", exc)
        raise SystemExit(1) from exc
    logger.info(
        "Modelo causal cargado: %s sha256=%s umbral=%.2f rr=%.2f horizon=%d",
        model.version, model.artifact_sha256[:12], model.threshold,
        model.rr, model.horizon_bars,
    )

    mapper = SignalMapper(
        min_probability=_env_float("MIN_PROBABILITY", 0.29),
        max_amount=_env_float("MAX_AMOUNT", 100.0),
        min_amount=_env_float("MIN_AMOUNT", 1.0),
        default_duration_minutes=_env_int("DEFAULT_DURATION_MINUTES", 60),
        multiplier=_env_int("DERIV_MULTIPLIER", 100),
        use_server_sl=_env_bool("DERIV_USE_SERVER_SL", True),
    )
    if abs(mapper.min_probability - model.threshold) > 1e-9:
        logger.warning(
            "MIN_PROBABILITY=%.3f difiere del umbral validado del modelo %.3f; "
            "se usa el umbral validado del modelo.",
            mapper.min_probability, model.threshold,
        )
        mapper.min_probability = model.threshold

    symbols = _load_symbols(mapper)
    if not symbols:
        logger.critical("No hay símbolos configurados para el radar")
        raise SystemExit(1)
    logger.info(
        "Símbolos activos: %s",
        ", ".join(f"{e['symbol']} (body>={e['body_atr_threshold']})" for e in symbols),
    )

    connector = DerivConnector(app_id=app_id, ws_url=ws_url)

    # Si hay token pero no account_id, se autodescubre la cuenta demo/real.
    if token and not account_id:
        logger.info("Autodescubriendo cuenta Deriv con Deriv-App-ID=%s", app_id)
        account_id = await connector.resolve_account(token, environment)
        if account_id:
            logger.info("Cuenta %s autodetectada: %s", environment, account_id)
        else:
            logger.error(
                "DERIV_TOKEN presente pero no se encontraron cuentas %s activas",
                environment,
            )

    await connect_with_retry(
        connector,
        _env_int("RECONNECT_SECONDS", 30),
        account_id=account_id,
        token=token,
        environment=environment,
    )
    logger.info(
        "Conectado a Deriv (%s)",
        f"cuenta {account_id} [{environment}]" if connector.account_id else "WebSocket público",
    )
    if connector.account_id:
        bal = await connector.balance()
        if bal is not None:
            logger.info("Saldo de cuenta %s: %.2f", connector.account_id, bal)

    executor = DerivExecutor(
        connector,
        allow_local_stop_fallback=_env_bool("DERIV_ALLOW_LOCAL_STOP", False),
    )
    risk_amount = _env_float("RISK_AMOUNT_USD", 50.0)
    history_bars = _env_int("HISTORY_BARS", 700)
    cooldown_seconds = _env_int("SIGNAL_COOLDOWN_SECONDS", 300)
    max_open_contracts = _env_int("MAX_OPEN_CONTRACTS", 1)
    sl_fallback_atr = _env_float("DERIV_SL_FALLBACK_ATR", 0.5)
    if sl_fallback_atr < 0 or sl_fallback_atr != sl_fallback_atr:
        logger.warning("DERIV_SL_FALLBACK_ATR inválido; usando 0.5")
        sl_fallback_atr = 0.5
    logger.info(
        "Modo: %s | riesgo=%s USD | velas=%d | cooldown=%ds | sl_fallback_atr=%.2f",
        "EJECUCIÓN" if execute_enabled else "seguro (sin órdenes)",
        risk_amount, history_bars, cooldown_seconds, sl_fallback_atr,
    )

    last_bar_by_symbol: dict[str, int] = {}
    last_signal_by_symbol: dict[str, float] = {}

    logger.info("Radar en ejecución. Ctrl+C para detener.")
    try:
        while True:
            try:
                await scan_once(
                    connector,
                    executor,
                    mapper,
                    model,
                    symbols,
                    execute_enabled=execute_enabled,
                    risk_amount=risk_amount,
                    history_bars=history_bars,
                    cooldown_seconds=cooldown_seconds,
                    max_open_contracts=max_open_contracts,
                    last_bar_by_symbol=last_bar_by_symbol,
                    last_signal_by_symbol=last_signal_by_symbol,
                    sl_fallback_atr=sl_fallback_atr,
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("Error en escaneo, reintentando en el próximo minuto: %s", exc)
            await asyncio.sleep(_seconds_until_next_scan())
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
