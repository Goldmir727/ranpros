"""Tests unitarios del estado del radar, confirmación manual y dashboard web."""
from __future__ import annotations

import asyncio
import dataclasses
import http.client
import json
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from modules.deriv_signal_mapper import SignalMapper  # noqa: E402
from modules.manual_execution import (  # noqa: E402
    ManualExecutionManager,
    contract_from_dict,
)
from modules.radar_state import RadarState  # noqa: E402
from modules.web_dashboard import DashboardServer  # noqa: E402


def _contract_dict(**overrides):
    mapper = SignalMapper()
    signal = {
        "symbol": "Crash 500 Index",
        "direction": "BUY",
        "suggested_price": 3000.0,
        "sl": 2995.0,
        "tp": 3007.5,
        "probability": 0.55,
        "risk_amount": 10.0,
        "horizon": 60,
    }
    signal.update(overrides)
    contract = mapper.map_signal(signal)
    assert contract is not None
    return dataclasses.asdict(contract)


def _signal_record(contract: dict, **overrides) -> dict:
    rec = {
        "symbol": "Crash 500 Index",
        "deriv_symbol": "CRASH500",
        "direction": "BUY",
        "probability": 0.55,
        "confidence": "MEDIUM",
        "contract": contract,
    }
    rec.update(overrides)
    return rec


class FakeExecutor:
    def __init__(self, result=None):
        self.result = result or {"success": True, "contract_id": "C-1", "price": 10.0}
        self.executed = []
        self.active = []

    async def execute(self, contract):
        self.executed.append(contract)
        if self.result.get("success"):
            self.active.append({"cid": self.result.get("contract_id", "C-1")})
        return dict(self.result)

    def list_active(self):
        return list(self.active)


class FakeConnector:
    def __init__(self, account_id="DOT123"):
        self.account_id = account_id
        self.balance_calls = 0

    async def balance(self):
        self.balance_calls += 1
        return 10000.0


class RadarStateTests(unittest.TestCase):
    def test_pending_signal_claim_once(self):
        st = RadarState()
        sig = st.add_signal(_signal_record(_contract_dict(), status="pending"))
        claimed, err = st.claim_pending(sig["id"])
        self.assertIsNone(err)
        self.assertEqual(claimed["status"], "executing")
        again, err2 = st.claim_pending(sig["id"])
        self.assertIsNone(again)
        self.assertIn("executing", err2)

    def test_pending_signal_expires(self):
        st = RadarState()
        sig = st.add_signal(_signal_record(
            _contract_dict(), status="pending", expires_at_ts=time.time() - 1
        ))
        claimed, err = st.claim_pending(sig["id"])
        self.assertIsNone(claimed)
        self.assertIn("expired", err)
        snap = st.snapshot()
        self.assertEqual(snap["pending_count"], 0)
        self.assertEqual(snap["signals"][0]["status"], "expired")

    def test_reject_and_finish(self):
        st = RadarState()
        sig = st.add_signal(_signal_record(_contract_dict(), status="pending"))
        rejected, err = st.reject_signal(sig["id"])
        self.assertIsNone(err)
        self.assertEqual(rejected["status"], "rejected")
        again, err2 = st.reject_signal(sig["id"])
        self.assertIsNone(again)
        self.assertIn("rejected", err2)

        sig2 = st.add_signal(_signal_record(_contract_dict(), status="pending"))
        st.claim_pending(sig2["id"])
        done = st.finish_signal(sig2["id"], "executed", result={"contract_id": "X"}, detail="ok")
        self.assertEqual(done["status"], "executed")
        self.assertEqual(done["result"]["contract_id"], "X")

    def test_revert_to_pending(self):
        st = RadarState()
        sig = st.add_signal(_signal_record(_contract_dict(), status="pending"))
        st.claim_pending(sig["id"])
        st.revert_to_pending(sig["id"], "reintento")
        got = st.get_signal(sig["id"])
        self.assertEqual(got["status"], "pending")
        self.assertEqual(got["status_detail"], "reintento")

    def test_configure_and_snapshot_isolated(self):
        st = RadarState()
        st.configure(model={"version": "m"}, symbols=[{"symbol": "A"}], config={"x": 1})
        st.set_connection(connected=True, mode="demo", account_id="DOT1", environment="demo", balance=50)
        st.record_scan(
            result={"evaluated": 2, "signals": 1, "max_probability": 0.6, "reasons": {"below_threshold": 1}},
            details=[{"symbol": "A", "probability": 0.6}],
            duration_ms=12.34,
        )
        snap = st.snapshot()
        snap["model"]["version"] = "mutado"
        self.assertEqual(st.snapshot()["model"]["version"], "m")
        self.assertEqual(snap["last_scan"]["evaluated"], 2)
        self.assertEqual(snap["connection"]["balance"], 50.0)

    def test_contract_from_dict_roundtrip(self):
        data = _contract_dict()
        contract = contract_from_dict(data)
        self.assertEqual(contract.symbol, "CRASH500")
        self.assertEqual(contract.contract_type, "multup")
        with self.assertRaises(ValueError):
            contract_from_dict({"symbol": "X"})
        with self.assertRaises(ValueError):
            contract_from_dict("no-es-dict")  # type: ignore[arg-type]


class ManualExecutionTests(unittest.IsolatedAsyncioTestCase):
    def _manager(self, **overrides):
        st = RadarState()
        self.state = st
        executor = overrides.pop("executor", FakeExecutor())
        connector = overrides.pop("connector", FakeConnector())
        params = dict(
            state=st,
            executor=executor,
            connector=connector,
            environment="demo",
            enabled=True,
            allow_real=False,
            max_open_contracts=1,
        )
        params.update(overrides)
        self.executor = executor
        self.connector = connector
        return ManualExecutionManager(**params)

    async def test_disabled_rejects(self):
        mgr = self._manager(enabled=False)
        sig = self.state.add_signal(_signal_record(_contract_dict(), status="pending"))
        res = await mgr.confirm(sig["id"])
        self.assertFalse(res["ok"])
        self.assertIn("deshabilitada", res["error"])
        self.assertEqual(self.state.get_signal(sig["id"])["status"], "pending")

    async def test_real_blocked_by_default(self):
        mgr = self._manager(environment="real", allow_real=False)
        sig = self.state.add_signal(_signal_record(_contract_dict(), status="pending"))
        res = await mgr.confirm(sig["id"])
        self.assertFalse(res["ok"])
        self.assertIn("real bloqueada", res["error"])
        self.assertEqual(self.state.get_signal(sig["id"])["status"], "pending")

    async def test_requires_authenticated_account(self):
        mgr = self._manager(connector=FakeConnector(account_id=None))
        sig = self.state.add_signal(_signal_record(_contract_dict(), status="pending"))
        res = await mgr.confirm(sig["id"])
        self.assertFalse(res["ok"])
        self.assertIn("Sin cuenta", res["error"])

    async def test_confirm_success_updates_state_and_balance(self):
        mgr = self._manager()
        sig = self.state.add_signal(_signal_record(_contract_dict(), status="pending"))
        res = await mgr.confirm(sig["id"])
        self.assertTrue(res["ok"])
        self.assertEqual(res["signal"]["status"], "executed")
        self.assertEqual(res["result"]["contract_id"], "C-1")
        self.assertEqual(len(self.executor.executed), 1)
        self.assertEqual(self.connector.balance_calls, 1)
        self.assertEqual(self.state.snapshot()["connection"]["balance"], 10000.0)
        self.assertEqual(len(self.state.snapshot()["active_contracts"]), 1)
        # Doble confirmación rechazada
        res2 = await mgr.confirm(sig["id"])
        self.assertFalse(res2["ok"])

    async def test_confirm_failure_marks_failed(self):
        executor = FakeExecutor(result={"success": False, "error": "server stop below minimum"})
        mgr = self._manager(executor=executor)
        sig = self.state.add_signal(_signal_record(_contract_dict(), status="pending"))
        res = await mgr.confirm(sig["id"])
        self.assertFalse(res["ok"])
        self.assertIn("below minimum", res["error"])
        got = self.state.get_signal(sig["id"])
        self.assertEqual(got["status"], "failed")
        self.assertIn("below minimum", got["status_detail"])

    async def test_max_open_contracts_respected(self):
        executor = FakeExecutor()
        executor.active = [{"cid": "OPEN-1"}]
        mgr = self._manager(executor=executor)
        sig = self.state.add_signal(_signal_record(_contract_dict(), status="pending"))
        res = await mgr.confirm(sig["id"])
        self.assertFalse(res["ok"])
        self.assertIn("Máximo de contratos", res["error"])
        self.assertEqual(self.state.get_signal(sig["id"])["status"], "pending")

    async def test_allow_real_explicit(self):
        mgr = self._manager(environment="real", allow_real=True)
        sig = self.state.add_signal(_signal_record(_contract_dict(), status="pending"))
        res = await mgr.confirm(sig["id"])
        self.assertTrue(res["ok"])

    async def test_reject(self):
        mgr = self._manager()
        sig = self.state.add_signal(_signal_record(_contract_dict(), status="pending"))
        res = mgr.reject(sig["id"])
        self.assertTrue(res["ok"])
        self.assertEqual(res["signal"]["status"], "rejected")
        self.assertFalse(mgr.reject(sig["id"])["ok"])


class DashboardServerTests(unittest.TestCase):
    def setUp(self):
        self.state = RadarState()
        self.state.configure(model={"version": "m1"}, symbols=[], config={})
        self.executor = FakeExecutor()
        self.connector = FakeConnector()
        self.manager = ManualExecutionManager(
            state=self.state,
            executor=self.executor,
            connector=self.connector,
            environment="demo",
            enabled=True,
            max_open_contracts=1,
        )
        self.loop = asyncio.new_event_loop()
        self.loop_thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.loop_thread.start()
        self.server = DashboardServer(
            state=self.state,
            manager=self.manager,
            loop=self.loop,
            host="127.0.0.1",
            port=0,
            username="admin",
            password="secreto-prueba",
            manual_execution_enabled=True,
            environment="demo",
            confirm_ttl_seconds=120,
        )
        self.assertTrue(self.server.start())
        self.port = self.server.port

    def tearDown(self):
        self.server.stop()
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.loop_thread.join(timeout=3)
        self.loop.close()

    def _request(self, method, path, body=None, headers=None, port=None):
        conn = http.client.HTTPConnection("127.0.0.1", port or self.port, timeout=10)
        hdrs = dict(headers or {})
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=payload, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        result = (resp.status, dict(resp.getheaders()), raw)
        conn.close()
        return result

    def _login(self):
        status, headers, raw = self._request(
            "POST", "/api/login", {"username": "admin", "password": "secreto-prueba"}
        )
        self.assertEqual(status, 200, raw)
        cookie = headers.get("Set-Cookie", "")
        self.assertIn("ranpros_session=", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        return cookie.split(";", 1)[0]

    def test_static_and_health_and_headers(self):
        status, headers, _ = self._request("GET", "/healthz")
        self.assertEqual(status, 200)
        status, headers, raw = self._request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("RanProS", raw.decode("utf-8"))
        self.assertIn("Content-Security-Policy", headers)
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        for path, ctype in (
            ("/static/styles.css", "text/css"),
            ("/static/app.js", "application/javascript"),
            ("/favicon.svg", "image/svg+xml"),
        ):
            st, hdrs, body = self._request("GET", path)
            self.assertEqual(st, 200, path)
            self.assertIn(ctype, hdrs.get("Content-Type", ""))
            self.assertTrue(body)
        status, _, _ = self._request("GET", "/../Dockerfile")
        self.assertEqual(status, 404)

    def test_state_requires_auth(self):
        status, _, raw = self._request("GET", "/api/state")
        self.assertEqual(status, 401)
        self.assertEqual(json.loads(raw)["error"], "auth_required")

    def test_login_bad_credentials(self):
        status, headers, raw = self._request(
            "POST", "/api/login", {"username": "admin", "password": "mala"}
        )
        self.assertEqual(status, 401)
        self.assertNotIn("Set-Cookie", headers)

    def test_login_state_and_logout(self):
        cookie = self._login()
        status, _, raw = self._request("GET", "/api/state", headers={"Cookie": cookie})
        self.assertEqual(status, 200)
        data = json.loads(raw)
        self.assertTrue(data["ok"])
        self.assertEqual(data["username"], "admin")
        self.assertTrue(data["capabilities"]["manual_execution_enabled"])
        self.assertEqual(data["state"]["model"]["version"], "m1")

        status, headers, _ = self._request(
            "POST", "/api/logout", {}, headers={"Cookie": cookie}
        )
        self.assertEqual(status, 200)
        self.assertIn("Max-Age=0", headers.get("Set-Cookie", ""))
        status, _, _ = self._request("GET", "/api/state", headers={"Cookie": cookie})
        self.assertEqual(status, 401)

    def test_confirm_requires_header_and_executes(self):
        cookie = self._login()
        sig = self.state.add_signal(_signal_record(
            _contract_dict(), status="pending", expires_at_ts=time.time() + 120
        ))
        # Sin cabecera X-Requested-With -> 403
        status, _, _ = self._request(
            "POST", f"/api/signals/{sig['id']}/confirm", {}, headers={"Cookie": cookie}
        )
        self.assertEqual(status, 403)
        self.assertEqual(len(self.executor.executed), 0)

        status, _, raw = self._request(
            "POST",
            f"/api/signals/{sig['id']}/confirm",
            {},
            headers={"Cookie": cookie, "X-Requested-With": "ranpros-dashboard"},
        )
        self.assertEqual(status, 200, raw)
        data = json.loads(raw)
        self.assertTrue(data["ok"], data)
        self.assertEqual(data["signal"]["status"], "executed")
        self.assertEqual(len(self.executor.executed), 1)

        # Segunda confirmación -> falla sin ejecutar otra vez
        status, _, raw = self._request(
            "POST",
            f"/api/signals/{sig['id']}/confirm",
            {},
            headers={"Cookie": cookie, "X-Requested-With": "ranpros-dashboard"},
        )
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(raw)["ok"])
        self.assertEqual(len(self.executor.executed), 1)

    def test_reject_endpoint(self):
        cookie = self._login()
        sig = self.state.add_signal(_signal_record(
            _contract_dict(), status="pending", expires_at_ts=time.time() + 120
        ))
        status, _, raw = self._request(
            "POST",
            f"/api/signals/{sig['id']}/reject",
            {},
            headers={"Cookie": cookie, "X-Requested-With": "ranpros-dashboard"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)["ok"])
        self.assertEqual(self.state.get_signal(sig["id"])["status"], "rejected")

    def test_confirm_disabled_server_returns_403(self):
        server = DashboardServer(
            state=self.state,
            manager=self.manager,
            loop=self.loop,
            host="127.0.0.1",
            port=0,
            username="admin",
            password="x",
            manual_execution_enabled=False,
            environment="demo",
        )
        self.assertTrue(server.start())
        try:
            status, headers, raw = self._request(
                "POST", "/api/login", {"username": "admin", "password": "x"},
                port=server.port,
            )
            self.assertEqual(status, 200, raw)
            cookie = headers.get("Set-Cookie", "").split(";", 1)[0]
            sig = self.state.add_signal(_signal_record(
                _contract_dict(), status="pending", expires_at_ts=time.time() + 120
            ))
            status, _, _ = self._request(
                "POST",
                f"/api/signals/{sig['id']}/confirm",
                {},
                headers={"Cookie": cookie, "X-Requested-With": "ranpros-dashboard"},
                port=server.port,
            )
            self.assertEqual(status, 403)
        finally:
            server.stop()

    def test_start_without_password_fails(self):
        server = DashboardServer(
            state=self.state,
            manager=self.manager,
            loop=self.loop,
            host="127.0.0.1",
            port=0,
            password="",
        )
        self.assertFalse(server.start())


if __name__ == "__main__":
    unittest.main()
