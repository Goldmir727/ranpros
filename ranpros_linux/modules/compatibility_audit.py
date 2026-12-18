"""Medición observacional: propuestas únicamente, nunca compra contratos."""
from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import asdict
from pathlib import Path
from contextlib import contextmanager


@contextmanager
def database(path, **kwargs):
    db = sqlite3.connect(path, **kwargs)
    try:
        with db:
            yield db
    finally:
        db.close()


class CompatibilityAudit:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with database(self.path) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS observations (
                account TEXT NOT NULL, environment TEXT NOT NULL,
                model_sha TEXT NOT NULL, symbol TEXT NOT NULL,
                bar_time INTEGER NOT NULL, observed_at REAL NOT NULL,
                outcome TEXT NOT NULL, payload TEXT NOT NULL,
                PRIMARY KEY(account, environment, model_sha, symbol, bar_time)
            )""")

    async def observe(self, signal, contract, connector, executor, environment):
        account = connector.account_id or "public"
        key = (account, environment, signal["model_sha256"],
               signal["symbol"], int(signal["signal_bar_time"]))
        with database(self.path) as db:
            if db.execute("""SELECT 1 FROM observations WHERE account=? AND
                environment=? AND model_sha=? AND symbol=? AND bar_time=?""", key).fetchone():
                return None
        limits = {}
        outcome = "unverifiable"
        detail = ""
        try:
            if not connector.account_id:
                detail = "Sin cuenta autenticada"
            elif "limit_order" not in contract.to_api_dict():
                detail = "Sin SL/TP de servidor; no comparable"
            else:
                limits = await executor.validate_server_limits(contract)
                detail = limits.get("detail", "")
                if limits.get("verified"):
                    if not limits["ok"]:
                        outcome = "incompatible"
                    else:
                        # Comprobar también la propuesta completa, sin comprar.
                        proposal = await connector.proposal(contract.to_api_dict())
                        if proposal and proposal.get("id"):
                            outcome = "compatible"
                        else:
                            detail = "Propuesta completa no verificable"
        except Exception as exc:
            detail = f"Consulta no verificable: {type(exc).__name__}"
        payload = {
            "signal": signal, "contract": asdict(contract), "limits": limits,
            "detail": detail, "measurement_version": 1,
            "definition": "server_minima_and_full_proposal",
        }
        with database(self.path) as db:
            db.execute("INSERT OR IGNORE INTO observations VALUES (?,?,?,?,?,?,?,?)",
                       (*key, time.time(), outcome,
                        json.dumps(payload, ensure_ascii=False, allow_nan=False)))
        return outcome


def compatibility_report(path, *, since=0.0, account=None, model_sha=None):
    """Informe separado por cuenta, entorno, modelo y símbolo; sin mezclar muestras."""
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with database(uri, uri=True) as db:
        rows = db.execute("""SELECT account, environment, model_sha, symbol,
            outcome, COUNT(*), MIN(observed_at), MAX(observed_at)
            FROM observations WHERE observed_at>=?
            AND (? IS NULL OR account=?) AND (? IS NULL OR model_sha=?)
            GROUP BY account, environment, model_sha, symbol, outcome
            ORDER BY account, environment, model_sha, symbol""",
            (since, account, account, model_sha, model_sha)).fetchall()
    groups = {}
    for account_id, env, sha, symbol, outcome, count, first, last in rows:
        key = (account_id, env, sha, symbol)
        item = groups.setdefault(key, dict(account=account_id, environment=env,
            model_sha=sha, symbol=symbol, compatible=0, incompatible=0,
            unverifiable=0, first=first, last=last))
        item[outcome] += count
        item["first"] = min(item["first"], first)
        item["last"] = max(item["last"], last)
    for item in groups.values():
        verified = item["compatible"] + item["incompatible"]
        item["verified"] = verified
        item["compatibility_pct"] = round(100 * item["compatible"] / verified, 2) if verified else None
    return list(groups.values())
