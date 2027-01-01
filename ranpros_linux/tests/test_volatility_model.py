"""Causalidad, selección independiente de acción y aislamiento de la simulación."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np

from modules.volatility_model import VolatilityModel, decide, features, HORIZON, HEADS
from modules.volatility_shadow import VolatilityShadow, performance
from modules.deriv_signal_mapper import SignalMapper
from modules.compatibility_audit import CompatibilityAudit, compatibility_report
from scripts.run_deriv_radar import scan_once
from scripts.train_volatility import labels, split_indices, fit, probabilities, scaler, normalize


ROOT = Path(__file__).resolve().parent.parent
POLICY = dict(min_edge_r=.025, min_separation=.03, veto=.30)


def bars(count):
    return [dict(time=1700000100+i*60, open=100+i*.02, close=100.1+i*.02,
                 high=100.15+i*.02, low=99.98+i*.02) for i in range(count)]


class ActionTests(unittest.TestCase):
    def test_three_heads_and_veto(self):
        scores = [[.53, .33, .14], [.34, .49, .17], [.39, .40, .21],
                  [.46, .45, .09], [.49, .21, .30]]
        np.testing.assert_array_equal(decide(scores, POLICY), [0, 1, 2, 2, 2])
        with self.assertRaises(ValueError):
            decide([.6, np.nan, .1], POLICY)

    def test_targets_next_open_and_ambiguous(self):
        # Una misma vela puede dar SL por ambos lados.
        for high, low, expected, both in [(102., 99.9, [1, 0, 0], False),
                                          (100.1, 98., [0, 1, 0], False),
                                          (102., 98., [0, 0, 1], True)]:
            rows = np.array([[0, 10, 200, 5, 9], [60, 100, high, low, 100]])
            y, reward, exits, ambiguous = labels(rows, np.array([0]), np.array([1.]))
            np.testing.assert_array_equal(y[0], expected)
            self.assertEqual(ambiguous.all(), both)
            np.testing.assert_array_equal(exits[0], [1, 1])
            if both:
                np.testing.assert_array_equal(reward[0], [-1., -1.])

    def test_partition_purges_horizon_and_gaps(self):
        t = np.arange(400)*60
        ok = np.ones(len(t), bool)
        selected = split_indices(t, ok, 60*100, 60*200)
        self.assertEqual((selected[0], selected[-1]+HORIZON), (100, 199))
        t[130:] += 60
        self.assertTrue(np.all(split_indices(t, ok, 6000, 12000) >= 130))

    def test_prefix_features_and_future_independence(self):
        candles = bars(430)
        prefix = features(candles[:330])
        self.assertTrue(prefix["finite"][-1])
        candles[-1]["high"] = 9999
        np.testing.assert_allclose(prefix["X"][-1], features(candles)["X"][329])
        del candles[-40]
        self.assertFalse(features(candles)["finite"][-1])

    def test_three_fitted_outputs(self):
        x = np.array([[-1], [0], [1]]*20, dtype=float)
        scaled = normalize(x, scaler(x))
        weights = fit(scaled, np.eye(3)[[0, 2, 1]*20])
        p = probabilities(scaled, weights)
        self.assertGreater(p[0, 0], p[0, 1])
        self.assertGreater(p[2, 1], p[2, 0])
        self.assertGreater(p[1, 2], 0)

    def test_frozen_artifact_and_manifest(self):
        folder = ROOT/"config"/"volatility_v2"
        model = VolatilityModel.load(folder)
        history = bars(360)
        now = history[-1]["time"]+62
        record = model.evaluate("Volatility 10 Index", history, now)
        self.assertIn(record["action"], HEADS)
        self.assertEqual(len(record["scores"]), 3)
        # Una venta puede ser elegida tras un cuerpo alcista sin cambiar el color.
        model.weights[:] = 0
        model.weights[:, -1] = [-1, 1, -2]
        self.assertEqual(model.evaluate("Volatility 10 Index", history, now)["action"], "SELL")
        self.assertEqual(model.evaluate("Volatility 10 Index", history, now+60)["reason"], "stale")
        with tempfile.TemporaryDirectory() as temp:
            (Path(temp)/"manifest.json").write_bytes((folder/"manifest.json").read_bytes())
            (Path(temp)/"model.json").write_bytes((folder/"model.json").read_bytes() + b" ")
            with self.assertRaises(ValueError):
                VolatilityModel.load(temp)

    def test_evaluation_matches_frozen_version(self):
        folder = ROOT/"config"/"volatility_v2"
        model = VolatilityModel.load(folder)
        report = json.loads((folder/"evaluation.json").read_bytes())
        self.assertEqual(report["sha256"], model.sha)
        self.assertEqual(report["chosen"]["policy"], model.policy)
        self.assertEqual(report["eligible_policies"], 0)
        self.assertFalse(report["validation_above_cash"])
        test = report["test"]
        self.assertEqual(set(test["by_symbol"]), set(model.scales))
        for action in HEADS:
            self.assertEqual(test["candidate"]["decisions"][action],
                sum(r["decisions"][action] for r in test["by_symbol"].values()))
        self.assertEqual(sum(test["candidate"]["decisions"].values()), report["counts"]["test"])


class ShadowTests(unittest.IsolatedAsyncioTestCase):
    def test_filter_standard_and_one_second_before_pagination(self):
        with tempfile.TemporaryDirectory() as temp:
            model = SimpleNamespace(sha="sha", version="test", evaluate=lambda *_: dict(
                action="ABSTAIN", scores=None, risk=None, reason="stale"))
            shadow = VolatilityShadow(Path(temp)/"audit.db", model)
            standard, fast = "Volatility 100 Index", "Volatility 100 (1s) Index"
            for i in range(1, 32):
                for symbol in (standard, fast):
                    shadow.observe("demo", symbol, [{"time": i*60}], i*60+60)
            first = shadow.page("demo", symbol=standard)
            self.assertEqual(len(first["items"]), 30)
            self.assertEqual({r["symbol"] for r in first["items"]}, {standard})
            self.assertEqual(first["items"][0]["time"], 1920)
            second = shadow.page("demo", before=first["next"], symbol=standard)
            self.assertEqual([r["time"] for r in second["items"]], [120])
            self.assertIsNone(second["next"])
            self.assertEqual(shadow.page("demo", symbol=fast)["items"][0]["symbol"], fast)

    def test_missing_future_is_a_gap_and_does_not_change_the_prediction(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/"audit.db"
            shadow = VolatilityShadow(path, VolatilityModel.load(ROOT/"config"/"volatility_v2"))
            symbol = "Volatility 10 Index"
            history = bars(420)
            shadow.observe("demo", symbol, history[:360], history[360]["time"])
            original = shadow.page("demo")["items"][0]
            del history[370]
            shadow.observe("demo", symbol, history, history[-1]["time"]+60)
            new, resolved = shadow.page("demo")["items"]
            self.assertEqual(resolved, dict(original, buy="gap", sell="gap"))
            self.assertEqual(new["action"], "ABSTAIN")
            self.assertIsNone(new["scores"])
            self.assertEqual(sum(r["gaps"] for r in performance(path, 0)), 1)

    async def test_persist_reject_duplicate_and_no_orders_when_tick_absent(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/"audit.db"
            audit = CompatibilityAudit(path)
            model = VolatilityModel.load(ROOT/"config"/"volatility_v2")
            shadow = VolatilityShadow(path, model)
            symbol = "Volatility 50 Index"
            history = bars(360)
            raw = [dict(c, epoch=c["time"]) for c in history]
            connector = SimpleNamespace(environment="demo", account_id="demo1", is_connected=True,
                get_candles=AsyncMock(return_value=raw), get_tick=AsyncMock(return_value=None),
                proposal=AsyncMock(), buy=AsyncMock())
            executor = SimpleNamespace(execute=AsyncMock())
            now = history[-1]["time"]+65
            await scan_once(connector, executor, SignalMapper(), None,
                [{"symbol":symbol, "body_atr_threshold":.2}], execute_enabled=True,
                risk_amount=50, history_bars=700, cooldown_seconds=300, max_open_contracts=1,
                last_bar_by_symbol={}, last_signal_by_symbol={}, now=now,
                compatibility_audit=audit, volatility_shadow=shadow)
            first = shadow.page("demo1")["items"][0]
            self.assertIsNone(first["buy"])
            shadow.observe("demo1", symbol, history, now)
            self.assertEqual(len(shadow.page("demo1")["items"]), 1)
            shadow = VolatilityShadow(path, model)
            shadow.observe("demo1", symbol, bars(420), now+3600)
            self.assertIsNotNone(shadow.page("demo1")["items"][1]["buy"])
            rows = performance(path, since=0)
            self.assertEqual(sum(r["decisions"] for r in rows), 2)
            self.assertEqual(sum(r["pending"] for r in rows), 1)
            self.assertFalse(shadow.page("demo2")["items"])
            self.assertFalse(compatibility_report(path))
            connector.proposal.assert_not_awaited()
            connector.buy.assert_not_awaited()
            executor.execute.assert_not_awaited()
