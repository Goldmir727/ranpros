"""Tests de la tecla 'a' (auto-trade en consola) y su filtro de confianza."""
import io
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest import mock

from ui.console_ui import ConsoleUI


class FakeConfig:
    def __init__(self, require_confirmation=True):
        self._values = {"execution.require_confirmation": require_confirmation}

    def get(self, path, default=None):
        return self._values.get(path, default)


class FakeConnector:
    def __init__(self, ok=True, reason="cuenta 6415180 (Deriv-Demo), trade_allowed=True"):
        self._ok = ok
        self._reason = reason
        self.calls = 0

    def trading_enabled(self):
        self.calls += 1
        return self._ok, self._reason


class FakeExecutor:
    def __init__(self, connector):
        self.mt5 = connector
        self.executed = []
        self.rejected = []
        self.expired = []

    def execute(self, signal, volume=None):
        self.executed.append(signal["id"])
        return {"success": True, "ticket": 11, "volume": 0.2}

    def reject_signal(self, sid):
        self.rejected.append(sid)

    def expire_signal(self, sid):
        self.expired.append(sid)


def make_ui(require_confirmation=True, connector=None):
    connector = connector or FakeConnector()
    executor = FakeExecutor(connector)
    ui = ConsoleUI(FakeConfig(require_confirmation), None, executor,
                   None, None, None, None, None)
    return ui, executor, connector


def make_signal(confidence="MEDIUM", expires_offset=60):
    return {
        "id": 10, "symbol": "Crash 500 Index", "direction": "BUY",
        "probability": 55.0, "confidence": confidence,
        "suggested_price": 3000.0, "sl": 2998.0, "tp": 3003.0,
        "risk_percent": 0.5, "rr_ratio": 1.5, "event_type": "SPIKE",
        "body_atr_ratio": 0.3, "body_ratio": 0.5, "remaining_room_atr": 0.1,
        "upper_shadow_atr": 0.0,
        "expires_at": (datetime.now(timezone.utc)
                       + timedelta(seconds=expires_offset)).isoformat(),
    }


class AutoTradeToggleTests(unittest.TestCase):
    def test_first_press_only_arms(self):
        ui, _, connector = make_ui()
        with mock.patch("ui.console_ui.time.time", return_value=1000.0):
            out = io.StringIO()
            with redirect_stdout(out):
                ui._toggle_auto_trade()
        self.assertTrue(ui._require_confirmation)
        self.assertEqual(connector.calls, 0)
        self.assertIn("ARMADO", out.getvalue())

    def test_second_press_within_window_activates(self):
        ui, _, connector = make_ui()
        with mock.patch("ui.console_ui.time.time", side_effect=[1000.0, 1005.0]):
            out = io.StringIO()
            with redirect_stdout(out):
                ui._toggle_auto_trade()
                ui._toggle_auto_trade()
        self.assertFalse(ui._require_confirmation)
        self.assertEqual(connector.calls, 1)
        self.assertIn("AUTO-TRADE ACTIVADO", out.getvalue())

    def test_second_press_after_window_rearms_instead_of_activating(self):
        ui, _, connector = make_ui()
        with mock.patch("ui.console_ui.time.time", side_effect=[1000.0, 1020.0]):
            with redirect_stdout(io.StringIO()):
                ui._toggle_auto_trade()
                ui._toggle_auto_trade()
        self.assertTrue(ui._require_confirmation)
        self.assertEqual(connector.calls, 0)

    def test_preflight_failure_keeps_manual_mode(self):
        ui, _, connector = make_ui(connector=FakeConnector(
            ok=False, reason="AutoTrading (Algo Trading) está desactivado"))
        with mock.patch("ui.console_ui.time.time", side_effect=[1000.0, 1002.0]):
            out = io.StringIO()
            with redirect_stdout(out):
                ui._toggle_auto_trade()
                ui._toggle_auto_trade()
        self.assertTrue(ui._require_confirmation)
        self.assertEqual(connector.calls, 1)
        self.assertIn("No se activa", out.getvalue())

    def test_missing_checker_keeps_manual_mode(self):
        ui, executor, _ = make_ui()
        executor.mt5 = object()
        with mock.patch("ui.console_ui.time.time", side_effect=[1000.0, 1002.0]):
            out = io.StringIO()
            with redirect_stdout(out):
                ui._toggle_auto_trade()
                ui._toggle_auto_trade()
        self.assertTrue(ui._require_confirmation)
        self.assertIn("No se activa", out.getvalue())

    def test_press_when_active_deactivates(self):
        ui, _, _ = make_ui(require_confirmation=False)
        out = io.StringIO()
        with redirect_stdout(out):
            ui._toggle_auto_trade()
        self.assertTrue(ui._require_confirmation)
        self.assertIn("DESACTIVADO", out.getvalue())

    def test_command_a_routes_to_toggle(self):
        ui, _, _ = make_ui()
        with mock.patch.object(ui, "_toggle_auto_trade") as toggle:
            ui._handle_command("a")
        toggle.assert_called_once()

    def test_help_lists_a(self):
        ui, _, _ = make_ui()
        out = io.StringIO()
        with redirect_stdout(out):
            ui._show_help()
        self.assertIn("AUTO-TRADE", out.getvalue())


class AutoModeConfidenceFilterTests(unittest.TestCase):
    def test_auto_mode_executes_medium_without_prompt(self):
        ui, executor, _ = make_ui(require_confirmation=False)
        with redirect_stdout(io.StringIO()):
            ui._execute_or_reject(make_signal("MEDIUM"))
        self.assertEqual(executor.executed, [10])
        self.assertEqual(executor.rejected, [])

    def test_auto_mode_rejects_low_confidence(self):
        ui, executor, _ = make_ui(require_confirmation=False)
        with redirect_stdout(io.StringIO()):
            ui._execute_or_reject(make_signal("LOW"))
        self.assertEqual(executor.executed, [])
        self.assertEqual(executor.rejected, [10])

    def test_manual_mode_still_prompts_on_medium(self):
        ui, executor, _ = make_ui(require_confirmation=True)
        with mock.patch.object(ui, "_read_confirmation", return_value="n") as ask:
            with redirect_stdout(io.StringIO()):
                ui._execute_or_reject(make_signal("MEDIUM"))
        ask.assert_called_once()
        self.assertEqual(executor.executed, [])
        self.assertEqual(executor.rejected, [10])

    def test_expired_signal_is_not_prompted(self):
        ui, executor, _ = make_ui(require_confirmation=True)
        with mock.patch.object(ui, "_read_confirmation") as ask:
            with redirect_stdout(io.StringIO()):
                ui._execute_or_reject(make_signal("MEDIUM", expires_offset=-5))
        ask.assert_not_called()
        self.assertEqual(executor.expired, [10])
        self.assertEqual(executor.executed, [])


if __name__ == "__main__":
    unittest.main()
