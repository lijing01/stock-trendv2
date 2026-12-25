CREATE TABLE IF NOT EXISTS sector_info (source VARCHAR NOT NULL, sector_type VARCHAR NOT NULL, sector_id VARCHAR NOT NULL, sector_name VARCHAR NOT NULL, first_seen DATE, last_seen DATE, PRIMARY KEY(source, sector_type, sector_id));
CREATE TABLE IF NOT EXISTS sector_daily (source VARCHAR NOT NULL, sector_type VARCHAR NOT NULL, sector_id VARCHAR NOT NULL, trade_date DATE NOT NULL, sector_name VARCHAR NOT NULL, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, pct_change DOUBLE, pct_method VARCHAR, volume DOUBLE, amount DOUBLE, fetched_at TIMESTAMPTZ NOT NULL, available_at TIMESTAMPTZ, status VARCHAR NOT NULL, PRIMARY KEY(source, sector_type, sector_id, trade_date));
CREATE TABLE IF NOT EXISTS sync_batch (batch_id VARCHAR PRIMARY KEY, source VARCHAR, sector_type VARCHAR, trade_date DATE, started_at TIMESTAMPTZ, finished_at TIMESTAMPTZ, expected_count INTEGER, valid_count INTEGER, failed_count INTEGER, status VARCHAR, error_summary VARCHAR);
CREATE TABLE IF NOT EXISTS sector_coverage (source VARCHAR, sector_type VARCHAR, trade_date DATE, expected_count INTEGER, valid_count INTEGER, universe_status VARCHAR, batch_id VARCHAR, as_of TIMESTAMPTZ, PRIMARY KEY(source,sector_type,trade_date));
CREATE TABLE IF NOT EXISTS sector_snapshot (source VARCHAR, sector_type VARCHAR, batch_id VARCHAR, sector_id VARCHAR, sector_name VARCHAR, trade_date DATE, quote_at TIMESTAMPTZ, fetched_at TIMESTAMPTZ, pct_change DOUBLE, amount DOUBLE, status VARCHAR, PRIMARY KEY(source, sector_type, batch_id, sector_id));
CREATE TABLE IF NOT EXISTS snapshot_batch (batch_id VARCHAR PRIMARY KEY, source VARCHAR, sector_type VARCHAR, trade_date DATE, started_at TIMESTAMPTZ, finished_at TIMESTAMPTZ, expected_count INTEGER, valid_count INTEGER, failed_count INTEGER, status VARCHAR, error_summary VARCHAR);
CREATE INDEX IF NOT EXISTS sector_snapshot_batch_idx ON sector_snapshot(source, sector_type, batch_id);
CREATE TABLE IF NOT EXISTS sector_members (source VARCHAR, sector_type VARCHAR, sector_id VARCHAR, stock_code VARCHAR, observed_at TIMESTAMPTZ, PRIMARY KEY(source, sector_type, sector_id, stock_code, observed_at));
ALTER TABLE sector_members ADD COLUMN IF NOT EXISTS trade_date DATE;
ALTER TABLE sector_members ADD COLUMN IF NOT EXISTS available_at TIMESTAMPTZ;
ALTER TABLE sector_members ADD COLUMN IF NOT EXISTS stock_name VARCHAR;
ALTER TABLE sector_members ADD COLUMN IF NOT EXISTS market INTEGER;
ALTER TABLE sector_members ADD COLUMN IF NOT EXISTS pit_status VARCHAR;
CREATE INDEX IF NOT EXISTS sector_members_pit_idx ON sector_members(source, sector_type, trade_date, sector_id);
CREATE TABLE IF NOT EXISTS stock_daily (source VARCHAR NOT NULL, stock_code VARCHAR NOT NULL, trade_date DATE NOT NULL, stock_name VARCHAR, market INTEGER, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, pre_close DOUBLE, pct_change DOUBLE, volume DOUBLE, amount DOUBLE, is_st BOOLEAN, is_suspended BOOLEAN, is_limit_up BOOLEAN, is_limit_down BOOLEAN, list_date DATE, fetched_at TIMESTAMPTZ NOT NULL, available_at TIMESTAMPTZ, status VARCHAR NOT NULL, PRIMARY KEY(source, stock_code, trade_date));
ALTER TABLE stock_daily ADD COLUMN IF NOT EXISTS qfq_open DOUBLE;
ALTER TABLE stock_daily ADD COLUMN IF NOT EXISTS qfq_high DOUBLE;
ALTER TABLE stock_daily ADD COLUMN IF NOT EXISTS qfq_low DOUBLE;
ALTER TABLE stock_daily ADD COLUMN IF NOT EXISTS qfq_close DOUBLE;
ALTER TABLE stock_daily ADD COLUMN IF NOT EXISTS adj_factor DOUBLE;
CREATE INDEX IF NOT EXISTS stock_daily_date_idx ON stock_daily(source, trade_date, stock_code);
CREATE TABLE IF NOT EXISTS sector_breadth_daily (source VARCHAR NOT NULL, sector_type VARCHAR NOT NULL, sector_id VARCHAR NOT NULL, trade_date DATE NOT NULL, member_count INTEGER, valid_member_count INTEGER, breadth_coverage DOUBLE, up_ratio DOUBLE, limit_up_ratio DOUBLE, median_pct_change DOUBLE, vol_up_ratio DOUBLE, above_ma20_up_ratio DOUBLE, available_at TIMESTAMPTZ, pit_status VARCHAR, PRIMARY KEY(source, sector_type, sector_id, trade_date));
CREATE TABLE IF NOT EXISTS sector_heat_daily (source VARCHAR, sector_type VARCHAR, sector_id VARCHAR, trade_date DATE, model_version VARCHAR, score DOUBLE, rs_score DOUBLE, persistence_score DOUBLE, amount_score DOUBLE, trend_score DOUBLE, breadth_score DOUBLE, stage VARCHAR, available_at TIMESTAMPTZ, raw_factors JSON, stage_evidence JSON, data_status VARCHAR, PRIMARY KEY(source, sector_type, sector_id, trade_date, model_version));
ALTER TABLE sector_heat_daily ADD COLUMN IF NOT EXISTS raw_factors JSON;
ALTER TABLE sector_heat_daily ADD COLUMN IF NOT EXISTS stage_evidence JSON;
ALTER TABLE sector_heat_daily ADD COLUMN IF NOT EXISTS data_status VARCHAR;
CREATE TABLE IF NOT EXISTS index_daily (source VARCHAR NOT NULL, index_code VARCHAR NOT NULL, trade_date DATE NOT NULL, index_name VARCHAR, market INTEGER, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, pct_change DOUBLE, volume DOUBLE, amount DOUBLE, fetched_at TIMESTAMPTZ NOT NULL, available_at TIMESTAMPTZ, status VARCHAR NOT NULL, PRIMARY KEY(source, index_code, trade_date));
CREATE INDEX IF NOT EXISTS index_daily_date_idx ON index_daily(source, trade_date, index_code);
CREATE TABLE IF NOT EXISTS market_capital_daily (source VARCHAR NOT NULL, trade_date DATE NOT NULL, main_net_amount DOUBLE, main_buy_net_amount DOUBLE, total_amount DOUBLE, covered_stocks INTEGER, non_zero_stocks INTEGER, server_update_date DATE, server_update_time VARCHAR, fetched_at TIMESTAMPTZ NOT NULL, available_at TIMESTAMPTZ, status VARCHAR NOT NULL, PRIMARY KEY(source, trade_date));
CREATE TABLE IF NOT EXISTS market_regime_daily (source VARCHAR NOT NULL, trade_date DATE NOT NULL, model_version VARCHAR NOT NULL, total_score DOUBLE, regime_label VARCHAR, advice VARCHAR, index_trend_score DOUBLE, volume_score DOUBLE, breadth_score DOUBLE, zt_emotion_score DOUBLE, capital_score DOUBLE, raw_observations JSON, zt_feedback JSON, available_at TIMESTAMPTZ, data_status VARCHAR, PRIMARY KEY(source, trade_date, model_version));
CREATE TABLE IF NOT EXISTS sector_capital_daily (
    source VARCHAR NOT NULL, sector_type VARCHAR NOT NULL, sector_id VARCHAR NOT NULL,
    trade_date DATE NOT NULL, sector_name VARCHAR NOT NULL,
    member_count INTEGER, quoted_count INTEGER, active_count INTEGER, suspended_count INTEGER,
    quote_coverage DOUBLE, capital_valid_count INTEGER, capital_non_zero_count INTEGER,
    capital_unavailable_bse_count INTEGER, capital_coverage DOUBLE,
    main_net_amount DOUBLE, same_scope_amount DOUBLE, total_active_amount DOUBLE, net_inflow_ratio DOUBLE,
    equal_weight_pct DOUBLE, relative_strength_pct DOUBLE,
    up_count INTEGER, down_count INTEGER, flat_count INTEGER, up_ratio DOUBLE,
    limit_up_count INTEGER, limit_up_density DOUBLE,
    capital_inflow_breadth DOUBLE, top3_positive_concentration DOUBLE,
    leaders JSON, overlap_info JSON,
    server_update_date DATE, server_update_time VARCHAR,
    fetched_at TIMESTAMPTZ NOT NULL, available_at TIMESTAMPTZ,
    pit_status VARCHAR, status VARCHAR NOT NULL,
    PRIMARY KEY(source, sector_type, sector_id, trade_date)
);
CREATE INDEX IF NOT EXISTS sector_capital_daily_date_idx ON sector_capital_daily(source, sector_type, trade_date);
CREATE TABLE IF NOT EXISTS sector_capital_intraday (
    source VARCHAR NOT NULL, sector_type VARCHAR NOT NULL, sector_id VARCHAR NOT NULL,
    trade_date DATE NOT NULL, snapshot_id VARCHAR NOT NULL, sector_name VARCHAR NOT NULL,
    captured_at TIMESTAMPTZ NOT NULL, session_phase VARCHAR,
    member_count INTEGER, quoted_count INTEGER, active_count INTEGER, suspended_count INTEGER,
    quote_coverage DOUBLE, capital_valid_count INTEGER, capital_non_zero_count INTEGER,
    capital_unavailable_bse_count INTEGER, capital_coverage DOUBLE,
    main_net_amount DOUBLE, same_scope_amount DOUBLE, total_active_amount DOUBLE, net_inflow_ratio DOUBLE,
    equal_weight_pct DOUBLE, relative_strength_pct DOUBLE,
    up_count INTEGER, down_count INTEGER, flat_count INTEGER, up_ratio DOUBLE,
    limit_up_count INTEGER, limit_up_density DOUBLE,
    capital_inflow_breadth DOUBLE, top3_positive_concentration DOUBLE,
    delta_main_net_amount DOUBLE, delta_net_inflow_ratio DOUBLE, delta_relative_strength_pct DOUBLE,
    delta_snapshot_id VARCHAR, delta_seconds DOUBLE, delta_status VARCHAR,
    leaders JSON, overlap_info JSON,
    server_update_date DATE, server_update_time VARCHAR,
    pit_members_date DATE, pit_status VARCHAR,
    PRIMARY KEY(source, sector_type, sector_id, trade_date, snapshot_id)
);
CREATE INDEX IF NOT EXISTS sector_capital_intraday_idx ON sector_capital_intraday(source, sector_type, trade_date, captured_at);
CREATE TABLE IF NOT EXISTS sector_capital_role_daily (
    source VARCHAR NOT NULL, sector_type VARCHAR NOT NULL, sector_id VARCHAR NOT NULL,
    trade_date DATE NOT NULL, model_version VARCHAR NOT NULL, sector_name VARCHAR NOT NULL,
    role VARCHAR NOT NULL, role_label VARCHAR NOT NULL,
    matched_roles JSON, conflict_resolved BOOLEAN,
    evolution_tags JSON, history_days INTEGER, history_status VARCHAR,
    fermenting BOOLEAN, warming BOOLEAN, capital_leading BOOLEAN,
    capital_strength_score DOUBLE, capital_strength_rank INTEGER, capital_strength_top_pct DOUBLE,
    outflow_strength_rank INTEGER, outflow_strength_top_pct DOUBLE,
    role_evidence JSON, signal_evidence JSON, data_status VARCHAR,
    computed_at TIMESTAMPTZ NOT NULL, available_at TIMESTAMPTZ,
    PRIMARY KEY(source, sector_type, sector_id, trade_date, model_version)
);
CREATE INDEX IF NOT EXISTS sector_capital_role_daily_date_idx ON sector_capital_role_daily(source, sector_type, trade_date, model_version);

CREATE TABLE IF NOT EXISTS selection_run (
    run_id VARCHAR PRIMARY KEY, source VARCHAR NOT NULL, trade_date DATE NOT NULL,
    known_at TIMESTAMPTZ, input_digest VARCHAR, code_digest VARCHAR, parameters JSON,
    provenance JSON, status VARCHAR NOT NULL DEFAULT 'staged',
    report_sha256 VARCHAR, published_at TIMESTAMPTZ, is_primary BOOLEAN DEFAULT FALSE
);
CREATE TABLE IF NOT EXISTS selection_snapshot (
    run_id VARCHAR, stock_code VARCHAR, tradable BOOLEAN, passed BOOLEAN,
    pattern VARCHAR, quadrant VARCHAR, pool_rank INTEGER, displayed BOOLEAN,
    cluster_id VARCHAR, composite_score DOUBLE, details JSON,
    PRIMARY KEY(run_id, stock_code)
);
CREATE TABLE IF NOT EXISTS selection_outcome (
    run_id VARCHAR NOT NULL, stock_code VARCHAR NOT NULL, horizon INTEGER NOT NULL,
    target_date DATE, status VARCHAR NOT NULL, return_pct DOUBLE, mfe_pct DOUBLE,
    mae_pct DOUBLE, benchmark_pct DOUBLE, reason VARCHAR, price_summary JSON,
    label_version INTEGER NOT NULL, computed_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY(run_id, stock_code, horizon, label_version)
);
CREATE OR REPLACE VIEW selection_outcome_latest AS
SELECT * EXCLUDE (version_rank) FROM (
    SELECT *, ROW_NUMBER() OVER (
        PARTITION BY run_id, stock_code, horizon ORDER BY label_version DESC
    ) AS version_rank
    FROM selection_outcome
) WHERE version_rank = 1;

CREATE TABLE IF NOT EXISTS vp_resonance_run (
    source VARCHAR NOT NULL,
    trade_date DATE NOT NULL,
    rule_version VARCHAR NOT NULL,
    run_id VARCHAR NOT NULL,
    status VARCHAR NOT NULL,
    watch_fingerprint VARCHAR NOT NULL,
    content_digest VARCHAR NOT NULL,
    members_digest VARCHAR,
    capital_digest VARCHAR,
    role_digest VARCHAR,
    known_at TIMESTAMPTZ NOT NULL,
    members_available_at TIMESTAMPTZ,
    capital_available_at TIMESTAMPTZ,
    role_available_at TIMESTAMPTZ,
    runner_batch_path VARCHAR,
    orig_count INTEGER NOT NULL,
    selected_count INTEGER NOT NULL,
    rejected_count INTEGER NOT NULL,
    unknown_count INTEGER NOT NULL,
    is_empty_baseline BOOLEAN NOT NULL DEFAULT FALSE,
    report_sha256 VARCHAR,
    selection_sha256 VARCHAR,
    status_reason VARCHAR,
    payload_summary JSON,
    created_at TIMESTAMPTZ NOT NULL,
    published_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY(source, trade_date, rule_version, run_id)
);
CREATE INDEX IF NOT EXISTS vp_resonance_run_day_status_idx
    ON vp_resonance_run(source, rule_version, trade_date, status);

CREATE TABLE IF NOT EXISTS vp_resonance_item (
    source VARCHAR NOT NULL,
    trade_date DATE NOT NULL,
    rule_version VARCHAR NOT NULL,
    run_id VARCHAR NOT NULL,
    stock_code VARCHAR NOT NULL,
    stock_name VARCHAR,
    orig_rank INTEGER NOT NULL,
    new_rank INTEGER,
    selected BOOLEAN NOT NULL,
    decision VARCHAR NOT NULL,
    reason_code VARCHAR NOT NULL,
    reason VARCHAR,
    pattern_key VARCHAR,
    pattern_label VARCHAR,
    orig_score DOUBLE,
    sector_id VARCHAR,
    sector_name VARCHAR,
    main_net_amount_yuan DOUBLE,
    main_net_amount_wan DOUBLE,
    capital_coverage DOUBLE,
    role VARCHAR,
    role_label VARCHAR,
    raw_item JSON,
    raw_capital JSON,
    raw_role JSON,
    PRIMARY KEY(source, trade_date, rule_version, run_id, stock_code)
);
CREATE INDEX IF NOT EXISTS vp_resonance_item_run_idx
    ON vp_resonance_item(source, trade_date, rule_version, run_id);

CREATE TABLE IF NOT EXISTS vp_resonance_outcome (
    source VARCHAR NOT NULL,
    trade_date DATE NOT NULL,
    rule_version VARCHAR NOT NULL,
    run_id VARCHAR NOT NULL,
    stock_code VARCHAR NOT NULL,
    hold_days INTEGER NOT NULL,
    sim_version VARCHAR NOT NULL,
    selected BOOLEAN NOT NULL,
    orig_rank INTEGER NOT NULL,
    new_rank INTEGER,
    is_final BOOLEAN NOT NULL,
    outcome_state VARCHAR NOT NULL,
    entry_date DATE,
    entry_status VARCHAR NOT NULL,
    entry_price_eff DOUBLE,
    entry_price_raw DOUBLE,
    exit_date DATE,
    exit_price_eff DOUBLE,
    exit_price_raw DOUBLE,
    exit_reason VARCHAR,
    hold_days_actual INTEGER,
    delayed_exit_days INTEGER NOT NULL DEFAULT 0,
    is_open_at_end BOOLEAN NOT NULL DEFAULT FALSE,
    unrealized_return DOUBLE,
    data_missing_flag BOOLEAN NOT NULL DEFAULT FALSE,
    continuity_ok BOOLEAN NOT NULL DEFAULT TRUE,
    gross_return DOUBLE,
    net_return_0bps DOUBLE,
    net_return_20bps DOUBLE,
    net_return_40bps DOUBLE,
    mfe DOUBLE,
    mae DOUBLE,
    as_of_date DATE NOT NULL,
    computed_at TIMESTAMPTZ NOT NULL,
    frozen_at TIMESTAMPTZ,
    details JSON,
    PRIMARY KEY(source, trade_date, rule_version, run_id, stock_code, hold_days, sim_version)
);
CREATE INDEX IF NOT EXISTS vp_resonance_outcome_day_idx
    ON vp_resonance_outcome(source, rule_version, hold_days, sim_version, trade_date);

CREATE TABLE IF NOT EXISTS vp_resonance_exclusion_log (
    source VARCHAR NOT NULL,
    trade_date DATE NOT NULL,
    rule_version VARCHAR NOT NULL,
    exclusion_category VARCHAR NOT NULL,
    reasons JSON NOT NULL,
    known_at TIMESTAMPTZ NOT NULL,
    runner_batch_path VARCHAR,
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY(source, trade_date, rule_version)
);
