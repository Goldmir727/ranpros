"""Ejecutor de órdenes para Deriv.

Recibe un DerivContract (producido por SignalMapper) y lo envía a Deriv vía
WebSocket. Incluye monitoreo de stop (SL) y objetivo (TP) ya que Deriv no
tiene stop automático del broker.

Diseñado para ser ejecutado con asyncio en Linux.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any, Optional

from modules.deriv_connector import DerivConnector
from modules.deriv_signal_mapper import DerivContract


class DerivExecutor:
    """Ejecuta contratos en Deriv y gestiona stop/objetivo."""

    def __init__(self, connector: DerivConnector, storage: Optional[Any] = None):
        self.connector = connector
        self.storage = storage
        self.logger = logging.getLogger("deriv_executor")
        self._active_contracts: dict[str, dict[str, Any]] = {}
        self._stop_monitor_task: Optional[asyncio.Task[None]] = None

    async def ensure_connected(self) -> bool:
        return await self.connector.connect()

    async def execute(self, contract: DerivContract) -> dict[str, Any]:
        """Abre un contrato en Deriv.

        Flujo:
        1. Pide proposal a Deriv.
        2. Compra el contrato.
        3. Registra el contrato activo para monitoreo de SL/TP.
        """
        if not self.connector._websocket:
            await self.ensure_connected()

        proposal = await self.connector.proposal(contract.to_api_dict())
        if proposal is None:
            return {"success": False, "error": "proposal rejected"}

        proposal_id = proposal.get("id")
        if not proposal_id:
            return {"success": False, "error": "no proposal id"}

        buy_result = await self.connector.buy(proposal_id, contract.amount)
        if buy_result is None:
            return {"success": False, "error": "buy rejected"}

        contract_id = str(buy_result.get("contract_id", ""))
        self._active_contracts[contract_id] = {
            "contract": asdict(contract),
            "buy_result": buy_result,
            "status": "open",
            "opened_at": datetime.now(timezone.utc).isoformat(),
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
        info = self._active_contracts.get(contract_id)
        if info is None:
            return {"success": False, "error": "contract not found"}

        # Deriv exige el precio de venta que ofrece la plataforma, no el spot.
        # proposal_open_contract devuelve `bid_price` (lo que se recibe al cerrar).
        status = await self.connector.contract_status(contract_id)
        if status is None:
            return {"success": False, "error": "no contract status"}

        sell_price = float(status.get("bid_price") or 0.0)
        if sell_price <= 0:
            return {"success": False, "error": "no bid_price for sell"}

        sell_result = await self.connector.sell(contract_id, sell_price)
        if sell_result is None:
            return {"success": False, "error": "sell rejected"}

        info["status"] = "closed"
        info["closed_at"] = datetime.now(timezone.utc).isoformat()
        info["sell_result"] = sell_result

        self.logger.info("Contrato Deriv cerrado: id=%s", contract_id)
        return {"success": True, "contract_id": contract_id, "result": sell_result}

    async def _monitor_stops(self) -> None:
        """Bucle de monitoreo: cierra contratos si tocan stop_barrier o target_barrier."""
        self.logger.info("Monitor de stop/objetivo iniciado")
        while True:
            await asyncio.sleep(2)  # revisar cada 2 segundos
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

                if contract_type == "call":
                    # Para CALL: stop abajo, target arriba
                    if price <= stop:
                        hit_stop = True
                    elif price >= target:
                        hit_target = True
                else:  # put
                    # Para PUT: stop arriba, target abajo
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
