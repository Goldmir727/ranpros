import time
from datetime import datetime
from typing import Any, Optional
import MetaTrader5 as mt5
from modules.logger import Logger
from modules.execution_guards import signal_expired


class Executor:
    def __init__(self, config: Any, mt5_connector: Any, risk_manager: Any, storage: Any):
        self.cfg = config
        self.mt5 = mt5_connector
        self.risk_manager = risk_manager
        self.storage = storage
        self.log = Logger.get_logger("executor")
        exec_cfg = config.get("execution")
        self._max_retries: int = exec_cfg.get("max_retries", 3)
        self._retry_delay: float = exec_cfg.get("retry_delay_ms", 500) / 1000

    def _calculate_volume(self, signal: dict) -> Optional[float]:
        account_info = mt5.account_info()
        if account_info is None:
            self.log.warning("Cannot get account info, using default volume 0.01")
            return 0.01
        balance = account_info.balance
        sl_distance = abs(signal["suggested_price"] - signal["sl"])
        if sl_distance <= 0:
            self.log.warning("SL distance is zero, using default volume 0.01")
            return 0.01
        symbol_info = mt5.symbol_info(signal["symbol"])
        if symbol_info is None:
            self.log.warning(f"Cannot get symbol info for {signal['symbol']}, using default 0.01")
            return 0.01
        tick_value = symbol_info.trade_tick_value
        tick_size = symbol_info.trade_tick_size
        if tick_size <= 0 or tick_value <= 0:
            self.log.warning(f"Invalid tick data for {signal['symbol']}, using default 0.01")
            return 0.01
        point_value = tick_value / tick_size

        use_kelly = self.cfg.get("risk.kelly", {}).get("fraction", 0.25) > 0
        if use_kelly:
            volume = self.risk_manager.calculate_kelly_volume(
                signal, self.storage, balance, sl_distance, point_value
            )
            if volume > 0:
                multiplier = self.risk_manager.confidence_volume_multiplier(signal)
                volume = round(volume * multiplier, 2)
                volume = max(0.01, min(volume, self.cfg.get("risk.max_volume", 1.0)))
                if multiplier < 1.0:
                    self.log.info(f"Kelly vol={volume} (confidence mult={multiplier})")
                return volume

        risk_pct = self.cfg.get("safety.risk_per_trade_pct", 0.5) / 100.0
        risk_amount = balance * risk_pct
        volume = round(risk_amount / (sl_distance * point_value), 2)
        volume = max(0.01, min(volume, self.cfg.get("risk.max_volume", 1.0)))
        return volume

    def execute(self, signal: dict, volume: Optional[float] = None) -> dict:
        # Una señal vencida no se envía: el precio y los stops ya no valen.
        if signal_expired(signal):
            self.storage.update_signal_status(signal["id"], "EXPIRED")
            self.log.warning(f"Signal #{signal['id']} vencida "
                             f"(expires_at={signal.get('expires_at')}); no se envía")
            return {"success": False, "expired": True,
                    "error": "Señal vencida: no se envía orden"}

        if not self.mt5.ensure_connection():
            return {"success": False, "error": "No MT5 connection"}

        if volume is None:
            volume = self._calculate_volume(signal)

        if not self.risk_manager.validate_volume(volume):
            return {"success": False, "error": f"Invalid volume: {volume}"}

        if self.risk_manager.check_cooldown():
            return {"success": False, "error": "Cooldown active after loss"}

        symbol = signal["symbol"]
        direction = signal["direction"]
        order_type = mt5.ORDER_TYPE_BUY if direction == "BUY" else mt5.ORDER_TYPE_SELL
        price = signal["suggested_price"]
        sl = signal["sl"]
        tp = signal["tp"]

        self.log.info(f"Executing {symbol} {direction} vol={volume} @ {price} "
                      f"SL={sl} TP={tp}")

        for attempt in range(self._max_retries):
            result = self.mt5.send_order(
                symbol=symbol,
                order_type=order_type,
                volume=volume,
                price=price,
                sl=sl,
                tp=tp,
                comment=f"Radar_{signal.get('id','?')}_{direction}"
            )

            if result.get("retcode") == mt5.TRADE_RETCODE_DONE:
                self.storage.update_signal_status(signal["id"], "ACCEPTED")

                trade = {
                    "signal_id": signal["id"],
                    "opened_at": datetime.utcnow().isoformat(),
                    "symbol": symbol,
                    "direction": direction,
                    "volume": volume,
                    "entry_price": result.get("price", price),
                    "sl": sl,
                    "tp": tp,
                    "mt5_ticket": result.get("ticket"),
                    "mt5_retcode": result.get("retcode"),
                }
                trade_id = self.storage.save_trade(trade)

                self.log.info(f"Order filled: ticket={result.get('ticket')} "
                              f"trade_id={trade_id}")
                return {"success": True, "ticket": result.get("ticket"),
                        "trade_id": trade_id, "price": result.get("price"),
                        "volume": volume}

            self.log.warning(f"Order attempt {attempt+1}/{self._max_retries} "
                             f"failed: retcode={result.get('retcode')}")
            if result.get("fatal"):
                self.storage.update_signal_status(signal["id"], "REJECTED")
                self.log.error(f"Order rejected sin reintento: "
                               f"retcode={result.get('retcode')} "
                               f"{result.get('error') or result.get('comment', '')}")
                return {"success": False, "retcode": result.get("retcode"),
                        "error": result.get("error")
                        or f"Rejected: retcode={result.get('retcode')}"}
            if attempt < self._max_retries - 1:
                time.sleep(self._retry_delay)

        self.storage.update_signal_status(signal["id"], "REJECTED")
        self.log.error(f"Order rejected after {self._max_retries} attempts")
        return {"success": False,
                "error": f"Rejected after {self._max_retries} retries"}

    def reject_signal(self, signal_id: int):
        self.storage.update_signal_status(signal_id, "REJECTED")
        self.log.info(f"Signal #{signal_id} rejected by user")

    def expire_signal(self, signal_id: int):
        self.storage.update_signal_status(signal_id, "EXPIRED")
        self.log.info(f"Signal #{signal_id} expirada sin ejecutar")
