"""Tres estimaciones independientes para Volatility M1. Solo investigación."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np

from modules.canonical_features import FEATURE_NAMES, build_feature_matrix
from modules.deriv_signal_mapper import VOLATILITY

HEADS = ["BUY", "SELL", "ABSTAIN"]
HORIZON = 60
RR = 1.5
FLOOR = 0.5
WARMUP = 240
COST_R = 0.05  # Escenario para comparar políticas; no es una tarifa de Deriv.


def features(rows):
    """Ventanas M1 contiguas y suficientes para los bloques completos M5/M15."""
    result = build_feature_matrix(rows)
    t = result["times"]
    valid = result["finite"].copy()
    valid[:WARMUP] = False
    # Los bloques M15 requieren al menos 15 periodos completos.
    jumps = np.cumsum(np.r_[0, np.diff(t) != 60])
    valid[WARMUP:] &= jumps[WARMUP:] == jumps[:-WARMUP]
    result["finite"] = valid
    return result


def normalize(x, scale):
    return (np.clip(x, scale["lo"], scale["hi"]) - scale["mean"]) / scale["std"]


def probabilities(x, weights):
    weights = np.asarray(weights)
    logits = x @ weights[:, :-1].T + weights[:, -1]
    return 1 / (1 + np.exp(-np.clip(logits, -40, 40)))


def decide(p, policy):
    """La abstención vale 0R; el tercer estimador también puede vetar ambos lados."""
    p = np.asarray(p, dtype=float)
    if p.shape[-1] != 3 or not np.isfinite(p).all() or np.any((p < 0) | (p > 1)):
        raise ValueError("Estimaciones inválidas")
    buy, sell, neither = np.moveaxis(p, -1, 0)
    best = np.maximum(buy, sell) * (1 + RR) - 1 - COST_R
    abstain = ((best <= policy["min_edge_r"]) |
               (np.abs(buy-sell) <= policy["min_separation"]) |
               (neither >= policy["veto"]))
    return np.where(abstain, 2, np.where(buy > sell, 0, 1))


class VolatilityModel:
    def __init__(self, data, digest):
        self.sha = digest
        self.version = data["version"]
        self.scales = data["scales"]
        self.policy = data["policy"]
        self.weights = np.array(data["weights"], dtype=float)
        if (data["heads"] != HEADS or data["features"] != FEATURE_NAMES
                or data["type"] != "volatility_m1_logistic_3"
                or (data["horizon"], data["rr"], data["floor"], data["cost_r"])
                != (HORIZON, RR, FLOOR, COST_R)
                or set(self.scales) != set(VOLATILITY.values())
                or self.weights.shape != (3, len(FEATURE_NAMES)+1)
                or not np.isfinite(self.weights).all()):
            raise ValueError("Artefacto Volatility incompatible")
        for scale in self.scales.values():
            fields = np.array([scale[k] for k in ("lo", "hi", "mean", "std")])
            if (fields.shape != (4, len(FEATURE_NAMES)) or not np.isfinite(fields).all()
                    or (fields[3] <= 0).any() or (fields[0] > fields[1]).any()):
                raise ValueError("Escalas de Volatility inválidas")
        for field in ("min_edge_r", "min_separation", "veto"):
            if not 0 <= self.policy[field] <= 1:
                raise ValueError("Política inválida")

    @classmethod
    def load(cls, directory):
        directory = Path(directory)
        manifest = json.loads((directory / "manifest.json").read_bytes())
        raw = (directory / "model.json").read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if digest != manifest["sha256"] or manifest["mode"] != "shadow":
            raise ValueError("SHA-256 de Volatility incorrecto")
        model = cls(json.loads(raw), digest)
        if model.version != manifest["version"]:
            raise ValueError("Versión de Volatility incorrecta")
        return model

    def evaluate(self, symbol, candles, now):
        """No crea contratos ni señales confirmables; el cuerpo no determina la acción."""
        code = VOLATILITY[symbol]
        record = dict(version=self.version, sha=self.sha, action="ABSTAIN", scores=None,
                      risk=None, reason="invalid_history")
        if len(candles) <= WARMUP:
            return record
        if not 0 <= now-candles[-1]["time"]-60 < 60:
            return dict(record, reason="stale")
        if any(c["time"] % 60 or not (0 < c["low"] <= min(c["open"], c["close"])
                    <= max(c["open"], c["close"]) <= c["high"])
               for c in candles[-WARMUP-1:]):
            return record
        mat = features(candles)
        if not mat["finite"][-1]:
            return record
        x = normalize(mat["X"][-1], self.scales[code])
        p = probabilities(x, self.weights)
        action = HEADS[int(decide(p, self.policy))]
        reason = "edge"
        if action == "ABSTAIN":
            if p[2] >= self.policy["veto"]:
                reason = "neither"
            elif max(p[:2])*(1+RR)-1-COST_R <= self.policy["min_edge_r"]:
                reason = "insufficient_edge"
            else:
                reason = "close_scores"
        risk = float(max(FLOOR, mat["risk_dist_atr"][-1]) * mat["atr"][-1])
        return dict(record, action=action, scores=p.tolist(), reason=reason, risk=risk)
