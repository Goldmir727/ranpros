"""Ejecutor de órdenes para Deriv.

Recibe un DerivContract (producido por SignalMapper) y lo envía a Deriv vía
WebSocket. Incluye monitoreo de stop (SL) y objetivo (TP) ya que Deriv no
tiene stop automático del broker.

Diseñado para ser ejecutado con asyncio en Linux.
"""
from __future__ import annotations

import asyncio
import logging
import math
import os
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any, Optional

from modules.deriv_connector import DerivConnector
from modules.deriv_signal_mapper import DerivContract


class DerivExecutor:
    """Ejecuta contratos en Deriv y gestiona stop/objetivo."""

    def __init__(
        self,
        connector: DerivConnector,
        storage: Optional[Any] = None,
        allow_local_stop_fallback: bool = False,
    ):
        self.connector = connector
        self.storage = storage
        self.allow_local_stop_fallback = allow_local_stop_fallback
        self.logger = logging.getLogger("deriv_executor")
        self._active_contracts: dict[str, dict[str, Any]] = {}
        self._stop_monitor_task: Optional[asyncio.Task[None]] = None
        self._exec_lock = asyncio.Lock()

    async def validate_server_limits(self, contract: DerivContract) -> dict[str, Any]:
        """Valida si stop_loss/take_profit cumplen los mínimos de Deriv sin enviar orden.

        Devuelve un dict con:
        - ok: bool, True si cumple ambos mínimos (o no aplica limit_order).
        - sl_min, tp_min: mínimos reportados por Deriv (0.0 si no aplica).
        - sl_amount, tp_amount: valores del contrato.
        - detail: texto legible con el resultado.
        """
        result: dict[str, Any] = {
            "ok": True,
            "verified": False,
            "sl_min": 0.0,
            "tp_min": 0.0,
            "sl_amount": float(contract.stop_loss_amount),
            "tp_amount": float(contract.take_profit_amount),
            "detail": "",
        }
        request = contract.to_api_dict()
        if "limit_order" not in request:
            result["detail"] = "sin limit_order; validación no aplicable"
            return result

        base_request = {k: v for k, v in request.items() if k != "limit_order"}
        try:
            base_proposal = await self.connector.proposal(base_request)
        except Exception as exc:  # noqa: BLE001
            result["ok"] = False
            result["detail"] = f"no se pudo validar (proposal falló: {exc})"
            return result

        if base_proposal is None:
            result["ok"] = False
            result["detail"] = "proposal rechazada por Deriv"
            return result

        validation = base_proposal.get("validation_params") or {}
        try:
            minima = [float(validation[name]["min"]) for name in ("stop_loss", "take_profit")]
            if not all(math.isfinite(value) and value >= 0 for value in minima):
                raise ValueError("mínimos inválidos")
        except (KeyError, TypeError, ValueError):
            result["ok"] = False
            result["detail"] = "mínimos de Deriv ausentes o inválidos; no verificable"
            return result
        result["verified"] = True
        sl_min = float((validation.get("stop_loss") or {}).get("min", 0.0) or 0.0)
        tp_min = float((validation.get("take_profit") or {}).get("min", 0.0) or 0.0)
        result["sl_min"] = sl_min
        result["tp_min"] = tp_min

        sl_ok = contract.stop_loss_amount >= sl_min
        tp_ok = contract.take_profit_amount >= tp_min
        result["ok"] = bool(sl_ok and tp_ok)

        if not result["ok"]:
            result["detail"] = (
                f"server stop/target below Deriv minimum: "
                f"stop_loss={contract.stop_loss_amount} (min {sl_min}), "
                f"take_profit={contract.take_profit_amount} (min {tp_min})"
            )
        else:
            result["detail"] = "límites de servidor dentro del mínimo de Deriv"
        return result

    async def execute(self, contract: DerivContract) -> dict[str, Any]:
        """Abre un contrato en Deriv (serializado con otras ejecuciones)."""
        if contract.symbol.startswith(("R_", "1HZ")):
            return {"success": False, "error": "Volatility: solo medición experimental"}
        async with self._exec_lock:
            return await self._execute_unlocked(contract)

    async def _execute_unlocked(self, contract: DerivContract) -> dict[str, Any]:
        """Abre un contrato en Deriv.

        Flujo:
        1. Pide proposal a Deriv.
        2. Compra el contrato.
        3. Registra el contrato activo para monitoreo de SL/TP.
        """
        if not self.connector.is_connected:
            return {"success": False, "error": "WebSocket Deriv desconectado"}

        if getattr(self.connector, "account_id", None) is None:
            return {
                "success": False,
                "error": "not authenticated: configure DERIV_TOKEN (demo/real account) to trade",
            }

        request = contract.to_api_dict()
        uses_server_sl = "limit_order" in request

        # Deriv exige mínimos para stop_loss/take_profit (en USD) que dependen
        # del símbolo y del stake. Si el SL del modelo es más ajustado que el
        # mínimo, el servidor rechazaría el limit_order. Consultamos primero
        # sin limit_order para leer validation_params antes de comprar.
        if uses_server_sl:
            base_request = {k: v for k, v in request.items() if k != "limit_order"}
            base_proposal = await self.connector.proposal(base_request)
            if base_proposal is None:
                return {"success": False, "error": "proposal rejected"}
            validation = base_proposal.get("validation_params") or {}
            sl_min = float((validation.get("stop_loss") or {}).get("min", 0.0) or 0.0)
            tp_min = float((validation.get("take_profit") or {}).get("min", 0.0) or 0.0)
            sl_ok = contract.stop_loss_amount >= sl_min
            tp_ok = contract.take_profit_amount >= tp_min
            if not (sl_ok and tp_ok):
                if not self.allow_local_stop_fallback:
                    return {
                        "success": False,
                        "error": (
                            "server stop/target below Deriv minimum: "
                            f"stop_loss={contract.stop_loss_amount} (min {sl_min}), "
                            f"take_profit={contract.take_profit_amount} (min {tp_min})"
                        ),
                    }
                self.logger.warning(
                    "SL/TP en servidor por debajo del mínimo de Deriv "
                    "(stop_loss=%s min=%s, take_profit=%s min=%s). "
                    "Ejecutando solo con monitor local (respaldo).",
                    contract.stop_loss_amount, sl_min,
                    contract.take_profit_amount, tp_min,
                )
                request = base_request
                uses_server_sl = False
                proposal = base_proposal
            else:
                proposal = await self.connector.proposal(request)
                if proposal is None:
                    return {"success": False, "error": "proposal rejected"}
        else:
            proposal = await self.connector.proposal(request)
            if proposal is None:
                return {"success": False, "error": "proposal rejected"}

        proposal_id = proposal.get("id")
        if not proposal_id:
            return {"success": False, "error": "no proposal id"}

        price = float(proposal.get("ask_price") or contract.amount)
        buy_result = await self.connector.buy(proposal_id, price)
        if buy_result is None:
            return {"success": False, "error": "buy rejected"}

        contract_id = str(buy_result.get("contract_id", ""))
        self._active_contracts[contract_id] = {
            "contract": asdict(contract),
            "buy_result": buy_result,
            "status": "open",
            "opened_at": datetime.now(timezone.utc).isoformat(),
            "server_sl": uses_server_sl,
        }

        self.logger.info(
            "Contrato Deriv abierto: id=%s %s",
            contract_id,
            contract.contract_type.upper(),
        )

        # Iniciar monitor de stop/objetivo si no está corriendo
        if self._stop_monitor_task is None or self._stop_monitor_task.done():
            self._stop_monitor_task = asyncio.create_task(self._monitor_stops())

        return {
            "success": True,
            "contract_id": contract_id,
            "ticket": contract_id,
            "price": buy_result.get("buy_price"),
            "amount": contract.amount,
        }

    async def close_contract(self, contract_id: str) -> dict[str, Any]:
        """Cierra (vende) un contrato Deriv antes de expiración."""
        async with self._exec_lock:
            return await self._close_unlocked(contract_id)

    async def _close_unlocked(self, contract_id: str) -> dict[str, Any]:
        info = self._active_contracts.get(contract_id)
        if info is None:
            return {"success": False, "error": "contract not found"}

        # Deriv v1 permite vender a mercado con price=0 ("sell at market").
        sell_result = await self.connector.sell(contract_id, 0.0)
        if sell_result is None:
            # El sell falló. Puede ser un error temporal o que el contrato ya
            # esté cerrado en Deriv (p. ej. ContractNotFound por expiración o
            # stop alcanzado en el servidor). Consultamos el estado real para
            # decidir si limpiamos localmente o reportamos fallo.
            try:
                status = await self.connector.contract_status(contract_id)
            except Exception:  # noqa: BLE001
                status = None
            if status and (
                status.get("is_sold") in (1, "1")
                or status.get("status") in ("sold", "won", "lost", "cancelled")
            ):
                # Ya no está abierto en Deriv: cerrar localmente para evitar
                # reintentos infinitos en el monitor de stop.
                info["status"] = "closed"
                info["closed_at"] = datetime.now(timezone.utc).isoformat()
                info["close_error"] = "sell rejected; contract not open in Deriv"
                self._active_contracts.pop(contract_id, None)
                self.logger.info(
                    "Contrato Deriv ya no está abierto en servidor; cerrado localmente: id=%s",
                    contract_id,
                )
                return {
                    "success": True,
                    "contract_id": contract_id,
                    "closed_by_server": True,
                }
            return {"success": False, "error": "sell rejected"}

        info["status"] = "closed"
        info["closed_at"] = datetime.now(timezone.utc).isoformat()
        info["sell_result"] = sell_result
        self._active_contracts.pop(contract_id, None)

        self.logger.info("Contrato Deriv cerrado: id=%s", contract_id)
        return {"success": True, "contract_id": contract_id, "result": sell_result}

    async def _monitor_stops(self) -> None:
        """Bucle de monitoreo: cierra contratos si tocan stop_barrier o target_barrier."""
        self.logger.info("Monitor de stop/objetivo iniciado")
        try:
            poll_seconds = max(0.5, float(os.getenv("STOP_POLL_SECONDS", "2")))
        except ValueError:
            poll_seconds = 2.0
        while True:
            await asyncio.sleep(poll_seconds)
            if not self.connector.is_connected:
                continue
            for contract_id, info in list(self._active_contracts.items()):
                if info["status"] != "open":
                    continue

                contract = info["contract"]
                symbol = contract["symbol"]
                tick = await self.connector.get_tick(symbol)
                if tick is None:
                    continue

                price = float(tick.get("quote", 0.0)) or float(tick.get("bid", 0.0))
                if price <= 0:
                    continue

                stop = float(contract["stop_barrier"])
                target = float(contract["target_barrier"])
                contract_type = contract["contract_type"]

                hit_stop = False
                hit_target = False

                if contract_type in ("call", "multup"):
                    # Largos (CALL/MULTUP): stop abajo, target arriba
                    if price <= stop:
                        hit_stop = True
                    elif price >= target:
                        hit_target = True
                else:  # put / multdown
                    # Cortos (PUT/MULTDOWN): stop arriba, target abajo
                    if price >= stop:
                        hit_stop = True
                    elif price <= target:
                        hit_target = True

                if hit_stop or hit_target:
                    reason = "stop" if hit_stop else "target"
                    self.logger.info(
                        "Contrato %s tocó %s (precio=%s, stop=%s, target=%s)",
                        contract_id,
                        reason,
                        price,
                        stop,
                        target,
                    )
                    await self.close_contract(contract_id)

    def list_active(self) -> list[dict[str, Any]]:
        return [
            {"cid": cid, **info} for cid, info in self._active_contracts.items()
        ]
