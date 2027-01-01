"""Tests del modelo causal, motor de señales y executor (sin red)."""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from modules.causal_model import (  # noqa: E402
    CausalModel,
    ModelIntegrityError,
    VALIDATED_THRESHOLD,
)
from modules.causal_signal_engine import (  # noqa: E402
    candles_from_deriv,
    evaluate_symbol,
)
from modules.deriv_signal_mapper import DerivContract, SignalMapper  # noqa: E402


def _synth_candles(n: int = 320, start: int = 1797504000) -> list[dict]:
    start = (start // 900) * 900
    rows = []
    for i in range(n):
        o = 100.0 + i * 0.05
        c = o + 0.8  # vela alcista
        rows.append({
            "time": start + i * 60,
            "open": o,
            "high": c + 0.2,
            "low": o - 0.2,
            "close": c,
        })
    return rows


def _synth_candles_sin_mecha(n: int = 320, start: int = 1797504000) -> list[dict]:
    start = (start // 900) * 900
    rows = []
    for i in range(n):
        o = 100.0 + i * 0.05
        c = o + 0.8  # alcista monotona: open=low, close=high (como Deriv)
        rows.append({
            "time": start + i * 60,
            "open": o,
            "high": c,
            "low": o,
            "close": c,
        })
    return rows


class _StubModel:
    threshold = VALIDATED_THRESHOLD
    rr = 1.5
    horizon_bars = 60
    version = "stub"
    artifact_sha256 = "0" * 64

    def __init__(self, prob: float = 0.55):
        self.prob = prob

    def predict_probability(self, features):
        return self.prob


class CausalModelTests(unittest.TestCase):
    def test_loads_valid_artifact_and_manifest(self):
        model = CausalModel.from_files(ROOT / "config" / "model_manifest.json")
        self.assertEqual(model.threshold, 0.29)
        self.assertEqual(model.rr, 1.5)
        self.assertEqual(model.horizon_bars, 60)
        self.assertEqual(len(model.feature_names), 30)
        self.assertEqual(len(model.weights), 30)
        self.assertEqual(
            model.artifact_sha256,
            "9797e9452120ab9563d8c590c3ff3fc86d02fc51a055c9d355c32d5dba879ccc",
        )
        prob = model.predict_probability({k: 0.0 for k in model.feature_names})
        self.assertTrue(0.0 <= prob <= 1.0)

    def test_tampered_artifact_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            manifest = json.loads(
                (ROOT / "config" / "model_manifest.json").read_text(encoding="utf-8")
            )
            manifest["artifact_file"] = "model.json"
            (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            shutil.copyfile(ROOT / "config" / "model_causal_v1.json", tmp_path / "model.json")
            data = json.loads((tmp_path / "model.json").read_text(encoding="utf-8"))
            data["bias"] = float(data["bias"]) + 0.01
            (tmp_path / "model.json").write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(ModelIntegrityError):
                CausalModel.from_files(tmp_path / "manifest.json")

    def test_threshold_mismatch_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            manifest = json.loads(
                (ROOT / "config" / "model_manifest.json").read_text(encoding="utf-8")
            )
            manifest["artifact_file"] = "model.json"
            manifest["threshold"] = 0.25
            (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            shutil.copyfile(ROOT / "config" / "model_causal_v1.json", tmp_path / "model.json")
            with self.assertRaises(ModelIntegrityError):
                CausalModel.from_files(tmp_path / "manifest.json")


class CandleAndSignalTests(unittest.TestCase):
    def test_candles_from_deriv_excludes_forming_and_maps_time(self):
        raw = [
            {"epoch": 100, "open": 1, "high": 2, "low": 0.5, "close": 1.5},
            {"epoch": 160, "open": 1.5, "high": 2, "low": 1, "close": 1.8},
            {"epoch": 220, "open": 1.8, "high": 2, "low": 1, "close": 1.9},  # en formación
        ]
        candles = candles_from_deriv(raw, now=225)
        self.assertEqual([c["time"] for c in candles], [100, 160])
        self.assertEqual(candles[0]["open"], 1.0)

    def test_evaluate_symbol_builds_buy_signal(self):
        candles = _synth_candles()
        now = candles[-1]["time"] + 60 + 5
        d = evaluate_symbol(
            candles, "Crash 500 Index", _StubModel(0.55), 0.20,
            entry=105.0, now=now,
        )
        self.assertIsNotNone(d["signal"], d["reason"])
        s = d["signal"]
        self.assertEqual(s["direction"], "BUY")
        self.assertEqual(s["probability"], 0.55)
        self.assertLess(s["sl"], 105.0)
        self.assertGreater(s["tp"], 105.0)
        self.assertAlmostEqual(s["sl_distance"], (105.0 - s["sl"]), places=9)
        self.assertAlmostEqual(s["tp"] - 105.0, s["sl_distance"] * 1.5, places=9)

    def test_evaluate_symbol_rejects_below_threshold(self):
        candles = _synth_candles()
        now = candles[-1]["time"] + 60 + 5
        d = evaluate_symbol(
            candles, "Crash 500 Index", _StubModel(0.28), 0.20,
            entry=105.0, now=now,
        )
        self.assertIsNone(d["signal"])
        self.assertEqual(d["reason"], "below_threshold")
        self.assertAlmostEqual(d["probability"], 0.28)

    def test_evaluate_symbol_velas_sin_mecha_reporta_prob_y_sl_invalido(self):
        candles = _synth_candles_sin_mecha()
        now = candles[-1]["time"] + 60 + 5
        d = evaluate_symbol(
            candles, "Crash 500 Index", _StubModel(0.55), 0.20,
            entry=120.0, now=now,
        )
        self.assertIsNone(d["signal"])
        self.assertEqual(d["reason"], "invalid_sl_distance")
        self.assertEqual(d["probability"], 0.55)

    def test_evaluate_symbol_usa_fallback_atr_si_no_hay_mecha(self):
        candles = _synth_candles_sin_mecha()
        now = candles[-1]["time"] + 60 + 5
        d = evaluate_symbol(
            candles, "Crash 500 Index", _StubModel(0.55), 0.20,
            entry=120.0, now=now, sl_fallback_atr=0.5,
        )
        self.assertIsNotNone(d["signal"], d["reason"])
        self.assertEqual(d["reason"], "signal")
        self.assertEqual(d["sl_source"], "atr_fallback")
        self.assertAlmostEqual(d["effective_risk_dist_atr"], 0.5)
        self.assertAlmostEqual(d["risk_dist_atr"], 0.0)
        s = d["signal"]
        self.assertEqual(s["sl_source"], "atr_fallback")
        self.assertEqual(s["experiment"], "zero_wick")
        self.assertAlmostEqual(s["sl_distance"], 0.5 * s["atr_m1"], places=9)
        self.assertAlmostEqual(s["tp_distance"], s["sl_distance"] * 1.5, places=9)
        self.assertAlmostEqual(s["sl"], 120.0 - s["sl_distance"], places=9)
        self.assertAlmostEqual(s["tp"], 120.0 + s["tp_distance"], places=9)

    def test_evaluate_symbol_respeta_mecha_si_supera_el_fallback(self):
        candles = _synth_candles()
        now = candles[-1]["time"] + 60 + 5
        d = evaluate_symbol(
            candles, "Crash 500 Index", _StubModel(0.55), 0.20,
            entry=105.0, now=now, sl_fallback_atr=0.05,
        )
        self.assertIsNotNone(d["signal"], d["reason"])
        self.assertEqual(d["sl_source"], "wick")
        self.assertGreater(d["risk_dist_atr"], 0.05)
        self.assertAlmostEqual(d["effective_risk_dist_atr"], d["risk_dist_atr"])
        self.assertAlmostEqual(
            d["signal"]["sl_distance"], d["risk_dist_atr"] * d["signal"]["atr_m1"], places=9
        )

    def test_evaluate_symbol_rejects_stale_bar(self):
        candles = _synth_candles()
        now = candles[-1]["time"] + 60 + 600
        d = evaluate_symbol(
            candles, "Crash 500 Index", _StubModel(0.55), 0.20,
            entry=105.0, now=now,
        )
        self.assertIsNone(d["signal"])
        self.assertEqual(d["reason"], "stale_bar")

    def test_evaluate_symbol_requires_entry(self):
        candles = _synth_candles()
        now = candles[-1]["time"] + 60 + 5
        d = evaluate_symbol(
            candles, "Crash 500 Index", _StubModel(0.55), 0.20,
            entry=None, tick=None, now=now,
        )
        self.assertIsNone(d["signal"])
        self.assertEqual(d["reason"], "no_entry_price")


class _FakeConnector:
    def __init__(self, validation_min: float, validation_tp_min: float = 0.10):
        self.account_id = "DEMO1"
        self.is_connected = True
        self.validation = {
            "stop_loss": {"min": str(validation_min), "max": "90.00"},
            "take_profit": {"min": str(validation_tp_min), "max": "5000.00"},
        }
        self.proposal_requests = []
        self.bought = False

    async def proposal(self, request):
        self.proposal_requests.append(request)
        if "limit_order" in request:
            return {"id": "prop-with-limit", "ask_price": 100.0}
        return {"id": "prop-base", "ask_price": 100.0, "validation_params": self.validation}

    async def buy(self, proposal_id, price):
        self.bought = True
        return {"contract_id": 123, "buy_price": price}

    async def get_tick(self, symbol):
        return {"quote": 100.0}


class ExecutorServerLimitTests(unittest.IsolatedAsyncioTestCase):
    def _contract(self) -> DerivContract:
        mapper = SignalMapper()
        c = mapper.map_signal({
            "symbol": "Crash 500 Index",
            "direction": "BUY",
            "suggested_price": 3000.0,
            "sl": 2997.0,   # 100 mult * 3/3000 = 0.1 risk/stake -> stake 100 -> SL 10 USD
            "tp": 3004.5,
            "probability": 0.5,
            "risk_amount": 10.0,
            "horizon": 60,
        })
        self.assertIsNotNone(c)
        return c

    async def test_server_sl_below_min_rejected_by_default(self):
        from modules.deriv_executor import DerivExecutor

        conn = _FakeConnector(validation_min=50.0)
        executor = DerivExecutor(conn)
        result = await executor.execute(self._contract())
        self.assertFalse(result["success"])
        self.assertIn("below Deriv minimum", result["error"])
        self.assertFalse(conn.bought)
        # solo se pidió la proposal base (sin limit_order)
        self.assertEqual(len(conn.proposal_requests), 1)
        self.assertNotIn("limit_order", conn.proposal_requests[0])

    async def test_server_sl_below_min_can_fallback_to_local_if_allowed(self):
        from modules.deriv_executor import DerivExecutor

        conn = _FakeConnector(validation_min=50.0)
        executor = DerivExecutor(conn, allow_local_stop_fallback=True)
        try:
            result = await executor.execute(self._contract())
            self.assertTrue(result["success"], result)
            self.assertTrue(conn.bought)
            self.assertEqual(len(conn.proposal_requests), 1)
            self.assertNotIn("limit_order", conn.proposal_requests[0])
        finally:
            if executor._stop_monitor_task is not None:
                executor._stop_monitor_task.cancel()

    async def test_server_sl_above_min_uses_limit_order(self):
        from modules.deriv_executor import DerivExecutor

        conn = _FakeConnector(validation_min=0.5)
        executor = DerivExecutor(conn)
        try:
            result = await executor.execute(self._contract())
            self.assertTrue(result["success"], result)
            self.assertEqual(len(conn.proposal_requests), 2)
            self.assertNotIn("limit_order", conn.proposal_requests[0])
            self.assertIn("limit_order", conn.proposal_requests[1])
            self.assertEqual(
                conn.proposal_requests[1]["limit_order"],
                {"stop_loss": 10.0, "take_profit": 15.0},
            )
            self.assertTrue(conn.bought)
        finally:
            if executor._stop_monitor_task is not None:
                executor._stop_monitor_task.cancel()


if __name__ == "__main__":
    unittest.main()
