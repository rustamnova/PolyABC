import asyncpg
from loguru import logger

from config import DATABASE_URL

_pool = None


async def get_pool() -> asyncpg.Pool:
    global _pool
    if _pool is None:
        _pool = await asyncpg.create_pool(DATABASE_URL, min_size=2, max_size=10)
    return _pool


async def close_pool():
    global _pool
    if _pool:
        await _pool.close()
        _pool = None


async def init_db():
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id BIGINT PRIMARY KEY,
                username VARCHAR(100),
                first_name VARCHAR(100),
                risk_profile VARCHAR(20) DEFAULT 'balanced',
                is_active BOOLEAN DEFAULT TRUE,
                created_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS markets (
                market_id VARCHAR(100) PRIMARY KEY,
                event_id VARCHAR(100),
                slug VARCHAR(200),
                title TEXT NOT NULL,
                description TEXT,
                category VARCHAR(50),
                outcomes JSONB,
                outcome_prices JSONB,
                clob_token_ids JSONB,
                liquidity DECIMAL(20,4) DEFAULT 0,
                volume DECIMAL(20,4) DEFAULT 0,
                volume_24h DECIMAL(20,4) DEFAULT 0,
                last_price_yes DECIMAL(8,6),
                last_price_no DECIMAL(8,6),
                best_bid DECIMAL(8,6),
                best_ask DECIMAL(8,6),
                spread DECIMAL(8,6),
                end_date TIMESTAMPTZ,
                is_active BOOLEAN DEFAULT TRUE,
                fetched_at TIMESTAMPTZ DEFAULT NOW(),
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS analysis_runs (
                id BIGSERIAL PRIMARY KEY,
                market_id VARCHAR(100) REFERENCES markets(market_id) ON DELETE CASCADE,
                user_id BIGINT,
                mode VARCHAR(20) DEFAULT 'quick',
                p_market DECIMAL(8,6),
                p_model DECIMAL(8,6),
                p_final DECIMAL(8,6),
                edge DECIMAL(8,6),
                advice VARCHAR(20),
                kelly_fraction DECIMAL(8,6),
                position_usd DECIMAL(12,2),
                summary TEXT,
                pros JSONB,
                cons JSONB,
                key_facts JSONB,
                model_used VARCHAR(50),
                cost_usd DECIMAL(10,6) DEFAULT 0,
                processing_ms INTEGER,
                created_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS paper_trades (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL,
                market_id VARCHAR(100) REFERENCES markets(market_id) ON DELETE CASCADE,
                analysis_id BIGINT REFERENCES analysis_runs(id),
                side VARCHAR(10) NOT NULL,
                size_usd DECIMAL(12,2) NOT NULL,
                entry_price DECIMAL(8,6) NOT NULL,
                exit_price DECIMAL(8,6),
                pnl DECIMAL(12,2),
                status VARCHAR(20) DEFAULT 'open',
                opened_at TIMESTAMPTZ DEFAULT NOW(),
                closed_at TIMESTAMPTZ
            );

            CREATE TABLE IF NOT EXISTS signals (
                id BIGSERIAL PRIMARY KEY,
                market_id VARCHAR(100) REFERENCES markets(market_id) ON DELETE CASCADE,
                p_market DECIMAL(8,6),
                p_model DECIMAL(8,6),
                p_final DECIMAL(8,6),
                edge DECIMAL(8,6),
                advice VARCHAR(20),
                kelly_fraction DECIMAL(8,6),
                position_usd DECIMAL(12,2),
                is_notified BOOLEAN DEFAULT FALSE,
                created_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS calibration_trades (
                id BIGSERIAL PRIMARY KEY,
                signal_id BIGINT UNIQUE REFERENCES signals(id) ON DELETE CASCADE,
                market_id VARCHAR(100) REFERENCES markets(market_id) ON DELETE CASCADE,
                side VARCHAR(10) NOT NULL,
                stake_usd DECIMAL(12,2) NOT NULL,
                entry_price DECIMAL(8,6) NOT NULL,
                p_market DECIMAL(8,6),
                p_model DECIMAL(8,6),
                p_final DECIMAL(8,6),
                edge DECIMAL(8,6),
                status VARCHAR(20) DEFAULT 'open',
                opened_at TIMESTAMPTZ DEFAULT NOW(),
                actual_temp_c DECIMAL(6,2),
                actual_outcome VARCHAR(10),
                exit_price DECIMAL(8,6),
                pnl DECIMAL(12,2),
                roi_pct DECIMAL(12,4),
                source VARCHAR(50),
                resolved_at TIMESTAMPTZ
            );

            CREATE TABLE IF NOT EXISTS near_miss_shadow_trades (
                id BIGSERIAL PRIMARY KEY,
                signal_id BIGINT REFERENCES signals(id) ON DELETE SET NULL,
                market_id VARCHAR(100) REFERENCES markets(market_id) ON DELETE CASCADE,
                city VARCHAR(100),
                side VARCHAR(10) NOT NULL,
                stake_usd DECIMAL(12,2) NOT NULL,
                entry_price DECIMAL(8,6) NOT NULL,
                block_reason_code VARCHAR(30),
                block_reason TEXT,
                status VARCHAR(30) DEFAULT 'open',
                outcome VARCHAR(10),
                pnl_usd DECIMAL(12,2),
                roi_pct DECIMAL(12,4),
                opened_at TIMESTAMPTZ DEFAULT NOW(),
                resolved_at TIMESTAMPTZ,
                UNIQUE (market_id, side)
            );

            CREATE TABLE IF NOT EXISTS portfolio (
                user_id BIGINT PRIMARY KEY,
                bankroll DECIMAL(12,2) DEFAULT 1000,
                invested DECIMAL(12,2) DEFAULT 0,
                total_pnl DECIMAL(12,2) DEFAULT 0,
                win_count INTEGER DEFAULT 0,
                loss_count INTEGER DEFAULT 0,
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );

            ALTER TABLE markets ADD COLUMN IF NOT EXISTS station_code VARCHAR(10);
            ALTER TABLE markets ADD COLUMN IF NOT EXISTS station_name TEXT DEFAULT '';
            ALTER TABLE markets ADD COLUMN IF NOT EXISTS resolution_source VARCHAR(50) DEFAULT '';
            ALTER TABLE markets ADD COLUMN IF NOT EXISTS resolution_url TEXT DEFAULT '';
            ALTER TABLE markets ADD COLUMN IF NOT EXISTS timezone VARCHAR(50) DEFAULT '';
            ALTER TABLE markets ADD COLUMN IF NOT EXISTS market_type VARCHAR(30) DEFAULT '';
            ALTER TABLE markets ADD COLUMN IF NOT EXISTS raw_rules TEXT DEFAULT '';
            ALTER TABLE markets ADD COLUMN IF NOT EXISTS parse_confidence VARCHAR(20) DEFAULT '';
            ALTER TABLE markets ADD COLUMN IF NOT EXISTS is_tradeable BOOLEAN DEFAULT TRUE;
            ALTER TABLE signals ADD COLUMN IF NOT EXISTS p_final DECIMAL(8,6);
            ALTER TABLE signals ADD COLUMN IF NOT EXISTS city VARCHAR(100);
            ALTER TABLE signals ADD COLUMN IF NOT EXISTS target_date DATE;
            ALTER TABLE signals ADD COLUMN IF NOT EXISTS forecast_temp_c DECIMAL(6,2);
            ALTER TABLE signals ADD COLUMN IF NOT EXISTS base_forecast_c DECIMAL(6,2);
            ALTER TABLE signals ADD COLUMN IF NOT EXISTS uncertainty_c DECIMAL(6,2);
            ALTER TABLE signals ADD COLUMN IF NOT EXISTS model_spread_c DECIMAL(6,2);
            ALTER TABLE signals ADD COLUMN IF NOT EXISTS metar_temp_c DECIMAL(6,2);
            ALTER TABLE signals ADD COLUMN IF NOT EXISTS metar_icao VARCHAR(10);
            ALTER TABLE signals ADD COLUMN IF NOT EXISTS temp_range VARCHAR(50);
            ALTER TABLE signals ADD COLUMN IF NOT EXISTS market_type VARCHAR(30);
            ALTER TABLE signals ADD COLUMN IF NOT EXISTS n_models INTEGER;
            ALTER TABLE signals ADD COLUMN IF NOT EXISTS sources JSONB;
            ALTER TABLE signals ADD COLUMN IF NOT EXISTS days_ahead INTEGER;
            ALTER TABLE signals ADD COLUMN IF NOT EXISTS p_llm DECIMAL(8,6);
            ALTER TABLE signals ADD COLUMN IF NOT EXISTS source_spread_c DECIMAL(6,2);
            ALTER TABLE signals ADD COLUMN IF NOT EXISTS market_spread DECIMAL(8,6);
            ALTER TABLE signals ADD COLUMN IF NOT EXISTS ensemble_mode VARCHAR(20);
            ALTER TABLE signals ADD COLUMN IF NOT EXISTS execution_quality VARCHAR(20);
            ALTER TABLE signals ADD COLUMN IF NOT EXISTS parse_confidence VARCHAR(20);
            ALTER TABLE signals ADD COLUMN IF NOT EXISTS liquidity_at_signal DECIMAL(20,4);
            ALTER TABLE signals ADD COLUMN IF NOT EXISTS volume_24h_at_signal DECIMAL(20,4);

            CREATE TABLE IF NOT EXISTS resolutions (
                market_id VARCHAR(100) PRIMARY KEY REFERENCES markets(market_id) ON DELETE CASCADE,
                actual_temp_c DECIMAL(6,2),
                actual_outcome VARCHAR(10),
                source VARCHAR(50) DEFAULT 'metar_proxy',
                resolved_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS resolution_correction_audit (
                id BIGSERIAL PRIMARY KEY, table_name TEXT NOT NULL, row_key TEXT NOT NULL,
                before_row JSONB NOT NULL, after_row JSONB NOT NULL, reason TEXT NOT NULL,
                corrected_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE TABLE IF NOT EXISTS official_resolution_checks (
                market_id VARCHAR(100) PRIMARY KEY REFERENCES markets(market_id),
                final BOOLEAN NOT NULL, checked_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            ALTER TABLE signals ADD COLUMN IF NOT EXISTS weather_station_verified BOOLEAN NOT NULL DEFAULT FALSE;

            CREATE TABLE IF NOT EXISTS market_price_snapshots (
                id BIGSERIAL PRIMARY KEY,
                market_id VARCHAR(100) REFERENCES markets(market_id) ON DELETE CASCADE,
                price_yes DECIMAL(8,6),
                price_no DECIMAL(8,6),
                best_bid DECIMAL(8,6),
                best_ask DECIMAL(8,6),
                spread DECIMAL(8,6),
                liquidity DECIMAL(20,4),
                ts TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS real_orders (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL,
                market_id VARCHAR(100) REFERENCES markets(market_id) ON DELETE CASCADE,
                token_id VARCHAR(100),
                side VARCHAR(10) NOT NULL,
                size_usd DECIMAL(12,2) NOT NULL,
                price DECIMAL(8,6) NOT NULL,
                order_type VARCHAR(10) DEFAULT 'GTC',
                relayer_order_id VARCHAR(200),
                status VARCHAR(30) DEFAULT 'pending_stub',
                fills TEXT,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS portfolio_snapshots (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL,
                equity DECIMAL(12,2) NOT NULL,
                invested DECIMAL(12,2) DEFAULT 0,
                pnl_today DECIMAL(12,2) DEFAULT 0,
                open_trades INTEGER DEFAULT 0,
                closed_today INTEGER DEFAULT 0,
                ts DATE NOT NULL DEFAULT CURRENT_DATE,
                UNIQUE(user_id, ts)
            );

            CREATE TABLE IF NOT EXISTS ai_calibration_log (
                id BIGSERIAL PRIMARY KEY,
                trigger_reason VARCHAR(30),
                equity DECIMAL(12,2),
                roi_3d_pct DECIMAL(8,4),
                analysis_text TEXT,
                created_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE INDEX IF NOT EXISTS idx_snapshots_market ON market_price_snapshots(market_id, ts DESC);
            CREATE INDEX IF NOT EXISTS idx_resolutions_resolved ON resolutions(resolved_at DESC);
            CREATE INDEX IF NOT EXISTS idx_markets_station ON markets(station_code);
            CREATE INDEX IF NOT EXISTS idx_markets_category ON markets(category);
            CREATE INDEX IF NOT EXISTS idx_markets_liquidity ON markets(liquidity DESC);
            CREATE INDEX IF NOT EXISTS idx_analysis_market ON analysis_runs(market_id);
            CREATE INDEX IF NOT EXISTS idx_signals_created ON signals(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_signals_market_created ON signals(market_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_calibration_trades_market ON calibration_trades(market_id, status);
            CREATE INDEX IF NOT EXISTS idx_calibration_trades_opened ON calibration_trades(opened_at DESC);
            CREATE INDEX IF NOT EXISTS idx_near_miss_shadow_status
                ON near_miss_shadow_trades(status, opened_at DESC);
            CREATE INDEX IF NOT EXISTS idx_paper_trades_user ON paper_trades(user_id);
            CREATE INDEX IF NOT EXISTS idx_real_orders_user ON real_orders(user_id);
            CREATE INDEX IF NOT EXISTS idx_real_orders_status ON real_orders(status);
            CREATE INDEX IF NOT EXISTS idx_snapshots_user_ts ON portfolio_snapshots(user_id, ts DESC);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_calibration_open_market
                ON calibration_trades (market_id)
                WHERE status = 'open';

            -- Forecast calibration: tracks model accuracy per city after resolution
            CREATE TABLE IF NOT EXISTS forecast_calibration (
                id BIGSERIAL PRIMARY KEY,
                market_id VARCHAR(100) REFERENCES markets(market_id) ON DELETE CASCADE,
                signal_id BIGINT REFERENCES signals(id) ON DELETE SET NULL,
                city VARCHAR(100),
                station_code VARCHAR(10),
                target_date DATE,
                model_forecast_c DECIMAL(6,2),
                uncertainty_c DECIMAL(6,2),
                actual_temp_c DECIMAL(6,2),
                forecast_error_c DECIMAL(6,2),
                resolved_at TIMESTAMPTZ DEFAULT NOW(),
                created_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE INDEX IF NOT EXISTS idx_forecast_cal_city ON forecast_calibration(city, target_date DESC);
            ALTER TABLE forecast_calibration ADD COLUMN IF NOT EXISTS quality_version INTEGER NOT NULL DEFAULT 0;
            CREATE INDEX IF NOT EXISTS idx_forecast_cal_market ON forecast_calibration(market_id);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_forecast_cal_market_uniq ON forecast_calibration(market_id);
        """
        )
    logger.info("Database initialized")
