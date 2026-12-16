import json
import signal as sig
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from config.config import Config
from storage.storage import Storage
from modules.mt5_connector import MT5Connector
from modules.data_capture import DataCapture
from modules.analyzer import Analyzer
from modules.probabilistic_engine import ProbabilisticEngine
from modules.risk_manager import RiskManager
from modules.signal_generator import SignalGenerator
from modules.executor import Executor
from modules.position_manager import PositionManager
from modules.alerter import Alerter
from modules.backtester import Backtester
from modules.logger import Logger
from modules.feature_logger import FeatureLogger
from modules.calibrator import Calibrator
from modules.regime_detector import RegimeDetector
from modules.ml_predictor import MLPredictor
from modules.ml_trainer import MLTrainer
from modules.analytics import Analytics
from ui.console_ui import ConsoleUI


class RadarApp:
    def __init__(self):
        self.cfg = Config()
        self._running = True
        self._setup_signal_handlers()

        db_cfg = self.cfg.get("database")
        self.storage = Storage(db_cfg["path"], db_cfg["schema_file"])

        log_cfg = self.cfg.get("logging")
        self.log = Logger.get_logger("radar",
                                     level=log_cfg.get("level", "INFO"),
                                     file_path=log_cfg.get("file"),
                                     max_mb=log_cfg.get("max_mb", 10),
                                     backup_count=log_cfg.get("backup_count", 3))

        retention = db_cfg.get("log_retention_days", 30)
        cleaned = self.storage.cleanup(retention)
        self.log.info(f"Data cleanup: {cleaned}")

        self.mt5 = MT5Connector(self.cfg)
        self.dc = DataCapture(self.cfg, self.mt5)
        self.regime_detector = RegimeDetector(dc=self.dc, storage=self.storage)
        self.analyzer = Analyzer(self.cfg, self.dc, self.storage,
                                 regime_detector=self.regime_detector)
        self.risk_manager = RiskManager(self.cfg,
                                        regime_detector=self.regime_detector)
        self.feature_logger = FeatureLogger(self.storage)
        self.calibrator = Calibrator(self.storage)
        self.calibrator.load_active()
        self._ensure_model_binary_column()
        self.ml_predictor = MLPredictor(self.storage)
        self.ml_predictor.load_active()
        self.prob_engine = ProbabilisticEngine(self.cfg, self.analyzer,
                                                 self.dc, self.storage,
                                                 calibrator=self.calibrator,
                                                 regime_detector=self.regime_detector,
                                                 ml_predictor=self.ml_predictor)
        self.signal_gen = SignalGenerator(self.cfg, self.analyzer,
                                           self.prob_engine, self.risk_manager,
                                           self.dc, self.storage,
                                           feature_logger=self.feature_logger)
        self.executor = Executor(self.cfg, self.mt5, self.risk_manager,
                                  self.storage)
        self.pos_manager = PositionManager(self.cfg, self.mt5, self.storage,
                                             regime_detector=self.regime_detector)
        self.alerter = Alerter(self.cfg)
        self.backtester = Backtester(self.cfg, self.storage, self.dc)
        self.analytics = Analytics(self.storage, calibrator=self.calibrator)
        self.ui = ConsoleUI(self.cfg, self.signal_gen, self.executor,
                             self.alerter, self.dc, self.risk_manager,
                             self.backtester, self.storage)

        retrain = self.cfg.get("automation.retrain", {})
        self._retrain_interval: int = retrain.get("every_n_trades", 50)
        self._retrain_count: int = 0
        self._last_retrain_check: float = 0
        self._last_total_trades: int = 0
        self._daily_report_interval: int = retrain.get("daily_report_interval_min", 60)
        self._last_daily_report: float = 0

    def _setup_signal_handlers(self):
        def handler(signum, frame):
            self._running = False
        sig.signal(sig.SIGINT, handler)

    def _ensure_model_binary_column(self):
        with self.storage._lock, self.storage._connect() as conn:
            cols = [r["name"] for r in conn.execute("PRAGMA table_info(model_registry)").fetchall()]
            if "model_binary" not in cols:
                conn.execute("ALTER TABLE model_registry ADD COLUMN model_binary BLOB")
                self.log.info("Added model_binary column to model_registry")

            # La ruta ML causal guarda el vector exacto que consumio el modelo.
            fs_cols = [r["name"] for r in conn.execute("PRAGMA table_info(feature_store)").fetchall()]
            if "canonical_features_json" not in fs_cols:
                conn.execute("ALTER TABLE feature_store ADD COLUMN canonical_features_json TEXT")
                self.log.info("Added canonical_features_json column to feature_store")

    def _auto_retrain(self):
        with self.storage._lock, self.storage._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) as cnt FROM feature_store WHERE result IN ('WIN','LOSS')"
            ).fetchone()
        total = row["cnt"] if row else 0
        new_trades = total - self._last_total_trades
        if new_trades < self._retrain_interval:
            return
        self._last_total_trades = total
        self._retrain_count += 1
        self.log.info(f"Auto-retrain #{self._retrain_count}: {total} trades available")

        calib_result = self.calibrator.train(min_samples=20)
        if calib_result["status"] == "trained":
            self.log.info(f"Calibration updated: Brier={calib_result.get('brier', '?'):.4f}")

        trainer = MLTrainer(self.storage)
        ml_cfg = self.cfg.get("ml", {})
        if ml_cfg.get("enabled", False) and total >= ml_cfg.get("min_trades_for_ml", 150):
            train_result = trainer.train(min_samples=100)
            if train_result["status"] == "trained":
                old_auc = 0.0
                if self.ml_predictor.model_version:
                    with self.storage._lock, self.storage._connect() as conn:
                        old_row = conn.execute(
                            "SELECT metrics_json FROM model_registry "
                            "WHERE version=? AND model_type='lightgbm'",
                            (self.ml_predictor.model_version,)
                        ).fetchone()
                        if old_row and old_row["metrics_json"]:
                            try:
                                old_metrics = json.loads(old_row["metrics_json"])
                                old_auc = old_metrics.get("auc_roc", 0)
                            except Exception:
                                pass
                new_auc = train_result.get("auc_roc", 0)
                if new_auc >= old_auc:
                    self.log.info(f"New model {train_result['version']} activated "
                                  f"(AUC {new_auc:.3f} vs previous {old_auc:.3f})")
                    self.ml_predictor.load_active()
                else:
                    self.log.info(f"New model {train_result['version']} NOT activated "
                                  f"(AUC {new_auc:.3f} < {old_auc:.3f})")

        if self._retrain_count % 5 == 0:
            report = self.analytics.daily_report(days=7)
            if report.get("summary"):
                s = report["summary"]
                self.log.info(f"Weekly report: {s['total_trades']} trades, "
                              f"WR={s['winrate_pct']}% PF={s['profit_factor']} "
                              f"PnL={s['net_pnl']}")
                drift = report.get("feature_drift", {})
                if drift and drift.get("total_drifted", 0) >= 3:
                    self.log.warning(f"Feature drift: {drift['total_drifted']} features changed")

    def connect_mt5(self) -> bool:
        if not self.mt5.connect():
            self.log.critical("Cannot connect to MT5. Check terminal and credentials.")
            return False
        self.log.info(f"Connected to {self.cfg.get('mt5.server')}")
        symbols = self.cfg.get("symbols.active", [])
        found_any = False
        for sym in symbols:
            info = self.mt5.get_symbol_info(sym)
            if info:
                found_any = True
                self.log.info(f"  {sym}: bid={info.bid} ask={info.ask} spread={info.spread}")
            else:
                self.log.warning(f"  {sym}: NOT AVAILABLE in Market Watch")

        if not found_any:
            self.log.warning("None of the configured symbols were found.")
            self.log.info("Searching for available synthetic indices...")
            avail = self.mt5.list_available_symbols("Boom")
            avail += self.mt5.list_available_symbols("Crash")
            avail += self.mt5.list_available_symbols("Volatility")
            if avail:
                self.log.info(f"Available symbols: {sorted(set(avail))}")
            else:
                avail_all = self.mt5.list_available_symbols()
                self.log.info(f"Total symbols in terminal: {len(avail_all)}")
                self.log.info(f"First 30: {avail_all[:30]}")
        return True

    def run(self):
        self.log.info("=" * 50)
        self.log.info("Radar Probabilístico de Eventos — v1.5.0")
        self.log.info("=" * 50)

        if not self.connect_mt5():
            return

        self.ui.start()
        update_ms = self.cfg.get("ui.update_interval_ms", 1000)

        self.log.info("System ready. Monitoring synthetic indices...")
        self.log.info("Commands: h=help q=quit b=backtest")
        self.alerter.send_message(
            "Radar Started",
            f"System initialized. Monitoring {len(self.cfg.get('symbols.active', []))} symbols."
        )

        manage_positions_interval = self.cfg.get("safety.position_check_interval_ms", 5000)
        regime_log_interval = 300.0
        last_pos_check = 0
        last_regime_log = 0.0
        _last_regime = {}

        while self._running:
            try:
                if not self.mt5.ensure_connection():
                    time.sleep(1)
                    continue

                self.ui.poll_input()
                self.ui.process_pending_signals()
                self.dc.update_all()

                symbols = self.cfg.get("symbols.active", [])
                for sym in symbols:
                    try:
                        signal = self.signal_gen.process(sym)
                        if signal:
                            self.ui.show_signal(signal)
                    except Exception as e:
                        self.log.error(f"Error processing {sym}: {e}")

                self.signal_gen.expire_pending()

                now_sec = time.time()
                now_ms = now_sec * 1000

                if now_sec - last_regime_log >= regime_log_interval:
                    for sym in self.cfg.get("symbols.active", []):
                        r = self.regime_detector.detect(sym)
                        prev = _last_regime.get(sym)
                        if r["regime"] != prev:
                            self.log.info(f"Regime [{sym}]: {r['regime']} "
                                          f"(vol%={r['volatility_percentile']:.0%} "
                                          f"trend={r['trend_direction']} "
                                          f"conf={r['confidence']:.0%})")
                            _last_regime[sym] = r["regime"]
                    last_regime_log = now_sec

                if now_ms - last_pos_check >= manage_positions_interval:
                    self.pos_manager.manage_positions(self.dc)
                    closed = self.pos_manager.sync_closed_positions(self.dc)
                    for c in closed:
                        self.feature_logger.update_trade_result(
                            signal_id=c["signal_id"],
                            trade_id=c["trade_id"],
                            result=c["result"],
                            pnl=c["pnl"],
                            mfe_atr=c.get("mfe_atr"),
                            bars_to_exit=c.get("bars_to_exit"),
                            exit_reason=c.get("exit_reason"),
                        )
                    if closed:
                        self._auto_retrain()
                    last_pos_check = now_ms

                time.sleep(update_ms / 1000)

            except KeyboardInterrupt:
                break
            except Exception as e:
                self.log.error(f"Main loop error: {e}", exc_info=True)
                time.sleep(1)

        self.shutdown()

    def shutdown(self):
        self.log.info("Shutting down...")
        self.ui.stop()
        self.mt5.disconnect()
        self.log.info("System stopped.")


if __name__ == "__main__":
    app = RadarApp()
    app.run()
