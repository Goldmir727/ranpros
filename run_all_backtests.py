"""Download full data for all 4 symbols, then run backtests."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
from datetime import datetime, timezone
import numpy as np
from config.config import Config
from storage.storage import Storage
from modules.deriv_fetcher import DerivFetcher
from modules.backtester import Backtester
from modules.mt5_connector import MT5Connector

cfg = Config()
storage = Storage(cfg.get("database")["path"], cfg.get("database")["schema_file"])
df = DerivFetcher(storage)
df.set_logger(lambda msg: print(f"  {msg}"))

symbols = ["Boom 500 Index", "Boom 1000 Index", "Crash 500 Index", "Crash 1000 Index"]
date_from = "2025-06-04"
date_to   = "2026-04-06"

utc_from = datetime.fromisoformat(date_from).replace(tzinfo=timezone.utc)
utc_to = datetime.fromisoformat(date_to).replace(tzinfo=timezone.utc)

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
        arr = None
        err = None
        try:
            arr = df.fetch_rates(sym, utc_from, utc_to)
        except Exception as e:
            err = f"Deriv falló: {e}"
            arr = None
        if arr is None:
            # Fallback a MT5 (misma cuenta/bróker, datos locales)
            print(f"  Deriv no disponible ({err}), intentando MT5...")
            mt5_conn = MT5Connector(cfg)
            try:
                if mt5_conn.connect():
                    import MetaTrader5 as mt5
                    all_rates = None
                    cursor = utc_from
                    while cursor < utc_to:
                        chunk_end = min(
                            datetime.fromtimestamp(
                                cursor.timestamp() + 50000 * 60, timezone.utc
                            ),
                            utc_to,
                        )
                        rates = mt5.copy_rates_range(
                            sym, mt5.TIMEFRAME_M1, cursor, chunk_end
                        )
                        if rates is not None and len(rates) > 0:
                            if all_rates is None:
                                all_rates = rates.copy()
                            else:
                                all_rates = np.concatenate([all_rates, rates])
                            print(
                                f"  Chunk {cursor.date()} -> {chunk_end.date()}: "
                                f"{len(rates)} bars"
                            )
                        cursor = chunk_end
                    mt5_conn.disconnect()
                    if all_rates is not None:
                        arr = all_rates
                        print(f"  MT5: {len(arr)} velas descargadas")
                else:
                    print("  MT5 no conectado")
            except Exception as e:
                print(f"  MT5 falló: {e}")
        if arr is None:
            print("NO DATA desde Deriv ni MT5")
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
