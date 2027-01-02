"""Descarga reproducible de M1 públicas; sin cuenta, órdenes ni ticks simulados."""
import argparse
import asyncio
from datetime import datetime, timezone
from pathlib import Path
import sys
import time

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from modules.deriv_connector import DerivConnector
from modules.deriv_signal_mapper import VOLATILITY
from modules.causal_signal_engine import candles_from_deriv


async def download(folder, start, end, codes=None, *, interval=.2):
    folder.mkdir(parents=True, exist_ok=True)
    client = DerivConnector()
    try:
        for symbol in codes or VOLATILITY.values():
            path = folder / f"{symbol}.npy"
            if path.exists():
                rows = np.load(path, allow_pickle=False)
                if rows[0, 0] == start and rows[-1, 0] == end-60:
                    print(symbol, "cache", len(rows), flush=True)
                    continue
            parts = []
            for left in range(start, end, 1900*60):
                right = min(left + 1900*60, end)
                for attempt in range(6):
                    sent = time.monotonic()
                    if not client.is_connected:
                        await client.connect()
                    raw = await client.get_candles(symbol, left, right-1, 60) if client.is_connected else None
                    bars = [c for c in candles_from_deriv(raw, now=right)
                            if c["time"] >= left and c["time"] % 60 == 0]
                    if bars and len(bars) >= .98 * ((right-left)//60):
                        break
                    await asyncio.sleep(min(60, 3**attempt))
                else:
                    raise RuntimeError(f"Bloque incompleto {symbol} {left}–{right}: {len(bars)} velas")
                parts.extend([[c[k] for k in ("time", "open", "high", "low", "close")] for c in bars])
                await asyncio.sleep(max(0, interval-(time.monotonic()-sent)))
            data = np.asarray(parts, dtype="<f8")
            np.save(path.with_suffix(".tmp.npy"), data, allow_pickle=False)
            path.with_suffix(".tmp.npy").replace(path)
            print(symbol, len(data), "faltantes", (end-start)//60-len(data), flush=True)
    finally:
        await client.disconnect()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--end", default="2026-12-30", help="Fecha UTC exclusiva")
    parser.add_argument("--days", type=int, default=42)
    parser.add_argument("--folder", type=Path, default=ROOT / "data" / "volatility")
    args = parser.parse_args()
    end = int(datetime.strptime(args.end, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())
    if end > time.time() or args.days <= 0:
        parser.error("Intervalo inválido")
    asyncio.run(download(args.folder, end-args.days*86400, end))
