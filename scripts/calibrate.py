"""One-off script to train probability calibration from historical trades."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))

from config.config import Config
from storage.storage import Storage
from modules.calibrator import Calibrator


def main():
    cfg = Config()
    db_cfg = cfg.get("database")
    storage = Storage(db_cfg["path"], db_cfg["schema_file"])

    symbol = None
    if len(sys.argv) > 1:
        symbol = sys.argv[1]
        print(f"Calibrating for symbol: {symbol}")
    else:
        print("Calibrating across all symbols")

    calibrator = Calibrator(storage, symbol=symbol)
    result = calibrator.train(min_samples=10)

    if result["status"] == "skipped":
        print(f"  SKIPPED: {result['reason']} (n={result['n']})")
        print("  Need at least 10 closed trades in feature_store.")
        sys.exit(1)

    print(f"\n  Status:      {result['status']}")
    print(f"  Trades:      {result['n']}")
    print(f"  Brier score: {result['brier']:.4f}")
    print(f"  Coefficient: {result['coeff']:.4f}")
    print(f"  Intercept:   {result['intercept']:.4f}")
    print(f"  Version:     {result['version']}")

    print(f"\n  Calibration examples:")
    for raw in [20, 30, 40, 50, 60, 70, 80]:
        cal = calibrator.transform(raw)
        dec = calibrator.get_decile_winrate(raw)
        print(f"    raw={raw:>2}% → calibrated={cal:>5.1f}%  (decile_winrate={dec}%)")


if __name__ == "__main__":
    main()
