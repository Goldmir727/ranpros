"""Regresión de ServerClosing y recuperación de la sesión autenticada."""
import asyncio
import os
import unittest
from unittest.mock import AsyncMock, patch

from modules.deriv_connector import ConnectionClosed, DerivConnector
from modules.deriv_executor import DerivExecutor
from scripts import run_deriv_radar


class ReconnectTests(unittest.IsolatedAsyncioTestCase):
    async def test_server_closing_reconnects_with_fresh_otp(self):
        old = AsyncMock()
        old.recv.return_value = '{"error":{"code":"ServerClosing"}}'
        new = AsyncMock()
        new.recv.return_value = '{"msg_type":"balance","balance":{"balance":10000}}'
        connector = DerivConnector()
        url = "wss://api.derivws.com/trading/v1/options/ws/demo"
        with patch("modules.deriv_connector._post_json", side_effect=[
            {"url": f"{url}?otp=first"}, {"url": f"{url}?otp=second"},
        ]) as otp, patch("modules.deriv_connector.websockets.connect", new_callable=AsyncMock,
                        side_effect=[old, new]) as websocket:
            self.assertTrue(await connector.connect_account("DOT1", "test-token"))
            self.assertIsNone(await connector.get_candles("BOOM500", 0, 60, 60))
            self.assertFalse(connector.is_connected)
            old.close.assert_awaited_once()
            await run_deriv_radar.connect_with_retry(connector, 1,
                                                    connector.account_id, "test-token")
            self.assertEqual(await connector.balance(), 10000)
            self.assertEqual(otp.call_count, 2)
            self.assertEqual(otp.call_args_list[0].args[0], otp.call_args_list[1].args[0])
            self.assertEqual(websocket.call_args.args[0], f"{url}?otp=second")

    async def test_closed_socket_does_not_replay_buy(self):
        socket = AsyncMock()
        socket.recv.side_effect = ConnectionClosed(None, None)
        connector = DerivConnector()
        connector._websocket = socket
        self.assertIsNone(await connector.buy("proposal", 1))
        socket.send.assert_awaited_once()
        self.assertFalse(connector.is_connected)

    async def test_unknown_contract_status_during_outage_keeps_position(self):
        connector = DerivConnector()
        executor = DerivExecutor(connector)
        position = {"status": "open"}
        executor._active_contracts["123"] = position
        with patch.object(connector, "sell", return_value=None), \
             patch.object(connector, "contract_status", side_effect=[None, {"is_sold": 1}]):
            self.assertFalse((await executor.close_contract("123"))["success"])
            self.assertEqual(executor.list_active(), [{"cid": "123", "status": "open"}])
            self.assertTrue((await executor.close_contract("123"))["closed_by_server"])
            self.assertEqual(executor.list_active(), [])

    async def test_main_resumes_observation_without_orders(self):
        connector = DerivConnector()
        scans = AsyncMock()
        states = []

        async def connect(account, token, environment):
            connector.account_id = account
            connector.environment = environment
            connector._websocket = AsyncMock()
            return True

        async def scan(*args, **kwargs):
            self.assertFalse(kwargs["execute_enabled"])
            self.assertFalse(kwargs["manual_execution_enabled"])
            self.assertIsNotNone(kwargs["compatibility_audit"])
            self.assertTrue(kwargs["state"].snapshot()["connection"]["connected"])
            states.append(kwargs["state"])
            if len(states) == 1:
                await connector.disconnect()
            else:
                raise asyncio.CancelledError
            return {"evaluated": 0, "reasons": {"connection_lost": 1}}

        async def wait(seconds):
            self.assertEqual(seconds, 2)
            connection = states[0].snapshot()["connection"]
            self.assertFalse(connection["connected"])
            self.assertIsNone(connection["balance"])

        scans.side_effect = scan
        with patch.dict(os.environ, {
            "DERIV_TOKEN": "test-token", "DERIV_ACCOUNT_ID": "DOT1",
            "DERIV_ENVIRONMENT": "demo", "COMPATIBILITY_AUDIT_ENABLED": "true",
            "EXECUTE_ENABLED": "true", "DASHBOARD_MANUAL_EXECUTION": "true",
            "DASHBOARD_ENABLED": "false", "RECONNECT_SECONDS": "2",
        }, clear=True), patch.object(run_deriv_radar, "CompatibilityAudit"), \
             patch.object(run_deriv_radar, "DirectionAudit"), \
             patch.object(run_deriv_radar, "VolatilityShadow"), \
             patch.object(run_deriv_radar, "PathAudit"), \
             patch.object(run_deriv_radar, "DerivConnector", return_value=connector), \
             patch.object(connector, "connect_account", side_effect=connect) as auth, \
             patch.object(connector, "balance", return_value=10000), \
             patch.object(run_deriv_radar, "scan_once", scans), \
             patch.object(run_deriv_radar.asyncio, "sleep", side_effect=wait):
            await run_deriv_radar.main()
        self.assertEqual(scans.await_count, 2)
        self.assertEqual(auth.await_count, 2)
        self.assertEqual(auth.await_args_list[0], auth.await_args_list[1])
