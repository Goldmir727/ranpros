"""
Deriv API historical data fetcher.
Public WebSocket API, no auth required.
"""
import json, sys, asyncio
from datetime import datetime, timezone
from typing import Optional, Callable
try:
    import numpy as np
except ImportError:
    np = None
try:
    import websockets
except ImportError:
    import subprocess
    subprocess.check_call([sys.executable, "-m", "pip", "install", "websockets"])
    import websockets

WS_URL = "wss://ws.binaryws.com/websockets/v3?app_id=1089"
CHUNK_SEC = 4000 * 60

SYMBOL_MAP = {
    "Boom 500 Index": "BOOM500",
    "Boom 1000 Index": "BOOM1000",
    "Crash 500 Index": "CRASH500",
    "Crash 1000 Index": "CRASH1000",
}
# Earliest known data for each symbol (confirmed Jun 4 2025)
EARLIEST_EPOCH = int(datetime(2025, 6, 4, 0, 0, tzinfo=timezone.utc).timestamp())

class DerivFetcher:
    def __init__(self, storage=None):
        self.storage = storage
        self._log = print

    def set_logger(self, log_fn: Callable):
        self._log = log_fn

    def _derive_earliest(self, mt5_symbol: str) -> int:
        db_earliest = None
        if self.storage:
            db_earliest = self.storage.get_earliest_rate_time(mt5_symbol)
        return db_earliest if db_earliest else EARLIEST_EPOCH

    def _deriv_symbol(self, mt5_symbol: str) -> Optional[str]:
        return SYMBOL_MAP.get(mt5_symbol)

    async def _fetch(self, ws, symbol: str, start: int, end: int):
        req = {"ticks_history": symbol, "style": "candles", "granularity": 60,
               "start": start, "end": end, "count": 5000, "req_id": 1}
        await ws.send(json.dumps(req))
        resp = json.loads(await ws.recv())
        return resp.get("candles", [])

    def _validate_chunk(self, chunk: list, start: int, end: int) -> Optional[list]:
        if not chunk:
            return None
        first_ts = int(chunk[0]["epoch"])
        last_ts = int(chunk[-1]["epoch"])
        # API may return data outside requested range when no data exists
        if first_ts > end or last_ts < start:
            self._log(f"  INVALID: chunk [{first_ts}, {last_ts}] outside [{start}, {end}]")
            return None
        # Filter to only requested range
        valid = [c for c in chunk if start <= int(c["epoch"]) <= end]
        if not valid:
            return None
        return valid

    def fetch_rates(self, mt5_symbol: str, date_from: datetime, date_to: datetime) -> Optional[np.ndarray]:
        deriv_sym = self._deriv_symbol(mt5_symbol)
        if not deriv_sym:
            self._log(f"No symbol mapping for {mt5_symbol}")
            return None

        ts_from = int(date_from.timestamp())
        ts_to = int(date_to.timestamp())

        # Clamp to earliest known data
        earliest = EARLIEST_EPOCH
        if ts_from < earliest:
            self._log(f"Clamping start from {date_from.date()} to earliest available (2025-06-04)")
            ts_from = earliest

        if ts_from >= ts_to:
            self._log("No data available for requested range")
            return None

        self._log(f"Fetching {deriv_sym} {datetime.fromtimestamp(ts_from, tz=timezone.utc).date()} -> {datetime.fromtimestamp(ts_to, tz=timezone.utc).date()}")
        all_candles = []

        async def _run():
            nonlocal all_candles
            async with websockets.connect(WS_URL) as ws:
                cursor = ts_to
                iters = 0
                while cursor > ts_from and iters < 200:
                    chunk_start = max(ts_from, cursor - CHUNK_SEC)
                    chunk = await self._fetch(ws, deriv_sym, chunk_start, cursor)
                    valid = self._validate_chunk(chunk, chunk_start, cursor) if chunk else None
                    if not valid:
                        self._log(f"  No valid data at {datetime.fromtimestamp(chunk_start, tz=timezone.utc).date()}")
                        break
                    all_candles = valid + all_candles
                    cursor = int(valid[0]["epoch"])
                    self._log(f"  +{len(valid)} candles -> {datetime.fromtimestamp(cursor, tz=timezone.utc)}")
                    iters += 1
                    await asyncio.sleep(0.3)
        asyncio.run(_run())

        if not all_candles:
            return None
        if np is None:
            return None

        dtype = np.dtype([("time","i8"),("open","f8"),("high","f8"),("low","f8"),
                          ("close","f8"),("tick_volume","i8"),("spread","i8"),("real_volume","i8")])
        arr = np.array([(int(c["epoch"]), float(c["open"]), float(c["high"]),
                         float(c["low"]), float(c["close"]), 0, 0, 0) for c in all_candles], dtype=dtype)
        arr.sort(order="time")
        self._log(f"Got {len(arr)} bars ({datetime.fromtimestamp(arr[0]['time']).date()} -> "
                  f"{datetime.fromtimestamp(arr[-1]['time']).date()})")
        return arr

    def download_and_save(self, mt5_symbol: str, date_from: datetime, date_to: datetime) -> int:
        if not self.storage:
            return 0
        arr = self.fetch_rates(mt5_symbol, date_from, date_to)
        if arr is None:
            return 0
        rows = [(mt5_symbol, int(r["time"]), float(r["open"]), float(r["high"]),
                 float(r["low"]), float(r["close"]), int(r["tick_volume"]),
                 int(r["spread"]), int(r["real_volume"]), "M1") for r in arr]
        saved = self.storage.save_rates_batch(rows)
        self._log(f"Saved {saved} bars to DB")
        return saved
