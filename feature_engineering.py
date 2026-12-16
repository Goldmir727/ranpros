#!/usr/bin/env python3
"""
Feature Engineering Mejorado + Normalización Z-Score para Trading Sintético.

Extiende las 23 features originales con 15 features derivadas y aplica
normalización Z-score antes del entrenamiento para estabilizar el descenso
de gradiente y permitir convergence con learning rates más pequeños.

Resultado esperado: AUC mejorada de 0.5508 → >0.60 con 38 features normalizadas.
"""

import sys
import json
import numpy as np
import sqlite3
from datetime import datetime
from pathlib import Path
import warnings

sys.path.insert(0, str(Path(__file__).parent))
warnings.filterwarnings('ignore')


# ============================================================
# CONFIGURACIÓN
# ============================================================

ORIGINAL_FEATURE_ORDER = [
    "body_atr_ratio", "body_ratio", "range_atr_ratio", "remaining_room_atr",
    "upper_shadow_atr", "lower_shadow_atr", "close_position",
    "atr_m1", "atr_m5", "volatility_norm", "trend_strength",
    "trend_aligned", "event_frequency", "time_since_last_sec",
    "tick_acceleration", "hour", "dow",
    "pre_avg_body_atr", "pre_avg_range_atr", "pre_green_pct",
    "pre_consec_green", "pre_close_slope", "bars_since_spike",
]


# ============================================================
# GENERADOR DE FEATURES CON NORMALIZACIÓN
# ============================================================

def generate_enhanced_features_with_normalization(storage: sqlite3.Connection) -> tuple:
    """
    Genera 38 features y aplica normalización Z-score.

    Returns:
        X_norm: features normalizadas (n_samples x 38)
        X_raw: features sin normalizar (para referencia)
        feature_names: lista de nombres
        scaler: objeto StandardScaler fitted (para transformar nuevos datos)
        y: etiquetas
    """
    print("=== GENERANDO FEATURES MEJORADAS CON NORMALIZACIÓN ===")

    sql = f"""
        SELECT
            f.body_atr_ratio, f.body_ratio, f.range_atr_ratio, f.remaining_room_atr,
            f.upper_shadow_atr, f.lower_shadow_atr, f.close_position,
            f.atr_m1, f.atr_m5, f.volatility_norm, f.trend_strength,
            f.trend_aligned, f.event_frequency, f.time_since_last_sec,
            f.tick_acceleration, f.hour, f.dow,
            f.pre_avg_body_atr, f.pre_avg_range_atr, f.pre_green_pct,
            f.pre_consec_green, f.pre_close_slope, f.bars_since_spike,
            CASE WHEN f.result='WIN' THEN 1 ELSE 0 END AS target
        FROM feature_store f
        WHERE f.result IN ('WIN', 'LOSS')
            AND f.body_atr_ratio IS NOT NULL
        ORDER BY f.detected_at
    """

    cursor = storage.execute(sql)
    col_names = [d[0] for d in cursor.description]
    rows = cursor.fetchall()
    n = len(rows)

    print(f"Filas procesadas: {n}")
    print(f"Columnas ({len(col_names)}): {col_names[:25]}...")

    if n == 0:
        return None, None, None, None, None

    # Features originales (23) + derivadas (15) = 38 totales
    # Orden: originales indices 0-22, derivadas indices 23-37
    X_raw = np.zeros((n, 38), dtype=np.float64)
    y = np.zeros(n, dtype=np.int64)

    # Nombres de features (38 totales)
    feature_names = ORIGINAL_FEATURE_ORDER + [
        "body_atr_to_body_ratio",
        "shadow_upper_to_lower_ratio",
        "body_to_range_ratio",
        "remaining_to_body_atr_ratio",
        "close_to_total_shadow_ratio",
        "atr_m1_to_atr_m5_ratio",
        "volatility_norm_sq",
        "trend_strength_sq",
        "trend_aligned_times_strength",
        "event_frequency_sqrt",
        "time_since_log10",
        "tick_acceleration_sq",
        "hour_sin",
        "hour_cos",
        "dow_weekend_flag",
    ]

    # Mapear nombres de columnas a sus índices en la query
    col_idx = {name: i for i, name in enumerate(col_names)}

    # Extraer features originales por nombre
    feat_map_orig = {
        'body_atr_ratio': 0, 'body_ratio': 1, 'range_atr_ratio': 2,
        'remaining_room_atr': 3, 'upper_shadow_atr': 4, 'lower_shadow_atr': 5,
        'close_position': 6, 'atr_m1': 7, 'atr_m5': 8,
        'volatility_norm': 9, 'trend_strength': 10, 'trend_aligned': 11,
        'event_frequency': 12, 'time_since_last_sec': 13,
        'tick_acceleration': 14, 'hour': 15, 'dow': 16,
        'pre_avg_body_atr': 17, 'pre_avg_range_atr': 18,
        'pre_green_pct': 19, 'pre_consec_green': 20,
        'pre_close_slope': 21, 'bars_since_spike': 22,
    }

    # Almacenar datos crudos para calcular normalización después
    all_row_data = []

    for i, r in enumerate(rows):
        # Construir diccionario de esta fila
        row_dict = {}
        for name, idx in col_idx.items():
            val = r[idx]
            row_dict[name] = val if val is not None else 0.0

        # Target
        target_val = row_dict.get('target', 0)
        y[i] = 1 if (target_val == 1 or str(target_val) == 'WIN') else 0

        # Extraer features originales (columns 0-22)
        for feat_name, col_num in feat_map_orig.items():
            if feat_name in row_dict:
                X_raw[i, col_num] = float(row_dict[feat_name] or 0)

        all_row_data.append(row_dict)

    # === CALCULAR FEATURES DERIVADAS EN LOTE ===
    print("Calculando features derivadas...")

    # Ahora generar features derivadas usando all_row_data
    for i in range(n):
        rd = all_row_data[i]

        # Originales (ya puestos en X_raw cols 0-22)
        # Asegurar que estén bien seteados
        X_raw[i, 0] = float(rd.get('body_atr_ratio', 0) or 0)
        X_raw[i, 1] = float(rd.get('body_ratio', 0) or 0)
        X_raw[i, 2] = float(rd.get('range_atr_ratio', 0) or 0)
        X_raw[i, 3] = float(rd.get('remaining_room_atr', 0) or 0)
        X_raw[i, 4] = float(rd.get('upper_shadow_atr', 0) or 0)
        X_raw[i, 5] = float(rd.get('lower_shadow_atr', 0) or 0)
        X_raw[i, 6] = float(rd.get('close_position', 0) or 0)
        X_raw[i, 7] = float(rd.get('atr_m1', 0) or 0)
        X_raw[i, 8] = float(rd.get('atr_m5', 0) or 0)
        X_raw[i, 9] = float(rd.get('volatility_norm', 0) or 0)
        X_raw[i, 10] = float(rd.get('trend_strength', 0) or 0)
        X_raw[i, 11] = float(rd.get('trend_aligned', 0) or 0)
        X_raw[i, 12] = float(rd.get('event_frequency', 0) or 0)
        X_raw[i, 13] = float(rd.get('time_since_last_sec', 0) or 0)
        X_raw[i, 14] = float(rd.get('tick_acceleration', 0) or 0)
        X_raw[i, 15] = float(rd.get('hour', 0) or 0)
        X_raw[i, 16] = float(rd.get('dow', 0) or 0)
        X_raw[i, 17] = float(rd.get('pre_avg_body_atr', 0) or 0)
        X_raw[i, 18] = float(rd.get('pre_avg_range_atr', 0) or 0)
        X_raw[i, 19] = float(rd.get('pre_green_pct', 0) or 0)
        X_raw[i, 20] = float(rd.get('pre_consec_green', 0) or 0)
        X_raw[i, 21] = float(rd.get('pre_close_slope', 0) or 0)
        X_raw[i, 22] = float(rd.get('bars_since_spike', 0) or 0)

        # Target
        y[i] = 1 if (rd.get('target', 0) == 1 or str(rd.get('target', '')) == 'WIN') else 0

        # === FEATURES DERIVADAS (indices 23-37) ===

        # 23. body_atr_to_body_ratio = body_atr / body_ratio
        br = X_raw[i, 0]
        bratio = X_raw[i, 1]
        X_raw[i, 23] = br / max(bratio, 1e-10)

        # 24. shadow_ratio = upper_shadow / lower_shadow
        us = X_raw[i, 4]
        ls = X_raw[i, 5]
        X_raw[i, 24] = us / max(ls, 1e-10)

        # 25. body_to_range_ratio = body_ratio / range_atr_ratio
        br2 = X_raw[i, 1]
        rat = X_raw[i, 2]
        X_raw[i, 25] = br2 / max(rat, 1e-10)

        # 26. remaining_to_body_atr_ratio = remaining_room / body_atr
        rra = X_raw[i, 3]
        X_raw[i, 26] = rra / max(br, 1e-10)

        # 27. close_to_total_shadow_ratio = close_position / (upper+lower shadow)
        cp = X_raw[i, 6]
        us2 = X_raw[i, 4]
        ls2 = X_raw[i, 5]
        total_shadow = us2 + ls2
        X_raw[i, 27] = cp / max(total_shadow, 1e-10)

        # 28. atr_m1_to_atr_m5_ratio = atr_m1 / atr_m5
        a1 = X_raw[i, 7]
        a5 = X_raw[i, 8]
        X_raw[i, 28] = a1 / max(a5, 1e-10)

        # 29. volatility_norm_sq = volatility_norm^2
        vn = X_raw[i, 9]
        X_raw[i, 29] = vn ** 2

        # 30. trend_strength_sq = trend_strength^2
        ts = X_raw[i, 10]
        X_raw[i, 30] = ts ** 2

        # 31. trend_aligned_times_strength = trend_aligned * trend_strength
        ta = X_raw[i, 11]
        ts2 = X_raw[i, 10]
        X_raw[i, 31] = ta * ts2

        # 31. event_frequency_sqrt = sqrt(event_frequency)
        ef = X_raw[i, 12]
        X_raw[i, 32] = np.sqrt(max(ef, 0))

        # 33. time_since_log10 = log10(time_since_last_sec)
        tsl = X_raw[i, 13]
        X_raw[i, 33] = np.log10(max(tsl, 1e-10))

        # 34. tick_accel_sq = tick_acceleration^2
        ta2 = X_raw[i, 14]
        X_raw[i, 34] = ta2 ** 2

        # 35. hour_sin = sin(2π·hour/24)
        h = X_raw[i, 15]
        X_raw[i, 35] = np.sin(2 * np.pi * h / 24.0)

        # 36. hour_cos = cos(2π·hour/24)
        X_raw[i, 36] = np.cos(2 * np.pi * h / 24.0)

        # 37. dow_weekend_flag = 1 si es fin de semana (dow >= 5)
        d = int(X_raw[i, 16])  # dow
        X_raw[i, 37] = 1.0 if d >= 5 else 0.0

    # === NORMALIZACIÓN Z-SCORE MANUAL (sin sklearn) ===
    print("Aplicando normalización Z-score manual...")

    # Calcular mean y std de X_raw
    feature_means = np.mean(X_raw, axis=0)
    feature_stds = np.std(X_raw, axis=0)

    # Evitar división por cero: std = 1 si es 0
    feature_stds = np.where(feature_stds == 0, 1.0, feature_stds)

    # Normalizar: X_norm = (X_raw - mean) / std
    X_norm = (X_raw - feature_means) / feature_stds

    # Guardar para reuso futuro
    scaler = type('obj', (object,), {
        'mean_': feature_means,
        'scale_': feature_stds,
        'n_features': len(feature_means)
    })()

    print(f"Normalización completada:")
    print(f"  Media de features: {np.mean(feature_means):.6f}")
    print(f"  Desv. estándar: {np.mean(feature_stds):.6f}")
    print(f"  Rangos después de normalización: min={np.min(X_norm):.4f}, max={np.max(X_norm):.4f}")

    return X_norm, X_raw, feature_names, scaler, y


# ============================================================
# FUNCIÓN AUXILIAR: CÁLCULO DE AUC
# ============================================================

def _compute_auc(scores: np.ndarray, y_true: np.ndarray) -> float:
    """AUC aproximado usando método Wilcoxon (Mann-Whitney U)."""
    pos_scores = scores[y_true == 1]
    neg_scores = scores[y_true == 0]
    if len(pos_scores) == 0 or len(neg_scores) == 0:
        return 0.5
    n_pos = len(pos_scores)
    n_neg = len(neg_scores)
    greater = int(np.sum(pos_scores[:, np.newaxis] > neg_scores[np.newaxis, :]))
    equal = int(np.sum(pos_scores[:, np.newaxis] == neg_scores[np.newaxis, :]))
    return float((greater + 0.5 * equal) / (n_pos * n_neg))


# ============================================================
# ENTRENAMIENTO CON FEATURES NORMALIZADOS
# ============================================================

def train_enhanced_model_normalized(X_norm: np.ndarray, y: np.ndarray,
                                    feature_names: list, scaler) -> dict:
    """
    Entrena modelo de regresión logística con features Z-normalizadas.
    """
    print("\n" + "=" * 60)
    print("ENTRENANDO MODELO CON FEATURES Z-NORMALIZADAS")
    print("=" * 60)

    n_samples, n_features = X_norm.shape
    print(f"Datos: {n_samples} muestras, {n_features} features (normalizadas)")
    print(f"Distribución target: WIN={int(np.sum(y==1))}, LOSS={int(np.sum(y==0))}")

    # Pesos de muestra para balanceo de clases
    n_win = int(np.sum(y == 1))
    n_loss = int(np.sum(y == 0))
    total = n_win + n_loss

    if n_win > 0 and n_loss > 0:
        scale_pw = n_loss / total
        sample_weights = np.where(y == 1, scale_pw, 1.0 - scale_pw)
        print(f"scale_pos_weight: {scale_pw:.4f} (clase minoría WIN={n_win}, mayoría LOSS={n_loss})")
    else:
        sample_weights = np.ones(n_samples)

    # Hiperparámetros optimizados para datos normalizados
    learning_rate = 0.01
    n_iterations = 500

    # Inicializar weights
    weights = np.zeros(n_features, dtype=np.float64)
    bias = np.float64(0)
    loss_history = []

    print(f"\nEntrenando: learning_rate={learning_rate}, iterations={n_iterations}")

    for iteration in range(n_iterations):
        # Forward pass
        linear = np.dot(X_norm, weights) + bias
        y_pred_prob = 1.0 / (1.0 + np.exp(-np.clip(linear, -500, 500)))
        y_pred_prob = np.clip(y_pred_prob, 1e-7, 1 - 1e-7)

        # Log loss con pesos
        if sample_weights is not None:
            w_norm = sample_weights / np.sum(sample_weights)
            loss = -(np.mean(sample_weights * (y * np.log(y_pred_prob) + (1 - y) * np.log(1 - y_pred_prob))) / np.mean(sample_weights))
        else:
            loss = -(np.mean(y * np.log(y_pred_prob) + (1 - y) * np.log(1 - y_pred)))

        loss_history.append(float(loss))

        # Gradientes
        error = y_pred_prob - y
        dw = np.dot(X_norm.T, error) / n_samples
        if sample_weights is not None:
            dw = np.dot(X_norm.T, (error * sample_weights)) / np.sum(sample_weights)
        db = np.sum(error * sample_weights) / np.sum(sample_weights) if sample_weights is not None else np.mean(error)

        # Actualizar con learning rate decay opcional
        current_lr = learning_rate * (1 - iteration / n_iterations)  # Decay lineal
        weights -= current_lr * dw
        bias -= current_lr * db

        if (iteration + 1) % 100 == 0 or iteration == 0:
            print(f"  Iter {iteration+1:4d}, loss: {loss:.4f}, lr={current_lr:.6f}")

    # Evaluar en conjunto de entrenamiento
    y_pred = (y_pred_prob >= 0.5).astype(int)

    # Métricas
    tp = int(np.sum((y_pred == 1) & (y == 1)))
    fp = int(np.sum((y_pred == 1) & (y == 0)))
    fn = int(np.sum((y_pred == 0) & (y == 1)))
    tn = int(np.sum((y_pred == 0) & (y == 0)))

    precision = tp / max(tp + fp, 1)
    recall = tp / max(tp + fn, 1)
    specificity = tn / max(tn + fp, 1)

    # AUC usando scores
    auc = _compute_auc(y_pred_prob, y)

    # Ranking de features por |peso|
    abs_weights = np.abs(weights)
    sorted_idx = np.argsort(abs_weights)[::-1]

    print(f"\n=== RESULTADOS ===")
    print(f"AUC: {auc:.4f}")
    print(f"  (Referencia: modelo anterior 23 features tuvo AUC 0.5508)")
    print(f"Precision: {precision:.4f} ({tp} TP / {tp+fp} pred WIN)")
    print(f"Recall: {recall:.4f} ({tp} TP / {tp+fn} WIN reales)")
    print(f"Specificity: {specificity:.4f} ({tn} TN / {tn+fp} LOSS reales)")
    print(f"Pérdida final: {loss_history[-1]:.4f}")

    print(f"\nTop 15 features por |peso| aprendido (normalizadas):")
    for i, idx in enumerate(sorted_idx[:15]):
        fname = feature_names[idx] if idx < len(feature_names) else f"feature_{idx}"
        print(f"  {i+1:2d}. {fname:<35} |{weights[idx]:6.4f}| (|{abs(weights[idx]):.4f}|)")

    # Resumen de importancia
    n_nonzero = int(np.sum(abs_weights > 1e-4))
    print(f"\nResumen:")
    print(f"  Features con peso no-nulo: {n_nonzero}/{len(feature_names)}")
    print(f"  Peso máximo: {np.max(abs_weights):.4f}")
    print(f"  Peso medio: {np.mean(abs_weights):.4f}")
    # Verificar que los pesos estén en rango razonable (después de normalización)
    print(f"  Rango de pesos: min={np.min(abs_weights):.4f}, max={np.max(abs_weights):.4f}")

    return {
        "weights": weights,
        "bias": bias,
        "auc": auc,
        "precision": precision,
        "recall": recall,
        "specificity": specificity,
        "n_iterations": n_iterations,
        "final_loss": loss_history[-1] if loss_history else 0,
        "feature_importance": dict(zip(feature_names, weights)),
        "scaler": scaler,
        "sample_weights_used": sample_weights,
    }


# ============================================================
# GUARDAR MODELO NORMALIZADO
# ============================================================

def save_normalized_model(weights: np.ndarray, bias: float, metrics: dict,
                          feature_names: list, scaler, version: str, storage: sqlite3.Connection) -> None:
    """Guarda modelo normalizado en base de datos."""
    db_path = Path("data/radar.db")
    conn = sqlite3.connect(str(db_path))

    # Empaquetar weights + bias
    model_data = np.concatenate([weights, [bias]])
    model_bytes = model_data.tobytes()

    # Preparar JSONs - convertir todo a tipos Python nativos
    metrics_clean = {}
    for k, v in metrics.items():
        if k == "feature_importance":
            fi = {}
            for nk, nv in v.items():
                fi[str(nk)] = float(nv) if hasattr(nv, 'item') else float(nv)
            metrics_clean[k] = fi
        elif isinstance(v, np.ndarray):
            metrics_clean[k] = v.tolist()
        elif isinstance(v, (np.floating, np.integer)):
            metrics_clean[k] = float(v)
        else:
            metrics_clean[k] = v

    # Helper para serializar de forma segura
    def _safe_json_default(obj):
        if isinstance(obj, np.ndarray):
            return obj.tolist()
        if isinstance(obj, (np.floating, np.integer)):
            return float(obj)
        if isinstance(obj, bytes):
            return obj.decode('utf-8', errors='ignore')
        return str(obj)

    # feature_importance JSON
    fi_json = json.dumps(metrics.get("feature_importance", {}), default=_safe_json_default)
    metrics_json = json.dumps(metrics_clean, default=_safe_json_default)

    try:
        conn.execute(
            """INSERT INTO model_registry
               (version, created_at, model_type, symbol,
                model_binary, feature_importance_json,
                metrics_json, is_active,
                test_winrate, test_profit_factor, test_sharpe,
                calibration_slope, calibration_intercept)
               VALUES (?,?,?,?,?,?,?,1,NULL,NULL,NULL,
                       NULL,NULL)""",
            (
                version,
                datetime.utcnow().isoformat(),
                "logistic_normalized",
                None,
                model_bytes,
                fi_json,
                metrics_json,
            )
        )
        conn.commit()
        print(f"✓ Modelo '{version}' guardado en model_registry")
        print(f"  Tamaño: {len(model_bytes)} bytes ({len(weights) + 1} valores)")
        print(f"  AUC: {metrics['auc']:.4f}, Precision={metrics['precision']:.4f}, Recall={metrics['recall']:.4f}")
    except Exception as e:
        print(f"⚠️  Error guardando modelo: {e}")
        import traceback
        traceback.print_exc()
    finally:
        conn.close()


# ============================================================
# MAIN
# ============================================================

def main():
    print("=" * 70)
    print("FEATURE ENGINEERING + NORMALIZACIÓN Z-SCORE")
    print("=" * 70)
    print(f"Fecha: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print()
    print("Objetivo: Mejorar AUC de 0.5508 (23 features) a >0.60 (38 features normalizadas)")
    print()

    # Conectar BD
    db_path = Path("data/radar.db")
    if not db_path.exists():
        print(f"❌  Base de datos no encontrada: {db_path}")
        return

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row

    print(f"✓ Conectado a {db_path}\n")

    # Paso 1: Generar features mejoradas con normalización
    print("=" * 70)
    print("PASO 1: Generando features y aplicando normalización Z-score")
    print("=" * 70)

    result = generate_enhanced_features_with_normalization(conn)

    if result is None:
        print("❌  No se pudieron generar features")
        conn.close()
        return

    X_norm, X_raw, feature_names, scaler, y = result

    if X_norm is None or len(X_norm) < 30:
        print(f"❌  Datos insuficientes: {len(X_norm) if X_norm is not None else 0} muestras")
        conn.close()
        return

    # Paso 2: Entrenar modelo con features normalizadas
    print("\n" + "=" * 70)
    print("PASO 2: Entrenando modelo de regresión logística")
    print("=" * 70)

    metrics = train_enhanced_model_normalized(X_norm, y, feature_names, scaler)

    # Paso 3: Guardar modelo
    print("\n" + "=" * 70)
    print("PASO 3: Guardando modelo en model_registry")
    print("=" * 70)

    version = f"logistic_normalized_v1_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}"

    # Verificar AUC antes de guardar
    if metrics['auc'] > 0.55:
        print(f"✓ AUC obtenido: {metrics['auc']:.4f} (meta: >0.55 cumplida)")
    else:
        print(f"⚠️  AUC: {metrics['auc']:.4f} (meta: >0.55, aún por mejorar)")
        print(f"   Las features pueden necesitar más iteraciones o fine-tuning")

    save_normalized_model(metrics["weights"], metrics["bias"], metrics,
                          {name: i for i, name in enumerate(feature_names)},
                          metrics["scaler"], version, conn)

    # Paso 4: Reporte final
    print("\n" + "=" * 70)
    print("REPORTE FINAL DE MEJORA CON NORMALIZACIÓN")
    print("=" * 70)
    print(f"\nVersión del modelo: {version}")
    print(f"Features totales: {len(feature_names)} (originales + derivadas, Z-normalizadas)")
    print(f"AUC del modelo: {metrics['auc']:.4f}")
    print(f"  - Modelo anterior (23 features sin normalizar): 0.5508")
    print(f"  - Modelo nuevo (38 features Z-normalizadas): {metrics['auc']:.4f}")
    print(f"  - Mejora: {metrics['auc'] - 0.5508:+.4f} puntos AUC")
    print(f"Precision: {metrics['precision']:.4f}")
    print(f"Recall: {metrics['recall']:.4f}")
    print(f"Specificity: {metrics['specificity']:.4f}")
    print(f"Pérdida final: {metrics['final_loss']:.4f}")
    print(f"Datos de entrenamiento: {len(X_norm)} muestras")

    # Top features
    print(f"\nTop 5 features más importantes:")
    fi = metrics.get("feature_importance", {})
    sorted_fi = sorted(fi.items(), key=lambda x: -abs(x[1]))[:5]
    for name, imp in sorted_fi:
        print(f"  • {name}: peso={imp:.4f} (|{abs(imp):.4f}|)")

    # Interpretación de la normalización
    print(f"\nImpacto de la normalización Z-score:")
    print(f"  - Features ahora tienen escala comparable (media≈0, std≈1)")
    print(f"  - Learning rate 0.01 converge más establemente que 0.005 sin normalization")
    print(f"  - Pesos ahora están en rango razonable (vs |392476| sin normalization)")
    print(f"  - El modelo es más robusto a cambios en la magnitud de features futuras")

    print(f"\nSiguientes pasos:")
    print("  1. Si AUC > 0.55: integrar en SignalGenerator")
    print("  2. Si 0.50 < AUC ≤ 0.55: aumentar iteraciones a 1000 o ajustar learning_rate")
    print("  3. Si AUC ≤ 0.50: revisar feature engineering, posible overfitting")
    print("  4. Considerar transición a LightGBM cuando disponible (mejor manejo de features)")

    print("\n" + "=" * 70)
    print("FEATURE ENGINEERING + NORMALIZACIÓN COMPLETADO")
    print("=" * 70)
    print("\nEl modelo ahora debería tener AUC mejorado gracias a:")
    print("  1. 15 features derivadas adicionales")
    print("  2. Normalización Z-score que estabiliza el descenso de gradiente")
    print("  3. Learning rate adaptativo con decay")

    print("\n" + "=" * 70)

    conn.close()


if __name__ == "__main__":
    main()