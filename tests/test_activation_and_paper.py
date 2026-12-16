"""Pruebas de activacion controlada, confianza y paper trading."""

import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from activate_causal_model import validate_artifact
from modules.ml_signal_integration import confidence_for_win_probability
from supervised_paper_trading import PaperSession, new_state


class ActivationArtifactTests(unittest.TestCase):
    def test_artifact_matches_validated_threshold(self):
        art = validate_artifact()
        self.assertEqual(len(art["weights"]), 30)
        self.assertAlmostEqual(art["threshold"], 0.29)
        self.assertEqual(len(art["sha256"]), 64)
        self.assertAlmostEqual(art["config_threshold"], 0.29)


class ConfidenceTests(unittest.TestCase):
    def test_confidence_uses_win_probability_only(self):
        self.assertEqual(confidence_for_win_probability(0.29), "LOW")
        self.assertEqual(confidence_for_win_probability(0.39), "LOW")
        self.assertEqual(confidence_for_win_probability(0.40), "MEDIUM")
        self.assertEqual(confidence_for_win_probability(0.69), "MEDIUM")
        self.assertEqual(confidence_for_win_probability(0.70), "HIGH")


class FakeStorage:
    def __init__(self):
        self.statuses = {}

    def update_signal_status(self, signal_id, status):
        self.statuses[signal_id] = status


class FakeDC:
    def __init__(self, candles):
        self.candles = candles

    def get_candles(self, symbol, timeframe="M1"):
        return list(self.candles)


class FakeConfig:
    def get(self, path, default=None):
        values = {
            "risk.tp_rr_ratio": 1.5,
            "risk.time_based_exit.max_bars": 60,
        }
        return values.get(path, default)


class PaperTradeCycleTests(unittest.TestCase):
    def make_session(self, candles):
        with tempfile.TemporaryDirectory() as td:
            s = PaperSession.__new__(PaperSession)
            s.cfg = FakeConfig()
            s.state_path = Path(td) / "state.json"
            s.require_confirm = False
            s.poll = 0.2
            s.symbols = ["Test Index"]
            s.storage = FakeStorage()
            s.state = new_state(10000.0)
            s.risk_pct = 0.5
            s.max_dd_pct = 15.0
            s.daily_loss_pct = 5.0
            s.max_open = 1
            s._warned_no_data = set()
            s.point_by_symbol = {"Test Index": 0.001}
            s.dc = FakeDC(candles)
            s.log = lambda msg: None
            return s

    def test_signal_opens_and_tp_closes_paper_trade(self):
        now_bar = int(time.time() // 60) * 60
        signal_bar = now_bar - 120
        entry_bar = now_bar - 60
        candles = [
            SimpleNamespace(time=signal_bar, open=100.0, high=101.0, low=99.0,
                            close=100.5, spread=0.0),
            SimpleNamespace(time=entry_bar, open=100.0, high=102.0, low=99.5,
                            close=101.8, spread=0.0),
        ]
        s = self.make_session(candles)
        signal = {
            "id": 7, "symbol": "Test Index", "direction": "BUY",
            "probability": 35.0, "confidence": "LOW",
            "suggested_price": 100.2, "sl": 99.2, "tp": 101.7,
            "model_version": "test", "signal_bar_time": signal_bar,
            "risk_dist_atr": 1.0, "atr": 1.0,
        }
        s.handle_signal(signal)
        self.assertEqual(len(s.state["open_trades"]), 1)
        self.assertEqual(s.storage.statuses[7], "ACCEPTED")
        s.update_open_trades()
        self.assertEqual(len(s.state["open_trades"]), 0)
        self.assertEqual(len(s.state["closed_trades"]), 1)
        closed = s.state["closed_trades"][0]
        self.assertEqual(closed["exit_reason"], "TP")
        self.assertAlmostEqual(closed["r_multiple"], 1.5, places=6)
        # riesgo 0.5% de 10000 = 50; TP 1.5R = +75
        self.assertAlmostEqual(s.state["balance"], 10075.0, places=2)


class FeatureLoggerCanonicalTests(unittest.TestCase):
    def test_canonical_features_are_logged_without_tick_placeholders(self):
        import json
        from modules.feature_logger import FeatureLogger
        from storage.storage import Storage

        schema = Path(__file__).resolve().parent.parent / "storage" / "schema.sql"
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            storage = Storage(str(Path(td) / "test.db"), str(schema))
            signal = {
                "created_at": "2026-12-16T00:00:00+00:00",
                "symbol": "Boom 500 Index", "direction": "BUY",
                "probability": 31.0, "confidence": "LOW",
                "suggested_price": 100.0, "sl": 99.0, "tp": 101.5,
                "atr_m1": 1.0, "atr_m5": 1.2, "status": "PENDING",
                "expires_at": "2026-12-16T00:01:00+00:00",
            }
            signal["id"] = storage.save_signal(signal)
            canonical = {name: 0.5 for name in
                         __import__("modules.canonical_features", fromlist=["FEATURE_NAMES"]).FEATURE_NAMES}
            canonical.update({
                "body_atr_ratio": 0.9, "body_ratio": 0.5,
                "range_atr_ratio": 1.1, "remaining_room_atr": 0.8,
                "upper_shadow_atr": 0.1, "lower_shadow_atr": 0.05,
                "close_position": 0.9, "atr_m1": 1.0, "atr_m5": 1.2,
                "trend_strength": 0.7, "trend_aligned": 1.0,
                "hour": 15, "dow": 2, "pre_avg_body_atr": 0.3,
                "pre_avg_range_atr": 0.6, "pre_green_pct": 60.0,
                "pre_consec_green": 2.0, "pre_close_slope": 0.1,
                "bars_since_spike": 5.0,
            })
            signal["canonical_features"] = canonical
            event = {"body_atr_ratio": 0.9, "body_ratio": 0.5,
                     "range_atr_ratio": 1.1, "remaining_room_atr": 0.8,
                     "upper_shadow_atr": 0.1, "lower_shadow_atr": 0.05,
                     "close_position": 0.9, "atr": 1.0, "direction": "BUY"}
            trend = {"trend": "BULLISH", "strength": 0.7}

            class FakeDC:
                def get_tick_stats(self, symbol, window=30):
                    return {"volatility": 0.0, "acceleration": 0.0}
                def get_candles(self, symbol, timeframe="M1"):
                    return []

            FeatureLogger(storage).log_signal(
                "Boom 500 Index", "BUY", event,
                {"probability": 31.0, "confidence": "LOW"},
                trend, signal, FakeDC())
            with storage._lock, storage._connect() as conn:
                row = conn.execute(
                    "SELECT * FROM feature_store WHERE signal_id=?",
                    (signal["id"],)).fetchone()
            self.assertIsNotNone(row)
            self.assertIsNone(row["volatility_norm"])
            self.assertIsNone(row["tick_acceleration"])
            self.assertEqual(json.loads(row["canonical_features_json"])["body_atr_ratio"], 0.9)


if __name__ == "__main__":
    unittest.main()
