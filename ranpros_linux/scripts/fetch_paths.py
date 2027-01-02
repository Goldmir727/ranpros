"""Históricos públicos de recorridos y saltos. No se imputan ticks ni velas."""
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
from scripts.fetch_volatility import download
from modules.path_model import BOOM_CRASH


END = int(datetime(2026, 11, 18, tzinfo=timezone.utc).timestamp())
DAY = 86400
FOLDER = ROOT/"data"/"paths_20261118"
BLOCKS = [b for b in range(28*4) if b % 2 == (b//4) % 2]
INTERVAL = 2.1


def block_start(block):
    return END-28*DAY + block*6*3600 + (block*73 % 320)*60


async def tick_sample(folder):
    """Dos bloques de 32 minutos por día a horas rotativas prefijadas."""
    client = DerivConnector()
    folder.mkdir(parents=True, exist_ok=True)
    try:
        for code in BOOM_CRASH:
            for block in BLOCKS:
                path = folder/f"{code}_{block:03}.npy"
                if path.exists():
                    continue
                left = block_start(block)
                # Un segundo anterior para clasificar el primer cambio de precio.
                for attempt in range(6):
                    sent = time.monotonic()
                    try:
                        if not client.is_connected and not await client.connect():
                            raise ConnectionError
                        ticks = await client.tick_history(code, left-1, left+1920-1)
                        if not ticks:
                            raise ValueError("Sin ticks")
                        data = np.asarray(ticks, dtype="<f8")
                        data = data[(data[:, 0] >= left-1) & (data[:, 0] < left+1920)]
                        if len(data) and np.all(np.diff(data[:, 0]) > 0):
                            break
                    except (KeyError, OSError, RuntimeError, ValueError, asyncio.TimeoutError):
                        pass
                    await asyncio.sleep(min(60, 3**attempt))
                else:
                    raise RuntimeError(f"Sin ticks: {code} bloque {block}")
                np.save(path.with_suffix(".tmp.npy"), data, allow_pickle=False)
                path.with_suffix(".tmp.npy").replace(path)
                await asyncio.sleep(max(0, INTERVAL-(time.monotonic()-sent)))
            print(code, len(BLOCKS), "bloques", flush=True)
    finally:
        await client.disconnect()


async def fetch(ticks_only):
    if not ticks_only:
        await download(FOLDER, END-28*DAY, END, BOOM_CRASH, interval=INTERVAL)
    await tick_sample(FOLDER/"ticks")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ticks", action="store_true")
    args = parser.parse_args()
    asyncio.run(fetch(args.ticks))
