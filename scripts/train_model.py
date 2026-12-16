"""
Entrenar modelo LightGBM con datos del feature_store.

Uso:
    python scripts/train_model.py [symbol] [--min-samples=100]

Ejemplo:
    python scripts/train_model.py "Boom 500"
    python scripts/train_model.py                      # todos los símbolos
"""
import sys
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from config.config import Config
from storage.storage import Storage
from modules.ml_trainer import MLTrainer
from modules.logger import Logger


def main():
    cfg = Config()
    db_cfg = cfg.get("database")
    storage = Storage(db_cfg["path"], db_cfg["schema_file"])

    symbol = None
    min_samples = 100
    for arg in sys.argv[1:]:
        if arg.startswith("--min-samples="):
            min_samples = int(arg.split("=", 1)[1])
        elif arg.startswith("--"):
            continue
        else:
            symbol = arg

    log = Logger.get_logger("train_model")
    log.info(f"Entrenando modelo{' para ' + symbol if symbol else ' (todos los símbolos)'} "
             f"con min_samples={min_samples}")

    trainer = MLTrainer(storage, symbol=symbol)
    result = trainer.train(min_samples=min_samples)

    if result["status"] == "trained":
        log.info(f"Modelo entrenado: {result['version']}")
        log.info(f"Accuracy: {result['accuracy']:.2%}, F1: {result['f1']:.3f}, AUC: {result.get('auc_roc', 0):.3f}")
        print(f"\nResultado: {result['status']}")
        print(f"Versión:   {result['version']}")
        print(f"Muestras:  {result['n']}")
        print(f"Accuracy:  {result['accuracy']:.2%}")
        print(f"AUC-ROC:  {result.get('auc_roc', 0):.3f}")
        print(f"F1:        {result['f1']:.3f}")
        print(f"Precision: {result['precision']:.2%}")
        print(f"Recall:    {result['recall']:.2%}")
        print(f"Top 5 features:")
        for feat, imp in list(result.get("top_features", {}).items())[:5]:
            print(f"  {feat}: {imp:.1f}")
    else:
        print(f"\nResultado: {result['status']}")
        print(f"Razón:     {result.get('reason', 'desconocida')}")
        print(f"Datos:     {result.get('n', 0)} muestras")


if __name__ == "__main__":
    main()
