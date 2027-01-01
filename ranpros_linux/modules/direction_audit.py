"""Comparación teórica BUY/SELL sobre barras M1 cerradas; independiente del diario."""
from collections import Counter
from pathlib import Path

from modules.compatibility_audit import database


def first_touch(path, direction, risk, rr):
    """Apertura siguiente; OHLC no dice qué barrera se tocó antes dentro de M1."""
    price = path[0]["open"]
    for bar in path:
        gap = direction * (bar["open"] - price)
        if gap <= -risk:
            return "sl"
        if gap >= rr * risk:
            return "tp"
        moves = [direction * (bar[k] - price) for k in ("high", "low")]
        sl, tp = min(moves) <= -risk, max(moves) >= rr * risk
        if sl and tp:
            return "ambiguous"
        if sl or tp:
            return "sl" if sl else "tp"
    return "timeout"


class DirectionAudit:
    def __init__(self, path):
        self.path = path
        with database(path) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS direction_trials (
                account TEXT NOT NULL, model_sha TEXT NOT NULL, symbol TEXT NOT NULL,
                bar_time INTEGER NOT NULL, side TEXT NOT NULL, score REAL NOT NULL,
                selected INTEGER NOT NULL, zero_wick INTEGER NOT NULL,
                floor REAL NOT NULL, risk REAL NOT NULL, rr REAL NOT NULL, horizon INTEGER NOT NULL,
                buy TEXT, sell TEXT,
                PRIMARY KEY(account, model_sha, symbol, bar_time))""")
            db.execute("""CREATE INDEX IF NOT EXISTS direction_pending
                ON direction_trials(account, symbol, bar_time) WHERE buy IS NULL""")

    def record(self, account, symbol, candles, diagnostics, model, floor):
        """Fija el candidato sin consultar el futuro y completa solo horizontes maduros."""
        last = int(candles[-1]["time"])
        with database(self.path) as db:
            pending = db.execute("""SELECT rowid, bar_time, risk, rr, horizon
                FROM direction_trials WHERE account=? AND symbol=? AND buy IS NULL
                AND bar_time + 60*horizon <= ?""", (account, symbol, last)).fetchall()
            if pending:
                bars = {int(c["time"]): c for c in candles}
                for rowid, t, risk, rr, horizon in pending:
                    try:
                        path = [bars[t + 60*j] for j in range(1, horizon+1)]
                    except KeyError:
                        buy = sell = "gap"
                    else:
                        buy = first_touch(path, 1, risk, rr)
                        sell = first_touch(path, -1, risk, rr)
                    db.execute("UPDATE direction_trials SET buy=?, sell=? WHERE rowid=?",
                               (buy, sell, rowid))
            if diagnostics.get("reason") not in ("signal", "below_threshold"):
                return
            wick = diagnostics["risk_dist_atr"]
            risk = max(wick, floor) * diagnostics["atr"]
            if risk <= 0:
                return
            db.execute("""INSERT OR IGNORE INTO direction_trials
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,NULL,NULL)""", (
                account, model.artifact_sha256, symbol, last, diagnostics["direction"],
                diagnostics["probability"], int(diagnostics["signal"] is not None),
                int(wick == 0), floor, risk, model.rr, model.horizon_bars))


def direction_report(path, since):
    groups = {}
    with database(Path(path).resolve().as_uri() + "?mode=ro", uri=True) as db:
        for row in db.execute("""SELECT account, model_sha, symbol, floor, side, selected,
                zero_wick, buy, sell, COUNT(*) FROM direction_trials WHERE bar_time>=?
                GROUP BY account, model_sha, symbol, floor, side, selected, zero_wick, buy, sell
                ORDER BY account, model_sha, symbol, floor, side, selected""", (since,)):
            account, sha, symbol, floor, side, selected, zero, buy, sell, count = row
            item = groups.setdefault(row[:6], dict(account=account, model_sha=sha, symbol=symbol,
                floor=floor, candle=side, selected=bool(selected), bars=0, zero_wick=0,
                BUY=Counter(), SELL=Counter()))
            item["bars"] += count
            item["zero_wick"] += count * zero
            item["BUY"][buy or "pending"] += count
            item["SELL"][sell or "pending"] += count
    return list(groups.values())
