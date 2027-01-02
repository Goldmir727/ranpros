"""Ajuste independiente por índice. Las etiquetas de spike solo provienen de ticks reales."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from modules.path_model import (BOOM_CRASH, CODES, DELAY, FLOOR, LAST, PATH_HEADS, SPEC,
                                PathModel, paths, spike_labels, spike_scores)
from modules.volatility_model import features, normalize, probabilities
from scripts.fetch_paths import BLOCKS, DAY, END, FOLDER, block_start
from scripts.train_volatility import encode, fit, scaler

VOL_DATA = ROOT/"data"/"volatility"
PHASES = ("train", "validation", "test")


def bounds(code):
    # Las series de Volatility reutilizan solo la parte de entrenamiento de v2.
    start = END-28*DAY if code in BOOM_CRASH else END
    return [start+i*DAY for i in (0, 14, 21, 28)]


def read_m1(code, start, end):
    folder = FOLDER if code in BOOM_CRASH else VOL_DATA
    raw = np.load(folder/f"{code}.npy", mmap_mode="r", allow_pickle=False)
    a, b = np.searchsorted(raw[:, 0], [start-700*60, end])
    rows = np.asarray(raw[a:b])
    t = rows[:, 0]
    if (len(rows) < .9*(end-start)/60 or not np.isfinite(rows).all()
            or np.any(t % 60) or np.any(np.diff(t) <= 0) or (rows[:, 3] <= 0).any()
            or (rows[:, 2] < rows[:, 1:].max(axis=1)).any()
            or (rows[:, 3] > rows[:, 1:].min(axis=1)).any()):
        raise ValueError(f"M1 insuficientes o inválidas: {code}")
    return rows


def select(t, valid, start, end):
    idx = np.flatnonzero(valid & (t >= start) & (t + LAST*60 < end))
    idx = idx[idx+LAST < len(t)]
    return idx[t[idx+LAST]-t[idx] == LAST*60]


def tick_targets(code, times, start, end):
    digest = hashlib.sha256()
    ids, y, ticks_read = [], [], 0
    starts = times+(1+DELAY)*60
    for block in BLOCKS:
        left = block_start(block)
        if not start <= left < end:
            continue
        ticks = np.load(FOLDER/"ticks"/f"{code}_{block:03}.npy", allow_pickle=False)
        digest.update(ticks.tobytes())
        ticks_read += len(ticks)
        indices = np.flatnonzero((starts >= left) & (starts+300 <= left+1920))
        results = spike_labels(ticks, starts[indices], code)
        valid = results[:, 0] >= 0
        ids.extend(indices[valid])
        y.extend(results[valid])
    if len(ids) < (end-start)/DAY*40:
        raise ValueError(f"Pocos intervalos de ticks completos para {code}: {len(ids)}")
    return np.asarray(ids), np.asarray(y, float), dict(ticks=ticks_read, tick_sha=digest.hexdigest())


def dataset(code, phase):
    cuts = bounds(code)
    j = PHASES.index(phase)
    start, end = cuts[j:j+2]
    rows = read_m1(code, start, end)
    mat = features(rows)
    idx = select(rows[:, 0], mat["finite"], start, end)
    if len(idx) < .8*(end-start)/60:
        raise ValueError(f"Historial discontinuo o insuficiente en {code}")
    risk = np.maximum(FLOOR, mat["risk_dist_atr"][idx])*mat["atr"][idx]
    hits = paths(rows, idx, risk)
    times = rows[idx, 0].astype(np.int64)
    info = dict(m1=int((rows[:, 0] >= start).sum()), samples=len(idx),
                input_sha=hashlib.sha256(rows.tobytes()).hexdigest(),
                ambiguous=(hits == -1).sum(axis=0).tolist())
    data = dict(raw=mat["X"][idx], path=(hits == 1).astype(float), info=info, times=times)
    if code in BOOM_CRASH:
        ids, y, extra = tick_targets(code, times, start, end)
        info.update(**extra, spike_samples=len(ids))
        data.update(ids=ids, spike=y)
    return data


def train(data):
    scale = scaler(data["raw"])
    x = normalize(data["raw"], scale)
    y = data["path"]
    model = dict(scale=scale, path=dict(weights=fit(x, y), base=y.mean(axis=0).tolist()))
    if "spike" in data:
        sx, sy = x[data["ids"]], data["spike"]
        rest = sy[:, 0] == 0
        if min(sy[:, 0].sum(), sy[rest, 1].sum(), (sy[:, 1] == 0).sum()) < 10:
            raise ValueError("Pocos eventos para el ajuste")
        # Muestra menor y correlación entre ventanas: regularización más fuerte.
        w1 = fit(sx, sy[:, :1], l2=.1)
        w2 = fit(sx[rest], sy[rest, 1:], l2=.1)
        model["spike"] = dict(weights=w1+w2, base=sy.mean(axis=0).tolist())
    return model


def metrics(y, p, base, times, horizon, threshold):
    """Cada predicción y, aparte, una submuestra de ventanas que no se solapan."""
    chosen = p >= threshold
    loss = (p-y)**2
    reference = (base-y)**2
    keep = []
    next_time = 0
    for i, t in enumerate(times):
        if t >= next_time:
            keep.append(i)
            next_time = t + 60*horizon
    return dict(n=len(y), events=int(y.sum()), observed=float(y.mean()), base=base,
                predicted=float(p.mean()), brier=float(loss.mean()),
                brier_base=float(reference.mean()), threshold=float(threshold),
                flagged=int(chosen.sum()), true_positive=int(y[chosen].sum()),
                precision=float(y[chosen].mean()) if chosen.any() else None,
                recall=float(y[chosen].sum()/y.sum()) if y.sum() else None,
                non_overlapping=dict(n=len(keep), brier=float(loss[keep].mean()),
                                         brier_base=float(reference[keep].mean())))


def evaluate(data, model, *, validation=False):
    x = normalize(data["raw"], model["scale"])
    p = probabilities(x, model["path"]["weights"])
    report = dict(info=data["info"], path={}, profiles={})
    for col, head in enumerate(PATH_HEADS):
        report["path"][head] = metrics(data["path"][:, col], p[:, col], model["path"]["base"][col],
                                       data["times"], SPEC["targets"][col % 2][0], .5)
    for side, col in (("buy", 0), ("sell", 2)):
        pair = p[:, col:col+2]
        long = pair[:, 1] >= .5
        short = ~long & (pair[:, 0] >= .5)
        report["profiles"][side] = dict(long=int(long.sum()), short=int(short.sum()),
                                        uncertain=int((~(long|short)).sum()),
                                        long_hits=int(data["path"][long, col+1].sum()),
                                        short_hits=int(data["path"][short, col].sum()))
    if "spike" in data:
        spike = model["spike"]
        scores = spike_scores(x[data["ids"]], spike["weights"])
        if validation:
            # Referencia de discriminación; no envía avisos.
            spike["cutoffs"] = np.quantile(scores, .90, axis=0).tolist()
        report["spike"] = {str(h): metrics(data["spike"][:, col], scores[:, col],
            spike["base"][col], data["times"][data["ids"]], h, spike["cutoffs"][col])
            for col, h in enumerate(SPEC["spike_minutes"])}
    return report


def run(output):
    if output.exists():
        raise FileExistsError("Elige un directorio nuevo para conservar el modelo anterior")
    models, reports = {}, {}
    for code in CODES:
        data = dataset(code, "train")
        models[code] = train(data)
        reports[code] = dict(dates_utc=[datetime.fromtimestamp(t, timezone.utc).date().isoformat()
                                        for t in bounds(code)], train=data["info"])
    for code in CODES:
        reports[code]["validation"] = evaluate(dataset(code, "validation"), models[code], validation=True)
    output.mkdir(parents=True)
    artifact = dict(version="paths_m1_v1_20261216", spec=SPEC, models=models)
    sha = encode(output/"model.json", artifact)
    encode(output/"manifest.json", dict(mode="shadow", version=artifact["version"], sha256=sha))
    frozen = PathModel.load(output)
    for code in CODES:
        reports[code]["test"] = evaluate(dataset(code, "test"), frozen.models[code])
    summary = dict(sha256=sha, spec=SPEC, purge_minutes=LAST, numpy=np.__version__, symbols=reports)
    (output/"evaluation.json").write_text(json.dumps(summary, indent=2, allow_nan=False), encoding="utf-8")
    print("SHA-256", sha)
    for code in BOOM_CRASH:
        print(code, json.dumps(reports[code]["test"]["spike"]["5"]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    run(parser.parse_args().output)
