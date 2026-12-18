#!/usr/bin/env python3
"""Informe JSON de compatibilidad; no conecta con Deriv ni envía órdenes."""
import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from modules.compatibility_audit import compatibility_report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="/app/data/compatibility.sqlite3")
    parser.add_argument("--hours", type=float, default=None)
    parser.add_argument("--account")
    parser.add_argument("--model-sha")
    args = parser.parse_args()
    if args.hours is not None and args.hours <= 0:
        parser.error("--hours debe ser positivo")
    try:
        report = compatibility_report(args.db,
            since=time.time() - args.hours * 3600 if args.hours else 0,
            account=args.account, model_sha=args.model_sha)
    except Exception as exc:
        parser.exit(1, f"No se pudo leer el informe: {exc}\n")
    print(json.dumps(report, indent=2, ensure_ascii=False))
