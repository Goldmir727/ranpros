from datetime import datetime, timedelta
from typing import Any, Optional
import MetaTrader5 as mt5
from modules.logger import Logger
from modules.indicators import calc_atr


class PositionManager:
    def __init__(self, config: Any, mt5_connector: Any, storage: Any,
                 regime_detector: Any = None):
        self.cfg = config
        self.mt5 = mt5_connector
        self.storage = storage
        self.regime_detector = regime_detector
        self.log = Logger.get_logger("position_mgr")
        saf = config.get("safety", {})
        self._trailing_activation_pct: float = saf.get("trailing_activation_pct", 0.5)
        self._trail_step_atr: float = saf.get("trail_step_atr", 0.5)
        self._breakeven_after_pct: float = saf.get("breakeven_after_pct", 0.3)

        pyr = config.get("risk.pyramiding", {})
        self._pyramiding_enabled: bool = pyr.get("enabled", False)
        self._pyramid_max_adds: int = pyr.get("max_adds", 1)
        self._pyramid_volume_reduction: float = pyr.get("volume_reduction", 0.5)
        self._pyramid_min_profit_pct: float = pyr.get("min_profit_pct", 0.3)

        te = config.get("risk.time_based_exit", {})
        self._time_exit_enabled: bool = te.get("enabled", True)
        self._time_exit_max_bars: int = te.get("max_bars", 60)
        self._time_exit_min_mfe_pct: float = te.get("min_mfe_pct", 0.3)

    def manage_positions(self, data_capture: Any) -> list:
        modified = []
        try:
            positions = mt5.positions_get()
            if positions is None:
                return modified
        except Exception as e:
            self.log.error(f"Error getting positions: {e}")
            return modified

        for pos in positions:
            try:
                symbol = pos.symbol
                direction = "BUY" if pos.type == mt5.ORDER_TYPE_BUY else "SELL"
                entry = pos.price_open
                current_sl = pos.sl
                current_tp = pos.tp
                profit_pct = pos.profit / max(abs(entry * pos.volume), 1)

                sl_distance_init = abs(entry - current_sl) if current_sl else 0

                candles = data_capture.get_candles(symbol, "M1")
                atr = self._calc_atr(candles)
                if atr <= 0:
                    continue

                regime_factor = 1.0
                if self.regime_detector:
                    regime_factor = self.regime_detector.get_factor(symbol, "sl_atr_factor", 1.0)

                new_sl = None

                if self._time_exit_enabled and sl_distance_init > 0:
                    time_exit_sl = self._get_time_exit_sl(pos, direction, entry,
                                                           sl_distance_init, atr)
                    if time_exit_sl is not None:
                        new_sl = time_exit_sl

                if profit_pct > 0 and sl_distance_init > 0 and new_sl is None:
                    moved_pct = profit_pct / sl_distance_init
                    trail_distance = max(
                        atr * self._trail_step_atr * regime_factor,
                        sl_distance_init * 0.1
                    )

                    if current_sl == 0 or abs(entry - current_sl) < sl_distance_init * 0.5:
                        if moved_pct >= self._breakeven_after_pct:
                            new_sl = entry
                            self.log.info(f"{symbol} -> breakeven SL ({profit_pct:.1%} profit)")

                    if moved_pct >= self._trailing_activation_pct:
                        if direction == "BUY":
                            trail_sl = pos.price_current - trail_distance
                            candidate = max(new_sl or 0, trail_sl) if current_sl else trail_sl
                            if candidate > current_sl:
                                new_sl = candidate
                        else:
                            trail_sl = pos.price_current + trail_distance
                            candidate = min(new_sl or float('inf'), trail_sl) if current_sl else trail_sl
                            if candidate < current_sl:
                                new_sl = candidate

                if new_sl is not None and new_sl != current_sl:
                    new_sl = round(new_sl, 5)
                    sl_valid = (direction == "BUY" and new_sl <= pos.price_current) or \
                               (direction == "SELL" and new_sl >= pos.price_current)
                    if sl_valid:
                        request = {
                            "action": mt5.TRADE_ACTION_SLTP,
                            "position": pos.ticket,
                            "symbol": symbol,
                            "sl": new_sl,
                            "tp": current_tp,
                            "magic": 202505,
                        }
                        result = mt5.order_send(request)
                        if result and result.retcode == mt5.TRADE_RETCODE_DONE:
                            self.log.info(f"Trailing SL updated: {symbol} ticket={pos.ticket} "
                                          f"SL={new_sl} (profit={pos.profit:.2f})")
                            modified.append(pos.ticket)
                        else:
                            err = mt5.last_error()
                            self.log.debug(f"Trailing SL failed for {symbol}: {err}")
            except Exception as e:
                self.log.error(f"Error managing position {pos.ticket}: {e}")

        return modified

    def _get_time_exit_sl(self, pos, direction: str, entry: float,
                           sl_distance: float, atr: float) -> Optional[float]:
        now = datetime.now()
        open_time = datetime.fromtimestamp(pos.time)
        bars_held = int((now - open_time).total_seconds() / 60)
        if bars_held < self._time_exit_max_bars:
            return None

        tp_target = abs(pos.tp - entry) if pos.tp else sl_distance * 2
        if direction == "BUY":
            mfe = max(0, pos.price_current - entry)
        else:
            mfe = max(0, entry - pos.price_current)
        mfe_pct = mfe / max(tp_target, 1e-10)
        if mfe_pct < self._time_exit_min_mfe_pct:
            self.log.info(f"{pos.symbol} time-based tight SL: "
                          f"{bars_held}m held, MFE={mfe_pct:.0%} of target")
            tight_buffer = atr * 0.3
            if direction == "BUY":
                return round(pos.price_current - tight_buffer, 5)
            else:
                return round(pos.price_current + tight_buffer, 5)
        return None

    def should_pyramid(self, symbol: str, direction: str) -> bool:
        if not self._pyramiding_enabled:
            return False
        try:
            positions = mt5.positions_get(symbol=symbol) or []
            same_dir = [p for p in positions
                        if (p.type == mt5.ORDER_TYPE_BUY and direction == "BUY") or
                           (p.type == mt5.ORDER_TYPE_SELL and direction == "SELL")]
            if len(same_dir) >= self._pyramid_max_adds:
                return False
            for p in same_dir:
                profit_pct = p.profit / max(abs(p.price_open * p.volume), 1)
                sl_dist = abs(p.price_open - p.sl) if p.sl else 0
                if sl_dist > 0 and (profit_pct / sl_dist) < self._pyramid_min_profit_pct:
                    return False
            return True
        except Exception:
            return False

    def get_pyramid_volume(self, base_volume: float, symbol: str) -> float:
        try:
            positions = mt5.positions_get(symbol=symbol) or []
            same_dir = len(positions)
        except Exception:
            same_dir = 1
        return round(base_volume * (self._pyramid_volume_reduction ** same_dir), 2)

    def sync_closed_positions(self, data_capture: Any) -> list:
        closed = []
        try:
            open_db = self._get_open_db_trades()
            if not open_db:
                return closed
            active_tickets = {pos.ticket for pos in (mt5.positions_get() or [])}
        except Exception as e:
            self.log.error(f"Error syncing positions: {e}")
            return closed

        for trade in open_db:
            ticket = trade["mt5_ticket"]
            if ticket and ticket not in active_tickets:
                result_info = self._resolve_close(trade, data_capture)
                if result_info:
                    self.storage.close_trade(
                        trade["id"],
                        result_info["exit_price"],
                        result_info["pnl"],
                        result_info["result"],
                    )
                    closed.append({
                        "trade_id": trade["id"],
                        "signal_id": trade["signal_id"],
                        "result": result_info["result"],
                        "pnl": result_info["pnl"],
                        "mfe_atr": result_info["mfe_atr"],
                        "bars_to_exit": result_info["bars_to_exit"],
                        "exit_reason": result_info["exit_reason"],
                    })
                    self.log.info(f"Trade #{trade['id']} closed: {result_info['result']} "
                                  f"pnl={result_info['pnl']:.2f}")
        return closed

    def _get_open_db_trades(self) -> list:
        with self.storage._lock, self.storage._connect() as conn:
            rows = conn.execute(
                "SELECT id, signal_id, symbol, direction, entry_price, sl, tp, "
                "mt5_ticket FROM trades WHERE result='OPEN' AND mt5_ticket IS NOT NULL"
            ).fetchall()
        return [dict(r) for r in rows]

    def _resolve_close(self, trade: dict, data_capture: Any) -> Optional[dict]:
        ticket = trade["mt5_ticket"]
        try:
            from datetime import datetime as dt, timedelta
            now = dt.now()
            deals = mt5.history_deals_get(ticket - 1, now + timedelta(days=1))
            if deals is not None:
                for d in deals:
                    if d.position_id == ticket and d.deal_type == mt5.DEAL_TYPE_SELL:
                        return self._make_result(trade, d.price, d.profit, "DEAL")
                    if d.position_id == ticket and d.deal_type == mt5.DEAL_TYPE_BUY:
                        return self._make_result(trade, d.price, d.profit, "DEAL")
        except Exception as e:
            self.log.debug(f"History lookup failed for ticket {ticket}: {e}")

        sym = trade["symbol"]
        info = mt5.symbol_info(sym)
        if info is None:
            return None
        price = info.bid if trade["direction"] == "BUY" else info.ask
        return self._make_result(trade, price, None, "UNKNOWN")

    def _make_result(self, trade: dict, exit_price: float, profit: Optional[float],
                     source: str) -> dict:
        entry = trade["entry_price"]
        sl = trade["sl"]
        tp = trade["tp"]
        direction = trade["direction"]

        if profit is not None:
            pnl = round(profit, 2)
        else:
            if direction == "BUY":
                pnl = round(exit_price - entry, 5)
            else:
                pnl = round(entry - exit_price, 5)

        result = "WIN" if pnl > 0 else "LOSS"
        if abs(pnl) < 0.0001:
            result = "BREAKEVEN"

        sl_dist = abs(entry - sl)
        mfe = 0.0
        if sl_dist > 0:
            mfe = round(abs(pnl) / sl_dist, 2)

        bars = None
        return {
            "exit_price": exit_price,
            "pnl": pnl,
            "result": result,
            "mfe_atr": mfe,
            "bars_to_exit": bars,
            "exit_reason": source,
        }

    def _calc_atr(self, candles: list, period: int = 14) -> float:
        return calc_atr(candles, period)
