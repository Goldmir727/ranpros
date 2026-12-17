#!/usr/bin/env python3
"""Prueba del conector WebSocket de Deriv.

Prueba varios endpoints de Deriv para encontrar uno que responda desde esta red.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from modules.deriv_connector import DerivConnector, WS_URL  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)
logger = logging.getLogger("test_deriv")

ENDPOINTS = [
    "wss://ws.derivws.com/websockets/v3?app_id=1089",
    "wss://ws.binaryws.com/websockets/v3?app_id=1089",
    "wss://frontend.derivws.com/websockets/v3?app_id=1089",
]


async def try_endpoint(url: str) -> bool:
    """Intenta conectar a un endpoint y obtener un tick de CRASH500."""
    print(f"\n{'='*60}")
    print(f"  Probando: {url}")
    print(f"{'='*60}")

    import websockets

    try:
        async with websockets.connect(url, open_timeout=10) as ws:
            print("  [OK] Conectado al WebSocket")

            # Ping: solicitar activo_symbols breve
            await ws.send(json.dumps({"active_symbols": "brief", "product_type": "basic"}))
            raw = await asyncio.wait_for(ws.recv(), timeout=10)
            data = json.loads(raw)

            if "error" in data:
                print(f"  [ERROR] Respuesta: {data['error']}")
                return False

            symbols = data.get("active_symbols", [])
            crash500 = [s for s in symbols if "CRASH500" in s.get("symbol", "")]
            print(f"  [OK] Total activos: {len(symbols)}")
            if crash500:
                print(f"  [OK] CRASH500 encontrado: {crash500[0]}")
            else:
                print(f"  [WARN] CRASH500 no en la lista breve")

            # Probar obtener tick de CRASH500
            await ws.send(json.dumps({"ticks": "CRASH500", "subscribe": 1}))
            raw = await asyncio.wait_for(ws.recv(), timeout=10)
            tick_data = json.loads(raw)

            if "error" in tick_data:
                print(f"  [WARN] Tick error: {tick_data['error']}")
            else:
                tick = tick_data.get("tick", {})
                print(f"  [OK] Tick CRASH500: bid={tick.get('bid')} ask={tick.get('ask')} "
                      f"epoch={tick.get('epoch')}")

            # Desuscribirse
            await ws.send(json.dumps({"forget": "CRASH500"}))
            return True

    except Exception as exc:  # noqa: BLE001
        print(f"  [ERROR] {type(exc).__name__}: {exc}")
        return False


async def main() -> None:
    print("Probando conectividad a endpoints de Deriv...")
    print(f"Endpoint por defecto del modulo: {WS_URL}")

    for url in ENDPOINTS:
        ok = await try_endpoint(url)
        if ok:
            print(f"\n>>> ENDPOINT FUNCIONA: {url}")
            break
        await asyncio.sleep(1)
    else:
        print("\n>>> NINGUN ENDPOINT RESPONDE. HTTP 520 o bloqueo de red.")


if __name__ == "__main__":
    asyncio.run(main())
