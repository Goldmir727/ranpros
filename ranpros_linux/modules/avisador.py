"""Diario de Options demo. Solo lee observaciones y escribe decisiones locales."""
import json
import math
import sqlite3
import time

from modules.compatibility_audit import database


class Journal:
    def __init__(self, path):
        self.path = path
        with database(path) as db:
            db.execute("""CREATE INDEX IF NOT EXISTS observations_feed
                       ON observations(account, environment)""")
            db.execute("""CREATE INDEX IF NOT EXISTS observations_outcomes
                       ON observations(account, environment, outcome)""")
            db.execute("""CREATE INDEX IF NOT EXISTS observations_by_symbol
                       ON observations(account, environment, symbol)""")
            db.execute("""CREATE TABLE IF NOT EXISTS journal (
                account TEXT, environment TEXT, model_sha TEXT, symbol TEXT, bar_time INTEGER,
                revision INTEGER NOT NULL, decision TEXT NOT NULL, entry REAL,
                result TEXT, tp TEXT, updated_at REAL NOT NULL,
                PRIMARY KEY(account, environment, model_sha, symbol, bar_time))""")

    def page(self, account, view="all", before=None, *, symbol=None):
        filters = {"all": "", "compatible": "AND outcome='compatible'",
                   "volatility": "AND symbol LIKE 'Volatility %'",
                   "boom_crash": "AND (symbol LIKE 'Boom %' OR symbol LIKE 'Crash %')",
                   "journal": "", "open": "AND decision='taken' AND result IS NULL"}
        if view not in filters or (before is not None and not 0 < before < 2**63):
            raise ValueError
        with database(self.path) as db:
            db.row_factory = sqlite3.Row
            # Empezar por las decisiones evita recorrer todas las velas sin registrar.
            source = ("journal CROSS JOIN observations o" if view in ("journal", "open")
                      else "observations o LEFT JOIN journal")
            params = [account, before or 2**63-1]
            condition = filters[view]
            if symbol is not None:
                condition += " AND o.symbol=?"
                params.append(symbol)
            rows = db.execute(f"""SELECT o.rowid AS cursor, o.*, revision, decision,
                entry, result, tp, updated_at FROM {source}
                USING(account, environment, model_sha, symbol, bar_time)
                WHERE account=? AND environment='demo' AND o.rowid < ? {condition}
                ORDER BY o.rowid DESC LIMIT 31""", params).fetchall()
        return {"items": [self._item(r) for r in rows[:30]],
                "next": rows[29]["cursor"] if len(rows) > 30 else None}

    @staticmethod
    def _item(row):
        payload = json.loads(row["payload"])
        s, c, limits = payload["signal"], payload["contract"], payload["limits"]
        experiment = s.get("experiment")
        if not experiment and s.get("risk_dist_atr") == 0:
            experiment = "zero_wick"
        return dict(key=[row[k] for k in ("account", "model_sha", "symbol", "bar_time")],
                    experiment=experiment,
                    symbol=row["symbol"], time=row["observed_at"], outcome=row["outcome"],
                    direction=s["direction"], reference=s["suggested_price"], sl=s["sl"], tp=s["tp"],
                    contract=c["contract_type"].upper(), multiplier=c["multiplier"],
                    stake=c["amount"], currency=c["currency"], sl_amount=c["stop_loss_amount"],
                    tp_amount=c["take_profit_amount"],
                    sl_min=limits.get("sl_min") if limits.get("verified") else None,
                    tp_min=limits.get("tp_min") if limits.get("verified") else None,
                    revision=row["revision"] or 0, decision=row["decision"], entry=row["entry"],
                    result=row["result"], touched=row["tp"], updated_at=row["updated_at"])

    def signal(self, account, key):
        if not self._valid_key(account, key):
            raise ValueError
        with database(self.path) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("""SELECT o.*, revision, decision, entry, result, tp, updated_at
                FROM observations o LEFT JOIN journal USING(account, environment, model_sha, symbol, bar_time)
                WHERE account=? AND environment='demo' AND model_sha=? AND symbol=? AND bar_time=?""",
                key).fetchone()
        if row is None:
            raise LookupError
        return self._item(row)

    @staticmethod
    def _valid_key(account, key):
        return (isinstance(key, list) and len(key) == 4 and key[0] == account
                and all(isinstance(k, str) for k in key[:3])
                and type(key[3]) is int and 0 < key[3] < 2**63)

    def save(self, account, data):
        if not isinstance(data, dict) or set(data) != {
                "key", "revision", "decision", "entry", "result", "touched"}:
            raise ValueError
        key, rev, decision = data["key"], data["revision"], data["decision"]
        entry, result, tp = data["entry"], data["result"], data["touched"]
        if (not self._valid_key(account, key)
                or type(rev) is not int or rev < 0
                or decision not in ("taken", "skipped")
                or result not in (None, "win", "loss", "draw")
                or tp not in (None, "yes", "no", "unknown")
                or (decision == "skipped" and (entry, result, tp) != (None, None, None))
                or (entry is not None and (type(entry) not in (int, float)
                    or not 0 < entry < math.inf))):
            raise ValueError
        with database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT COALESCE(revision,0) FROM observations LEFT JOIN journal
                USING(account, environment, model_sha, symbol, bar_time)
                WHERE account=? AND environment='demo' AND model_sha=? AND symbol=? AND bar_time=?""",
                key).fetchone()
            if not row:
                raise LookupError
            if row[0] != rev:
                return False
            db.execute("""INSERT OR REPLACE INTO journal
                VALUES (?, 'demo', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (*key, rev+1, decision, entry, result, tp, time.time()))
        return True
