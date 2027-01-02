"""Calidad de las estimaciones de trayectos y spikes almacenadas en demo."""
import argparse
import json
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from modules.compatibility_audit import database
from modules.deriv_signal_mapper import SYMBOL_MAP_DERIV
from modules.path_model import PATH_HEADS, PathModel


def report(path, model, since, code=None):
    groups = {}
    with database(Path(path).resolve().as_uri()+"?mode=ro", uri=True) as db:
        for account, symbol, raw, actual, spike in db.execute("""
            SELECT account, symbol, forecast, actual, spike_actual FROM path_forecasts
            WHERE sha=? AND bar_time>=? ORDER BY account, symbol, bar_time
        """, (model.sha, since)):
            name = SYMBOL_MAP_DERIV[symbol]
            if code and code != name:
                continue
            group = groups.setdefault((account, name), dict(account=account, symbol=name,
                rows=0, pending_paths=0, gaps=0, pending_ticks=0, missing_ticks=0, metrics={}))
            group["rows"] += 1
            forecast = json.loads(raw)
            params = model.models[name]
            for key, values, observed, heads in [
                ("path", forecast["scores"], actual, PATH_HEADS),
                ("spike", forecast.get("spike"), spike, ["spike_1", "spike_5"]),
            ]:
                if values is None:
                    continue
                if observed is None:
                    group["pending_paths" if key == "path" else "pending_ticks"] += 1
                    continue
                labels = json.loads(observed)
                if labels == "gap":
                    group["gaps"] += 1
                    continue
                if key == "spike" and labels[0] < 0:
                    group["missing_ticks"] += 1
                    continue
                for head, p, hit, base in zip(heads, values, labels, params[key]["base"]):
                    item = group["metrics"].setdefault(head, dict(n=0, hits=0, ambiguous=0,
                        predicted=0., brier=0., brier_base=0., base=base))
                    y = int(hit == 1)
                    item["n"] += 1
                    item["hits"] += y
                    item["ambiguous"] += int(hit == -1)
                    item["predicted"] += p
                    item["brier"] += (p-y)**2
                    item["brier_base"] += (base-y)**2
    for group in groups.values():
        for item in group["metrics"].values():
            item["observed"] = item["hits"]/item["n"]
            for field in ("predicted", "brier", "brier_base"):
                item[field] /= item["n"]
    return dict(sha=model.sha, groups=list(groups.values()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=ROOT/"data"/"compatibility.sqlite3")
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument("--symbol", help="Ejemplo: CRASH500 o R_100")
    args = parser.parse_args()
    if args.hours < 1:
        parser.error("Usa un número positivo de horas")
    model = PathModel.load(ROOT/"config"/"paths_v1")
    if args.symbol and args.symbol not in model.models:
        parser.error("Símbolo fuera del modelo")
    print(json.dumps(report(args.db, model, time.time()-args.hours*3600, args.symbol), indent=2))
