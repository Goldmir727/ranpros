import sys
import time
from datetime import datetime
from collections import deque
from typing import Any


class ConsoleUI:
    def __init__(self, config: Any, signal_generator: Any, executor: Any,
                 alerter: Any, data_capture: Any, risk_manager: Any,
                 backtester: Any, storage: Any):
        self.cfg = config
        self.signal_gen = signal_generator
        self.executor = executor
        self.alerter = alerter
        self.dc = data_capture
        self.risk_manager = risk_manager
        self.backtester = backtester
        self.storage = storage
        self._running = False
        self._pending_signals = deque()
        self._require_confirmation = bool(config.get("execution.require_confirmation", True))

    def start(self):
        self._running = True

    def stop(self):
        self._running = False

    def show_signal(self, signal: dict):
        self._pending_signals.append(signal)
        self.alerter.alert(signal)

    def process_pending_signals(self):
        if not self._pending_signals:
            return
        while self._pending_signals:
            signal = self._pending_signals.popleft()
            self._execute_or_reject(signal)

    def _execute_or_reject(self, signal: dict):
        print(f"\n{'─'*60}")
        print(f"  SEÑAL #{signal['id']} — {signal['symbol']} {signal['direction']}")
        print(f"  Probabilidad: {signal['probability']:.1f}% | Confianza: {signal['confidence']}")
        print(f"  Evento: {signal.get('event_type','?')}")
        print(f"  Precio: {signal.get('suggested_price')} | SL: {signal['sl']} | TP: {signal['tp']}")
        print(f"  Riesgo: {signal.get('risk_percent', '?')}% | R:R: {signal.get('rr_ratio', '?'):1}:1")
        print(f"  body_atr={signal.get('body_atr_ratio', '?')} "
              f"ratio={signal.get('body_ratio', '?')} "
              f"room={signal.get('remaining_room_atr', '?')}xATR "
              f"upper_shadow={signal.get('upper_shadow_atr', '?')}xATR")
        print(f"{'─'*60}")

        conf = signal.get("confidence", "LOW")
        if self._require_confirmation:
            try:
                answer = input("  ¿Ejecutar esta orden en cuenta DEMO? (s/N): ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                answer = "n"
            if answer not in ("s", "si", "sí", "y", "yes"):
                self.executor.reject_signal(signal["id"])
                print("  ⏭  RECHAZADA (sin confirmación manual)")
                print(f"{'─'*60}\n")
                return
        elif conf not in ("HIGH", "MEDIUM"):
            self.executor.reject_signal(signal["id"])
            print("  ⏭  RECHAZADA (confianza baja)")
            print(f"{'─'*60}\n")
            return

        result = self.executor.execute(signal)
        if result.get("success"):
            vol = result.get("volume", "?")
            print(f"  ✅ AUTO-EJECUTADA — Ticket: {result.get('ticket')} "
                  f"Vol: {vol}")
        else:
            print(f"  ❌ Error: {result.get('error')}")
        print(f"{'─'*60}\n")

    def _handle_command(self, cmd: str):
        cmd = cmd.strip().lower()
        if cmd == "q":
            self._running = False
            raise KeyboardInterrupt
        elif cmd == "b":
            self._run_backtest_interactive()
        elif cmd == "s":
            print(f"  Estado: {'Conectado' if True else 'Desconectado'}")
        elif cmd == "h":
            self._show_help()

    def _show_help(self):
        print(f"\n{'─'*40}")
        print("  Comandos disponibles:")
        print("  h        — Ayuda")
        print("  q        — Salir")
        print("  b        — Ejecutar backtesting")
        print("  s        — Estado del sistema")
        print(f"{'─'*40}\n")

    def _run_backtest_interactive(self):
        print("\n  ═══ BACKTESTING ═══")
        try:
            symbol = input("  Símbolo (ej: Boom 500 Index): ").strip()
            date_from = input("  Fecha inicio (YYYY-MM-DD): ").strip()
            date_to = input("  Fecha fin (YYYY-MM-DD): ").strip()
            print(f"  Ejecutando backtest para {symbol}...")
            result = self.backtester.run(symbol, date_from, date_to)
            print(f"\n  RESULTADOS:")
            print(f"  Señales:     {result['total_signals']}")
            print(f"  Near-misses: {result.get('near_misses', 'N/A')}")
            print(f"  Winrate:     {result['winrate']:.1f}%")
            print(f"  Profit Factor: {result['profit_factor']:.2f}")
            print(f"  Max Drawdown:  {result['max_drawdown']:.1f}%")
            print(f"  Net Profit:    {result['net_profit']:.2f}")
            print(f"  ── Diagnóstico ──")
            print(f"  BUY: {result.get('buy_signals',0)}  SELL: {result.get('sell_signals',0)}")
            print(f"  Muertes por SL: {result.get('hit_sl',0)}  TP acertados: {result.get('hit_tp',0)}  Expirados: {result.get('expired',0)}")
            timing = result.get("timing", {})
            if timing:
                print(f"  ── Timing ──")
                print(f"  Avg consumed: {timing.get('avg_move_consumed')}")
                print(f"  Avg room: {timing.get('avg_remaining_room_atr')}xATR")
                print(f"  Avg body_atr: {timing.get('avg_body_atr')}")
                print(f"  Avg range_atr: {timing.get('avg_range_atr')}")
                print(f"  Avg bars: {timing.get('avg_bars_to_exit')}")
            byres = result.get("timing_by_result", {})
            if byres:
                print(f"  ── Timing por Resultado ──")
                for res, data in byres.items():
                    print(f"  {res}: body_atr={data['avg_body_atr']} "
                          f"consumed={data['avg_move_consumed']} "
                          f"room={data['avg_remaining_room']} "
                          f"range_atr={data['avg_range_atr']} "
                          f"bars={data['avg_bars_to_exit']} "
                          f"n={data['count']}")
            dtrades = result.get("detailed_trades", [])
            if dtrades:
                print(f"  ── Trades Detallados ──")
                for t in dtrades:
                    r = t['result']
                    icon = "✅" if r == "WIN" else "❌" if r == "LOSS" else "⏳"
                    print(f"  {icon} #{t['trade_num']} {t['direction']} "
                          f"body_atr={t['body_atr']} "
                          f"ratio={t['body_ratio']} "
                          f"room={t['remaining_room_atr']} "
                          f"up_shadow={t['upper_shadow_atr']} "
                          f"low_shadow={t['lower_shadow_atr']} "
                          f"range_atr={t['range_atr']} "
                          f"mfe={t['mfe_atr']}xATR "
                          f"bars={t['bars_to_exit']} "
                          f"pnl={t['pnl']}")
        except Exception as e:
            print(f"  Error en backtest: {e}")

    def poll_input(self):
        import msvcrt
        if msvcrt.kbhit():
            ch = msvcrt.getwche()
            if ch not in ('\r', '\n', '\x00', '\xe0'):
                self._handle_command(ch)
