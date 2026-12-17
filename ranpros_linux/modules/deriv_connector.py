"""Conector WebSocket a Deriv (synthetic indices).

Usa la API pública de Deriv (wss://ws.derivws.com/websockets/v3) para:
- suscribirse a ticks en tiempo real,
- obtener históricos de velas (candles),
- enviar propuestas y comprar contratos.

Este módulo no depende de MetaTrader5 y funciona en Linux.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Optional

try:
    import websockets
except ImportError:  # pragma: no cover - permitir importar sin websockets instalado
    websockets = None  # type: ignore[assignment]

WS_URL = "wss://ws.derivws.com/websockets/v3?app_id=1089"


class DerivConnector:
    """Cliente WebSocket asíncrono para Deriv."""

    def __init__(self, app_id: int = 1089):
        self.app_id = app_id
        self.ws_url = f"wss://ws.derivws.com/websockets/v3?app_id={app_id}"
        self.logger = logging.getLogger("deriv_connector")
        self._websocket: Optional[Any] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    async def connect(self) -> bool:
        """Abre la conexión WebSocket."""
        if websockets is None:
            self.logger.error("websockets no instalado: pip install websockets")
            return False
        try:
            self._websocket = await websockets.connect(self.ws_url)
            self.logger.info("Conectado a Deriv WebSocket")
            return True
        except Exception as exc:  # noqa: BLE001
            self.logger.error(f"Error conectando a Deriv: {exc}")
            self._websocket = None
            return False

    async def disconnect(self) -> None:
        """Cierra la conexión WebSocket."""
        if self._websocket is not None:
            try:
                await self._websocket.close()
            except Exception:  # noqa: BLE001
                pass
            self._websocket = None

    async def _send_recv(self, request: dict[str, Any], timeout: float = 10.0) -> dict[str, Any]:
        """Envía una petición y espera la respuesta."""
        if self._websocket is None:
            raise RuntimeError("WebSocket no conectado")
        await self._websocket.send(json.dumps(request))
        raw = await asyncio.wait_for(self._websocket.recv(), timeout=timeout)
        return json.loads(raw)

    async def get_tick(self, symbol: str) -> Optional[dict[str, Any]]:
        """Obtiene el último tick de un símbolo (petición puntual, sin suscripción).

        Importante: se pide SIN `subscribe` para no contaminar el flujo de
        respuestas de `_send_recv` con ticks asíncronos.
        """
        try:
            resp = await self._send_recv({"ticks": symbol})
            if "error" in resp:
                self.logger.error(f"Error tick {symbol}: {resp['error']}")
                return None
            return resp.get("tick")
        except Exception as exc:  # noqa: BLE001
            self.logger.error(f"Excepción obteniendo tick {symbol}: {exc}")
            return None

    async def subscribe_ticks(
        self, symbol: str, callback: Any
    ) -> Any:
        """Suscribe a ticks de un símbolo y llama a callback con cada tick.

        Devuelve un objeto que puede cancelarse con .cancel().
        """
        if self._websocket is None:
            raise RuntimeError("WebSocket no conectado")

        await self._websocket.send(json.dumps({"ticks": symbol, "subscribe": 1}))
        _cancel = asyncio.Event()

        async def _reader() -> None:
            try:
                while not _cancel.is_set():
                    raw = await asyncio.wait_for(self._websocket.recv(), timeout=1.0)
                    data = json.loads(raw)
                    if data.get("msg_type") == "tick":
                        await callback(data.get("tick", {}))
            except asyncio.CancelledError:
                pass
            except Exception as exc:  # noqa: BLE001
                self.logger.error(f"Error en reader de ticks {symbol}: {exc}")

        task = asyncio.create_task(_reader())
        return task

    async def get_candles(
        self,
        symbol: str,
        from_time: int,
        to_time: int,
        granularity: int = 60,
    ) -> Optional[list[dict[str, Any]]]:
        """Obtiene velas históricas (granularity en segundos, default M1)."""
        try:
            resp = await self._send_recv({
                "candles": symbol,
                "from": from_time,
                "to": to_time,
                "granularity": granularity,
            })
            if "error" in resp:
                self.logger.error(f"Error candles {symbol}: {resp['error']}")
                return None
            return resp.get("candles", [])
        except Exception as exc:  # noqa: BLE001
            self.logger.error(f"Excepción obteniendo candles {symbol}: {exc}")
            return None

    async def proposal(self, contract: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Pide una propuesta de contrato a Deriv (no compra, solo valida)."""
        try:
            resp = await self._send_recv({"proposal": 1, **contract})
            if "error" in resp:
                self.logger.error(f"Error proposal: {resp['error']}")
                return None
            return resp.get("proposal")
        except Exception as exc:  # noqa: BLE001
            self.logger.error(f"Excepción en proposal: {exc}")
            return None

    async def buy(self, proposal_id: str, price: float) -> Optional[dict[str, Any]]:
        """Compra un contrato Deriv dado un proposal_id y precio."""
        try:
            resp = await self._send_recv({"buy": proposal_id, "price": price})
            if "error" in resp:
                self.logger.error(f"Error buy: {resp['error']}")
                return None
            return resp.get("buy")
        except Exception as exc:  # noqa: BLE001
            self.logger.error(f"Excepción en buy: {exc}")
            return None

    async def sell(self, contract_id: str, price: float) -> Optional[dict[str, Any]]:
        """Vende (cierra) un contrato Deriv antes de expiración."""
        try:
            resp = await self._send_recv({"sell": contract_id, "price": price})
            if "error" in resp:
                self.logger.error(f"Error sell: {resp['error']}")
                return None
            return resp.get("sell")
        except Exception as exc:  # noqa: BLE001
            self.logger.error(f"Excepción en sell: {exc}")
            return None

    async def contract_status(self, contract_id: str) -> Optional[dict[str, Any]]:
        """Estado actual de un contrato abierto (incluye bid_price para vender)."""
        try:
            resp = await self._send_recv({
                "proposal_open_contract": 1,
                "contract_id": int(contract_id),
            })
            if "error" in resp:
                self.logger.error(f"Error contract_status: {resp['error']}")
                return None
            return resp.get("proposal_open_contract")
        except Exception as exc:  # noqa: BLE001
            self.logger.error(f"Excepción en contract_status: {exc}")
            return None

    async def forget(self, *stream_ids: str) -> None:
        """Cancela suscripciones activas (ticks, balance, etc.)."""
        if self._websocket is None or not stream_ids:
            return
        try:
            await self._websocket.send(json.dumps({"forget": list(stream_ids)}))
        except Exception:  # noqa: BLE001
            pass

    async def balance(self) -> Optional[float]:
        """Devuelve el saldo de la cuenta Deriv (petición puntual)."""
        try:
            resp = await self._send_recv({"balance": 1})
            if "error" in resp:
                self.logger.error(f"Error balance: {resp['error']}")
                return None
            return float(resp.get("balance", {}).get("balance", 0.0))
        except Exception as exc:  # noqa: BLE001
            self.logger.error(f"Excepción obteniendo balance: {exc}")
            return None
