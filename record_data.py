"""
Data Recording Daemon for RanProS.
Records M1 candles to local SQLite database for future backtesting.
Run 24/7 to accumulate historical data over time.

Usage:
    python record_data.py                    # record all active symbols
    python record_data.py --symbol "Boom 500 Index"  # single symbol
    python record_data.py --once             # single pass, then exit
"""
import sys, time, argparse
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
from datetime import datetime, timedelta
from config.config import Config
from storage.storage import Storage
from modules.mt5_connector import MT5Connector
from modules.data_capture import DataCapture

cfg = Config()
storage = Storage(cfg.get("database")["path"], cfg.get("database")["schema_file"])
mt5 = MT5Connector(cfg)
dc = DataCapture(cfg, mt5)

def collect(symbols: list, once: bool = False):
    if not mt5.connect():
        print("MT5 connection failed")
        sys.exit(1)

    for sym in symbols:
        dc.update_candles(sym)
        candles = dc.get_candles(sym, "M1")
        if not candles:
            print(f"  {sym}: no candles yet")
            continue

        rows = []
        for c in candles:
            rows.append((
                sym, int(c.time), float(c.open), float(c.high),
                float(c.low), float(c.close), int(getattr(c, 'tick_volume', 0)),
                int(getattr(c, 'spread', 0)), int(getattr(c, 'real_volume', 0)),
                "M1"
            ))
        saved = storage.save_rates_batch(rows)
        t = datetime.fromtimestamp(candles[-1].time)
        earliest = storage.get_earliest_rate_time(sym)
        e = datetime.fromtimestamp(earliest) if earliest else "N/A"
        print(f"  {sym}: {len(candles)} candles in memory, {saved} new saved, earliest={e}")

    if once:
        mt5.disconnect()
        return

    print(f"\nRecording every 60s. Press Ctrl+C to stop.\n")
    try:
        while True:
            time.sleep(60)
            for sym in symbols:
                dc.update_candles(sym)
                candles = dc.get_candles(sym, "M1")
                if not candles:
                    continue
                new_candles = []
                last_time = storage.get_earliest_rate_time(sym)
                for c in candles:
                    if last_time and int(c.time) <= last_time:
                        continue
                    new_candles.append((
                        sym, int(c.time), float(c.open), float(c.high),
                        float(c.low), float(c.close), int(getattr(c, 'tick_volume', 0)),
                        int(getattr(c, 'spread', 0)), int(getattr(c, 'real_volume', 0)),
                        "M1"
                    ))
                if new_candles:
                    saved = storage.save_rates_batch(new_candles)
                    print(f"[{datetime.now().strftime('%H:%M:%S')}] {sym}: +{saved} candles")
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        mt5.disconnect()

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", help="Record only this symbol")
    ap.add_argument("--once", action="store_true", help="Single pass then exit")
    args = ap.parse_args()

    symbols = [args.symbol] if args.symbol else cfg.get("symbols.active", [])
    if not symbols:
        print("No symbols configured in settings.yaml")
        sys.exit(1)

    print(f"Recording M1 data for: {', '.join(symbols)}")
    collect(symbols, once=args.once)
