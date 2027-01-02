"""Medición sin compras, deduplicación persistente e informe sin sesgo de cooldown."""
import sys
import http.client
import json
import os
import time
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from modules.compatibility_audit import CompatibilityAudit, compatibility_report
from modules.avisador import Journal
from modules.avisador_push import PushDevices, TTL_SECONDS
from modules.radar_state import RadarState
from modules.web_dashboard import DashboardServer
from modules.deriv_executor import DerivExecutor
from modules.deriv_signal_mapper import SignalMapper
from scripts.run_deriv_radar import scan_once, _load_symbols, _volatility_mapper
from modules.direction_audit import DirectionAudit, direction_report, first_touch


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
                                 loop=None, manager=None, journal=Journal(self.path),
                                 push_devices=PushDevices(self.path))
        self.assertTrue(server.start())
        self.addCleanup(server.stop)
        web, phone = [server.authenticate("admin", "fixture") for _ in range(2)]

        def request(session, body=None, header=True, query="", route="/api/avisador"):
            conn = http.client.HTTPConnection(server.host, server.port, timeout=3)
            headers = {"Cookie": f"ranpros_session={session}"}
            if header:
                headers["X-Requested-With"] = "ranpros-dashboard"
            conn.request("GET" if body is None else "POST", route+query,
                         None if body is None else json.dumps(body), headers)
            response = conn.getresponse()
            data = json.loads(response.read())
            conn.close()
            return response.status, data

        self.assertEqual(request(None)[0], 401)
        self.assertEqual(request(None, query="?view=shadow")[0], 401)
        self.assertEqual(request(web, query="?view=shadow")[0], 503)
        shadow = Mock()
        shadow.page.return_value = {"items": [{"action": "ABSTAIN"}], "next": None}
        server.volatility_shadow = shadow
        query = urlencode(dict(view="shadow", before=50, symbol="Volatility 100 Index"))
        simulation = request(phone, query="?"+query)[1]
        self.assertEqual(simulation["items"][0]["action"], "ABSTAIN")
        shadow.page.assert_called_once_with("DOT1", 50, symbol="Volatility 100 Index")
        self.assertIn("Volatility 100 Index", simulation["symbols"])
        self.assertIn("Volatility 100 (1s) Index", simulation["symbols"])
        self.assertEqual(request(web, query="?symbol=Volatility+100+Index")[1]["items"], [])
        self.assertEqual(request(phone, query="?symbol=Crash+500+Index")[1]["items"][0]["symbol"],
                         "Crash 500 Index")
        self.assertEqual(request(web, query="?symbol=unknown")[0], 400)
        self.assertEqual(request(None, query="?view=paths")[0], 401)
        self.assertEqual(request(web, query="?view=paths")[0], 503)
        forecast = Mock()
        forecast.page.return_value = {"items": [], "next": None}
        server.path_audit = forecast
        self.assertEqual(request(web, query="?view=paths&symbol=Crash+500+Index")[0], 200)
        forecast.page.assert_called_once_with("DOT1", None, symbol="Crash 500 Index")
        push_route = "/api/avisador/push"
        registration = dict(installation="a"*32, enabled=True, confidence_only=False, token="a"*80)
        self.assertEqual(request(None, registration, route=push_route)[0], 401)
        self.assertEqual(request(phone, registration, False, route=push_route)[0], 403)
        self.assertTrue(request(phone, registration, route=push_route)[1]["enabled"])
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
        direct = request(phone, query="?" + urlencode({"signal": json.dumps(row["key"])}))
        self.assertEqual(direct[1]["item"], saved)
        self.assertEqual((saved["revision"], saved["result"], saved["touched"]), (1, "win", "no"))
        self.assertFalse(server.journal.page("DOT2")["items"])
        self.assertEqual(request(web, dict(change, revision=1, decision="skipped",
                                          entry=None, result=None, touched=None))[0], 200)
        self.assertEqual(request(phone)[1]["items"][0]["decision"], "skipped")
        self.assertEqual(compatibility_report(self.path)[0]["compatible"], 1)
        self.executor.execute.assert_not_awaited()

    async def test_push_only_new_compatible_with_optional_confidence_filter(self):
        await self.observe()
        devices = PushDevices(self.path)
        default = dict(installation="a"*32, enabled=True, confidence_only=False, token="a"*80)
        strict = dict(installation="b"*32, enabled=True, confidence_only=True, token="b"*80)
        for device in (default, strict):
            self.assertTrue(devices.settings("DOT1", device)["enabled"])
        send = Mock(return_value=True)
        devices.dispatch(send, "DOT1")
        send.assert_not_called()

        for confidence, compatible in [("HIGH", False), ("LOW", True), ("MEDIUM", True)]:
            self.sig.update(confidence=confidence, signal_bar_time=self.sig["signal_bar_time"]+60)
            self.executor.validate_server_limits.return_value = dict(ok=compatible, verified=True)
            await self.observe()
        devices.dispatch(send, "DOT2")
        send.assert_not_called()
        devices.dispatch(send, "DOT1")
        self.assertCountEqual([call.args[0] for call in send.call_args_list],
                              [default["token"], default["token"], strict["token"]])
        for call in send.call_args_list:
            _, key, _, _, _, ttl = call.args
            self.assertEqual(Journal(self.path).signal("DOT1", json.loads(key))["outcome"], "compatible")
            self.assertTrue(0 < ttl <= TTL_SECONDS)
        devices = PushDevices(self.path)
        send.reset_mock()
        devices.dispatch(send, "DOT1")
        send.assert_not_called()

        devices.settings("DOT1", dict(default, enabled=False, token=None))
        self.sig["signal_bar_time"] += 60
        await self.observe()
        devices.dispatch(send, "DOT1", now=time.time()+TTL_SECONDS+1)
        send.assert_not_called()
        send.return_value = False
        devices.dispatch(send, "DOT1")
        self.assertEqual(send.call_args.args[0], strict["token"])
        self.assertFalse(devices.settings("DOT1", {"installation": strict["installation"]})["enabled"])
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

    async def test_exact_symbol_before_pagination_and_in_journal(self):
        journal = Journal(self.path)
        standard, fast = "Volatility 100 Index", "Volatility 100 (1s) Index"
        for i in range(31):
            for symbol in (standard, fast):
                self.sig.update(symbol=symbol, signal_bar_time=(i+1)*60)
                await self.observe()
        first = journal.page("DOT1", "compatible", symbol=standard)
        self.assertEqual([r["key"][-1] for r in first["items"]], list(range(1860, 60, -60)))
        self.assertEqual({r["symbol"] for r in first["items"]}, {standard})
        second = journal.page("DOT1", "compatible", before=first["next"], symbol=standard)
        self.assertIsNone(second["next"])
        self.assertEqual(len(second["items"]), 1)
        row = second["items"][0]
        journal.save("DOT1", dict(key=row["key"], revision=0, decision="taken",
                                  entry=None, result=None, touched=None))
        for view in ("journal", "open"):
            self.assertEqual(journal.page("DOT1", view, symbol=standard)["items"][0]["key"], row["key"])
            self.assertFalse(journal.page("DOT1", view, symbol=fast)["items"])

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

    async def test_volatility_only_demo_audit_and_multiplier_per_side(self):
        with patch.dict(os.environ, {"RADAR_SYMBOLS": "VOLATILITY"}):
            self.assertFalse(_load_symbols(self.mapper))
            self.assertEqual(len(_load_symbols(self.mapper, demo_audit=True)), 13)
        with patch.dict(os.environ, {"RADAR_SYMBOLS": "R_50,1HZ15V"}):
            symbols = _load_symbols(self.mapper, demo_audit=True)
        self.assertEqual([s["symbol"] for s in symbols],
                         ["Volatility 50 Index", "Volatility 15 (1s) Index"])
        self.connector.contracts_for = AsyncMock(return_value=[
            {"contract_type": "MULTUP", "multiplier_range": [200, 80]},
            {"contract_type": "MULTDOWN", "multiplier_range": [40, 100]}])
        self.sig.update(symbol=symbols[0]["symbol"], experiment="volatility")
        self.assertIsNone(self.mapper.map_signal(self.sig))
        self.connector.get_candles = AsyncMock(return_value=[])
        self.connector.get_tick = AsyncMock(return_value={"quote": 3000})
        with patch("scripts.run_deriv_radar.candles_from_deriv", return_value=[{"time": 120}]), \
             patch("scripts.run_deriv_radar.evaluate_symbol", return_value={
                 "signal": self.sig, "probability": .6}):
            for env, audit in [("real", self.audit), ("demo", None), ("demo", self.audit)]:
                self.connector.environment = env
                await scan_once(self.connector, self.executor, self.mapper, None, symbols[:1],
                    execute_enabled=True, manual_execution_enabled=True, risk_amount=50,
                    history_bars=700, cooldown_seconds=300, max_open_contracts=1,
                    last_bar_by_symbol={}, last_signal_by_symbol={}, now=180,
                    compatibility_audit=audit)
        self.connector.get_candles.assert_awaited_once()
        self.executor.execute.assert_not_awaited()
        self.connector.proposal.assert_awaited_once()
        proposal = self.connector.proposal.await_args.args[0]
        self.assertEqual(proposal["contract_type"], "MULTUP")
        self.assertEqual(proposal["multiplier"], 80)
        self.assertIn("limit_order", proposal)
        self.assertEqual(self.mapper.multiplier, 100)
        sell = await _volatility_mapper(self.connector, self.mapper, symbols[0], "SELL")
        self.assertEqual(sell.multiplier, 40)
        self.connector.contracts_for.assert_awaited_once()
        self.connector.contracts_for.return_value = []
        self.assertIsNone(await _volatility_mapper(self.connector, self.mapper, symbols[1], "BUY"))
        item = Journal(self.path).page("DOT1", "volatility")["items"][0]
        self.assertEqual(item["experiment"], "volatility")
        self.assertFalse(Journal(self.path).page("DOT1", "boom_crash")["items"])
        self.assertFalse((await DerivExecutor(self.connector).execute(
            SimpleNamespace(symbol="R_50")))["success"])

    async def test_zero_wick_and_low_cannot_reach_automatic_execution(self):
        self.connector.get_candles = AsyncMock(return_value=[])
        self.connector.get_tick = AsyncMock(return_value={"quote": 3000})
        for changes in (dict(experiment="zero_wick"), dict(confidence="LOW")):
            with patch("scripts.run_deriv_radar.candles_from_deriv", return_value=[{"time": 120}]), \
                 patch("scripts.run_deriv_radar.evaluate_symbol", return_value={
                     "signal": dict(self.sig, **changes), "probability": .6}):
                result = await scan_once(self.connector, self.executor, self.mapper, None,
                    [{"symbol": self.sig["symbol"], "body_atr_threshold": .2}],
                    execute_enabled=True, risk_amount=50, history_bars=700,
                    cooldown_seconds=300, max_open_contracts=10,
                    last_bar_by_symbol={}, last_signal_by_symbol={}, now=180)
                self.assertEqual(result["reasons"], {"observation_only": 1})
        self.executor.execute.assert_not_awaited()
        self.executor.validate_server_limits.assert_not_awaited()

    def test_paired_audit_waits_for_full_future_and_keeps_rejected_candidates(self):
        trial = DirectionAudit(self.path)
        model = SimpleNamespace(artifact_sha256="abc", rr=1.5, horizon_bars=2)
        d = dict(reason="below_threshold", signal=None, probability=.2,
                 risk_dist_atr=0, atr=2, direction="BUY")
        candles = [dict(time=60, open=100, high=105, low=90)]
        trial.record("DOT1", "Crash 500 Index", candles, d, model, .5)
        candles.append(dict(time=120, open=100, high=100.5, low=98))
        trial.record("DOT1", "Crash 500 Index", candles, {}, model, .5)
        self.assertEqual(direction_report(self.path, 0)[0]["BUY"], {"pending": 1})
        candles.append(dict(time=180, open=100, high=105, low=90))
        DirectionAudit(self.path).record("DOT1", "Crash 500 Index", candles, {}, model, .5)
        report = direction_report(self.path, 0)[0]
        self.assertFalse(report["selected"])
        self.assertEqual(report["BUY"], {"sl": 1})
        self.assertEqual(report["SELL"], {"tp": 1})
        self.assertFalse(compatibility_report(self.path))
        self.assertEqual(first_touch(candles, 1, 1, 1.5), "ambiguous")
        self.assertEqual(first_touch([dict(open=100, high=100, low=100),
                                      dict(open=103, high=104, low=90)], 1, 1, 1.5), "tp")
