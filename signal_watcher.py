"""Vigilante de la primera senal de RanProS.

Consulta en solo lectura `data/radar.db` cada pocos segundos. Cuando aparece una
fila nueva en `signals` con id mayor que la linea base, escribe el detalle en
`data/first_signal_alert.json`, registra en `logs/signal_watcher.log`, lanza una
notificacion de escritorio de Windows con pitido y termina (por defecto).

No envia ordenes, no toca el broker y no modifica la base de datos.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
import winsound
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DEFAULT_DB = ROOT / "data" / "radar.db"
DEFAULT_LOG = ROOT / "logs" / "signal_watcher.log"
DEFAULT_ALERT = ROOT / "data" / "first_signal_alert.json"
DEFAULT_PID = ROOT / "data" / "signal_watcher.pid"

NOTIFY_PS = r"""
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$notify = New-Object System.Windows.Forms.NotifyIcon
$notify.Icon = [System.Drawing.SystemIcons]::Information
$notify.BalloonTipIcon = [System.Windows.Forms.ToolTipIcon]::Info
$notify.BalloonTipTitle = $args[0]
$notify.BalloonTipText = $args[1]
$notify.Visible = $true
$notify.ShowBalloonTip(15000)
Start-Sleep -Seconds 16
$notify.Dispose()
"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _log_line(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(f"[{_now_iso()}] {text}\n")
    print(text, flush=True)


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _max_signal_id(db_path: Path) -> int:
    try:
        with _connect_ro(db_path) as conn:
            row = conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM signals").fetchone()
            return int(row["m"]) if row else 0
    except sqlite3.Error:
        return 0


def _fetch_new_signals(db_path: Path, after_id: int) -> list[dict]:
    try:
        with _connect_ro(db_path) as conn:
            rows = conn.execute(
                "SELECT id, created_at, symbol, direction, probability, confidence, "
                "suggested_price, sl, tp, status FROM signals "
                "WHERE id > ? ORDER BY id ASC LIMIT 5",
                (after_id,),
            ).fetchall()
            return [dict(r) for r in rows]
    except sqlite3.Error:
        return []


def _notify_windows(title: str, message: str, toast: bool = True) -> None:
    try:
        winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
    except Exception:
        pass
    if not toast:
        return
    try:
        subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
             "-Command", NOTIFY_PS, title, message],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exc:
        print(f"No se pudo lanzar la notificacion de Windows: {exc}", flush=True)


def _format_signal(sig: dict) -> str:
    prob = sig.get("probability")
    prob_txt = f"{float(prob):.1f}%" if prob is not None else "?"
    return (
        f"Senal #{sig.get('id')} | {sig.get('symbol')} {sig.get('direction')} | "
        f"prob={prob_txt} | confianza={sig.get('confidence')} | "
        f"precio={sig.get('suggested_price')} | SL={sig.get('sl')} | TP={sig.get('tp')}"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Vigila la primera senal nueva en data/radar.db")
    parser.add_argument("--db", default=str(DEFAULT_DB))
    parser.add_argument("--interval", type=float, default=10.0, help="Segundos entre consultas")
    parser.add_argument("--timeout", type=float, default=0.0, help="Segundos maximos (0 = sin limite)")
    parser.add_argument("--baseline-id", type=int, default=None, help="Alertar solo con id mayor a este")
    parser.add_argument("--log", default=str(DEFAULT_LOG))
    parser.add_argument("--alert-file", default=str(DEFAULT_ALERT))
    parser.add_argument("--pid-file", default=str(DEFAULT_PID))
    parser.add_argument("--no-toast", action="store_true", help="Solo pitido/log (para pruebas)")
    parser.add_argument("--keep-running", action="store_true", help="Seguir vigilando tras la primera senal")
    args = parser.parse_args()

    db_path = Path(args.db)
    log_path = Path(args.log)
    alert_path = Path(args.alert_file)
    pid_path = Path(args.pid_file)
    pid_path.parent.mkdir(parents=True, exist_ok=True)

    if not db_path.exists():
        print(f"ERROR: no existe la base de datos {db_path}", flush=True)
        return 2

    baseline = args.baseline_id if args.baseline_id is not None else _max_signal_id(db_path)
    pid_path.write_text(str(os.getpid()), encoding="utf-8")
    _log_line(log_path, f"Vigilante iniciado PID={os.getpid()} baseline_id={baseline} intervalo={args.interval}s")

    started = time.monotonic()
    last_heartbeat = started
    try:
        while True:
            new_signals = _fetch_new_signals(db_path, baseline)
            if new_signals:
                for sig in new_signals:
                    baseline = max(baseline, int(sig["id"]))
                    line = _format_signal(sig)
                    _log_line(log_path, f"PRIMERA SENAL DETECTADA -> {line}")
                    payload = {"detected_at": _now_iso(), "watcher_pid": os.getpid(), "signal": sig}
                    alert_path.parent.mkdir(parents=True, exist_ok=True)
                    alert_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
                    _notify_windows(
                        "RanProS: nueva senal",
                        f"{sig.get('symbol')} {sig.get('direction')} | prob {sig.get('probability')} | {sig.get('confidence')}. Revisa Terminal 1 y confirma manualmente (s/N).",
                        toast=not args.no_toast,
                    )
                if not args.keep_running:
                    _log_line(log_path, "Primera senal avisada; vigilante finalizado.")
                    return 0

            now = time.monotonic()
            if args.timeout and now - started >= args.timeout:
                _log_line(log_path, f"Vigilante agotado por timeout ({args.timeout}s) sin senales.")
                return 3
            if now - last_heartbeat >= 60.0:
                _log_line(log_path, f"Vigilante activo; ultimas senales vistas: {baseline}")
                last_heartbeat = now
            time.sleep(max(0.5, args.interval))
    except KeyboardInterrupt:
        _log_line(log_path, "Vigilante detenido manualmente.")
        return 130
    finally:
        try:
            if pid_path.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pid_path.unlink(missing_ok=True)
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
