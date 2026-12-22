"""Estado compartido entre el radar (asyncio) y el dashboard web (hilos).

El dashboard HTTP corre en un hilo separado, por lo que todo acceso al estado
se protege con un lock reentrante. Las señales pendientes de confirmación
manual tienen caducidad y solo pueden reclamarse una vez.
"""
from __future__ import annotations

import copy
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any


MAX_SIGNALS = 200
MAX_SCAN_SYMBOLS = 20


def _utc_iso(ts: float | None = None) -> str:
    if ts is None:
        ts = time.time()
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat()


class RadarState:
    def __init__(self, app_version: str = "0.3") -> None:
        self._lock = threading.RLock()
        now = time.time()
        self._data: dict[str, Any] = {
            "app": {"name": "RanProS Radar", "version": app_version},
            "started_at": _utc_iso(now),
            "model": {},
            "symbols": [],
            "config": {},
            "connection": {
                "connected": False,
                "mode": "public",
                "account_id": None,
                "environment": "demo",
                "balance": None,
                "balance_at": None,
            },
            "last_scan": {
                "at": None,
                "at_ts": None,
                "duration_ms": None,
                "evaluated": 0,
                "signals": 0,
                "max_probability": 0.0,
                "reasons": {},
                "symbols": [],
            },
            "next_scan_at": None,
            "signals": [],
            "active_contracts": [],
        }

    # ------------------------------------------------------------------ config
    def configure(
        self,
        *,
        model: dict[str, Any],
        symbols: list[dict[str, Any]],
        config: dict[str, Any],
    ) -> None:
        with self._lock:
            self._data["model"] = copy.deepcopy(model)
            self._data["symbols"] = copy.deepcopy(symbols)
            self._data["config"] = copy.deepcopy(config)

    def set_connection(
        self,
        *,
        connected: bool,
        mode: str,
        account_id: str | None,
        environment: str,
        balance: float | None = None,
    ) -> None:
        with self._lock:
            conn = self._data["connection"]
            conn["connected"] = bool(connected)
            conn["mode"] = mode
            conn["account_id"] = account_id
            conn["environment"] = environment
            if not connected:
                conn["balance"] = None
                conn["balance_at"] = None
            elif balance is not None:
                conn["balance"] = float(balance)
                conn["balance_at"] = _utc_iso()

    def update_balance(self, balance: float | None) -> None:
        if balance is None:
            return
        with self._lock:
            self._data["connection"]["balance"] = float(balance)
            self._data["connection"]["balance_at"] = _utc_iso()

    def set_next_scan(self, timestamp: float | None) -> None:
        with self._lock:
            self._data["next_scan_at"] = float(timestamp) if timestamp else None

    # ------------------------------------------------------------------ escaneo
    def record_scan(
        self,
        *,
        result: dict[str, Any],
        details: list[dict[str, Any]] | None = None,
        duration_ms: float | None = None,
        at: float | None = None,
    ) -> None:
        at = time.time() if at is None else float(at)
        with self._lock:
            self._data["last_scan"] = {
                "at": _utc_iso(at),
                "at_ts": at,
                "duration_ms": round(float(duration_ms), 1) if duration_ms is not None else None,
                "evaluated": int(result.get("evaluated", 0)),
                "signals": int(result.get("signals", 0)),
                "max_probability": float(result.get("max_probability", 0.0)),
                "reasons": dict(result.get("reasons") or {}),
                "symbols": copy.deepcopy((details or [])[:MAX_SCAN_SYMBOLS]),
            }

    # ------------------------------------------------------------------ señales
    def add_signal(self, record: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            sig = copy.deepcopy(record)
            sig.setdefault("id", uuid.uuid4().hex[:12])
            sig.setdefault("created_at", _utc_iso(now))
            sig.setdefault("created_at_ts", now)
            sig.setdefault("status", "pending")
            sig.setdefault("status_detail", "")
            sig.setdefault("decided_at", None)
            sig.setdefault("decided_at_ts", None)
            sig.setdefault("decided_by", None)
            sig.setdefault("result", None)
            self._data["signals"].insert(0, sig)
            del self._data["signals"][MAX_SIGNALS:]
            return copy.deepcopy(sig)

    def _expire_pending_locked(self, now: float) -> None:
        for sig in self._data["signals"]:
            if sig.get("status") != "pending":
                continue
            expires_at = sig.get("expires_at_ts")
            if expires_at is not None and now >= float(expires_at):
                sig["status"] = "expired"
                sig["status_detail"] = "tiempo de confirmación agotado"
                sig["decided_at"] = _utc_iso(now)
                sig["decided_at_ts"] = now

    def get_signal(self, signal_id: str) -> dict[str, Any] | None:
        with self._lock:
            self._expire_pending_locked(time.time())
            for sig in self._data["signals"]:
                if sig.get("id") == signal_id:
                    return copy.deepcopy(sig)
            return None

    def claim_pending(self, signal_id: str, actor: str = "dashboard") -> tuple[dict[str, Any] | None, str | None]:
        """Reclama atómicamente una señal pendiente para ejecutarla."""
        now = time.time()
        with self._lock:
            self._expire_pending_locked(now)
            for sig in self._data["signals"]:
                if sig.get("id") != signal_id:
                    continue
                if sig.get("status") != "pending":
                    return None, f"estado actual: {sig.get('status')}"
                sig["status"] = "executing"
                sig["status_detail"] = "enviando orden a Deriv..."
                sig["decided_at"] = _utc_iso(now)
                sig["decided_at_ts"] = now
                sig["decided_by"] = actor
                return copy.deepcopy(sig), None
            return None, "señal no encontrada"

    def revert_to_pending(self, signal_id: str, detail: str = "") -> None:
        with self._lock:
            for sig in self._data["signals"]:
                if sig.get("id") == signal_id and sig.get("status") == "executing":
                    sig["status"] = "pending"
                    sig["status_detail"] = detail
                    sig["decided_at"] = None
                    sig["decided_at_ts"] = None
                    sig["decided_by"] = None
                    return

    def finish_signal(
        self,
        signal_id: str,
        status: str,
        *,
        result: dict[str, Any] | None = None,
        detail: str = "",
    ) -> dict[str, Any] | None:
        with self._lock:
            for sig in self._data["signals"]:
                if sig.get("id") != signal_id:
                    continue
                sig["status"] = status
                sig["status_detail"] = detail
                sig["result"] = copy.deepcopy(result) if result is not None else None
                if sig.get("decided_at") is None:
                    now = time.time()
                    sig["decided_at"] = _utc_iso(now)
                    sig["decided_at_ts"] = now
                return copy.deepcopy(sig)
            return None

    def reject_signal(self, signal_id: str, actor: str = "dashboard") -> tuple[dict[str, Any] | None, str | None]:
        now = time.time()
        with self._lock:
            self._expire_pending_locked(now)
            for sig in self._data["signals"]:
                if sig.get("id") != signal_id:
                    continue
                if sig.get("status") != "pending":
                    return None, f"estado actual: {sig.get('status')}"
                sig["status"] = "rejected"
                sig["status_detail"] = "rechazada manualmente"
                sig["decided_at"] = _utc_iso(now)
                sig["decided_at_ts"] = now
                sig["decided_by"] = actor
                return copy.deepcopy(sig), None
            return None, "señal no encontrada"

    def set_active_contracts(self, contracts: list[dict[str, Any]]) -> None:
        with self._lock:
            self._data["active_contracts"] = copy.deepcopy(contracts)

    # ------------------------------------------------------------------ snapshot
    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            self._expire_pending_locked(now)
            data = copy.deepcopy(self._data)
            data["server_time"] = now
            data["pending_count"] = sum(
                1 for s in data["signals"] if s.get("status") == "pending"
            )
            return data
