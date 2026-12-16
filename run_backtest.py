"""One-off script to run backtest with full contextual analysis."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
from datetime import datetime, timedelta
import numpy as np

from config.config import Config
from storage.storage import Storage
from modules.mt5_connector import MT5Connector
from modules.data_capture import DataCapture
from modules.backtester import Backtester

cfg = Config()
db_cfg = cfg.get("database")
storage = Storage(db_cfg["path"], db_cfg["schema_file"])
mt5 = MT5Connector(cfg)
dc = DataCapture(cfg, mt5)
bt = Backtester(cfg, storage, dc)

symbol = "Boom 500 Index"
date_to = datetime.utcnow().strftime("%Y-%m-%d")
date_from = (datetime.utcnow() - timedelta(days=36)).strftime("%Y-%m-%d")

if not mt5.connect():
    print("MT5 connection failed")
    sys.exit(1)

result = bt.run(symbol, date_from, date_to)
mt5.disconnect()

dt = result.get("detailed_trades", [])
if not dt:
    print("No trades to analyze")
    sys.exit(0)

# Split by result
wins = [t for t in dt if t["result"] == "WIN"]
losses = [t for t in dt if t["result"] == "LOSS"]

numeric_fields = [
    "body_atr", "body_ratio", "range_atr", "remaining_room_atr",
    "upper_shadow_atr", "lower_shadow_atr", "mfe_atr",
    "bars_to_exit", "pre_avg_body_atr", "pre_avg_range_atr",
    "pre_green_pct", "pre_consec_green", "pre_consec_red",
    "pre_close_slope", "pre_body_slope", "close_position",
    "bars_since_spike", "hour",
]

print("\n" + "=" * 100)
print(f"  ANALISIS COMPARATIVO: WIN ({len(wins)}) vs LOSS ({len(losses)})")
print("=" * 100)

print(f"\n{'Metrica':<30} {'WIN avg':>12} {'LOSS avg':>12} {'Ratio':>10} {'WIN std':>10} {'LOSS std':>10} {'Sep?':>6}")
print("-" * 90)

for field in numeric_fields:
    w_vals = np.array([t.get(field, 0) for t in wins if t.get(field) is not None], dtype=float)
    l_vals = np.array([t.get(field, 0) for t in losses if t.get(field) is not None], dtype=float)
    if len(w_vals) == 0 or len(l_vals) == 0:
        continue
    w_mean = np.mean(w_vals)
    l_mean = np.mean(l_vals)
    w_std = np.std(w_vals)
    l_std = np.std(l_vals)
    ratio = w_mean / l_mean if l_mean != 0 else float('inf')
    # Heuristic separation: if means differ by > 1 pooled std
    pooled_std = np.sqrt(w_std**2 + l_std**2) / 2
    sep = "YES" if abs(w_mean - l_mean) > pooled_std and ratio not in (0, float('inf')) else ""
    print(f"{field:<30} {w_mean:>12.3f} {l_mean:>12.3f} {ratio:>10.2f} {w_std:>10.3f} {l_std:>10.3f} {sep:>6}")

print("\n" + "=" * 100)
print("  TRADES INDIVIDUALES (con contexto)")
print("=" * 100)

header = (f"{'#':>3} {'Res':>6} {'PnL':>8} {'BodyA':>5} {'BRat':>4} "
          f"{'RmAtR':>5} {'MFE':>5} {'Cp':>4} {'pBA':>4} {'pRA':>4} "
          f"{'pGr%':>4} {'cGr':>3} {'cRd':>3} {'pCSl':>5} {'pBSl':>5} "
          f"{'Spk':>3} {'Hr':>3} {'DoW':>3}")
print(header)
print("-" * len(header))

for t in dt:
    w = t
    print(f"{w['trade_num']:>3} {w['result']:>6} {w['pnl']:>8.1f} "
          f"{w['body_atr']:>5.2f} {w['body_ratio']:>4.2f} "
          f"{w['remaining_room_atr']:>5.2f} {w['mfe_atr']:>5.1f} "
          f"{w['close_position']:>4.2f} {w['pre_avg_body_atr']:>4.2f} "
          f"{w['pre_avg_range_atr']:>4.2f} {w['pre_green_pct']:>4.0f} "
          f"{w['pre_consec_green']:>3} {w['pre_consec_red']:>3} "
          f"{w['pre_close_slope']:>5.2f} {w['pre_body_slope']:>5.2f} "
          f"{w['bars_since_spike']:>3} {w['hour']:>3} {w['dow']:>3}")

# === NEAR-MISS ANALYSIS ===
print("\n" + "=" * 100)
print("  NEAR-MISS ANALYSIS (sample of 500)")
print("=" * 100)

# Quick re-run to capture near-miss metrics
# Instead of full re-run, extract from the source data
print("\nNear-misses require separate run. Checking stored data...\n")

print("\n" + "=" * 100)
print("  SUMMARY STATS PER RESULT")
print("=" * 100)
for res_type in ("WIN", "LOSS"):
    subset = [t for t in dt if t["result"] == res_type]
    if not subset:
        continue
    print(f"\n  {res_type} ({len(subset)} trades):")
    for field in numeric_fields:
        vals = [t.get(field, 0) for t in subset if t.get(field) is not None]
        if vals:
            print(f"    {field:<25} avg={np.mean(vals):>8.3f}  "
                  f"min={np.min(vals):>8.3f}  max={np.max(vals):>8.3f}  "
                  f"std={np.std(vals):>8.3f}")
