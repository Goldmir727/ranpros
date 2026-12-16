#!/usr/bin/env python3
"""Paper trading supervisado con el modelo causal activo.

- Modo PAPER: NO envia ordenes a MetaTrader. Solo lee datos del terminal
  (cuenta demo ya autenticada) y simula entradas/salidas con el mismo
  simulador conservador usado en train_causal_model.py (entrada en apertura
  siguiente, SL antes que TP, huecos a apertura, spread de ida y vuelta,
  horizonte 60 barras, RR 1.5).
- Registra senales reales del pipeline (signals/feature_store) y el estado de
  la cartera simulada en data/paper_trading_state.json.
- Supervision: imprime cada senal, cada apertura/cierre y resumen periodico.
  Con --require-confirm pide confirmacion manual para cada paper trade.
- No requiere MT5_LOGIN/MT5_PASSWORD si el terminal ya esta autenticado en la
  cuenta demo; si se ejecuta main.py para ordenes demo reales, la UI exige
  confirmacion manual por senal (execution.require_confirmation=true).

Uso:
  python supervised_paper_trading.py --minutes 120
  python supervised_paper_trading.py --minutes 0            # hasta Ctrl+C
  python supervised_paper_trading.py --minutes 30 --require-confirm
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import yaml

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from modules.canonical_features import FEATURE_NAMES
from modules.causal_validation import label_candidates
from modules.data_capture import DataCapture
from modules.feature_logger import FeatureLogger
from modules.mt5_connector import MT5Connector
from modules.risk_manager import RiskManager
from modules.signal_generator import SignalGenerator
from storage.storage import Storage


class YamlConfig:
    """Adaptador de configuracion sin exigir credenciales en entorno.

    El terminal ya autenticado se usa para lectura de mercado; en modo paper
    nunca se envian ordenes. main.py sigue usando Config con credenciales.
    """

    def __init__(self, path: Path):
        self._data = yaml.safe_load(path.read_text(encoding="utf-8"))

    def get(self, path: str, default: Any = None) -> Any:
        val: Any = self._data
        for key in path.split("."):
            if not isinstance(val, dict) or key not in val:
                return default
            val = val[key]
        return val


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def atomic_save(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def new_state(balance: float) -> dict:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return {
        "mode": "paper",
        "created_at": utc_now_iso(),
        "updated_at": utc_now_iso(),
        "initial_balance": float(balance),
        "balance": float(balance),
        "peak_equity": float(balance),
        "day": today,
        "day_start_balance": float(balance),
        "stopped": False,
        "signals_seen": 0,
        "signals_rejected": 0,
        "open_trades": [],
        "closed_trades": [],
        "next_trade_id": 1,
    }


def load_state(path: Path, balance: float) -> dict:
    if not path.exists():
        return new_state(balance)
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return new_state(balance)
    base = new_state(balance)
    for key, val in base.items():
        state.setdefault(key, val)
    return state


class PaperSession:
    def __init__(self, config: YamlConfig, state_path: Path, require_confirm: bool,
                 poll: float, symbols: list[str]):
        self.cfg = config
        self.state_path = state_path
        self.require_confirm = require_confirm
        self.poll = max(0.2, float(poll))
        self.symbols = symbols

        self.storage = Storage(
            str(ROOT / self.cfg.get("database.path", "data/radar.db")),
            str(ROOT / self.cfg.get("database.schema_file", "storage/schema.sql")),
        )
        self.feature_logger = FeatureLogger(self.storage)
        self.mt5 = MT5Connector(self.cfg)
        if not self.mt5.connect():
            raise SystemExit("No se pudo conectar al terminal MT5 existente")
        import MetaTrader5 as mt5
        account = mt5.account_info()
        if account is None:
            raise SystemExit("Terminal MT5 sin cuenta autenticada")
        self.account = account
        configured_server = str(self.cfg.get("mt5.server", ""))
        if "demo" not in str(account.server).lower() and account.server != configured_server:
            raise SystemExit(f"Cuenta {account.server} no es demo; paper abortado")
        self.point_by_symbol = {}
        for sym in self.symbols:
            info = mt5.symbol_info(sym)
            if info is None:
                raise SystemExit(f"Simbolo no disponible en terminal: {sym}")
            self.point_by_symbol[sym] = float(info.point)

        self.risk_manager = RiskManager(self.cfg)
        self.dc = DataCapture(self.cfg, self.mt5)
        for sym in self.symbols:
            self.dc.add_symbol(sym)
        # SignalGenerator usa MLSignalIntegrator y process_with_ml (modelo causal).
        self.signal_gen = SignalGenerator(
            self.cfg, analyzer=None, prob_engine=None,
            risk_manager=self.risk_manager, data_capture=self.dc,
            storage=self.storage, feature_logger=self.feature_logger,
        )
        integrator = self.signal_gen.ml_integrator
        if integrator is None or not integrator.is_ready():
            raise SystemExit(
                "No hay modelo logistic_causal_v1 activo o el integrador no esta listo")
        self.integrator = integrator
        self.state = load_state(state_path, float(account.balance))
        self.risk_pct = float(self.cfg.get("safety.risk_per_trade_pct", 0.5))
        self.max_dd_pct = float(self.cfg.get("safety.max_drawdown_pct", 15.0))
        self.daily_loss_pct = float(self.cfg.get("safety.daily_loss_limit_pct", 5.0))
        self.max_open = int(self.cfg.get("safety.max_open_trades", 1))
        self._warned_no_data: set[int] = set()

    def log(self, msg: str) -> None:
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        print(f"[{ts}] {msg}", flush=True)

    def print_header(self) -> None:
        self.log("=" * 70)
        self.log("PAPER TRADING SUPERVISADO - MODO PAPER (NO SE ENVIAN ORDENES REALES)")
        self.log("=" * 70)
        self.log(
            f"Cuenta terminal: {self.account.login} | servidor={self.account.server} "
            f"| balance_demo={self.account.balance:.2f} {self.account.currency}")
        self.log(
            f"Modelo activo: {self.integrator.version} | umbral={self.integrator.min_probability:.2f} "
            f"| sha256={str(self.integrator.artifact_sha256)[:16]}...")
        self.log(
            f"Paper balance={self.state['balance']:.2f} | abiertos={len(self.state['open_trades'])} "
            f"| cerrados={len(self.state['closed_trades'])} | confirmacion manual={self.require_confirm}")
        self.log(f"Estado: {self.state_path}")

    def _roll_day(self) -> None:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self.state.get("day") != today:
            self.state["day"] = today
            self.state["day_start_balance"] = float(self.state["balance"])
            self.state["stopped"] = False
            self.log(f"Nuevo dia {today}: day_start_balance={self.state['day_start_balance']:.2f}")

    def _save(self) -> None:
        self.state["updated_at"] = utc_now_iso()
        atomic_save(self.state_path, self.state)

    def handle_signal(self, signal: dict) -> None:
        self.state["signals_seen"] += 1
        self._roll_day()
        sym = signal["symbol"]
        prob = float(signal["prob_win"] if "prob_win" in signal else signal["probability"] / 100.0)
        self.log(
            f"SENAL #{signal['id']} {sym} {signal['direction']} "
            f"prob={prob:.4f} ({prob*100:.2f}%) confianza={signal.get('confidence')} "
            f"precio={signal.get('suggested_price')} SL={signal.get('sl')} TP={signal.get('tp')} "
            f"modelo={signal.get('model_version')}")

        reason = None
        balance = float(self.state["balance"])
        if self.state.get("stopped"):
            reason = "sesion detenida por drawdown maximo"
        elif (self.state["peak_equity"] - balance) >= self.state["peak_equity"] * self.max_dd_pct / 100.0:
            self.state["stopped"] = True
            reason = f"drawdown maximo {self.max_dd_pct:.1f}% alcanzado"
        elif (self.state["day_start_balance"] - balance) >= (
                self.state["day_start_balance"] * self.daily_loss_pct / 100.0):
            reason = f"limite perdida diaria {self.daily_loss_pct:.1f}% alcanzado"
        elif len(self.state["open_trades"]) >= self.max_open:
            reason = f"posicion abierta (max_open_trades={self.max_open})"

        risk_dist = float(signal.get("risk_dist_atr", 0.0))
        atr = float(signal.get("atr", 0.0))
        if reason is None and (not np.isfinite(risk_dist) or risk_dist <= 0 or atr <= 0):
            reason = "risk_dist_atr/atr invalidos"

        if reason is None and self.require_confirm:
            try:
                ans = input("  ¿Aceptar este trade PAPER? (s/N): ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                ans = "n"
            if ans not in ("s", "si", "sí", "y", "yes"):
                reason = "rechazada por supervisor"

        if reason is not None:
            self.state["signals_rejected"] += 1
            self.storage.update_signal_status(signal["id"], "REJECTED")
            self.log(f"  SENAL RECHAZADA EN PAPER: {reason}")
            self._save()
            return

        risk_amount = balance * self.risk_pct / 100.0
        trade = {
            "id": int(self.state["next_trade_id"]),
            "signal_id": int(signal["id"]),
            "symbol": sym,
            "direction": signal["direction"],
            "probability": prob,
            "confidence": signal.get("confidence"),
            "model_version": signal.get("model_version"),
            "signal_bar_time": int(signal.get("signal_bar_time", 0)),
            "risk_dist_atr": risk_dist,
            "atr": atr,
            "risk_pct": self.risk_pct,
            "risk_amount": round(risk_amount, 4),
            "rr": float(self.cfg.get("risk.tp_rr_ratio", 1.5)),
            "horizon": int(self.cfg.get("risk.time_based_exit.max_bars", 60)),
            "opened_at": utc_now_iso(),
            "entry_time": None,
            "entry_price": None,
        }
        self.state["next_trade_id"] += 1
        self.state["open_trades"].append(trade)
        self.storage.update_signal_status(signal["id"], "ACCEPTED")
        self._save()
        self.log(
            f"  PAPER ABIERTA trade#{trade['id']} signal#{signal['id']} {sym} "
            f"{trade['direction']} riesgo=${risk_amount:.2f} ({self.risk_pct:.2f}%) "
            f"SLdist={risk_dist*atr:.4f}")

    def update_open_trades(self) -> None:
        if not self.state["open_trades"]:
            return
        now = time.time()
        for trade in list(self.state["open_trades"]):
            sym = trade["symbol"]
            candles = [
                c for c in self.dc.get_candles(sym, "M1")
                if float(c.time) + 60.0 <= now + 0.01
            ]
            if not candles:
                continue
            t = np.asarray([float(c.time) for c in candles], dtype=float)
            i_arr = np.flatnonzero(t == float(trade["signal_bar_time"]))
            if len(i_arr) == 0:
                if trade["id"] not in self._warned_no_data:
                    self._warned_no_data.add(trade["id"])
                    self.log(f"  trade#{trade['id']} esperando vela de senal en buffer")
                continue
            i = int(i_arr[-1])
            o = np.asarray([float(c.open) for c in candles], dtype=float)
            h = np.asarray([float(c.high) for c in candles], dtype=float)
            l = np.asarray([float(c.low) for c in candles], dtype=float)
            cl = np.asarray([float(c.close) for c in candles], dtype=float)
            spread = np.asarray([float(getattr(c, "spread", 0.0)) for c in candles], dtype=float)
            n = len(t)
            direction = 1.0 if trade["direction"] == "BUY" else -1.0
            atr_arr = np.full(n, trade["atr"], dtype=float)
            risk_arr = np.full(n, trade["risk_dist_atr"], dtype=float)
            dir_arr = np.full(n, direction, dtype=float)
            lbl = label_candidates(
                t, o, h, l, cl, spread, atr_arr, dir_arr, risk_arr,
                np.array([i], dtype=np.int64),
                rr=float(trade["rr"]), horizon=int(trade["horizon"]),
                point=float(self.point_by_symbol.get(sym, 0.001)),
            )
            net_r = float(lbl["net_r"][0]) if np.isfinite(lbl["net_r"][0]) else None
            if net_r is None:
                continue
            reason = str(lbl["exit_reason"][0])
            exit_idx = int(lbl["exit_idx"][0])
            j0 = i + 1
            horizon_end = j0 + int(trade["horizon"]) - 1
            if trade.get("entry_time") is None:
                trade["entry_time"] = int(t[j0])
                trade["entry_price"] = float(o[j0])
                self.log(
                    f"  ENTRADA PAPER trade#{trade['id']} {sym} {trade['direction']} "
                    f"precio={trade['entry_price']} (apertura {datetime.fromtimestamp(t[j0], timezone.utc).isoformat()})")
            # label_candidates usa "TIME" tambien cuando se acaban los datos antes
            # del horizonte; en ese caso el trade sigue abierto.
            final = (reason != "TIME") or (exit_idx >= horizon_end)
            if not final:
                self._save()
                continue

            pnl = float(trade["risk_amount"]) * net_r
            new_balance = float(self.state["balance"]) + pnl
            self.state["balance"] = round(new_balance, 2)
            self.state["peak_equity"] = max(float(self.state["peak_equity"]),
                                            float(new_balance))
            closed = {
                **trade,
                "closed_at": utc_now_iso(),
                "entry_time": int(t[j0]),
                "entry_price": float(o[j0]),
                "exit_bar_time": int(t[exit_idx]),
                "exit_reason": reason,
                "bars_held": int(exit_idx - j0 + 1),
                "r_multiple": round(net_r, 5),
                "win": bool(net_r > 0),
                "pnl": round(pnl, 2),
                "balance_after": self.state["balance"],
            }
            self.state["open_trades"] = [
                x for x in self.state["open_trades"] if x["id"] != trade["id"]]
            self.state["closed_trades"].append(closed)
            self._save()
            self.log(
                f"  CIERRE PAPER trade#{trade['id']} {sym} {trade['direction']} "
                f"{'WIN' if net_r > 0 else 'LOSS'} motivo={reason} R={net_r:+.4f} "
                f"PnL=${pnl:+.2f} balance=${self.state['balance']:.2f}")

    def run(self, minutes: float) -> None:
        self.print_header()
        start = time.time()
        deadline = start + minutes * 60.0 if minutes and minutes > 0 else None
        last_status = time.time()
        try:
            while True:
                now = time.time()
                if deadline is not None and now >= deadline:
                    break
                self.dc.update_all()
                for sym in self.symbols:
                    try:
                        signal = self.signal_gen.process(sym)
                    except Exception as exc:
                        self.log(f"Error procesando {sym}: {exc}")
                        signal = None
                    if signal:
                        self.handle_signal(signal)
                self.signal_gen.expire_pending()
                self.update_open_trades()
                self._roll_day()
                if now - last_status >= 60.0:
                    self.log(
                        f"estado paper: balance=${self.state['balance']:.2f} "
                        f"abiertos={len(self.state['open_trades'])} "
                        f"cerrados={len(self.state['closed_trades'])} "
                        f"senales={self.state['signals_seen']} "
                        f"rechazadas={self.state['signals_rejected']} "
                        f"ultima_vela={self._last_closed_time()}")
                    last_status = now
                    self._save()
                time.sleep(self.poll)
        except KeyboardInterrupt:
            self.log("Interrumpido por el usuario")
        finally:
            self._save()
            closed = self.state["closed_trades"]
            wins = sum(1 for c in closed if c.get("win"))
            pnl = float(self.state["balance"]) - float(self.state["initial_balance"])
            self.log(
                f"FIN PAPER: senales={self.state['signals_seen']} "
                f"abiertos={len(self.state['open_trades'])} cerrados={len(closed)} "
                f"wins={wins} balance=${self.state['balance']:.2f} PnL=${pnl:+.2f}")
            self.log("No se envio ninguna orden real a MetaTrader.")
            try:
                self.mt5.disconnect()
            except Exception:
                pass

    def _last_closed_time(self) -> str:
        stamps = []
        now = time.time()
        for sym in self.symbols:
            cs = [c for c in self.dc.get_candles(sym, "M1")
                  if float(c.time) + 60.0 <= now + 0.01]
            if cs:
                stamps.append(int(cs[-1].time))
        if not stamps:
            return "N/A"
        return datetime.fromtimestamp(max(stamps), timezone.utc).isoformat()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--minutes", type=float, default=120.0,
                        help="duracion en minutos (0 = hasta Ctrl+C)")
    parser.add_argument("--poll", type=float, default=1.0)
    parser.add_argument("--require-confirm", action="store_true",
                        help="pide confirmacion manual para cada trade paper")
    parser.add_argument("--state", default="data/paper_trading_state.json")
    parser.add_argument("--symbols", default="",
                        help="simbolos separados por coma; por defecto symbols.active")
    args = parser.parse_args()

    cfg = YamlConfig(ROOT / "config" / "settings.yaml")
    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()] or \
        list(cfg.get("symbols.active", []))
    state_path = ROOT / args.state
    session = PaperSession(cfg, state_path, args.require_confirm, args.poll, symbols)
    session.run(args.minutes)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
