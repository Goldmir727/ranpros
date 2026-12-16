-- Radar Probabilístico · schema.sql · v1.1
-- Ejecutar con: conn.executescript(open('schema.sql').read())

PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;  -- mejor rendimiento en escritura concurrente

-- ──────────────────────────────────────────
-- 1. SEÑALES
-- ──────────────────────────────────────────
CREATE TABLE IF NOT EXISTS signals (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at      TEXT    NOT NULL,
    symbol          TEXT    NOT NULL,
    direction       TEXT    NOT NULL CHECK (direction IN ('BUY','SELL')),
    probability     REAL    NOT NULL CHECK (probability BETWEEN 0 AND 100),
    confidence      TEXT    NOT NULL CHECK (confidence IN ('HIGH','MEDIUM','LOW')),
    suggested_price REAL,
    sl              REAL    NOT NULL,
    tp              REAL    NOT NULL,
    atr_m1          REAL,
    atr_m5          REAL,
    ticks_since_last INTEGER,
    status          TEXT    NOT NULL DEFAULT 'PENDING'
                    CHECK (status IN ('PENDING','ACCEPTED','REJECTED','EXPIRED')),
    expires_at      TEXT
);

CREATE INDEX IF NOT EXISTS idx_signals_symbol   ON signals(symbol);
CREATE INDEX IF NOT EXISTS idx_signals_created  ON signals(created_at);
CREATE INDEX IF NOT EXISTS idx_signals_status   ON signals(status);

-- ──────────────────────────────────────────
-- 2. OPERACIONES
-- ──────────────────────────────────────────
CREATE TABLE IF NOT EXISTS trades (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id    INTEGER NOT NULL REFERENCES signals(id) ON DELETE CASCADE,
    opened_at    TEXT    NOT NULL,
    closed_at    TEXT,
    symbol       TEXT    NOT NULL,
    direction    TEXT    NOT NULL,
    volume       REAL    NOT NULL,
    entry_price  REAL    NOT NULL,
    sl           REAL    NOT NULL,
    tp           REAL    NOT NULL,
    exit_price   REAL,
    pnl          REAL,
    result       TEXT    CHECK (result IN ('WIN','LOSS','OPEN','BREAKEVEN')),
    mt5_ticket   INTEGER,
    mt5_retcode  INTEGER
);

CREATE INDEX IF NOT EXISTS idx_trades_opened   ON trades(opened_at);
CREATE INDEX IF NOT EXISTS idx_trades_symbol   ON trades(symbol);
CREATE INDEX IF NOT EXISTS idx_trades_result   ON trades(result);

-- ──────────────────────────────────────────
-- 3. EVENTOS DE MERCADO
-- ──────────────────────────────────────────
CREATE TABLE IF NOT EXISTS events (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    detected_at      TEXT    NOT NULL,
    symbol           TEXT    NOT NULL,
    event_type       TEXT    NOT NULL CHECK (event_type IN ('BULLISH_SETUP','BEARISH_SETUP')),
    price_before     REAL,
    price_event      REAL,
    body_atr_ratio   REAL,
    range_atr_ratio  REAL,
    upper_shadow_atr   REAL,
    lower_shadow_atr   REAL,
    body_ratio       REAL,
    remaining_room_atr REAL,
    risk_dist_atr    REAL,
    comp_atr_ratio   REAL,
    comp_avg_range   REAL,
    confirmed        INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_events_symbol ON events(symbol, detected_at);

-- ──────────────────────────────────────────
-- 4. BACKTESTS
-- ──────────────────────────────────────────
CREATE TABLE IF NOT EXISTS backtests (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    run_at         TEXT    NOT NULL,
    symbol         TEXT    NOT NULL,
    date_from      TEXT    NOT NULL,
    date_to        TEXT    NOT NULL,
    params_json    TEXT    NOT NULL,
    total_signals  INTEGER,
    wins           INTEGER,
    losses         INTEGER,
    winrate        REAL,
    profit_factor  REAL,
    max_drawdown   REAL,
    net_profit     REAL,
    sharpe_ratio   REAL,
    sortino_ratio  REAL,
    max_consecutive_losses INTEGER,
    expectancy     REAL
);

-- ──────────────────────────────────────────
-- 5. BACKTEST DETALLADO (por trade)
-- ──────────────────────────────────────────
CREATE TABLE IF NOT EXISTS backtest_trades (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    backtest_id    INTEGER NOT NULL REFERENCES backtests(id) ON DELETE CASCADE,
    trade_num      INTEGER NOT NULL,
    symbol         TEXT    NOT NULL,
    direction      TEXT    NOT NULL,
    entry_price    REAL,
    sl             REAL,
    tp             REAL,
    result         TEXT    NOT NULL,
    pnl            REAL,
    move_consumed  REAL,
    upper_shadow_atr REAL,
    remaining_room REAL,
    body_atr_ratio REAL,
    range_atr_ratio REAL,
    bars_to_exit   INTEGER,
    atr            REAL,
    entry_time     TEXT
);

CREATE INDEX IF NOT EXISTS idx_btrades_result ON backtest_trades(result);
CREATE INDEX IF NOT EXISTS idx_btrades_backtest ON backtest_trades(backtest_id);

-- ──────────────────────────────────────────
-- 6. LOGS DEL SISTEMA
-- ──────────────────────────────────────────
CREATE TABLE IF NOT EXISTS system_logs (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    logged_at TEXT    NOT NULL,
    level     TEXT    NOT NULL CHECK (level IN ('INFO','WARNING','ERROR','CRITICAL')),
    module    TEXT    NOT NULL,
    message   TEXT    NOT NULL,
    detail    TEXT
);

CREATE INDEX IF NOT EXISTS idx_logs_level  ON system_logs(level);
CREATE INDEX IF NOT EXISTS idx_logs_time   ON system_logs(logged_at);

-- ──────────────────────────────────────────
-- 6. ESTADÍSTICAS DIARIAS
-- ──────────────────────────────────────────
CREATE TABLE IF NOT EXISTS daily_stats (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    date                 TEXT    NOT NULL,
    symbol               TEXT,
    signals_generated    INTEGER DEFAULT 0,
    signals_accepted     INTEGER DEFAULT 0,
    signals_rejected     INTEGER DEFAULT 0,
    signals_expired      INTEGER DEFAULT 0,
    winrate              REAL,
    daily_pnl            REAL    DEFAULT 0.0,
    max_drawdown_day     REAL,
    daily_loss_limit_hit INTEGER DEFAULT 0,
    UNIQUE(date, symbol)
);

-- ──────────────────────────────────────────
-- TRIGGER: actualizar daily_stats al cerrar trade
-- ──────────────────────────────────────────
CREATE TRIGGER IF NOT EXISTS trg_update_daily
AFTER UPDATE OF result ON trades
WHEN OLD.result = 'OPEN'
 AND NEW.result IN ('WIN','LOSS','BREAKEVEN')
BEGIN

    INSERT INTO daily_stats (
        date,
        symbol,
        daily_pnl,
        signals_accepted
    )
    VALUES (
        DATE(NEW.closed_at),
        NEW.symbol,
        COALESCE(NEW.pnl,0),
        1
    )

    ON CONFLICT(date, symbol)
    DO UPDATE SET

        signals_accepted =
            signals_accepted + 1,

        daily_pnl =
            daily_pnl + COALESCE(NEW.pnl,0),

        winrate = (
            SELECT
                CAST(SUM(
                    CASE WHEN result='WIN'
                    THEN 1 ELSE 0 END
                ) AS REAL)

                /

                NULLIF(COUNT(*),0)

                * 100

            FROM trades

            WHERE symbol = NEW.symbol
              AND DATE(closed_at)=DATE(NEW.closed_at)
              AND result IN ('WIN','LOSS','BREAKEVEN')
        );

END;

-- ──────────────────────────────────────────
-- 8. FEATURE STORE (datos para ML)
-- ──────────────────────────────────────────
CREATE TABLE IF NOT EXISTS feature_store (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id        INTEGER REFERENCES signals(id) ON DELETE SET NULL,
    trade_id         INTEGER REFERENCES trades(id) ON DELETE SET NULL,
    detected_at      TEXT    NOT NULL,
    symbol           TEXT    NOT NULL,
    direction        TEXT    NOT NULL,

    -- Features de entrada
    body_atr_ratio   REAL,
    body_ratio       REAL,
    range_atr_ratio  REAL,
    remaining_room_atr REAL,
    upper_shadow_atr REAL,
    lower_shadow_atr REAL,
    close_position   REAL,
    atr_m1           REAL,
    atr_m5           REAL,
    volatility_norm  REAL,
    trend_strength   REAL,
    trend_aligned    INTEGER,
    event_frequency  REAL,
    time_since_last_sec REAL,
    tick_acceleration REAL,
    hour             INTEGER,
    dow              INTEGER,
    pre_avg_body_atr REAL,
    pre_avg_range_atr REAL,
    pre_green_pct    REAL,
    pre_consec_green INTEGER,
    pre_close_slope  REAL,
    bars_since_spike INTEGER,
    body_atr_score   REAL,
    room_score       REAL,
    prob_score       REAL,
    rr_ratio         REAL,

    -- Target (se llena post-trade)
    result           TEXT    CHECK (result IN ('WIN','LOSS','BREAKEVEN',NULL)),
    pnl              REAL,
    mfe_atr          REAL,
    bars_to_exit     INTEGER,
    exit_reason      TEXT,
    canonical_features_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_fs_result   ON feature_store(result);
CREATE INDEX IF NOT EXISTS idx_fs_symbol   ON feature_store(symbol, detected_at);
CREATE INDEX IF NOT EXISTS idx_fs_signal   ON feature_store(signal_id);

-- ──────────────────────────────────────────
-- 9. REGISTRO DE MODELOS ML
-- ──────────────────────────────────────────
CREATE TABLE IF NOT EXISTS model_registry (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    version            TEXT    NOT NULL,
    created_at         TEXT    NOT NULL,
    model_type         TEXT    NOT NULL,
    symbol             TEXT,
    params_json        TEXT,
    metrics_json       TEXT,
    feature_importance_json TEXT,
    model_binary       BLOB,
    is_active          INTEGER DEFAULT 0,
    train_date_from    TEXT,
    train_date_to      TEXT,
    test_winrate       REAL,
    test_profit_factor REAL,
    test_sharpe        REAL,
    calibration_slope  REAL,
    calibration_intercept REAL
);

-- ──────────────────────────────────────────
-- 10. VELAS HISTORICAS (para backtesting local)
-- ──────────────────────────────────────────
CREATE TABLE IF NOT EXISTS rates (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol      TEXT    NOT NULL,
    time        INTEGER NOT NULL,
    open        REAL    NOT NULL,
    high        REAL    NOT NULL,
    low         REAL    NOT NULL,
    close       REAL    NOT NULL,
    tick_volume INTEGER DEFAULT 0,
    spread      INTEGER DEFAULT 0,
    real_volume INTEGER DEFAULT 0,
    timeframe   TEXT    NOT NULL DEFAULT 'M1',
    UNIQUE(symbol, time, timeframe)
);

CREATE INDEX IF NOT EXISTS idx_rates_lookup ON rates(symbol, timeframe, time);