"""Confirmación manual de señales desde el dashboard.

- Solo ejecuta si `DASHBOARD_MANUAL_EXECUTION=true`.
- Por defecto solo permite cuentas demo (`DASHBOARD_ALLOW_REAL=false`).
- Cada señal pendiente se reclama atómicamente y solo puede ejecutarse una vez.
- Si el executor falla/rechaza la orden, la señal queda como `failed` con el
  motivo visible en el dashboard.
"""
from __future__ import annotations

import asyncio
import dataclasses
import logging
from typing import Any

from modules.deriv_signal_mapper import DerivContract


def contract_from_dict(data: dict[str, Any]) -> DerivContract:
    """Reconstruye un DerivContract guardado como dict en el estado."""
    if not isinstance(data, dict):
        raise ValueError("contrato ausente o inválido")
    allowed = {f.name for f in dataclasses.fields(DerivContract)}
    values = {k: v for k, v in data.items() if k in allowed}
    required = {
        "symbol", "contract_type", "amount", "duration", "duration_unit",
        "barrier", "stop_barrier", "target_barrier", "entry_spot",
        "risk_amount", "probability", "created_at",
    }
    missing = required - set(values)
    if missing:
        raise ValueError(f"contrato incompleto: faltan {sorted(missing)}")
    values["amount"] = float(values["amount"])
    values["duration"] = int(values["duration"])
    values["barrier"] = float(values["barrier"])
    values["stop_barrier"] = float(values["stop_barrier"])
    values["target_barrier"] = float(values["target_barrier"])
    values["entry_spot"] = float(values["entry_spot"])
    values["risk_amount"] = float(values["risk_amount"])
    values["probability"] = float(values["probability"])
    values["multiplier"] = int(values.get("multiplier", 100))
    values["stop_loss_amount"] = float(values.get("stop_loss_amount", 0.0) or 0.0)
    values["take_profit_amount"] = float(values.get("take_profit_amount", 0.0) or 0.0)
    return DerivContract(**values)


class ManualExecutionManager:
    def __init__(
        self,
        *,
        state: Any,
        executor: Any,
        connector: Any,
        environment: str,
        enabled: bool = False,
        allow_real: bool = False,
        max_open_contracts: int = 1,
        logger: logging.Logger | None = None,
    ) -> None:
        self.state = state
        self.executor = executor
        self.connector = connector
        self.environment = environment
        self.enabled = bool(enabled)
        self.allow_real = bool(allow_real)
        self.max_open_contracts = max(1, int(max_open_contracts))
        self.logger = logger or logging.getLogger("manual_execution")
        self._lock = asyncio.Lock()

    def _real_blocked(self) -> bool:
        return self.environment != "demo" and not self.allow_real

    async def confirm(self, signal_id: str) -> dict[str, Any]:
        if not self.enabled:
            return {
                "ok": False,
                "error": "Ejecución manual deshabilitada (DASHBOARD_MANUAL_EXECUTION=false)",
            }
        if self._real_blocked():
            return {
                "ok": False,
                "error": "Cuenta real bloqueada desde el dashboard (DASHBOARD_ALLOW_REAL=false)",
            }
        if not getattr(self.connector, "account_id", None):
            return {
                "ok": False,
                "error": "Sin cuenta Deriv autenticada; no se puede ejecutar",
            }

        async with self._lock:
            # Evitar carreras con el máximo de contratos abiertos: si ya está
            # lleno, se devuelve error sin reclamar la señal (sigue pendiente
            # hasta que expire o se libere un contrato).
            active = self.executor.list_active()
            if len(active) >= self.max_open_contracts:
                return {
                    "ok": False,
                    "error": (
                        f"Máximo de contratos abiertos alcanzado "
                        f"({len(active)}/{self.max_open_contracts})"
                    ),
                }

            sig, err = self.state.claim_pending(signal_id, actor="dashboard")
            if sig is None:
                return {"ok": False, "error": err or "señal no disponible"}

            try:
                contract = contract_from_dict(sig.get("contract") or {})
            except Exception as exc:  # noqa: BLE001
                self.logger.error("Contrato inválido en señal %s: %s", signal_id, exc)
                result = {"success": False, "error": f"contrato inválido: {exc}"}
                self.state.finish_signal(
                    signal_id, "failed", result=result, detail=str(exc)
                )
                return {"ok": False, "error": str(exc)}

            self.logger.info(
                "Confirmación manual recibida para %s: %s %s prob=%.1f%%",
                signal_id, contract.symbol, contract.contract_type.upper(),
                contract.probability * 100.0,
            )
            try:
                result = await self.executor.execute(contract)
            except Exception as exc:  # noqa: BLE001
                self.logger.exception("Error ejecutando señal manual %s: %s", signal_id, exc)
                result = {"success": False, "error": f"excepción: {exc}"}

            if result.get("success"):
                detail = f"orden {self.environment.upper()} ejecutada"
                self.state.finish_signal(
                    signal_id, "executed", result=result, detail=detail
                )
                self.logger.info(
                    "Orden manual ejecutada: señal=%s contrato=%s",
                    signal_id, result.get("contract_id"),
                )
                try:
                    bal = await self.connector.balance()
                    self.state.update_balance(bal)
                except Exception as exc:  # noqa: BLE001
                    self.logger.warning("No se pudo actualizar saldo: %s", exc)
                self.state.set_active_contracts(self.executor.list_active())
                return {
                    "ok": True,
                    "signal": self.state.get_signal(signal_id),
                    "result": result,
                }

            error = str(result.get("error") or "orden rechazada por Deriv")
            self.state.finish_signal(
                signal_id, "failed", result=result, detail=error
            )
            self.state.set_active_contracts(self.executor.list_active())
            self.logger.warning("Orden manual rechazada/fallida: señal=%s error=%s", signal_id, error)
            return {
                "ok": False,
                "error": error,
                "result": result,
                "signal": self.state.get_signal(signal_id),
            }

    def reject(self, signal_id: str) -> dict[str, Any]:
        sig, err = self.state.reject_signal(signal_id, actor="dashboard")
        if sig is None:
            return {"ok": False, "error": err or "señal no disponible"}
        self.logger.info("Señal %s rechazada manualmente", signal_id)
        return {"ok": True, "signal": sig}
