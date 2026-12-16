"""Tests del orden de fuentes del backtester y del fallback ante HTTP 520."""
import unittest
from datetime import datetime, timezone
from unittest import mock

import numpy as np

from modules.backtester import Backtester

DTYPE = np.dtype([
    ("time", "i8"), ("open", "f8"), ("high", "f8"), ("low", "f8"),
    ("close", "f8"), ("tick_volume", "i8"), ("spread", "i8"),
    ("real_volume", "i8"),
])


def sample_rates(n=2):
    return np.zeros(n, dtype=DTYPE)


class BacktesterSourceOrderTests(unittest.TestCase):
    def setUp(self):
        self.bt = Backtester.__new__(Backtester)
        self.bt.log = mock.Mock()
        self.bt.storage = mock.Mock()
        self.d_from = datetime(2026, 11, 1, tzinfo=timezone.utc)
        self.d_to = datetime(2026, 12, 16, tzinfo=timezone.utc)

    def _fetch(self):
        return self.bt._fetch_rates_safe("Boom 500 Index", self.d_from, self.d_to)

    def test_db_hit_skips_network(self):
        arr = sample_rates()
        with mock.patch.object(self.bt, "_load_rates_from_db", return_value=arr), \
                mock.patch.object(self.bt, "_load_rates_from_csv") as csv_m, \
                mock.patch.object(self.bt, "_fetch_rates_from_mt5") as mt5_m, \
                mock.patch.object(self.bt, "_load_rates_from_deriv") as deriv_m:
            out = self._fetch()
        self.assertIs(out, arr)
        csv_m.assert_not_called()
        mt5_m.assert_not_called()
        deriv_m.assert_not_called()

    def test_mt5_used_before_deriv(self):
        arr = sample_rates()
        with mock.patch.object(self.bt, "_load_rates_from_db", return_value=None), \
                mock.patch.object(self.bt, "_load_rates_from_csv", return_value=None), \
                mock.patch.object(self.bt, "_fetch_rates_from_mt5", return_value=arr) as mt5_m, \
                mock.patch.object(self.bt, "_load_rates_from_deriv") as deriv_m:
            out = self._fetch()
        self.assertIs(out, arr)
        mt5_m.assert_called_once()
        deriv_m.assert_not_called()

    def test_mt5_failure_falls_through_to_deriv(self):
        arr = sample_rates()
        with mock.patch.object(self.bt, "_load_rates_from_db", return_value=None), \
                mock.patch.object(self.bt, "_load_rates_from_csv", return_value=None), \
                mock.patch.object(self.bt, "_fetch_rates_from_mt5",
                                  side_effect=RuntimeError("MT5 caido")), \
                mock.patch.object(self.bt, "_load_rates_from_deriv", return_value=arr):
            out = self._fetch()
        self.assertIs(out, arr)
        self.assertTrue(any("MT5 fetch failed" in str(c) for c in self.bt.log.warning.call_args_list))

    def test_deriv_ws_520_does_not_abort(self):
        with mock.patch.object(self.bt, "_load_rates_from_db", return_value=None), \
                mock.patch.object(self.bt, "_load_rates_from_csv", return_value=None), \
                mock.patch.object(self.bt, "_fetch_rates_from_mt5", return_value=None), \
                mock.patch.object(self.bt, "_load_rates_from_deriv",
                                  side_effect=RuntimeError("HTTP 520")):
            out = self._fetch()
        self.assertIsNone(out)

    def test_save_rates_to_db_builds_m1_rows(self):
        arr = sample_rates(1)
        with mock.patch.object(self.bt.storage, "save_rates_batch",
                               return_value=1) as save:
            self.bt._save_rates_to_db("Boom 500 Index", arr, "MT5")
        rows = save.call_args[0][0]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "Boom 500 Index")
        self.assertEqual(rows[0][-1], "M1")
        self.assertEqual(len(rows[0]), 10)


class DerivFetchErrorHandlingTests(unittest.TestCase):
    def test_deriv_fetch_exception_returns_none(self):
        bt = Backtester.__new__(Backtester)
        bt.log = mock.Mock()
        bt.storage = mock.Mock()
        fake_fetcher = mock.Mock()
        fake_fetcher.fetch_rates.side_effect = RuntimeError("HTTP 520")
        with mock.patch("modules.backtester.DerivFetcher", return_value=fake_fetcher):
            out = bt._load_rates_from_deriv(
                "Boom 500 Index",
                datetime(2026, 11, 1, tzinfo=timezone.utc),
                datetime(2026, 12, 16, tzinfo=timezone.utc),
            )
        self.assertIsNone(out)
        bt.storage.save_rates_batch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
