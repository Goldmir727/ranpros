"""Modelo causal logistico v1 para el radar Linux/Deriv.

Carga el artefacto `config/model_causal_v1.json` (exportado sin cambios de
`data/causal_logistic_v1.json`, modelo activo en `model_registry` id=12) y
verifica su SHA-256 contra `config/model_manifest.json` antes de usarlo.

Solo usa las 30 features OHLC causales de `canonical_features.py`; no usa
ticks ni valores de relleno. El umbral validado es 0.29 y no se cambia aqui.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from modules.canonical_features import FEATURE_NAMES

# Unico umbral validado en la fase de validacion del modelo causal.
VALIDATED_THRESHOLD = 0.29


class ModelIntegrityError(RuntimeError):
    """El artefacto del modelo no coincide con el manifiesto o es invalido."""


@dataclass
class CausalModel:
    version: str
    artifact_version: str
    artifact_sha256: str
    threshold: float
    rr: float
    horizon_bars: int
    feature_names: list[str]
    weights: np.ndarray
    bias: float
    clip_lo: np.ndarray
    clip_hi: np.ndarray
    means: np.ndarray
    scales: np.ndarray

    @classmethod
    def from_files(
        cls,
        manifest_path: str | Path,
        artifact_path: str | Path | None = None,
    ) -> "CausalModel":
        manifest_path = Path(manifest_path)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

        if artifact_path is None:
            artifact_path = manifest_path.parent / manifest["artifact_file"]
        artifact_path = Path(artifact_path)
        raw = artifact_path.read_bytes()
        sha = hashlib.sha256(raw).hexdigest()

        expected_sha = str(manifest.get("artifact_sha256", "")).lower()
        if not expected_sha or sha != expected_sha:
            raise ModelIntegrityError(
                f"SHA-256 del modelo no coincide: esperado {expected_sha or '(vacio)'}, "
                f"calculado {sha}"
            )

        data = json.loads(raw.decode("utf-8"))
        if data.get("model_type") != "logistic_causal_v1":
            raise ModelIntegrityError(f"model_type inesperado: {data.get('model_type')}")
        if data.get("feature_names") != FEATURE_NAMES:
            raise ModelIntegrityError("Esquema de features distinto a canonical_30_v1")
        if manifest.get("feature_count") not in (None, len(FEATURE_NAMES)):
            raise ModelIntegrityError("feature_count del manifiesto no coincide")

        n = len(FEATURE_NAMES)

        def vec(key: str) -> np.ndarray:
            arr = np.asarray(data.get(key), dtype=np.float64)
            if arr.shape != (n,) or not np.all(np.isfinite(arr)):
                raise ModelIntegrityError(f"Vector invalido: {key}")
            return arr

        weights = vec("weights")
        clip_lo = vec("clip_lo")
        clip_hi = vec("clip_hi")
        means = vec("means")
        scales = vec("scales")
        bias = float(data["bias"])
        if not np.isfinite(bias):
            raise ModelIntegrityError("bias no finito")
        if np.any(scales <= 0) or np.any(clip_lo > clip_hi):
            raise ModelIntegrityError("scaler/clip invalidos")

        threshold = float(data["threshold"])
        manifest_threshold = float(manifest.get("threshold", threshold))
        if abs(threshold - VALIDATED_THRESHOLD) > 1e-12 or abs(manifest_threshold - VALIDATED_THRESHOLD) > 1e-12:
            raise ModelIntegrityError(
                f"Umbral no coincide con el validado {VALIDATED_THRESHOLD}: "
                f"artefacto={threshold}, manifiesto={manifest_threshold}"
            )

        return cls(
            version=str(manifest.get("version") or data.get("version") or "desconocida"),
            artifact_version=str(data.get("version") or ""),
            artifact_sha256=sha,
            threshold=threshold,
            rr=float(data.get("rr", manifest.get("rr", 1.5))),
            horizon_bars=int(data.get("horizon_bars", manifest.get("horizon_bars", 60))),
            feature_names=list(FEATURE_NAMES),
            weights=weights,
            bias=bias,
            clip_lo=clip_lo,
            clip_hi=clip_hi,
            means=means,
            scales=scales,
        )

    def normalize(self, features: dict[str, Any]) -> np.ndarray:
        try:
            x = np.asarray([features[k] for k in self.feature_names], dtype=np.float64)
        except KeyError as exc:
            raise ValueError(f"Feature faltante: {exc}") from exc
        if not np.all(np.isfinite(x)):
            raise ValueError("Features no finitas")
        x = np.clip(x, self.clip_lo, self.clip_hi)
        return ((x - self.means) / self.scales).reshape(1, -1)

    def predict_probability(self, features: dict[str, Any]) -> float:
        x = self.normalize(features)
        linear = float(np.dot(x, self.weights)[0] + self.bias)
        return float(1.0 / (1.0 + np.exp(-np.clip(linear, -500.0, 500.0))))
