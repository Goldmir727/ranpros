"""Medición sin compras, deduplicación persistente e informe sin sesgo de cooldown."""
import sys
import http.client
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from modules.compatibility_audit import CompatibilityAudit, compatibility_report
from modules.avisador import Journal
from modules.radar_state import RadarState
from modules.web_dashboard import DashboardServer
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

    async def test_journal_shared_sessions_and_restart(self):
        await self.observe()
        state = RadarState()
        state.set_connection(connected=True, mode="demo", account_id="DOT1", environment="demo")
        server = DashboardServer(host="127.0.0.1", port=0, password="fixture", state=state,
                                 loop=None, manager=None, journal=Journal(self.path))
        self.assertTrue(server.start())
        self.addCleanup(server.stop)
        web, phone = [server.authenticate("admin", "fixture") for _ in range(2)]

        def request(session, body=None, header=True, query=""):
            conn = http.client.HTTPConnection(server.host, server.port, timeout=3)
            headers = {"Cookie": f"ranpros_session={session}"}
            if header:
                headers["X-Requested-With"] = "ranpros-dashboard"
            conn.request("GET" if body is None else "POST", "/api/avisador"+query,
                         None if body is None else json.dumps(body), headers)
            response = conn.getresponse()
            data = json.loads(response.read())
            conn.close()
            return response.status, data

        self.assertEqual(request(None)[0], 401)
        row = request(web)[1]["items"][0]
        self.assertIsNone(row["decision"])
        self.assertEqual(row["contract"], "MULTUP")
        change = dict(key=row["key"], revision=0, decision="taken", entry=3001.2,
                      result="win", touched="no")
        self.assertEqual(request(phone, change, False)[0], 403)
        for bad in (dict(entry=True), dict(entry=-1), dict(entry=float("nan")),
                    dict(decision="skipped"), dict(result="sold"), dict(touched=True),
                    dict(key=["DOT2", *row["key"][1:]]), dict(buy=True)):
            self.assertEqual(request(phone, {**change, **bad})[0], 400)
        self.assertEqual(request(phone, change)[0], 200)
        self.assertEqual(request(web, change)[0], 409)
        server.journal = Journal(self.path)
        saved = request(web, query="?view=journal")[1]["items"][0]
        self.assertEqual((saved["revision"], saved["result"], saved["touched"]), (1, "win", "no"))
        self.assertFalse(server.journal.page("DOT2")["items"])
        self.assertEqual(request(web, dict(change, revision=1, decision="skipped",
                                          entry=None, result=None, touched=None))[0], 200)
        self.assertEqual(request(phone)[1]["items"][0]["decision"], "skipped")
        self.assertEqual(compatibility_report(self.path)[0]["compatible"], 1)
        self.executor.execute.assert_not_awaited()

    async def test_pages_and_filters(self):
        journal = Journal(self.path)
        for _ in range(31):
            self.sig["signal_bar_time"] += 60
            await self.observe()
        first = journal.page("DOT1")
        second = journal.page("DOT1", before=first["next"])
        self.assertEqual(len(first["items"]), 30)
        self.assertEqual(len(second["items"]), 1)
        row = second["items"][0]
        journal.save("DOT1", dict(key=row["key"], revision=0, decision="taken",
                                  entry=None, result=None, touched="unknown"))
        self.assertEqual(journal.page("DOT1", "open")["items"][0]["key"], row["key"])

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
