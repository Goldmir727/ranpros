"""Pruebas de causalidad, etiquetas de tick y separación de las operaciones."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

import numpy as np

from modules.compatibility_audit import CompatibilityAudit, compatibility_report
from modules.deriv_connector import DerivConnector
from modules.deriv_signal_mapper import SYMBOL_MAP_DERIV, SignalMapper
from modules.direction_audit import first_touch
from modules.path_audit import PathAudit
from modules.path_model import (CODES, LAST, PATH_HEADS, PathModel, paths,
                                profile, spike_labels, spike_scores)
from scripts.report_paths import report
from scripts.run_deriv_radar import scan_once
from modules.volatility_model import normalize, probabilities
from scripts.train_paths import FOLDER, VOL_DATA, bounds, dataset, read_m1, select

ROOT = Path(__file__).resolve().parent.parent
SYMBOL = "Crash 500 Index"


def bars(n):
    return [dict(time=60*(i+1), open=100, high=100.2, low=99.9, close=100.1)
            for i in range(n)]


class LabelTests(unittest.TestCase):
    def test_spike_sign_boundary_and_missing_tick(self):
        ticks = np.column_stack((np.arange(99, 400), np.full(301, 100.)))
        ticks[60:, 1] += .1
        ticks[61:, 1] -= 2
        self.assertEqual(spike_labels(ticks, [100], "BOOM500").tolist(), [[1, 1]])
        self.assertEqual(spike_labels(ticks, [100], "CRASH1000").tolist(), [[0, 1]])
        self.assertEqual(spike_labels(np.delete(ticks, 17, axis=0), [100], "BOOM500").tolist(),
                         [[-1, -1]])
        with self.assertRaises(ValueError):
            spike_labels(ticks, [100], "R_100")

    def test_conditional_scores_monotone(self):
        scores = spike_scores(np.ones((4, 2)), [[0, 0, 0], [0, 0, 0]])
        np.testing.assert_allclose(scores, [[.5, .75]]*4)
        self.assertEqual(profile([.51, .52]), "long")
        self.assertEqual(profile([.53, .48]), "short")
        self.assertEqual(profile([.45, .49]), "uncertain")

    def test_path_delay_stop_and_ambiguous(self):
        rows = np.array([[i*60, 100., 100., 100., 100.] for i in range(LAST+1)])
        rows[1, 2:4] = [120, 80]  # Vela completa de espera.
        rows[6, 2] = 101.5
        rows[31, 2] = 103
        def get():
            return paths(rows, np.array([0]), np.array([1.]))[0].tolist()
        self.assertEqual(get(), [1, 1, 0, 0])
        rows[6, 3] = 98
        self.assertEqual(get(), [-1, 0, -1, 0])
        rows[2, 3] = 99
        self.assertEqual(get(), [0, 0, -1, 0])
        rows[6, 1] = 98
        self.assertEqual(get(), [0, 0, 1, 0])

    def test_vectorized_matches_four_first_touch_scenarios(self):
        rng = np.random.default_rng(344)
        close = 100 + np.cumsum(rng.normal(0, .25, 160))
        opening = np.roll(close, 1)+rng.normal(0, .06, len(close))
        high = np.maximum(close, opening)+rng.random(len(close))*.35
        low = np.minimum(close, opening)-rng.random(len(close))*.35
        rows = np.column_stack([np.arange(len(close))*60, opening, high, low, close])
        idx = np.arange(len(close)-LAST)
        risks = rng.uniform(.1, 1.5, len(idx))
        results = paths(rows, idx, risks)
        for i in idx:
            future = [dict(open=o, high=h, low=l) for _, o, h, l, _ in rows[i+2:i+32]]
            expected = [first_touch(future[:n], d, risks[i], rr)
                        for d in (1, -1) for n, rr in ((5, 1.5), (30, 3))]
            self.assertEqual(results[i].tolist(),
                [dict(tp=1, sl=0, ambiguous=-1, timeout=0)[key] for key in expected])

    def test_purge_and_no_time_overlap(self):
        times = np.arange(500)*60
        valid = np.ones(500, bool)
        ids = select(times, valid, 1200, 12000)
        self.assertEqual(ids[0], 20)
        self.assertEqual(ids[-1]+LAST, 199)
        times[40:] += 60
        self.assertEqual(select(times, valid, 1200, 12000)[0], 40)
        for code in CODES:
            self.assertEqual(np.diff(bounds(code)).tolist(), [14*86400, 7*86400, 7*86400])


class AuditTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)/"test.db"
        self.model = SimpleNamespace(sha="sha", version="paths", evaluate=Mock(return_value={
            "start":180, "risk":1., "scores":[.45, .25, .37, .19],
            "buy":"uncertain", "sell":"uncertain", "spike":[.11, .42], "base":[.1, .4]}),
            models={"CRASH500":{"path":{"base":[.4, .2, .4, .2]}, "spike":{"base":[.1, .4]}}})
        self.audit = PathAudit(self.path, self.model)
        self.connector = SimpleNamespace(account_id="DOT1", environment="demo", is_connected=True,
                                         tick_history=AsyncMock(), proposal=AsyncMock(), buy=AsyncMock())

    async def test_complete_only_after_future_and_check_ticks(self):
        hist = bars(32)
        hist[2]["high"] = 102.
        self.audit.observe("DOT1", SYMBOL, hist[:1], 121)
        self.audit.observe("DOT1", SYMBOL, hist[:1], 123)
        self.assertEqual(len(self.audit.page("DOT1")["items"]), 1)
        self.assertEqual(self.audit.page("DOT2")["items"], [])
        self.assertEqual(self.audit.page("DOT1", symbol="Boom 500 Index")["items"], [])
        await self.audit.verify_ticks(self.connector, 479)
        self.connector.tick_history.assert_not_awaited()
        self.connector.tick_history.return_value = [(t, 100 if t < 280 else 98) for t in range(179, 480)]
        await self.audit.verify_ticks(self.connector, 480)
        self.connector.tick_history.assert_awaited_once_with("CRASH500", 179, 479)
        self.model.evaluate.return_value = None
        self.audit.observe("DOT1", SYMBOL, hist[:-1], 1920)
        a = self.audit.page("DOT1")["items"][0]
        self.assertEqual(a["spike_actual"], [0, 1])
        self.assertIsNone(a["actual"])
        PathAudit(self.path, self.model).observe("DOT1", SYMBOL, hist, 1980)
        b = self.audit.page("DOT1")["items"][0]
        self.assertEqual(b, dict(a, actual=[1, 0, 0, 0]))
        metrics = report(self.path, self.model, 0)["groups"][0]["metrics"]
        self.assertAlmostEqual(metrics["spike_5"]["brier"], .58**2)
        self.assertEqual(metrics["buy_5"]["hits"], 1)

    async def test_missing_data_is_not_a_negative_label(self):
        hist = bars(32)
        self.audit.observe("DOT1", SYMBOL, hist[:1], 120)
        self.connector.tick_history.return_value = [(179, 100.), (479, 101.)]
        await self.audit.verify_ticks(self.connector, 480)
        self.model.evaluate.return_value = None
        del hist[3]
        self.audit.observe("DOT1", SYMBOL, hist, 1980)
        group = report(self.path, self.model, 0)["groups"][0]
        self.assertEqual((group["missing_ticks"], group["gaps"]), (1, 1))
        self.assertFalse(group["metrics"])

    async def test_no_order_no_real_and_not_dependent_on_v1(self):
        audit = CompatibilityAudit(self.path)
        con = self.connector
        con.get_tick = AsyncMock(return_value=None)
        con.get_candles = AsyncMock(return_value=[dict(c, epoch=c["time"]) for c in bars(1)])
        executor = SimpleNamespace(execute=AsyncMock())
        for environment in ("real", "demo"):
            con.environment = environment
            await scan_once(con, executor, SignalMapper(), None, [{"symbol":SYMBOL}],
                execute_enabled=False, risk_amount=50, history_bars=700, cooldown_seconds=300,
                max_open_contracts=1, last_bar_by_symbol={}, last_signal_by_symbol={},
                now=122, compatibility_audit=audit, path_audit=self.audit)
            self.assertEqual(len(self.audit.page("DOT1")["items"]), int(environment=="demo"))
        self.model.evaluate.assert_called_once()
        con.proposal.assert_not_awaited()
        con.buy.assert_not_awaited()
        executor.execute.assert_not_awaited()
        self.assertEqual(compatibility_report(self.path), [])

    async def test_tick_history_transport(self):
        c = DerivConnector()
        c._call = AsyncMock(return_value={"history":{"times":[120,121], "prices":[1.,2.]}})
        self.assertEqual(await c.tick_history("BOOM500", 120, 121), [(120,1.), (121,2.)])
        self.assertEqual(c._call.await_args.args[0]["count"], 2)
        with self.assertRaises(ValueError):
            await c.tick_history("BOOM500", 0, 2000)


class FrozenTests(unittest.TestCase):
    @unittest.skipUnless((FOLDER/"ticks").is_dir() and VOL_DATA.is_dir(), "Requiere datos locales")
    def test_offline_and_live_agree_for_all_symbols(self):
        model = PathModel.load(ROOT/"config"/"paths_v1")
        symbols = {v:k for k, v in SYMBOL_MAP_DERIV.items()}
        with tempfile.TemporaryDirectory() as tmp:
            audit = PathAudit(Path(tmp)/"audit.db", model)
            for code in CODES:
                with self.subTest(code=code):
                    raw = read_m1(code, *bounds(code)[-2:])
                    data = dataset(code, "test")
                    j = int(data["ids"][0]) if "ids" in data else 100
                    ix = np.searchsorted(raw[:, 0], data["times"][j])
                    for i in (ix, ix+LAST):
                        hist = [dict(zip(["time","open","high","low","close"], row.tolist()))
                                for row in raw[i-699:i+1]]
                        audit.observe("demo", symbols[code], hist, hist[-1]["time"]+62)
                    item = audit.page("demo", symbol=symbols[code])["items"][-1]
                    params = model.models[code]
                    x = normalize(data["raw"][j], params["scale"])
                    np.testing.assert_allclose(item["scores"],
                        probabilities(x, params["path"]["weights"]), atol=1e-7)
                    if "spike" in params:
                        np.testing.assert_allclose(item["spike"],
                            spike_scores(x, params["spike"]["weights"]), atol=1e-7)
                    np.testing.assert_array_equal(np.array(item["actual"]) == 1, data["path"][j])

    def test_manifest_forecast_and_freshness(self):
        folder = ROOT/"config"/"paths_v1"
        model = PathModel.load(folder)
        evaluation = json.loads((folder/"evaluation.json").read_bytes())
        self.assertEqual(model.sha, evaluation["sha256"])
        self.assertEqual(set(evaluation["symbols"]), set(CODES))
        history = bars(340)
        now = history[-1]["time"]+61
        record = model.evaluate(SYMBOL, history, now)
        self.assertEqual(record["start"], now+59)
        self.assertEqual(len(record["scores"]), len(PATH_HEADS))
        self.assertLessEqual(*record["spike"])
        self.assertNotIn("spike", model.evaluate("Volatility 100 Index", history, now))
        self.assertIsNone(model.evaluate(SYMBOL, history, now+60))
        self.assertIsNone(model.evaluate(SYMBOL, history, now-2))
        del history[-10]
        self.assertIsNone(model.evaluate(SYMBOL, history, now))
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp)/"manifest.json").write_bytes((folder/"manifest.json").read_bytes())
            (Path(tmp)/"model.json").write_bytes((folder/"model.json").read_bytes()+b"\n")
            with self.assertRaises(ValueError):
                PathModel.load(tmp)
