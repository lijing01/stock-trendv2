import os
from dataclasses import dataclass
from pathlib import Path

def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Config:
    db_path: str = os.getenv('SECTOR_DB_PATH', 'data/sector_rotation.duckdb')
    coverage_threshold: float = float(os.getenv('SECTOR_COVERAGE_THRESHOLD', '0.95'))
    interval: float = float(os.getenv('SECTOR_REQUEST_INTERVAL', '1'))
    retries: int = int(os.getenv('SECTOR_REQUEST_RETRIES', '3'))
    timezone: str = 'Asia/Shanghai'
    benchmark_csv: str | None = os.getenv('SECTOR_BENCHMARK_CSV') or None
    benchmark_name: str = os.getenv('SECTOR_BENCHMARK_NAME', 'configured_benchmark')
    breadth_csv: str | None = os.getenv('SECTOR_BREADTH_CSV') or None
    amount_verified: bool = _env_bool('SECTOR_AMOUNT_VERIFIED', False)
    breadth_coverage_threshold: float = float(os.getenv('SECTOR_BREADTH_COVERAGE_THRESHOLD', '0.90'))
    candidate_min_persistence_count: int = int(os.getenv('SECTOR_CANDIDATE_MIN_PERSISTENCE', '2'))
    candidate_min_rs_score: float = float(os.getenv('SECTOR_CANDIDATE_MIN_RS', '70.0'))
    candidate_require_positive_excess: bool = _env_bool('SECTOR_CANDIDATE_POSITIVE_EXCESS', True)
    candidate_top_n: int = int(os.getenv('SECTOR_CANDIDATE_TOP_N', '20'))
    lifecycle_confirmation_days: int = int(os.getenv('SECTOR_LIFECYCLE_CONFIRM_DAYS', '2'))
    lifecycle_history_days: int = int(os.getenv('SECTOR_LIFECYCLE_HISTORY_DAYS', '20'))
    validation_min_samples: int = int(os.getenv('SECTOR_VALIDATION_MIN_SAMPLES', '20'))
    # M1/M2 dual-sector resonance & strong stock selection defaults (V1 unverified)
    weight_distortion_min_up_ratio: float = float(os.getenv('SECTOR_MIN_UP_RATIO', '0.50'))
    weight_distortion_min_median_pct: float = float(os.getenv('SECTOR_MIN_MEDIAN_PCT', '0.0'))
    weight_distortion_min_vol_up_ratio: float = float(os.getenv('SECTOR_MIN_VOL_UP_RATIO', '0.25'))
    concept_top_n: int = int(os.getenv('SECTOR_CONCEPT_TOP_N', '20'))
    industry_top_ratio: float = float(os.getenv('SECTOR_INDUSTRY_TOP_RATIO', '0.30'))
    concept_persistence_min_count: int = int(os.getenv('SECTOR_CONCEPT_MIN_PERSISTENCE', '2'))
    concept_require_positive_r5_excess: bool = _env_bool('SECTOR_CONCEPT_POSITIVE_R5_EXCESS', True)
    composite_concept_weight: float = float(os.getenv('SECTOR_COMPOSITE_CONCEPT_WEIGHT', '0.60'))
    composite_industry_weight: float = float(os.getenv('SECTOR_COMPOSITE_INDUSTRY_WEIGHT', '0.40'))
    jaccard_cluster_threshold: float = float(os.getenv('SECTOR_JACCARD_CLUSTER_THRESHOLD', '0.60'))
    jaccard_linked_threshold: float = float(os.getenv('SECTOR_JACCARD_LINKED_THRESHOLD', '0.30'))
    cluster_corr_window_days: int = int(os.getenv('SECTOR_CLUSTER_CORR_WINDOW', '20'))
    stock_rs_min_percentile: float = float(os.getenv('STOCK_RS_MIN_PERCENTILE', '80.0'))
    stock_min_listing_bars: int = int(os.getenv('STOCK_MIN_LISTING_BARS', '60'))
    stock_min_liquidity_quantile: float = float(os.getenv('STOCK_MIN_LIQUIDITY_QUANTILE', '0.20'))
    stock_amount_window_days: int = int(os.getenv('STOCK_AMOUNT_WINDOW_DAYS', '10'))
    stock_climax_vol_ratio: float = float(os.getenv('STOCK_CLIMAX_VOL_RATIO', '2.0'))
    stock_climax_drop_pct: float = float(os.getenv('STOCK_CLIMAX_DROP_PCT', '-0.05'))
    stock_surge_lookback_days: int = int(os.getenv('STOCK_SURGE_LOOKBACK_DAYS', '5'))
    stock_surge_min_return: float = float(os.getenv('STOCK_SURGE_MIN_RETURN', '0.08'))
    stock_surge_avg_vol_ratio: float = float(os.getenv('STOCK_SURGE_AVG_VOL_RATIO', '1.30'))
    stock_surge_peak_vol_ratio: float = float(os.getenv('STOCK_SURGE_PEAK_VOL_RATIO', '1.50'))
    stock_pullback_max_days: int = int(os.getenv('STOCK_PULLBACK_MAX_DAYS', '5'))
    stock_pullback_max_vol_ratio: float = float(os.getenv('STOCK_PULLBACK_MAX_VOL_RATIO', '0.75'))
    stock_pullback_today_max_vol_ratio: float = float(os.getenv('STOCK_PULLBACK_TODAY_MAX_VOL_RATIO', '0.80'))
    stock_pullback_max_retracement: float = float(os.getenv('STOCK_PULLBACK_MAX_RETRACEMENT', '0.50'))
    stock_max_candidates: int = int(os.getenv('STOCK_MAX_CANDIDATES', '50'))
    # Data health check thresholds (sector-data-validation.md)
    validation_min_member_sector_rate: float = float(os.getenv('VALIDATION_MIN_MEMBER_SECTOR_RATE', '0.98'))
    validation_min_stock_sync_rate: float = float(os.getenv('VALIDATION_MIN_STOCK_SYNC_RATE', '0.98'))
    validation_min_breadth_valid_rate: float = float(os.getenv('VALIDATION_MIN_BREADTH_VALID_RATE', '0.95'))
    validation_max_catalog_drop_ratio: float = float(os.getenv('VALIDATION_MAX_CATALOG_DROP_RATIO', '0.05'))
    validation_min_gn_catalog: int = int(os.getenv('VALIDATION_MIN_GN_CATALOG', '200'))
    validation_min_hy_catalog: int = int(os.getenv('VALIDATION_MIN_HY_CATALOG', '100'))
    validation_min_index_member_corr: float = float(os.getenv('VALIDATION_MIN_INDEX_MEMBER_CORR', '0.80'))
    validation_max_divergent_sector_ratio: float = float(os.getenv('VALIDATION_MAX_DIVERGENT_SECTOR_RATIO', '0.15'))
    validation_max_spread_close: float = float(os.getenv('VALIDATION_MAX_SPREAD_CLOSE', '0.03'))
    validation_max_spread_intraday: float = float(os.getenv('VALIDATION_MAX_SPREAD_INTRADAY', '0.04'))
    validation_min_live_quote_coverage: float = float(os.getenv('VALIDATION_MIN_LIVE_QUOTE_COVERAGE', '0.90'))
    # K-line incremental sync, retry resilience & raw retention (kline-update-optimization.md)
    tdx_request_interval: float = float(os.getenv('TDX_REQUEST_INTERVAL', '0'))
    tdx_request_retries: int = int(os.getenv('TDX_REQUEST_RETRIES', '3'))
    tdx_retry_backoff: float = float(os.getenv('TDX_RETRY_BACKOFF', '0.25'))
    stock_incremental_min_bars: int = int(os.getenv('STOCK_INCREMENTAL_MIN_BARS', '65'))
    stock_chart_history_bars: int = int(os.getenv('STOCK_CHART_HISTORY_BARS', '180'))
    stock_overlap_tolerance: float = float(os.getenv('STOCK_OVERLAP_TOLERANCE', '1e-4'))
    stock_ex_rights_price_diff: float = float(os.getenv('STOCK_EX_RIGHTS_PRICE_DIFF', '0.01'))
    raw_retain_intraday_batches: int = int(os.getenv('RAW_RETAIN_INTRADAY_BATCHES', '3'))
    raw_retain_close_days: int = int(os.getenv('RAW_RETAIN_CLOSE_DAYS', '7'))
    # TDX market regime scoring & validation defaults (tdx-market-regime-scoring.md)
    regime_weight_index_trend: float = float(os.getenv('REGIME_WEIGHT_INDEX_TREND', '0.25'))
    regime_weight_volume: float = float(os.getenv('REGIME_WEIGHT_VOLUME', '0.20'))
    regime_weight_breadth: float = float(os.getenv('REGIME_WEIGHT_BREADTH', '0.25'))
    regime_weight_zt_emotion: float = float(os.getenv('REGIME_WEIGHT_ZT_EMOTION', '0.20'))
    regime_weight_capital: float = float(os.getenv('REGIME_WEIGHT_CAPITAL', '0.10'))
    regime_strong_threshold: float = float(os.getenv('REGIME_STRONG_THRESHOLD', '80.0'))
    regime_neutral_threshold: float = float(os.getenv('REGIME_NEUTRAL_THRESHOLD', '60.0'))
    regime_zt_mode: str = os.getenv('REGIME_ZT_MODE', 'tdx_v1')
    regime_min_history_days: int = int(os.getenv('REGIME_MIN_HISTORY_DAYS', '5'))
    regime_capital_min_coverage: float = float(os.getenv('REGIME_CAPITAL_MIN_COVERAGE', '0.80'))
    validation_max_market_amount_warn_diff: float = float(os.getenv('VALIDATION_MAX_MARKET_AMOUNT_WARN_DIFF', '0.02'))
    validation_max_market_amount_block_diff: float = float(os.getenv('VALIDATION_MAX_MARKET_AMOUNT_BLOCK_DIFF', '0.10'))
    # M4 sector capital foundation defaults (sector-capital-monitor-plan.md)
    sector_capital_min_coverage: float = float(os.getenv('SECTOR_CAPITAL_MIN_COVERAGE', '0.80'))
    sector_capital_quote_min_coverage: float = float(os.getenv('SECTOR_CAPITAL_QUOTE_MIN_COVERAGE', '0.90'))
    sector_capital_bse_isolate_zero: bool = _env_bool('SECTOR_CAPITAL_BSE_ISOLATE_ZERO', True)
    sector_capital_overlap_jaccard: float = float(os.getenv('SECTOR_CAPITAL_OVERLAP_JACCARD', '0.30'))
    # M4-2 sector capital roles & real-time signal defaults (research_unverified_defaults)
    role_history_window_days: int = int(os.getenv('SECTOR_ROLE_HISTORY_WINDOW_DAYS', '5'))
    role_mainline_capital_top_pct: float = float(os.getenv('SECTOR_ROLE_MAINLINE_CAP_TOP_PCT', '0.20'))
    role_mainline_min_gain_pct: float = float(os.getenv('SECTOR_ROLE_MAINLINE_MIN_GAIN_PCT', '0.50'))
    role_mainline_min_up_ratio: float = float(os.getenv('SECTOR_ROLE_MAINLINE_MIN_UP_RATIO', '0.55'))
    role_mainline_leader_min_gain_pct: float = float(os.getenv('SECTOR_ROLE_MAINLINE_LEADER_GAIN_PCT', '5.0'))
    role_relay_capital_top_pct: float = float(os.getenv('SECTOR_ROLE_RELAY_CAP_TOP_PCT', '0.30'))
    role_relay_min_inflow_days: int = int(os.getenv('SECTOR_ROLE_RELAY_MIN_INFLOW_DAYS', '2'))
    role_relay_min_rs_pct: float = float(os.getenv('SECTOR_ROLE_RELAY_MIN_RS_PCT', '0.0'))
    role_relay_leader_min_gain_pct: float = float(os.getenv('SECTOR_ROLE_RELAY_LEADER_GAIN_PCT', '3.0'))
    role_ebbing_max_gain_pct: float = float(os.getenv('SECTOR_ROLE_EBBING_MAX_GAIN_PCT', '0.50'))
    role_ebbing_max_up_ratio: float = float(os.getenv('SECTOR_ROLE_EBBING_MAX_UP_RATIO', '0.50'))
    role_ebbing_weaken_ratio: float = float(os.getenv('SECTOR_ROLE_EBBING_WEAKEN_RATIO', '0.50'))
    role_crash_outflow_top_pct: float = float(os.getenv('SECTOR_ROLE_CRASH_OUTFLOW_TOP_PCT', '0.20'))
    role_crash_min_drop_pct: float = float(os.getenv('SECTOR_ROLE_CRASH_MIN_DROP_PCT', '2.0'))
    role_crash_max_up_ratio: float = float(os.getenv('SECTOR_ROLE_CRASH_MAX_UP_RATIO', '0.25'))
    role_crash_leader_drop_pct: float = float(os.getenv('SECTOR_ROLE_CRASH_LEADER_DROP_PCT', '3.0'))
    role_repair_min_gain_pct: float = float(os.getenv('SECTOR_ROLE_REPAIR_MIN_GAIN_PCT', '0.0'))
    role_repair_min_up_ratio: float = float(os.getenv('SECTOR_ROLE_REPAIR_MIN_UP_RATIO', '0.50'))
    role_repair_min_ratio_rebound: float = float(os.getenv('SECTOR_ROLE_REPAIR_MIN_RATIO_REBOUND', '0.01'))
    role_repair_outflow_shrink_ratio: float = float(os.getenv('SECTOR_ROLE_REPAIR_OUTFLOW_SHRINK_RATIO', '0.70'))
    signal_ferment_min_gain_pct: float = float(os.getenv('SECTOR_SIGNAL_FERMENT_MIN_GAIN_PCT', '2.0'))
    signal_ferment_min_up_ratio: float = float(os.getenv('SECTOR_SIGNAL_FERMENT_MIN_UP_RATIO', '0.70'))
    signal_ferment_leader_min_gain_pct: float = float(os.getenv('SECTOR_SIGNAL_FERMENT_LEADER_GAIN_PCT', '7.0'))
    signal_warming_min_gain_pct: float = float(os.getenv('SECTOR_SIGNAL_WARMING_MIN_GAIN_PCT', '0.60'))
    signal_warming_max_gain_pct: float = float(os.getenv('SECTOR_SIGNAL_WARMING_MAX_GAIN_PCT', '2.0'))
    signal_warming_min_up_ratio: float = float(os.getenv('SECTOR_SIGNAL_WARMING_MIN_UP_RATIO', '0.55'))
    signal_warming_min_delta_rs_pct: float = float(os.getenv('SECTOR_SIGNAL_WARMING_MIN_DELTA_RS_PCT', '0.0'))
    signal_capital_lead_min_gain_pct: float = float(os.getenv('SECTOR_SIGNAL_CAP_LEAD_MIN_GAIN_PCT', '-0.50'))
    signal_capital_lead_max_gain_pct: float = float(os.getenv('SECTOR_SIGNAL_CAP_LEAD_MAX_GAIN_PCT', '0.60'))
    signal_capital_lead_top_pct: float = float(os.getenv('SECTOR_SIGNAL_CAP_LEAD_TOP_PCT', '0.25'))
    signal_capital_lead_max_top3_conc: float = float(os.getenv('SECTOR_SIGNAL_CAP_LEAD_MAX_TOP3_CONC', '0.75'))
    signal_capital_lead_min_close_days: int = int(os.getenv('SECTOR_SIGNAL_CAP_LEAD_MIN_CLOSE_DAYS', '2'))
    signal_capital_lead_min_intraday_deltas: int = int(os.getenv('SECTOR_SIGNAL_CAP_LEAD_MIN_INTRADAY_DELTAS', '1'))
    # Volume-price watchlist payoff improvement shadow & rollback controls
    vp_watch_c_enabled: bool = _env_bool('VP_WATCH_C_ENABLED', True)
    vp_watch_experiment_enabled: bool = _env_bool('VP_WATCH_EXPERIMENT_ENABLED', True)
    vp_watch_active_version: str = os.getenv('VP_WATCH_ACTIVE_VERSION', 'baseline_v1')
    vp_watch_experiment_mode: str = os.getenv('VP_WATCH_EXPERIMENT_MODE', 'filter_b_rr_1x')
    vp_watch_experiment_min_rr: float = float(os.getenv('VP_WATCH_EXPERIMENT_MIN_RR', '1.0'))
    vp_watch_snapshot_dir: str = os.getenv('VP_WATCH_SNAPSHOT_DIR', '')
    # Volume-price x sector-capital resonance shadow tracking toggle (disable to roll back cleanly)
    vp_resonance_enabled: bool = _env_bool('VP_RESONANCE_ENABLED', True)

    def prepare(self):
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

    def hotspot_parameters(self) -> dict:
        return {
            "coverage_threshold": self.coverage_threshold,
            "breadth_coverage_threshold": self.breadth_coverage_threshold,
            "amount_verified": self.amount_verified,
            "candidate_min_persistence_count": self.candidate_min_persistence_count,
            "candidate_min_rs_score": self.candidate_min_rs_score,
            "candidate_require_positive_excess": self.candidate_require_positive_excess,
            "candidate_top_n": self.candidate_top_n,
            "lifecycle_confirmation_days": self.lifecycle_confirmation_days,
            "lifecycle_history_days": self.lifecycle_history_days,
            "validation_min_samples": self.validation_min_samples,
            "defaults_status": "research_unverified_defaults",
        }

    def selection_parameters(self) -> dict:
        return {
            "breadth_coverage_threshold": self.breadth_coverage_threshold,
            "weight_distortion_min_up_ratio": self.weight_distortion_min_up_ratio,
            "weight_distortion_min_median_pct": self.weight_distortion_min_median_pct,
            "weight_distortion_min_vol_up_ratio": self.weight_distortion_min_vol_up_ratio,
            "concept_top_n": self.concept_top_n,
            "industry_top_ratio": self.industry_top_ratio,
            "concept_persistence_min_count": self.concept_persistence_min_count,
            "concept_require_positive_r5_excess": self.concept_require_positive_r5_excess,
            "composite_concept_weight": self.composite_concept_weight,
            "composite_industry_weight": self.composite_industry_weight,
            "jaccard_cluster_threshold": self.jaccard_cluster_threshold,
            "jaccard_linked_threshold": self.jaccard_linked_threshold,
            "cluster_corr_window_days": self.cluster_corr_window_days,
            "stock_rs_min_percentile": self.stock_rs_min_percentile,
            "stock_min_listing_bars": self.stock_min_listing_bars,
            "stock_min_liquidity_quantile": self.stock_min_liquidity_quantile,
            "stock_amount_window_days": self.stock_amount_window_days,
            "stock_climax_vol_ratio": self.stock_climax_vol_ratio,
            "stock_climax_drop_pct": self.stock_climax_drop_pct,
            "stock_surge_lookback_days": self.stock_surge_lookback_days,
            "stock_surge_min_return": self.stock_surge_min_return,
            "stock_surge_avg_vol_ratio": self.stock_surge_avg_vol_ratio,
            "stock_surge_peak_vol_ratio": self.stock_surge_peak_vol_ratio,
            "stock_pullback_max_days": self.stock_pullback_max_days,
            "stock_pullback_max_vol_ratio": self.stock_pullback_max_vol_ratio,
            "stock_pullback_today_max_vol_ratio": self.stock_pullback_today_max_vol_ratio,
            "stock_pullback_max_retracement": self.stock_pullback_max_retracement,
            "stock_max_candidates": self.stock_max_candidates,
            "defaults_status": "research_unverified_defaults",
        }

    def validation_parameters(self) -> dict:
        return {
            "validation_min_member_sector_rate": self.validation_min_member_sector_rate,
            "validation_min_stock_sync_rate": self.validation_min_stock_sync_rate,
            "validation_min_breadth_valid_rate": self.validation_min_breadth_valid_rate,
            "validation_max_catalog_drop_ratio": self.validation_max_catalog_drop_ratio,
            "validation_min_gn_catalog": self.validation_min_gn_catalog,
            "validation_min_hy_catalog": self.validation_min_hy_catalog,
            "validation_min_index_member_corr": self.validation_min_index_member_corr,
            "validation_max_divergent_sector_ratio": self.validation_max_divergent_sector_ratio,
            "validation_max_spread_close": self.validation_max_spread_close,
            "validation_max_spread_intraday": self.validation_max_spread_intraday,
            "validation_min_live_quote_coverage": self.validation_min_live_quote_coverage,
            "validation_max_market_amount_warn_diff": self.validation_max_market_amount_warn_diff,
            "validation_max_market_amount_block_diff": self.validation_max_market_amount_block_diff,
        }

    def regime_parameters(self) -> dict:
        return {
            "regime_weight_index_trend": self.regime_weight_index_trend,
            "regime_weight_volume": self.regime_weight_volume,
            "regime_weight_breadth": self.regime_weight_breadth,
            "regime_weight_zt_emotion": self.regime_weight_zt_emotion,
            "regime_weight_capital": self.regime_weight_capital,
            "regime_strong_threshold": self.regime_strong_threshold,
            "regime_neutral_threshold": self.regime_neutral_threshold,
            "regime_zt_mode": self.regime_zt_mode,
            "regime_min_history_days": self.regime_min_history_days,
            "regime_capital_min_coverage": self.regime_capital_min_coverage,
            "defaults_status": "research_unverified_defaults",
        }

    def sector_capital_parameters(self) -> dict:
        return {
            "sector_capital_min_coverage": self.sector_capital_min_coverage,
            "sector_capital_quote_min_coverage": self.sector_capital_quote_min_coverage,
            "sector_capital_bse_isolate_zero": self.sector_capital_bse_isolate_zero,
            "sector_capital_overlap_jaccard": self.sector_capital_overlap_jaccard,
        }

    def sector_capital_judge_parameters(self) -> dict:
        return {
            "role_history_window_days": self.role_history_window_days,
            "role_mainline_capital_top_pct": self.role_mainline_capital_top_pct,
            "role_mainline_min_gain_pct": self.role_mainline_min_gain_pct,
            "role_mainline_min_up_ratio": self.role_mainline_min_up_ratio,
            "role_mainline_leader_min_gain_pct": self.role_mainline_leader_min_gain_pct,
            "role_relay_capital_top_pct": self.role_relay_capital_top_pct,
            "role_relay_min_inflow_days": self.role_relay_min_inflow_days,
            "role_relay_min_rs_pct": self.role_relay_min_rs_pct,
            "role_relay_leader_min_gain_pct": self.role_relay_leader_min_gain_pct,
            "role_ebbing_max_gain_pct": self.role_ebbing_max_gain_pct,
            "role_ebbing_max_up_ratio": self.role_ebbing_max_up_ratio,
            "role_ebbing_weaken_ratio": self.role_ebbing_weaken_ratio,
            "role_crash_outflow_top_pct": self.role_crash_outflow_top_pct,
            "role_crash_min_drop_pct": self.role_crash_min_drop_pct,
            "role_crash_max_up_ratio": self.role_crash_max_up_ratio,
            "role_crash_leader_drop_pct": self.role_crash_leader_drop_pct,
            "role_repair_min_gain_pct": self.role_repair_min_gain_pct,
            "role_repair_min_up_ratio": self.role_repair_min_up_ratio,
            "role_repair_min_ratio_rebound": self.role_repair_min_ratio_rebound,
            "role_repair_outflow_shrink_ratio": self.role_repair_outflow_shrink_ratio,
            "signal_ferment_min_gain_pct": self.signal_ferment_min_gain_pct,
            "signal_ferment_min_up_ratio": self.signal_ferment_min_up_ratio,
            "signal_ferment_leader_min_gain_pct": self.signal_ferment_leader_min_gain_pct,
            "signal_warming_min_gain_pct": self.signal_warming_min_gain_pct,
            "signal_warming_max_gain_pct": self.signal_warming_max_gain_pct,
            "signal_warming_min_up_ratio": self.signal_warming_min_up_ratio,
            "signal_warming_min_delta_rs_pct": self.signal_warming_min_delta_rs_pct,
            "signal_capital_lead_min_gain_pct": self.signal_capital_lead_min_gain_pct,
            "signal_capital_lead_max_gain_pct": self.signal_capital_lead_max_gain_pct,
            "signal_capital_lead_top_pct": self.signal_capital_lead_top_pct,
            "signal_capital_lead_max_top3_conc": self.signal_capital_lead_max_top3_conc,
            "signal_capital_lead_min_close_days": self.signal_capital_lead_min_close_days,
            "signal_capital_lead_min_intraday_deltas": self.signal_capital_lead_min_intraday_deltas,
            "defaults_status": "research_unverified_defaults",
        }
