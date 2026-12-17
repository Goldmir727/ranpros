#!/usr/bin/env python3
"""Prueba del conector WebSocket de Deriv (API Options v1, endpoint público).

No envía órdenes: solo conecta, lee datos y pide una cotización (proposal).
"""
from __future__ import annotations

import asyncio
import logging
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from modules.deriv_connector import DerivConnector, WS_URL_PUBLIC  # noqa: E402
from modules.deriv_signal_mapper import SignalMapper  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)
logger = logging.getLogger("test_deriv")


async def main() -> None:
    print(f"Endpoint público: {WS_URL_PUBLIC}")
    connector = DerivConnector()
    if not await connector.connect():
        print("ERROR: no se pudo conectar")
        return

    try:
        symbols = await connector.active_symbols()
        if symbols:
            names = {s.get("underlying_symbol") for s in symbols}
            wanted = {"BOOM500", "BOOM1000", "CRASH500", "CRASH1000", "BOOM300N", "CRASH300N"}
            print(f"[OK] active_symbols: {len(symbols)}; presentes: {sorted(wanted & names)}")
            print(f"[INFO] faltan: {sorted(wanted - names)}")

        tick = await connector.get_tick("CRASH500")
        if tick:
            print(f"[OK] tick CRASH500: bid={tick.get('bid')} ask={tick.get('ask')} epoch={tick.get('epoch')}")
        else:
            print("[ERROR] sin tick")

        now = int(time.time())
        candles = await connector.get_candles("CRASH500", now - 3600, now, 60)
        print(f"[{'OK' if candles else 'ERROR'}] candles M1 última hora: {len(candles or [])}")
        if candles:
            print(f"     última: {candles[-1]}")

        # Cotización (proposal): NO compra nada
        mapper = SignalMapper()
        contract = mapper.map_signal({
            "symbol": "Crash 500 Index",
            "direction": "BUY",
            "suggested_price": tick["quote"] if tick else 3000.0,
            "sl": (tick["quote"] if tick else 3000.0) - 5.0,
            "tp": (tick["quote"] if tick else 3000.0) + 10.0,
            "probability": 0.4,
            "risk_amount": 10.0,
            "horizon": 15,
        })
        if contract is None:
            print("[ERROR] mapper rechazó la señal de prueba")
        else:
            req = contract.to_api_dict()
            print(f"[INFO] proposal request: {req}")
            proposal = await connector.proposal(req)
            if proposal:
                print(f"[OK] proposal: id={proposal.get('id')} ask={proposal.get('ask_price')} "
                      f"spot={proposal.get('spot')} longcode={str(proposal.get('longcode'))[:100]}")
            else:
                print("[ERROR] proposal rechazado")
    finally:
        await connector.disconnect()
        print("Desconectado.")


if __name__ == "__main__":
    asyncio.run(main())
