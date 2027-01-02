"""Conector WebSocket a Deriv (API Options v1).

Endpoints (2026):
- Público (sin auth): wss://api.derivws.com/trading/v1/options/ws/public
- Cuenta demo/real: se obtiene un OTP por REST y se conecta a la URL que
  devuelve el endpoint POST /trading/v1/options/accounts/{accountId}/otp.

Este módulo no depende de MetaTrader5 y funciona en Linux.
"""
from __future__ import annotations

import asyncio
import json
import logging
import urllib.error
import urllib.request
from typing import Any, Optional

try:
    import websockets
    from websockets.exceptions import ConnectionClosed
except ImportError:  # pragma: no cover - permitir importar sin websockets instalado
    websockets = None  # type: ignore[assignment]

    class ConnectionClosed(Exception):
        pass

API_BASE = "https://api.derivws.com"
WS_URL_PUBLIC = "wss://api.derivws.com/trading/v1/options/ws/public"
# App pública del playground de developers.deriv.com; para PAT en API v1 el
# Deriv-App-ID es un string alfanumérico (el antiguo 1089 devuelve 401).
DEFAULT_APP_ID = "32hxfkzWYA2IiQoReM03s"


def _post_json(url: str, headers: dict[str, str], timeout: float = 20.0) -> dict[str, Any]:
    """POST síncrono (se ejecuta en un hilo) para el endpoint OTP."""
    req = urllib.request.Request(url, data=b"", headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {body[:300]}") from exc


def _get_json(url: str, headers: dict[str, str], timeout: float = 20.0) -> dict[str, Any]:
    """GET síncrono (se ejecuta en un hilo) para los endpoints REST."""
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {body[:300]}") from exc


class DerivConnector:
    """Cliente WebSocket asíncrono para Deriv."""

    def __init__(self, app_id: str = DEFAULT_APP_ID, ws_url: str | None = None):
        self.app_id = str(app_id).strip() or DEFAULT_APP_ID
        self.ws_url = ws_url or WS_URL_PUBLIC
        self.logger = logging.getLogger("deriv_connector")
        self._websocket: Optional[Any] = None
        self._req_seq = 0
        self._call_lock = asyncio.Lock()
        self.account_id: Optional[str] = None
        self.environment: Optional[str] = None

    # ------------------------------------------------------------------ conexión
    async def connect(self, url: str | None = None) -> bool:
        """Abre la conexión WebSocket a la URL indicada o a self.ws_url."""
        if websockets is None:
            self.logger.error("websockets no instalado: pip install websockets")
            return False
        target = url or self.ws_url
        try:
            self._websocket = await websockets.connect(
                target, open_timeout=15, max_size=2**23
            )
            self.logger.info("Conectado a Deriv WebSocket (%s)", target.split("?")[0])
            return True
        except Exception as exc:  # noqa: BLE001
            self.logger.error("Error conectando a Deriv: %s", type(exc).__name__)
            self._websocket = None
            return False

    async def get_accounts(self, token: str) -> Optional[list[dict[str, Any]]]:
        """Lista las cuentas Options del cliente vía REST (Bearer token)."""
        url = f"{API_BASE}/trading/v1/options/accounts"
        headers = {
            "Authorization": f"Bearer {token}",
            "Deriv-App-ID": str(self.app_id),
        }
        try:
            payload = await asyncio.to_thread(_get_json, url, headers)
        except Exception as exc:  # noqa: BLE001
            self.logger.error("Error obteniendo cuentas Deriv: %s", exc)
            return None
        return payload.get("data") or []

    async def resolve_account(
        self, token: str, environment: str = "demo"
    ) -> Optional[str]:
        """Devuelve el account_id activo del tipo demo/real para el token."""
        accounts = await self.get_accounts(token)
        if not accounts:
            return None
        wanted = "demo" if environment == "demo" else "real"
        for acc in accounts:
            if (
                str(acc.get("account_type", "")).lower() == wanted
                and str(acc.get("status", "active")).lower() == "active"
                and acc.get("account_id")
            ):
                return str(acc["account_id"])
        for acc in accounts:
            if str(acc.get("account_type", "")).lower() == wanted and acc.get("account_id"):
                return str(acc["account_id"])
        return None

    async def connect_account(
        self,
        account_id: str,
        token: str,
        environment: str = "demo",
    ) -> bool:
        """Conecta al WebSocket autenticado de una cuenta (demo/real) vía OTP.

        Flujo oficial:
        1. POST /trading/v1/options/accounts/{accountId}/otp con Bearer token.
        2. La respuesta trae `data.url` = wss://.../ws/demo?otp=... (o /ws/real).
        3. Conectar a esa URL (el OTP autentica la sesión).
        """
        if websockets is None:
            self.logger.error("websockets no instalado: pip install websockets")
            return False
        otp_url = f"{API_BASE}/trading/v1/options/accounts/{account_id}/otp"
        headers = {
            "Authorization": f"Bearer {token}",
            "Deriv-App-ID": str(self.app_id),
            "Content-Type": "application/json",
        }
        try:
            payload = await asyncio.to_thread(_post_json, otp_url, headers)
        except Exception as exc:  # noqa: BLE001
            self.logger.error("Error pidiendo OTP a Deriv: %s", exc)
            return False

        ws_url = (payload.get("data") or {}).get("url") or payload.get("url")
        if not ws_url:
            self.logger.error("Respuesta OTP sin URL")
            return False

        ok = await self.connect(ws_url)
        if ok:
            self.account_id = account_id
            self.environment = environment
        return ok

    async def disconnect(self) -> None:
        """Cierra la conexión WebSocket."""
        async with self._call_lock:
            await self._disconnect_unlocked()

    async def _disconnect_unlocked(self) -> None:
        socket = self._websocket
        self._websocket = None
        if socket is not None:
            try:
                await socket.close()
            except Exception:  # noqa: BLE001
                pass

    @property
    def is_connected(self) -> bool:
        return self._websocket is not None

    # ------------------------------------------------------------------ transporte
    async def _call(
        self,
        request: dict[str, Any],
        timeout: float = 15.0,
        expect_msg_type: str | None = None,
    ) -> dict[str, Any]:
        """Envía una petición y espera su respuesta (ignora streams no relacionados).

        Serializa las llamadas sobre el WebSocket: el radar, el monitor de
        stops y la confirmación manual del dashboard comparten la conexión y
        no deben competir por `recv()`.
        """
        async with self._call_lock:
            if self._websocket is None:
                raise RuntimeError("WebSocket no conectado")
            self._req_seq += 1
            rid = self._req_seq
            payload = dict(request)
            payload["req_id"] = rid
            try:
                await self._websocket.send(json.dumps(payload))
                loop = asyncio.get_running_loop()
                deadline = loop.time() + timeout
                while True:
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        raise asyncio.TimeoutError()
                    raw = await asyncio.wait_for(self._websocket.recv(), timeout=remaining)
                    data = json.loads(raw)
                    if (data.get("error") or {}).get("code") == "ServerClosing":
                        await self._disconnect_unlocked()
                        return data
                    if data.get("req_id") == rid:
                        return data
                    if expect_msg_type and data.get("msg_type") == expect_msg_type and data.get("req_id") is None:
                        return data
            except TimeoutError:
                raise
            except (ConnectionClosed, OSError):
                await self._disconnect_unlocked()
                raise

    # ------------------------------------------------------------------ mercado
    async def get_tick(self, symbol: str) -> Optional[dict[str, Any]]:
        """Obtiene el último tick de un símbolo (petición puntual, sin suscripción)."""
        try:
            resp = await self._call({"ticks": symbol}, expect_msg_type="tick")
            if "error" in resp:
                self.logger.error("Error tick %s: %s", symbol, resp["error"])
                return None
            return resp.get("tick")
        except Exception as exc:  # noqa: BLE001
            self.logger.error("Excepción obteniendo tick %s: %s", symbol, exc)
            return None

    async def tick_history(self, symbol: str, start: int, end: int):
        """Un bloque cerrado de precios por segundo para verificar saltos observados."""
        count = end-start+1
        if not 1 <= count <= 2000:
            raise ValueError("Bloque de ticks fuera de rango")
        response = await self._call(dict(ticks_history=symbol, start=start, end=end,
                                         count=count, style="ticks"),
                                    expect_msg_type="history", timeout=5)
        history = response.get("history")
        if not history or len(history["times"]) != len(history["prices"]):
            return None
        return list(zip(history["times"], history["prices"]))

    async def get_candles(
        self,
        symbol: str,
        from_time: int,
        to_time: int,
        granularity: int = 60,
    ) -> Optional[list[dict[str, Any]]]:
        """Obtiene velas históricas vía ticks_history (granularity en segundos)."""
        try:
            resp = await self._call(
                {
                    "ticks_history": symbol,
                    "start": from_time,
                    "end": str(to_time),
                    "granularity": granularity,
                    "style": "candles",
                },
                expect_msg_type="candles",
            )
            if "error" in resp:
                self.logger.error("Error candles %s: %s", symbol, resp["error"])
                return None
            return resp.get("candles", [])
        except Exception as exc:  # noqa: BLE001
            self.logger.error("Excepción obteniendo candles %s: %s", symbol, exc)
            return None

    async def active_symbols(self) -> Optional[list[dict[str, Any]]]:
        """Lista los símbolos activos."""
        try:
            resp = await self._call({"active_symbols": "brief"}, expect_msg_type="active_symbols")
            if "error" in resp:
                self.logger.error("Error active_symbols: %s", resp["error"])
                return None
            return resp.get("active_symbols", [])
        except Exception as exc:  # noqa: BLE001
            self.logger.error("Excepción en active_symbols: %s", exc)
            return None

    async def contracts_for(self, symbol: str) -> Optional[list[dict[str, Any]]]:
        """Contratos disponibles para un símbolo."""
        try:
            resp = await self._call({"contracts_for": symbol}, expect_msg_type="contracts_for")
            if "error" in resp:
                self.logger.error("Error contracts_for %s: %s", symbol, resp["error"])
                return None
            return (resp.get("contracts_for") or {}).get("available", [])
        except Exception as exc:  # noqa: BLE001
            self.logger.error("Excepción en contracts_for %s: %s", symbol, exc)
            return None

    # ------------------------------------------------------------------ suscripciones
    async def subscribe_ticks(self, symbol: str, callback: Any) -> Any:
        """Suscribe a ticks de un símbolo y llama a callback con cada tick.

        Devuelve una task que puede cancelarse con .cancel().
        """
        if self._websocket is None:
            raise RuntimeError("WebSocket no conectado")

        await self._websocket.send(json.dumps({"ticks": symbol, "subscribe": 1}))

        async def _reader() -> None:
            try:
                while True:
                    raw = await self._websocket.recv()
                    data = json.loads(raw)
                    if data.get("msg_type") == "tick":
                        await callback(data.get("tick", {}))
            except asyncio.CancelledError:
                pass
            except Exception as exc:  # noqa: BLE001
                self.logger.error("Error en reader de ticks %s: %s", symbol, exc)

        return asyncio.create_task(_reader())

    async def forget(self, stream_id: str) -> None:
        """Cancela una suscripción activa (forget acepta un string)."""
        if self._websocket is None or not stream_id:
            return
        try:
            await self._call({"forget": stream_id}, timeout=5.0)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ trading
    async def proposal(self, contract: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Pide una propuesta de contrato a Deriv (no compra, solo cotiza)."""
        try:
            payload = {"proposal": 1, **{k: v for k, v in contract.items() if k != "proposal"}}
            resp = await self._call(payload, expect_msg_type="proposal")
            if "error" in resp:
                self.logger.error("Error proposal: %s", resp["error"])
                return None
            return resp.get("proposal")
        except Exception as exc:  # noqa: BLE001
            self.logger.error("Excepción en proposal: %s", exc)
            return None

    async def buy(self, proposal_id: str, price: float) -> Optional[dict[str, Any]]:
        """Compra un contrato Deriv dado un proposal_id y precio."""
        try:
            resp = await self._call(
                {"buy": proposal_id, "price": float(price)}, expect_msg_type="buy"
            )
            if "error" in resp:
                self.logger.error("Error buy: %s", resp["error"])
                return None
            return resp.get("buy")
        except Exception as exc:  # noqa: BLE001
            self.logger.error("Excepción en buy: %s", exc)
            return None

    async def sell(self, contract_id: str | int, price: float = 0.0) -> Optional[dict[str, Any]]:
        """Vende (cierra) un contrato Deriv. price=0 significa 'sell at market'."""
        try:
            resp = await self._call(
                {"sell": int(contract_id), "price": float(price)}, expect_msg_type="sell"
            )
            if "error" in resp:
                self.logger.error("Error sell: %s", resp["error"])
                return None
            return resp.get("sell")
        except Exception as exc:  # noqa: BLE001
            self.logger.error("Excepción en sell: %s", exc)
            return None

    async def contract_status(self, contract_id: str | int) -> Optional[dict[str, Any]]:
        """Estado actual de un contrato abierto (incluye bid_price)."""
        try:
            resp = await self._call(
                {"proposal_open_contract": 1, "contract_id": int(contract_id)},
                expect_msg_type="proposal_open_contract",
            )
            if "error" in resp:
                self.logger.error("Error contract_status: %s", resp["error"])
                return None
            return resp.get("proposal_open_contract")
        except Exception as exc:  # noqa: BLE001
            self.logger.error("Excepción en contract_status: %s", exc)
            return None

    async def balance(self) -> Optional[float]:
        """Devuelve el saldo de la cuenta Deriv (requiere conexión autenticada)."""
        try:
            resp = await self._call({"balance": 1}, expect_msg_type="balance")
            if "error" in resp:
                self.logger.error("Error balance: %s", resp["error"])
                return None
            return float((resp.get("balance") or {}).get("balance", 0.0))
        except Exception as exc:  # noqa: BLE001
            self.logger.error("Excepción obteniendo balance: %s", exc)
            return None
