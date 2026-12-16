#!/usr/bin/env python3
"""Entrena y valida un modelo causal usando solo velas OHLC historicas.

No modifica la base de datos ni activa modelos. Genera:
  data/causal_logistic_v1.json          (pesos, scaler y umbral para revisar)
  data/offline_validation_report.json   (metricas y split temporal)

Split temporal con purga de una hora: entrenamiento -> validacion -> prueba.
El umbral se elige SOLO en validacion y se reporta una vez en prueba.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import yaml
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import brier_score_loss, log_loss, roc_auc_score

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from modules.canonical_features import FEATURE_NAMES, build_feature_matrix
from modules.causal_validation import (
    independent_metrics,
    label_candidates,
    portfolio_metrics,
)

DB = ROOT / "data" / "radar.db"
CFG = yaml.safe_load((ROOT / "config" / "settings.yaml").read_text(encoding="utf-8"))
MODEL_PATH = ROOT / "data" / "causal_logistic_v1.json"
REPORT_PATH = ROOT / "data" / "offline_validation_report.json"

SYMBOLS = list(CFG["symbols"]["active"])
TRAIN_FRACTION = 0.65
VAL_FRACTION = 0.17
PURGE_SECONDS = 3600
RR = float(CFG["risk"].get("tp_rr_ratio", 1.5))
HORIZON = int(CFG["risk"]["time_based_exit"].get("max_bars", 60))
SAMPLE_STEP = 5
RANDOM_SEED = 20261216


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def sanitize(obj):
    if isinstance(obj, dict):
        return {str(k): sanitize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [sanitize(v) for v in obj]
    if isinstance(obj, (np.floating, float)):
        x = float(obj)
        return x if np.isfinite(x) else None
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, np.ndarray):
        return sanitize(obj.tolist())
    return obj


def heuristic_mask(X: np.ndarray, direction: np.ndarray, symbol: str) -> np.ndarray:
    det = CFG["detection"]
    c = {n: i for i, n in enumerate(FEATURE_NAMES)}
    body = X[:, c["body_atr_ratio"]]
    br = X[:, c["body_ratio"]]
    room = X[:, c["remaining_room_atr"]]
    us = X[:, c["upper_shadow_atr"]]
    ls = X[:, c["lower_shadow_atr"]]
    cp = X[:, c["close_position"]]
    shadow = float(det["max_lower_shadow_atr"][symbol])
    buy = direction > 0
    return (
        (body >= float(det["body_atr_threshold"][symbol]))
        & (br <= float(det["max_body_ratio"][symbol]))
        & (room >= float(det["min_remaining_room_atr"][symbol]))
        & np.where(buy, (ls < shadow) & (cp < float(det["max_close_position"][symbol])),
                   (us < shadow) & (cp > float(det["min_close_position_sell"][symbol])))
    )


def strict_mask(X: np.ndarray) -> np.ndarray:
    c = {n: i for i, n in enumerate(FEATURE_NAMES)}
    return ((X[:, c["body_atr_ratio"]] >= 0.8)
            & (X[:, c["body_ratio"]] <= 0.6)
            & (X[:, c["remaining_room_atr"]] >= 0.6))


def auc_safe(y: np.ndarray, score: np.ndarray) -> float:
    return float(roc_auc_score(y, score)) if len(np.unique(y)) == 2 else 0.5


def calibration_summary(y: np.ndarray, p: np.ndarray) -> dict:
    bins = np.linspace(0.0, 1.0, 11)
    ece, brier_sum = 0.0, 0.0
    rows = []
    for a, b in zip(bins[:-1], bins[1:]):
        mask = (p >= a) & (p < b if b < 1.0 else p <= b)
        if not np.any(mask):
            continue
        weight = float(np.mean(mask))
        predicted = float(np.mean(p[mask]))
        observed = float(np.mean(y[mask]))
        ece += weight * abs(predicted - observed)
        brier_sum += weight * (predicted - observed) ** 2
        rows.append({"bin": [round(float(a), 1), round(float(b), 1)],
                     "n": int(np.sum(mask)), "predicted_win_pct": round(predicted * 100, 2),
                     "observed_win_pct": round(observed * 100, 2)})
    return {
        "brier": round(float(brier_score_loss(y, p)), 5),
        "ece": round(ece, 5),
        "mean_predicted_pct": round(float(np.mean(p)) * 100, 2),
        "observed_win_pct": round(float(np.mean(y)) * 100, 2),
        "bins": rows,
    }


def main() -> None:
    np.random.seed(RANDOM_SEED)
    if not DB.exists():
        raise SystemExit(f"No existe {DB}")
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    all_t = con.execute("SELECT MIN(time), MAX(time) FROM rates WHERE timeframe='M1'").fetchone()
    if not all_t or all_t[0] is None:
        raise SystemExit("rates M1 vacio")
    t_min, t_max = float(all_t[0]), float(all_t[1])
    train_boundary = t_min + (t_max - t_min) * TRAIN_FRACTION
    val_boundary = t_min + (t_max - t_min) * (TRAIN_FRACTION + VAL_FRACTION)

    bar_times: dict[str, np.ndarray] = {}
    train_parts, val_parts, test_parts = [], [], []

    for symbol in SYMBOLS:
        raw = con.execute(
            "SELECT time,open,high,low,close,tick_volume,spread FROM rates "
            "WHERE symbol=? AND timeframe='M1' ORDER BY time", (symbol,)
        ).fetchall()
        if len(raw) < 1000:
            print(f"OMITIDO {symbol}: historial insuficiente ({len(raw)})")
            continue
        arr = np.asarray(raw, dtype=np.float64)
        t, o, h, l, c = arr[:, 0], arr[:, 1], arr[:, 2], arr[:, 3], arr[:, 4]
        spread = arr[:, 6]
        bar_times[symbol] = t
        candles = [(arr[k, 0], arr[k, 1], arr[k, 2], arr[k, 3], arr[k, 4]) for k in range(len(arr))]
        mat = build_feature_matrix(candles)
        X = mat["X"]
        direction = mat["direction"]
        body_atr = mat["body_atr"]
        threshold = float(CFG["detection"]["body_atr_threshold"][symbol])
        # risk_dist_atr == 0 no permite definir un SL valido (la apertura es
        # el extremo de la vela). Se excluye antes de muestrear.
        candidate = mat["finite"] & (body_atr >= threshold) & (mat["risk_dist_atr"] > 0)
        sample = candidate & (np.arange(len(t)) % SAMPLE_STEP == 0)
        # Train / val: muestreo sistematico. Test: todos los candidatos.
        train_lbl, val_lbl, test_lbl = [], [], []
        tr_mask = sample & (t < train_boundary - PURGE_SECONDS)
        va_mask = sample & (t >= train_boundary) & (t < val_boundary - PURGE_SECONDS)
        te_mask = candidate & (t >= val_boundary)
        for mask, phase, lbl_list in [
            (tr_mask, "train", train_lbl),
            (va_mask, "val", val_lbl),
            (te_mask, "test", test_lbl),
        ]:
            idx = np.flatnonzero(mask)
            if len(idx) == 0:
                continue
            lbl = label_candidates(t, o, h, l, c, spread, mat["atr"], direction,
                                   mat["risk_dist_atr"], idx, rr=RR, horizon=HORIZON)
            ok = np.isfinite(lbl["net_r"])
            idx = idx[ok]
            lbl_list.append({
                "X": X[idx], "win": lbl["win"][ok], "net_r": lbl["net_r"][ok],
                "exit_idx": lbl["exit_idx"][ok], "exit_reason": lbl["exit_reason"][ok],
                "times": t[idx],
                "direction": direction[idx],
                "symbols": np.full(len(idx), symbol, dtype=object),
            })
            print(f"{phase:5s} {symbol:18s}: {len(idx):6d} muestras")
        train_parts.append(train_lbl)
        val_parts.append(val_lbl)
        test_parts.append(test_lbl)
        # Liberar matrices grandes al cambiar de simbolo.
        del mat, X, candles

    def stack_parts(groups):
        parts = [item for group in groups for item in group]
        if not parts:
            raise SystemExit("Sin datos para una fase")
        return {k: np.concatenate([p[k] for p in parts]) for k in parts[0]}

    tr, va, te = stack_parts(train_parts), stack_parts(val_parts), stack_parts(test_parts)
    Xtr, ytr, rtr, ttr = tr["X"], tr["win"].astype(int), tr["net_r"], tr["times"]
    Xva, yva, rva, tva = va["X"], va["win"].astype(int), va["net_r"], va["times"]
    Xte, yte, rte, tte = te["X"], te["win"].astype(int), te["net_r"], te["times"]

    # Ajuste de scaler SOLO con entrenamiento; recorte de colas aprende de train.
    lo = np.quantile(Xtr, 0.001, axis=0)
    hi = np.quantile(Xtr, 0.999, axis=0)
    Xtr_c = np.clip(Xtr, lo, hi)
    means = np.mean(Xtr_c, axis=0)
    scales = np.std(Xtr_c, axis=0)
    scales = np.where(scales < 1e-10, 1.0, scales)

    def transform(X: np.ndarray) -> np.ndarray:
        return (np.clip(X, lo, hi) - means) / scales

    clf = LogisticRegression(C=0.1, solver="lbfgs", max_iter=1000, random_state=RANDOM_SEED)
    clf.fit(transform(Xtr), ytr)
    weights = clf.coef_.ravel().astype(np.float64)
    bias = float(clf.intercept_[0])

    def score(X: np.ndarray) -> np.ndarray:
        return clf.predict_proba(transform(X))[:, 1]

    p_tr, p_va, p_te = score(Xtr), score(Xva), score(Xte)

    # Umbral elegido en validacion: mejor R medio con muestra minima.
    # La base de aciertos es ~6%: un minimo de 500 senales dejaria fuera
    # toda la cola util de probabilidad. Se exige una muestra pequena pero
    # explicita para que el umbral no se elija con 2-3 casos aislados.
    min_val = max(30, int(len(yva) * 0.005))
    candidates = np.round(np.arange(0.05, 0.901, 0.01), 2)
    val_table = []
    best = None
    for th in candidates:
        sel = p_va >= th
        n = int(np.sum(sel))
        if n < min_val:
            val_table.append({"threshold": float(th), "trades": n, "eligible": False})
            continue
        m = independent_metrics(va["win"][sel], rva[sel], tva[sel])
        row = {"threshold": float(th), "eligible": True, **m}
        val_table.append(row)
        if best is None or m["avg_r"] > best["avg_r"]:
            best = {**row}
    if best is None:
        chosen_threshold = 0.60
    else:
        chosen_threshold = float(best["threshold"])

    # Evaluar en prueba, sin volver a ajustar nada.
    hsel_all = np.zeros(len(yte), dtype=bool)
    for sym in SYMBOLS:
        m = te["symbols"] == sym
        if np.any(m):
            hsel_all[m] = heuristic_mask(Xte[m], te["direction"][m], sym)
    ssel_all = strict_mask(Xte)
    policies = {
        "todos_los_candidatos": np.ones(len(yte), dtype=bool),
        "heuristico_configurado": hsel_all,
        "heuristico_estricto": ssel_all,
        "ml_causal": p_te >= chosen_threshold,
    }

    report_policies = {}
    for name, sel in policies.items():
        sel = sel & np.isfinite(rte)
        report_policies[name] = {
            "independiente": independent_metrics(te["win"][sel], rte[sel], tte[sel]),
            "cartera": portfolio_metrics(
                tte[sel], te["symbols"][sel], te["exit_idx"][sel], rte[sel], bar_times,
                initial_balance=10000.0, risk_pct=float(CFG["safety"]["risk_per_trade_pct"]),
                cooldown_sec=int(CFG["safety"]["general_cooldown_sec"]),
                max_signals_per_hour=int(CFG["safety"]["max_signals_per_hour"]),
                daily_loss_limit_pct=float(CFG["safety"]["daily_loss_limit_pct"]),
                max_drawdown_pct=float(CFG["safety"]["max_drawdown_pct"]),
            ),
        }
    ml_selected = p_te >= chosen_threshold
    ml_by_symbol = {}
    for sym in SYMBOLS:
        m = ml_selected & (te["symbols"] == sym)
        ml_by_symbol[sym] = independent_metrics(te["win"][m], rte[m], tte[m])
    reasons, counts = np.unique(te["exit_reason"][ml_selected], return_counts=True)
    threshold_diagnostics = []
    for th in (0.18, 0.20, 0.22, 0.24, 0.26, 0.29, 0.30, 0.32, 0.35, 0.40):
        sel = p_te >= th
        m = independent_metrics(te["win"][sel], rte[sel], tte[sel])
        threshold_diagnostics.append({"threshold": th, **m})

    report = {
        "model_version": "causal_logistic_v1",
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "data": {
            "db": str(DB.name), "source": "rates M1 OHLC + spread",
            "features": FEATURE_NAMES, "feature_count": len(FEATURE_NAMES),
            "rr": RR, "horizon_bars": HORIZON, "sample_step_train_val": SAMPLE_STEP,
            "t_min_utc": iso(t_min), "t_max_utc": iso(t_max),
            "train_end_utc": iso(train_boundary), "test_start_utc": iso(val_boundary),
            "purge_seconds": PURGE_SECONDS,
        },
        "model": {
            "train_samples": int(len(ytr)), "train_wins": int(np.sum(ytr)),
            "val_samples": int(len(yva)), "val_wins": int(np.sum(yva)),
            "test_samples": int(len(yte)), "test_wins": int(np.sum(yte)),
            "auc_train": round(auc_safe(ytr, p_tr), 4),
            "auc_val": round(auc_safe(yva, p_va), 4),
            "auc_test": round(auc_safe(yte, p_te), 4),
            "logloss_val": round(float(log_loss(yva, np.clip(p_va, 1e-7, 1 - 1e-7))), 5),
            "logloss_test": round(float(log_loss(yte, np.clip(p_te, 1e-7, 1 - 1e-7))), 5),
            "brier_test": round(float(brier_score_loss(yte, p_te)), 5),
            "calibration_val": calibration_summary(yva, p_va),
            "calibration_test": calibration_summary(yte, p_te),
        },
        "threshold_selection": {
            "source": "validation only", "chosen": chosen_threshold,
            "min_trades": min_val, "chosen_metrics": best,
            "grid": val_table,
        },
        "test_policies": report_policies,
        "diagnostics_post_umbral": {
            "nota": "Solo diagnostico; el umbral fue elegido exclusivamente en validacion.",
            "ml_por_simbolo": ml_by_symbol,
            "ml_exit_reasons": {str(k): int(v) for k, v in zip(reasons, counts)},
            "sensibilidad_umbral_en_prueba": threshold_diagnostics,
        },
        "limitations": [
            "Etiquetas simuladas con velas M1, no resultados de cuenta real.",
            "Riesgo de huecos y ambiguedad intravela resuelto de forma conservadora (SL primero).",
            "El coste usa spread historico como ida y vuelta; no incluye comisiones no registradas.",
            "La ejecucion real necesita aplicar el mismo modelo, umbral y filtros via SignalGenerator.",
            "El artefacto no se activa en model_registry ni envia ordenes.",
        ],
    }
    MODEL_PATH.write_text(json.dumps(sanitize({
        "model_type": "logistic_causal_v1",
        "version": "causal_logistic_v1",
        "feature_names": FEATURE_NAMES,
        "weights": weights, "bias": bias,
        "clip_lo": lo, "clip_hi": hi, "means": means, "scales": scales,
        "threshold": chosen_threshold,
        "rr": RR, "horizon_bars": HORIZON,
        "metrics": report["model"],
    }), indent=2, allow_nan=False), encoding="utf-8")
    REPORT_PATH.write_text(json.dumps(sanitize(report), indent=2, allow_nan=False), encoding="utf-8")

    print("\n=== RESULTADO TEMPORAL (prueba reservada) ===")
    print(f"AUC train={report['model']['auc_train']}  val={report['model']['auc_val']}  test={report['model']['auc_test']}")
    print(f"Umbral elegido en validacion: {chosen_threshold:.2f}")
    for name, result in report_policies.items():
        ind = result["independiente"]
        port = result["cartera"]
        print(f"{name:24s} n={ind['trades']:6d} WR={ind['winrate_pct']:5.1f}% "
              f"avgR={ind['avg_r']:+.4f} totalR={ind['total_r']:+.1f} | "
              f"cartera: n={port['accepted_trades']:4d} PnL=${port['net_pnl']:+.2f} "
              f"DD={port['max_drawdown_pct']:.1f}%")
    print(f"\nGuardado: {MODEL_PATH.name} y {REPORT_PATH.name}")
    con.close()


if __name__ == "__main__":
    main()
