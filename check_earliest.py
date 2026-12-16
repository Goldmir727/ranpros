"""Check what data exists in DB and verify Deriv API directly."""
import sys, json, asyncio
from datetime import datetime, timezone
try:
    import websockets
except ImportError:
    import subprocess
    subprocess.check_call([sys.executable, "-m", "pip", "install", "websockets"])
    import websockets

WS_URL = "wss://ws.binaryws.com/websockets/v3?app_id=1089"
SYMBOLS = ["BOOM500", "BOOM1000", "CRASH500", "CRASH1000"]

async def fetch(ws, symbol, start_epoch, end_epoch):
    await ws.send(json.dumps({"ticks_history": symbol, "style": "candles",
        "granularity": 60, "start": start_epoch, "end": end_epoch, "count": 10, "req_id": 1}))
    resp = json.loads(await ws.recv())
    return resp.get("candles", [])

async def main():
    async with websockets.connect(WS_URL) as ws:
        # Test known dates: Jun 4 2025, Jan 1 2026
        test_dates = [
            ("2025-06-04", int(datetime(2025,6,4,0,0,tzinfo=timezone.utc).timestamp())),
            ("2025-01-01", int(datetime(2025,1,1,0,0,tzinfo=timezone.utc).timestamp())),
            ("2024-06-04", int(datetime(2024,6,4,0,0,tzinfo=timezone.utc).timestamp())),
            ("2025-03-01", int(datetime(2025,3,1,0,0,tzinfo=timezone.utc).timestamp())),
        ]
        for sym in SYMBOLS:
            print(f"\n--- {sym} ---")
            for label, ts in test_dates:
                candles = await fetch(ws, sym, ts, ts + 86400)  # 1 day window
                if candles:
                    t0 = datetime.fromtimestamp(candles[0]["epoch"], tz=timezone.utc)
                    t1 = datetime.fromtimestamp(candles[-1]["epoch"], tz=timezone.utc)
                    print(f"  {label}: {len(candles)} candles, {t0.date()} -> {t1.date()}")
                else:
                    print(f"  {label}: NO DATA")
                await asyncio.sleep(0.3)

        # Test: try from 2025-06-04 with large chunk (same params that worked before)
        print("\n--- Testing BOOM500 from 2025-06-04 (60 day chunk) ---")
        ts_from = int(datetime(2025,6,4,0,0,tzinfo=timezone.utc).timestamp())
        ts_to = int(datetime.now(timezone.utc).timestamp())
        await ws.send(json.dumps({"ticks_history": "BOOM500", "style": "candles",
            "granularity": 60, "start": ts_from, "end": ts_to, "count": 5000, "req_id": 99}))
        resp = json.loads(await ws.recv())
        c = resp.get("candles", [])
        if c:
            t0 = datetime.fromtimestamp(c[0]["epoch"], tz=timezone.utc)
            t1 = datetime.fromtimestamp(c[-1]["epoch"], tz=timezone.utc)
            print(f"  Chunk: {len(c)} candles, {t0.date()} -> {t1.date()}")
        else:
            print(f"  Response keys: {list(resp.keys())}")
            print(f"  {json.dumps(resp)[:300]}")

asyncio.run(main())
