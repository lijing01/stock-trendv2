"""Volume-Price Pattern Watchlist Top 20 (Paths A/B/C).

Independent watchlist rendered at the end of the rotation report (before footer) and
published as `selection.json["volume_price_watch"]`. Strictly read-only on DuckDB;
intraday estimates remain strictly in memory and never mutate daily bars.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime
import math
from statistics import median
from typing import Any, Mapping, Sequence

from .breadth import (
    StockDailyBar,
    detect_limit_flags,
    enrich_stock_bar,
    infer_price_limit_ratio,
    is_delisting_stock,
    is_st_stock,
)
from .calendar import SHANGHAI
from .intraday_selection import FULL_TRADING_MINUTES, compute_intraday_projection
from .stock_selector import _quantile, _stock_ma, locate_surge_pullback_window
from .volume_price_payoff import (
    DEFAULT_COST_BPS_GRID,
    build_experimental_watch_selection,
    compute_atr14,
    compute_payoff_metrics,
    compute_space_risk_metrics,
    evaluate_intraday_close_retention,
    evaluate_launch_gates,
    paired_block_bootstrap,
    save_intraday_watch_snapshot,
    simulate_equal_budget_portfolio,
    simulate_trade,
    stratify_payoff_metrics,
)


PATTERN_A_CODE = "A"
PATTERN_B_CODE = "B"
PATTERN_C_CODE = "C"
VP_WATCH_BASELINE_VERSION = "baseline_v1"
VP_WATCH_EXPERIMENTAL_VERSION = "payoff_exp_v1"
VP_WATCH_CONFIG_VERSION = "vp_watch_v1_payoff_p0p2_path_c"
PATTERN_LABELS: dict[str, str] = {
    "A": "放量小涨",
    "B": "缩量回调",
    "C": "波段上涨缩量回调",
    "A+B": "放量小涨+缩量回调",
    "A+C": "放量小涨+波段上涨缩量回调",
    "B+C": "缩量回调+波段上涨缩量回调",
    "A+B+C": "放量小涨+缩量回调+波段上涨缩量回调",
}
BG_LABELS: dict[str, str] = {
    "sideways": "横盘",
    "downtrend": "下跌",
}


@dataclass(frozen=True)
class VolumePriceWatchConfig:
    top_n: int = 20
    min_display_score: float = 70.0
    min_listing_bars: int = 60
    min_liquidity_quantile: float = 0.20
    intraday_min_minutes: float = 30.0
    # Path A: post-sideways or post-downtrend moderate volume-backed gain
    bg_window_days: int = 20
    sideways_max_amp: float = 0.12
    sideways_max_abs_return: float = 0.05
    downtrend_min_return: float = -0.25
    downtrend_max_return: float = -0.08
    downtrend_max_close_pos: float = 0.50
    a_min_pct: float = 0.005
    a_max_pct: float = 0.035
    a_vol_window_days: int = 5
    a_min_vol_ratio: float = 1.50
    a_max_vol_ratio: float = 4.00
    a_min_close_pos: float = 0.65
    # Path B: post-surge low-volume pullback holding MA20
    pullback_max_days: int = 5
    surge_lookback_days: int = 5
    b_min_surge_return: float = 0.08
    b_base_vol_days: int = 5
    b_min_surge_up_vol_ratio: float = 1.30
    b_min_surge_peak_vol_ratio: float = 1.50
    b_max_pullback_vol_ratio: float = 0.75
    b_max_today_vol_ratio: float = 0.80
    b_max_retracement: float = 0.50
    b_climax_drop_pct: float = -0.05
    b_ma20_window: int = 20
    b_ma20_min_slope_ratio: float = 0.998
    # Path C: medium-term volume-backed rise followed by a low-volume pullback
    enable_c: bool = True
    c_peak_lookback_days: int = 11
    c_min_pullback_days: int = 2
    c_max_pullback_days: int = 10
    c_base_lookback_days: int = 20
    c_min_surge_days: int = 6
    c_max_surge_days: int = 20
    c_min_surge_return: float = 0.15
    c_base_vol_days: int = 5
    c_min_surge_up_vol_ratio: float = 1.30
    c_min_surge_peak_vol_ratio: float = 1.50
    c_max_pullback_vol_ratio: float = 0.75
    c_max_today_vol_ratio: float = 0.80
    c_max_retracement: float = 0.50
    c_climax_drop_pct: float = -0.05
    # Industry breadth score
    min_industry_peers: int = 10
    neutral_industry_score: float = 5.0
    max_industry_score: float = 10.0


@dataclass(frozen=True)
class VolumeUnitCheck:
    unit: str  # "shares" | "lots" | "unknown"
    multiplier_to_shares: float | None
    checked_rows: int
    share_matches: int
    lot_matches: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "unit": self.unit,
            "multiplier_to_shares": self.multiplier_to_shares,
            "checked_rows": self.checked_rows,
            "share_matches": self.share_matches,
            "lot_matches": self.lot_matches,
        }


@dataclass(frozen=True)
class PathAEval:
    passed: bool
    background: str | None = None  # "sideways" | "downtrend"
    bg_days: int = 20
    bg_return: float | None = None
    bg_amplitude: float | None = None
    bg_high: float | None = None
    today_low: float | None = None
    prev_close_pos: float | None = None
    pct_change: float | None = None
    vol_ratio_5d: float | None = None
    close_pos: float | None = None
    volume_score: float = 0.0
    price_score: float = 0.0
    structure_score: float = 0.0
    reason: str = ""
    window_missing: bool = False


@dataclass(frozen=True)
class PathBEval:
    passed: bool
    surge_return: float | None = None
    surge_up_vol_ratio: float | None = None
    surge_peak_vol_ratio: float | None = None
    pullback_days: int | None = None
    pullback_vol_ratio: float | None = None
    today_vol_ratio: float | None = None
    retracement: float | None = None
    peak_close: float | None = None
    pullback_min_low: float | None = None
    ma20: float | None = None
    prev_ma20: float | None = None
    volume_score: float = 0.0
    price_score: float = 0.0
    structure_score: float = 0.0
    reason: str = ""
    window_missing: bool = False


@dataclass(frozen=True)
class PathCEval:
    passed: bool
    base_date: date | None = None
    peak_date: date | None = None
    surge_days: int | None = None
    surge_return: float | None = None
    surge_up_vol_ratio: float | None = None
    surge_peak_vol_ratio: float | None = None
    pullback_days: int | None = None
    pullback_vol_ratio: float | None = None
    today_vol_ratio: float | None = None
    retracement: float | None = None
    peak_close: float | None = None
    pullback_min_low: float | None = None
    ma5: float | None = None
    ma10: float | None = None
    ma20: float | None = None
    prev_ma20: float | None = None
    volume_score: float = 0.0
    price_score: float = 0.0
    structure_score: float = 0.0
    reason: str = ""
    window_missing: bool = False


def _clamp01(value: float) -> float:
    if not math.isfinite(value):
        return 0.0
    return max(0.0, min(1.0, float(value)))


def _finite(value: Any) -> float | None:
    if value is None or isinstance(value, bool) or value == "":
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _finite_pos(value: Any) -> float | None:
    parsed = _finite(value)
    return parsed if parsed is not None and parsed > 0 else None


def _in_price_band(avg_price: float, low: float, high: float, *, tol_ratio: float = 0.02, tol_abs: float = 0.02) -> bool:
    return (low * (1.0 - tol_ratio) - tol_abs) <= avg_price <= (high * (1.0 + tol_ratio) + tol_abs)


def detect_volume_unit(
    samples: Sequence[tuple[float | None, float | None, float | None, float | None]],
) -> VolumeUnitCheck:
    """Verify whether volume is reported in shares (1x) or lots (100x) via amount / volume vs [low, high].

    Each sample is `(low, high, volume, amount)`.
    """
    checked = 0
    share_hits = 0
    lot_hits = 0
    for low_v, high_v, vol_v, amt_v in samples:
        lo = _finite_pos(low_v)
        hi = _finite_pos(high_v)
        vol = _finite_pos(vol_v)
        amt = _finite_pos(amt_v)
        if lo is None or hi is None or hi < lo or vol is None or amt is None:
            continue
        checked += 1
        avg_share = amt / vol
        avg_lot = amt / (vol * 100.0)
        if _in_price_band(avg_share, lo, hi):
            share_hits += 1
        if _in_price_band(avg_lot, lo, hi):
            lot_hits += 1

    if checked == 0:
        return VolumeUnitCheck("unknown", None, 0, 0, 0)
    share_ratio = share_hits / checked
    lot_ratio = lot_hits / checked
    if share_ratio >= 0.80 and lot_ratio < 0.15:
        return VolumeUnitCheck("shares", 1.0, checked, share_hits, lot_hits)
    if lot_ratio >= 0.80 and share_ratio < 0.15:
        return VolumeUnitCheck("lots", 100.0, checked, share_hits, lot_hits)
    return VolumeUnitCheck("unknown", None, checked, share_hits, lot_hits)


def _detect_bars_volume_unit(
    indexed: Mapping[str, Mapping[date, StockDailyBar]],
    as_of: date,
) -> VolumeUnitCheck:
    samples: list[tuple[float | None, float | None, float | None, float | None]] = []
    for by_day in indexed.values():
        bar = by_day.get(as_of)
        if bar is None or bar.is_suspended:
            continue
        samples.append((bar.low, bar.high, bar.volume, bar.amount))
    if not samples:
        for by_day in indexed.values():
            for bar in by_day.values():
                if not bar.is_suspended:
                    samples.append((bar.low, bar.high, bar.volume, bar.amount))
                    break
    return detect_volume_unit(samples)


def _valid_ohlc_bar(bar: StockDailyBar | None) -> bool:
    if bar is None or bar.is_suspended:
        return False
    o = _finite_pos(bar.eff_open)
    h = _finite_pos(bar.eff_high)
    l = _finite_pos(bar.eff_low)
    c = _finite_pos(bar.eff_close)
    if o is None or h is None or l is None or c is None:
        return False
    tol = max(0.02, 0.002 * c)
    return (l <= min(o, c) + tol) and (h + tol >= max(o, c)) and (h >= l)


def _check_window_price_continuity(
    code: str,
    stock_name: str,
    market: int | None,
    by_day: Mapping[date, StockDailyBar],
    days: Sequence[date],
    *,
    lookback: int = 30,
) -> tuple[bool, str | None]:
    """Ensure same-caliber prices without unconfirmed ex-rights breaks over the active evaluation window."""
    t_idx = len(days) - 1
    start_idx = max(0, t_idx - lookback)
    window_bars: list[StockDailyBar] = []
    for idx in range(start_idx, t_idx + 1):
        bar = by_day.get(days[idx])
        if bar is None or bar.is_suspended or _finite_pos(bar.close) is None:
            continue
        window_bars.append(bar)
    if not window_bars:
        return False, "window_empty"

    qfq_flags = [bar.qfq_close is not None for bar in window_bars]
    if any(qfq_flags) and not all(qfq_flags):
        return False, "mixed_qfq_and_raw_in_window"

    limit_ratio = infer_price_limit_ratio(code, stock_name=stock_name, market=market)
    max_normal_drop = -(limit_ratio + 0.04)

    for i in range(1, len(window_bars)):
        prev = window_bars[i - 1]
        curr = window_bars[i]
        prev_raw = _finite_pos(prev.close)
        curr_raw = _finite_pos(curr.close)
        prev_eff = _finite_pos(prev.eff_close)
        curr_eff = _finite_pos(curr.eff_close)
        if prev_raw is None or curr_raw is None or prev_eff is None or curr_eff is None:
            return False, "missing_close_in_window"

        eff_ret = curr_eff / prev_eff - 1.0
        curr_pre = _finite_pos(curr.pre_close)
        ex_event = curr_pre is not None and abs(curr_pre - prev_raw) >= 0.01
        if ex_event:
            if curr.qfq_close is None or prev.qfq_close is None:
                return False, f"unadjusted_ex_rights:{curr.trade_date.isoformat()}"
            true_ret = curr_raw / curr_pre - 1.0
            eff_chg = curr_eff - prev_eff
            true_chg = curr_raw - curr_pre
            ratio_ok = abs(eff_ret - true_ret) <= 0.04
            linear_ok = abs(eff_chg - true_chg) <= max(0.08, 0.03 * curr_pre)
            if not (ratio_ok or linear_ok):
                return False, f"ex_rights_continuity_mismatch:{curr.trade_date.isoformat()}"
        elif eff_ret < max_normal_drop:
            # Unexplained cliff beyond exchange limit-down buffer
            prev_unshifted = prev.qfq_close is None or abs(prev_raw - prev.qfq_close) < 0.005
            curr_unshifted = curr.qfq_close is None or abs(curr_raw - curr.qfq_close) < 0.005
            if prev_unshifted and curr_unshifted:
                return False, f"unconfirmed_price_cliff:{curr.trade_date.isoformat()}"

    return True, None


def filter_watch_candidates(
    indexed: Mapping[str, Mapping[date, StockDailyBar]],
    days: Sequence[date],
    *,
    as_of: date,
    volume_multiplier: float = 1.0,
    config: VolumePriceWatchConfig | None = None,
    valid_bar_counts: Mapping[str, int] | None = None,
) -> tuple[list[str], dict[str, Any]]:
    """Stage 1: Base filtering reusing stock_selector rules + watch-specific exclusions."""
    cfg = config or VolumePriceWatchConfig()
    excluded_counts: dict[str, int] = {
        "missing_bar": 0,
        "st_or_delisting": 0,
        "suspended": 0,
        "sub_new_lt_min_bars": 0,
        "missing_liquidity": 0,
        "low_liquidity_bottom_quantile": 0,
        "limit_up_or_down": 0,
        "one_word_board": 0,
        "invalid_price_or_volume": 0,
        "unconfirmed_ex_rights": 0,
        "missing_required_window": 0,
    }
    pre_tradable: dict[str, dict[str, Any]] = {}
    recent_20 = days[-20:] if len(days) >= 20 else days
    min_liq_days = min(15, len(recent_20))

    for code in sorted(indexed):
        by_day = indexed[code]
        today = by_day.get(as_of)
        if today is None:
            excluded_counts["missing_bar"] += 1
            continue
        name = today.stock_name or code
        if today.is_st or is_st_stock(name) or is_delisting_stock(name):
            excluded_counts["st_or_delisting"] += 1
            continue
        if today.is_suspended or _finite_pos(today.close) is None or _finite_pos(today.volume) is None:
            excluded_counts["suspended"] += 1
            continue

        if valid_bar_counts is not None:
            valid_history_count = int(valid_bar_counts.get(code, 0))
        else:
            valid_history_count = sum(1 for bar in by_day.values() if _finite_pos(bar.close) is not None)
        if today.list_date is not None:
            calendar_age = sum(1 for day in days if day >= today.list_date)
            listing_age = (
                min(valid_history_count, calendar_age)
                if len(days) >= cfg.min_listing_bars
                else calendar_age
            )
        else:
            listing_age = valid_history_count
        if listing_age < cfg.min_listing_bars:
            excluded_counts["sub_new_lt_min_bars"] += 1
            continue

        amts = [
            amt
            for d in recent_20
            if d in by_day and not by_day[d].is_suspended
            for amt in (_finite_pos(by_day[d].amount),)
            if amt is not None
        ]
        if len(amts) < min_liq_days or _finite_pos(today.amount) is None:
            excluded_counts["missing_liquidity"] += 1
            continue
        pre_tradable[code] = {
            "today": today,
            "name": name,
            "avg_amount_20d": sum(amts) / len(amts),
        }

    liq_values = [item["avg_amount_20d"] for item in pre_tradable.values()]
    liquidity_cutoff = _quantile(liq_values, cfg.min_liquidity_quantile) if len(liq_values) >= 2 else None

    eligible: list[str] = []
    for code, item in pre_tradable.items():
        if liquidity_cutoff is not None and item["avg_amount_20d"] < liquidity_cutoff:
            excluded_counts["low_liquidity_bottom_quantile"] += 1
            continue

        today: StockDailyBar = item["today"]
        name: str = item["name"]
        by_day = indexed[code]

        # Watch-specific checks: price/volume validity, one-word board, limit up/down, ex-rights continuity
        if not _valid_ohlc_bar(today) or _finite_pos(today.volume) is None or _finite_pos(today.amount) is None:
            excluded_counts["invalid_price_or_volume"] += 1
            continue

        raw_lo = _finite_pos(today.low)
        raw_hi = _finite_pos(today.high)
        raw_vol = _finite_pos(today.volume)
        raw_amt = _finite_pos(today.amount)
        if raw_lo is not None and raw_hi is not None and raw_vol is not None and raw_amt is not None:
            avg_px = raw_amt / (raw_vol * volume_multiplier)
            if not _in_price_band(avg_px, raw_lo, raw_hi, tol_ratio=0.08, tol_abs=0.05):
                excluded_counts["invalid_price_or_volume"] += 1
                continue

        eff_h = _finite_pos(today.eff_high)
        eff_l = _finite_pos(today.eff_low)
        if eff_h is None or eff_l is None or abs(eff_h - eff_l) <= 1e-6:
            excluded_counts["one_word_board"] += 1
            continue

        lim_up = today.is_limit_up
        lim_dn = today.is_limit_down
        if lim_up is None or lim_dn is None:
            det_up, det_dn = detect_limit_flags(
                code,
                today.close,
                today.pre_close,
                stock_name=name,
                market=today.market,
                is_suspended=bool(today.is_suspended),
            )
            lim_up = det_up if lim_up is None else lim_up
            lim_dn = det_dn if lim_dn is None else lim_dn
        if lim_up or lim_dn:
            excluded_counts["limit_up_or_down"] += 1
            continue

        cont_ok, _ = _check_window_price_continuity(code, name, today.market, by_day, days)
        if not cont_ok:
            excluded_counts["unconfirmed_ex_rights"] += 1
            continue

        eligible.append(code)

    diag = {
        "total_stocks": len(indexed),
        "pre_tradable_count": len(pre_tradable),
        "liquidity_cutoff_20d_amount": liquidity_cutoff,
        "eligible_count": len(eligible),
        "excluded_counts": excluded_counts,
    }
    return eligible, diag


def evaluate_path_a(
    by_day: Mapping[date, StockDailyBar],
    days: Sequence[date],
    *,
    config: VolumePriceWatchConfig | None = None,
) -> PathAEval:
    """Path A: Post-sideways or post-downtrend moderate volume-backed gain."""
    cfg = config or VolumePriceWatchConfig()
    t_idx = len(days) - 1
    if t_idx < max(cfg.bg_window_days, cfg.a_vol_window_days):
        return PathAEval(False, window_missing=True)

    today = by_day.get(days[t_idx])
    if not _valid_ohlc_bar(today):
        return PathAEval(False, window_missing=True)
    assert today is not None
    today_o = _finite_pos(today.eff_open)
    today_h = _finite_pos(today.eff_high)
    today_l = _finite_pos(today.eff_low)
    today_c = _finite_pos(today.eff_close)
    today_v = _finite_pos(today.volume)
    if (
        today_o is None
        or today_h is None
        or today_l is None
        or today_c is None
        or today_v is None
        or today_h <= today_l
    ):
        return PathAEval(False, window_missing=True)

    # Strictly prior 20 trading days (T excluded)
    bg_bars: list[StockDailyBar] = []
    for idx in range(t_idx - cfg.bg_window_days, t_idx):
        bar = by_day.get(days[idx])
        if not _valid_ohlc_bar(bar):
            return PathAEval(False, window_missing=True)
        assert bar is not None
        bg_bars.append(bar)

    # Strictly prior 5 trading days for volume baseline (T excluded)
    prior5_vols: list[float] = []
    for idx in range(t_idx - cfg.a_vol_window_days, t_idx):
        bar = by_day.get(days[idx])
        if bar is None or bar.is_suspended:
            return PathAEval(False, window_missing=True)
        vol = _finite_pos(bar.volume)
        if vol is None:
            return PathAEval(False, window_missing=True)
        prior5_vols.append(vol)
    avg_vol_5d = sum(prior5_vols) / len(prior5_vols)

    first_c = float(bg_bars[0].eff_close)  # type: ignore[arg-type]
    last_c = float(bg_bars[-1].eff_close)  # type: ignore[arg-type]
    bg_high = max(float(b.eff_high) for b in bg_bars)  # type: ignore[arg-type]
    bg_low = min(float(b.eff_low) for b in bg_bars)  # type: ignore[arg-type]

    bg_ret = last_c / first_c - 1.0
    bg_amp = bg_high / bg_low - 1.0
    prev_pos = (last_c - bg_low) / (bg_high - bg_low) if bg_high > bg_low else 0.5

    eps = 1e-12
    is_sideways = (bg_amp <= cfg.sideways_max_amp + eps) and (abs(bg_ret) <= cfg.sideways_max_abs_return + eps)
    is_downtrend = (
        (cfg.downtrend_min_return - eps <= bg_ret <= cfg.downtrend_max_return + eps)
        and (prev_pos <= cfg.downtrend_max_close_pos + eps)
    )
    if not (is_sideways or is_downtrend):
        return PathAEval(
            False,
            bg_days=cfg.bg_window_days,
            bg_return=bg_ret,
            bg_amplitude=bg_amp,
            prev_close_pos=prev_pos,
        )

    background = "sideways" if is_sideways else "downtrend"
    pct_today = today_c / last_c - 1.0
    vol_ratio_5d = today_v / avg_vol_5d
    close_pos = (today_c - today_l) / (today_h - today_l)

    passed = (
        (cfg.a_min_pct - eps <= pct_today <= cfg.a_max_pct + eps)
        and (today_c > today_o)
        and (cfg.a_min_vol_ratio - eps <= vol_ratio_5d <= cfg.a_max_vol_ratio + eps)
        and (close_pos >= cfg.a_min_close_pos - eps)
    )
    if not passed:
        return PathAEval(
            False,
            background=background,
            bg_days=cfg.bg_window_days,
            bg_return=bg_ret,
            bg_amplitude=bg_amp,
            prev_close_pos=prev_pos,
            pct_change=pct_today,
            vol_ratio_5d=vol_ratio_5d,
            close_pos=close_pos,
        )

    vol_score = 35.0 * _clamp01(1.0 - abs(vol_ratio_5d - 2.25) / 1.75)
    price_score = 30.0 * _clamp01(close_pos)
    if is_sideways:
        struct_score = 25.0 * _clamp01(1.0 - bg_amp / 0.18)
        reason = (
            f"横盘 {cfg.bg_window_days} 日，振幅 {bg_amp * 100:.1f}%，"
            f"今日放量 {vol_ratio_5d:.1f} 倍，涨 {pct_today * 100:.1f}%"
        )
    else:
        struct_score = 25.0 * _clamp01(1.0 - prev_pos)
        reason = (
            f"下跌 {cfg.bg_window_days} 日({bg_ret * 100:.1f}%)，"
            f"今日放量 {vol_ratio_5d:.1f} 倍，涨 {pct_today * 100:.1f}%"
        )

    return PathAEval(
        passed=True,
        background=background,
        bg_days=cfg.bg_window_days,
        bg_return=bg_ret,
        bg_amplitude=bg_amp,
        bg_high=bg_high,
        today_low=today_l,
        prev_close_pos=prev_pos,
        pct_change=pct_today,
        vol_ratio_5d=vol_ratio_5d,
        close_pos=close_pos,
        volume_score=vol_score,
        price_score=price_score,
        structure_score=struct_score,
        reason=reason,
    )


def evaluate_path_b(
    by_day: Mapping[date, StockDailyBar],
    days: Sequence[date],
    *,
    config: VolumePriceWatchConfig | None = None,
) -> PathBEval:
    """Path B: Post-volume-surge low-volume pullback holding MA20 support (using raw volume)."""
    cfg = config or VolumePriceWatchConfig()
    t_idx = len(days) - 1
    if t_idx < cfg.b_ma20_window:
        return PathBEval(False, window_missing=True)

    today = by_day.get(days[t_idx])
    if not _valid_ohlc_bar(today):
        return PathBEval(False, window_missing=True)
    assert today is not None
    today_c = _finite_pos(today.eff_close)
    today_v = _finite_pos(today.volume)
    ma20 = _stock_ma(by_day, days, cfg.b_ma20_window, end_offset=0)
    prev_ma20 = _stock_ma(by_day, days, cfg.b_ma20_window, end_offset=1)
    if today_c is None or today_v is None or ma20 is None or prev_ma20 is None:
        return PathBEval(False, window_missing=True)

    eps = 1e-12
    if today_c < ma20 - eps or ma20 < cfg.b_ma20_min_slope_ratio * prev_ma20 - eps:
        return PathBEval(False, ma20=ma20, prev_ma20=prev_ma20)

    window = locate_surge_pullback_window(
        by_day,
        days,
        pullback_max_days=cfg.pullback_max_days,
        surge_lookback_days=cfg.surge_lookback_days,
    )
    if window is None:
        return PathBEval(False, ma20=ma20, prev_ma20=prev_ma20, window_missing=True)

    peak_idx = window.peak_idx
    peak_close = window.peak_close
    base_idx = window.base_idx
    base_close = window.base_close
    pullback_days = window.pullback_days
    surge_return = window.surge_return

    if surge_return < cfg.b_min_surge_return - eps:
        return PathBEval(
            False,
            surge_return=surge_return,
            pullback_days=pullback_days,
            ma20=ma20,
            prev_ma20=prev_ma20,
        )

    retracement = (peak_close - today_c) / (peak_close - base_close)
    if not (eps < retracement <= cfg.b_max_retracement + eps):
        return PathBEval(
            False,
            surge_return=surge_return,
            pullback_days=pullback_days,
            retracement=retracement,
            ma20=ma20,
            prev_ma20=prev_ma20,
        )

    # Baseline volume: base_idx and prior 4 trading days (5 trading days inclusive of base_idx)
    base_vol_start = base_idx - cfg.b_base_vol_days + 1
    if base_vol_start < 0:
        return PathBEval(False, window_missing=True)
    base_vols: list[float] = []
    for idx in range(base_vol_start, base_idx + 1):
        bar = by_day.get(days[idx])
        if bar is None or bar.is_suspended:
            return PathBEval(False, window_missing=True)
        vol = _finite_pos(bar.volume)
        if vol is None:
            return PathBEval(False, window_missing=True)
        base_vols.append(vol)
    base_vol_5d = sum(base_vols) / len(base_vols)

    # Surge phase (base_idx + 1 .. peak_idx]: rising-day avg volume U
    surge_up_vols: list[float] = []
    for idx in range(base_idx + 1, peak_idx + 1):
        bar = by_day.get(days[idx])
        prev_bar = by_day.get(days[idx - 1])
        if bar is None or bar.is_suspended or prev_bar is None:
            return PathBEval(False, window_missing=True)
        vol = _finite_pos(bar.volume)
        curr_c = _finite_pos(bar.eff_close)
        prev_c = _finite_pos(prev_bar.eff_close)
        if vol is None or curr_c is None or prev_c is None:
            return PathBEval(False, window_missing=True)
        if curr_c > prev_c:
            surge_up_vols.append(vol)

    if not surge_up_vols:
        return PathBEval(
            False,
            surge_return=surge_return,
            pullback_days=pullback_days,
            retracement=retracement,
            ma20=ma20,
            prev_ma20=prev_ma20,
        )

    u_avg_vol = sum(surge_up_vols) / len(surge_up_vols)
    u_ratio = u_avg_vol / base_vol_5d
    peak_up_ratio = max(surge_up_vols) / base_vol_5d
    if u_ratio < cfg.b_min_surge_up_vol_ratio - eps or peak_up_ratio < cfg.b_min_surge_peak_vol_ratio - eps:
        return PathBEval(
            False,
            surge_return=surge_return,
            surge_up_vol_ratio=u_ratio,
            surge_peak_vol_ratio=peak_up_ratio,
            pullback_days=pullback_days,
            retracement=retracement,
            ma20=ma20,
            prev_ma20=prev_ma20,
        )

    # Pullback phase (peak_idx + 1 .. t_idx]: volume contraction & no high-volume dump day
    pullback_vols: list[float] = []
    pullback_lows: list[float] = []
    for idx in range(peak_idx + 1, t_idx + 1):
        bar = by_day.get(days[idx])
        prev_bar = by_day.get(days[idx - 1])
        if bar is None or bar.is_suspended or prev_bar is None:
            return PathBEval(False, window_missing=True)
        vol = _finite_pos(bar.volume)
        curr_c = _finite_pos(bar.eff_close)
        prev_c = _finite_pos(prev_bar.eff_close)
        curr_l = _finite_pos(bar.eff_low)
        if vol is None or curr_c is None or prev_c is None:
            return PathBEval(False, window_missing=True)
        day_pct = curr_c / prev_c - 1.0
        if day_pct <= cfg.b_climax_drop_pct + eps and vol >= u_avg_vol - eps:
            return PathBEval(
                False,
                surge_return=surge_return,
                surge_up_vol_ratio=u_ratio,
                surge_peak_vol_ratio=peak_up_ratio,
                pullback_days=pullback_days,
                retracement=retracement,
                ma20=ma20,
                prev_ma20=prev_ma20,
            )
        pullback_vols.append(vol)
        if curr_l is not None:
            pullback_lows.append(curr_l)

    pullback_avg_vol = sum(pullback_vols) / len(pullback_vols)
    pullback_min_low = min(pullback_lows) if len(pullback_lows) == len(pullback_vols) and pullback_lows else None
    v_ratio = pullback_avg_vol / u_avg_vol
    today_vol_ratio = today_v / u_avg_vol
    if v_ratio > cfg.b_max_pullback_vol_ratio + eps or today_vol_ratio > cfg.b_max_today_vol_ratio + eps:
        return PathBEval(
            False,
            surge_return=surge_return,
            surge_up_vol_ratio=u_ratio,
            surge_peak_vol_ratio=peak_up_ratio,
            pullback_days=pullback_days,
            pullback_vol_ratio=v_ratio,
            today_vol_ratio=today_vol_ratio,
            retracement=retracement,
            ma20=ma20,
            prev_ma20=prev_ma20,
        )

    vol_score = 35.0 * _clamp01((0.85 - v_ratio) / 0.50)
    price_score = 30.0 * _clamp01(1.0 - abs(retracement - 0.25) / 0.35)
    struct_score = 25.0 * _clamp01((u_ratio - 1.0) / 1.0)
    reason = (
        f"前期放量涨 {surge_return * 100:.1f}%({u_ratio:.1f}倍量)，"
        f"缩量回调 {pullback_days} 日(缩量比 {v_ratio:.2f})，回撤 {retracement * 100:.1f}%"
    )
    return PathBEval(
        passed=True,
        surge_return=surge_return,
        surge_up_vol_ratio=u_ratio,
        surge_peak_vol_ratio=peak_up_ratio,
        pullback_days=pullback_days,
        pullback_vol_ratio=v_ratio,
        today_vol_ratio=today_vol_ratio,
        retracement=retracement,
        peak_close=peak_close,
        pullback_min_low=pullback_min_low,
        ma20=ma20,
        prev_ma20=prev_ma20,
        volume_score=vol_score,
        price_score=price_score,
        structure_score=struct_score,
        reason=reason,
    )


def evaluate_path_c(
    by_day: Mapping[date, StockDailyBar],
    days: Sequence[date],
    *,
    config: VolumePriceWatchConfig | None = None,
) -> PathCEval:
    """Path C: medium-term volume-backed rise followed by a low-volume pullback."""
    cfg = config or VolumePriceWatchConfig()
    if not cfg.enable_c:
        return PathCEval(False)

    t_idx = len(days) - 1
    minimum_idx = max(cfg.c_peak_lookback_days - 1, 20)
    if t_idx < minimum_idx:
        return PathCEval(False, window_missing=True)

    today = by_day.get(days[t_idx])
    if not _valid_ohlc_bar(today):
        return PathCEval(False, window_missing=True)
    assert today is not None
    today_c = _finite_pos(today.eff_close)
    today_v = _finite_pos(today.volume)
    ma5 = _stock_ma(by_day, days, 5, end_offset=0)
    ma10 = _stock_ma(by_day, days, 10, end_offset=0)
    ma20 = _stock_ma(by_day, days, 20, end_offset=0)
    prev_ma20 = _stock_ma(by_day, days, 20, end_offset=1)
    if None in (today_c, today_v, ma5, ma10, ma20, prev_ma20):
        return PathCEval(False, window_missing=True)
    assert today_c is not None and today_v is not None
    assert ma5 is not None and ma10 is not None and ma20 is not None and prev_ma20 is not None

    eps = 1e-12
    if today_c < ma5 - eps or ma5 <= ma10 + eps or ma10 <= ma20 + eps or ma20 <= prev_ma20 + eps:
        return PathCEval(False, ma5=ma5, ma10=ma10, ma20=ma20, prev_ma20=prev_ma20)

    peak_start = max(0, t_idx - cfg.c_peak_lookback_days + 1)
    peak_candidates: list[tuple[float, int]] = []
    for idx in range(peak_start, t_idx + 1):
        bar = by_day.get(days[idx])
        close = _finite_pos(bar.eff_close) if bar is not None and not bar.is_suspended else None
        if close is None:
            return PathCEval(False, window_missing=True)
        peak_candidates.append((close, idx))
    peak_close, peak_idx = max(peak_candidates, key=lambda item: (item[0], item[1]))
    pullback_days = t_idx - peak_idx
    if not (cfg.c_min_pullback_days <= pullback_days <= cfg.c_max_pullback_days):
        return PathCEval(False, peak_date=days[peak_idx], pullback_days=pullback_days)

    base_start = peak_idx - cfg.c_base_lookback_days
    if base_start < 0:
        return PathCEval(False, peak_date=days[peak_idx], pullback_days=pullback_days, window_missing=True)
    base_candidates: list[tuple[float, int]] = []
    for idx in range(base_start, peak_idx):
        bar = by_day.get(days[idx])
        close = _finite_pos(bar.eff_close) if bar is not None and not bar.is_suspended else None
        if close is None:
            return PathCEval(False, peak_date=days[peak_idx], pullback_days=pullback_days, window_missing=True)
        base_candidates.append((close, idx))
    base_close, base_idx = min(base_candidates, key=lambda item: (item[0], -item[1]))
    surge_days = peak_idx - base_idx
    common = {
        "base_date": days[base_idx],
        "peak_date": days[peak_idx],
        "surge_days": surge_days,
        "pullback_days": pullback_days,
        "ma5": ma5,
        "ma10": ma10,
        "ma20": ma20,
        "prev_ma20": prev_ma20,
    }
    if not (cfg.c_min_surge_days <= surge_days <= cfg.c_max_surge_days):
        return PathCEval(False, **common)

    surge_return = peak_close / base_close - 1.0
    if surge_return < cfg.c_min_surge_return - eps:
        return PathCEval(False, surge_return=surge_return, **common)

    retracement = (peak_close - today_c) / (peak_close - base_close)
    if not (eps < retracement <= cfg.c_max_retracement + eps):
        return PathCEval(False, surge_return=surge_return, retracement=retracement, **common)

    base_vol_start = base_idx - cfg.c_base_vol_days + 1
    if base_vol_start < 0:
        return PathCEval(False, surge_return=surge_return, retracement=retracement, window_missing=True, **common)
    base_vols: list[float] = []
    for idx in range(base_vol_start, base_idx + 1):
        bar = by_day.get(days[idx])
        vol = _finite_pos(bar.volume) if bar is not None and not bar.is_suspended else None
        if vol is None:
            return PathCEval(False, surge_return=surge_return, retracement=retracement, window_missing=True, **common)
        base_vols.append(vol)
    base_avg_vol = sum(base_vols) / len(base_vols)

    surge_up_vols: list[float] = []
    for idx in range(base_idx + 1, peak_idx + 1):
        bar = by_day.get(days[idx])
        prev_bar = by_day.get(days[idx - 1])
        vol = _finite_pos(bar.volume) if bar is not None and not bar.is_suspended else None
        curr_c = _finite_pos(bar.eff_close) if bar is not None else None
        prev_c = _finite_pos(prev_bar.eff_close) if prev_bar is not None else None
        if vol is None or curr_c is None or prev_c is None:
            return PathCEval(False, surge_return=surge_return, retracement=retracement, window_missing=True, **common)
        if curr_c > prev_c:
            surge_up_vols.append(vol)
    if not surge_up_vols:
        return PathCEval(False, surge_return=surge_return, retracement=retracement, **common)

    surge_avg_vol = sum(surge_up_vols) / len(surge_up_vols)
    surge_ratio = surge_avg_vol / base_avg_vol
    surge_peak_ratio = max(surge_up_vols) / base_avg_vol
    volume_common = {
        "surge_return": surge_return,
        "surge_up_vol_ratio": surge_ratio,
        "surge_peak_vol_ratio": surge_peak_ratio,
        "retracement": retracement,
        **common,
    }
    if surge_ratio < cfg.c_min_surge_up_vol_ratio - eps or surge_peak_ratio < cfg.c_min_surge_peak_vol_ratio - eps:
        return PathCEval(False, **volume_common)

    pullback_vols: list[float] = []
    pullback_lows: list[float] = []
    for idx in range(peak_idx + 1, t_idx + 1):
        bar = by_day.get(days[idx])
        prev_bar = by_day.get(days[idx - 1])
        vol = _finite_pos(bar.volume) if bar is not None and not bar.is_suspended else None
        curr_c = _finite_pos(bar.eff_close) if bar is not None else None
        prev_c = _finite_pos(prev_bar.eff_close) if prev_bar is not None else None
        curr_l = _finite_pos(bar.eff_low) if bar is not None else None
        if vol is None or curr_c is None or prev_c is None or curr_l is None:
            return PathCEval(False, window_missing=True, **volume_common)
        if curr_c / prev_c - 1.0 <= cfg.c_climax_drop_pct + eps and vol >= surge_avg_vol - eps:
            return PathCEval(False, **volume_common)
        pullback_vols.append(vol)
        pullback_lows.append(curr_l)

    pullback_ratio = sum(pullback_vols) / len(pullback_vols) / surge_avg_vol
    today_ratio = today_v / surge_avg_vol
    if pullback_ratio > cfg.c_max_pullback_vol_ratio + eps or today_ratio > cfg.c_max_today_vol_ratio + eps:
        return PathCEval(
            False,
            pullback_vol_ratio=pullback_ratio,
            today_vol_ratio=today_ratio,
            **volume_common,
        )

    volume_score = 35.0 * _clamp01((0.85 - pullback_ratio) / 0.50)
    price_score = 30.0 * _clamp01(1.0 - abs(retracement - 0.25) / 0.35)
    structure_score = 25.0 * _clamp01((surge_ratio - 1.0) / 1.0)
    reason = (
        f"波段放量涨 {surge_return * 100:.1f}%({surge_ratio:.1f}倍量/{surge_days}日)，"
        f"缩量回调 {pullback_days} 日(缩量比 {pullback_ratio:.2f})，回吐 {retracement * 100:.1f}%"
    )
    return PathCEval(
        True,
        pullback_vol_ratio=pullback_ratio,
        today_vol_ratio=today_ratio,
        peak_close=peak_close,
        pullback_min_low=min(pullback_lows),
        volume_score=volume_score,
        price_score=price_score,
        structure_score=structure_score,
        reason=reason,
        **volume_common,
    )


def compute_industry_breadth_scores(
    indexed: Mapping[str, Mapping[date, StockDailyBar]],
    as_of: date,
    industry_members: Mapping[str, Sequence[str]] | None,
    industry_names: Mapping[str, str] | None = None,
    *,
    config: VolumePriceWatchConfig | None = None,
) -> dict[str, dict[str, Any]]:
    """Compute per-stock peer-excluding industry breadth score (0..10), defaulting to neutral 5.0 ('未知') if <10 peers."""
    cfg = config or VolumePriceWatchConfig()
    if not industry_members:
        return {}

    names = industry_names or {}
    # Precompute per-stock up/valid status on as_of
    stock_pct: dict[str, float] = {}
    for code, by_day in indexed.items():
        bar = by_day.get(as_of)
        if bar is None or bar.is_suspended:
            continue
        pct = _finite(bar.pct_change)
        if pct is None:
            c = _finite_pos(bar.eff_close)
            p = _finite_pos(bar.pre_close)
            if c is not None and p is not None:
                pct = c / p - 1.0
        if pct is not None:
            stock_pct[code] = pct

    sector_stats: dict[str, tuple[int, int, set[str]]] = {}
    stock_to_sectors: dict[str, list[str]] = {}
    for sid, members in industry_members.items():
        sid_str = str(sid)
        member_set = {str(m).strip() for m in members if str(m).strip()}
        valid_members = {m for m in member_set if m in stock_pct}
        up_count = sum(1 for m in valid_members if stock_pct[m] > 0)
        sector_stats[sid_str] = (len(valid_members), up_count, valid_members)
        for m in member_set:
            stock_to_sectors.setdefault(m, []).append(sid_str)

    out: dict[str, dict[str, Any]] = {}
    for code, sids in stock_to_sectors.items():
        # Deterministic choice if stock appears in >1 industry: largest valid peer group, then sid asc
        chosen = sorted(sids, key=lambda s: (-sector_stats[s][0], s))[0]
        total_valid, total_up, valid_set = sector_stats[chosen]
        self_in_valid = code in valid_set
        peer_valid = total_valid - (1 if self_in_valid else 0)
        peer_up = total_up - (1 if (self_in_valid and stock_pct.get(code, 0.0) > 0) else 0)
        raw_name = str(names.get(chosen) or chosen)
        if peer_valid >= cfg.min_industry_peers:
            ratio = peer_up / peer_valid
            out[code] = {
                "industry_id": chosen,
                "industry_name": raw_name,
                "industry_raw_name": raw_name,
                "industry_breadth_known": True,
                "peer_valid_count": peer_valid,
                "peer_up_ratio": ratio,
                "industry_score": cfg.max_industry_score * _clamp01(ratio),
            }
        else:
            out[code] = {
                "industry_id": chosen,
                "industry_name": "未知",
                "industry_raw_name": raw_name,
                "industry_breadth_known": False,
                "peer_valid_count": peer_valid,
                "peer_up_ratio": None,
                "industry_score": cfg.neutral_industry_score,
            }
    return out


def build_volume_price_watch(
    stock_bars_by_code: Mapping[str, Sequence[StockDailyBar]],
    trading_days: Sequence[date],
    *,
    as_of: date,
    industry_members: Mapping[str, Sequence[str]] | None = None,
    industry_names: Mapping[str, str] | None = None,
    report_status: str = "close",
    known_at: datetime | None = None,
    config: VolumePriceWatchConfig | None = None,
    is_intraday_estimate: bool = False,
    quote_time: datetime | None = None,
    elapsed_minutes: float | None = None,
    projection_factor: float | None = None,
    volume_unit_override: VolumeUnitCheck | None = None,
    return_all_hits: bool = False,
    include_experiment: bool = False,
    active_version: str = VP_WATCH_BASELINE_VERSION,
    experiment_mode: str = "filter_b_rr_1x",
    experiment_min_rr: float = 1.0,
    experiment_version: str = VP_WATCH_EXPERIMENTAL_VERSION,
    _pre_indexed: Mapping[str, Mapping[date, StockDailyBar]] | None = None,
    _pre_valid_bar_counts: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """Run full M4 volume-price watchlist screening, scoring, merging, and Top 20 ranking."""
    cfg = config or VolumePriceWatchConfig()
    calendar = list(trading_days)
    if calendar != sorted(set(calendar)) or as_of not in calendar:
        raise ValueError("trading_days must be sorted, unique, and contain as_of")
    days = calendar[: calendar.index(as_of) + 1]

    if _pre_indexed is not None:
        indexed = _pre_indexed
    else:
        allowed_days = set(days)
        indexed_mut: dict[str, dict[date, StockDailyBar]] = {}
        for code, series in stock_bars_by_code.items():
            by_day: dict[date, StockDailyBar] = {}
            for bar in series:
                if bar.trade_date not in allowed_days:
                    continue
                by_day[bar.trade_date] = enrich_stock_bar(bar)
            indexed_mut[str(code)] = by_day
        indexed = indexed_mut

    unit_check = volume_unit_override or _detect_bars_volume_unit(indexed, as_of)
    if unit_check.unit == "unknown" or unit_check.multiplier_to_shares is None:
        return make_unavailable_watch_payload(
            trade_date=as_of,
            report_status=report_status,
            reason="无法通过成交额与成交量核验股/手单位，量价形态观察榜暂不可用。",
            known_at=known_at,
            volume_unit_check=unit_check.to_dict(),
        )

    eligible_codes, filter_diag = filter_watch_candidates(
        indexed,
        days,
        as_of=as_of,
        volume_multiplier=unit_check.multiplier_to_shares,
        config=cfg,
        valid_bar_counts=_pre_valid_bar_counts,
    )
    industry_map = compute_industry_breadth_scores(
        indexed,
        as_of,
        industry_members,
        industry_names,
        config=cfg,
    )

    hit_a_count = 0
    hit_b_count = 0
    hit_c_count = 0
    both_hit_count = 0
    multi_hit_count = 0
    pattern_counts = {key: 0 for key in PATTERN_LABELS}
    all_hits: list[dict[str, Any]] = []

    for code in eligible_codes:
        by_day = indexed[code]
        today = by_day[as_of]
        ev_a = evaluate_path_a(by_day, days, config=cfg)
        ev_b = evaluate_path_b(by_day, days, config=cfg)
        ev_c = evaluate_path_c(by_day, days, config=cfg)

        if not ev_a.passed and not ev_b.passed and not ev_c.passed:
            if ev_a.window_missing and ev_b.window_missing and (not cfg.enable_c or ev_c.window_missing):
                filter_diag["excluded_counts"]["missing_required_window"] += 1
            continue

        if ev_a.passed:
            hit_a_count += 1
        if ev_b.passed:
            hit_b_count += 1
        if ev_c.passed:
            hit_c_count += 1
        if ev_a.passed and ev_b.passed:
            both_hit_count += 1

        ind_info = industry_map.get(code)
        if ind_info is None:
            ind_score = cfg.neutral_industry_score
            ind_name = "未知"
            ind_raw_name = None
            ind_known = False
            ind_peers = 0
            ind_up_ratio = None
        else:
            ind_score = float(ind_info["industry_score"])
            ind_name = str(ind_info["industry_name"])
            ind_raw_name = ind_info.get("industry_raw_name")
            ind_known = bool(ind_info["industry_breadth_known"])
            ind_peers = int(ind_info["peer_valid_count"])
            ind_up_ratio = ind_info["peer_up_ratio"]

        score_a = (ev_a.volume_score + ev_a.price_score + ev_a.structure_score + ind_score) if ev_a.passed else None
        score_b = (ev_b.volume_score + ev_b.price_score + ev_b.structure_score + ind_score) if ev_b.passed else None
        score_c = (ev_c.volume_score + ev_c.price_score + ev_c.structure_score + ind_score) if ev_c.passed else None

        hit_patterns: list[str] = []
        if ev_a.passed:
            hit_patterns.append(PATTERN_A_CODE)
        if ev_b.passed:
            hit_patterns.append(PATTERN_B_CODE)
        if ev_c.passed:
            hit_patterns.append(PATTERN_C_CODE)

        scores = {PATTERN_A_CODE: score_a, PATTERN_B_CODE: score_b, PATTERN_C_CODE: score_c}
        primary_pattern = max(hit_patterns, key=lambda code: (scores[code], -hit_patterns.index(code)))
        final_score = float(scores[primary_pattern])
        pattern_key = "+".join(hit_patterns)
        evals = {PATTERN_A_CODE: ev_a, PATTERN_B_CODE: ev_b, PATTERN_C_CODE: ev_c}
        pattern_counts[pattern_key] += 1
        if len(hit_patterns) > 1:
            multi_hit_count += 1
        reason = "；".join(evals[code].reason for code in hit_patterns)

        prev_bar = by_day.get(days[-2]) if len(days) >= 2 else None
        today_c = _finite_pos(today.eff_close)
        prev_c = _finite_pos(prev_bar.eff_close) if prev_bar is not None else None
        pct_today = (
            (today_c / prev_c - 1.0)
            if (today_c is not None and prev_c is not None)
            else _finite(today.pct_change)
        )

        # Space-to-Risk geometry strictly from data <= T (never uses T+1+)
        atr14 = compute_atr14(by_day, days, period=14)
        if primary_pattern == PATTERN_A_CODE:
            res_px = ev_a.bg_high
            inv_px = ev_a.today_low
        elif primary_pattern == PATTERN_B_CODE:
            res_px = ev_b.peak_close
            inv_px = ev_b.pullback_min_low
        else:
            res_px = ev_c.peak_close
            inv_px = ev_c.pullback_min_low
        sr = compute_space_risk_metrics(
            ref_close=today_c,
            resistance=res_px,
            invalidation=inv_px,
            atr14=atr14,
        )

        # Legacy A+B displays the five-day A volume ratio even when B scores higher.
        if primary_pattern == PATTERN_A_CODE or pattern_key == "A+B":
            vol_ratio = ev_a.vol_ratio_5d
        elif primary_pattern == PATTERN_B_CODE:
            vol_ratio = ev_b.surge_up_vol_ratio
        else:
            vol_ratio = ev_c.surge_up_vol_ratio
        primary_pullback = ev_c if ev_c.passed and (primary_pattern == PATTERN_C_CODE or not ev_b.passed) else ev_b
        day_parts: list[str] = []
        if ev_a.passed:
            day_parts.append(f"{BG_LABELS.get(ev_a.background or '', '背景')}{ev_a.bg_days}日")
        if ev_b.passed:
            day_parts.append(f"回调{ev_b.pullback_days}日")
        if ev_c.passed:
            day_parts.append(f"波段{ev_c.surge_days}日/回调{ev_c.pullback_days}日")
        bg_or_pb_days = " / ".join(day_parts)

        primary_eval = evals[primary_pattern]
        primary_breakdown = {
            "volume": round(primary_eval.volume_score, 2),
            "price": round(primary_eval.price_score, 2),
            "structure": round(primary_eval.structure_score, 2),
            "industry": round(ind_score, 2),
        }

        path_c = (
            {
                "base_date": ev_c.base_date.isoformat() if ev_c.base_date else None,
                "peak_date": ev_c.peak_date.isoformat() if ev_c.peak_date else None,
                "surge_days": ev_c.surge_days,
                "surge_return": round(ev_c.surge_return, 4) if ev_c.surge_return is not None else None,
                "surge_up_vol_ratio": round(ev_c.surge_up_vol_ratio, 3) if ev_c.surge_up_vol_ratio is not None else None,
                "surge_peak_vol_ratio": round(ev_c.surge_peak_vol_ratio, 3) if ev_c.surge_peak_vol_ratio is not None else None,
                "pullback_days": ev_c.pullback_days,
                "pullback_vol_ratio": round(ev_c.pullback_vol_ratio, 3) if ev_c.pullback_vol_ratio is not None else None,
                "today_vol_ratio": round(ev_c.today_vol_ratio, 3) if ev_c.today_vol_ratio is not None else None,
                "retracement": round(ev_c.retracement, 4) if ev_c.retracement is not None else None,
                "ma5": round(ev_c.ma5, 4) if ev_c.ma5 is not None else None,
                "ma10": round(ev_c.ma10, 4) if ev_c.ma10 is not None else None,
                "ma20": round(ev_c.ma20, 4) if ev_c.ma20 is not None else None,
            }
            if ev_c.passed
            else None
        )

        all_hits.append(
            {
                "stock_code": code,
                "stock_name": today.stock_name or code,
                "trade_date": as_of.isoformat(),
                "pattern_key": pattern_key,
                "pattern_label": PATTERN_LABELS[pattern_key],
                "primary_pattern": primary_pattern,
                "hit_patterns": hit_patterns,
                "hit_count": len(hit_patterns),
                "is_multi_hit": len(hit_patterns) > 1,
                "is_dual_hit": len(hit_patterns) > 1,
                "score": round(final_score, 2),
                "score_raw": round(final_score, 6),
                "score_a": round(score_a, 2) if score_a is not None else None,
                "score_b": round(score_b, 2) if score_b is not None else None,
                "score_c": round(score_c, 2) if score_c is not None else None,
                "path_c": path_c,
                "score_breakdown": primary_breakdown,
                "close": round(float(today.close), 4) if today.close is not None else None,
                "ref_close": sr["ref_close"],
                "resistance": sr["resistance"],
                "invalidation": sr["invalidation"],
                "atr14": sr["atr14"],
                "space_risk_ratio": sr["space_risk_ratio"],
                "space_risk_status": sr["space_risk_status"],
                "pct_change": round(pct_today, 4) if pct_today is not None else None,
                "vol_ratio": round(vol_ratio, 2) if vol_ratio is not None else None,
                "vol_ratio_5d": round(ev_a.vol_ratio_5d, 2) if ev_a.vol_ratio_5d is not None else None,
                "surge_up_vol_ratio": round(primary_pullback.surge_up_vol_ratio, 2) if primary_pullback.surge_up_vol_ratio is not None else None,
                "background_type": ev_a.background if ev_a.passed else None,
                "bg_days": ev_a.bg_days if ev_a.passed else None,
                "bg_amplitude": round(ev_a.bg_amplitude, 4) if (ev_a.passed and ev_a.bg_amplitude is not None) else None,
                "bg_return": round(ev_a.bg_return, 4) if (ev_a.passed and ev_a.bg_return is not None) else None,
                "close_pos": round(ev_a.close_pos, 3) if (ev_a.passed and ev_a.close_pos is not None) else None,
                "pullback_days": primary_pullback.pullback_days if primary_pullback.passed else None,
                "pullback_vol_ratio": round(primary_pullback.pullback_vol_ratio, 3) if (primary_pullback.passed and primary_pullback.pullback_vol_ratio is not None) else None,
                "today_vol_ratio_u": round(primary_pullback.today_vol_ratio, 3) if (primary_pullback.passed and primary_pullback.today_vol_ratio is not None) else None,
                "retracement": round(primary_pullback.retracement, 4) if (primary_pullback.passed and primary_pullback.retracement is not None) else None,
                "surge_return": round(primary_pullback.surge_return, 4) if (primary_pullback.passed and primary_pullback.surge_return is not None) else None,
                "days_label": bg_or_pb_days,
                "industry_name": ind_name,
                "industry_raw_name": ind_raw_name,
                "industry_breadth_known": ind_known,
                "industry_peer_count": ind_peers,
                "industry_up_ratio": round(ind_up_ratio, 4) if ind_up_ratio is not None else None,
                "reason": reason,
            }
        )

    # Sort all hits by score desc, code asc (consistent rounding for tie-breaking)
    all_hits.sort(key=lambda item: (-item["score"], item["stock_code"]))
    passed_threshold = [item for item in all_hits if item["score_raw"] >= cfg.min_display_score - 1e-12]
    baseline_displayed = [
        dict(item, rank=idx)
        for idx, item in enumerate(passed_threshold[: cfg.top_n], 1)
    ]
    for item in baseline_displayed:
        item.pop("score_raw", None)

    experiment_payload: dict[str, Any] | None = None
    effective_active_version = VP_WATCH_BASELINE_VERSION
    displayed = baseline_displayed
    if include_experiment:
        experiment_payload = build_experimental_watch_selection(
            all_hits,
            baseline_displayed,
            mode=experiment_mode,
            min_display_score=cfg.min_display_score,
            top_n=cfg.top_n,
            min_space_risk_ratio=experiment_min_rr,
            version=experiment_version,
        )
        if active_version == experiment_version:
            effective_active_version = experiment_version
            displayed = list(experiment_payload["items"])

    status = "ready" if displayed else "empty"
    effective_time = quote_time or known_at
    payload: dict[str, Any] = {
        "schema_version": 1,
        "config_version": VP_WATCH_CONFIG_VERSION,
        "c_enabled": bool(cfg.enable_c),
        "active_version": effective_active_version,
        "baseline_version": VP_WATCH_BASELINE_VERSION,
        "status": status,
        "mode": "intraday" if is_intraday_estimate else report_status,
        "trade_date": as_of.isoformat(),
        "display_date": as_of.isoformat(),
        "is_intraday_estimate": bool(is_intraday_estimate),
        "quote_time": effective_time.astimezone(SHANGHAI).isoformat() if effective_time else None,
        "elapsed_minutes": round(elapsed_minutes, 2) if elapsed_minutes is not None else None,
        "projection_factor": round(projection_factor, 4) if projection_factor is not None else None,
        "min_display_score": cfg.min_display_score,
        "top_n": cfg.top_n,
        "volume_unit_check": unit_check.to_dict(),
        "summary": {
            "total_stocks": filter_diag["total_stocks"],
            "eligible_stocks": filter_diag["eligible_count"],
            "hit_a_count": hit_a_count,
            "hit_b_count": hit_b_count,
            "hit_c_count": hit_c_count,
            "both_hit_count": both_hit_count,
            "multi_hit_count": multi_hit_count,
            "pattern_counts": pattern_counts,
            "dedup_hit_count": len(all_hits),
            "passed_threshold_count": len(passed_threshold),
            "displayed_count": len(displayed),
        },
        "excluded_counts": filter_diag["excluded_counts"],
        "items": displayed,
        "note": (
            "首轮回放假设参数，优先分仅用于排序，未经收益验证。"
            + ("盘中成交量按已交易分钟线性折算为全天预估，未写回日线。" if is_intraday_estimate else "")
        ),
    }
    if experiment_payload is not None:
        payload["experiment"] = experiment_payload
        if effective_active_version != VP_WATCH_BASELINE_VERSION:
            payload["baseline_items"] = baseline_displayed
    if return_all_hits:
        payload["_all_hits"] = [
            {k: v for k, v in h.items() if k != "score_raw"} for h in all_hits
        ]
    return payload


def make_unavailable_watch_payload(
    *,
    trade_date: date | None,
    report_status: str,
    reason: str,
    known_at: datetime | None = None,
    volume_unit_check: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "status": "unavailable",
        "mode": report_status,
        "trade_date": trade_date.isoformat() if trade_date else None,
        "display_date": trade_date.isoformat() if trade_date else None,
        "is_intraday_estimate": False,
        "quote_time": known_at.astimezone(SHANGHAI).isoformat() if known_at else None,
        "elapsed_minutes": None,
        "projection_factor": None,
        "min_display_score": 70.0,
        "top_n": 20,
        "volume_unit_check": dict(volume_unit_check) if volume_unit_check else None,
        "summary": {
            "total_stocks": 0,
            "eligible_stocks": 0,
            "hit_a_count": 0,
            "hit_b_count": 0,
            "both_hit_count": 0,
            "dedup_hit_count": 0,
            "passed_threshold_count": 0,
            "displayed_count": 0,
        },
        "excluded_counts": {},
        "items": [],
        "unavailable_reason": reason,
        "note": "首轮回放假设参数，优先分仅用于排序，未经收益验证。",
    }


def _parse_quote_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text or text.lower() in ("none", "nan"):
        return None
    digits = "".join(ch for ch in text if ch.isdigit())
    if len(digits) >= 8:
        try:
            return date(int(digits[:4]), int(digits[4:6]), int(digits[6:8]))
        except ValueError:
            return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def merge_intraday_bars_for_watch(
    historical_bars_by_code: Mapping[str, Sequence[StockDailyBar]],
    stock_quotes: Sequence[Mapping[str, Any]],
    *,
    intraday_date: date,
    elapsed_minutes: float,
) -> tuple[dict[str, list[StockDailyBar]] | None, VolumeUnitCheck, str | None]:
    """Verify unit alignment (shares vs lots), project intraday volume & amount in memory, and merge onto T-1 history."""
    if not stock_quotes:
        return None, VolumeUnitCheck("unknown", None, 0, 0, 0), "盘中快照为空，无法生成量价形态观察榜。"

    # Check snapshot date validity if update_date is present on quotes
    parsed_dates: list[date] = []
    quote_samples: list[tuple[float | None, float | None, float | None, float | None]] = []
    for row in stock_quotes:
        ud = _parse_quote_date(row.get("update_date") or row.get("server_update_date"))
        if ud is not None:
            parsed_dates.append(ud)
        vol_v = _finite(row.get("vol") if "vol" in row else row.get("volume"))
        quote_samples.append((row.get("low"), row.get("high"), vol_v, row.get("amount")))

    if parsed_dates:
        # Dominant update_date must match intraday_date
        counts: dict[date, int] = {}
        for d in parsed_dates:
            counts[d] = counts.get(d, 0) + 1
        dominant_date = max(counts.items(), key=lambda kv: (kv[1], kv[0]))[0]
        if dominant_date != intraday_date:
            return (
                None,
                VolumeUnitCheck("unknown", None, 0, 0, 0),
                f"盘中快照日期({dominant_date.isoformat()})与报告交易日({intraday_date.isoformat()})不一致，快照已失效。",
            )

    live_unit = detect_volume_unit(quote_samples)
    if live_unit.unit == "unknown" or live_unit.multiplier_to_shares is None:
        return (
            None,
            live_unit,
            "无法通过盘中成交额与成交量核验股/手单位，量价形态观察榜暂不可用。",
        )

    # Verify historical volume unit and normalize everything to shares
    hist_samples: list[tuple[float | None, float | None, float | None, float | None]] = []
    for bars in historical_bars_by_code.values():
        for b in reversed(bars):
            if b.trade_date < intraday_date and not b.is_suspended:
                hist_samples.append((b.low, b.high, b.volume, b.amount))
                break
    hist_unit = detect_volume_unit(hist_samples)
    if hist_unit.unit == "unknown" or hist_unit.multiplier_to_shares is None:
        return (
            None,
            hist_unit,
            "无法确认历史日线成交量单位（股/手），量价形态观察榜暂不可用。",
        )

    hist_mult = hist_unit.multiplier_to_shares
    live_mult = live_unit.multiplier_to_shares
    eff_min = min(max(elapsed_minutes, 1.0), FULL_TRADING_MINUTES)
    factor = FULL_TRADING_MINUTES / eff_min

    merged: dict[str, list[StockDailyBar]] = {}
    last_known_meta: dict[str, tuple[str | None, int | None, date | None, float | None]] = {}
    for code, bars in historical_bars_by_code.items():
        prior: list[StockDailyBar] = []
        for b in sorted((x for x in bars if x.trade_date < intraday_date), key=lambda x: x.trade_date):
            norm_vol = (b.volume * hist_mult) if (b.volume is not None and math.isfinite(b.volume)) else b.volume
            prior.append(replace(b, volume=norm_vol))
        if prior:
            code_s = str(code)
            merged[code_s] = prior
            tail = prior[-1]
            last_known_meta[code_s] = (tail.stock_name, tail.market, tail.list_date, tail.close)

    seen_codes: set[str] = set()
    for row in stock_quotes:
        raw_code = row.get("code") or row.get("stock_code")
        if raw_code is None:
            continue
        code = str(raw_code).strip()
        if not code or code.lower() == "nan" or code in seen_codes:
            continue
        seen_codes.add(code)

        hist_name, hist_market, hist_list_date, hist_close = last_known_meta.get(
            code, (None, None, None, None)
        )
        raw_name = row.get("name") or row.get("stock_name")
        name = (
            str(raw_name).strip()
            if raw_name is not None and str(raw_name).strip() not in ("", "None", "nan")
            else hist_name
        )
        market = row.get("market") if row.get("market") is not None else hist_market
        if market is not None:
            try:
                market = int(market)
            except (TypeError, ValueError):
                market = hist_market

        close_v = _finite_pos(row.get("close")) or _finite_pos(row.get("price"))
        quote_pre = _finite_pos(row.get("pre_close"))
        hist_close_pos = _finite_pos(hist_close)
        pre_close_v = quote_pre or hist_close_pos
        open_v = _finite_pos(row.get("open"))
        high_v = _finite_pos(row.get("high"))
        low_v = _finite_pos(row.get("low"))
        vol_raw = _finite(row.get("vol") if "vol" in row else row.get("volume"))
        amt_raw = _finite(row.get("amount"))

        # Rescale historical QFQ OHLC in memory when today is an ex-rights day
        if (
            code in merged
            and quote_pre is not None
            and hist_close_pos is not None
            and abs(quote_pre - hist_close_pos) >= 0.01
        ):
            scale = quote_pre / hist_close_pos
            if math.isfinite(scale) and scale > 0:
                scaled_prior: list[StockDailyBar] = []
                for pb in merged[code]:
                    eo = _finite_pos(pb.eff_open)
                    eh = _finite_pos(pb.eff_high)
                    el = _finite_pos(pb.eff_low)
                    ec = _finite_pos(pb.eff_close)
                    paf = _finite_pos(pb.adj_factor) or 1.0
                    scaled_prior.append(
                        replace(
                            pb,
                            qfq_open=eo * scale if eo is not None else pb.qfq_open,
                            qfq_high=eh * scale if eh is not None else pb.qfq_high,
                            qfq_low=el * scale if el is not None else pb.qfq_low,
                            qfq_close=ec * scale if ec is not None else pb.qfq_close,
                            adj_factor=paf * scale,
                        )
                    )
                merged[code] = scaled_prior

        suspended = (
            close_v is None
            or vol_raw is None
            or vol_raw <= 0
            or amt_raw is None
            or amt_raw <= 0
        )
        proj_vol = (vol_raw * live_mult * factor) if (not suspended and vol_raw is not None) else vol_raw
        proj_amt = (amt_raw * factor) if (not suspended and amt_raw is not None) else amt_raw

        # Note: pct_change from live quote may be in percentage points or decimal; always recompute cleanly from close/pre_close
        pct_dec = (
            (close_v / pre_close_v - 1.0)
            if (not suspended and close_v is not None and pre_close_v is not None)
            else None
        )
        live_bar = enrich_stock_bar(
            StockDailyBar(
                stock_code=code,
                trade_date=intraday_date,
                open=open_v,
                high=high_v,
                low=low_v,
                close=None if suspended else close_v,
                pre_close=pre_close_v,
                volume=proj_vol,
                amount=proj_amt,
                pct_change=pct_dec,
                stock_name=name,
                market=market,
                is_suspended=suspended,
                list_date=hist_list_date,
                qfq_open=open_v,
                qfq_high=high_v,
                qfq_low=low_v,
                qfq_close=None if suspended else close_v,
                adj_factor=1.0,
            )
        )
        merged.setdefault(code, []).append(live_bar)

    normalized_unit = VolumeUnitCheck(
        unit="shares",
        multiplier_to_shares=1.0,
        checked_rows=live_unit.checked_rows,
        share_matches=live_unit.share_matches if live_unit.unit == "shares" else live_unit.lot_matches,
        lot_matches=0,
    )
    return merged, normalized_unit, None


def resolve_volume_price_watch(
    historical_bars_by_code: Mapping[str, Sequence[StockDailyBar]],
    trading_days: Sequence[date],
    *,
    as_of: date,
    report_status: str = "close",
    known_at: datetime | None = None,
    industry_members: Mapping[str, Sequence[str]] | None = None,
    industry_names: Mapping[str, str] | None = None,
    intraday_quotes: Sequence[Mapping[str, Any]] | None = None,
    quote_time: datetime | None = None,
    close_baseline_watch: Mapping[str, Any] | None = None,
    config: VolumePriceWatchConfig | None = None,
    include_experiment: bool = False,
    active_version: str = VP_WATCH_BASELINE_VERSION,
    experiment_mode: str = "filter_b_rr_1x",
    experiment_min_rr: float = 1.0,
    experiment_version: str = VP_WATCH_EXPERIMENTAL_VERSION,
) -> dict[str, Any]:
    """Unified entry point for close and intraday volume-price watchlist computation."""
    cfg = config or VolumePriceWatchConfig()
    calendar = sorted(set(trading_days))
    if as_of not in calendar:
        return make_unavailable_watch_payload(
            trade_date=as_of,
            report_status=report_status,
            reason=f"交易日历缺少 {as_of.isoformat()}，量价形态观察榜暂不可用。",
            known_at=known_at,
        )

    if report_status == "close":
        if not historical_bars_by_code:
            return make_unavailable_watch_payload(
                trade_date=as_of,
                report_status="close",
                reason="本批次缺少全市场个股日线数据，量价形态观察榜暂不可用。",
                known_at=known_at,
            )
        return build_volume_price_watch(
            historical_bars_by_code,
            calendar,
            as_of=as_of,
            industry_members=industry_members,
            industry_names=industry_names,
            report_status="close",
            known_at=known_at,
            config=cfg,
            is_intraday_estimate=False,
            include_experiment=include_experiment,
            active_version=active_version,
            experiment_mode=experiment_mode,
            experiment_min_rr=experiment_min_rr,
            experiment_version=experiment_version,
        )

    # Intraday branch
    effective_quote_time = quote_time or known_at
    proj = compute_intraday_projection(effective_quote_time)
    prior_days = [d for d in calendar if d < as_of]
    prior_close_day = prior_days[-1] if prior_days else None

    if proj.elapsed_minutes < cfg.intraday_min_minutes:
        # Before 30 trading minutes elapsed: show dated prior-close board (never linearly extrapolate early minutes)
        fallback_payload: dict[str, Any] | None = None
        if (
            isinstance(close_baseline_watch, Mapping)
            and close_baseline_watch.get("status") in ("ready", "empty")
            and close_baseline_watch.get("trade_date")
        ):
            fallback_payload = dict(close_baseline_watch)
        elif prior_close_day is not None and historical_bars_by_code:
            fallback_payload = build_volume_price_watch(
                historical_bars_by_code,
                [d for d in calendar if d <= prior_close_day],
                as_of=prior_close_day,
                industry_members=industry_members,
                industry_names=industry_names,
                report_status="close",
                known_at=known_at,
                config=cfg,
                is_intraday_estimate=False,
                include_experiment=include_experiment,
                active_version=active_version,
                experiment_mode=experiment_mode,
                experiment_min_rr=experiment_min_rr,
                experiment_version=experiment_version,
            )
        if fallback_payload is None or fallback_payload.get("status") == "unavailable":
            return make_unavailable_watch_payload(
                trade_date=as_of,
                report_status="intraday",
                reason=(
                    f"开盘已交易 {proj.elapsed_minutes:.0f} 分钟（不足 30 分钟），"
                    "且缺少可用的昨收量价形态观察榜。"
                ),
                known_at=effective_quote_time,
            )
        base_date = str(fallback_payload.get("display_date") or fallback_payload.get("trade_date") or "")
        fallback_payload["status"] = "close_fallback_early_intraday"
        fallback_payload["mode"] = "intraday"
        fallback_payload["trade_date"] = as_of.isoformat()
        fallback_payload["display_date"] = base_date
        fallback_payload["is_intraday_estimate"] = False
        fallback_payload["quote_time"] = effective_quote_time.astimezone(SHANGHAI).isoformat() if effective_quote_time else None
        fallback_payload["elapsed_minutes"] = round(proj.elapsed_minutes, 2)
        fallback_payload["projection_factor"] = None
        fallback_payload["fallback_reason"] = (
            f"盘中已交易 {proj.elapsed_minutes:.0f} 分钟（未满 30 分钟），仅展示 {base_date} 昨收确认观察榜。"
        )
        return fallback_payload

    if not historical_bars_by_code or not intraday_quotes:
        return make_unavailable_watch_payload(
            trade_date=as_of,
            report_status="intraday",
            reason="盘中缺少历史日线或实时全A快照，量价形态观察榜暂不可用。",
            known_at=effective_quote_time,
        )

    merged_bars, norm_unit, err = merge_intraday_bars_for_watch(
        historical_bars_by_code,
        intraday_quotes,
        intraday_date=as_of,
        elapsed_minutes=proj.elapsed_minutes,
    )
    if merged_bars is None or err is not None:
        return make_unavailable_watch_payload(
            trade_date=as_of,
            report_status="intraday",
            reason=err or "盘中快照校验失败，量价形态观察榜暂不可用。",
            known_at=effective_quote_time,
            volume_unit_check=norm_unit.to_dict(),
        )

    factor = FULL_TRADING_MINUTES / min(proj.elapsed_minutes, FULL_TRADING_MINUTES)
    return build_volume_price_watch(
        merged_bars,
        calendar,
        as_of=as_of,
        industry_members=industry_members,
        industry_names=industry_names,
        report_status="intraday",
        known_at=known_at,
        config=cfg,
        is_intraday_estimate=True,
        quote_time=effective_quote_time,
        elapsed_minutes=proj.elapsed_minutes,
        projection_factor=factor,
        volume_unit_override=norm_unit,
        include_experiment=include_experiment,
        active_version=active_version,
        experiment_mode=experiment_mode,
        experiment_min_rr=experiment_min_rr,
        experiment_version=experiment_version,
    )


def _summarize_forward_outcomes(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    if not records:
        return {
            "sample_count": 0,
            "ret_3d_mean": None,
            "ret_3d_median": None,
            "ret_3d_win_rate": None,
            "ret_5d_mean": None,
            "ret_5d_median": None,
            "ret_5d_win_rate": None,
            "mae_5d_mean": None,
            "mae_5d_median": None,
        }
    r3 = [float(r["ret_3d"]) for r in records if r.get("ret_3d") is not None]
    r5 = [float(r["ret_5d"]) for r in records if r.get("ret_5d") is not None]
    mae = [float(r["mae_5d"]) for r in records if r.get("mae_5d") is not None]
    return {
        "sample_count": len(records),
        "ret_3d_mean": round(sum(r3) / len(r3), 4) if r3 else None,
        "ret_3d_median": round(median(r3), 4) if r3 else None,
        "ret_3d_win_rate": round(sum(1 for v in r3 if v > 0) / len(r3), 4) if r3 else None,
        "ret_5d_mean": round(sum(r5) / len(r5), 4) if r5 else None,
        "ret_5d_median": round(median(r5), 4) if r5 else None,
        "ret_5d_win_rate": round(sum(1 for v in r5 if v > 0) / len(r5), 4) if r5 else None,
        "mae_5d_mean": round(sum(mae) / len(mae), 4) if mae else None,
        "mae_5d_median": round(median(mae), 4) if mae else None,
    }


def _load_duckdb_replay_context(
    db_path: Any,
    *,
    source: str,
    cfg: VolumePriceWatchConfig,
) -> dict[str, Any]:
    """Read-only single-pass load of stock_daily and exact PIT industry snapshots from DuckDB."""
    from pathlib import Path
    import duckdb

    con = duckdb.connect(str(Path(db_path)), read_only=True)
    try:
        day_rows = con.execute(
            "SELECT DISTINCT trade_date FROM stock_daily WHERE source = ? ORDER BY trade_date",
            [source],
        ).fetchall()
        all_days: list[date] = [
            r[0] if isinstance(r[0], date) else date.fromisoformat(str(r[0])[:10])
            for r in day_rows
        ]
        if len(all_days) <= cfg.min_listing_bars:
            return {"status": "insufficient_history", "total_days": len(all_days), "all_days": all_days}

        df = con.execute(
            """
            SELECT stock_code, trade_date, stock_name, market, open, high, low, close,
                   pre_close, pct_change, volume, amount, is_st, is_suspended,
                   is_limit_up, is_limit_down, list_date,
                   qfq_open, qfq_high, qfq_low, qfq_close, adj_factor
            FROM stock_daily
            WHERE source = ?
            ORDER BY stock_code, trade_date
            """,
            [source],
        ).fetchall()

        pit_rows = con.execute(
            """
            SELECT trade_date, sector_id, stock_code
            FROM sector_members
            WHERE source = ? AND sector_type = 'industry' AND pit_status = 'pit_exact'
            """,
            [source],
        ).fetchall()
        try:
            name_rows = con.execute(
                "SELECT sector_id, sector_name FROM sector_info WHERE source = ? AND sector_type = 'industry'",
                [source],
            ).fetchall()
        except Exception:
            name_rows = []
        if not name_rows:
            try:
                name_rows = con.execute(
                    "SELECT DISTINCT sector_id, sector_name FROM sector_daily WHERE source = ? AND sector_type = 'industry'",
                    [source],
                ).fetchall()
            except Exception:
                name_rows = []
    finally:
        con.close()

    industry_names = {str(r[0]): str(r[1]) for r in name_rows if r and r[0]}
    pit_industry_by_day: dict[date, dict[str, list[str]]] = {}
    for td, sid, sc in pit_rows:
        d = td if isinstance(td, date) else date.fromisoformat(str(td)[:10])
        pit_industry_by_day.setdefault(d, {}).setdefault(str(sid), []).append(str(sc))

    indexed_all: dict[str, dict[date, StockDailyBar]] = {}
    bar_lookup: dict[tuple[str, date], StockDailyBar] = {}
    codes_by_day: dict[date, list[str]] = {}
    valid_close_codes_by_day: dict[date, list[str]] = {}
    for row in df:
        td = row[1] if isinstance(row[1], date) else date.fromisoformat(str(row[1])[:10])
        ld = row[16]
        if ld is not None and not isinstance(ld, date):
            ld = date.fromisoformat(str(ld)[:10])
        pct_val = _finite(row[9])
        st_val = bool(row[12]) if row[12] is not None else None
        susp_val = bool(row[13]) if row[13] is not None else None
        lim_up_val = bool(row[14]) if row[14] is not None else None
        lim_dn_val = bool(row[15]) if row[15] is not None else None
        raw_bar = StockDailyBar(
            stock_code=str(row[0]),
            trade_date=td,
            stock_name=row[2],
            market=int(row[3]) if row[3] is not None else None,
            open=_finite(row[4]),
            high=_finite(row[5]),
            low=_finite(row[6]),
            close=_finite(row[7]),
            pre_close=_finite(row[8]),
            pct_change=pct_val,
            volume=_finite(row[10]),
            amount=_finite(row[11]),
            is_st=st_val,
            is_suspended=susp_val,
            is_limit_up=lim_up_val,
            is_limit_down=lim_dn_val,
            list_date=ld,
            qfq_open=_finite(row[17]),
            qfq_high=_finite(row[18]),
            qfq_low=_finite(row[19]),
            qfq_close=_finite(row[20]),
            adj_factor=_finite(row[21]),
        )
        bar = (
            raw_bar
            if (
                pct_val is not None
                and st_val is not None
                and susp_val is not None
                and lim_up_val is not None
                and lim_dn_val is not None
            )
            else enrich_stock_bar(raw_bar)
        )
        indexed_all.setdefault(bar.stock_code, {})[td] = bar
        bar_lookup[(bar.stock_code, td)] = bar
        codes_by_day.setdefault(td, []).append(bar.stock_code)
        if _finite_pos(bar.close) is not None:
            valid_close_codes_by_day.setdefault(td, []).append(bar.stock_code)

    day_to_idx = {d: i for i, d in enumerate(all_days)}
    max_day_cnt = max((len(v) for v in codes_by_day.values()), default=0)
    total_stocks_cnt = len(indexed_all)

    cum_counts: dict[str, int] = {}
    counts_snapshot_by_day: dict[date, dict[str, int]] = {}
    eval_days: list[date] = []
    for i, d in enumerate(all_days):
        for sc in valid_close_codes_by_day.get(d, ()):
            cum_counts[sc] = cum_counts.get(sc, 0) + 1
        if i >= cfg.min_listing_bars - 1 and len(codes_by_day.get(d, ())) >= max(100, int(max_day_cnt * 0.5)):
            ge60 = sum(1 for c in cum_counts.values() if c >= cfg.min_listing_bars)
            if ge60 >= max(50, int(total_stocks_cnt * 0.5)):
                eval_days.append(d)
                counts_snapshot_by_day[d] = dict(cum_counts)

    return {
        "status": "ok",
        "all_days": all_days,
        "day_to_idx": day_to_idx,
        "indexed_all": indexed_all,
        "bar_lookup": bar_lookup,
        "eval_days": eval_days,
        "counts_snapshot_by_day": counts_snapshot_by_day,
        "pit_industry_by_day": pit_industry_by_day,
        "industry_names": industry_names,
    }


def _build_trade_detail_record(
    *,
    hit: Mapping[str, Any],
    signal_date: date,
    split_name: str,
    pit_industry_available: bool,
    all_hits_rank: int,
    passed_rank: int | None,
    orig_rank: int | None,
    sim: Mapping[str, Any],
    sim_t3: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble deduplicated (trade_date, stock_code) trade detail record attributed to primary_pattern."""
    hit_patterns = list(hit.get("hit_patterns") or [])
    rec = {
        "trade_date": signal_date.isoformat(),
        "split": split_name,
        "stock_code": str(hit["stock_code"]),
        "stock_name": hit.get("stock_name"),
        "primary_pattern": str(hit["primary_pattern"]),
        "pattern_key": str(hit["pattern_key"]),
        # Keep is_dual_hit for existing consumers. Its historical meaning is
        # "more than one path hit", which remains true for three-path hits.
        "is_dual_hit": len(hit_patterns) > 1,
        "is_multi_hit": len(hit_patterns) > 1,
        "hit_count": len(hit_patterns),
        "hit_patterns": hit_patterns,
        "background_type": hit.get("background_type"),
        "pullback_days": hit.get("pullback_days"),
        "score": float(hit["score"]),
        "score_a": hit.get("score_a"),
        "score_b": hit.get("score_b"),
        "score_c": hit.get("score_c"),
        "path_c": dict(hit.get("path_c") or {}),
        "score_breakdown": dict(hit.get("score_breakdown") or {}),
        "all_hits_rank": all_hits_rank,
        "passed_threshold_rank": passed_rank,
        "original_rank": orig_rank,
        "rank": orig_rank,
        "in_all_hits": True,
        "in_passed_threshold": passed_rank is not None,
        "in_displayed_top20": orig_rank is not None,
        "pit_industry_available": pit_industry_available,
        "industry_breadth_known": bool(hit.get("industry_breadth_known")),
        "industry_name": hit.get("industry_name"),
        "ref_close": hit.get("ref_close"),
        "resistance": hit.get("resistance"),
        "invalidation": hit.get("invalidation"),
        "atr14": hit.get("atr14"),
        "space_risk_ratio": hit.get("space_risk_ratio"),
        "space_risk_status": hit.get("space_risk_status"),
        "entry_date": sim.get("entry_date"),
        "entry_price_eff": sim.get("entry_price_eff"),
        "entry_price_raw": sim.get("entry_price_raw"),
        "entry_status": sim.get("entry_status"),
        "exit_date": sim.get("exit_date"),
        "exit_price_eff": sim.get("exit_price_eff"),
        "exit_price_raw": sim.get("exit_price_raw"),
        "exit_reason": sim.get("exit_reason"),
        "hold_days_target": sim.get("hold_days_target"),
        "hold_days_actual": sim.get("hold_days_actual"),
        "delayed_exit_days": sim.get("delayed_exit_days"),
        "is_open_at_end": sim.get("is_open_at_end"),
        "unrealized_return": sim.get("unrealized_return"),
        "data_missing_flag": sim.get("data_missing_flag"),
        "continuity_ok": sim.get("continuity_ok"),
        "cross_boundary_excluded": sim.get("cross_boundary_excluded"),
        "gross_return": sim.get("gross_return"),
        "net_returns": dict(sim.get("net_returns") or {}),
        "mfe": sim.get("mfe"),
        "mae": sim.get("mae"),
        "gap_recomputed_rr": sim.get("gap_recomputed_rr"),
        "gap_opportunity_cost_gross": sim.get("gap_opportunity_cost_gross"),
        "gap_opportunity_cost_net": dict(sim.get("gap_opportunity_cost_net") or {}),
    }
    if sim_t3 is not None:
        rec["t3_entry_status"] = sim_t3.get("entry_status")
        rec["t3_exit_date"] = sim_t3.get("exit_date")
        rec["t3_exit_reason"] = sim_t3.get("exit_reason")
        rec["t3_gross_return"] = sim_t3.get("gross_return")
        rec["t3_net_returns"] = dict(sim_t3.get("net_returns") or {})
        rec["t3_is_open_at_end"] = sim_t3.get("is_open_at_end")
    return rec


def replay_volume_price_watch_duckdb(
    db_path: Any,
    *,
    source: str = "tdx",
    tuning_ratio: float = 0.65,
    config: VolumePriceWatchConfig | None = None,
    include_trade_details: bool = False,
    cost_bps_grid: Sequence[float] = DEFAULT_COST_BPS_GRID,
    hold_days: int = 5,
    exit_mode: str = "fixed",
    gap_filter: bool = False,
    min_gap_rr: float = 1.0,
) -> dict[str, Any]:
    """Read-only daily historical replay on local DuckDB with strict tuning/holdout split & cross-boundary isolation.

    Preserves legacy gross return output (`outcomes`) while optionally producing P0 deduplicated
    trade-level execution records (`trade_details` / `trade_details_t3`) and comparable payoff
    metrics across 0 / 20 / 40 bps round-trip friction sensitivity.
    """
    cfg = config or VolumePriceWatchConfig()
    ctx = _load_duckdb_replay_context(db_path, source=source, cfg=cfg)
    if ctx["status"] != "ok":
        return {"status": ctx["status"], "total_days": ctx["total_days"]}

    all_days: list[date] = ctx["all_days"]
    day_to_idx: dict[date, int] = ctx["day_to_idx"]
    indexed_all: dict[str, dict[date, StockDailyBar]] = ctx["indexed_all"]
    bar_lookup: dict[tuple[str, date], StockDailyBar] = ctx["bar_lookup"]
    eval_days: list[date] = ctx["eval_days"]
    counts_snapshot_by_day: dict[date, dict[str, int]] = ctx["counts_snapshot_by_day"]
    pit_industry_by_day: dict[date, dict[str, list[str]]] = ctx["pit_industry_by_day"]
    industry_names: dict[str, str] = ctx["industry_names"]

    split_idx = max(1, int(len(eval_days) * tuning_ratio))
    tuning_days = eval_days[:split_idx]
    holdout_days = eval_days[split_idx:]
    tuning_end = tuning_days[-1] if tuning_days else None
    holdout_start = holdout_days[0] if holdout_days else None

    daily_records: list[dict[str, Any]] = []
    score_samples: list[float] = []
    score_a_samples: list[float] = []
    score_b_samples: list[float] = []
    score_c_samples: list[float] = []

    outcomes: dict[str, dict[str, list[dict[str, Any]]]] = {
        "tuning": {"all_hits": [], "displayed_top20": [], "path_a": [], "path_b": [], "path_c": []},
        "holdout": {"all_hits": [], "displayed_top20": [], "path_a": [], "path_b": [], "path_c": []},
    }
    immature_excluded = 0
    cross_boundary_excluded = 0

    trade_details: list[dict[str, Any]] = []
    trade_details_t3: list[dict[str, Any]] = []

    for d in eval_days:
        t_idx = day_to_idx[d]
        split_name = "tuning" if (tuning_end is not None and d <= tuning_end) else "holdout"
        pit_ind = pit_industry_by_day.get(d)  # Strict PIT only; None -> neutral 5.0
        window_days = all_days[max(0, t_idx - 70) : t_idx + 1]

        res = build_volume_price_watch(
            {},
            window_days,
            as_of=d,
            industry_members=pit_ind,
            industry_names=industry_names if pit_ind else None,
            report_status="close",
            config=cfg,
            return_all_hits=True,
            _pre_indexed=indexed_all,
            _pre_valid_bar_counts=counts_snapshot_by_day[d],
        )
        sm = res["summary"]
        all_hits = res.get("_all_hits") or []
        displayed_rank_map = {str(it["stock_code"]): int(it["rank"]) for it in res["items"]}
        displayed_codes = set(displayed_rank_map.keys())
        passed_rank_map: dict[str, int] = {}
        p_rank = 0
        for h in all_hits:
            if float(h["score"]) >= cfg.min_display_score - 1e-12:
                p_rank += 1
                passed_rank_map[str(h["stock_code"])] = p_rank

        daily_records.append(
            {
                "trade_date": d.isoformat(),
                "split": split_name,
                "pit_industry_available": pit_ind is not None,
                "eligible_stocks": sm["eligible_stocks"],
                "hit_a": sm["hit_a_count"],
                "hit_b": sm["hit_b_count"],
                "hit_c": sm.get("hit_c_count", 0),
                "both_hit": sm["both_hit_count"],
                "multi_hit": sm.get("multi_hit_count", sm["both_hit_count"]),
                "pattern_counts": {
                    key: sum(1 for h in all_hits if str(h.get("pattern_key") or "") == key)
                    for key in ("A", "B", "C", "A+B", "A+C", "B+C", "A+B+C")
                },
                "dedup_hit": sm["dedup_hit_count"],
                "passed_threshold": sm["passed_threshold_count"],
                "displayed": sm["displayed_count"],
            }
        )
        for h in all_hits:
            score_samples.append(float(h["score"]))
            if h.get("score_a") is not None:
                score_a_samples.append(float(h["score_a"]))
            if h.get("score_b") is not None:
                score_b_samples.append(float(h["score_b"]))
            if h.get("score_c") is not None:
                score_c_samples.append(float(h["score_c"]))

        # P0 trade-level execution simulation (deduplicated by date & code, primary_pattern attribution)
        if include_trade_details:
            max_win_end = tuning_end if (split_name == "tuning" and holdout_start is not None) else None
            seen_codes: set[str] = set()
            for all_rank, h in enumerate(all_hits, 1):
                code = str(h["stock_code"])
                if code in seen_codes:
                    continue
                seen_codes.add(code)
                sim5 = simulate_trade(
                    code=code,
                    signal_date=d,
                    all_days=all_days,
                    day_to_idx=day_to_idx,
                    bar_lookup=bar_lookup,
                    hold_days=hold_days,
                    exit_mode=exit_mode,
                    resistance=h.get("resistance"),
                    invalidation=h.get("invalidation"),
                    atr14=h.get("atr14"),
                    space_risk_status=h.get("space_risk_status"),
                    gap_filter=gap_filter,
                    min_gap_rr=min_gap_rr,
                    cost_bps_grid=cost_bps_grid,
                    max_window_end_date=max_win_end,
                )
                sim3 = simulate_trade(
                    code=code,
                    signal_date=d,
                    all_days=all_days,
                    day_to_idx=day_to_idx,
                    bar_lookup=bar_lookup,
                    hold_days=3,
                    exit_mode="fixed",
                    resistance=h.get("resistance"),
                    invalidation=h.get("invalidation"),
                    atr14=h.get("atr14"),
                    space_risk_status=h.get("space_risk_status"),
                    gap_filter=gap_filter,
                    min_gap_rr=min_gap_rr,
                    cost_bps_grid=cost_bps_grid,
                    max_window_end_date=max_win_end,
                )
                trade_details.append(
                    _build_trade_detail_record(
                        hit=h,
                        signal_date=d,
                        split_name=split_name,
                        pit_industry_available=pit_ind is not None,
                        all_hits_rank=all_rank,
                        passed_rank=passed_rank_map.get(code),
                        orig_rank=displayed_rank_map.get(code),
                        sim=sim5,
                        sim_t3=sim3,
                    )
                )
                trade_details_t3.append(
                    _build_trade_detail_record(
                        hit=h,
                        signal_date=d,
                        split_name=split_name,
                        pit_industry_available=pit_ind is not None,
                        all_hits_rank=all_rank,
                        passed_rank=passed_rank_map.get(code),
                        orig_rank=displayed_rank_map.get(code),
                        sim=sim3,
                    )
                )

        # Legacy gross forward return evaluation: T+1 open -> T+3 close & T+5 close + MAE over [T+1, T+5]
        if t_idx + 5 >= len(all_days):
            immature_excluded += len(all_hits)
            continue
        exit_day_5 = all_days[t_idx + 5]
        if split_name == "tuning" and holdout_start is not None and exit_day_5 >= holdout_start:
            cross_boundary_excluded += len(all_hits)
            continue

        d1 = all_days[t_idx + 1]
        d3 = all_days[t_idx + 3]
        d5 = all_days[t_idx + 5]
        fwd_5_days = all_days[t_idx + 1 : t_idx + 6]

        for h in all_hits:
            code = h["stock_code"]
            b1 = bar_lookup.get((code, d1))
            b3 = bar_lookup.get((code, d3))
            b5 = bar_lookup.get((code, d5))
            if (
                b1 is None
                or b3 is None
                or b5 is None
                or b1.is_suspended
                or b3.is_suspended
                or b5.is_suspended
            ):
                continue
            entry_o = _finite_pos(b1.eff_open)
            c3 = _finite_pos(b3.eff_close)
            c5 = _finite_pos(b5.eff_close)
            if entry_o is None or c3 is None or c5 is None:
                continue
            lows = [
                lo
                for fd in fwd_5_days
                for fb in (bar_lookup.get((code, fd)),)
                if fb is not None and not fb.is_suspended
                for lo in (_finite_pos(fb.eff_low),)
                if lo is not None
            ]
            mae_5d = (min(lows) / entry_o - 1.0) if lows else None
            rec = {
                "trade_date": d.isoformat(),
                "stock_code": code,
                "score": h["score"],
                "ret_3d": c3 / entry_o - 1.0,
                "ret_5d": c5 / entry_o - 1.0,
                "mae_5d": mae_5d,
            }
            outcomes[split_name]["all_hits"].append(rec)
            if code in displayed_codes:
                outcomes[split_name]["displayed_top20"].append(rec)
            if "A" in h["hit_patterns"]:
                outcomes[split_name]["path_a"].append(rec)
            if "B" in h["hit_patterns"]:
                outcomes[split_name]["path_b"].append(rec)
            if "C" in h["hit_patterns"]:
                outcomes[split_name]["path_c"].append(rec)

    def _dist(vals: list[float]) -> dict[str, Any]:
        if not vals:
            return {"count": 0}
        return {
            "count": len(vals),
            "min": round(min(vals), 2),
            "p25": round(_quantile(vals, 0.25) or 0.0, 2),
            "median": round(median(vals), 2),
            "p75": round(_quantile(vals, 0.75) or 0.0, 2),
            "max": round(max(vals), 2),
        }

    n_days = len(daily_records)
    empty_days = sum(1 for r in daily_records if r["displayed"] == 0)
    pit_days = sum(1 for r in daily_records if r["pit_industry_available"])
    result: dict[str, Any] = {
        "status": "completed",
        "data_cutoff_date": all_days[-1].isoformat() if all_days else None,
        "config_version": VP_WATCH_CONFIG_VERSION,
        "replay_params": {
            "source": source,
            "tuning_ratio": tuning_ratio,
            "top_n": cfg.top_n,
            "min_display_score": cfg.min_display_score,
            "enable_c": bool(getattr(cfg, "enable_c", False)),
            "hold_days": hold_days,
            "exit_mode": exit_mode,
            "gap_filter": gap_filter,
            "min_gap_rr": min_gap_rr,
            "cost_bps_grid": [float(x) for x in cost_bps_grid],
        },
        "replay_days": n_days,
        "date_range": [eval_days[0].isoformat(), eval_days[-1].isoformat()] if eval_days else [],
        "tuning_range": [tuning_days[0].isoformat(), tuning_days[-1].isoformat()] if tuning_days else [],
        "holdout_range": [holdout_days[0].isoformat(), holdout_days[-1].isoformat()] if holdout_days else [],
        "empty_board_days": empty_days,
        "empty_board_ratio": round(empty_days / n_days, 4) if n_days else None,
        "daily_averages": {
            "hit_a": round(sum(r["hit_a"] for r in daily_records) / n_days, 2) if n_days else 0.0,
            "hit_b": round(sum(r["hit_b"] for r in daily_records) / n_days, 2) if n_days else 0.0,
            "hit_c": round(sum(r["hit_c"] for r in daily_records) / n_days, 2) if n_days else 0.0,
            "both_hit": round(sum(r["both_hit"] for r in daily_records) / n_days, 2) if n_days else 0.0,
            "multi_hit": round(sum(r["multi_hit"] for r in daily_records) / n_days, 2) if n_days else 0.0,
            "pattern_counts": {
                key: round(sum(r["pattern_counts"][key] for r in daily_records) / n_days, 2) if n_days else 0.0
                for key in ("A", "B", "C", "A+B", "A+C", "B+C", "A+B+C")
            },
            "dedup_hit": round(sum(r["dedup_hit"] for r in daily_records) / n_days, 2) if n_days else 0.0,
            "passed_threshold": round(sum(r["passed_threshold"] for r in daily_records) / n_days, 2) if n_days else 0.0,
            "displayed": round(sum(r["displayed"] for r in daily_records) / n_days, 2) if n_days else 0.0,
        },
        "score_distribution": {
            "merged": _dist(score_samples),
            "path_a": _dist(score_a_samples),
            "path_b": _dist(score_b_samples),
            "path_c": _dist(score_c_samples),
        },
        "outcomes": {
            split: {grp: _summarize_forward_outcomes(recs) for grp, recs in grp_map.items()}
            for split, grp_map in outcomes.items()
        },
        "isolation_counts": {
            "immature_excluded": immature_excluded,
            "cross_boundary_excluded": cross_boundary_excluded,
        },
        "coverage_limitations": (
            f"本地库股票池基于当前同步成分构建（共 {len(indexed_all)} 股，存在一定幸存者偏差）；"
            f"回放期 {n_days} 日中仅 {pit_days} 日具备点时行业成分快照（严禁静态回填），其余日期行业分给中性 5 分并标未知。"
        ),
    }

    if include_trade_details:
        payoff_summary: dict[str, Any] = {}
        for split in ("tuning", "holdout"):
            split_days_recs = [r for r in daily_records if r["split"] == split]
            s_total_days = len(split_days_recs)
            s_empty_days = sum(1 for r in split_days_recs if r["displayed"] == 0)
            s_trades = [t for t in trade_details if t["split"] == split]
            s_trades_t3 = [t for t in trade_details_t3 if t["split"] == split]
            groups = {
                "all_hits": s_trades,
                "passed_threshold": [t for t in s_trades if t["in_passed_threshold"]],
                "displayed_top20": [t for t in s_trades if t["in_displayed_top20"]],
                "displayed_a": [t for t in s_trades if t["in_displayed_top20"] and t["primary_pattern"] == "A"],
                "displayed_b": [t for t in s_trades if t["in_displayed_top20"] and t["primary_pattern"] == "B"],
                "displayed_c": [t for t in s_trades if t["in_displayed_top20"] and t["primary_pattern"] == "C"],
            }
            payoff_summary[split] = {
                "by_cost_bps": {
                    f"{int(round(bps))}bps": {
                        gname: compute_payoff_metrics(
                            gtrades,
                            cost_bps=bps,
                            total_eval_days=s_total_days,
                            empty_board_days=s_empty_days if gname == "displayed_top20" else None,
                        )
                        for gname, gtrades in groups.items()
                    }
                    for bps in cost_bps_grid
                },
                "t3_auxiliary_displayed_top20": {
                    f"{int(round(bps))}bps": compute_payoff_metrics(
                        [t for t in s_trades_t3 if t["in_displayed_top20"]],
                        cost_bps=bps,
                        total_eval_days=s_total_days,
                    )
                    for bps in cost_bps_grid
                },
                "stratified_all_hits_20bps": stratify_payoff_metrics(s_trades, cost_bps=20.0),
                "stratified_displayed_top20_20bps": stratify_payoff_metrics(
                    groups["displayed_top20"], cost_bps=20.0
                ),
            }
        result["payoff_summary"] = payoff_summary
        result["trade_details"] = trade_details
        result["trade_details_t3"] = trade_details_t3

    return result


def run_payoff_study_duckdb(
    db_path: Any,
    *,
    source: str = "tdx",
    tuning_ratio: float = 0.65,
    config: VolumePriceWatchConfig | None = None,
    cost_bps_grid: Sequence[float] = DEFAULT_COST_BPS_GRID,
    primary_cost_bps: float = 20.0,
    min_space_risk_ratio: float = 1.0,
    n_bootstrap: int = 2000,
    bootstrap_seed: int = 42,
    rolling_windows: int = 3,
) -> dict[str, Any]:
    """Run the full P0 + P1 + P2 controlled payoff improvement study on local DuckDB (read-only).

    Runs in a single pass over daily signals and evaluates:
    - P0: Baseline vs All Hits vs Passed Threshold, sub-patterns (A_sideways, A_downtrend, B_pb1, B_pb2_5),
      score buckets (<70, [70,75), [75,80), >=80), industry availability, 0/20/40 bps, T+3 auxiliary.
    - Diagnostic Controls: `only_a_displayed` and `only_a_top20_no_floor`.
    - P1 Selection (fixed T+5):
      * `rerank_in_pattern` (reports Top 5, Top 10, Top 20 + set-change day count)
      * `filter_rr_1x_orig_order` & `filter_rr_1x` (all patterns RR >= threshold, plus <20-stock dates)
      * `filter_b_rr_1x` & `filter_b_rr_1x_rerank` (fix A, filter B by RR >= threshold)
    - P1 Next-Day Gap (execution simulation ONLY):
      * `baseline_gap_filter` & `filter_b_gap_filter` with opportunity cost of skipped trades.
    - P1 Exit (locked entry signals, earliest T+2 open):
      * `baseline_invalidation_stop` (A+B)
      * `b_only_invalidation_stop` (fix A at T+5, invalidation stop on B)
      * `filter_b_rr_1x_plus_b_stop` (combined B filter + B invalidation stop)
    - P2 Validation:
      * Rolling time-series windows (strictly isolated by max actual hold days)
      * Paired contiguous block bootstrap 95% CIs (block >= max actual hold days)
      * Daily equal-budget portfolio Max Drawdown check (no duplicate holding, idle cash)
      * Launch-gate audit (marked diagnostic_only on already-seen historical holdout).
    """
    cfg = config or VolumePriceWatchConfig()
    ctx = _load_duckdb_replay_context(db_path, source=source, cfg=cfg)
    if ctx["status"] != "ok":
        return {"status": ctx["status"], "total_days": ctx["total_days"]}

    all_days: list[date] = ctx["all_days"]
    day_to_idx: dict[date, int] = ctx["day_to_idx"]
    indexed_all: dict[str, dict[date, StockDailyBar]] = ctx["indexed_all"]
    bar_lookup: dict[tuple[str, date], StockDailyBar] = ctx["bar_lookup"]
    eval_days: list[date] = ctx["eval_days"]
    counts_snapshot_by_day: dict[date, dict[str, int]] = ctx["counts_snapshot_by_day"]
    pit_industry_by_day: dict[date, dict[str, list[str]]] = ctx["pit_industry_by_day"]
    industry_names: dict[str, str] = ctx["industry_names"]

    split_idx = max(1, int(len(eval_days) * tuning_ratio))
    tuning_days = eval_days[:split_idx]
    holdout_days = eval_days[split_idx:]
    tuning_end = tuning_days[-1] if tuning_days else None
    holdout_start = holdout_days[0] if holdout_days else None

    # Step 1: Collect daily signals & baseline + experimental selections (strictly <= T)
    daily_payloads: list[dict[str, Any]] = []
    for d in eval_days:
        t_idx = day_to_idx[d]
        split_name = "tuning" if (tuning_end is not None and d <= tuning_end) else "holdout"
        pit_ind = pit_industry_by_day.get(d)
        window_days = all_days[max(0, t_idx - 70) : t_idx + 1]
        res = build_volume_price_watch(
            {},
            window_days,
            as_of=d,
            industry_members=pit_ind,
            industry_names=industry_names if pit_ind else None,
            report_status="close",
            config=cfg,
            return_all_hits=True,
            _pre_indexed=indexed_all,
            _pre_valid_bar_counts=counts_snapshot_by_day[d],
        )
        all_hits = res.get("_all_hits") or []
        baseline_items = res["items"]
        daily_payloads.append(
            {
                "trade_date": d,
                "split": split_name,
                "pit_industry_available": pit_ind is not None,
                "all_hits": all_hits,
                "baseline_items": baseline_items,
                "baseline_lt_20": len(baseline_items) < cfg.top_n,
            }
        )

    def _simulate_item_list(
        items: Sequence[Mapping[str, Any]],
        *,
        signal_date: date,
        split_name: str,
        pit_ind_avail: bool,
        hold_days: int = 5,
        exit_mode: str = "fixed",
        exit_mode_by_pattern: Mapping[str, str] | None = None,
        gap_filter: bool = False,
        max_window_end_date: date | None = None,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for idx, it in enumerate(items, 1):
            code = str(it["stock_code"])
            if code in seen:
                continue
            seen.add(code)
            pat = str(it.get("primary_pattern") or "A")
            eff_exit_mode = (exit_mode_by_pattern or {}).get(pat, exit_mode)
            sim = simulate_trade(
                code=code,
                signal_date=signal_date,
                all_days=all_days,
                day_to_idx=day_to_idx,
                bar_lookup=bar_lookup,
                hold_days=hold_days,
                exit_mode=eff_exit_mode,
                resistance=it.get("resistance"),
                invalidation=it.get("invalidation"),
                atr14=it.get("atr14"),
                space_risk_status=it.get("space_risk_status"),
                gap_filter=gap_filter,
                min_gap_rr=min_space_risk_ratio,
                cost_bps_grid=cost_bps_grid,
                max_window_end_date=max_window_end_date,
            )
            rec = _build_trade_detail_record(
                hit=it,
                signal_date=signal_date,
                split_name=split_name,
                pit_industry_available=pit_ind_avail,
                all_hits_rank=idx,
                passed_rank=idx,
                orig_rank=it.get("orig_rank", it.get("rank", idx)),
                sim=sim,
            )
            rec["rank"] = idx
            out.append(rec)
        return out

    # Variant definitions
    selection_modes = [
        "only_a_displayed",
        "only_a_top20_no_floor",
        "rerank_in_pattern",
        "filter_rr_1x_orig_order",
        "filter_rr_1x",
        "filter_b_rr_1x",
        "filter_b_rr_1x_rerank",
    ]
    variant_trades: dict[str, dict[str, list[dict[str, Any]]]] = {
        name: {"tuning": [], "holdout": []}
        for name in (
            "all_hits",
            "passed_threshold",
            "baseline_top20",
            "baseline_top20_t3",
            "baseline_top5",
            "baseline_top10",
            "rerank_in_pattern_top5",
            "rerank_in_pattern_top10",
            "baseline_gap_filter",
            "filter_b_rr_1x_gap_filter",
            "baseline_invalidation_stop",
            "baseline_b_only_stop",
            "filter_b_rr_1x_b_stop",
            "filter_b_rr_1x_all_stop",
            "filter_rr_1x_orig_order_lt20_days",
            "baseline_lt20_days",
            *selection_modes,
        )
    }
    empty_days_by_variant: dict[str, dict[str, int]] = {
        name: {"tuning": 0, "holdout": 0} for name in variant_trades
    }
    rerank_set_changed_days = {"tuning": 0, "holdout": 0}
    rerank_order_changed_days = {"tuning": 0, "holdout": 0}
    lt20_days_count = {"tuning": 0, "holdout": 0}

    for dp in daily_payloads:
        d: date = dp["trade_date"]
        sp: str = dp["split"]
        pit_ok: bool = dp["pit_industry_available"]
        all_hits: list[dict[str, Any]] = dp["all_hits"]
        baseline_items: list[dict[str, Any]] = dp["baseline_items"]
        passed_items = [h for h in all_hits if float(h["score"]) >= cfg.min_display_score - 1e-12]
        max_win_end = tuning_end if (sp == "tuning" and holdout_start is not None) else None

        if dp["baseline_lt_20"]:
            lt20_days_count[sp] += 1

        # P0 base pools
        for vname, pool, hd in (
            ("all_hits", all_hits, 5),
            ("passed_threshold", passed_items, 5),
            ("baseline_top20", baseline_items, 5),
            ("baseline_top20_t3", baseline_items, 3),
            ("baseline_top5", baseline_items[:5], 5),
            ("baseline_top10", baseline_items[:10], 5),
        ):
            if not pool:
                empty_days_by_variant[vname][sp] += 1
            variant_trades[vname][sp].extend(
                _simulate_item_list(
                    pool,
                    signal_date=d,
                    split_name=sp,
                    pit_ind_avail=pit_ok,
                    hold_days=hd,
                    exit_mode="fixed",
                    max_window_end_date=max_win_end,
                )
            )

        # Selection experiments (fixed T+5)
        exp_cache: dict[str, dict[str, Any]] = {}
        for mode in selection_modes:
            exp = build_experimental_watch_selection(
                all_hits,
                baseline_items,
                mode=mode,
                min_display_score=cfg.min_display_score,
                top_n=cfg.top_n,
                min_space_risk_ratio=min_space_risk_ratio,
            )
            exp_cache[mode] = exp
            e_items = exp["items"]
            if not e_items:
                empty_days_by_variant[mode][sp] += 1
            variant_trades[mode][sp].extend(
                _simulate_item_list(
                    e_items,
                    signal_date=d,
                    split_name=sp,
                    pit_ind_avail=pit_ok,
                    hold_days=5,
                    exit_mode="fixed",
                    max_window_end_date=max_win_end,
                )
            )

        # Track rerank Top 5 / Top 10 & set-change days
        rr_exp = exp_cache["rerank_in_pattern"]
        if rr_exp["set_changed_vs_baseline"]:
            rerank_set_changed_days[sp] += 1
        if rr_exp["order_changed_vs_baseline"]:
            rerank_order_changed_days[sp] += 1
        for k_n, vn in ((5, "rerank_in_pattern_top5"), (10, "rerank_in_pattern_top10")):
            sub = rr_exp["items"][:k_n]
            if not sub:
                empty_days_by_variant[vn][sp] += 1
            variant_trades[vn][sp].extend(
                _simulate_item_list(
                    sub,
                    signal_date=d,
                    split_name=sp,
                    pit_ind_avail=pit_ok,
                    hold_days=5,
                    exit_mode="fixed",
                    max_window_end_date=max_win_end,
                )
            )

        # Subset of dates where baseline < 20 stocks (for <1x RR filter inspection)
        if dp["baseline_lt_20"]:
            variant_trades["baseline_lt20_days"][sp].extend(
                _simulate_item_list(
                    baseline_items,
                    signal_date=d,
                    split_name=sp,
                    pit_ind_avail=pit_ok,
                    hold_days=5,
                    exit_mode="fixed",
                    max_window_end_date=max_win_end,
                )
            )
            variant_trades["filter_rr_1x_orig_order_lt20_days"][sp].extend(
                _simulate_item_list(
                    exp_cache["filter_rr_1x_orig_order"]["items"],
                    signal_date=d,
                    split_name=sp,
                    pit_ind_avail=pit_ok,
                    hold_days=5,
                    exit_mode="fixed",
                    max_window_end_date=max_win_end,
                )
            )

        # P1 Next-day gap filter experiments (execution simulation only)
        variant_trades["baseline_gap_filter"][sp].extend(
            _simulate_item_list(
                baseline_items,
                signal_date=d,
                split_name=sp,
                pit_ind_avail=pit_ok,
                hold_days=5,
                exit_mode="fixed",
                gap_filter=True,
                max_window_end_date=max_win_end,
            )
        )
        variant_trades["filter_b_rr_1x_gap_filter"][sp].extend(
            _simulate_item_list(
                exp_cache["filter_b_rr_1x"]["items"],
                signal_date=d,
                split_name=sp,
                pit_ind_avail=pit_ok,
                hold_days=5,
                exit_mode="fixed",
                gap_filter=True,
                max_window_end_date=max_win_end,
            )
        )

        # P1 Exit rule experiments (locked entry signals)
        variant_trades["baseline_invalidation_stop"][sp].extend(
            _simulate_item_list(
                baseline_items,
                signal_date=d,
                split_name=sp,
                pit_ind_avail=pit_ok,
                hold_days=5,
                exit_mode="invalidation_stop",
                max_window_end_date=max_win_end,
            )
        )
        variant_trades["baseline_b_only_stop"][sp].extend(
            _simulate_item_list(
                baseline_items,
                signal_date=d,
                split_name=sp,
                pit_ind_avail=pit_ok,
                hold_days=5,
                exit_mode_by_pattern={"A": "fixed", "B": "invalidation_stop"},
                max_window_end_date=max_win_end,
            )
        )
        variant_trades["filter_b_rr_1x_b_stop"][sp].extend(
            _simulate_item_list(
                exp_cache["filter_b_rr_1x"]["items"],
                signal_date=d,
                split_name=sp,
                pit_ind_avail=pit_ok,
                hold_days=5,
                exit_mode_by_pattern={"A": "fixed", "B": "invalidation_stop"},
                max_window_end_date=max_win_end,
            )
        )
        variant_trades["filter_b_rr_1x_all_stop"][sp].extend(
            _simulate_item_list(
                exp_cache["filter_b_rr_1x"]["items"],
                signal_date=d,
                split_name=sp,
                pit_ind_avail=pit_ok,
                hold_days=5,
                exit_mode="invalidation_stop",
                max_window_end_date=max_win_end,
            )
        )

    split_day_counts = {"tuning": len(tuning_days), "holdout": len(holdout_days)}
    split_ordered_dates = {
        "tuning": [d.isoformat() for d in tuning_days],
        "holdout": [d.isoformat() for d in holdout_days],
    }

    # Summarize all variants across 0 / 20 / 40 bps
    variants_summary: dict[str, dict[str, Any]] = {}
    for vname, sp_map in variant_trades.items():
        variants_summary[vname] = {}
        for sp in ("tuning", "holdout"):
            variants_summary[vname][sp] = {
                f"{int(round(bps))}bps": compute_payoff_metrics(
                    sp_map[sp],
                    cost_bps=bps,
                    total_eval_days=split_day_counts[sp],
                    empty_board_days=empty_days_by_variant[vname][sp],
                )
                for bps in cost_bps_grid
            }

    # P0 Stratifications at primary_cost_bps
    p0_stratified = {
        sp: {
            "all_hits": stratify_payoff_metrics(variant_trades["all_hits"][sp], cost_bps=primary_cost_bps),
            "passed_threshold": stratify_payoff_metrics(variant_trades["passed_threshold"][sp], cost_bps=primary_cost_bps),
            "baseline_top20": stratify_payoff_metrics(variant_trades["baseline_top20"][sp], cost_bps=primary_cost_bps),
        }
        for sp in ("tuning", "holdout")
    }

    # P1 Exit counterfactual analysis: did stop-loss cut big winners?
    exit_impact: dict[str, Any] = {}
    for sp in ("tuning", "holdout"):
        base_map = {(t["trade_date"], t["stock_code"]): t for t in variant_trades["baseline_top20"][sp]}
        stop_trades = variant_trades["baseline_invalidation_stop"][sp]
        stopped_deltas: list[float] = []
        cut_big_winners_ge_10pct = 0
        saved_big_losers_le_neg10pct = 0
        for st in stop_trades:
            if not str(st.get("exit_reason") or "").startswith("invalidation_stop"):
                continue
            bt = base_map.get((st["trade_date"], st["stock_code"]))
            if bt is None or bt.get("gross_return") is None or st.get("gross_return") is None:
                continue
            b_r = float(bt["gross_return"])
            s_r = float(st["gross_return"])
            stopped_deltas.append(s_r - b_r)
            if b_r >= 0.10:
                cut_big_winners_ge_10pct += 1
            if b_r <= -0.10 and s_r > b_r:
                saved_big_losers_le_neg10pct += 1
        exit_impact[sp] = {
            "stopped_count": len(stopped_deltas),
            "avg_stop_minus_t5_gross": round(sum(stopped_deltas) / len(stopped_deltas), 5) if stopped_deltas else None,
            "cut_big_winners_ge_10pct": cut_big_winners_ge_10pct,
            "saved_big_losers_le_neg10pct": saved_big_losers_le_neg10pct,
        }

    # P2 Paired block bootstrap, portfolio MDD & launch gates for key candidates vs baseline_top20
    candidate_names = [
        "only_a_displayed",
        "only_a_top20_no_floor",
        "rerank_in_pattern",
        "filter_rr_1x_orig_order",
        "filter_rr_1x",
        "filter_b_rr_1x",
        "filter_b_rr_1x_rerank",
        "baseline_gap_filter",
        "baseline_invalidation_stop",
        "baseline_b_only_stop",
        "filter_b_rr_1x_b_stop",
        "filter_b_rr_1x_all_stop",
    ]
    p2_comparisons: dict[str, dict[str, Any]] = {}
    base_portfolio_by_split = {
        sp: simulate_equal_budget_portfolio(
            all_days,
            variant_trades["baseline_top20"][sp],
            bar_lookup,
            cost_bps=primary_cost_bps,
        )
        for sp in ("tuning", "holdout")
    }

    for cname in candidate_names:
        p2_comparisons[cname] = {}
        for sp in ("tuning", "holdout"):
            b_trades = variant_trades["baseline_top20"][sp]
            c_trades = variant_trades[cname][sp]
            max_hold = max(
                [5]
                + [int(t["hold_days_actual"]) for t in b_trades + c_trades if t.get("hold_days_actual") is not None]
            )
            boot = paired_block_bootstrap(
                split_ordered_dates[sp],
                b_trades,
                c_trades,
                cost_bps=primary_cost_bps,
                block_size=max_hold,
                n_resamples=n_bootstrap,
                seed=bootstrap_seed,
            )
            c_port = simulate_equal_budget_portfolio(
                all_days,
                c_trades,
                bar_lookup,
                cost_bps=primary_cost_bps,
            )
            key_prim = f"{int(round(primary_cost_bps))}bps"
            gates = evaluate_launch_gates(
                baseline_metrics=variants_summary["baseline_top20"][sp][key_prim],
                experimental_metrics=variants_summary[cname][sp][key_prim],
                experimental_metrics_40bps=variants_summary[cname][sp]["40bps"],
                bootstrap_result=boot,
                baseline_portfolio=base_portfolio_by_split[sp],
                experimental_portfolio=c_port,
                is_diagnostic_only=True,
            )
            p2_comparisons[cname][sp] = {
                "block_bootstrap": boot,
                "baseline_portfolio": base_portfolio_by_split[sp],
                "experimental_portfolio": c_port,
                "launch_gates": gates,
            }

    # P2 Rolling time-series validation across eval_days (strictly isolated by max actual hold days)
    rolling_results: list[dict[str, Any]] = []
    if rolling_windows >= 2 and len(eval_days) >= rolling_windows * 10:
        win_len = len(eval_days) // rolling_windows
        for wi in range(rolling_windows):
            w_start = wi * win_len
            w_end = (wi + 1) * win_len if wi < rolling_windows - 1 else len(eval_days)
            w_days = eval_days[w_start:w_end]
            w_end_date = w_days[-1]
            w_day_set = set(w_days)
            w_payloads = [dp for dp in daily_payloads if dp["trade_date"] in w_day_set]
            w_base: list[dict[str, Any]] = []
            w_exp_map: dict[str, list[dict[str, Any]]] = {
                "only_a_displayed": [],
                "filter_b_rr_1x": [],
                "filter_rr_1x_orig_order": [],
                "baseline_invalidation_stop": [],
                "filter_b_rr_1x_b_stop": [],
            }
            for dp in w_payloads:
                d = dp["trade_date"]
                pit_ok = dp["pit_industry_available"]
                all_hits = dp["all_hits"]
                base_items = dp["baseline_items"]
                w_base.extend(
                    _simulate_item_list(
                        base_items,
                        signal_date=d,
                        split_name=f"roll_{wi + 1}",
                        pit_ind_avail=pit_ok,
                        hold_days=5,
                        exit_mode="fixed",
                        max_window_end_date=w_end_date,
                    )
                )
                w_exp_map["only_a_displayed"].extend(
                    _simulate_item_list(
                        build_experimental_watch_selection(all_hits, base_items, mode="only_a_displayed")["items"],
                        signal_date=d,
                        split_name=f"roll_{wi + 1}",
                        pit_ind_avail=pit_ok,
                        hold_days=5,
                        exit_mode="fixed",
                        max_window_end_date=w_end_date,
                    )
                )
                fb_items = build_experimental_watch_selection(
                    all_hits, base_items, mode="filter_b_rr_1x", min_space_risk_ratio=min_space_risk_ratio
                )["items"]
                w_exp_map["filter_b_rr_1x"].extend(
                    _simulate_item_list(
                        fb_items,
                        signal_date=d,
                        split_name=f"roll_{wi + 1}",
                        pit_ind_avail=pit_ok,
                        hold_days=5,
                        exit_mode="fixed",
                        max_window_end_date=w_end_date,
                    )
                )
                fr_items = build_experimental_watch_selection(
                    all_hits, base_items, mode="filter_rr_1x_orig_order", min_space_risk_ratio=min_space_risk_ratio
                )["items"]
                w_exp_map["filter_rr_1x_orig_order"].extend(
                    _simulate_item_list(
                        fr_items,
                        signal_date=d,
                        split_name=f"roll_{wi + 1}",
                        pit_ind_avail=pit_ok,
                        hold_days=5,
                        exit_mode="fixed",
                        max_window_end_date=w_end_date,
                    )
                )
                w_exp_map["baseline_invalidation_stop"].extend(
                    _simulate_item_list(
                        base_items,
                        signal_date=d,
                        split_name=f"roll_{wi + 1}",
                        pit_ind_avail=pit_ok,
                        hold_days=5,
                        exit_mode="invalidation_stop",
                        max_window_end_date=w_end_date,
                    )
                )
                w_exp_map["filter_b_rr_1x_b_stop"].extend(
                    _simulate_item_list(
                        fb_items,
                        signal_date=d,
                        split_name=f"roll_{wi + 1}",
                        pit_ind_avail=pit_ok,
                        hold_days=5,
                        exit_mode_by_pattern={"A": "fixed", "B": "invalidation_stop"},
                        max_window_end_date=w_end_date,
                    )
                )
            rolling_results.append(
                {
                    "window": wi + 1,
                    "date_range": [w_days[0].isoformat(), w_days[-1].isoformat()],
                    "n_days": len(w_days),
                    "baseline_top20": compute_payoff_metrics(w_base, cost_bps=primary_cost_bps, total_eval_days=len(w_days)),
                    "variants": {
                        k: compute_payoff_metrics(v, cost_bps=primary_cost_bps, total_eval_days=len(w_days))
                        for k, v in w_exp_map.items()
                    },
                }
            )

    return {
        "status": "completed",
        "data_cutoff_date": all_days[-1].isoformat() if all_days else None,
        "config_version": VP_WATCH_CONFIG_VERSION,
        "params": {
            "source": source,
            "tuning_ratio": tuning_ratio,
            "primary_cost_bps": primary_cost_bps,
            "cost_bps_grid": [float(x) for x in cost_bps_grid],
            "min_space_risk_ratio": min_space_risk_ratio,
            "n_bootstrap": n_bootstrap,
            "bootstrap_seed": bootstrap_seed,
            "rolling_windows": rolling_windows,
        },
        "date_range": [eval_days[0].isoformat(), eval_days[-1].isoformat()] if eval_days else [],
        "tuning_range": [tuning_days[0].isoformat(), tuning_days[-1].isoformat()] if tuning_days else [],
        "holdout_range": [holdout_days[0].isoformat(), holdout_days[-1].isoformat()] if holdout_days else [],
        "diagnostics": {
            "rerank_set_changed_days": rerank_set_changed_days,
            "rerank_order_changed_days": rerank_order_changed_days,
            "baseline_lt20_days": lt20_days_count,
            "exit_impact": exit_impact,
        },
        "variants": variants_summary,
        "p0_stratified": p0_stratified,
        "p2_comparisons": p2_comparisons,
        "rolling_validation": rolling_results,
    }

