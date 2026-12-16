import sys
import time
from datetime import datetime
from collections import deque
from typing import Any

from modules.execution_guards import seconds_until_expiry
from modules.logger import Logger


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
        self._auto_armed_until = 0.0
        self._auto_confirm_window = 10.0
        self.log = Logger.get_logger("console_ui")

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
        if not self._require_confirmation:
            print("  Modo: AUTO-TRADE (sin confirmación; solo MEDIUM/HIGH)")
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
        remaining = seconds_until_expiry(signal)
        if remaining is not None and remaining <= 0:
            self.executor.expire_signal(signal["id"])
            print("  ⏭  VENCIDA (el precio de la señal ya no es válido; no se envía)")
            print(f"{'─'*60}\n")
            return

        if self._require_confirmation:
            if remaining is None:
                try:
                    answer = input("  ¿Ejecutar esta orden en cuenta DEMO? (s/N): ").strip().lower()
                except (EOFError, KeyboardInterrupt):
                    answer = "n"
            else:
                try:
                    answer = self._read_confirmation(
                        f"  ¿Ejecutar esta orden en cuenta DEMO? (s/N) [{remaining:.0f}s]: ",
                        remaining,
                    ).strip().lower()
                except (EOFError, KeyboardInterrupt):
                    answer = "n"
            remaining_after = seconds_until_expiry(signal)
            if remaining_after is not None and remaining_after <= 0:
                self.executor.expire_signal(signal["id"])
                print("  ⏭  VENCIDA (no hubo confirmación a tiempo; no se envía)")
                print(f"{'─'*60}\n")
                return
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
        elif cmd == "a":
            self._toggle_auto_trade()
        elif cmd == "h":
            self._show_help()

    def _toggle_auto_trade(self):
        """Activa/desactiva la confirmación manual por señal (solo en memoria).

        Activar exige doble pulsación en 10 s y comprobar que MT5 permite
        operar. Al reiniciar vuelve siempre al modo manual del settings.yaml.
        Con auto-trade activo solo se ejecutan señales MEDIUM/HIGH; las LOW se
        rechazan automáticamente (igual que con require_confirmation=false).
        """
        if not self._require_confirmation:
            self._require_confirmation = True
            self._auto_armed_until = 0.0
            self.log.warning("Auto-trade DESACTIVADO por consola; confirmación manual reactivada")
            print("  🔒 AUTO-TRADE DESACTIVADO — cada señal vuelve a pedir (s/N)")
            return

        now = time.time()
        if now > self._auto_armed_until:
            self._auto_armed_until = now + self._auto_confirm_window
            print(f"  ⚠  AUTO-TRADE ARMADO: pulsa 'a' otra vez en "
                  f"{self._auto_confirm_window:.0f}s para activarlo.")
            print("     Las órdenes se enviarán a MT5 sin pedir (s/N).")
            print("     Solo se ejecutarán señales MEDIUM/HIGH; las LOW se rechazan.")
            return

        checker = getattr(getattr(self.executor, "mt5", None), "trading_enabled", None)
        ok, reason = (checker() if callable(checker) else
                      (False, "comprobación de AutoTrading no disponible"))
        if not ok:
            self._auto_armed_until = 0.0
            self.log.warning(f"Auto-trade NO activado: {reason}")
            print(f"  ❌ No se activa el auto-trade: {reason}")
            print("     Sigue activo el modo manual (s/N).")
            return

        self._require_confirmation = False
        self._auto_armed_until = 0.0
        self.log.warning(f"Auto-trade ACTIVADO por consola ({reason})")
        print(f"{'='*60}")
        print("  🤖 AUTO-TRADE ACTIVADO")
        print(f"     {reason}")
        print("     Las señales MEDIUM/HIGH se enviarán sin confirmación.")
        print("     Las LOW se rechazan automáticamente.")
        print("     Solo en memoria: al reiniciar vuelve el modo manual.")
        print("     Pulsa 'a' otra vez para desactivarlo.")
        print(f"{'='*60}")

    def _show_help(self):
        print(f"\n{'─'*40}")
        print("  Comandos disponibles:")
        print("  h        — Ayuda")
        print("  q        — Salir")
        print("  b        — Ejecutar backtesting")
        print("  s        — Estado del sistema")
        print("  a        — Alternar AUTO-TRADE (doble pulsación; solo en memoria)")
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

    def _read_confirmation(self, prompt: str, timeout_seconds: float) -> str:
        """Lee una línea de consola con límite de tiempo ('' si vence).

        Usa msvcrt para frenar como máximo hasta el vencimiento de la señal;
        si stdin no es una consola interactiva cae a input().
        """
        if timeout_seconds <= 0:
            return ""
        try:
            import msvcrt
        except ImportError:
            return input(prompt)
        if not sys.stdin or not sys.stdin.isatty():
            return input(prompt)
        print(prompt, end="", flush=True)
        buf = []
        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            try:
                if msvcrt.kbhit():
                    ch = msvcrt.getwche()
                    if ch in ("\r", "\n"):
                        print()
                        return "".join(buf)
                    if ch == "\x08":
                        if buf:
                            buf.pop()
                            print("\b \b", end="", flush=True)
                    elif ch == "\x03":
                        raise KeyboardInterrupt
                    elif ch.isprintable():
                        buf.append(ch)
            except (OSError, ValueError):
                return input()
            time.sleep(0.05)
        print()
        return "".join(buf)

    def poll_input(self):
        import msvcrt
        if msvcrt.kbhit():
            ch = msvcrt.getwche()
            if ch not in ('\r', '\n', '\x00', '\xe0'):
                self._handle_command(ch)
