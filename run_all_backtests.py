"""Download full data for all 4 symbols, then run backtests."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
from datetime import datetime, timezone
from config.config import Config
from storage.storage import Storage
from modules.deriv_fetcher import DerivFetcher
from modules.backtester import Backtester

cfg = Config()
storage = Storage(cfg.get("database")["path"], cfg.get("database")["schema_file"])
df = DerivFetcher(storage)
df.set_logger(lambda msg: print(f"  {msg}"))

symbols = ["Boom 500 Index", "Boom 1000 Index", "Crash 500 Index", "Crash 1000 Index"]
date_from = "2025-06-04"
date_to   = "2026-04-06"

utc_from = datetime.fromisoformat(date_from)
utc_to = datetime.fromisoformat(date_to)

for sym in symbols:
    print(f"\n{'='*60}")
    print(f"{sym}")
    print(f"{'='*60}")

    # Check DB
    existing = storage.get_earliest_rate_time(sym)
    if existing and existing <= int(utc_from.timestamp()):
        print("Full data in DB, skipping download")
    else:
        if existing:
            print(f"Partial data from {datetime.fromtimestamp(existing).date()}, downloading rest")
        arr = df.fetch_rates(sym, utc_from, utc_to)
        if arr is None:
            print("NO DATA from API")
            continue
        print(f"Downloaded {len(arr)} candles, saving...")
        rows = [(sym, int(r["time"]), float(r["open"]), float(r["high"]),
                 float(r["low"]), float(r["close"]), int(r["tick_volume"]),
                 int(r["spread"]), int(r["real_volume"]), "M1") for r in arr]
        saved = storage.save_rates_batch(rows)
        print(f"Saved {saved} new candles")

    # Backtest
    bt = Backtester(cfg, storage, None)
    result = bt.run(sym, date_from, date_to)
    dt = result.get("detailed_trades", [])
    print(f"\n  RESULTS:")
    print(f"  Signals:  {result.get('total_signals',0)}")
    print(f"  Winrate:  {result.get('win_rate',0):.1f}%")
    print(f"  PnL:      {result.get('pnl',0):.2f}")
    print(f"  PF:       {result.get('profit_factor',0):.2f}")
    print(f"  BUY/SELL: {result.get('buy_count',0)}/{result.get('sell_count',0)}")
    if dt:
        wins = [t for t in dt if t["result"]=="WIN"]
        losses = [t for t in dt if t["result"]=="LOSS"]
        print(f"  WIN: {len(wins)} avg={sum(t['pnl'] for t in wins)/len(wins):.1f}")
        print(f"  LOSS: {len(losses)} avg={sum(t['pnl'] for t in losses)/len(losses):.1f}")
