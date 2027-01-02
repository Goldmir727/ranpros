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
from copy import copy
import os
import sys
import time
from dataclasses import asdict
from datetime import datetime, timezone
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
from modules.deriv_signal_mapper import (  # noqa: E402
    SignalMapper,
    VOLATILITY,
    contract_to_log_line,
    estimated_loss_at_stop,
)
from modules.manual_execution import ManualExecutionManager  # noqa: E402
from modules.radar_state import RadarState  # noqa: E402
from modules.web_dashboard import DashboardServer  # noqa: E402
from modules.compatibility_audit import CompatibilityAudit  # noqa: E402
from modules.direction_audit import DirectionAudit  # noqa: E402
from modules.volatility_model import VolatilityModel  # noqa: E402
from modules.volatility_shadow import VolatilityShadow  # noqa: E402
from modules.path_model import PathModel  # noqa: E402
from modules.path_audit import PathAudit  # noqa: E402
from modules.avisador import Journal  # noqa: E402
from modules.avisador_push import FcmWorker  # noqa: E402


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


def _load_symbols(mapper: SignalMapper, *, demo_audit=False) -> list[dict[str, Any]]:
    cfg_path = ROOT / "config" / "radar_symbols.json"
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    entries = list(data.get("symbols", []))
    raw_filter = os.getenv("RADAR_SYMBOLS", "").strip()
    if raw_filter:
        wanted = {s.strip() for s in raw_filter.split(",") if s.strip()}
        entries = [e for e in entries if e["symbol"] in wanted
                   or mapper.symbol_to_deriv(e["symbol"]) in wanted
                   or ("VOLATILITY" in wanted and e["symbol"] in VOLATILITY)]
    result = []
    for e in entries:
        symbol = str(e["symbol"])
        if symbol in VOLATILITY and not demo_audit:
            continue
        if mapper.symbol_to_deriv(symbol) is None:
            logger.warning("Símbolo sin mapeo a Deriv, se omite: %s", symbol)
            continue
        result.append({
            "symbol": symbol,
            "body_atr_threshold": float(e.get("body_atr_threshold", 0.20)),
        })
    return result


async def _volatility_mapper(connector, mapper, entry, direction):
    """Mínimo disponible por contrato; no cambia el multiplicador del resto."""
    now = time.monotonic()
    if now >= entry.get("_refresh_at", 0):
        available = await connector.contracts_for(VOLATILITY[entry["symbol"]])
        choices = {}
        for item in available or []:
            valid = [v for v in item.get("multiplier_range") or []
                     if type(v) is int and v > 0]
            if valid:
                choices[item.get("contract_type")] = min(valid)
        entry["_multipliers"] = choices
        entry["_refresh_at"] = now + (3600 if choices else 60)
    value = entry["_multipliers"].get("MULTUP" if direction == "BUY" else "MULTDOWN")
    if value is None:
        return None
    local = copy(mapper)
    local.multiplier = value
    return local


def _seconds_until_next_scan(offset_seconds: int = 5) -> float:
    now = time.time()
    return max(1.0, 60.0 - (now % 60.0) + offset_seconds)


def _utc_iso(ts: float | None = None) -> str:
    return datetime.fromtimestamp(time.time() if ts is None else float(ts), tz=timezone.utc).isoformat()


def _make_signal_record(
    signal: dict[str, Any],
    contract: Any,
    deriv_symbol: str,
    *,
    status: str,
    detail: str = "",
    expires_at_ts: float | None = None,
) -> dict[str, Any]:
    entry = float(contract.entry_spot)
    return {
        "symbol": signal["symbol"],
        "experiment": signal.get("experiment"),
        "deriv_symbol": deriv_symbol,
        "direction": signal["direction"],
        "probability": float(signal["probability"]),
        "confidence": signal.get("confidence"),
        "body_atr_ratio": signal.get("body_atr_ratio"),
        "sl_source": signal.get("sl_source"),
        "risk_dist_atr": signal.get("risk_dist_atr"),
        "effective_risk_dist_atr": signal.get("effective_risk_dist_atr"),
        "atr_m1": signal.get("atr_m1"),
        "entry": entry,
        "sl": float(contract.stop_barrier),
        "tp": float(contract.target_barrier),
        "sl_distance": abs(entry - float(contract.stop_barrier)),
        "tp_distance": abs(float(contract.target_barrier) - entry),
        "contract": asdict(contract),
        "contract_summary": contract_to_log_line(contract),
        "estimated_loss": estimated_loss_at_stop(contract),
        "status": status,
        "status_detail": detail,
        "expires_at_ts": expires_at_ts,
        "expires_at": _utc_iso(expires_at_ts) if expires_at_ts else None,
        "model_version": signal.get("model_version"),
        "model_sha256": signal.get("model_sha256"),
        "signal_bar_time": signal.get("signal_bar_time"),
    }


async def connect_with_retry(
    connector: DerivConnector,
    retry_seconds: int = 30,
    account_id: str | None = None,
    token: str | None = None,
    environment: str = "demo",
) -> bool:
    """Intenta conectar a Deriv reintentando con backoff fijo.

    - Con token: conexión autenticada vía OTP; si falta account_id, se descubre.
    - Sin token: WebSocket público (solo datos, sin capacidad de operar).

    Mantener el proceso vivo evita que el contenedor entre en crash-loop.
    """
    attempt = 0
    while True:
        attempt += 1
        if token:
            if not account_id:
                account_id = await connector.resolve_account(token, environment)
                if account_id:
                    logger.info("Cuenta %s autodetectada: %s", environment, account_id)
            ok = bool(account_id) and await connector.connect_account(account_id, token, environment)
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
    state: RadarState | None = None,
    manual_execution_enabled: bool = False,
    confirm_ttl_seconds: int = 120,
    compatibility_audit: CompatibilityAudit | None = None,
    direction_audit: DirectionAudit | None = None,
    volatility_shadow: VolatilityShadow | None = None,
    path_audit: PathAudit | None = None,
) -> dict[str, Any]:
    """Escanea los símbolos una vez (vela M1 cerrada) y devuelve un resumen."""
    live = now is None
    now = time.time() if live else float(now)
    end = int(now)
    start = ((end // 60) - int(history_bars)) * 60
    evaluated = 0
    signals = 0
    max_prob = 0.0
    reasons: dict[str, int] = {}
    details: list[dict[str, Any]] = []

    for entry in symbols:
        if not connector.is_connected:
            reasons["connection_lost"] = 1
            break
        symbol = entry["symbol"]
        volatility = symbol in VOLATILITY
        if volatility and (compatibility_audit is None or not connector.account_id
                           or connector.environment != "demo"):
            continue
        deriv_symbol = mapper.symbol_to_deriv(symbol)
        if deriv_symbol is None:
            continue
        try:
            raw = await connector.get_candles(deriv_symbol, start, end, 60)
            if raw is None:
                logger.warning("%s: sin velas de Deriv", deriv_symbol)
                reasons["no_candles"] = reasons.get("no_candles", 0) + 1
                continue
            candles = candles_from_deriv(raw, now=now)
            if not candles:
                logger.warning("%s: sin velas cerradas", deriv_symbol)
                reasons["no_candles"] = reasons.get("no_candles", 0) + 1
                continue
            last_bar = int(candles[-1]["time"])
            if last_bar_by_symbol.get(symbol) == last_bar:
                continue  # ya evaluada esta vela

            if path_audit and compatibility_audit and connector.environment == "demo" and connector.account_id:
                try:
                    path_audit.observe(connector.account_id, symbol, candles, time.time() if live else now)
                except Exception as exc:
                    logger.warning("Trayectos sin evaluación para %s: %s", symbol, type(exc).__name__)
            comparison = None
            if volatility and volatility_shadow is not None:
                try:
                    comparison = volatility_shadow.observe(
                        connector.account_id, symbol, candles, time.time() if live else now)
                except Exception as exc:
                    logger.warning("Volatility v2 sin evaluación para %s: %s", symbol, type(exc).__name__)
            tick = await connector.get_tick(deriv_symbol)
            if tick is None:
                logger.warning("%s: sin tick para entrada", deriv_symbol)
                reasons["no_tick"] = reasons.get("no_tick", 0) + 1
                continue

            diagnostics = evaluate_symbol(
                candles,
                symbol,
                model,
                entry["body_atr_threshold"],
                tick=tick,
                risk_amount=risk_amount,
                now=time.time() if live else now,
                sl_fallback_atr=sl_fallback_atr,
            )
            last_bar_by_symbol[symbol] = last_bar
            if direction_audit and compatibility_audit and connector.environment == "demo" and connector.account_id:
                try:
                    direction_audit.record(connector.account_id, symbol, candles, diagnostics,
                                           model, sl_fallback_atr)
                except Exception as exc:
                    logger.warning("Medición de dirección %s: %s", symbol, type(exc).__name__)
            evaluated += 1
            prob = diagnostics.get("probability")
            if prob is not None:
                max_prob = max(max_prob, float(prob))
            details.append({
                "symbol": symbol,
                "experimental": volatility or diagnostics.get("risk_dist_atr") == 0,
                "shadow": comparison,
                "deriv_symbol": deriv_symbol,
                "probability": prob,
                "reason": diagnostics.get("reason") or "",
                "direction": diagnostics.get("direction"),
                "body_atr_ratio": diagnostics.get("body_atr_ratio"),
                "sl_source": diagnostics.get("sl_source"),
                "atr": diagnostics.get("atr"),
                "time": diagnostics.get("bar_time"),
            })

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

            if compatibility_audit is not None:
                # Observación independiente del cooldown y del límite de posiciones.
                # Esta rama nunca alcanza execute() ni crea señales confirmables.
                observation_mapper = mapper
                if volatility:
                    observation_mapper = await _volatility_mapper(connector, mapper, entry, signal["direction"])
                    if observation_mapper is None:
                        reasons["no_multiplier"] = reasons.get("no_multiplier", 0) + 1
                        details[-1]["reason"] = "no_multiplier"
                        logger.warning("%s: sin multiplicador verificable; se omite la propuesta", symbol)
                        continue
                contract = observation_mapper.map_signal(signal, observation=True)
                if contract is None:
                    reasons["mapper_rejected"] = reasons.get("mapper_rejected", 0) + 1
                    continue
                outcome = await compatibility_audit.observe(
                    signal, contract, connector, executor,
                    getattr(connector, "environment", None) or "unknown",
                )
                if outcome is not None:
                    reasons[outcome] = reasons.get(outcome, 0) + 1
                    logger.info("Compatibilidad %s: %s (sin compra)", symbol, outcome)
                    if state is not None:
                        state.add_signal(_make_signal_record(
                            signal, contract, deriv_symbol, status="safe_mode",
                            detail=f"Observación sin órdenes: {outcome}",
                        ))
                continue

            if signal.get("experiment") or (execute_enabled and signal["confidence"] not in ("MEDIUM", "HIGH")):
                reasons["observation_only"] = reasons.get("observation_only", 0) + 1
                details[-1]["reason"] = "observation_only"
                continue

            if now - last_signal_by_symbol.get(symbol, 0.0) < cooldown_seconds:
                reasons["cooldown"] = reasons.get("cooldown", 0) + 1
                logger.info("%s: señal en cooldown (%ds), omitida", symbol, cooldown_seconds)
                continue
            if (execute_enabled or manual_execution_enabled) and len(executor.list_active()) >= max_open_contracts:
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
            if execute_enabled:
                # Filtrado previo: evitar enviar una orden que Deriv rechazará
                # porque stop_loss/take_profit están por debajo del mínimo del servidor.
                try:
                    limits = await executor.validate_server_limits(contract)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "%s: no se pudieron validar límites de servidor: %s",
                        symbol, exc,
                    )
                    limits = {"ok": True}

                if not limits.get("ok", True):
                    detail = str(limits.get("detail") or "stop/target por debajo del mínimo de Deriv")
                    reasons["server_sl_below_minimum"] = (
                        reasons.get("server_sl_below_minimum", 0) + 1
                    )
                    if state is not None:
                        state.add_signal(_make_signal_record(
                            signal, contract, deriv_symbol,
                            status="rejected", detail=detail,
                        ))
                    logger.warning(
                        "%s: orden automática rechazada antes de enviar (SL/TP bajo mínimo Deriv): %s",
                        symbol, detail,
                    )
                    last_signal_by_symbol[symbol] = now
                    continue

                sig_state = None
                if state is not None:
                    sig_state = state.add_signal(_make_signal_record(
                        signal, contract, deriv_symbol,
                        status="executing", detail="ejecutando automáticamente",
                    ))
                logger.info("Ejecutando contrato: %s", line)
                result = await executor.execute(contract)
                logger.info("Resultado ejecución %s: %s", symbol, result)
                if state is not None:
                    if sig_state is not None:
                        state.finish_signal(
                            sig_state["id"],
                            "executed" if result.get("success") else "failed",
                            result=result,
                            detail=(
                                f"contrato {result.get('contract_id')}"
                                if result.get("success")
                                else str(result.get("error") or "orden rechazada")
                            ),
                        )
                    state.set_active_contracts(executor.list_active())
                if not result.get("success"):
                    continue
            elif manual_execution_enabled and state is not None:
                # Filtrado previo: no encolar como pendiente si Deriv rechazaría
                # el stop/target por estar por debajo del mínimo del servidor.
                try:
                    limits = await executor.validate_server_limits(contract)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "%s: no se pudieron validar límites de servidor: %s",
                        symbol, exc,
                    )
                    limits = {"ok": True}

                if not limits.get("ok", True):
                    detail = str(limits.get("detail") or "stop/target por debajo del mínimo de Deriv")
                    reasons["server_sl_below_minimum"] = (
                        reasons.get("server_sl_below_minimum", 0) + 1
                    )
                    if state is not None:
                        state.add_signal(_make_signal_record(
                            signal, contract, deriv_symbol,
                            status="rejected", detail=detail,
                        ))
                    logger.warning(
                        "%s: señal rechazada antes de encolar (SL/TP bajo mínimo Deriv): %s",
                        symbol, detail,
                    )
                    last_signal_by_symbol[symbol] = now
                    continue

                expires_at_ts = now + max(1, int(confirm_ttl_seconds))
                queued = state.add_signal(_make_signal_record(
                    signal, contract, deriv_symbol,
                    status="pending",
                    detail="esperando confirmación manual",
                    expires_at_ts=expires_at_ts,
                ))
                logger.info(
                    "Señal pendiente de confirmación manual: id=%s caduca_en=%ds contrato: %s",
                    queued["id"], confirm_ttl_seconds, line,
                )
            else:
                if state is not None:
                    state.add_signal(_make_signal_record(
                        signal, contract, deriv_symbol,
                        status="safe_mode", detail="EXECUTE_ENABLED=false",
                    ))
                logger.info("Modo seguro (EXECUTE_ENABLED=false). Contrato: %s", line)
            last_signal_by_symbol[symbol] = now
            signals += 1
        except Exception as exc:  # noqa: BLE001
            logger.exception("Error evaluando %s: %s", symbol, exc)

    if path_audit and compatibility_audit and (not live or time.time() % 60 < 52):
        try:
            await path_audit.verify_ticks(connector, time.time() if live else now)
        except Exception as exc:
            logger.warning("Verificación de spikes pendiente: %s", type(exc).__name__)
    if not connector.is_connected:
        reasons["connection_lost"] = 1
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
        "details": details,
    }


async def main() -> None:
    logger.info("Iniciando RanProS Linux / Deriv...")

    app_id = os.getenv("DERIV_APP_ID", DEFAULT_APP_ID).strip() or DEFAULT_APP_ID
    ws_url = os.getenv("DERIV_WS_URL", WS_URL_PUBLIC)
    execute_enabled = _env_bool("EXECUTE_ENABLED", False)
    compatibility_audit = None
    if _env_bool("COMPATIBILITY_AUDIT_ENABLED", False):
        # Fallar al iniciar si no se puede persistir: nunca continuar operando
        # por accidente cuando el usuario pidió una medición sin órdenes.
        compatibility_audit = CompatibilityAudit(os.getenv(
            "COMPATIBILITY_AUDIT_DB", str(ROOT / "data" / "compatibility.sqlite3")
        ))
        execute_enabled = False
        logger.warning("Medición de compatibilidad activa: compras y confirmaciones bloqueadas")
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

    demo_audit = bool(compatibility_audit and token and environment == "demo")
    symbols = _load_symbols(mapper, demo_audit=demo_audit)
    direction_audit = DirectionAudit(compatibility_audit.path) if demo_audit else None
    path_audit = None
    if demo_audit and _env_bool("PATHS_SHADOW", True):
        try:
            paths_model = PathModel.load(ROOT/"config"/"paths_v1")
            path_audit = PathAudit(compatibility_audit.path, paths_model)
            logger.info("Spikes y trayectos: solo simulación, sha=%s", paths_model.sha[:12])
        except Exception as exc:
            logger.error("Simulación de trayectos desactivada: %s", type(exc).__name__)
    volatility_shadow = None
    if demo_audit and any(e["symbol"] in VOLATILITY for e in symbols) and _env_bool("VOLATILITY_V2_SHADOW", True):
        try:
            v2 = VolatilityModel.load(ROOT / "config" / "volatility_v2")
            volatility_shadow = VolatilityShadow(compatibility_audit.path, v2)
            logger.info("Volatility v2: solo simulación, modelo %s sha=%s", v2.version, v2.sha[:12])
        except Exception as exc:
            logger.error("Simulación Volatility v2 desactivada: %s", type(exc).__name__)
    if not symbols:
        logger.critical("No hay símbolos configurados para el radar")
        raise SystemExit(1)
    logger.info(
        "Símbolos activos: %s",
        ", ".join(f"{e['symbol']} (body>={e['body_atr_threshold']})" for e in symbols),
    )

    connector = DerivConnector(app_id=app_id, ws_url=ws_url)
    retry_seconds = max(1, _env_int("RECONNECT_SECONDS", 30))
    conn_mode = environment if token else "public"

    executor = DerivExecutor(
        connector,
        allow_local_stop_fallback=_env_bool("DERIV_ALLOW_LOCAL_STOP", False),
    )
    risk_amount = _env_float("RISK_AMOUNT_USD", 50.0)
    history_bars = _env_int("HISTORY_BARS", 700)
    cooldown_seconds = _env_int("SIGNAL_COOLDOWN_SECONDS", 300)
    max_open_contracts = max(1, _env_int("MAX_OPEN_CONTRACTS", 1))
    sl_fallback_atr = _env_float("DERIV_SL_FALLBACK_ATR", 0.5)
    if sl_fallback_atr < 0 or sl_fallback_atr != sl_fallback_atr:
        logger.warning("DERIV_SL_FALLBACK_ATR inválido; usando 0.5")
        sl_fallback_atr = 0.5

    # Dashboard web (opcional; requiere DASHBOARD_PASSWORD para arrancar)
    dashboard_enabled = _env_bool("DASHBOARD_ENABLED", True)
    dashboard_host = os.getenv("DASHBOARD_HOST", "0.0.0.0").strip() or "0.0.0.0"
    dashboard_port = _env_int("DASHBOARD_PORT", 8080)
    dashboard_user = os.getenv("DASHBOARD_USER", "admin").strip() or "admin"
    dashboard_password = os.getenv("DASHBOARD_PASSWORD", "")
    manual_execution_enabled = _env_bool("DASHBOARD_MANUAL_EXECUTION", False)
    if compatibility_audit is not None:
        manual_execution_enabled = False
    dashboard_allow_real = _env_bool("DASHBOARD_ALLOW_REAL", False)
    confirm_ttl_seconds = max(10, _env_int("SIGNAL_CONFIRM_TTL_SECONDS", 120))
    cookie_secure = _env_bool("DASHBOARD_COOKIE_SECURE", False)

    if execute_enabled and manual_execution_enabled:
        logger.warning(
            "EXECUTE_ENABLED=true y DASHBOARD_MANUAL_EXECUTION=true: las nuevas "
            "señales se ejecutarán automáticamente; la confirmación manual solo "
            "aplicará a señales pendientes existentes."
        )
    if manual_execution_enabled and not token:
        logger.warning(
            "DASHBOARD_MANUAL_EXECUTION=true sin cuenta Deriv autenticada: "
            "las confirmaciones serán rechazadas hasta configurar DERIV_TOKEN."
        )
    if manual_execution_enabled and environment != "demo" and not dashboard_allow_real:
        logger.warning(
            "DASHBOARD_MANUAL_EXECUTION=true con entorno %s pero "
            "DASHBOARD_ALLOW_REAL=false: las confirmaciones quedarán bloqueadas.",
            environment,
        )

    state = RadarState()
    state.configure(
        model={
            "version": model.version,
            "artifact_version": model.artifact_version,
            "sha256": model.artifact_sha256,
            "threshold": model.threshold,
            "rr": model.rr,
            "horizon_bars": model.horizon_bars,
        },
        symbols=[
            {
                "symbol": entry["symbol"],
                "deriv_symbol": mapper.symbol_to_deriv(entry["symbol"]),
                "body_atr_threshold": entry["body_atr_threshold"],
            }
            for entry in symbols
        ],
        config={
            "environment": environment,
            "execute_enabled": execute_enabled,
            "compatibility_audit_enabled": compatibility_audit is not None,
            "manual_execution_enabled": manual_execution_enabled,
            "allow_real": dashboard_allow_real,
            "risk_amount": risk_amount,
            "history_bars": history_bars,
            "cooldown_seconds": cooldown_seconds,
            "max_open_contracts": max_open_contracts,
            "sl_fallback_atr": sl_fallback_atr,
            "confirm_ttl_seconds": confirm_ttl_seconds,
            "multiplier": mapper.multiplier,
            "min_amount": mapper.min_amount,
            "max_amount": mapper.max_amount,
            "allow_local_stop": executor.allow_local_stop_fallback,
        },
    )
    state.set_connection(
        connected=False,
        mode=conn_mode,
        account_id=account_id if token else None,
        environment=environment,
    )

    manager = ManualExecutionManager(
        state=state,
        executor=executor,
        connector=connector,
        environment=environment,
        enabled=manual_execution_enabled,
        allow_real=dashboard_allow_real,
        max_open_contracts=max_open_contracts,
        logger=logging.getLogger("manual_execution"),
    )

    dashboard: DashboardServer | None = None
    push_worker: FcmWorker | None = None
    if dashboard_enabled:
        journal = (Journal(compatibility_audit.path)
                   if compatibility_audit and environment == "demo" and token else None)
        credentials_file = os.getenv("RANPROS_FCM_SERVICE_ACCOUNT_FILE")
        if journal and credentials_file:
            try:
                push_worker = FcmWorker(journal.path, credentials_file,
                                        lambda: state.snapshot()["connection"])
            except Exception as exc:
                logger.error("Avisador: Firebase no disponible (%s)", type(exc).__name__)
        dashboard = DashboardServer(
            path_audit=path_audit,
            volatility_shadow=volatility_shadow,
            journal=journal,
            push_devices=push_worker.devices if push_worker else None,
            state=state,
            manager=manager,
            loop=asyncio.get_running_loop(),
            host=dashboard_host,
            port=dashboard_port,
            username=dashboard_user,
            password=dashboard_password,
            manual_execution_enabled=manual_execution_enabled,
            allow_real=dashboard_allow_real,
            environment=environment,
            confirm_ttl_seconds=confirm_ttl_seconds,
            force_secure_cookie=cookie_secure,
            logger=logging.getLogger("web_dashboard"),
        )
        if not dashboard.start():
            dashboard = None
            if push_worker:
                push_worker.http.close()
                push_worker = None
        elif push_worker:
            push_worker.thread.start()
    else:
        logger.info("Dashboard web deshabilitado (DASHBOARD_ENABLED=false)")

    logger.info(
        "Modo: %s | riesgo=%s USD | velas=%d | cooldown=%ds | sl_fallback_atr=%.2f | manual=%s",
        "EJECUCIÓN" if execute_enabled else "seguro (sin órdenes)",
        risk_amount, history_bars, cooldown_seconds, sl_fallback_atr,
        "ON" if manual_execution_enabled else "OFF",
    )

    last_bar_by_symbol: dict[str, int] = {}
    last_signal_by_symbol: dict[str, float] = {}

    logger.info("Radar en ejecución. Ctrl+C para detener.")
    try:
        while True:
            state.set_next_scan(None)
            if not connector.is_connected:
                state.set_connection(
                    connected=False, mode=conn_mode,
                    account_id=connector.account_id, environment=environment,
                )
                await connect_with_retry(
                    connector, retry_seconds, account_id=account_id,
                    token=token, environment=environment,
                )
                account_id = connector.account_id
                balance = await connector.balance() if account_id else None
                if connector.is_connected and (not account_id or balance is not None):
                    state.set_connection(
                        connected=True, mode=conn_mode, account_id=account_id,
                        environment=environment, balance=balance,
                    )
                    logger.info("Conexión Deriv lista: %s", account_id or "WebSocket público")
                    if balance is not None:
                        logger.info("Saldo de cuenta %s: %.2f", account_id, balance)
                else:
                    await connector.disconnect()
                    logger.warning("Sesión Deriv no verificada; reintento en %ds", retry_seconds)
                    await asyncio.sleep(retry_seconds)
                    continue
            started = time.perf_counter()
            try:
                result = await scan_once(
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
                    state=state,
                    manual_execution_enabled=manual_execution_enabled,
                    confirm_ttl_seconds=confirm_ttl_seconds,
                    compatibility_audit=compatibility_audit,
                    direction_audit=direction_audit,
                    volatility_shadow=volatility_shadow,
                    path_audit=path_audit,
                )
                state.record_scan(
                    result=result,
                    details=result.get("details"),
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("Error en escaneo, reintentando en el próximo minuto: %s", exc)
            # Refrescar saldo y contratos activos para el dashboard
            if connector.is_connected and connector.account_id:
                try:
                    bal = await connector.balance()
                    if bal is not None:
                        state.update_balance(bal)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("No se pudo refrescar saldo: %s", exc)
            state.set_active_contracts(executor.list_active())
            if not connector.is_connected:
                state.set_connection(
                    connected=False, mode=conn_mode,
                    account_id=connector.account_id, environment=environment,
                )
                logger.warning("Conexión Deriv perdida; reconexión en %ds", retry_seconds)
                await asyncio.sleep(retry_seconds)
                continue
            wait_seconds = _seconds_until_next_scan()
            state.set_next_scan(time.time() + wait_seconds)
            await asyncio.sleep(wait_seconds)
    except (asyncio.CancelledError, KeyboardInterrupt):
        pass
    finally:
        if push_worker is not None:
            push_worker.halt.set()
        if dashboard is not None:
            dashboard.stop()
            logger.info("Dashboard web detenido")
        if connector.account_id:
            state.set_connection(
                connected=False,
                mode=conn_mode,
                account_id=connector.account_id,
                environment=environment,
            )
        await connector.disconnect()
        logger.info("Desconectado de Deriv")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
