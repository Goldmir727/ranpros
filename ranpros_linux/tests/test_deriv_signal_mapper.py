"""Tests unitarios de traducción señal -> contrato Deriv (sin red)."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from modules.deriv_signal_mapper import (  # noqa: E402
    DerivContract,
    SignalMapper,
    contract_to_log_line,
    estimated_loss_at_stop,
)


def _buysignal(**overrides):
    sig = {
        "symbol": "Crash 500 Index",
        "direction": "BUY",
        "suggested_price": 3000.0,
        "sl": 2970.0,
        "tp": 3060.0,
        "probability": 0.4,
        "risk_amount": 10.0,
        "horizon": 15,
    }
    sig.update(overrides)
    return sig


class SignalMapperTests(unittest.TestCase):
    def setUp(self):
        self.mapper = SignalMapper()

    def test_symbol_map_and_multiplier_contract(self):
        c = self.mapper.map_signal(_buysignal())
        self.assertIsNotNone(c)
        self.assertEqual(c.symbol, "CRASH500")
        self.assertEqual(c.contract_type, "multup")
        self.assertEqual(c.multiplier, 100)

    def test_sell_maps_multdown(self):
        c = self.mapper.map_signal(_buysignal(direction="SELL", sl=3060.0, tp=2940.0))
        self.assertIsNotNone(c)
        self.assertEqual(c.contract_type, "multdown")

    def test_symbol_300_maps_to_n(self):
        self.assertEqual(self.mapper.symbol_to_deriv("Crash 300 Index"), "CRASH300N")
        self.assertEqual(self.mapper.symbol_to_deriv("Boom 300 Index"), "BOOM300N")

    def test_low_probability_rejected(self):
        self.assertIsNone(self.mapper.map_signal(_buysignal(probability=0.28)))

    def test_threshold_accepted(self):
        self.assertIsNotNone(self.mapper.map_signal(_buysignal(probability=0.29)))

    def test_invalid_geometry_rejected(self):
        self.assertIsNone(self.mapper.map_signal(_buysignal(sl=3010.0)))  # sl > entry
        self.assertIsNone(self.mapper.map_signal(_buysignal(tp=2990.0)))  # tp < entry
        self.assertIsNone(self.mapper.map_signal(_buysignal(symbol="Desconocido")))
        self.assertIsNone(self.mapper.map_signal(_buysignal(direction="HOLD")))

    def test_stake_sizing_multiplier(self):
        # risk_per_stake = 100 * 30 / 3000 = 1.0 -> stake = risk_amount
        self.assertAlmostEqual(
            self.mapper.size_stake(10.0, 3000.0, 30.0, is_multiplier=True), 10.0
        )

    def test_stake_sizing_multiplier_tiny_sl(self):
        # sl de 0.169 pts sobre 3027.5 con mult 100: stake necesario >> max -> cap 100
        self.assertEqual(
            self.mapper.size_stake(50.0, 3027.503, 0.169, is_multiplier=True), 100.0
        )

    def test_stake_sizing_minimum_one_dollar(self):
        self.assertEqual(
            self.mapper.size_stake(0.1, 3000.0, 3000.0, is_multiplier=True), 1.0
        )

    def test_stake_sizing_binary_max_loss_is_stake(self):
        self.assertEqual(
            self.mapper.size_stake(25.0, 3000.0, 30.0, is_multiplier=False), 25.0
        )

    def test_to_api_dict_multiplier_has_no_duration(self):
        c = self.mapper.map_signal(_buysignal())
        api = c.to_api_dict()
        self.assertEqual(api["contract_type"], "MULTUP")
        self.assertEqual(api["underlying_symbol"], "CRASH500")
        self.assertEqual(api["basis"], "stake")
        self.assertEqual(api["currency"], "USD")
        self.assertEqual(api["multiplier"], 100)
        self.assertNotIn("duration", api)
        self.assertNotIn("duration_unit", api)

    def test_to_api_dict_binary_has_duration(self):
        c = DerivContract(
            symbol="R_100",
            contract_type="call",
            amount=10.0,
            duration=900,
            duration_unit="s",
            barrier=100.0,
            stop_barrier=99.0,
            target_barrier=102.0,
            entry_spot=100.0,
            risk_amount=10.0,
            probability=0.5,
            created_at="2026-01-01T00:00:00+00:00",
        )
        api = c.to_api_dict()
        self.assertEqual(api["contract_type"], "CALL")
        self.assertEqual(api["duration"], 900)
        self.assertEqual(api["duration_unit"], "s")
        self.assertNotIn("multiplier", api)

    def test_estimated_loss_at_stop(self):
        c = self.mapper.map_signal(_buysignal())
        # stake 10 * 100 * (30/3000) = 10 USD
        self.assertAlmostEqual(estimated_loss_at_stop(c), 10.0, places=2)
        self.assertIn("mult=100x", contract_to_log_line(c))


class _FakeWS:
    def __init__(self, messages):
        self._messages = list(messages)
        self.sent = []

    async def send(self, payload):
        self.sent.append(payload)

    async def recv(self):
        return self._messages.pop(0)


class ConnectorCallTests(unittest.IsolatedAsyncioTestCase):
    async def test_call_ignores_unrelated_stream_messages(self):
        from modules.deriv_connector import DerivConnector

        conn = DerivConnector()
        conn._websocket = _FakeWS(
            [
                '{"msg_type":"tick","tick":{"quote":1}}',
                '{"msg_type":"ping","req_id":1,"ping":"pong"}',
            ]
        )
        resp = await conn._call({"ping": 1})
        self.assertEqual(resp["ping"], "pong")

    async def test_resolve_account_prefers_environment(self):
        from modules.deriv_connector import DerivConnector

        conn = DerivConnector()

        async def fake_accounts(token):
            return [
                {"account_id": "REAL1", "account_type": "real", "status": "active"},
                {"account_id": "DEMO1", "account_type": "demo", "status": "active"},
            ]

        conn.get_accounts = fake_accounts  # type: ignore[method-assign]
        self.assertEqual(await conn.resolve_account("t", "demo"), "DEMO1")
        self.assertEqual(await conn.resolve_account("t", "real"), "REAL1")

    async def test_app_id_es_string_y_se_envia_en_cabecera(self):
        import modules.deriv_connector as dc

        default_conn = dc.DerivConnector()
        self.assertIsInstance(default_conn.app_id, str)
        self.assertEqual(default_conn.app_id, dc.DEFAULT_APP_ID)
        self.assertNotEqual(default_conn.app_id, "1089")

        captured: dict[str, object] = {}

        def fake_get_json(url, headers):
            captured["url"] = url
            captured["headers"] = headers
            return {"data": []}

        original = dc._get_json
        dc._get_json = fake_get_json  # type: ignore[assignment]
        try:
            conn = dc.DerivConnector(app_id="  miApp123  ")
            await conn.get_accounts("tok-secreto")
        finally:
            dc._get_json = original  # type: ignore[assignment]

        headers = captured["headers"]
        self.assertEqual(conn.app_id, "miApp123")
        self.assertEqual(headers["Deriv-App-ID"], "miApp123")  # type: ignore[index]
        self.assertEqual(headers["Authorization"], "Bearer tok-secreto")  # type: ignore[index]


if __name__ == "__main__":
    unittest.main()
