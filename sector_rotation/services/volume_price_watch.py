"""Volume-Price Pattern Watchlist Top 20 (Path A: post-consolidation/pullback breakout; Path B: post-surge low-volume pullback).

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


PATTERN_A_CODE = "A"
PATTERN_B_CODE = "B"
PATTERN_LABELS: dict[str, str] = {
    "A": "放量小涨",
    "B": "缩量回调",
    "A+B": "放量小涨+缩量回调",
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
    for idx in range(peak_idx + 1, t_idx + 1):
        bar = by_day.get(days[idx])
        prev_bar = by_day.get(days[idx - 1])
        if bar is None or bar.is_suspended or prev_bar is None:
            return PathBEval(False, window_missing=True)
        vol = _finite_pos(bar.volume)
        curr_c = _finite_pos(bar.eff_close)
        prev_c = _finite_pos(prev_bar.eff_close)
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

    pullback_avg_vol = sum(pullback_vols) / len(pullback_vols)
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
        ma20=ma20,
        prev_ma20=prev_ma20,
        volume_score=vol_score,
        price_score=price_score,
        structure_score=struct_score,
        reason=reason,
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
    both_hit_count = 0
    all_hits: list[dict[str, Any]] = []

    for code in eligible_codes:
        by_day = indexed[code]
        today = by_day[as_of]
        ev_a = evaluate_path_a(by_day, days, config=cfg)
        ev_b = evaluate_path_b(by_day, days, config=cfg)

        if not ev_a.passed and not ev_b.passed:
            if ev_a.window_missing and ev_b.window_missing:
                filter_diag["excluded_counts"]["missing_required_window"] += 1
            continue

        if ev_a.passed:
            hit_a_count += 1
        if ev_b.passed:
            hit_b_count += 1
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

        hit_patterns: list[str] = []
        if ev_a.passed:
            hit_patterns.append(PATTERN_A_CODE)
        if ev_b.passed:
            hit_patterns.append(PATTERN_B_CODE)

        if score_a is not None and score_b is not None:
            primary_pattern = PATTERN_A_CODE if score_a >= score_b else PATTERN_B_CODE
            final_score = max(score_a, score_b)
            pattern_key = "A+B"
            reason = f"{ev_a.reason}；{ev_b.reason}"
        elif score_a is not None:
            primary_pattern = PATTERN_A_CODE
            final_score = score_a
            pattern_key = "A"
            reason = ev_a.reason
        else:
            assert score_b is not None
            primary_pattern = PATTERN_B_CODE
            final_score = score_b
            pattern_key = "B"
            reason = ev_b.reason

        prev_bar = by_day.get(days[-2]) if len(days) >= 2 else None
        today_c = _finite_pos(today.eff_close)
        prev_c = _finite_pos(prev_bar.eff_close) if prev_bar is not None else None
        pct_today = (
            (today_c / prev_c - 1.0)
            if (today_c is not None and prev_c is not None)
            else _finite(today.pct_change)
        )

        # Unified display metrics
        vol_ratio = ev_a.vol_ratio_5d if ev_a.passed else ev_b.surge_up_vol_ratio
        bg_or_pb_days = (
            f"背景{ev_a.bg_days}日({BG_LABELS.get(ev_a.background or '', '')}) / 回调{ev_b.pullback_days}日"
            if (ev_a.passed and ev_b.passed)
            else (
                f"{BG_LABELS.get(ev_a.background or '', '背景')}{ev_a.bg_days}日"
                if ev_a.passed
                else f"回调{ev_b.pullback_days}日"
            )
        )

        primary_breakdown = (
            {
                "volume": round(ev_a.volume_score, 2),
                "price": round(ev_a.price_score, 2),
                "structure": round(ev_a.structure_score, 2),
                "industry": round(ind_score, 2),
            }
            if primary_pattern == PATTERN_A_CODE
            else {
                "volume": round(ev_b.volume_score, 2),
                "price": round(ev_b.price_score, 2),
                "structure": round(ev_b.structure_score, 2),
                "industry": round(ind_score, 2),
            }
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
                "score": round(final_score, 2),
                "score_raw": round(final_score, 6),
                "score_a": round(score_a, 2) if score_a is not None else None,
                "score_b": round(score_b, 2) if score_b is not None else None,
                "score_breakdown": primary_breakdown,
                "close": round(float(today.close), 4) if today.close is not None else None,
                "pct_change": round(pct_today, 4) if pct_today is not None else None,
                "vol_ratio": round(vol_ratio, 2) if vol_ratio is not None else None,
                "vol_ratio_5d": round(ev_a.vol_ratio_5d, 2) if ev_a.vol_ratio_5d is not None else None,
                "surge_up_vol_ratio": round(ev_b.surge_up_vol_ratio, 2) if ev_b.surge_up_vol_ratio is not None else None,
                "background_type": ev_a.background if ev_a.passed else None,
                "bg_days": ev_a.bg_days if ev_a.passed else None,
                "bg_amplitude": round(ev_a.bg_amplitude, 4) if (ev_a.passed and ev_a.bg_amplitude is not None) else None,
                "bg_return": round(ev_a.bg_return, 4) if (ev_a.passed and ev_a.bg_return is not None) else None,
                "close_pos": round(ev_a.close_pos, 3) if (ev_a.passed and ev_a.close_pos is not None) else None,
                "pullback_days": ev_b.pullback_days if ev_b.passed else None,
                "pullback_vol_ratio": round(ev_b.pullback_vol_ratio, 3) if (ev_b.passed and ev_b.pullback_vol_ratio is not None) else None,
                "today_vol_ratio_u": round(ev_b.today_vol_ratio, 3) if (ev_b.passed and ev_b.today_vol_ratio is not None) else None,
                "retracement": round(ev_b.retracement, 4) if (ev_b.passed and ev_b.retracement is not None) else None,
                "surge_return": round(ev_b.surge_return, 4) if (ev_b.passed and ev_b.surge_return is not None) else None,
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
    displayed = [
        dict(item, rank=idx)
        for idx, item in enumerate(passed_threshold[: cfg.top_n], 1)
    ]
    for item in displayed:
        item.pop("score_raw", None)

    status = "ready" if displayed else "empty"
    effective_time = quote_time or known_at
    payload: dict[str, Any] = {
        "schema_version": 1,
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
            "both_hit_count": both_hit_count,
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


def replay_volume_price_watch_duckdb(
    db_path: Any,
    *,
    source: str = "tdx",
    tuning_ratio: float = 0.65,
    config: VolumePriceWatchConfig | None = None,
) -> dict[str, Any]:
    """Read-only daily historical replay on local DuckDB with strict tuning/holdout split & cross-boundary isolation.

    Never backfills historical industry membership with current members; only uses exact PIT
    industry snapshots on `trade_date == T` when present (otherwise neutral 5.0 '未知').
    Forward outcomes are evaluated from `T+1 open` to `T+3 close` / `T+5 close` plus max
    adverse excursion (min low over [T+1, T+5] vs T+1 open). Immature samples (<5 forward
    trading days) and samples crossing the tuning->holdout boundary are strictly excluded.
    """
    from pathlib import Path
    import duckdb

    cfg = config or VolumePriceWatchConfig()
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
            return {"status": "insufficient_history", "total_days": len(all_days)}

        # Load all daily bars once in read-only mode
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

        # Load PIT industry snapshots strictly keyed by exact trade_date (NO static backfill!)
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
        bar = enrich_stock_bar(
            StockDailyBar(
                stock_code=str(row[0]),
                trade_date=td,
                stock_name=row[2],
                market=int(row[3]) if row[3] is not None else None,
                open=_finite(row[4]),
                high=_finite(row[5]),
                low=_finite(row[6]),
                close=_finite(row[7]),
                pre_close=_finite(row[8]),
                pct_change=_finite(row[9]),
                volume=_finite(row[10]),
                amount=_finite(row[11]),
                is_st=bool(row[12]) if row[12] is not None else None,
                is_suspended=bool(row[13]) if row[13] is not None else None,
                is_limit_up=bool(row[14]) if row[14] is not None else None,
                is_limit_down=bool(row[15]) if row[15] is not None else None,
                list_date=ld,
                qfq_open=_finite(row[17]),
                qfq_high=_finite(row[18]),
                qfq_low=_finite(row[19]),
                qfq_close=_finite(row[20]),
                adj_factor=_finite(row[21]),
            )
        )
        indexed_all.setdefault(bar.stock_code, {})[td] = bar
        bar_lookup[(bar.stock_code, td)] = bar
        codes_by_day.setdefault(td, []).append(bar.stock_code)
        if _finite_pos(bar.close) is not None:
            valid_close_codes_by_day.setdefault(td, []).append(bar.stock_code)

    day_to_idx = {d: i for i, d in enumerate(all_days)}
    max_day_cnt = max((len(v) for v in codes_by_day.values()), default=0)
    total_stocks_cnt = len(indexed_all)

    # Accumulate per-stock valid bar counts across all_days to find exact eligible replay days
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

    split_idx = max(1, int(len(eval_days) * tuning_ratio))
    tuning_days = eval_days[:split_idx]
    holdout_days = eval_days[split_idx:]
    tuning_end = tuning_days[-1] if tuning_days else None
    holdout_start = holdout_days[0] if holdout_days else None

    daily_records: list[dict[str, Any]] = []
    score_samples: list[float] = []
    score_a_samples: list[float] = []
    score_b_samples: list[float] = []

    outcomes: dict[str, dict[str, list[dict[str, Any]]]] = {
        "tuning": {"all_hits": [], "displayed_top20": [], "path_a": [], "path_b": []},
        "holdout": {"all_hits": [], "displayed_top20": [], "path_a": [], "path_b": []},
    }
    immature_excluded = 0
    cross_boundary_excluded = 0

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
        displayed_codes = {it["stock_code"] for it in res["items"]}

        daily_records.append(
            {
                "trade_date": d.isoformat(),
                "split": split_name,
                "pit_industry_available": pit_ind is not None,
                "eligible_stocks": sm["eligible_stocks"],
                "hit_a": sm["hit_a_count"],
                "hit_b": sm["hit_b_count"],
                "both_hit": sm["both_hit_count"],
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

        # Forward return evaluation: T+1 open -> T+3 close & T+5 close + MAE over [T+1, T+5]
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
    return {
        "status": "completed",
        "replay_days": n_days,
        "date_range": [eval_days[0].isoformat(), eval_days[-1].isoformat()] if eval_days else [],
        "tuning_range": [tuning_days[0].isoformat(), tuning_days[-1].isoformat()] if tuning_days else [],
        "holdout_range": [holdout_days[0].isoformat(), holdout_days[-1].isoformat()] if holdout_days else [],
        "empty_board_days": empty_days,
        "empty_board_ratio": round(empty_days / n_days, 4) if n_days else None,
        "daily_averages": {
            "hit_a": round(sum(r["hit_a"] for r in daily_records) / n_days, 2) if n_days else 0.0,
            "hit_b": round(sum(r["hit_b"] for r in daily_records) / n_days, 2) if n_days else 0.0,
            "both_hit": round(sum(r["both_hit"] for r in daily_records) / n_days, 2) if n_days else 0.0,
            "dedup_hit": round(sum(r["dedup_hit"] for r in daily_records) / n_days, 2) if n_days else 0.0,
            "passed_threshold": round(sum(r["passed_threshold"] for r in daily_records) / n_days, 2) if n_days else 0.0,
            "displayed": round(sum(r["displayed"] for r in daily_records) / n_days, 2) if n_days else 0.0,
        },
        "score_distribution": {
            "merged": _dist(score_samples),
            "path_a": _dist(score_a_samples),
            "path_b": _dist(score_b_samples),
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
