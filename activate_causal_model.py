#!/usr/bin/env python3
"""Activacion controlada del artefacto logistic_causal_v1 en model_registry.

Uso:
  python activate_causal_model.py              # dry-run: valida y muestra el plan
  python activate_causal_model.py --apply      # respalda, activa y verifica
  python activate_causal_model.py --status     # estado actual del registro
  python activate_causal_model.py --rollback data/backups/model_registry_<ts>.json

Garantias:
- Valida esquema, longitudes, valores finitos, umbral validado y SHA-256.
- Exige que config/settings.yaml (ml.min_probability) coincida con el umbral
  validado en el artefacto/reporte antes de activar.
- Respalda model_registry (JSON con BLOB en base64), settings.yaml y el
  artefacto antes de modificar nada.
- Desactiva modelos predictivos legacy (logistic_normalized/lightgbm/enhanced)
  y cualquier causal anterior; deja calibracion intacta.
- Inserta una version nueva con timestamp y guarda el hash en params_json,
  metrics_json y feature_importance_json no se altera.
- Relee la BD y verifica que MLSignalIntegrator carga el modelo y normaliza.
- No entrena, no modifica el artefacto y no envia ordenes.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import shutil
import sqlite3
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import yaml

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from modules.canonical_features import FEATURE_NAMES
from modules.ml_signal_integration import MLSignalIntegrator

DB_PATH = ROOT / "data" / "radar.db"
ARTIFACT_PATH = ROOT / "data" / "causal_logistic_v1.json"
REPORT_PATH = ROOT / "data" / "offline_validation_report.json"
CONFIG_PATH = ROOT / "config" / "settings.yaml"
BACKUP_DIR = ROOT / "data" / "backups"
MODEL_TYPE = "logistic_causal_v1"
LEGACY_PREDICTIVE_TYPES = (
    "logistic_causal_v1",
    "logistic_normalized",
    "logistic_enhanced",
    "lightgbm",
)


def _json_or_none(value):
    if value is None:
        return None
    try:
        return json.loads(value)
    except Exception:
        return {"raw": value}


def validate_artifact() -> dict:
    if not ARTIFACT_PATH.exists():
        raise SystemExit(f"No existe el artefacto: {ARTIFACT_PATH}")
    if not REPORT_PATH.exists():
        raise SystemExit(f"No existe el reporte de validacion: {REPORT_PATH}")
    raw = ARTIFACT_PATH.read_bytes()
    sha256 = hashlib.sha256(raw).hexdigest()
    try:
        artifact = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise SystemExit(f"Artefacto JSON invalido: {exc}")
    report = json.loads(REPORT_PATH.read_text(encoding="utf-8"))

    if artifact.get("model_type") != MODEL_TYPE:
        raise SystemExit(f"model_type inesperado: {artifact.get('model_type')!r}")
    if artifact.get("feature_names") != FEATURE_NAMES:
        raise SystemExit("El esquema de features del artefacto no coincide con canonical_features")

    n = len(FEATURE_NAMES)

    def vec(key: str) -> np.ndarray:
        if key not in artifact:
            raise SystemExit(f"Falta campo en artefacto: {key}")
        arr = np.asarray(artifact[key], dtype=np.float64)
        if arr.shape != (n,) or not np.all(np.isfinite(arr)):
            raise SystemExit(f"Vector invalido en artefacto: {key}")
        return arr

    weights = vec("weights")
    clip_lo, clip_hi = vec("clip_lo"), vec("clip_hi")
    means, scales = vec("means"), vec("scales")
    bias = float(artifact.get("bias"))
    threshold = float(artifact.get("threshold"))
    if not np.isfinite(bias):
        raise SystemExit("bias no finito")
    if not (0.0 < threshold < 1.0):
        raise SystemExit(f"Umbral invalido: {threshold}")
    if np.any(scales <= 0):
        raise SystemExit("scales contiene valores <= 0")
    if np.any(clip_lo > clip_hi):
        raise SystemExit("clip_lo > clip_hi")

    chosen = float(report.get("threshold_selection", {}).get("chosen"))
    if abs(threshold - chosen) > 1e-9:
        raise SystemExit(
            f"Umbral del artefacto ({threshold}) != umbral elegido en validacion ({chosen})")
    for key in ("auc_train", "auc_val", "auc_test"):
        a = artifact.get("metrics", {}).get(key)
        b = report.get("model", {}).get(key)
        if a is not None and b is not None and abs(float(a) - float(b)) > 1e-9:
            raise SystemExit(f"Metrica del artefacto no coincide con reporte: {key}")

    settings = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    cfg_threshold = float(settings.get("ml", {}).get("min_probability"))
    if abs(cfg_threshold - threshold) > 1e-9:
        raise SystemExit(
            "config/settings.yaml ml.min_probability="
            f"{cfg_threshold} no coincide con el umbral validado {threshold}. "
            "Ajusta la configuracion antes de activar.")

    return {
        "raw": raw,
        "sha256": sha256,
        "artifact": artifact,
        "report": report,
        "weights": weights,
        "bias": bias,
        "clip_lo": clip_lo,
        "clip_hi": clip_hi,
        "means": means,
        "scales": scales,
        "threshold": threshold,
        "config_threshold": cfg_threshold,
        "train_date_from": report.get("data", {}).get("t_min_utc"),
        "train_date_to": report.get("data", {}).get("t_max_utc"),
        "test_metrics": report.get("test_policies", {}).get("ml_causal", {}).get("independiente", {}),
    }


def snapshot_model_registry(conn: sqlite3.Connection) -> dict:
    cols = [r[1] for r in conn.execute("PRAGMA table_info(model_registry)").fetchall()]
    rows = []
    for row in conn.execute("SELECT * FROM model_registry ORDER BY id").fetchall():
        item = {}
        for col in cols:
            val = row[col]
            if isinstance(val, (bytes, bytearray, memoryview)):
                item[col] = {"__b64__": base64.b64encode(bytes(val)).decode("ascii")}
            else:
                item[col] = val
        rows.append(item)
    return {
        "backup_format": "model_registry_snapshot_v1",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "db_path": str(DB_PATH),
        "columns": cols,
        "rows": rows,
    }


def write_backup(conn: sqlite3.Connection, stamp: str, reason: str) -> tuple[Path, Path, Path]:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    snap = snapshot_model_registry(conn)
    snap["reason"] = reason
    reg_backup = BACKUP_DIR / f"model_registry_{stamp}.json"
    cfg_backup = BACKUP_DIR / f"settings_{stamp}.yaml"
    art_backup = BACKUP_DIR / f"causal_logistic_v1_{stamp}.json"
    reg_backup.write_text(json.dumps(snap, indent=2, ensure_ascii=False), encoding="utf-8")
    shutil.copy2(CONFIG_PATH, cfg_backup)
    shutil.copy2(ARTIFACT_PATH, art_backup)
    return reg_backup, cfg_backup, art_backup


def restore_model_registry(conn: sqlite3.Connection, backup_path: Path) -> dict:
    snap = json.loads(backup_path.read_text(encoding="utf-8"))
    if snap.get("backup_format") != "model_registry_snapshot_v1":
        raise SystemExit("Formato de respaldo no reconocido")
    cols = snap["columns"]
    rows = snap["rows"]
    with conn:
        conn.execute("DELETE FROM model_registry")
        for item in rows:
            vals = []
            for col in cols:
                val = item.get(col)
                if isinstance(val, dict) and "__b64__" in val:
                    val = base64.b64decode(val["__b64__"])
                vals.append(val)
            placeholders = ",".join("?" for _ in cols)
            cols_sql = ",".join(cols)
            conn.execute(f"INSERT INTO model_registry ({cols_sql}) VALUES ({placeholders})", vals)
    # Opcional: ajustar sqlite_sequence al maximo id restaurado.
    row = conn.execute("SELECT MAX(id) FROM model_registry").fetchone()
    if row and row[0] is not None:
        conn.execute("UPDATE sqlite_sequence SET seq=? WHERE name='model_registry'", (row[0],))
        conn.commit()
    return {"restored_rows": len(rows)}


class _ReadOnlyAdapter:
    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn
        self._lock = threading.RLock()

    def _connect(self):
        return self._conn


def verify_integration(version: str, art: dict) -> dict:
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        active = conn.execute(
            "SELECT id, version, params_json, metrics_json, model_binary "
            "FROM model_registry WHERE model_type=? AND is_active=1",
            (MODEL_TYPE,),
        ).fetchall()
        if len(active) != 1:
            raise SystemExit(f"Se esperaba 1 modelo causal activo, hay {len(active)}")
        row = active[0]
        if row["version"] != version:
            raise SystemExit("La version activa no coincide con la insertada")
        params = json.loads(row["params_json"] or "{}")
        metrics = json.loads(row["metrics_json"] or "{}")
        if params.get("artifact_sha256") != art["sha256"]:
            raise SystemExit("Hash en params_json no coincide")
        if metrics.get("artifact_sha256") != art["sha256"]:
            raise SystemExit("Hash en metrics_json no coincide")
        blob = np.frombuffer(row["model_binary"], dtype=np.float64)
        expected = np.concatenate([art["weights"], [art["bias"]]])
        if blob.shape != expected.shape or not np.allclose(blob, expected, rtol=0, atol=0):
            raise SystemExit("model_binary no coincide con pesos/bias del artefacto")

        adapter = _ReadOnlyAdapter(conn)
        integrator = MLSignalIntegrator(None, adapter, min_probability=art["threshold"])
        if not integrator.is_ready():
            raise SystemExit("MLSignalIntegrator no pudo cargar el modelo causal activo")
        if integrator.version != version:
            raise SystemExit("MLSignalIntegrator cargo una version distinta")
        if abs((integrator.artifact_threshold or 0.0) - art["threshold"]) > 1e-9:
            raise SystemExit("Umbral cargado por el integrador no coincide")
        if integrator.artifact_sha256 != art["sha256"]:
            raise SystemExit("Hash cargado por el integrador no coincide")
        x = integrator.normalize_features({k: 0.0 for k in FEATURE_NAMES})
        if x.shape != (1, len(FEATURE_NAMES)) or not np.all(np.isfinite(x)):
            raise SystemExit("Normalizacion de features fallo")
        return {
            "version": integrator.version,
            "threshold": integrator.artifact_threshold,
            "sha256": integrator.artifact_sha256,
            "model_id": int(row["id"]),
        }
    finally:
        conn.close()


def print_status() -> None:
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id, version, created_at, model_type, symbol, is_active, "
            "length(model_binary) AS binlen, params_json, metrics_json "
            "FROM model_registry ORDER BY id"
        ).fetchall()
        print(f"Base: {DB_PATH}")
        print(f"Filas en model_registry: {len(rows)}")
        for r in rows:
            params = _json_or_none(r["params_json"]) or {}
            metrics = _json_or_none(r["metrics_json"]) or {}
            sha = params.get("artifact_sha256") or metrics.get("artifact_sha256")
            extra = f" sha256={str(sha)[:12]}..." if sha else ""
            print(
                f"  id={r['id']:>2} active={r['is_active']} type={r['model_type']:<20} "
                f"version={r['version']} blob={r['binlen']}{extra}"
            )
        causal = conn.execute(
            "SELECT version, params_json FROM model_registry "
            "WHERE model_type=? AND is_active=1 ORDER BY id DESC", (MODEL_TYPE,)
        ).fetchall()
        print(f"Modelos causales activos: {len(causal)}")
        for c in causal:
            params = _json_or_none(c["params_json"]) or {}
            print(f"  ACTIVO {c['version']} threshold={params.get('threshold')} "
                  f"sha256={params.get('artifact_sha256')}")
    finally:
        conn.close()


def apply_activation() -> int:
    art = validate_artifact()
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(model_registry)").fetchall()}
        if not cols:
            raise SystemExit("No existe model_registry en la base")
        if "model_binary" not in cols:
            conn.execute("ALTER TABLE model_registry ADD COLUMN model_binary BLOB")
            conn.commit()

        now = datetime.now(timezone.utc)
        stamp = now.strftime("%Y%m%d_%H%M%S")
        version = f"{MODEL_TYPE}_{stamp}_{art['sha256'][:8]}"

        # Respaldo antes de cualquier cambio en el registro.
        reg_backup, cfg_backup, art_backup = write_backup(conn, stamp, "pre-activacion causal")

        blob = np.concatenate([art["weights"], [art["bias"]]]).astype("<f8").tobytes()
        importance = {
            name: float(weight)
            for name, weight in sorted(
                zip(FEATURE_NAMES, art["weights"]), key=lambda kv: -abs(kv[1]))
        }
        deployment = {
            "feature_names": FEATURE_NAMES,
            "clip_lo": art["clip_lo"].tolist(),
            "clip_hi": art["clip_hi"].tolist(),
            "means": art["means"].tolist(),
            "scales": art["scales"].tolist(),
            "threshold": art["threshold"],
            "rr": float(art["artifact"].get("rr", 1.5)),
            "horizon_bars": int(art["artifact"].get("horizon_bars", 60)),
            "artifact_version": art["artifact"].get("version"),
            "artifact_sha256": art["sha256"],
        }
        model_metrics = dict(art["report"].get("model", {}))
        model_metrics.update({
            "feature_names": FEATURE_NAMES,
            "threshold": art["threshold"],
            "artifact_version": art["artifact"].get("version"),
            "artifact_sha256": art["sha256"],
            "deployment": deployment,
            "test_policies": art["report"].get("test_policies", {}),
        })
        params = {
            "model_type": MODEL_TYPE,
            "artifact_path": "data/causal_logistic_v1.json",
            "artifact_version": art["artifact"].get("version"),
            "artifact_sha256": art["sha256"],
            "report_path": "data/offline_validation_report.json",
            "threshold": art["threshold"],
            "config_min_probability": art["config_threshold"],
            "rr": float(art["artifact"].get("rr", 1.5)),
            "horizon_bars": int(art["artifact"].get("horizon_bars", 60)),
            "feature_schema": "canonical_30_v1",
            "feature_count": len(FEATURE_NAMES),
            "activation_script": "activate_causal_model.py",
            "backup_model_registry": str(reg_backup.relative_to(ROOT)),
        }
        ind = art["test_metrics"]

        with conn:
            cur = conn.execute(
                "UPDATE model_registry SET is_active=0 "
                "WHERE is_active=1 AND model_type IN (%s)" %
                ",".join("?" for _ in LEGACY_PREDICTIVE_TYPES),
                LEGACY_PREDICTIVE_TYPES,
            )
            deactivated = cur.rowcount
            cur = conn.execute(
                """INSERT INTO model_registry
                   (version, created_at, model_type, symbol, params_json,
                    metrics_json, feature_importance_json, model_binary,
                    is_active, train_date_from, train_date_to,
                    test_winrate, test_profit_factor, test_sharpe,
                    calibration_slope, calibration_intercept)
                   VALUES (?,?,?,?,?,?,?,?,1,?,?,?,?,?,?,?)""",
                (
                    version, now.isoformat(), MODEL_TYPE, None,
                    json.dumps(params, ensure_ascii=False),
                    json.dumps(model_metrics, ensure_ascii=False),
                    json.dumps(importance, ensure_ascii=False),
                    blob,
                    art["train_date_from"], art["train_date_to"],
                    ind.get("winrate_pct"), ind.get("profit_factor"), None,
                    None, None,
                ),
            )
            new_id = cur.lastrowid

        verification = verify_integration(version, art)
        record = {
            "activated_at": now.isoformat(),
            "model_id": int(new_id),
            "version": version,
            "model_type": MODEL_TYPE,
            "artifact_sha256": art["sha256"],
            "artifact_version": art["artifact"].get("version"),
            "threshold": art["threshold"],
            "config_min_probability": art["config_threshold"],
            "deactivated_rows": deactivated,
            "backup_model_registry": str(reg_backup),
            "backup_settings": str(cfg_backup),
            "backup_artifact": str(art_backup),
            "verification": verification,
        }
        record_path = BACKUP_DIR / f"activation_{version}.json"
        record_path.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")

        print("ACTIVACION CAUSAL COMPLETADA")
        print(f"  version:        {version} (id={new_id})")
        print(f"  sha256:         {art['sha256']}")
        print(f"  umbral:         {art['threshold']:.2f} (config={art['config_threshold']:.2f})")
        print(f"  modelo tipo:    {MODEL_TYPE}")
        print(f"  filas legacy desactivadas: {deactivated}")
        print(f"  respaldo registro: {reg_backup}")
        print(f"  respaldo settings: {cfg_backup}")
        print(f"  respaldo artefacto:{art_backup}")
        print(f"  registro activacion:{record_path}")
        print("  verificacion: MLSignalIntegrator carga pesos, scaler, umbral y hash OK")
        return 0
    finally:
        conn.close()


def rollback(backup_path: Path) -> int:
    if not backup_path.exists():
        raise SystemExit(f"No existe el respaldo: {backup_path}")
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        safety = BACKUP_DIR / f"model_registry_pre_rollback_{stamp}.json"
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        safety.write_text(json.dumps(snapshot_model_registry(conn), indent=2, ensure_ascii=False),
                          encoding="utf-8")
        res = restore_model_registry(conn, backup_path)
        print("ROLLBACK DE model_registry COMPLETADO")
        print(f"  respaldo restaurado: {backup_path}")
        print(f"  filas restauradas:   {res['restored_rows']}")
        print(f"  respaldo previo al rollback: {safety}")
        return 0
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="respalda y activa el modelo")
    parser.add_argument("--status", action="store_true", help="muestra el registro actual")
    parser.add_argument("--rollback", metavar="BACKUP_JSON", help="restaura model_registry")
    args = parser.parse_args()

    if args.status:
        print_status()
        return 0
    if args.rollback:
        return rollback(Path(args.rollback))
    if args.apply:
        return apply_activation()

    art = validate_artifact()
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        active = conn.execute(
            "SELECT id, version FROM model_registry WHERE model_type=? AND is_active=1",
            (MODEL_TYPE,),
        ).fetchall()
        legacy = conn.execute(
            "SELECT id, model_type, version FROM model_registry "
            "WHERE is_active=1 AND model_type IN (%s)" %
            ",".join("?" for _ in LEGACY_PREDICTIVE_TYPES),
            LEGACY_PREDICTIVE_TYPES,
        ).fetchall()
    finally:
        conn.close()
    print("DRY-RUN - no se ha modificado nada")
    print(f"  artefacto: data/causal_logistic_v1.json sha256={art['sha256']}")
    print(f"  umbral artefacto/validacion/config: {art['threshold']:.2f}")
    print(f"  features: {len(FEATURE_NAMES)}")
    print(f"  causal activo actualmente: {[r['version'] for r in active] or 'ninguno'}")
    print(f"  filas predictivas que se desactivarian: {len(legacy)}")
    for r in legacy:
        print(f"    - id={r['id']} {r['model_type']} {r['version']}")
    print("  ejecuta con --apply para respaldar y activar")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
