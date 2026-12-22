"""Medición sin compras, deduplicación persistente e informe sin sesgo de cooldown."""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from modules.compatibility_audit import CompatibilityAudit, compatibility_report
from modules.deriv_executor import DerivExecutor
from modules.deriv_signal_mapper import SignalMapper
from scripts.run_deriv_radar import scan_once


def signal():
    return dict(symbol="Crash 500 Index", direction="BUY", suggested_price=3000,
        sl=2995, tp=3007.5, probability=.6, risk_amount=50,
        model_sha256="abc", model_version="m1", signal_bar_time=120,
        confidence="MEDIUM", body_atr_ratio=.5, sl_source="atr_fallback",
        effective_risk_dist_atr=.5)


class AuditTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "audit.sqlite3"
        self.audit = CompatibilityAudit(self.path)
        self.mapper = SignalMapper()
        self.sig = signal()
        self.contract = self.mapper.map_signal(self.sig)
        self.connector = SimpleNamespace(account_id="DOT1", environment="demo", is_connected=True,
            proposal=AsyncMock(return_value={"id": "proposal"}))
        self.executor = SimpleNamespace(validate_server_limits=AsyncMock(
            return_value=dict(ok=True, verified=True)), execute=AsyncMock(),
            list_active=lambda: [{"cid": "already-open"}])

    async def observe(self):
        return await self.audit.observe(self.sig, self.contract, self.connector,
                                        self.executor, "demo")

    async def test_compatible_and_persistent_deduplication(self):
        self.assertEqual(await self.observe(), "compatible")
        self.audit = CompatibilityAudit(self.path)
        self.assertIsNone(await self.observe())
        self.connector.proposal.assert_awaited_once()
        self.executor.execute.assert_not_awaited()

    async def test_denominator_excludes_unknown_and_groups_accounts(self):
        await self.observe()
        self.sig["signal_bar_time"] += 60
        self.executor.validate_server_limits.return_value = dict(ok=False, verified=True)
        self.assertEqual(await self.observe(), "incompatible")
        self.sig["signal_bar_time"] += 60
        self.executor.validate_server_limits.side_effect = TimeoutError()
        self.assertEqual(await self.observe(), "unverifiable")
        report = compatibility_report(self.path)[0]
        self.assertEqual(report["compatibility_pct"], 50)
        self.assertEqual(report["unverifiable"], 1)
        self.connector.account_id = "DOT2"
        await self.observe()
        self.assertEqual(len(compatibility_report(self.path)), 2)
        self.assertIsNone(compatibility_report(self.path, account="DOT2")[0]["compatibility_pct"])

    async def test_full_proposal_failure_is_not_compatible(self):
        self.connector.proposal.return_value = None
        self.assertEqual(await self.observe(), "unverifiable")

    async def test_missing_minima_not_verified(self):
        self.connector.proposal.return_value = {"id": "p"}
        result = await DerivExecutor(self.connector).validate_server_limits(self.contract)
        self.assertFalse(result["verified"])
        self.assertFalse(result["ok"])

    async def test_scan_measures_despite_cooldown_and_never_executes(self):
        self.connector.get_candles = AsyncMock(return_value=[])
        self.connector.get_tick = AsyncMock(return_value={"quote": 3000})
        with patch("scripts.run_deriv_radar.candles_from_deriv", return_value=[{"time": 120}]), \
             patch("scripts.run_deriv_radar.evaluate_symbol", return_value={
                 "signal": self.sig, "probability": .6}):
            result = await scan_once(self.connector, self.executor, self.mapper, None,
                [{"symbol": self.sig["symbol"], "body_atr_threshold": .2}],
                execute_enabled=True, manual_execution_enabled=True, risk_amount=50,
                history_bars=700, cooldown_seconds=300, max_open_contracts=1,
                last_bar_by_symbol={}, last_signal_by_symbol={self.sig["symbol"]: 180},
                now=180, compatibility_audit=self.audit)
        self.assertEqual(result["reasons"], {"compatible": 1})
        self.assertEqual(compatibility_report(self.path)[0]["verified"], 1)
        self.executor.execute.assert_not_awaited()
