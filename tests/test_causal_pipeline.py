"""Pruebas de causalidad de features y del simulador conservador."""

import sqlite3
import threading
import unittest

import numpy as np

from modules.canonical_features import FEATURE_NAMES, build_feature_matrix
from modules.causal_validation import label_candidates
from modules.ml_signal_integration import MLSignalIntegrator


def make_bars(n=120):
    t = np.arange(n, dtype=float) * 60.0
    o = 100.0 + 0.1 * np.sin(np.arange(n) / 4.0)
    c = o + 0.05 * np.cos(np.arange(n) / 5.0)
    h = np.maximum(o, c) + 0.03
    l = np.minimum(o, c) - 0.03
    return t, o, h, l, c


class CanonicalCausalityTests(unittest.TestCase):
    def test_future_bars_do_not_change_past_features(self):
        t, o, h, l, c = make_bars()
        candles = lambda oo, hh, ll, cc: [
            (t[i], oo[i], hh[i], ll[i], cc[i]) for i in range(len(t))
        ]
        base = build_feature_matrix(candles(o, h, l, c))
        for cut in (40, 70, 100):
            o2, h2, l2, c2 = o.copy(), h.copy(), l.copy(), c.copy()
            # Cambios drasticos solo en el futuro.
            o2[cut + 1:] *= 3.0
            h2[cut + 1:] *= 4.0
            l2[cut + 1:] *= 0.2
            c2[cut + 1:] *= 2.0
            changed = build_feature_matrix(candles(o2, h2, l2, c2))
            for idx in (35, cut, cut + 1):
                if base["finite"][idx] and changed["finite"][idx]:
                    np.testing.assert_allclose(
                        base["X"][idx], changed["X"][idx], rtol=0, atol=1e-12,
                        err_msg=f"fuga futura en fila {idx}, corte {cut}",
                    )
                self.assertEqual(bool(base["finite"][idx]), bool(changed["finite"][idx]))

    def test_feature_matrix_has_expected_schema(self):
        t, o, h, l, c = make_bars()
        result = build_feature_matrix([(t[i], o[i], h[i], l[i], c[i]) for i in range(len(t))])
        self.assertEqual(result["X"].shape, (len(t), len(FEATURE_NAMES)))
        self.assertTrue(np.all(np.isfinite(result["X"][result["finite"]])))


class ConservativeSimulatorTests(unittest.TestCase):
    def setUp(self):
        self.t = np.arange(5, dtype=float) * 60.0
        self.o = np.array([100.0, 100.0, 100.0, 100.0, 100.0])
        self.h = np.array([100.0, 100.2, 100.2, 100.2, 100.2])
        self.l = np.array([99.0, 99.5, 99.5, 99.5, 99.5])
        self.c = np.array([100.0, 100.1, 100.1, 100.1, 100.1])
        self.spread = np.zeros(5)
        self.atr = np.ones(5)
        self.direction = np.ones(5)
        self.risk = np.ones(5)
        self.idx = np.array([0])

    def run_label(self, h1, l1, o1=100.0, direction=1.0):
        self.h[1], self.l[1], self.o[1] = h1, l1, o1
        self.direction[0] = direction
        return label_candidates(
            self.t, self.o, self.h, self.l, self.c, self.spread, self.atr,
            self.direction, self.risk, self.idx, rr=1.5, horizon=3,
        )

    def test_both_levels_same_bar_is_loss(self):
        result = self.run_label(102.0, 98.0)
        self.assertFalse(result["win"][0])
        self.assertEqual(result["net_r"][0], -1.0)
        self.assertEqual(result["exit_reason"][0], "SL")

    def test_tp_only_is_win_1_5r(self):
        result = self.run_label(102.0, 99.5)
        self.assertTrue(result["win"][0])
        self.assertAlmostEqual(result["net_r"][0], 1.5)

    def test_gap_through_stop_uses_open_not_ideal_level(self):
        # La entrada (barra 1) es normal; el hueco ocurre en la barra 2.
        self.h[1], self.l[1] = 100.2, 99.5
        self.o[2], self.h[2], self.l[2], self.c[2] = 98.0, 98.5, 98.0, 98.2
        result = label_candidates(
            self.t, self.o, self.h, self.l, self.c, self.spread, self.atr,
            self.direction, self.risk, self.idx, rr=1.5, horizon=3,
        )
        self.assertAlmostEqual(result["net_r"][0], -2.0)
        self.assertEqual(result["exit_reason"][0], "SL_GAP")


class MemoryStorage:
    def __init__(self):
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(
            "CREATE TABLE model_registry (version TEXT, created_at TEXT, "
            "model_type TEXT, model_binary BLOB, metrics_json TEXT, is_active INTEGER)"
        )

    def _connect(self):
        return self.conn


class IntegrationSafetyTests(unittest.TestCase):
    def test_legacy_normalized_model_is_not_loaded(self):
        s = MemoryStorage()
        s.conn.execute(
            "INSERT INTO model_registry VALUES (?,?,?,?,?,1)",
            ("old", "2026-01-01", "logistic_normalized", b"x", "{}"),
        )
        integ = MLSignalIntegrator(None, s)
        s.conn.close()
        self.assertFalse(integ.is_ready())

    def test_normalization_is_actually_applied(self):
        integ = MLSignalIntegrator.__new__(MLSignalIntegrator)
        n = len(FEATURE_NAMES)
        integ.FEATURE_ORDER = FEATURE_NAMES
        integ.clip_lo = np.full(n, -10.0)
        integ.clip_hi = np.full(n, 10.0)
        integ.means = np.ones(n) * 2.0
        integ.scales = np.ones(n) * 2.0
        x = integ.normalize_features({k: 4.0 for k in FEATURE_NAMES})
        np.testing.assert_allclose(x.ravel(), np.ones(n))


if __name__ == "__main__":
    unittest.main()
