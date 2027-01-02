"""Spikes y recorridos teóricos M1. No crea señales, órdenes ni alertas."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np

from modules.canonical_features import FEATURE_NAMES
from modules.deriv_signal_mapper import SYMBOL_MAP_DERIV, VOLATILITY
from modules.volatility_model import FLOOR, WARMUP, features, normalize, probabilities

BOOM_CRASH = ("CRASH500", "CRASH1000", "BOOM500", "BOOM1000")
CODES = (*BOOM_CRASH, *VOLATILITY.values())
DELAY = 1  # Dejar una M1 completa para calcular y entregar el pronóstico.
TARGETS = ((5, 1.5), (30, 3.0))
LAST = DELAY + TARGETS[-1][0]
JUMP = 0.10
PATH_HEADS = ["buy_5", "buy_30", "sell_5", "sell_30"]
SPEC = dict(features=FEATURE_NAMES, delay=DELAY, targets=list(map(list, TARGETS)),
            floor=FLOOR, jump=JUMP, heads=PATH_HEADS, spike_minutes=[1, 5])


def paths(rows, idx, risk):
    """1: objetivo antes de SL, 0: no, -1: orden desconocido en una M1."""
    at = idx + DELAY + 1
    entry = rows[at, 1]
    result = []
    for d in (1, -1):
        alive = np.ones(len(idx), bool)
        hits = np.zeros((len(idx), 2), dtype=np.int8)
        for minute in range(1, TARGETS[-1][0]+1):
            bar = rows[at + minute - 1]
            opened = d * (bar[:, 1] - entry)
            best = d * (bar[:, 2 if d == 1 else 3] - entry)
            worst = d * (bar[:, 3 if d == 1 else 2] - entry)
            stopped = worst <= -risk
            for k, (horizon, rr) in enumerate(TARGETS):
                if minute > horizon:
                    continue
                touch = alive & (hits[:, k] == 0) & (opened > -risk) & (best >= rr*risk)
                hits[touch, k] = 1
                hits[touch & stopped & (opened < rr*risk), k] = -1
            alive &= ~stopped
        result.append(hits)
    return np.column_stack(result)


def spike_labels(ticks, starts, code):
    """Salto entre segundos consecutivos en la ventana [inicio, inicio+300)."""
    if code not in BOOM_CRASH:
        raise ValueError("Índice sin etiqueta de spike")
    ticks = np.asarray(ticks, dtype=float)
    labels = np.full((len(starts), 2), -1, dtype=np.int8)
    if ticks.size == 0:
        return labels
    t, p = ticks.T
    if (not np.isfinite(ticks).all() or np.any(p <= 0) or np.any(t % 1)
            or np.any(np.diff(t) <= 0)):
        raise ValueError("Ticks inválidos")
    sign = 1 if code.startswith("BOOM") else -1
    jumps = sign*np.diff(p) >= JUMP-1e-9
    for i, start in enumerate(starts):
        left = np.searchsorted(t, start-1)
        if left+300 >= len(t) or t[left] != start-1 or t[left+300] != start+299:
            continue
        labels[i] = jumps[left:left+60].any(), jumps[left:left+300].any()
    return labels


def spike_scores(x, weights):
    # Segunda regresión: salto en minutos 2–5 condicionado a que el primero no lo tuvo.
    p = probabilities(x, weights)
    first, later = p[..., 0], p[..., 1]
    return np.stack([first, first+(1-first)*later], axis=-1)


def profile(scores):
    """Descripción de alcance por lado, sin decidir la dirección de una operación."""
    return "long" if scores[1] >= .5 else "short" if scores[0] >= .5 else "uncertain"


class PathModel:
    def __init__(self, data, sha):
        self.sha = sha
        self.version = data["version"]
        self.models = data["models"]
        if data["spec"] != SPEC or set(self.models) != set(CODES):
            raise ValueError("Esquema de trayectos incompatible")
        n = len(FEATURE_NAMES)
        for code, m in self.models.items():
            scale = np.asarray([m["scale"][k] for k in ("lo", "hi", "mean", "std")], float)
            if (scale.shape != (4, n) or not np.isfinite(scale).all()
                    or (scale[3] <= 0).any() or (scale[0] > scale[1]).any()):
                raise ValueError("Escalado inválido")
            for name, count in (("path", 4), ("spike", 2)):
                if name == "spike" and code not in BOOM_CRASH:
                    continue
                weights = np.asarray(m[name]["weights"], float)
                base = np.asarray(m[name]["base"], float)
                if (weights.shape != (count, n+1) or not np.isfinite(weights).all()
                        or base.shape != (count,) or not np.all((base >= 0) & (base <= 1))):
                    raise ValueError("Parámetros de trayectos inválidos")

    @classmethod
    def load(cls, folder):
        folder = Path(folder)
        manifest = json.loads((folder/"manifest.json").read_bytes())
        raw = (folder/"model.json").read_bytes()
        sha = hashlib.sha256(raw).hexdigest()
        if sha != manifest["sha256"] or manifest["mode"] != "shadow":
            raise ValueError("Integridad de trayectos incorrecta")
        model = cls(json.loads(raw), sha)
        if model.version != manifest["version"]:
            raise ValueError("Versión de trayectos incorrecta")
        return model

    def evaluate(self, symbol, candles, now):
        code = SYMBOL_MAP_DERIV[symbol]
        if len(candles) <= WARMUP or not 0 <= now-candles[-1]["time"]-60 < 60:
            return None
        if any(c["time"] % 60 or not (0 < c["low"] <= min(c["open"], c["close"])
               <= max(c["open"], c["close"]) <= c["high"]) for c in candles[-WARMUP-1:]):
            return None
        mat = features(candles)
        if not mat["finite"][-1]:
            return None
        m = self.models[code]
        x = normalize(mat["X"][-1], m["scale"])
        risk = float(max(FLOOR, mat["risk_dist_atr"][-1])*mat["atr"][-1])
        scores = probabilities(x, m["path"]["weights"]).tolist()
        record = dict(risk=risk, scores=scores, buy=profile(scores[:2]), sell=profile(scores[2:]),
                      start=int(candles[-1]["time"])+(DELAY+1)*60)
        if code in BOOM_CRASH:
            record.update(spike=spike_scores(x, m["spike"]["weights"]).tolist(),
                          base=m["spike"]["base"], up=code.startswith("BOOM"))
        return record
