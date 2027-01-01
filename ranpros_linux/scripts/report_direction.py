"""Diagnóstico M1 con precios públicos. No lee tokens, no cotiza ni entrena."""
import argparse
import asyncio
import json
import sys
import time
from collections import Counter
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from modules.canonical_features import build_feature_matrix, FEATURE_NAMES
from modules.causal_model import CausalModel
from modules.causal_signal_engine import candles_from_deriv
from modules.deriv_connector import DerivConnector
from modules.deriv_signal_mapper import SYMBOL_MAP_DERIV
from modules.direction_audit import direction_report, first_touch
from modules.volatility_shadow import performance


def compare(candles, model, threshold, count, floor=0.5):
    """Compara dos hipótesis por vela con distancia idéntica y sin invertir el score."""
    mat = build_feature_matrix(candles)
    horizon = model.horizon_bars
    end = len(candles) - horizon
    stats = Counter()
    sides = {side: Counter() for side in ("BUY", "SELL")}
    pre_moves = {"up": Counter(), "down": Counter()}
    for i in range(max(90, end-count), end):
        if candles[i+horizon]["time"] - candles[i-90]["time"] != (90+horizon)*60:
            stats["gaps"] += 1
            continue
        if not mat["finite"][i]:
            stats["invalid"] += 1
            continue
        side = "BUY" if mat["direction"][i] > 0 else "SELL"
        sides[side]["bars"] += 1
        atr = float(mat["atr"][i])
        path = candles[i+1:i+1+horizon]
        entry = path[0]["open"]
        choice = "none"
        if mat["body_atr"][i] >= threshold:
            sides[side]["body_pass"] += 1
            features = dict(zip(FEATURE_NAMES, mat["X"][i]))
            score = model.predict_probability(features)
            risk = max(float(mat["risk_dist_atr"][i]), floor) * atr
            if score >= model.threshold and risk > 0:
                choice = side
                sides[side]["selected"] += 1
                if mat["risk_dist_atr"][i] <= 0:
                    sides[side]["selected_no_wick"] += 1
            if risk > 0:
                for name, direction in (("BUY", 1), ("SELL", -1)):
                    touch = first_touch(path, direction, risk, model.rr)
                    sides[name]["paired_" + touch] += 1
                    if choice == name:
                        sides[name]["selected_" + touch] += 1
        # Proxy de movimiento extremo en la M1 siguiente, no un spike de tick.
        if path[0]["high"] - entry >= 2*atr:
            pre_moves["up"][choice] += 1
        if entry - path[0]["low"] >= 2*atr:
            pre_moves["down"][choice] += 1
    return dict(skipped=stats, sides=sides, before_next_m1_2atr=pre_moves)


async def run(args):
    model = CausalModel.from_files(ROOT / "config" / "model_manifest.json")
    end = int(time.time() // 60) * 60
    start = end - (args.bars + model.horizon_bars + 180) * 60
    entries = json.loads((ROOT / "config" / "radar_symbols.json").read_text(encoding="utf-8"))
    conn = DerivConnector()
    if not await conn.connect():
        raise SystemExit("WebSocket público no disponible")
    report = {}
    try:
        for entry in entries["symbols"]:
            code = SYMBOL_MAP_DERIV[entry["symbol"]]
            if args.symbols and code not in args.symbols:
                continue
            raw = await conn.get_candles(code, start, end-1, 60)
            candles = candles_from_deriv(raw, now=end)
            if len(candles) < args.bars + model.horizon_bars + 90:
                report[code] = {"error": "historial incompleto", "bars": len(candles)}
                continue
            report[code] = compare(candles, model, entry["body_atr_threshold"], args.bars,
                                   args.sl_floor)
    finally:
        await conn.disconnect()
    if not report:
        raise SystemExit("Sin símbolos reconocidos")
    return dict(end_exclusive=end, bars=args.bars, horizon=model.horizon_bars,
                model=model.artifact_sha256, threshold=model.threshold, rr=model.rr,
                sl_floor=args.sl_floor, symbols=report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", help="Leer comparaciones acumuladas en el VPS, sin conectar")
    parser.add_argument("--v2", action="store_true", help="Decisiones independientes de Volatility en SQLite")
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument("--bars", type=int, default=1440)
    parser.add_argument("--sl-floor", type=float, default=0.5)
    parser.add_argument("--symbols", nargs="+", help="Códigos Deriv, ej. CRASH500 R_75")
    args = parser.parse_args()
    if not 1 <= args.bars <= 4500 or not np.isfinite(args.sl_floor) or args.sl_floor < 0:
        parser.error("Usa de 1 a 4500 velas y un piso ATR finito no negativo.")
    if args.hours <= 0:
        parser.error("--hours debe ser positivo")
    if args.v2 and not args.db:
        parser.error("--v2 requiere --db")
    fn = performance if args.v2 else direction_report
    result = fn(args.db, time.time()-args.hours*3600) if args.db else asyncio.run(run(args))
    print(json.dumps(result, indent=2, ensure_ascii=False))
