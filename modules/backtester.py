import json, csv
from pathlib import Path
from datetime import datetime, timedelta
from typing import Any, Optional
import numpy as np
import MetaTrader5 as mt5
from modules.logger import Logger
from modules.data_capture import _to_obj
from modules.indicators import calc_atr, measure_candle, sym_setting
from modules.deriv_fetcher import DerivFetcher
from modules.spike_analyzer import SpikeAnalyzer
from modules.regime_detector import RegimeDetector

MT5_MAX_BARS = 50000
CSV_DIR = Path(__file__).parent.parent / "data" / "csv"


class Backtester:
    def __init__(self, config: Any, storage: Any, data_capture: Any):
        self.cfg = config
        self.storage = storage
        self.dc = data_capture
        self.log = Logger.get_logger("backtester")
        self.spike_analyzer = SpikeAnalyzer()
        self.regime_detector = RegimeDetector()

    def _fetch_rates_safe(
        self, symbol: str, date_from: datetime, date_to: datetime
    ) -> Optional[np.ndarray]:
        self.log.info(f"Estimated bars needed: ~{int((date_to - date_from).total_seconds() / 60)}")

        rates = self._load_rates_from_db(symbol, date_from, date_to)
        if rates is not None:
            return rates

        rates = self._load_rates_from_csv(symbol, date_from, date_to)
        if rates is not None:
            return rates

        # MT5 es la fuente fiable (mismo bróker y datos locales). Deriv WS
        # queda como último recurso: desde algunas redes devuelve HTTP 520 y
        # antes abortaba el backtest en vez de caer a MT5.
        try:
            rates = self._fetch_rates_from_mt5(symbol, date_from, date_to)
            if rates is not None:
                return rates
        except Exception as e:
            self.log.warning(f"MT5 fetch failed: {e}")

        try:
            rates = self._load_rates_from_deriv(symbol, date_from, date_to)
            if rates is not None:
                return rates
        except Exception as e:
            self.log.warning(f"Deriv fetch failed: {e}")

        return None

    def _save_rates_to_db(self, symbol: str, arr: np.ndarray,
                          source: str) -> None:
        try:
            rows = [
                (symbol, int(r["time"]), float(r["open"]), float(r["high"]),
                 float(r["low"]), float(r["close"]), int(r["tick_volume"]),
                 int(r["spread"]), int(r["real_volume"]), "M1")
                for r in arr
            ]
            saved = self.storage.save_rates_batch(rows)
            self.log.info(f"{source}: saved {saved} bars to local DB")
        except Exception as e:
            self.log.warning(f"{source}: failed to save to DB: {e}")

    def _load_rates_from_db(self, symbol: str, date_from: datetime,
                            date_to: datetime) -> Optional[np.ndarray]:
        rows = self.storage.get_rates_range(symbol, date_from, date_to)
        if not rows:
            return None
        dtype = np.dtype([
            ("time", "i8"), ("open", "f8"), ("high", "f8"),
            ("low", "f8"), ("close", "f8"), ("tick_volume", "i8"),
            ("spread", "i8"), ("real_volume", "i8"),
        ])
        arr = np.array([(r["time"], r["open"], r["high"], r["low"],
                         r["close"], r["tick_volume"], r["spread"], r["real_volume"])
                        for r in rows], dtype=dtype)
        arr.sort(order="time")
        self.log.info(f"Local DB: {len(arr)} bars for {symbol} "
                      f"({datetime.fromtimestamp(arr[0]['time']).date()} -> "
                      f"{datetime.fromtimestamp(arr[-1]['time']).date()})")
        return arr

    def _load_rates_from_csv(self, symbol: str, date_from: datetime,
                             date_to: datetime) -> Optional[np.ndarray]:
        safe_name = symbol.replace(" ", "_").replace("/", "_")
        csv_path = CSV_DIR / f"{safe_name}_M1.csv"
        if not csv_path.exists():
            return None

        dtype = np.dtype([
            ("time", "i8"), ("open", "f8"), ("high", "f8"),
            ("low", "f8"), ("close", "f8"), ("tick_volume", "i8"),
            ("spread", "i8"), ("real_volume", "i8"),
        ])
        rows = []
        try:
            with open(csv_path, encoding="utf-8-sig") as f:
                reader = csv.reader(f)
                header = next(reader, None)
                for line in reader:
                    if len(line) < 6:
                        continue
                    try:
                        dt_str = f"{line[0].strip()} {line[1].strip()}"
                        ts = int(datetime.strptime(dt_str, "%Y.%m.%d %H:%M").timestamp())
                    except ValueError:
                        try:
                            ts = int(datetime.strptime(dt_str, "%Y-%m-%d %H:%M").timestamp())
                        except ValueError:
                            continue
                    if ts < date_from.timestamp() or ts > date_to.timestamp():
                        continue
                    o, h, l, c = float(line[2]), float(line[3]), float(line[4]), float(line[5])
                    tv = int(line[6]) if len(line) > 6 else 0
                    sp = int(line[8]) if len(line) > 8 else 0
                    rv = int(line[7]) if len(line) > 7 else 0
                    rows.append((ts, o, h, l, c, tv, sp, rv))
        except Exception as e:
            self.log.warning(f"CSV read error: {e}")
            return None

        if not rows:
            return None
        arr = np.array(rows, dtype=dtype)
        arr.sort(order="time")
        self.log.info(f"CSV ({csv_path.name}): {len(arr)} bars for {symbol}")
        return arr

    def _load_rates_from_deriv(self, symbol: str, date_from: datetime,
                               date_to: datetime) -> Optional[np.ndarray]:
        df = DerivFetcher(self.storage)
        df.set_logger(lambda msg: self.log.info(f"Deriv: {msg}"))
        try:
            arr = df.fetch_rates(symbol, date_from, date_to)
        except Exception as e:
            self.log.warning(f"Deriv: fetch failed ({e}); se usará otra fuente")
            return None
        if arr is None:
            return None
        # Save fetched data to DB for future use
        self._save_rates_to_db(symbol, arr, "Deriv")
        self.log.info(f"Deriv: {len(arr)} bars for {symbol}")
        return arr

    def _fetch_rates_from_mt5(self, symbol: str, date_from: datetime,
                              date_to: datetime) -> Optional[np.ndarray]:
        chunk_days = max(1, int(MT5_MAX_BARS * 0.85 / 1440))
        cursor = date_from
        first_chunk = True
        all_rates = None
        while cursor < date_to:
            chunk_end = min(cursor + timedelta(days=chunk_days), date_to)
            rates = mt5.copy_rates_range(symbol, mt5.TIMEFRAME_M1, cursor, chunk_end)
            if rates is not None and len(rates) > 0:
                if first_chunk:
                    all_rates = rates.copy()
                    first_chunk = False
                else:
                    all_rates = np.concatenate([all_rates, rates])
                self.log.info(f"  Chunk {cursor.date()} -> {chunk_end.date()}: "
                              f"{len(rates)} bars")
            else:
                self.log.warning(f"Empty chunk {cursor.date()} -> {chunk_end.date()}, "
                                 f"retrying with smaller step...")
                smaller = cursor + timedelta(days=max(1, chunk_days // 2))
                rates = mt5.copy_rates_range(symbol, mt5.TIMEFRAME_M1, cursor, smaller)
                if rates is not None and len(rates) > 0:
                    if first_chunk:
                        all_rates = rates.copy()
                        first_chunk = False
                    else:
                        all_rates = np.concatenate([all_rates, rates])
                    self.log.info(f"  Retry chunk {cursor.date()} -> {smaller.date()}: "
                                  f"{len(rates)} bars")
                    chunk_end = smaller
                else:
                    self.log.warning(f"No data for {cursor.date()}, skipping ahead...")
                    chunk_end = cursor + timedelta(days=1)
            cursor = chunk_end

        if first_chunk or all_rates is None:
            return None

        all_rates.sort(order="time")
        total_bars = len(all_rates)
        self.log.info(f"MT5 fetch: {total_bars} bars total "
                      f"({(all_rates[-1]['time'] - all_rates[0]['time']) / 60:.0f} min span)")

        earliest = datetime.fromtimestamp(all_rates[0]["time"])
        if earliest > date_from:
            self.log.warning(f"Data starts at {earliest}, requested from {date_from} "
                             f"(gap: {(earliest - date_from).days}d)")
        self._save_rates_to_db(symbol, all_rates, "MT5")
        return all_rates

    def _compute_bars_hold(self, atr: float, entry_price: float) -> int:
        cfg_hold = self.cfg.get("safety.max_bars_hold", 1)
        if isinstance(cfg_hold, dict):
            return cfg_hold.get("default", 1)
        if cfg_hold != 1:
            return cfg_hold
        dynamic = max(3, int(atr / (entry_price * 0.0001 + 1e-10)))
        return min(dynamic, 30)

    def run(self, symbol: str, date_from: str, date_to: str) -> dict:
        self.log.info(f"Running backtest {symbol} {date_from} -> {date_to}")
        utc_from = datetime.fromisoformat(date_from)
        utc_to = datetime.fromisoformat(date_to)

        if utc_from >= utc_to:
            return self._empty_result(symbol, date_from, date_to,
                                      "date_from must be before date_to")

        rates = self._fetch_rates_safe(symbol, utc_from, utc_to)
        if rates is None or len(rates) < 20:
            self.log.warning(f"Insufficient data: {len(rates) if rates is not None else 0} bars")
            return self._empty_result(symbol, date_from, date_to, "Insufficient data")

        rates_list = _to_obj(rates)
        self.log.info(f"Loaded {len(rates_list)} M1 bars for {symbol}")
        if rates_list:
            t0 = datetime.fromtimestamp(rates_list[0].time)
            t1 = datetime.fromtimestamp(rates_list[-1].time)
            self.log.info(f"Date range: {t0} -> {t1}")
            self.log.info(f"First close: {rates_list[0].close}, Last close: {rates_list[-1].close}")

        trades = []
        near_misses = 0
        filter_stats = {
            "low_body_atr": 0, "high_body_ratio": 0, "low_room": 0,
            "low_range": 0, "bad_shadow": 0, "bad_close_pos": 0,
            "bad_hour": 0, "low_prob": 0, "candle_none": 0, "atr_zero": 0,
        }
        balance = 10000
        peak_balance = balance
        max_dd = 0
        wins = 0
        losses = 0
        hit_sl = 0
        hit_tp = 0
        expired = 0
        buy_count = 0
        sell_count = 0
        risk_pct = self.cfg.get("safety.risk_per_trade_pct", 0.5) / 100.0
        max_dd_pct = self.cfg.get("safety.max_drawdown_pct", 15.0)
        dd_stopped = False
        timing_log = []
        detailed_trades = []
        trade_counter = 0

        for i in range(20, len(rates_list)):
            if dd_stopped:
                break
            dd_current = (peak_balance - balance) / peak_balance * 100
            if dd_current > max_dd_pct:
                self.log.warning(f"Max drawdown {max_dd_pct}% reached, stopping")
                dd_stopped = True
                break
            lookback = max(20, self.cfg.get("engine.trend_lookback_m15", 3) * 15 + 5)
            window = rates_list[i - lookback:i]
            current = rates_list[i]

            signal = self._simulate_signal(window, current, rates_list, i,
                                             symbol,
                                             track_near_miss=True,
                                             filter_stats=filter_stats)
            if signal is None:
                near_misses += 1
                continue
            if not signal:
                continue

            sl, tp = signal["sl"], signal["tp"]
            entry = signal["entry"]
            direction = signal["direction"]
            if direction == "BUY":
                buy_count += 1
            else:
                sell_count += 1

            start_bar = i + 1
            if start_bar >= len(rates_list):
                continue
            max_bar = min(start_bar + 60, len(rates_list))
            rr = signal.get("rr", 1.5)
            risk_amount = balance * risk_pct

            c = signal["candle"]
            move_consumed = c["body_ratio"]
            body_atr = c["body_atr"]
            range_atr = c["range_atr"]
            remaining_room = c["remaining_room_atr"]
            upper_shadow = c["upper_shadow_atr"]
            lower_shadow = c["lower_shadow_atr"]
            signal_atr = c["atr"]
            bars_to_exit = None
            result_type = None
            mfe = 0
            trade_counter += 1

            pre_start = max(0, i - 5)
            pre_window = rates_list[pre_start:i]
            pre_n = len(pre_window)
            pre_green = sum(1 for r in pre_window if r.close > r.open)
            pre_body_atrs = [abs(r.close - r.open) / signal_atr for r in pre_window] if signal_atr > 0 else [0]
            pre_range_atrs = [(r.high - r.low) / signal_atr for r in pre_window] if signal_atr > 0 else [0]
            pre_avg_body_atr = float(np.mean(pre_body_atrs)) if pre_body_atrs else 0
            pre_avg_range_atr = float(np.mean(pre_range_atrs)) if pre_range_atrs else 0

            consec_green = 0
            for r in reversed(pre_window):
                if r.close > r.open:
                    consec_green += 1
                else:
                    break
            consec_red = 0
            for r in reversed(pre_window):
                if r.close < r.open:
                    consec_red += 1
                else:
                    break

            if pre_n >= 3:
                closes_ = np.array([r.close for r in pre_window], dtype=float)
                x_ = np.arange(len(closes_))
                close_slope = np.polyfit(x_, closes_, 1)[0] / signal_atr if signal_atr > 0 else 0
                bodies_ = np.array([abs(r.close - r.open) for r in pre_window], dtype=float)
                body_slope = np.polyfit(x_, bodies_, 1)[0] / signal_atr if signal_atr > 0 else 0
            else:
                close_slope = 0
                body_slope = 0

            spike_detection = self.cfg.get("detection.body_atr_threshold", 0.8)
            spike_thresh = sym_setting(symbol, spike_detection, 0.8)
            last_spike_idx = None
            for k in range(i - 1, max(0, i - 20), -1):
                bk = rates_list[k]
                bk_body = abs(bk.close - bk.open)
                if signal_atr > 0 and (bk_body / signal_atr) >= spike_thresh * 0.7:
                    last_spike_idx = k
                    break
            bars_since_spike = (i - last_spike_idx - 1) if last_spike_idx is not None else 99

            cr = current
            total_r = cr.high - cr.low
            close_pos = (cr.close - cr.low) / total_r if total_r > 0 else 0.5

            # ML features: extract from signal
            room_score_sig = signal.get("room_score", 0)
            body_score_sig = signal.get("body_score", 0)
            vol_score_sig = signal.get("vol_score", 0)
            trend_score_sig = signal.get("trend_score", 0)
            mom_score_sig = signal.get("mom_score", 0)
            trend_pct_val = signal.get("trend_pct", 0)
            trend_aligned = 1 if signal.get("aligned", False) else 0
            volatility_norm = self._compute_m5_volatility(rates_list, i, signal_atr)
            event_frequency = self._compute_event_freq_score(rates_list, i, signal_atr)
            time_since_score = self._compute_time_since_score(rates_list, i)
            tick_accel = 0.0

            dt_entry = datetime.fromtimestamp(cr.time)
            entry_hour = dt_entry.hour
            entry_dow = dt_entry.weekday()

            max_bars_hold = self._compute_bars_hold(signal_atr, entry)

            for j in range(start_bar, max_bar):
                bar = rates_list[j]
                if direction == "BUY":
                    mfe = max(mfe, (bar.high - entry))
                    if bar.low <= sl:
                        losses += 1
                        hit_sl += 1
                        bars_to_exit = j - start_bar + 1
                        result_type = "LOSS"
                        trades.append({"result": "LOSS", "exit": "SL", "pnl": -risk_amount})
                        balance -= risk_amount
                        break
                    elif bar.high >= tp:
                        wins += 1
                        hit_tp += 1
                        bars_to_exit = j - start_bar + 1
                        result_type = "WIN"
                        gain = risk_amount * rr
                        trades.append({"result": "WIN", "exit": "TP", "pnl": gain})
                        balance += gain
                        break
                    elif j - start_bar + 1 >= max_bars_hold and mfe <= 0:
                        bars_to_exit = j - start_bar + 1
                        result_type = "TIMEOUT"
                        pnl_pct = (bar.close - entry) / (entry - sl) if entry != sl else 0
                        pnl = risk_amount * pnl_pct
                        losses += 1
                        trades.append({"result": "LOSS", "exit": "TIMEOUT", "pnl": round(pnl, 2)})
                        balance += pnl
                        break
                else:
                    mfe = max(mfe, (entry - bar.low))
                    if bar.high >= sl:
                        losses += 1
                        hit_sl += 1
                        bars_to_exit = j - start_bar + 1
                        result_type = "LOSS"
                        trades.append({"result": "LOSS", "exit": "SL", "pnl": -risk_amount})
                        balance -= risk_amount
                        break
                    elif bar.low <= tp:
                        wins += 1
                        hit_tp += 1
                        bars_to_exit = j - start_bar + 1
                        result_type = "WIN"
                        gain = risk_amount * rr
                        trades.append({"result": "WIN", "exit": "TP", "pnl": gain})
                        balance += gain
                        break
                    elif j - start_bar + 1 >= max_bars_hold and mfe <= 0:
                        bars_to_exit = j - start_bar + 1
                        result_type = "TIMEOUT"
                        pnl_pct = (entry - bar.close) / (sl - entry) if sl != entry else 0
                        pnl = risk_amount * pnl_pct
                        losses += 1
                        trades.append({"result": "LOSS", "exit": "TIMEOUT", "pnl": round(pnl, 2)})
                        balance += pnl
                        break
            else:
                expired += 1
                bars_to_exit = max_bar - start_bar
                result_type = "EXPIRED"
                mfe_px = max(r.high - entry for r in rates_list[start_bar:max_bar]) if direction == "BUY" else \
                         max(entry - r.low for r in rates_list[start_bar:max_bar])
                mfe = mfe_px
                close_price = rates_list[min(max_bar - 1, len(rates_list) - 1)].close
                pnl_pct = ((close_price - entry) / (entry - sl)
                           if direction == "BUY" and entry != sl else
                           (entry - close_price) / (sl - entry) if sl != entry else 0)
                pnl = risk_amount * pnl_pct
                if pnl >= 0:
                    wins += 1
                else:
                    losses += 1
                trades.append({"result": "WIN" if pnl >= 0 else "LOSS", "pnl": pnl})
                balance += pnl

            mfe_atr = mfe / signal_atr if signal_atr > 0 else 0
            trade_result = trades[-1]
            pnl_val = trade_result.get("pnl", 0)
            timing_log.append({
                "move_consumed": move_consumed,
                "remaining_room": remaining_room,
                "body_atr": body_atr,
                "range_atr": range_atr,
                "bars_to_exit": bars_to_exit,
                "result": trade_result["result"],
            })
            detailed_trades.append({
                "trade_num": trade_counter,
                "direction": direction,
                "entry_price": round(entry, 5),
                "sl": round(sl, 5),
                "tp": round(tp, 5),
                "result": trade_result["result"],
                "pnl": round(pnl_val, 2),
                "body_ratio": round(move_consumed, 2),
                "body_atr": round(body_atr, 2),
                "range_atr": round(range_atr, 2),
                "upper_shadow_atr": round(upper_shadow, 2),
                "lower_shadow_atr": round(lower_shadow, 2),
                "remaining_room_atr": round(remaining_room, 2),
                "mfe_atr": round(mfe_atr, 2),
                "bars_to_exit": bars_to_exit,
                "atr": round(signal_atr, 4),
                "regime": signal.get("regime", ""),
                "regime_suitability": signal.get("regime_suitability", 0.5),
                "entry_time": datetime.fromtimestamp(rates_list[i].time).isoformat(),
                "pre_avg_body_atr": round(pre_avg_body_atr, 2),
                "pre_avg_range_atr": round(pre_avg_range_atr, 2),
                "pre_green_pct": round(pre_green / pre_n * 100, 0) if pre_n > 0 else 0,
                "pre_consec_green": consec_green,
                "pre_consec_red": consec_red,
                "pre_close_slope": round(close_slope, 3),
                "pre_body_slope": round(body_slope, 3),
                "close_position": round(close_pos, 2),
                "bars_since_spike": bars_since_spike,
                "hour": entry_hour,
                "dow": entry_dow,
                "volatility_norm": round(volatility_norm, 2),
                "trend_strength": round(abs(trend_pct_val) / 100, 4),
                "trend_aligned": trend_aligned,
                "event_frequency": round(event_frequency, 1),
                "time_since_last_sec": round(time_since_score, 1),
                "tick_acceleration": round(tick_accel, 4),
            })

            peak_balance = max(peak_balance, balance)
            dd = (peak_balance - balance) / peak_balance * 100
            max_dd = max(max_dd, dd)

        total = wins + losses
        winrate = (wins / total * 100) if total > 0 else 0
        gross_profit = sum(t["pnl"] for t in trades if t["pnl"] > 0)
        gross_loss = abs(sum(t["pnl"] for t in trades if t["pnl"] < 0))
        profit_factor = (gross_profit / gross_loss if gross_loss > 0
                         else float('inf') if gross_profit > 0 else 0)
        net_profit = balance - 10000

        win_trades = [t["pnl"] for t in trades if t["pnl"] > 0]
        loss_trades = [t["pnl"] for t in trades if t["pnl"] < 0]
        avg_win = round(sum(win_trades)/len(win_trades), 2) if win_trades else 0
        avg_loss = round(sum(loss_trades)/len(loss_trades), 2) if loss_trades else 0

        pnl_series = np.array([t["pnl"] for t in trades], dtype=float)
        sharpe = 0.0
        sortino = 0.0
        if len(pnl_series) > 1 and np.std(pnl_series) > 0:
            trades_per_day = 24 * 60  # ~1440 M1 bars/day
            sharpe = float(np.mean(pnl_series) / np.std(pnl_series) * np.sqrt(252 * 24))
            downside = pnl_series[pnl_series < 0]
            if len(downside) > 0:
                dd_dev = np.std(downside)
                if dd_dev > 0:
                    sortino = float(np.mean(pnl_series) / dd_dev * np.sqrt(252 * 24))

        max_consec_losses = 0
        current_streak = 0
        for t in trades:
            if t["pnl"] < 0:
                current_streak += 1
                max_consec_losses = max(max_consec_losses, current_streak)
            else:
                current_streak = 0

        expectancy = 0.0
        if total > 0:
            wr = wins / total
            expectancy = (wr * avg_win) - ((1 - wr) * avg_loss)

        monte_carlo = {}
        if len(trades) >= 10:
            n_sims = 1000
            sim_results = []
            for _ in range(n_sims):
                shuffled = np.random.permutation(pnl_series)
                sim_results.append(float(np.sum(shuffled)))
            sim_arr = np.array(sim_results)
            monte_carlo = {
                "simulations": n_sims,
                "mean": round(float(np.mean(sim_arr)), 2),
                "median": round(float(np.median(sim_arr)), 2),
                "std": round(float(np.std(sim_arr)), 2),
                "p5": round(float(np.percentile(sim_arr, 5)), 2),
                "p25": round(float(np.percentile(sim_arr, 25)), 2),
                "p75": round(float(np.percentile(sim_arr, 75)), 2),
                "p95": round(float(np.percentile(sim_arr, 95)), 2),
                "pct_positive": round(float(np.mean(sim_arr > 0) * 100), 1),
            }

        timing_avg = {}
        timing_by_result = {}
        if timing_log:
            cons = [t["move_consumed"] for t in timing_log]
            room = [t["remaining_room"] for t in timing_log]
            ba = [t["body_atr"] for t in timing_log]
            ra = [t["range_atr"] for t in timing_log]
            bars = [t["bars_to_exit"] for t in timing_log if t["bars_to_exit"] is not None]
            timing_avg = {
                "avg_move_consumed": round(float(np.mean(cons)), 2) if cons else 0,
                "avg_remaining_room_atr": round(float(np.mean(room)), 2) if room else 0,
                "avg_body_atr": round(float(np.mean(ba)), 2) if ba else 0,
                "avg_range_atr": round(float(np.mean(ra)), 2) if ra else 0,
                "avg_bars_to_exit": round(float(np.mean(bars)), 1) if bars else 0,
            }
            for res in ("WIN", "LOSS"):
                subset = [t for t in timing_log if t["result"] == res and t["move_consumed"] > 0]
                if subset:
                    timing_by_result[res] = {
                        "count": len(subset),
                        "avg_body_atr": round(float(np.mean([t["body_atr"] for t in subset])), 2),
                        "avg_move_consumed": round(float(np.mean([t["move_consumed"] for t in subset])), 2),
                        "avg_remaining_room": round(float(np.mean([t["remaining_room"] for t in subset])), 2),
                        "avg_range_atr": round(float(np.mean([t["range_atr"] for t in subset])), 2),
                        "avg_bars_to_exit": round(float(np.mean([t["bars_to_exit"] for t in subset if t["bars_to_exit"] is not None])), 1),
                    }

        params = json.dumps({
            "sl_atr_factor": self.cfg.get("risk.sl_atr_factor"),
            "tp_rr_ratio": self.cfg.get("risk.tp_rr_ratio"),
        })

        result = {
            "run_at": datetime.utcnow().isoformat(),
            "symbol": symbol,
            "date_from": date_from,
            "date_to": date_to,
            "params_json": params,
            "total_signals": len(trades),
            "near_misses": near_misses,
            "wins": wins,
            "losses": losses,
            "hit_sl": hit_sl,
            "hit_tp": hit_tp,
            "expired": expired,
            "buy_signals": buy_count,
            "sell_signals": sell_count,
            "winrate": round(winrate, 2),
            "profit_factor": round(profit_factor, 2),
            "avg_win": avg_win,
            "avg_loss": avg_loss,
            "max_drawdown": round(max_dd, 2),
            "net_profit": round(net_profit, 2),
            "sharpe_ratio": round(sharpe, 2),
            "sortino_ratio": round(sortino, 2),
            "max_consecutive_losses": max_consec_losses,
            "expectancy": round(expectancy, 2),
            "monte_carlo": monte_carlo,
            "timing": timing_avg,
            "timing_by_result": timing_by_result,
            "detailed_trades": detailed_trades,
        }

        self.storage._init_db(self.cfg.get("database.schema_file"))
        with self.storage._lock, self.storage._connect() as conn:
            cur = conn.execute("""INSERT INTO backtests
                (run_at, symbol, date_from, date_to, params_json,
                 total_signals, wins, losses, winrate,
                 profit_factor, max_drawdown, net_profit,
                 sharpe_ratio, sortino_ratio, max_consecutive_losses, expectancy)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (result["run_at"], result["symbol"], result["date_from"],
                 result["date_to"], result["params_json"],
                 result["total_signals"], result["wins"], result["losses"],
                 result["winrate"], result["profit_factor"],
                 result["max_drawdown"], result["net_profit"],
                 result.get("sharpe_ratio"), result.get("sortino_ratio"),
                 result.get("max_consecutive_losses"), result.get("expectancy")))
            backtest_id = cur.lastrowid

            for dt in detailed_trades:
                conn.execute("""INSERT INTO backtest_trades
                    (backtest_id, trade_num, symbol, direction,
                     entry_price, sl, tp, result, pnl,
                     move_consumed, upper_shadow_atr, remaining_room,
                     body_atr_ratio, range_atr_ratio, bars_to_exit, atr, entry_time)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (backtest_id, dt["trade_num"], symbol, dt["direction"],
                     dt["entry_price"], dt["sl"], dt["tp"],
                     dt["result"], dt["pnl"],
                     dt["body_ratio"], dt["upper_shadow_atr"],
                     dt["remaining_room_atr"],
                     dt["body_atr"], dt["range_atr"],
                     dt["bars_to_exit"], dt["atr"], dt["entry_time"]))

        self._write_feature_store(symbol, detailed_trades)

        if filter_stats:
            total_rejected = sum(filter_stats.values())
            reasons = " | ".join(f"{k}={v}" for k, v in sorted(filter_stats.items()) if v > 0)
            self.log.info(f"  FILTER REJECTIONS: {total_rejected} total — {reasons}")

        if detailed_trades:
            regime_counts = {}
            for dt in detailed_trades:
                r = dt.get("regime", "")
                if r:
                    regime_counts[r] = regime_counts.get(r, 0) + 1
            if regime_counts:
                regime_str = " | ".join(f"{k}={v}" for k, v in sorted(regime_counts.items()))
                self.log.info(f"  REGIMES: {regime_str}")

        self.log.info(f"Backtest complete: signals={len(trades)} "
                      f"near_misses={near_misses} "
                      f"winrate={winrate:.1f}% "
                      f"PF={profit_factor:.2f} DD={max_dd:.1f}% "
                      f"PnL={net_profit:.2f} "
                      f"Sharpe={sharpe:.2f} Sortino={sortino:.2f}")
        self.log.info(f"  DIAG: BUY={buy_count} SELL={sell_count} "
                      f"SL={hit_sl} TP={hit_tp} EXPIRED={expired}")
        self.log.info(f"  PnL: avg_win={avg_win} avg_loss={avg_loss}")
        self.log.info(f"  Expectancy={expectancy:.2f} MaxConLoss={max_consec_losses}")
        if monte_carlo:
            self.log.info(f"  MC(1000): mean={monte_carlo['mean']:.0f} "
                          f"p5={monte_carlo['p5']:.0f} p95={monte_carlo['p95']:.0f} "
                          f"pos={monte_carlo['pct_positive']:.0f}%")
        if timing_avg:
            self.log.info(f"  TIMING consumed={timing_avg['avg_move_consumed']} "
                          f"room={timing_avg['avg_remaining_room_atr']}xATR "
                          f"body_atr={timing_avg['avg_body_atr']} "
                          f"range_atr={timing_avg['avg_range_atr']} "
                          f"bars={timing_avg['avg_bars_to_exit']}")
        if detailed_trades:
            self._log_detailed_trades(detailed_trades)
        if timing_by_result:
            for res, data in timing_by_result.items():
                self.log.info(f"  {res}: body_atr={data['avg_body_atr']} "
                              f"consumed={data['avg_move_consumed']} "
                              f"room={data['avg_remaining_room']} "
                              f"range_atr={data['avg_range_atr']} "
                              f"bars={data['avg_bars_to_exit']} "
                              f"n={data['count']}")
        return result

    def _simulate_signal(
        self, window: list, current: Any, rates_list: list, current_idx: int,
        symbol: str,
        track_near_miss: bool = False,
        filter_stats: Optional[dict] = None,
    ) -> Optional[dict]:
        if filter_stats is None:
            filter_stats = {}

        atr_period = self.cfg.get("engine.atr_period", 14)
        atr = calc_atr(window, atr_period)
        if atr <= 0:
            filter_stats["atr_zero"] = filter_stats.get("atr_zero", 0) + 1
            return {}

        c = measure_candle(current, atr)
        if c is None:
            filter_stats["candle_none"] = filter_stats.get("candle_none", 0) + 1
            return {}

        body_thresh = sym_setting(symbol, self.cfg.get("detection.body_atr_threshold"), 0.8)
        ratio_thresh = sym_setting(symbol, self.cfg.get("detection.max_body_ratio"), 0.6)
        room_thresh = sym_setting(symbol, self.cfg.get("detection.min_remaining_room_atr"), 0.6)
        range_thresh = sym_setting(symbol, self.cfg.get("detection.min_range_atr"), 0)
        if c["range_atr"] < range_thresh:
            filter_stats["low_range"] = filter_stats.get("low_range", 0) + 1
            if track_near_miss and c["range_atr"] >= range_thresh * 0.75:
                return None
            return {}
        if c["body_ratio"] > ratio_thresh:
            filter_stats["high_body_ratio"] = filter_stats.get("high_body_ratio", 0) + 1
            if track_near_miss and c["body_ratio"] <= ratio_thresh * 1.1:
                return None
            return {}
        if c["remaining_room_atr"] < room_thresh:
            filter_stats["low_room"] = filter_stats.get("low_room", 0) + 1
            if track_near_miss and c["remaining_room_atr"] >= room_thresh * 0.6:
                return None
            return {}

        direction = c["direction"]
        shadow_thresh = sym_setting(symbol, self.cfg.get("detection.max_lower_shadow_atr"), 0.05)
        if direction == "BUY":
            if c.get("lower_shadow_atr", 1) >= shadow_thresh:
                filter_stats["bad_shadow"] = filter_stats.get("bad_shadow", 0) + 1
                if track_near_miss and c["lower_shadow_atr"] < shadow_thresh * 2:
                    return None
                return {}
            close_pos_thresh = sym_setting(symbol, self.cfg.get("detection.max_close_position"), 0.60)
            if c.get("close_position", 1) >= close_pos_thresh:
                filter_stats["bad_close_pos"] = filter_stats.get("bad_close_pos", 0) + 1
                if track_near_miss and c["close_position"] < close_pos_thresh + 0.05:
                    return None
                return {}
        else:
            if c.get("upper_shadow_atr", 1) >= shadow_thresh:
                filter_stats["bad_shadow"] = filter_stats.get("bad_shadow", 0) + 1
                if track_near_miss and c["upper_shadow_atr"] < shadow_thresh * 2:
                    return None
                return {}
            close_pos_min = sym_setting(symbol, self.cfg.get("detection.min_close_position_sell"), 0.40)
            if c.get("close_position", 0) <= close_pos_min:
                filter_stats["bad_close_pos"] = filter_stats.get("bad_close_pos", 0) + 1
                if track_near_miss and c["close_position"] > close_pos_min - 0.10:
                    return None
                return {}

        allowed = self.cfg.get("detection.allowed_hours_utc", list(range(24)))
        candle_hour = datetime.fromtimestamp(current.time).hour
        if candle_hour not in allowed:
            filter_stats["bad_hour"] = filter_stats.get("bad_hour", 0) + 1
            if track_near_miss and candle_hour == max(allowed) + 1:
                return None
            return {}

        baseline = self.cfg.get("probability.baseline_score", 15)

        regime_enabled = self.cfg.get("regime.enabled", True)
        regime_info = self.regime_detector.classify(rates_list, current_idx, atr) if regime_enabled else {}
        regime_adj = self.regime_detector.regime_adjustment(
            regime_info.get("regime", "QUIET"), direction,
            regime_info.get("metrics", {}).get("trend_dir", "NONE"),
            regime_info.get("suitability", 0.5),
        ) if regime_enabled else {}
        if regime_adj.get("skip", False):
            filter_stats["regime_skip"] = filter_stats.get("regime_skip", 0) + 1
            return {}

        room_score = min(80, max(baseline, c["remaining_room_atr"] * 25))
        body_score = min(60, max(baseline, c["body_atr"] * 30))

        range_val = c.get("range_atr", 0)
        if range_val > 1.5:
            vol_score = 50
        elif range_val > 1.0:
            vol_score = 40
        elif range_val > 0.6:
            vol_score = 30
        else:
            vol_score = baseline

        closes = np.array([c.close for c in window])
        trend_lookback = self.cfg.get("engine.trend_lookback_m15", 3) * 15
        if len(closes) > trend_lookback:
            trend_pct = (current.close - closes[-trend_lookback]) / closes[-trend_lookback] * 100
        else:
            trend_pct = 0
        trend_dir = "BULLISH" if trend_pct > 0 else "BEARISH"
        aligned = (direction == "BUY" and trend_dir == "BULLISH") or \
                  (direction == "SELL" and trend_dir == "BEARISH")

        trend_bonus = self.cfg.get("engine.trend_bonus", 10)
        trend_penalty = self.cfg.get("engine.trend_penalty", 20)
        if aligned:
            trend_score = min(100, baseline + trend_bonus + abs(trend_pct) * 3)
            mom_score = baseline + 8
        else:
            trend_score = max(0, baseline - trend_penalty)
            mom_score = baseline

        score_mult = regime_adj.get("score_mult", 1.0)
        w = self.cfg.get("probability.weights", {})
        prob = (
            (room_score * w.get("room", 0.20)
             + body_score * 0.15
             + vol_score * w.get("volatility", 0.15)
             + trend_score * w.get("trend", 0.15)
             + mom_score * w.get("momentum", 0.10)
             + baseline * (w.get("distance", 0.10) + w.get("frequency", 0.10)
                           + w.get("ticks", 0.05) + w.get("time_since", 0.15)))
            * score_mult
        )
        prob = max(0, min(100, round(prob, 1)))

        min_prob = self.cfg.get(f"signals.min_probability.{symbol}",
                                self.cfg.get("signals.min_probability", 25))
        if prob < min_prob:
            filter_stats["low_prob"] = filter_stats.get("low_prob", 0) + 1
            if track_near_miss and prob >= min_prob * 0.6:
                return None
            return {}

        entry = current.close
        sym_sl_factor = sym_setting(symbol, self.cfg.get("risk.sl_atr_factor_per_symbol"), None)
        sl_multiple = sym_sl_factor if sym_sl_factor is not None else self.cfg.get("risk.sl_atr_factor", 0.8)
        sl_adjust = regime_adj.get("sl_adjust", 1.0)
        sl_multiple = sl_multiple * sl_adjust
        tp_rr = self.cfg.get("risk.tp_rr_ratio", 1.5)
        dyn = self.spike_analyzer.compute_sl_tp(atr, direction, sl_multiple, tp_rr)
        sl_dist = max(dyn["sl_dist"], 0.0005)
        tp_dist = max(dyn["tp_dist"], 0.0005)

        if direction == "BUY":
            sl = round(entry - sl_dist, 5)
            tp = round(entry + tp_dist, 5)
        else:
            sl = round(entry + sl_dist, 5)
            tp = round(entry - tp_dist, 5)

        rr = tp_dist / sl_dist if sl_dist > 0 else 1.5
        return {"direction": direction, "entry": entry, "sl": sl, "tp": tp,
                "rr": round(rr, 2),
                "candle": c,
                "room_score": room_score, "body_score": body_score,
                "vol_score": vol_score, "trend_score": trend_score,
                "mom_score": mom_score, "trend_pct": trend_pct,
                "aligned": aligned,
                "regime": regime_info.get("regime", ""),
                "regime_suitability": regime_info.get("suitability", 0.5),
                "regime_score_mult": score_mult}

    def _write_feature_store(self, symbol: str, trades: list):
        if not trades:
            return
        count = 0
        now_ts = datetime.utcnow().isoformat()
        with self.storage._lock, self.storage._connect() as conn:
            for t in trades:
                try:
                    body_score = min(50, max(0, t.get("body_atr", 0) * 25))
                    room_score = min(40, max(0, t.get("remaining_room_atr", 0) * 20))
                    prob_score = min(100, body_score + room_score)
                    result = t.get("result", "LOSS")
                    if result not in ("WIN", "LOSS"):
                        continue
                    conn.execute(
                        """INSERT INTO feature_store
                           (signal_id, trade_id, detected_at, symbol, direction,
                            body_atr_ratio, body_ratio, range_atr_ratio,
                            remaining_room_atr, upper_shadow_atr, lower_shadow_atr,
                            close_position, atr_m1, atr_m5,
                            volatility_norm, trend_strength, trend_aligned,
                            event_frequency, time_since_last_sec, tick_acceleration,
                            hour, dow,
                            pre_avg_body_atr, pre_avg_range_atr,
                            pre_green_pct, pre_consec_green, pre_close_slope,
                            bars_since_spike,
                            body_atr_score, room_score, prob_score, rr_ratio,
                            result, pnl, mfe_atr, bars_to_exit, exit_reason)
                           VALUES (NULL, NULL, ?,?,?,
                                   ?,?,?,
                                   ?,?,?,
                                   ?,?,?,
                                   ?,?,?,
                                   ?,?,?,
                                   ?,?,
                                   ?,?,
                                   ?,?,?,
                                   ?,
                                   ?,?,?,?,
                                   ?,?,?,?,?)""",
                        (
                            t.get("entry_time", now_ts),
                            symbol,
                            t.get("direction"),
                            t.get("body_atr"),
                            t.get("body_ratio"),
                            t.get("range_atr"),
                            t.get("remaining_room_atr"),
                            t.get("upper_shadow_atr"),
                            t.get("lower_shadow_atr"),
                            t.get("close_position", 0.5),
                            t.get("atr"),
                            t.get("atr"),
                            t.get("volatility_norm", 0),
                            t.get("trend_strength", 0),
                            t.get("trend_aligned", 0),
                            t.get("event_frequency", 0),
                            t.get("time_since_last_sec", 0),
                            t.get("tick_acceleration", 0),
                            t.get("hour", 0),
                            t.get("dow", 0),
                            t.get("pre_avg_body_atr", 0),
                            t.get("pre_avg_range_atr", 0),
                            t.get("pre_green_pct", 50),
                            t.get("pre_consec_green", 0),
                            t.get("pre_close_slope", 0),
                            t.get("bars_since_spike", 99),
                            round(body_score, 1),
                            round(room_score, 1),
                            round(prob_score, 1),
                            self.cfg.get("risk.tp_rr_ratio", 1.5),
                            result,
                            t.get("pnl", 0),
                            t.get("mfe_atr", 0),
                            t.get("bars_to_exit"),
                            "BACKTEST",
                        ),
                    )
                    count += 1
                except Exception:
                    continue
        if count > 0:
            self.log.info(f"Wrote {count} backtest trades to feature_store")

    def _compute_m5_volatility(self, rates_list: list, i: int, atr: float) -> float:
        if atr <= 0 or i < 15:
            return 0.0
        start = max(0, i - 15)
        recent = rates_list[start:i]
        if len(recent) < 5:
            return 0.0
        ranges = []
        for j in range(0, len(recent), 5):
            group = recent[j:j+5]
            if len(group) < 2:
                continue
            ranges.append((max(r.high for r in group) - min(r.low for r in group)) / atr)
        return float(np.mean(ranges)) if ranges else 0.0

    def _compute_event_freq_score(self, rates_list: list, i: int, atr: float) -> float:
        if atr <= 0 or i < 2:
            return 0.0
        start = max(0, i - 30)
        recent = rates_list[start:i]
        if not recent:
            return 0.0
        count = sum(1 for r in recent if abs(r.close - r.open) / atr > 0.3)
        return min(100.0, count * 10)

    def _compute_time_since_score(self, rates_list: list, i: int) -> float:
        if i < 1:
            return 0.0
        last_event = None
        for j in range(i - 1, max(0, i - 100), -1):
            r = rates_list[j]
            body_pct = abs(r.close - r.open) / (r.high - r.low) if (r.high - r.low) > 0 else 0
            if body_pct > 0.5:
                last_event = j
                break
        if last_event is None:
            return 15.0
        secs = rates_list[i].time - rates_list[last_event].time
        hours = secs / 3600
        return min(70.0, max(15.0, hours * 12))

    def _empty_result(self, symbol: str, date_from: str, date_to: str, reason: str) -> dict:
        return {
            "run_at": datetime.utcnow().isoformat(),
            "symbol": symbol,
            "date_from": date_from,
            "date_to": date_to,
            "params_json": "{}",
            "total_signals": 0,
            "wins": 0, "losses": 0,
            "winrate": 0, "profit_factor": 0,
            "max_drawdown": 0, "net_profit": 0,
            "error": reason,
        }

    def _log_detailed_trades(self, trades_list: list):
        self.log.info("  -- DETAILED TRADES --")
        for t in trades_list:
            self.log.info(
                f"  #{t['trade_num']} {t['direction']} "
                f"body_atr={t['body_atr']} "
                f"ratio={t['body_ratio']} "
                f"room={t['remaining_room_atr']} "
                f"upper_shadow={t['upper_shadow_atr']} "
                f"lower_shadow={t['lower_shadow_atr']} "
                f"range_atr={t['range_atr']} "
                f"mfe={t['mfe_atr']}xATR "
                f"bars={t['bars_to_exit']} "
                f"=> {t['result']} pnl={t['pnl']}"
            )
        self.log.info("  ----------------")
