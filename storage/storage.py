import sqlite3
import json
import threading
from datetime import datetime, date, timedelta
from pathlib import Path
from typing import Any, Optional


class Storage:
    def __init__(self, db_path: str, schema_file: str):
        self._path = db_path
        self._lock = threading.RLock()
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_db(schema_file)

    def _connect(self):
        conn = sqlite3.connect(self._path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    def _init_db(self, schema_file: str):
        sql = Path(schema_file).read_text(encoding="utf-8")
        with self._lock, self._connect() as conn:
            conn.executescript(sql)
        self._migrate_events_v2()
        self._migrate_backtests_v2()
        self._migrate_backtest_trades_v2()
        self._migrate_feature_store_v2()

    def _migrate_feature_store_v2(self):
        with self._lock, self._connect() as conn:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(feature_store)").fetchall()]
            if cols and "canonical_features_json" not in cols:
                conn.execute("ALTER TABLE feature_store ADD COLUMN canonical_features_json TEXT")
                self._log_internal("INFO", "storage",
                                   "Added canonical_features_json column to feature_store")

    def _migrate_events_v2(self):
        with self._lock, self._connect() as conn:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(events)").fetchall()]
            if "upper_shadow_atr" not in cols:
                self._log_internal("INFO", "storage", "Migrating events table to v3")
                conn.execute("DROP TABLE IF EXISTS events")
                schema = Path(self._path).parent.parent / "storage" / "schema.sql"
                if schema.exists():
                    conn.executescript(schema.read_text(encoding="utf-8"))

    def _migrate_backtests_v2(self):
        with self._lock, self._connect() as conn:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(backtests)").fetchall()]
            new_cols = ["sharpe_ratio", "sortino_ratio", "max_consecutive_losses", "expectancy"]
            for c in new_cols:
                if c not in cols:
                    col_type = "REAL" if c != "max_consecutive_losses" else "INTEGER"
                    conn.execute(f"ALTER TABLE backtests ADD COLUMN {c} {col_type}")
                    self._log_internal("INFO", "storage", f"Added column {c} to backtests")

    def _migrate_backtest_trades_v2(self):
        with self._lock, self._connect() as conn:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(backtest_trades)").fetchall()]
            if "upper_shadow_atr" not in cols:
                try:
                    conn.execute("ALTER TABLE backtest_trades ADD COLUMN upper_shadow_atr REAL")
                    self._log_internal("INFO", "storage", "Added column upper_shadow_atr to backtest_trades")
                except Exception:
                    pass

    def _log_internal(self, level: str, module: str, message: str, detail=None):
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO system_logs (logged_at, level, module, message, detail) VALUES (?,?,?,?,?)",
                (datetime.utcnow().isoformat(), level, module, message,
                 json.dumps(detail) if detail else None)
            )

    def save_signal(self, signal: dict) -> int:
        sql = """INSERT INTO signals
            (created_at, symbol, direction, probability, confidence,
             suggested_price, sl, tp, atr_m1, atr_m5,
             ticks_since_last, status, expires_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"""
        with self._lock, self._connect() as conn:
            cur = conn.execute(sql, (
                signal["created_at"], signal["symbol"],
                signal["direction"],  signal["probability"],
                signal["confidence"], signal.get("suggested_price"),
                signal["sl"],         signal["tp"],
                signal.get("atr_m1"), signal.get("atr_m5"),
                signal.get("ticks_since_last"),
                signal.get("status", "PENDING"),
                signal.get("expires_at"),
            ))
            return cur.lastrowid

    def update_signal_status(self, signal_id: int, status: str):
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE signals SET status=? WHERE id=?",
                (status, signal_id)
            )

    def save_trade(self, trade: dict) -> int:
        sql = """INSERT INTO trades
            (signal_id, opened_at, symbol, direction, volume,
             entry_price, sl, tp, mt5_ticket, mt5_retcode, result)
            VALUES (?,?,?,?,?,?,?,?,?,?,'OPEN')"""
        with self._lock, self._connect() as conn:
            cur = conn.execute(sql, (
                trade["signal_id"], trade["opened_at"],
                trade["symbol"],    trade["direction"],
                trade["volume"],    trade["entry_price"],
                trade["sl"],        trade["tp"],
                trade.get("mt5_ticket"), trade.get("mt5_retcode"),
            ))
            return cur.lastrowid

    def close_trade(self, trade_id: int, exit_price: float,
                    pnl: float, result: str):
        with self._lock, self._connect() as conn:
            conn.execute("""UPDATE trades
                SET closed_at=?, exit_price=?, pnl=?, result=?
                WHERE id=?""",
                (datetime.utcnow().isoformat(), exit_price,
                 pnl, result, trade_id)
            )

    def save_event(self, event: dict):
        sql = """INSERT INTO events
            (detected_at, symbol, event_type, price_before, price_event,
             body_atr_ratio, range_atr_ratio,
             upper_shadow_atr, lower_shadow_atr, body_ratio,
             remaining_room_atr, comp_atr_ratio, comp_avg_range,
             confirmed)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)"""
        upper = event.get("upper_shadow_atr")
        lower = event.get("lower_shadow_atr")
        body_ratio = event.get("body_ratio")
        remaining = event.get("remaining_room_atr")
        comp = event.get("comp_atr_ratio", 0)
        comp_range = event.get("comp_avg_range", 0)
        with self._lock, self._connect() as conn:
            conn.execute(sql, (
                event["detected_at"], event["symbol"],
                event["event_type"],  event.get("price_before"),
                event.get("price_event"), event.get("body_atr_ratio"),
                event.get("range_atr_ratio"),
                upper, lower,
                body_ratio, remaining,
                comp, comp_range,
                int(event.get("confirmed", False)),
            ))

    def get_last_event(self, symbol: str) -> Optional[sqlite3.Row]:
        with self._lock, self._connect() as conn:
            return conn.execute(
                "SELECT * FROM events WHERE symbol=? ORDER BY detected_at DESC LIMIT 1",
                (symbol,)
            ).fetchone()

    def log(self, level: str, module: str, message: str, detail=None):
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO system_logs (logged_at, level, module, message, detail) VALUES (?,?,?,?,?)",
                (datetime.utcnow().isoformat(), level, module, message,
                 json.dumps(detail) if detail else None)
            )

    def get_daily_stats(self, target_date: str = None) -> list:
        d = target_date or date.today().isoformat()
        with self._lock, self._connect() as conn:
            return conn.execute(
                "SELECT * FROM daily_stats WHERE date=?", (d,)
            ).fetchall()

    def save_rates_batch(self, rates: list) -> int:
        sql = """INSERT OR IGNORE INTO rates
            (symbol, time, open, high, low, close, tick_volume, spread, real_volume, timeframe)
            VALUES (?,?,?,?,?,?,?,?,?,?)"""
        with self._lock, self._connect() as conn:
            conn.executemany(sql, rates)
            return conn.total_changes

    def get_rates_range(self, symbol: str, date_from: datetime, date_to: datetime,
                        timeframe: str = "M1") -> Optional[list]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM rates
                   WHERE symbol=? AND timeframe=? AND time BETWEEN ? AND ?
                   ORDER BY time ASC""",
                (symbol, timeframe, int(date_from.timestamp()), int(date_to.timestamp()))
            ).fetchall()
            return rows if rows else None

    def get_earliest_rate_time(self, symbol: str, timeframe: str = "M1") -> Optional[int]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT MIN(time) as t FROM rates WHERE symbol=? AND timeframe=?",
                (symbol, timeframe)
            ).fetchone()
            return row["t"] if row and row["t"] else None

    def has_rates_for_range(self, symbol: str, date_from: datetime, date_to: datetime,
                            timeframe: str = "M1") -> bool:
        rows = self.get_rates_range(symbol, date_from, date_to, timeframe)
        if not rows:
            return False
        expected_minutes = int((date_to - date_from).total_seconds() / 60)
        coverage = len(rows) / max(expected_minutes, 1)
        return coverage > 0.5

    def cleanup(self, retention_days: int = 30) -> dict:
        cutoff = (datetime.utcnow() - timedelta(days=retention_days)).isoformat()
        counts = {}
        with self._lock, self._connect() as conn:
            for table in ("system_logs", "events"):
                cur = conn.execute(f"DELETE FROM {table} WHERE logged_at < ?" if table == "system_logs"
                                   else f"DELETE FROM {table} WHERE detected_at < ?", (cutoff,))
                counts[table] = cur.rowcount
            cur = conn.execute(
                "DELETE FROM signals WHERE created_at < ? AND status IN ('EXPIRED', 'REJECTED')",
                (cutoff,)
            )
            counts["signals"] = cur.rowcount
            cur = conn.execute(
                "DELETE FROM backtests WHERE run_at < ?",
                (cutoff,)
            )
            counts["backtests"] = cur.rowcount
        return counts
