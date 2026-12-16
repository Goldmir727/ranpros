"""Tests de las guardas de ejecución (sin terminal MT5).

Cubren el fallo real del 2026-12-16: filling mode no soportado (10030) y
stops por debajo del mínimo del bróker (10016), además del control de
expiración de señales.
"""
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from modules.execution_guards import (
    FILLING_FOK_BIT,
    FILLING_IOC_BIT,
    ORDER_FILLING_FOK,
    ORDER_FILLING_IOC,
    ORDER_FILLING_RETURN,
    filling_candidates,
    min_stop_distance,
    seconds_until_expiry,
    signal_expired,
    validate_stops,
)


def symbol_info(stops_level=927, spread=327, point=0.001, filling_mode=1):
    return SimpleNamespace(
        trade_stops_level=stops_level,
        spread=spread,
        point=point,
        filling_mode=filling_mode,
    )


class FillingModeTests(unittest.TestCase):
    def test_fok_only_symbol_uses_fok(self):
        # Crash 500 real: filling_mode=1 (solo FOK)
        self.assertEqual(filling_candidates(symbol_info(filling_mode=FILLING_FOK_BIT)),
                         [ORDER_FILLING_FOK])

    def test_ioc_only_symbol_uses_ioc(self):
        self.assertEqual(filling_candidates(symbol_info(filling_mode=FILLING_IOC_BIT)),
                         [ORDER_FILLING_IOC])

    def test_both_bits_prefers_fok_then_ioc(self):
        info = symbol_info(filling_mode=FILLING_FOK_BIT | FILLING_IOC_BIT)
        self.assertEqual(filling_candidates(info),
                         [ORDER_FILLING_FOK, ORDER_FILLING_IOC])

    def test_unknown_mask_falls_back_to_return(self):
        self.assertEqual(filling_candidates(symbol_info(filling_mode=0)),
                         [ORDER_FILLING_RETURN])


class StopDistanceTests(unittest.TestCase):
    def test_min_distance_includes_spread(self):
        # Crash 500: (927 + 327) * 0.001 = 1.254
        self.assertAlmostEqual(min_stop_distance(symbol_info()), 1.254, places=6)

    def test_missing_info_is_zero(self):
        self.assertEqual(min_stop_distance(None), 0.0)

    def test_rejects_the_stops_that_failed_live(self):
        # Señal #7 real: precio 3027.503, SL 3027.334, TP 3027.7565
        ok, reason = validate_stops("BUY", 3027.503, 3027.334, 3027.7565,
                                    symbol_info())
        self.assertFalse(ok)
        self.assertIn("SL", reason)

    def test_rejects_tp_tighter_than_minimum(self):
        info = symbol_info(stops_level=0, spread=0, point=0.001)
        info.trade_stops_level = 1000  # 1.0 de distancia mínima
        ok, reason = validate_stops("BUY", 100.0, 98.0, 100.5, info)
        self.assertFalse(ok)
        self.assertIn("TP", reason)

    def test_accepts_broker_compatible_stops(self):
        ok, reason = validate_stops("BUY", 3027.503, 3025.5, 3030.5, symbol_info())
        self.assertTrue(ok, reason)

    def test_rejects_inverted_buy(self):
        ok, _ = validate_stops("BUY", 100.0, 101.0, 103.0, symbol_info(0, 0, 0.001))
        self.assertFalse(ok)

    def test_rejects_inverted_sell(self):
        ok, _ = validate_stops("SELL", 100.0, 99.0, 98.0, symbol_info(0, 0, 0.001))
        self.assertFalse(ok)

    def test_accepts_valid_sell(self):
        ok, reason = validate_stops("SELL", 100.0, 103.0, 97.0, symbol_info(0, 0, 0.001))
        self.assertTrue(ok, reason)

    def test_rejects_non_positive_prices(self):
        ok, _ = validate_stops("BUY", 0.0, -1.0, 1.0, symbol_info())
        self.assertFalse(ok)


class ExpiryTests(unittest.TestCase):
    def test_past_deadline_is_expired(self):
        signal = {"expires_at": (datetime.now(timezone.utc)
                                 - timedelta(minutes=1)).isoformat()}
        self.assertTrue(signal_expired(signal))
        self.assertLess(seconds_until_expiry(signal), 0)

    def test_future_deadline_is_not_expired(self):
        signal = {"expires_at": (datetime.now(timezone.utc)
                                 + timedelta(seconds=30)).isoformat()}
        self.assertFalse(signal_expired(signal))
        self.assertGreater(seconds_until_expiry(signal), 0)

    def test_naive_timestamp_is_handled(self):
        signal = {"expires_at": (datetime.utcnow()
                                 - timedelta(minutes=1)).isoformat()}
        self.assertTrue(signal_expired(signal))

    def test_missing_or_bad_deadline_is_not_expired(self):
        self.assertFalse(signal_expired({}))
        self.assertIsNone(seconds_until_expiry({"expires_at": "no-es-fecha"}))
        self.assertFalse(signal_expired({"expires_at": "no-es-fecha"}))


if __name__ == "__main__":
    unittest.main()
