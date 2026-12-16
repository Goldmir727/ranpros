#!/usr/bin/env python3
"""Backtest offline corregido sobre el periodo de prueba reservado.

Usa las mismas features causales y el mismo simulador que el entrenamiento
(``train_causal_model.py``). No reentrena, no elige umbrales, no escribe en la
base de datos ni envia ordenes.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

import numpy as np


ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

try:
    from modules.canonical_features import FEATURE_NAMES, build_feature_matrix
    from modules.causal_validation import (
        independent_metrics, label_candidates, portfolio_metrics,
    )
    from train_causal_model import CFG, HORIZON, RR, SYMBOLS, heuristic_mask, strict_mask
except ImportError as exc:
    raise SystemExit(f"Falta una dependencia para ejecutar el backtest: {exc}")


def main() -> None:
    db_path = ROOT / "data" / "radar.db"
    model_path = ROOT / "data" / "causal_logistic_v1.json"
    report_path = ROOT / "data" / "offline_validation_report.json"
    for path in (db_path, model_path, report_path):
        if not path.exists():
            raise SystemExit(f"No existe {path}. Ejecuta primero train_causal_model.py")

    artifact = json.loads(model_path.read_text(encoding="utf-8"))
    report = json.loads(report_path.read_text(encoding="utf-8"))
    if artifact.get("feature_names") != FEATURE_NAMES:
        raise SystemExit("El artefacto no coincide con el esquema canonico actual")
    weights = np.asarray(artifact["weights"], dtype=np.float64)
    bias = float(artifact["bias"])
    threshold = float(artifact["threshold"])
    lo = np.asarray(artifact["clip_lo"], dtype=np.float64)
    hi = np.asarray(artifact["clip_hi"], dtype=np.float64)
    means = np.asarray(artifact["means"], dtype=np.float64)
    scales = np.asarray(artifact["scales"], dtype=np.float64)
    test_start = datetime.fromisoformat(report["data"]["test_start_utc"]).timestamp()

    def score(X: np.ndarray) -> np.ndarray:
        z = (np.clip(X, lo, hi) - means) / scales
        return 1.0 / (1.0 + np.exp(-np.clip(z @ weights + bias, -500, 500)))

    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    parts, bar_times = [], {}
    for symbol in SYMBOLS:
        # Un dia de contexto previo es suficiente para ATR M1/M5/M15 y 5 velas.
        raw = con.execute(
            "SELECT time,open,high,low,close,tick_volume,spread FROM rates "
            "WHERE symbol=? AND timeframe='M1' AND time>=? ORDER BY time",
            (symbol, int(test_start - 86400)),
        ).fetchall()
        if not raw:
            continue
        arr = np.asarray(raw, dtype=np.float64)
        mat = build_feature_matrix([tuple(row) for row in arr])
        t = arr[:, 0]
        body_atr = mat["body_atr"]
        th = float(CFG["detection"]["body_atr_threshold"][symbol])
        mask = (t >= test_start) & mat["finite"] & (body_atr >= th) & (mat["risk_dist_atr"] > 0)
        idx = np.flatnonzero(mask)
        if len(idx) == 0:
            continue
        X = mat["X"][idx]
        dirs = mat["direction"][idx]
        lbl = label_candidates(
            t, arr[:, 1], arr[:, 2], arr[:, 3], arr[:, 4], arr[:, 6],
            mat["atr"], mat["direction"], mat["risk_dist_atr"], idx,
            rr=RR, horizon=HORIZON,
        )
        ok = np.isfinite(lbl["net_r"])
        idx, X, dirs = idx[ok], X[ok], dirs[ok]
        bar_times[symbol] = t
        parts.append({
            "X": X, "direction": dirs,
            "win": lbl["win"][ok], "net_r": lbl["net_r"][ok],
            "exit_idx": lbl["exit_idx"][ok], "times": t[idx],
            "symbols": np.full(len(idx), symbol, dtype=object),
        })

    if not parts:
        raise SystemExit("No hay senales en el periodo de prueba")
    te = {k: np.concatenate([p[k] for p in parts]) for k in parts[0]}
    X, tte = te["X"], te["times"]
    y, r = te["win"], te["net_r"]
    probs = score(X)
    hsel = np.zeros(len(y), dtype=bool)
    for symbol in SYMBOLS:
        m = te["symbols"] == symbol
        if np.any(m):
            hsel[m] = heuristic_mask(X[m], te["direction"][m], symbol)
    policies = {
        "todos_los_candidatos": np.ones(len(y), dtype=bool),
        "heuristico_configurado": hsel,
        "heuristico_estricto": strict_mask(X),
        "ml_causal": probs >= threshold,
    }

    print("BACKTEST CAUSAL - SOLO PRUEBA RESERVADA")
    print(report["data"]["test_start_utc"], "->", report["data"]["t_max_utc"])
    print(f"Umbral fijado en validacion: {threshold:.2f} | AUC prueba: {report['model']['auc_test']:.4f}")
    for name, sel in policies.items():
        m = independent_metrics(y[sel], r[sel], tte[sel])
        port = portfolio_metrics(
            tte[sel], te["symbols"][sel], te["exit_idx"][sel], r[sel], bar_times,
            initial_balance=10000.0, risk_pct=float(CFG["safety"]["risk_per_trade_pct"]),
            cooldown_sec=int(CFG["safety"]["general_cooldown_sec"]),
            max_signals_per_hour=int(CFG["safety"]["max_signals_per_hour"]),
            daily_loss_limit_pct=float(CFG["safety"]["daily_loss_limit_pct"]),
            max_drawdown_pct=float(CFG["safety"]["max_drawdown_pct"]),
        )
        print(
            f"{name:24s} n={m['trades']:6d} WR={m['winrate_pct']:5.1f}% "
            f"avgR={m['avg_r']:+.4f} | cartera n={port['accepted_trades']:4d} "
            f"PnL=${port['net_pnl']:+.2f} DD={port['max_drawdown_pct']:.2f}%"
        )
    con.close()


if __name__ == "__main__":
    main()
