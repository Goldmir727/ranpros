import json
from datetime import datetime, timedelta, date
from typing import Any, Optional
import numpy as np
from modules.logger import Logger

FEATURE_COLS = [
    "body_atr_ratio", "body_ratio", "range_atr_ratio", "remaining_room_atr",
    "upper_shadow_atr", "lower_shadow_atr", "close_position",
    "atr_m1", "atr_m5", "volatility_norm", "trend_strength",
    "trend_aligned", "event_frequency", "time_since_last_sec",
    "tick_acceleration", "hour", "dow",
    "pre_avg_body_atr", "pre_avg_range_atr", "pre_green_pct",
    "pre_consec_green", "pre_close_slope", "bars_since_spike",
    "body_atr_score", "room_score", "prob_score",
]


class Analytics:
    def __init__(self, storage: Any, calibrator: Any = None,
                 ml_trainer: Any = None):
        self.storage = storage
        self.calibrator = calibrator
        self.ml_trainer = ml_trainer
        self.log = Logger.get_logger("analytics")

    def daily_report(self, days: int = 7) -> dict:
        since = (datetime.utcnow() - timedelta(days=days)).isoformat()
        report = {"period_days": days, "generated_at": datetime.utcnow().isoformat()}

        with self.storage._lock, self.storage._connect() as conn:
            trades = conn.execute(
                "SELECT symbol, direction, result, pnl, entry_price, sl, tp, "
                "opened_at, closed_at FROM trades "
                "WHERE closed_at>=? AND result IN ('WIN','LOSS')",
                (since,)
            ).fetchall()
        trades = [dict(r) for r in trades]

        if not trades:
            report["status"] = "no_data"
            return report

        total = len(trades)
        wins = [t for t in trades if t["result"] == "WIN"]
        losses = [t for t in trades if t["result"] == "LOSS"]
        winrate = len(wins) / total * 100 if total > 0 else 0
        gross_profit = sum(t["pnl"] for t in wins)
        gross_loss = abs(sum(t["pnl"] for t in losses))
        profit_factor = (gross_profit / gross_loss
                         if gross_loss > 0 else float('inf') if gross_profit > 0 else 0)
        net_pnl = gross_profit - gross_loss
        avg_win = np.mean([t["pnl"] for t in wins]) if wins else 0
        avg_loss = np.mean([t["pnl"] for t in losses]) if losses else 0
        expectancy = (winrate / 100 * avg_win) - ((1 - winrate / 100) * abs(avg_loss))

        report["summary"] = {
            "total_trades": total,
            "wins": len(wins),
            "losses": len(losses),
            "winrate_pct": round(winrate, 1),
            "profit_factor": round(profit_factor, 2),
            "net_pnl": round(net_pnl, 2),
            "avg_win": round(avg_win, 2),
            "avg_loss": round(avg_loss, 2),
            "expectancy": round(expectancy, 2),
        }

        symbols = set(t["symbol"] for t in trades)
        report["by_symbol"] = {}
        for sym in sorted(symbols):
            st = [t for t in trades if t["symbol"] == sym]
            sw = [t for t in st if t["result"] == "WIN"]
            sl = [t for t in st if t["result"] == "LOSS"]
            report["by_symbol"][sym] = {
                "trades": len(st), "wins": len(sw), "losses": len(sl),
                "winrate": round(len(sw) / len(st) * 100, 1) if st else 0,
                "net_pnl": round(sum(t["pnl"] for t in st) - abs(sum(t["pnl"] for t in sl)), 2),
            }

        hours_list = [datetime.fromisoformat(t["opened_at"]).hour for t in trades]
        days_list = [datetime.fromisoformat(t["opened_at"]).weekday() for t in trades]
        report["by_hour"] = {}
        for h in range(24):
            ht = [t for t in trades if datetime.fromisoformat(t["opened_at"]).hour == h]
            if ht:
                hw = len([t for t in ht if t["result"] == "WIN"])
                report["by_hour"][h] = {
                    "trades": len(ht), "wins": hw,
                    "winrate": round(hw / len(ht) * 100, 1),
                }
        day_names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        report["by_dow"] = {}
        for d in range(7):
            dt = [t for t in trades if datetime.fromisoformat(t["opened_at"]).weekday() == d]
            if dt:
                dw = len([t for t in dt if t["result"] == "WIN"])
                report["by_dow"][day_names[d]] = {
                    "trades": len(dt), "wins": dw,
                    "winrate": round(dw / len(dt) * 100, 1),
                }

        feature_report = self._compare_feature_distributions(since)
        if feature_report:
            report["feature_comparison"] = feature_report

        drift = self.feature_drift_detection()
        if drift:
            report["feature_drift"] = drift

        recommendation = self._generate_recommendation(report)
        if recommendation:
            report["recommendation"] = recommendation

        return report

    def _compare_feature_distributions(self, since: str) -> Optional[dict]:
        with self.storage._lock, self.storage._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM feature_store "
                "WHERE detected_at>=? AND result IN ('WIN','LOSS')",
                (since,)
            ).fetchall()
        if len(rows) < 20:
            return None
        wins_feat = {c: [] for c in FEATURE_COLS}
        losses_feat = {c: [] for c in FEATURE_COLS}
        for r in rows:
            target = wins_feat if r["result"] == "WIN" else losses_feat
            for c in FEATURE_COLS:
                val = r[c]
                if val is not None:
                    target[c].append(float(val))
        result = {}
        for c in FEATURE_COLS:
            w = wins_feat[c]
            l = losses_feat[c]
            if len(w) < 5 or len(l) < 5:
                continue
            w_mean = float(np.mean(w))
            l_mean = float(np.mean(l))
            w_std = float(np.std(w))
            l_std = float(np.std(l))
            diff_pct = ((w_mean - l_mean) / max(abs(l_mean), 1e-10)) * 100
            result[c] = {
                "win_mean": round(w_mean, 3),
                "win_std": round(w_std, 3),
                "loss_mean": round(l_mean, 3),
                "loss_std": round(l_std, 3),
                "diff_pct": round(diff_pct, 1),
                "discriminant": "higher_is_better" if w_mean > l_mean else "lower_is_better",
            }
        return result

    def feature_drift_detection(self, window_days: int = 7,
                                drift_std_threshold: float = 1.0) -> Optional[dict]:
        now = datetime.utcnow()
        recent_start = (now - timedelta(days=window_days)).isoformat()
        old_start = (now - timedelta(days=window_days * 2)).isoformat()
        old_end = (now - timedelta(days=window_days)).isoformat()

        with self.storage._lock, self.storage._connect() as conn:
            recent_rows = conn.execute(
                "SELECT * FROM feature_store WHERE detected_at>=? "
                "AND result IN ('WIN','LOSS')",
                (recent_start,)
            ).fetchall()
            old_rows = conn.execute(
                "SELECT * FROM feature_store WHERE detected_at>=? AND detected_at<? "
                "AND result IN ('WIN','LOSS')",
                (old_start, old_end)
            ).fetchall()

        if len(recent_rows) < 10 or len(old_rows) < 10:
            return None

        def _means(rows, cols):
            vals = {c: [] for c in cols}
            for r in rows:
                for c in cols:
                    v = r[c]
                    if v is not None:
                        vals[c].append(float(v))
            return {c: float(np.mean(v)) if v else 0 for c, v in vals.items()}

        recent_means = _means(recent_rows, FEATURE_COLS)
        old_means = _means(old_rows, FEATURE_COLS)

        drift_result = {"window_days": window_days, "drifted_features": {}}
        sustained_drift_count = 0
        for c in FEATURE_COLS:
            recent_val = recent_means.get(c, 0)
            old_val = old_means.get(c, 0)
            if abs(old_val) < 1e-10:
                continue

            recent_vals = []
            for r in recent_rows:
                v = r[c]
                if v is not None:
                    recent_vals.append(float(v))
            if len(recent_vals) < 5:
                continue
            std = float(np.std(recent_vals)) if len(recent_vals) > 1 else 0
            if std <= 0:
                continue
            z_score = (recent_val - old_val) / std
            if abs(z_score) > drift_std_threshold:
                drift_result["drifted_features"][c] = {
                    "old_mean": round(old_val, 3),
                    "recent_mean": round(recent_val, 3),
                    "z_score": round(z_score, 2),
                    "drift_direction": "up" if z_score > 0 else "down",
                }
                sustained_drift_count += 1

        drift_result["total_drifted"] = sustained_drift_count
        if sustained_drift_count >= 5:
            drift_result["alert"] = (
                f"{sustained_drift_count} features show drift. "
                f"Consider retraining the ML model."
            )
        return drift_result

    def _generate_recommendation(self, report: dict) -> Optional[str]:
        recs = []
        fc = report.get("feature_comparison", {})
        if fc:
            best_discriminants = sorted(
                [(k, v["diff_pct"]) for k, v in fc.items()
                 if abs(v.get("diff_pct", 0)) > 10],
                key=lambda x: -abs(x[1])
            )[:3]
            for feat, diff in best_discriminants:
                info = fc[feat]
                better = "higher" if info["discriminant"] == "higher_is_better" else "lower"
                recs.append(
                    f"'{feat}': wins avg {info['win_mean']:.2f} vs losses {info['loss_mean']:.2f} "
                    f"({info['diff_pct']:+.0f}%). {better} is better."
                )

        drift = report.get("feature_drift", {})
        if drift and drift.get("total_drifted", 0) >= 5:
            recs.append(
                f"Feature drift detected: {drift['total_drifted']} features changed. "
                f"Model retraining recommended."
            )

        summary = report.get("summary", {})
        if summary.get("total_trades", 0) >= 50:
            pf = summary.get("profit_factor", 0)
            wr = summary.get("winrate_pct", 0)
            if pf < 1.0:
                recs.append(f"Profit factor {pf:.2f} < 1.0. Review detection thresholds.")
            if summary.get("max_consecutive_losses", 0) >= 5:
                recs.append(f"Max consecutive losses: {summary['max_consecutive_losses']}. "
                            f"Consider reducing risk per trade.")
            by_hour = report.get("by_hour", {})
            if by_hour:
                best_hour = max(by_hour.items(), key=lambda x: x[1].get("winrate", 0))
                worst_hour = min(by_hour.items(), key=lambda x: x[1].get("winrate", 0))
                if best_hour[1]["trades"] >= 5 and worst_hour[1]["trades"] >= 5:
                    recs.append(
                        f"Best hour: UTC {best_hour[0]} ({best_hour[1]['winrate']:.0f}% wr). "
                        f"Worst hour: UTC {worst_hour[0]} ({worst_hour[1]['winrate']:.0f}% wr)."
                    )

        return "\n".join(recs) if recs else None

    def check_retrain_needed(self, symbol: Optional[str] = None,
                             force: bool = False) -> dict:
        with self.storage._lock, self.storage._connect() as conn:
            if symbol:
                row = conn.execute(
                    "SELECT COUNT(*) as cnt FROM feature_store "
                    "WHERE result IN ('WIN','LOSS') AND symbol=?",
                    (symbol,)
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) as cnt FROM feature_store "
                    "WHERE result IN ('WIN','LOSS')"
                ).fetchone()
        total = row["cnt"] if row else 0

        if total < 100 and not force:
            return {"needed": False, "reason": f"insufficient_data ({total} < 100)", "n": total}

        drift = self.feature_drift_detection()
        sustained_drift = drift and drift.get("total_drifted", 0) >= 5
        if not sustained_drift and total < 200 and not force:
            return {"needed": False, "reason": f"no_drift ({total} trades)", "n": total}

        return {"needed": True, "reason": "drift_detected" if sustained_drift else "scheduled",
                "n": total, "drift": drift}
