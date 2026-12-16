import time
from datetime import datetime, timezone
import MetaTrader5 as mt5
from typing import Optional
from modules.logger import Logger
from modules.execution_guards import filling_candidates, validate_stops

class MT5Connector:
    def __init__(self, config):
        self.cfg = config
        mt5_cfg = config.get("mt5")
        self._server = mt5_cfg["server"]
        self._timeout = mt5_cfg.get("timeout", 10000)
        self._retry_delays = mt5_cfg.get("retry_delays", [5, 10, 20])
        self._heartbeat_interval = mt5_cfg.get("heartbeat_interval", 5)
        self._connected = False
        self._login = mt5_cfg.get("login", 0)
        self._password = mt5_cfg.get("password", "")
        self._last_heartbeat = 0
        self.log = Logger.get_logger("mt5_connector")

    @property
    def is_connected(self):
        return self._connected

    def connect(self) -> bool:
        try:
            if not mt5.initialize():
                err = mt5.last_error()
                self.log.error(f"MT5 initialize failed: {err}")
                return False

            if self._login and self._password:
                self.log.info(f"Attempting login with user {self._login} to {self._server}")
                authorized = mt5.login(self._login, password=self._password,
                                       server=self._server)
                if not authorized:
                    err = mt5.last_error()
                    self.log.error(f"MT5 login failed: {err}")
                    self.log.warning("Verify: credentials correct, terminal running, server name exact")
                    mt5.shutdown()
                    return False
                self.log.info(f"Logged in to {self._server}")
            else:
                if not self._login:
                    self.log.info("MT5_LOGIN no definido; usando sesion existente del terminal")
                self.log.info(f"Connected to MT5 terminal ({self._server}) without login")

            terminal = mt5.terminal_info()
            self._connected = terminal is not None
            self._last_heartbeat = time.time()
            if self._connected:
                self.log.info(f"Terminal: {terminal.name}")
            return self._connected
        except Exception as e:
            self.log.error(f"Unexpected error in connect(): {e}", exc_info=True)
            return False

    def reconnect(self) -> bool:
        self.log.warning("Attempting reconnection...")
        mt5.shutdown()
        time.sleep(1)
        for delay in self._retry_delays:
            if self.connect():
                self.log.info(f"Reconnected after {delay}s delay")
                return True
            self.log.warning(f"Reconnect attempt failed, retrying in {delay}s...")
            time.sleep(delay)
        self.log.error("All reconnection attempts failed")
        return False

    def ensure_connection(self) -> bool:
        now = time.time()
        if now - self._last_heartbeat < self._heartbeat_interval:
            return self._connected

        self._last_heartbeat = now
        if not mt5.terminal_info():
            self._connected = False
            return self.reconnect()
        self._connected = True
        return True

    def _select_symbol(self, symbol: str) -> bool:
        info = mt5.symbol_info(symbol)
        if info is None:
            self.log.warning(f"Symbol {symbol} not found in terminal")
            return False
        if not info.visible:
            mt5.symbol_select(symbol, True)
        return True

    def _ensure_symbol_data(self, symbol: str) -> bool:
        if not self._select_symbol(symbol):
            return False

        for attempt in range(3):
            mt5.symbol_select(symbol, True)
            tick = mt5.symbol_info_tick(symbol)
            if tick is not None and getattr(tick, 'bid', 0) != 0:
                return True
            try:
                now = datetime.now(timezone.utc)
                mt5.copy_ticks_from(symbol, now, 1, mt5.COPY_TICKS_ALL)
            except Exception as e:
                self.log.debug(f"Tick preload failed for {symbol}: {e}")
            time.sleep(0.25)

        return True

    def get_rates(self, symbol: str, timeframe: int, count: int = 200):
        if not self._ensure_symbol_data(symbol):
            return None

        rates = mt5.copy_rates_from_pos(symbol, timeframe, 0, count)
        if rates is None or len(rates) == 0:
            # Reintentar una vez si el símbolo acaba de seleccionarse o no tiene datos cargados aún.
            time.sleep(0.2)
            mt5.symbol_select(symbol, True)
            mt5.symbol_info_tick(symbol)
            rates = mt5.copy_rates_from_pos(symbol, timeframe, 0, count)

        if rates is None or len(rates) == 0:
            try:
                end = datetime.now()
                rates = mt5.copy_rates_from(symbol, timeframe, end, count)
            except Exception as e:
                self.log.debug(f"Fallback copy_rates_from failed: {e}")
                rates = None

        if rates is None or len(rates) == 0:
            self.log.warning(f"No rates for {symbol} TF={timeframe}")
            return None

        return rates

    def get_ticks(self, symbol: str, count: int = 500):
        if not self._ensure_symbol_data(symbol):
            return None
        now = datetime.now(timezone.utc)
        ticks = mt5.copy_ticks_from(symbol, now, count)
        if ticks is None or len(ticks) == 0:
            self.log.debug(f"No tick history for {symbol} (normal for synthetic indices)")
            return None
        return ticks

    def get_last_tick(self, symbol: str):
        if not self._ensure_symbol_data(symbol):
            return None
        tick = mt5.symbol_info_tick(symbol)
        return tick

    def get_symbol_info(self, symbol: str):
        self._select_symbol(symbol)
        return mt5.symbol_info(symbol)

    def list_available_symbols(self, filter_text: str = ""):
        symbols = mt5.symbols_get()
        if symbols is None:
            return []
        names = [s.name for s in symbols]
        if filter_text:
            names = [n for n in names if filter_text.lower() in n.lower()]
        return sorted(names)

    def trading_enabled(self) -> tuple:
        """True si el terminal y la cuenta permiten enviar órdenes ahora mismo."""
        if not self.ensure_connection():
            return False, "sin conexión con MT5"
        terminal = mt5.terminal_info()
        if terminal is None:
            return False, f"terminal_info no disponible: {mt5.last_error()}"
        if not terminal.trade_allowed:
            return False, ("AutoTrading (Algo Trading) está desactivado en el "
                           "terminal MT5; actívalo en la barra superior")
        account = mt5.account_info()
        if account is None:
            return False, "account_info no disponible"
        if not account.trade_allowed:
            return False, f"la cuenta {account.login} tiene el trading deshabilitado"
        if hasattr(account, "trade_expert") and not account.trade_expert:
            return False, f"la cuenta {account.login} no permite trading experto"
        return True, (f"cuenta {account.login} ({account.server}), "
                      f"trade_allowed=True")

    def send_order(self, symbol: str, order_type: int, volume: float,
                   price: float, sl: float, tp: float,
                   comment: str = "RadarSignal") -> dict:
        deviation = self.cfg.get("execution.max_slippage", 10)

        info = mt5.symbol_info(symbol)
        if info is None:
            self.log.error(f"symbol_info no disponible para {symbol}")
            return {"retcode": -1, "error": f"symbol_info no disponible para {symbol}",
                    "fatal": True}

        direction = "BUY" if order_type == mt5.ORDER_TYPE_BUY else "SELL"
        ok, reason = validate_stops(direction, price, sl, tp, info)
        if not ok:
            self.log.error(f"Stops rechazados en local para {symbol}: {reason}")
            return {"retcode": mt5.TRADE_RETCODE_INVALID_STOPS,
                    "error": f"Stops inválidos: {reason}", "fatal": True}

        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": symbol,
            "volume": volume,
            "type": order_type,
            "price": price,
            "sl": sl,
            "tp": tp,
            "deviation": deviation,
            "magic": 202505,
            "comment": comment,
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": None,
        }

        # El símbolo solo acepta ciertos modos de filling; se prueban en orden
        # de preferencia y se corta en cuanto uno es rechazado por otra causa.
        last = None
        for filling in filling_candidates(info):
            request["type_filling"] = filling
            result = mt5.order_send(request)
            if result is None:
                err = mt5.last_error()
                self.log.error(f"Order send failed: {err}")
                return {"retcode": -1, "error": str(err), "fatal": True}
            if result.retcode == mt5.TRADE_RETCODE_DONE:
                return {
                    "retcode": result.retcode,
                    "ticket": result.order,
                    "volume": result.volume,
                    "price": result.price,
                    "comment": result.comment,
                }
            last = result
            self.log.error(f"Order rejected: retcode={result.retcode}, "
                           f"comment={result.comment} (filling={filling})")
            if result.retcode != mt5.TRADE_RETCODE_INVALID_FILL:
                break

        return {
            "retcode": last.retcode,
            "ticket": 0,
            "volume": 0.0,
            "price": 0.0,
            "comment": last.comment,
            "fatal": last.retcode in (mt5.TRADE_RETCODE_INVALID_FILL,
                                      mt5.TRADE_RETCODE_INVALID_STOPS),
        }

    def disconnect(self):
        mt5.shutdown()
        self._connected = False
        self.log.info("Disconnected from MT5")
