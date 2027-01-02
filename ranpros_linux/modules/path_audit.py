"""Medición demo aislada. Solo precios cerrados, sin propuestas, órdenes o avisos."""
from __future__ import annotations

import json
import sqlite3

import numpy as np

from modules.compatibility_audit import database
from modules.deriv_signal_mapper import SYMBOL_MAP_DERIV
from modules.path_model import DELAY, LAST, paths, spike_labels

OFFSET = (DELAY+1)*60


class PathAudit:
    def __init__(self, path, model):
        self.path, self.model = path, model
        with database(path) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS path_forecasts(
                account TEXT NOT NULL, sha TEXT NOT NULL, symbol TEXT NOT NULL,
                bar_time INTEGER NOT NULL, forecast TEXT NOT NULL, risk REAL NOT NULL,
                check_ticks INTEGER NOT NULL, actual TEXT, spike_actual TEXT,
                PRIMARY KEY(account, sha, symbol, bar_time))""")
            db.execute("CREATE INDEX IF NOT EXISTS path_feed ON path_forecasts(account, sha)")
            db.execute("CREATE INDEX IF NOT EXISTS path_symbol ON path_forecasts(account, sha, symbol)")
            db.execute("""CREATE INDEX IF NOT EXISTS path_due ON path_forecasts(account, sha, symbol, bar_time)
                WHERE actual IS NULL""")
            db.execute("""CREATE INDEX IF NOT EXISTS spike_due ON path_forecasts(account, sha, bar_time)
                WHERE check_ticks=1 AND spike_actual IS NULL""")

    def observe(self, account, symbol, candles, now):
        last = int(candles[-1]["time"])
        if last+60 > now:
            return None
        record = self.model.evaluate(symbol, candles, now)
        key = (account, self.model.sha, symbol)
        with database(self.path) as db:
            if record:
                db.execute("""INSERT OR IGNORE INTO path_forecasts
                    VALUES (?,?,?,?,?,?,?,NULL,NULL)""", (*key, last,
                    json.dumps(record, allow_nan=False, separators=(",", ":")),
                    record["risk"], int("spike" in record)))
            due = db.execute("""SELECT rowid, bar_time, risk FROM path_forecasts
                WHERE account=? AND sha=? AND symbol=? AND actual IS NULL AND bar_time<=?""",
                (*key, last-LAST*60)).fetchall()
            if due:
                rows = np.array([[c[k] for k in ("time", "open", "high", "low", "close")]
                                 for c in candles], dtype=float)
                t = rows[:, 0]
                indices = np.searchsorted(t, [r[1] for r in due])
                ok = (np.isfinite(rows).all(axis=1) & (rows[:, 3] > 0)
                      & (rows[:, 2] >= rows[:, 1:].max(axis=1))
                      & (rows[:, 3] <= rows[:, 1:].min(axis=1)))
                valid = np.array([i+LAST < len(t) and t[i] == r[1] and
                    np.all(np.diff(t[i:i+LAST+1]) == 60) and
                    ok[i:i+LAST+1].all() for i, r in zip(indices, due)])
                results = ["gap"]*len(due)
                if valid.any():
                    risks = np.array([r[2] for r in due])[valid]
                    hits = paths(rows, indices[valid], risks)
                    for i, outcome in zip(np.flatnonzero(valid), hits):
                        results[i] = outcome.tolist()
                db.executemany("UPDATE path_forecasts SET actual=? WHERE rowid=?",
                               [(json.dumps(result), r[0]) for result, r in zip(results, due)])
        return record

    async def verify_ticks(self, connector, now):
        """Verifica como máximo un índice por escaneo, siempre tras vencer los 5 minutos."""
        if not connector.account_id or connector.environment != "demo" or not connector.is_connected:
            return
        key = connector.account_id, self.model.sha
        cutoff = int(now)-OFFSET-300
        with database(self.path) as db:
            pending = db.execute("""SELECT rowid, bar_time, symbol FROM path_forecasts
                WHERE account=? AND sha=? AND check_ticks=1 AND spike_actual IS NULL
                AND bar_time<=? ORDER BY bar_time, rowid LIMIT 120""", (*key, cutoff)).fetchall()
        if not pending:
            return
        _, first, symbol = pending[0]
        batch = [r for r in pending if r[2] == symbol and r[1]-first <= 27*60]
        starts = [r[1]+OFFSET for r in batch]
        code = SYMBOL_MAP_DERIV[symbol]
        ticks = await connector.tick_history(code, starts[0]-1, starts[-1]+299)
        if not ticks:
            return
        results = spike_labels(ticks, starts, code)
        with database(self.path) as db:
            db.executemany("""UPDATE path_forecasts SET spike_actual=?
                WHERE rowid=? AND account=? AND sha=? AND spike_actual IS NULL""",
                [(json.dumps(pair.tolist()), row[0], *key) for row, pair in zip(batch, results)])

    def page(self, account, before=None, *, symbol=None):
        if before is not None and not 0 < before < 2**63:
            raise ValueError
        params = [account, self.model.sha, before or 2**63-1]
        condition = ""
        if symbol:
            condition = "AND symbol=?"
            params.append(symbol)
        with database(self.path) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(f"""SELECT rowid, symbol, bar_time, forecast, actual, spike_actual
                FROM path_forecasts WHERE account=? AND sha=? AND rowid<? {condition}
                ORDER BY rowid DESC LIMIT 31""", params).fetchall()
        items = [dict(symbol=r["symbol"], time=r["bar_time"]+60, **json.loads(r["forecast"]),
                      actual=json.loads(r["actual"]) if r["actual"] else None,
                      spike_actual=json.loads(r["spike_actual"]) if r["spike_actual"] else None)
                 for r in rows[:30]]
        return dict(items=items, next=rows[29]["rowid"] if len(rows)>30 else None,
                    version=self.model.version, sha=self.model.sha)
