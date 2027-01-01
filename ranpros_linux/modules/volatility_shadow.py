"""Registro aislado de decisiones de investigación. Sin acceso al ejecutor ni a FCM."""
import json
import sqlite3
from pathlib import Path

from modules.compatibility_audit import database
from modules.direction_audit import first_touch
from modules.volatility_model import HORIZON, RR


def performance(path, since):
    """Conteos por acción; la abstención conserva ambos resultados hipotéticos."""
    with database(Path(path).resolve().as_uri()+"?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("""SELECT account, sha, symbol, action, COUNT(*) AS decisions,
            SUM(risk IS NULL) AS invalid,
            SUM(risk IS NOT NULL AND buy IS NULL) AS pending,
            SUM(CASE WHEN buy='gap' THEN 1 ELSE 0 END) AS gaps,
            SUM(CASE WHEN buy='tp' THEN 1 ELSE 0 END) AS buy_tp,
            SUM(CASE WHEN sell='tp' THEN 1 ELSE 0 END) AS sell_tp,
            SUM(CASE WHEN buy='ambiguous' THEN 1 ELSE 0 END) AS buy_ambiguous,
            SUM(CASE WHEN sell='ambiguous' THEN 1 ELSE 0 END) AS sell_ambiguous,
            SUM(CASE WHEN buy IS NOT NULL AND buy NOT IN ('tp','gap') AND sell!='tp'
                     THEN 1 ELSE 0 END) AS neither_tp
            FROM volatility_shadow WHERE bar_time>=?
            GROUP BY account, sha, symbol, action ORDER BY account, sha, symbol, action""",
            (since,)).fetchall()
        return [dict(r) for r in rows]


class VolatilityShadow:
    def __init__(self, path, model):
        self.path = path
        self.model = model
        with database(path) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS volatility_shadow (
                account TEXT NOT NULL, sha TEXT NOT NULL, symbol TEXT NOT NULL,
                bar_time INTEGER NOT NULL, action TEXT NOT NULL, scores TEXT,
                reason TEXT NOT NULL, risk REAL, buy TEXT, sell TEXT,
                PRIMARY KEY(account, sha, symbol, bar_time))""")
            db.execute("""CREATE INDEX IF NOT EXISTS shadow_feed ON volatility_shadow(account, sha)""")
            db.execute("""CREATE INDEX IF NOT EXISTS shadow_by_symbol
                ON volatility_shadow(account, sha, symbol)""")
            db.execute("""CREATE INDEX IF NOT EXISTS shadow_pending
                ON volatility_shadow(account, sha, symbol, bar_time)
                WHERE buy IS NULL AND risk IS NOT NULL""")

    def observe(self, account, symbol, candles, now):
        record = self.model.evaluate(symbol, candles, now)
        last = int(candles[-1]["time"])
        key = account, self.model.sha, symbol
        with database(self.path) as db:
            db.execute("""INSERT OR IGNORE INTO volatility_shadow
                VALUES (?,?,?,?,?,?,?,?,NULL,NULL)""", (*key, last, record["action"],
                json.dumps(record["scores"], allow_nan=False), record["reason"], record["risk"]))
            pending = db.execute("""SELECT rowid, bar_time, risk FROM volatility_shadow
                WHERE account=? AND sha=? AND symbol=? AND buy IS NULL AND risk IS NOT NULL
                AND bar_time<=?""", (*key, last-HORIZON*60)).fetchall()
            if pending:
                bars = {int(c["time"]): c for c in candles}
                for rowid, t, risk in pending:
                    try:
                        path = [bars[t+60*n] for n in range(1, HORIZON+1)]
                    except KeyError:
                        buy = sell = "gap"
                    else:
                        buy, sell = (first_touch(path, side, risk, RR) for side in (1, -1))
                    db.execute("UPDATE volatility_shadow SET buy=?, sell=? WHERE rowid=?",
                               (buy, sell, rowid))
        return record

    def page(self, account, before=None, *, symbol=None):
        if before is not None and not 0 < before < 2**63:
            raise ValueError
        with database(self.path) as db:
            db.row_factory = sqlite3.Row
            params = [account, self.model.sha, before or 2**63-1]
            condition = ""
            if symbol is not None:
                condition = "AND symbol=?"
                params.append(symbol)
            rows = db.execute(f"""SELECT rowid, symbol, bar_time, action, scores, reason, buy, sell
                FROM volatility_shadow WHERE account=? AND sha=? AND rowid<? {condition}
                ORDER BY rowid DESC LIMIT 31""", params).fetchall()
        items = [dict(symbol=r["symbol"], time=r["bar_time"]+60, action=r["action"],
                      scores=json.loads(r["scores"]), reason=r["reason"],
                      buy=r["buy"], sell=r["sell"]) for r in rows[:30]]
        return dict(items=items, next=rows[29]["rowid"] if len(rows) > 30 else None,
                    version=self.model.version, sha=self.model.sha)
