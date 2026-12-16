#!/usr/bin/env python3
"""
Comparador de backtests: Sistema heurístico actual vs Modelo IA (Regresión Logística).

Compara el rendimiento del sistema actual (basado en reglas hard-coded)
con el nuevo modelo de clasificación de regresión logística entrenado.
"""

import sys
import json
import numpy as np
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from config.config import Config
from storage.storage import Storage


# ============================================================
# CONFIGURACIÓN DE FEATURES
# ============================================================

FEATURE_ORDER = [
    "body_atr_ratio", "body_ratio", "range_atr_ratio", "remaining_room_atr",
    "upper_shadow_atr", "lower_shadow_atr", "close_position",
    "atr_m1", "atr_m5", "volatility_norm", "trend_strength",
    "trend_aligned", "event_frequency", "time_since_last_sec",
    "tick_acceleration", "hour", "dow",
    "pre_avg_body_atr", "pre_avg_range_atr", "pre_green_pct",
    "pre_consec_green", "pre_close_slope", "bars_since_spike",
]


# ============================================================
# CARGAR MODELO DESDE BASE DE DATOS
# ============================================================

def load_model_from_registry(storage: Storage) -> dict:
    """
    Carga el modelo de regresión logística activo desde model_registry.
    """
    print("=== CARGANDO MODELO DESDE model_registry ===")

    with storage._lock, storage._connect() as conn:
        row = conn.execute(
            "SELECT version, model_binary, feature_importance_json, metrics_json "
            "FROM model_registry "
            "WHERE model_type='logistic_numpy' AND is_active=1 "
            "ORDER BY created_at DESC LIMIT 1"
        ).fetchone()

    if row is None:
        print("❌  No hay modelo activo en model_registry.")
        print("   Ejecuta primero: python train_ml_classifier.py")
        return None

    version = row["version"]
    model_bytes = row["model_binary"]
    fi_json = row["feature_importance_json"]
    metrics_json = row["metrics_json"]

    print(f"Modelo encontrado: {version}")

    # Deserializar modelo: weights + bias
    try:
        # El modelo se guardó como array plano: [w1, w2, ..., wn, bias]
        model_data = np.frombuffer(model_bytes, dtype=np.float64)
        n_features = len(FEATURE_ORDER)

        if len(model_data) != n_features + 1:
            print(f"⚠️  Tamaño de modelo inesperado: esperados {n_features + 1}, got {len(model_data)}")
            # Intentar de todas formas
            n_features = len(model_data) - 1

        weights = model_data[:n_features]
        bias = model_data[n_features]

        print(f"  Peso total: {len(model_bytes)} bytes")
        print(f"  {n_features} weights + 1 bias cargados")

    except Exception as e:
        print(f"⚠️  Error deserializando modelo: {e}")
        return None

    # Cargar métricas
    metrics = {}
    if metrics_json:
        try:
            metrics = json.loads(metrics_json)
            print(f"  Métricas cargadas: AUC={metrics.get('auc', 'N/A')}")
        except Exception:
            pass

    # Cargar feature importance
    feature_importance = {}
    if fi_json:
        try:
            feature_importance = json.loads(fi_json)
            print(f"  Feature importance cargada ({len(feature_importance)} features)")
        except Exception:
            pass

    return {
        "version": version,
        "weights": weights,
        "bias": bias,
        "metrics": metrics,
        "feature_importance": feature_importance,
    }


# ============================================================
# CLASE LOGíSTICA PARA PREDICCIONES
# ============================================================

class LogisticModel:
    """Wrapper simple para el modelo de regresión logística."""

    def __init__(self, weights, bias, feature_order):
        self.weights = np.array(weights, dtype=np.float64)
        self.bias = np.float64(bias)
        self.feature_order = feature_order

    def predict_proba(self, features_dict: dict) -> float:
        """
        Predice probabilidad de WIN dado un diccionario de features.
        P(WIN) = 1 / (1 + exp(-(w·x + b)))
        """
        # Construir vector de features
        x = np.array([features_dict.get(k, 0.0) for k in self.feature_order],
                     dtype=np.float64)

        # Línea de decisión
        linear = np.dot(x, self.weights) + self.bias

        # Sigmoid
        prob = 1 / (1 + np.exp(-np.clip(linear, -500, 500)))

        return float(prob)

    def predict(self, features_dict: dict, threshold: float = 0.5) -> str:
        """
        Predice clase: 'WIN' si prob >= threshold, sino 'LOSS'.
        """
        prob = self.predict_proba(features_dict)
        return "WIN" if prob >= threshold else "LOSS"


# ============================================================
# EXTRAER DATOS PARA BACKTEST
# ============================================================

def extract_backtest_data(storage: Storage, symbols: list = None) -> dict:
    """
    Extrae datos históricos de feature_store y backtest_trades.
    """
    print("=== EXTRACTANDO DATOS HISTÓRICOS ===")

    # Cargar feature_store
    where_sym = f"AND f.symbol IN ({','.join(['?'] * len(symbols))})" if symbols else ""
    params = symbols if symbols else ()

    sql_features = f"""
        SELECT
            f.id,
            f.symbol,
            f.direction,
            f.body_atr_ratio, f.body_ratio, f.range_atr_ratio, f.remaining_room_atr,
            f.upper_shadow_atr, f.lower_shadow_atr, f.close_position,
            f.atr_m1, f.atr_m5, f.volatility_norm, f.trend_strength,
            f.trend_aligned, f.event_frequency, f.time_since_last_sec,
            f.tick_acceleration, f.hour, f.dow,
            f.pre_avg_body_atr, f.pre_avg_range_atr, f.pre_green_pct,
            f.pre_consec_green, f.pre_close_slope, f.bars_since_spike,
            CASE WHEN f.result='WIN' THEN 1 ELSE 0 END AS target,
            f.result AS actual_result
        FROM feature_store f
        WHERE f.result IN ('WIN', 'LOSS')
            AND f.body_atr_ratio IS NOT NULL
            AND f.body_ratio IS NOT NULL
            AND f.range_atr_ratio IS NOT NULL
            AND f.remaining_room_atr IS NOT NULL
        {where_sym}
        ORDER BY f.detected_at
    """

    with storage._lock, storage._connect() as conn:
        rows = conn.execute(sql_features, params).fetchall()

    n = len(rows)
    print(f"Filas de feature_store: {n}")

    # Estadísticas baseline
    hist_winrate = conn.execute(
        "SELECT AVG(CASE WHEN result='WIN' THEN 1.0 ELSE 0.0 END) FROM backtest_trades"
    ).fetchone()[0] or 0

    hist_pnl = conn.execute("SELECT SUM(pnl) FROM backtest_trades").fetchone()[0] or 0

    # Distribución
    class_dist = conn.execute(
        "SELECT result, COUNT(*) FROM feature_store WHERE result IN ('WIN','LOSS') GROUP BY result"
    ).fetchall()

    print(f"\nEstadísticas baseline:")
    print(f"  Winrate histórico (backtest_trades): {hist_winrate*100:.1f}%")
    print(f"  PnL total histórico: ${hist_pnl:.2f}")
    print(f"  Distribución feature_store: ", end="")
    for c in class_dist:
        print(f"{c[0]}={c[1]} ", end="")
    print()

    return {
        "features": rows,
        "hist_winrate": hist_winrate,
        "hist_pnl": hist_pnl,
        "n_features": n,
    }


# ============================================================
# PREDICCIONES DEL MODELO IA
# ============================================================

def predict_with_ia_model(model_data: dict, features_row: dict) -> dict:
    """
    Realiza una predicción usando el modelo IA.
    """
    if model_data is None:
        return {"prob_win": 0.0, "pred_class": "LOSS", "confidence": "N/A"}

    try:
        logistic = LogisticModel(
            weights=model_data["weights"],
            bias=model_data["bias"],
            feature_order=FEATURE_ORDER,
        )

        # Extraer features
        feat = {k: features_row.get(k, 0.0) for k in FEATURE_ORDER}

        prob_win = logistic.predict_proba(feat)
        pred_class = logistic.predict(feat, threshold=0.5)

        # Nivel de confianza basado en qué tan lejos está del umbral
        confidence = "HIGH" if abs(prob_win - 0.5) > 0.2 else ("MEDIUM" if abs(prob_win - 0.5) > 0.1 else "LOW")

        return {
            "prob_win": round(prob_win * 100, 1),  # Convertir a porcentaje
            "pred_class": pred_class,
            "confidence": confidence,
        }
    except Exception as e:
        print(f"⚠️  Error en predicción IA: {e}")
        return {"prob_win": 0.0, "pred_class": "LOSS", "confidence": "ERROR"}


# ============================================================
# COMPARAR SISTEMAS HEURÍSTICO vs IA
# ============================================================

def compare_systems(storage: Storage, model_data: dict, features_data: dict) -> dict:
    """
    Compara el sistema heurístico actual vs el modelo IA.
    """
    print("\n" + "=" * 70)
    print("COMPARACIÓN: SISTEMA HEURÍSTICO vs MODELO IA")
    print("=" * 70)

    features_rows = features_data["features"]
    hist_winrate = features_data["hist_winrate"]
    hist_pnl = features_data["hist_pnl"]

    # Contadores
    heur_signals = 0
    heur_win = 0
    heur_loss = 0

    ia_signals = 0
    ia_win = 0
    ia_loss = 0
    ia_prob_sum = 0

    detailed_comparison = []

    print(f"\nProcesando {len(features_rows)} señales históricas...")

    for i, row in enumerate(features_rows):
        # Extraer features
        feat = {k: row.get(k, 0.0) for k in FEATURE_ORDER}

        # Resultado real
        actual_result = row.get("actual_result", "LOSS")
        actual_target = 1 if actual_result == "WIN" else 0

        direction = row.get("direction", "BUY")

        # --- SISTEMA HEURÍSTICO ---
        # Reglas simplificadas basadas en Analyzer.check_precursor
        body_atr = feat.get("body_atr_ratio", 0)
        body_ratio = feat.get("body_ratio", 1)
        remaining_room = feat.get("remaining_room_atr", 0)

        heur_passa = (
            body_atr >= 0.8 and
            body_ratio <= 0.6 and
            remaining_room >= 0.6
        )

        if heur_passa:
            heur_signals += 1
            if actual_target == 1:
                heur_win += 1
            else:
                heur_loss += 1

        # --- MODELO IA ---
        pred = predict_with_ia_model(model_data, feat)
        prob_win = pred["prob_win"] / 100.0  # Convertir a fracción
        pred_class = pred["pred_class"]

        ia_prob_sum += prob_win

        if pred_class == "WIN":
            ia_signals += 1
            if actual_target == 1:
                ia_win += 1
            else:
                ia_loss += 1

        # Guardar comparación detallada de primeras 20
        if i < 20:
            detailed_comparison.append({
                "id": row.get("id", i),
                "symbol": row.get("symbol", "?"),
                "direction": direction,
                "body_atr_ratio": body_atr,
                "body_ratio": body_ratio,
                "remaining_room": remaining_room,
                "heur_passa": heur_passa,
                "heur_result": "WIN" if actual_target == 1 else "LOSS",
                "ia_prob_win": pred["prob_win"],
                "ia_pred": pred_class,
                "ia_result": "WIN" if actual_target == 1 else "LOSS",
            })

    # --- CALCULAR MÉTRICAS ---
    heur_winrate = (heur_win / heur_signals * 100) if heur_signals > 0 else 0
    ia_winrate = (ia_win / ia_signals * 100) if ia_signals > 0 else 0

    # PnL estimado (riesgo 1% por trade, RR 1.5)
    risk_pct = 0.01
    rr = 1.5

    heur_pnl = (heur_win * risk_pct * rr) - (heur_loss * risk_pct)
    ia_pnl = (ia_win * risk_pct * rr) - (ia_loss * risk_pct)

    winrate_improvement = ia_winrate - heur_winrate
    pnl_improvement = ia_pnl - heur_pnl

    reporte = {
        "n_total": len(features_rows),
        "heuristic": {
            "signals_generated": heur_signals,
            "winrate": round(heur_winrate, 2),
            "win_count": heur_win,
            "loss_count": heur_loss,
            "pnl_estimated": round(heur_pnl, 2),
        },
        "ia_model": {
            "signals_generated": ia_signals,
            "winrate": round(ia_winrate, 2),
            "win_count": ia_win,
            "loss_count": ia_loss,
            "avg_probability": round(ia_prob_sum / max(ia_signals, 1), 1),
            "pnl_estimated": round(ia_pnl, 2),
        },
        "improvements": {
            "winrate_change": round(winrate_improvement, 2),
            "pnl_change": round(pnl_improvement, 2),
        },
        "historical_baseline": {
            "historical_winrate": round(hist_winrate * 100, 2),
            "historical_pnl": round(hist_pnl, 2),
        },
        "detailed_comparison": detailed_comparison,
    }

    # Mostrar reporte
    print(f"\n--- RESULTADOS ---")
    print(f"Señales totales analizadas: {features_data['n_features']}")
    print()

    print(f"SISTEMA HEURÍSTICO ACTUAL:")
    print(f"  Señales generadas: {reporte['heuristic']['signals_generated']}")
    print(f"  Winrate: {reporte['heuristic']['winrate']}% "
          f"({reporte['heuristic']['win_count']} WIN / {reporte['heuristic']['signals_generated']} señales)")
    print(f"  PnL estimado: ${reporte['heuristic']['pnl_estimated']:.2f}")

    print(f"\nMODELO IA (Regresión Logística):")
    print(f"  Señales generadas: {reporte['ia_model']['signals_generated']}")
    print(f"  Winrate: {reporte['ia_model']['winrate']}% "
          f"({reporte['ia_model']['win_count']} WIN / {reporte['ia_model']['signals_generated']} señales)")
    print(f"  Prob. promedio: {reporte['ia_model']['avg_probability']}%")
    print(f"  PnL estimado: ${reporte['ia_model']['pnl_estimated']:.2f}")

    print(f"\nMEJORAS:")
    print(f"  Cambio winrate: {reporte['improvements']['winrate_change']:+.1f} puntos porcentuales")
    print(f"  Cambio PnL: ${reporte['improvements']['pnl_change']:+.2f}")

    print(f"\nBASELINE HISTÓRICO:")
    print(f"  Winrate histórico: {reporte['historical_baseline']['historical_winrate']}%")
    print(f"  PnL histórico: ${reporte['historical_baseline']['historical_pnl']:.2f}")

    # Tabla comparativa
    print(f"\n--- TABLA COMPARATIVA RESUMIDA ---")
    print(f"{'Métrica':<25} {'Heurístico':>15} {'Modelo IA':>15} {'Mejora':>10}")
    print(f"{'-'*25} {'-'*15} {'-'*15} {'-'*10}")
    print(f"{'Winrate (%)':<25} {reporte['heuristic']['winrate']:>15.2f} "
          f"{reporte['ia_model']['winrate']:>15.2f} "
          f"{reporte['improvements']['winrate_change']:>+9.2f}")
    print(f"{'PnL ($)':<25} {reporte['heuristic']['pnl_estimated']:>15.2f} "
          f"{reporte['ia_model']['pnl_estimated']:>15.2f} "
          f"{reporte['improvements']['pnl_change']:>+9.2f}")
    print(f"{'Señales':<25} {reporte['heuristic']['signals_generated']:>15} "
          f"{reporte['ia_model']['signals_generated']:>15} "
          f"{reporte['ia_model']['signals_generated'] - reporte['heuristic']['signals_generated']:>+9}")

    return reporte


# ============================================================
# GENERAR REPORTE DE IMPORTANCIA DE FEATURES
# ============================================================

def generate_feature_importance_report(model_data: dict):
    """
    Muestra la importancia de features aprendida por el modelo.
    """
    if model_data is None or model_data["feature_importance"] is None:
        print("\n⚠️  No hay importancia de features disponible en el modelo guardado.")
        return

    fi = model_data["feature_importance"]
    fi_sorted = dict(sorted(fi.items(), key=lambda x: -abs(x[1])))

    print("\n" + "=" * 70)
    print("IMPORTANCIA DE FEATURES - Modelo Regresión Logística")
    print("=" * 70)
    print("\nFeatures con mayor peso para la decisión del modelo:\n")

    for i, (name, importance) in enumerate(fi_sorted.items(), 1):
        abs_imp = abs(importance)
        bar_len = int(abs_imp / max(abs(v) for v in fi.values()) * 30) if fi else 0
        bar = "█" * bar_len + "░" * (30 - bar_len)
        print(f"  {i:2d}. {name:<30} {importance:6.4f} |{bar}| (|{abs_imp:.4f}|)")

    print("\nTop 5 features más importantes:")
    top5 = list(fi_sorted.items())[:5]
    for name, imp in top5:
        print(f"  • {name}: peso={imp:.4f} (|{abs(imp):.4f}|)")


# ============================================================
# MAIN
# ============================================================

def main():
    print("=" * 70)
    print("COMPARADOR DE BACKTESTS: Heurístico vs Modelo IA (Regresión Logística)")
    print("=" * 70)
    print(f"Fecha: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print()

    # Configurar manualmente para evitar requerimiento de MT5_LOGIN/MTPASSWORD
# (solo usamos la base de datos existente)
db_path = Path(__file__).parent / "data" / "radar.db"
db_schema = Path(__file__).parent / "config" / "schema.sql"

if not db_path.exists():
    print(f"❌  Base de datos no encontrada: {db_path}")
    print("   Asegúrate de que radar.db existe en la carpeta data/")
    return

# Crear storage sin validaciones de credenciales MT5
storage = Storage(str(db_path), str(db_schema))
print(f"✓ Base de datos conectada: {db_path}")

    # Paso 1: Cargar datos históricos
    features_data = extract_backtest_data(storage, symbols=None)

    if features_data["n_features"] < 30:
        print(f"\n❌  Datos insuficientes: solo {features_data['n_features']} filas en feature_store.")
        print("   Ejecuta primero train_ml_classifier.py para entrenar el modelo.")
        return

    # Paso 2: Cargar modelo IA
    model_data = load_model_from_registry(storage)

    if model_data is None:
        print("\n⚠️  No hay modelo IA entrenado. Entrenando ahora...")
        from train_ml_classifier import load_training_data, train_model, save_model_to_registry

        X, y, feature_names, sample_weights = load_training_data(storage, min_samples=50)
        if len(X) < 30:
            print("❌  No se pueden entrenar con tan pocos datos.")
            return

        model, metrics = train_model(X, y, sample_weights, feature_names)
        version = save_model_to_registry(storage, model, metrics,
                                          f"logistic_numpy_v1_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}")
        print(f"\nModelo entrenado y guardado: {version}")

        # Recargar modelo
        model_data = load_model_from_registry(storage)

    if model_data is None:
        print("❌  No se pudo cargar el modelo después del entrenamiento.")
        return

    # Paso 3: Comparar sistemas
    reporte = compare_systems(storage, model_data, features_data)

    # Paso 4: Feature importance
    generate_feature_importance_report(model_data)

    # Paso 5: Resumen final
    print("\n" + "=" * 70)
    print("RESUMEN EJECUTIVO")
    print("=" * 70)
    print(f"Datos analizados: {reporte['n_total']} señales históricas")
    print(f"\nWinrate heurístico: {reporte['heuristic']['winrate']}%")
    print(f"Winrate modelo IA:  {reporte['ia_model']['winrate']}%")
    print(f"\nMejora en winrate: {reporte['improvements']['winrate_change']:+.1f} puntos porcentuales")
    print(f"Mejora en PnL:      ${reporte['improvements']['pnl_change']:+.2f}")
    print(f"\nBaseline histórico: {reporte['historical_baseline']['historical_winrate']}% winrate, "
          f"${reporte['historical_baseline']['historical_pnl']:.2f} PnL")

    if reporte['improvements']['winrate_change'] > 0:
        print("\n✅  El modelo IA MUESTRA MEJORA respecto al sistema heurístico actual.")
    elif reporte['improvements']['winrate_change'] < 0:
        print("\n⚠️  El modelo IA por ahora tiene winrate menor. Necesita más datos o ajuste de features.")
    else:
        print("\nℹ️  El modelo IA tiene winrate similar al sistema actual.")

    print("\n" + "=" * 70)


if __name__ == "__main__":
    main()