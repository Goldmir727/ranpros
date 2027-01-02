"""Ajuste offline de tres regresiones logísticas. Nunca activa el resultado."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from modules.causal_model import CausalModel
from modules.deriv_signal_mapper import VOLATILITY
from modules.volatility_model import (
    HEADS, FEATURE_NAMES, HORIZON, FLOOR, RR, COST_R, features, normalize,
    probabilities, decide, VolatilityModel,
)

DAY = 86400


def split_indices(t, valid, start, end):
    """El horizonte completo debe terminar antes del límite y sin huecos."""
    idx = np.flatnonzero(valid & (t >= start) & (t + HORIZON*60 < end))
    idx = idx[idx + HORIZON < len(t)]
    return idx[t[idx+HORIZON]-t[idx] == HORIZON*60]


def labels(rows, idx, risk):
    """Misma apertura, SL y RR en ambas direcciones. Doble toque: pérdida conservadora."""
    n = len(idx)
    entry = rows[idx+1, 1]
    tp = np.zeros((n, 2), bool)
    exits = np.zeros((n, 2), np.int16)
    reward = np.zeros((n, 2))
    ambiguous = np.zeros((n, 2), bool)
    for side, d in enumerate((1, -1)):
        active = np.arange(n)
        for step in range(1, HORIZON+1):
            if not len(active):
                break
            candle = rows[idx[active]+step]
            move = d*(candle[:, 1:] - entry[active, None])/risk[active, None]
            opening = move[:, 0]
            stop = np.minimum(move[:, 1], move[:, 2]) <= -1
            target = np.maximum(move[:, 1], move[:, 2]) >= RR
            hit = (opening >= RR) | ((opening > -1) & ~stop & target)
            done = hit | stop | (opening <= -1) | (step == HORIZON)
            closed = active[done]
            tp[closed, side] = hit[done]
            ambiguous[closed, side] = (stop & target & (opening > -1) & (opening < RR))[done]
            exits[closed, side] = step
            reward[closed, side] = np.where(hit, RR, np.where(
                stop | (opening <= -1), np.minimum(-1, opening), move[:, 3]))[done]
            active = active[~done]
    y = np.column_stack([tp, ~tp.any(axis=1)]).astype(float)
    return y, reward, exits, ambiguous


def scaler(x):
    lo, hi = np.quantile(x, [.005, .995], axis=0)
    clipped = np.clip(x, lo, hi)
    return dict(lo=lo.tolist(), hi=hi.tolist(), mean=clipped.mean(axis=0).tolist(),
                std=np.maximum(clipped.std(axis=0), 1e-9).tolist())


def fit(x, y, *, l2=.001):
    """Newton con regularización L2 fija. Ningún balanceo artificial de clases."""
    x = np.column_stack([x, np.ones(len(x))])
    regularizer = np.eye(x.shape[1]) * (len(x)*l2)
    regularizer[-1, -1] = 0
    weights = []
    for target in y.T:
        w = np.zeros(x.shape[1])
        for _ in range(15):
            p = 1/(1+np.exp(-np.clip(x @ w, -40, 40)))
            hessian = x.T @ (x * (p*(1-p))[:, None]) + regularizer
            delta = np.linalg.solve(hessian, x.T @ (p-target) + regularizer @ w)
            w -= delta
            if np.max(np.abs(delta)) < 1e-7:
                break
        weights.append(w.tolist())
    return weights


def dataset(folder, start, end, scales, *, training=False):
    groups = []
    for code in VOLATILITY.values():
        rows = np.load(folder / f"{code}.npy", allow_pickle=False)
        rows = rows[rows[:, 0] < end]
        # Contexto pasado permitido; ninguna vela posterior a la fase entra al cálculo.
        rows = rows[rows[:, 0] >= start-700*60]
        if (len(rows) < 700 or np.any(rows[:, 0] % 60) or (rows[:, 1:] <= 0).any()
                or (rows[:, 2] < rows[:, 1:].max(axis=1)).any()
                or (rows[:, 3] > rows[:, 1:].min(axis=1)).any()):
            raise ValueError(f"OHLC inválido o insuficiente: {code}")
        mat = features(rows)
        idx = split_indices(rows[:, 0], mat["finite"], start, end)
        if len(idx) < (end-start)/60 * .8:
            raise ValueError(f"Cobertura insuficiente: {code}, {len(idx)} elegibles")
        x = mat["X"][idx]
        if training:
            scales[code] = scaler(x)
        risk = np.maximum(mat["risk_dist_atr"][idx], FLOOR)*mat["atr"][idx]
        y, reward, exits, ambiguous = labels(rows, idx, risk)
        groups.append(dict(symbol=np.full(len(idx), code), t=rows[idx, 0].astype(np.int64),
                           x=normalize(x, scales[code]), y=y, reward=reward, exits=exits,
                           ambiguous=ambiguous, raw=x, direction=mat["direction"][idx]))
    return {k: np.concatenate([g[k] for g in groups]) for k in groups[0]}


def evaluate(data, action):
    """Una posición teórica por símbolo y espera mínima de cinco minutos."""
    picks = []
    next_time = {}
    for i in np.flatnonzero(action != 2):
        sym, t = data["symbol"][i], data["t"][i]
        if t >= next_time.get(sym, 0):
            picks.append(i)
            next_time[sym] = t + 60 * max(5, int(data["exits"][i, action[i]]))
    ids = np.asarray(picks, dtype=int)
    sides = action[ids]
    gross = data["reward"][ids, sides]
    net = gross - COST_R
    daily = [round(float(net[data["t"][ids]//DAY == day].sum()), 4)
             for day in np.unique(data["t"]//DAY)]
    return dict(decisions=dict(zip(HEADS, np.bincount(action, minlength=3).tolist())),
                samples=len(action), trades=len(ids), buy=int((sides == 0).sum()),
                sell=int((sides == 1).sum()), ambiguous=int(data["ambiguous"][ids, sides].sum()),
                gross_r=round(float(gross.sum()), 4), net_r=round(float(net.sum()), 4),
                net_r_per_trade=round(float(net.mean()), 5) if len(ids) else None,
                net_r_at_cost_010=round(float((gross-.10).sum()), 4), daily_net_r=daily)


def encode(path, data):
    # Bytes estables frente a autocrlf.
    path.write_bytes(json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False,
                                separators=(",", ":")).encode("utf-8"))
    return hashlib.sha256(path.read_bytes()).hexdigest()


def score_summary(scores):
    return dict(buy_higher=int((scores[:, 0] > scores[:, 1]).sum()),
                sell_higher=int((scores[:, 1] > scores[:, 0]).sum()),
                max_by_head=scores.max(axis=0).tolist(),
                mean_by_head=scores.mean(axis=0).tolist())


def run(folder, output):
    if output.exists():
        raise FileExistsError("Elige un directorio nuevo. No se sobrescriben modelos congelados.")
    end = int(np.load(folder / "R_10.npy", allow_pickle=False)[-1, 0])+60
    if end % DAY:
        raise ValueError("El historial debe terminar a medianoche UTC")
    start, val, test = end-42*DAY, end-14*DAY, end-7*DAY
    quality = {}
    for code in VOLATILITY.values():
        raw = np.load(folder / f"{code}.npy", allow_pickle=False)
        if (raw.ndim != 2 or raw.shape[1] != 5 or not np.all(np.isfinite(raw))
                or not np.all(np.diff(raw[:, 0]) > 0) or raw[-1, 0] != end-60
                or raw[0, 0] > start or np.any(raw[:, 0] % 60)):
            raise ValueError(f"Historial inválido: {code}")
        n = int((raw[:, 0] >= start).sum())
        quality[code] = {"bars": n, "missing": 42*1440-n}
    scales = {}
    train = dataset(folder, start, val, scales, training=True)
    weights = fit(train["x"], train["y"])
    base_rates = train["y"].mean(axis=0)
    counts = {"train": len(train["t"])}
    del train
    validation = dataset(folder, val, test, scales)
    counts["validation"] = len(validation["t"])
    estimates = probabilities(validation["x"], weights)
    candidates = []
    for edge in (0., .025, .05):
        for separation in (.01, .03):
            for veto in (.30, .50):
                policy = dict(min_edge_r=edge, min_separation=separation, veto=veto)
                stats = evaluate(validation, decide(estimates, policy))
                candidates.append(dict(policy=policy, **stats))
    eligible = [c for c in candidates if c["trades"] >= 100 and min(c["buy"], c["sell"]) >= 20]
    # La política se congela aquí. Sin evidencia suficiente sigue siendo diagnóstico.
    chosen = max(eligible, key=lambda c: c["net_r"]) if eligible else candidates[0]
    del validation
    dates = [datetime.fromtimestamp(t, timezone.utc).date().isoformat() for t in (start, val, test, end)]
    artifact = dict(type="volatility_m1_logistic_3", version=f"volatility_v2_{dates[-1]}",
                    heads=HEADS, features=FEATURE_NAMES, scales=scales, weights=weights,
                    horizon=HORIZON, rr=RR, floor=FLOOR, cost_r=COST_R,
                    policy=chosen["policy"], dates_utc=dates)
    output.mkdir(parents=True)
    sha = encode(output / "model.json", artifact)
    encode(output / "manifest.json", dict(sha256=sha, mode="shadow", version=artifact["version"]))
    frozen = VolatilityModel.load(output)
    holdout = dataset(folder, test, end, frozen.scales)
    counts["test"] = len(holdout["t"])
    scores = probabilities(holdout["x"], frozen.weights)
    actions = decide(scores, frozen.policy)
    benchmark = CausalModel.from_files(ROOT / "config" / "model_manifest.json")
    x = holdout["raw"]
    old = ((np.clip(x, benchmark.clip_lo, benchmark.clip_hi)-benchmark.means)/benchmark.scales)
    p1 = 1/(1+np.exp(-np.clip(old @ benchmark.weights + benchmark.bias, -40, 40)))
    baseline = np.where((x[:, 0] >= .20) & (p1 >= benchmark.threshold),
                        np.where(holdout["direction"] > 0, 0, 1), 2)
    summary = dict(sha256=sha, dates_utc=dates, counts=counts, quality=quality, cost_r=COST_R,
                   numpy_version=np.__version__,
                   horizon=HORIZON, purge_minutes=HORIZON, rr=RR, sl_floor_atr=FLOOR,
                   data_sha256={s: hashlib.sha256((folder/f"{s}.npy").read_bytes()).hexdigest()
                                for s in VOLATILITY.values()},
                   heads=HEADS, prevalence_train=base_rates.tolist(), validation=candidates,
                   chosen=chosen, eligible_policies=len(eligible),
                   validation_above_cash=bool(eligible and chosen["net_r"] > 0),
                   test=dict(candidate=evaluate(holdout, actions), v1=evaluate(holdout, baseline),
                             scores=score_summary(scores),
                             v1_sha=benchmark.artifact_sha256, abstain_net_r=0,
                             brier=np.mean((scores-holdout["y"])**2, axis=0).tolist(),
                             brier_constant=np.mean((base_rates-holdout["y"])**2, axis=0).tolist(),
                             by_symbol={}))
    for sym in VOLATILITY.values():
        mask = holdout["symbol"] == sym
        summary["test"]["by_symbol"][sym] = evaluate({k:v[mask] for k,v in holdout.items()}, actions[mask])
    (output/"evaluation.json").write_text(json.dumps(summary, indent=2, allow_nan=False), encoding="utf-8")
    print(json.dumps(dict(counts=counts, sha=sha, validation=chosen, test=summary["test"]["candidate"],
                          v1=summary["test"]["v1"]), indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--folder", type=Path, default=ROOT/"data"/"volatility")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    run(args.folder, args.output)
