"""Notificaciones Android de observaciones Options demo por FCM HTTP v1."""
import json
import logging
import re
import sqlite3
import threading
import time

from modules.compatibility_audit import database

TTL_SECONDS = 120
LOG = logging.getLogger(__name__)


class PushDevices:
    def __init__(self, path):
        self.path = path
        with database(path) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS push_devices (
                installation TEXT NOT NULL, account TEXT NOT NULL, token TEXT UNIQUE,
                confidence_only INTEGER NOT NULL, cursor INTEGER NOT NULL,
                PRIMARY KEY(installation, account))""")

    def settings(self, account, data):
        if not data or not isinstance(data.get("installation"), str):
            raise ValueError
        installation = data["installation"]
        if not re.fullmatch(r"[0-9a-f]{32}", installation):
            raise ValueError
        with database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            if set(data) != {"installation"}:
                if set(data) != {"installation", "enabled", "confidence_only", "token"}:
                    raise ValueError
                enabled, confidence, token = data["enabled"], data["confidence_only"], data["token"]
                if (type(enabled) is not bool or type(confidence) is not bool or
                        (enabled and (not isinstance(token, str) or
                                      not re.fullmatch(r"[A-Za-z0-9_:\-]{20,2048}", token))) or
                        (not enabled and token is not None)):
                    raise ValueError
                # Una instalación recibe avisos de una sola cuenta del VPS.
                db.execute("DELETE FROM push_devices WHERE installation=? AND account<>?",
                           (installation, account))
                if token:
                    db.execute("DELETE FROM push_devices WHERE token=? AND installation<>?",
                               (token, installation))
                db.execute("""INSERT INTO push_devices VALUES (?, ?, ?, ?,
                            (SELECT COALESCE(MAX(rowid),0) FROM observations))
                    ON CONFLICT(installation, account) DO UPDATE SET
                    cursor=CASE WHEN push_devices.token IS NULL THEN excluded.cursor
                                ELSE push_devices.cursor END,
                    token=excluded.token, confidence_only=excluded.confidence_only""",
                    (installation, account, token, confidence))
            row = db.execute("""SELECT token IS NOT NULL, confidence_only FROM push_devices
                WHERE installation=? AND account=?""", (installation, account)).fetchone()
        return dict(enabled=bool(row and row[0]), confidence_only=bool(row and row[1]))

    def dispatch(self, send, account, *, now=None):
        clock = time.time if now is None else lambda: now
        since = clock() - TTL_SECONDS
        with database(self.path) as db:
            devices = db.execute("""SELECT installation, token, confidence_only, cursor
                FROM push_devices WHERE account=? AND token IS NOT NULL""", (account,)).fetchall()
        for installation, token, strict, cursor in devices:
            with database(self.path) as db:
                candidates = db.execute("""SELECT rowid, model_sha, symbol, bar_time, observed_at, payload
                    FROM observations WHERE account=? AND environment='demo' AND outcome='compatible'
                    AND rowid>? AND observed_at>? ORDER BY rowid LIMIT 20""",
                    (account, cursor, since)).fetchall()
            for rowid, model, symbol, bar, observed, payload in candidates:
                signal = json.loads(payload)["signal"]
                with database(self.path) as db:
                    # Reclamar antes del envío evita reenvíos tras un reinicio o timeout.
                    claimed = db.execute("""UPDATE push_devices SET cursor=? WHERE
                        installation=? AND account=? AND token=? AND cursor<? AND confidence_only=?""",
                        (rowid, installation, account, token, rowid, strict)).rowcount
                if not claimed:
                    break
                if strict and signal.get("confidence") not in ("MEDIUM", "HIGH"):
                    continue
                key = json.dumps([account, model, symbol, bar], separators=(",", ":"))
                ttl = int(observed + TTL_SECONDS - clock())
                if ttl <= 0:
                    continue
                try:
                    title = f"Experimental · {symbol}" if signal.get("experiment") else symbol
                    accepted = send(token, key, rowid, title, signal["direction"], ttl)
                except Exception as exc:
                    LOG.warning("Avisador: fallo de envío FCM (%s)", type(exc).__name__)
                    continue
                if not accepted:
                    with database(self.path) as db:
                        db.execute("UPDATE push_devices SET token=NULL WHERE token=?", (token,))
                    break


class FcmWorker:
    def __init__(self, path, credentials_file, connection):
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2 import service_account

        credentials = service_account.Credentials.from_service_account_file(
            credentials_file, scopes=["https://www.googleapis.com/auth/firebase.messaging"])
        self.url = f"https://fcm.googleapis.com/v1/projects/{credentials.project_id}/messages:send"
        self.http = AuthorizedSession(credentials, refresh_timeout=8)
        self.devices = PushDevices(path)
        self.connection = connection
        self.halt = threading.Event()
        self.thread = threading.Thread(target=self._run, name="ranpros-fcm", daemon=True)

    def _run(self):
        try:
            while not self.halt.wait(3):
                try:
                    conn = self.connection()
                    if conn["mode"] == "demo" and conn["account_id"]:
                        self.devices.dispatch(self._send, conn["account_id"])
                except (sqlite3.Error, ValueError, KeyError) as exc:
                    LOG.warning("Avisador: no se pudo consultar la cola (%s)", type(exc).__name__)
        finally:
            self.http.close()

    def _send(self, token, key, rowid, symbol, direction, ttl):
        if self.halt.is_set():
            return True
        response = self.http.post(self.url, timeout=8, json={"message": {
            "token": token,
            "data": {"signal": key},
            "notification": {"title": f"{symbol} · {direction}",
                             "body": "Señal compatible al consultar · Options demo"},
            "android": {"priority": "HIGH", "ttl": f"{ttl}s", "notification": {
                "tag": f"ranpros-{rowid}", "visibility": "PRIVATE"}},
        }})
        if not response.ok:
            if response.status_code == 404:
                details = response.json().get("error", {}).get("details", [])
                if any(item.get("errorCode") == "UNREGISTERED" for item in details):
                    return False
            LOG.warning("Avisador: FCM rechazó el envío (HTTP %s)", response.status_code)
        return True
