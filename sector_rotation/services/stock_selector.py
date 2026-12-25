"""Intra-sector strong stock selector (Layer 1) and dual-sector M2 orchestrator."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
import math
from typing import Any, Mapping, Sequence

from ..config import Config
from .breadth import (
    SectorBreadth,
    StockDailyBar,
    compute_sector_breadth,
    enrich_stock_bar,
    is_delisting_stock,
    is_st_stock,
)
from .calendar import SHANGHAI
from .clustering import cluster_concepts
from .data_validation import (
    validate_date_alignment,
    validate_index_constituent_consistency,
)
from .dual_scoring import (
    ConceptModelVersion,
    IndustryModelVersion,
    score_concept_heat,
    score_industry_strength,
)
from .lifecycle import SectorLifecycle, StageObservation, confirm_lifecycle
from .resonance import (
    QUADRANT_LABELS,
    ResonanceResult,
    StockResonance,
    evaluate_dual_resonance,
)
from .scoring import BenchmarkDaily, SectorSeries, percentile_scores, score_hotspots


AVOID_WINDOWS = frozenset({"avoid_fade", "avoid_dual_climax"})
WINDOW_PRIORITY = {
    "ideal_resonance": 0,
    "active_resonance": 1,
    "caution_market_climax": 2,
    "observe_only": 3,
    "avoid_dual_climax": 4,
    "avoid_fade": 5,
}


PATTERN_LABELS = {
    "uptrend": "延续上涨",
    "surge_pullback": "缩量回踩",
    "uptrend_pullback": "趋势+回踩",
    "none": "未满足",
}


@dataclass(frozen=True)
class _PullbackEvaluation:
    passed: bool
    surge_return: float | None = None
    pullback_days: int | None = None
    retracement: float | None = None
    pullback_vol_ratio: float | None = None


@dataclass(frozen=True)
class StockScreenResult:
    stock_code: str
    stock_name: str
    trade_date: date
    tradable: bool
    passed: bool
    reject_reasons: tuple[str, ...]
    close: float | None
    pct_change: float | None
    amount: float | None
    avg_amount_20d: float | None
    r5: float | None
    r10: float | None
    stock_rs: float | None
    ma10: float | None
    prev_ma10: float | None
    ma20: float | None
    prev_ma20: float | None
    trend_passed: bool
    up_day_avg_amount: float | None
    down_day_avg_amount: float | None
    up_down_amount_ratio: float | None
    volume_price_healthy: bool
    high_volume_bearish: bool
    pullback_passed: bool = False
    structure_passed: bool = False
    pattern_type: str = "none"
    pattern_label: str = "未满足"
    surge_return: float | None = None
    pullback_days: int | None = None
    pullback_retracement: float | None = None
    pullback_vol_ratio: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "stock_code": self.stock_code,
            "stock_name": self.stock_name,
            "trade_date": self.trade_date.isoformat(),
            "tradable": self.tradable,
            "passed": self.passed,
            "reject_reasons": list(self.reject_reasons),
            "close": self.close,
            "pct_change": self.pct_change,
            "amount": self.amount,
            "avg_amount_20d": self.avg_amount_20d,
            "r5": self.r5,
            "r10": self.r10,
            "stock_rs": round(self.stock_rs, 2) if self.stock_rs is not None else None,
            "ma10": round(self.ma10, 4) if self.ma10 is not None else None,
            "ma20": round(self.ma20, 4) if self.ma20 is not None else None,
            "trend_passed": self.trend_passed,
            "pullback_passed": self.pullback_passed,
            "structure_passed": self.structure_passed,
            "pattern_type": self.pattern_type,
            "pattern_label": self.pattern_label,
            "surge_return": round(self.surge_return, 4) if self.surge_return is not None else None,
            "pullback_days": self.pullback_days,
            "pullback_retracement": (
                round(self.pullback_retracement, 4)
                if self.pullback_retracement is not None
                else None
            ),
            "pullback_vol_ratio": (
                round(self.pullback_vol_ratio, 3)
                if self.pullback_vol_ratio is not None
                else None
            ),
            "up_day_avg_amount": self.up_day_avg_amount,
            "down_day_avg_amount": self.down_day_avg_amount,
            "up_down_amount_ratio": (
                round(self.up_down_amount_ratio, 3)
                if self.up_down_amount_ratio is not None
                else None
            ),
            "volume_price_healthy": self.volume_price_healthy,
            "high_volume_bearish": self.high_volume_bearish,
        }


def _finite_pos(value: float | None) -> float | None:
    if value is None or not math.isfinite(value) or value <= 0:
        return None
    return float(value)


def _stock_ma(by_day: Mapping[date, StockDailyBar], days: Sequence[date], window: int, *, end_offset: int = 0) -> float | None:
    stop = len(days) - end_offset
    start = stop - window
    if start < 0:
        return None
    closes: list[float] = []
    for day in days[start:stop]:
        bar = by_day.get(day)
        if bar is None:
            return None
        close = _finite_pos(bar.eff_close)
        if close is None:
            return None
        closes.append(close)
    return sum(closes) / window


def _stock_return(by_day: Mapping[date, StockDailyBar], days: Sequence[date], periods: int) -> float | None:
    if len(days) <= periods:
        return None
    curr_bar = by_day.get(days[-1])
    prev_bar = by_day.get(days[-periods - 1])
    if curr_bar is None or prev_bar is None:
        return None
    curr = _finite_pos(curr_bar.eff_close)
    prev = _finite_pos(prev_bar.eff_close)
    if curr is None or prev is None:
        return None
    return curr / prev - 1.0


def _quantile(values: Sequence[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = q * (len(ordered) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return ordered[lo]
    frac = pos - lo
    return ordered[lo] * (1.0 - frac) + ordered[hi] * frac


@dataclass(frozen=True)
class SurgePullbackWindow:
    peak_idx: int
    peak_close: float
    base_idx: int
    base_close: float
    pullback_days: int
    surge_return: float


def locate_surge_pullback_window(
    by_day: Mapping[date, StockDailyBar],
    days: Sequence[date],
    *,
    pullback_max_days: int = 5,
    surge_lookback_days: int = 5,
) -> SurgePullbackWindow | None:
    """Locate stage peak in [T - pullback_max_days, T - 1] and surge base in [peak - surge_lookback_days, peak - 1].

    Ties on equal closing price break in favor of the most recent trading day.
    Shared by both original Layer-1 pullback (amount-based) and M4 volume-price watch Path B (volume-based).
    """
    t_idx = len(days) - 1
    if t_idx < 2 or pullback_max_days < 1 or surge_lookback_days < 1:
        return None

    peak_start = max(1, t_idx - pullback_max_days)
    peak_idx: int | None = None
    peak_close: float | None = None
    for idx in range(peak_start, t_idx):
        bar = by_day.get(days[idx])
        if bar is None or bar.is_suspended:
            continue
        c = _finite_pos(bar.eff_close)
        if c is not None and (peak_close is None or c >= peak_close):
            peak_close = c
            peak_idx = idx
    if peak_idx is None or peak_close is None:
        return None

    base_start = max(0, peak_idx - surge_lookback_days)
    base_idx: int | None = None
    base_close: float | None = None
    for idx in range(base_start, peak_idx):
        bar = by_day.get(days[idx])
        if bar is None or bar.is_suspended:
            continue
        c = _finite_pos(bar.eff_close)
        if c is not None and (base_close is None or c <= base_close):
            base_close = c
            base_idx = idx
    if base_idx is None or base_close is None or peak_close <= base_close:
        return None

    return SurgePullbackWindow(
        peak_idx=peak_idx,
        peak_close=peak_close,
        base_idx=base_idx,
        base_close=base_close,
        pullback_days=t_idx - peak_idx,
        surge_return=peak_close / base_close - 1.0,
    )


def _evaluate_surge_pullback(
    by_day: Mapping[date, StockDailyBar],
    days: Sequence[date],
    *,
    close_val: float | None,
    today_amt: float | None,
    ma20: float | None,
    prev_ma20: float | None,
    surge_lookback_days: int = 5,
    surge_min_return: float = 0.08,
    surge_avg_vol_ratio: float = 1.30,
    surge_peak_vol_ratio: float = 1.50,
    pullback_max_days: int = 5,
    pullback_max_vol_ratio: float = 0.75,
    pullback_today_max_vol_ratio: float = 0.80,
    pullback_max_retracement: float = 0.50,
    climax_drop_pct: float = -0.05,
    ma20_min_slope_ratio: float = 0.998,
) -> _PullbackEvaluation:
    """Detect 'prior volume-backed surge followed by low-volume pullback' holding MA20 support."""
    if close_val is None or today_amt is None or ma20 is None or prev_ma20 is None:
        return _PullbackEvaluation(False)
    if close_val < ma20 or ma20 < ma20_min_slope_ratio * prev_ma20:
        return _PullbackEvaluation(False)

    t_idx = len(days) - 1
    window = locate_surge_pullback_window(
        by_day,
        days,
        pullback_max_days=pullback_max_days,
        surge_lookback_days=surge_lookback_days,
    )
    if window is None or close_val >= window.peak_close:
        return _PullbackEvaluation(False)

    peak_idx = window.peak_idx
    peak_close = window.peak_close
    base_idx = window.base_idx
    base_close = window.base_close
    pullback_days = window.pullback_days
    surge_return = window.surge_return
    retracement = (peak_close - close_val) / (peak_close - base_close)
    if surge_return < surge_min_return or retracement > pullback_max_retracement:
        return _PullbackEvaluation(
            False,
            surge_return=surge_return,
            pullback_days=pullback_days,
            retracement=retracement,
        )

    # 3. Pre-surge 20-day baseline average amount before base_idx
    pre_start = max(0, base_idx - 20)
    pre_amts = [
        amt
        for idx in range(pre_start, base_idx)
        for bar in (by_day.get(days[idx]),)
        if bar is not None and not bar.is_suspended
        for amt in (_finite_pos(bar.amount),)
        if amt is not None
    ]
    if len(pre_amts) < 10:
        return _PullbackEvaluation(
            False,
            surge_return=surge_return,
            pullback_days=pullback_days,
            retracement=retracement,
        )
    pre_surge_avg_20d = sum(pre_amts) / len(pre_amts)

    # 4. Surge phase (t_base, t_peak]: volume expansion & rising-day average amount
    surge_amts: list[float] = []
    surge_up_amts: list[float] = []
    for idx in range(base_idx + 1, peak_idx + 1):
        bar = by_day.get(days[idx])
        if bar is None or bar.is_suspended:
            return _PullbackEvaluation(
                False,
                surge_return=surge_return,
                pullback_days=pullback_days,
                retracement=retracement,
            )
        amt = _finite_pos(bar.amount)
        if amt is None:
            return _PullbackEvaluation(
                False,
                surge_return=surge_return,
                pullback_days=pullback_days,
                retracement=retracement,
            )
        surge_amts.append(amt)
        pct = bar.pct_change
        is_up = False
        if pct is not None and math.isfinite(pct):
            is_up = pct > 0
        else:
            prev_bar = by_day.get(days[idx - 1])
            curr_c = _finite_pos(bar.eff_close)
            prev_c = _finite_pos(prev_bar.eff_close) if prev_bar is not None else None
            is_up = curr_c is not None and prev_c is not None and curr_c > prev_c
        if is_up:
            surge_up_amts.append(amt)

    if not surge_amts or not surge_up_amts:
        return _PullbackEvaluation(
            False,
            surge_return=surge_return,
            pullback_days=pullback_days,
            retracement=retracement,
        )
    surge_avg_amt = sum(surge_amts) / len(surge_amts)
    surge_up_avg_amt = sum(surge_up_amts) / len(surge_up_amts)
    if (
        surge_avg_amt < surge_avg_vol_ratio * pre_surge_avg_20d
        or max(surge_up_amts) < surge_peak_vol_ratio * pre_surge_avg_20d
    ):
        return _PullbackEvaluation(
            False,
            surge_return=surge_return,
            pullback_days=pullback_days,
            retracement=retracement,
        )

    # 5. Pullback phase (t_peak, T]: volume contraction & no high-volume dump day
    pullback_amts: list[float] = []
    for idx in range(peak_idx + 1, t_idx + 1):
        bar = by_day.get(days[idx])
        if bar is None or bar.is_suspended:
            return _PullbackEvaluation(
                False,
                surge_return=surge_return,
                pullback_days=pullback_days,
                retracement=retracement,
            )
        amt = _finite_pos(bar.amount)
        if amt is None:
            return _PullbackEvaluation(
                False,
                surge_return=surge_return,
                pullback_days=pullback_days,
                retracement=retracement,
            )
        pct = bar.pct_change
        if (
            pct is not None
            and math.isfinite(pct)
            and pct <= climax_drop_pct
            and amt >= surge_peak_vol_ratio * pre_surge_avg_20d
        ):
            return _PullbackEvaluation(
                False,
                surge_return=surge_return,
                pullback_days=pullback_days,
                retracement=retracement,
            )
        pullback_amts.append(amt)

    pullback_avg_amt = sum(pullback_amts) / len(pullback_amts)
    pullback_vol_ratio = pullback_avg_amt / surge_up_avg_amt
    today_vol_ratio = today_amt / surge_up_avg_amt
    passed = (
        pullback_vol_ratio <= pullback_max_vol_ratio
        and today_vol_ratio <= pullback_today_max_vol_ratio
    )
    return _PullbackEvaluation(
        passed=passed,
        surge_return=surge_return,
        pullback_days=pullback_days,
        retracement=retracement,
        pullback_vol_ratio=pullback_vol_ratio,
    )


def screen_strong_stocks(
    stock_bars_by_code: Mapping[str, Sequence[StockDailyBar]],
    trading_days: Sequence[date],
    *,
    as_of: date,
    rs_min_percentile: float = 80.0,
    min_listing_bars: int = 60,
    min_liquidity_quantile: float = 0.20,
    amount_window_days: int = 10,
    climax_vol_ratio: float = 2.0,
    climax_drop_pct: float = -0.05,
    surge_lookback_days: int = 5,
    surge_min_return: float = 0.08,
    surge_avg_vol_ratio: float = 1.30,
    surge_peak_vol_ratio: float = 1.50,
    pullback_max_days: int = 5,
    pullback_max_vol_ratio: float = 0.75,
    pullback_today_max_vol_ratio: float = 0.80,
    pullback_max_retracement: float = 0.50,
) -> tuple[dict[str, StockScreenResult], dict[str, Any]]:
    """Run Layer-1 intra-sector strong stock screening across the tradable universe."""
    calendar = list(trading_days)
    if calendar != sorted(set(calendar)) or as_of not in calendar:
        raise ValueError("trading_days must be sorted, unique, and contain as_of")
    days = calendar[: calendar.index(as_of) + 1]
    allowed_days = set(days)

    indexed: dict[str, dict[date, StockDailyBar]] = {}
    for code, series in stock_bars_by_code.items():
        by_day: dict[date, StockDailyBar] = {}
        for bar in series:
            if bar.trade_date not in allowed_days:
                continue
            by_day[bar.trade_date] = enrich_stock_bar(bar)
        indexed[str(code)] = by_day

    # Pass 1: basic tradability & 20-day average amount
    pre_tradable: dict[str, dict[str, Any]] = {}
    excluded_counts = {
        "missing_bar": 0,
        "st_or_delisting": 0,
        "suspended": 0,
        "sub_new_lt_min_bars": 0,
        "missing_liquidity": 0,
        "low_liquidity_bottom_quantile": 0,
    }
    non_tradable_reasons: dict[str, tuple[str, ...]] = {}
    stock_names: dict[str, str] = {}

    for code in sorted(indexed):
        by_day = indexed[code]
        today = by_day.get(as_of)
        name = (today.stock_name if today and today.stock_name else None) or code
        stock_names[code] = name
        if today is None:
            excluded_counts["missing_bar"] += 1
            non_tradable_reasons[code] = ("当日缺少行情",)
            continue
        if today.is_st or is_st_stock(name) or is_delisting_stock(name):
            excluded_counts["st_or_delisting"] += 1
            non_tradable_reasons[code] = ("ST/退市整理剔除",)
            continue
        if today.is_suspended or _finite_pos(today.close) is None or _finite_pos(today.volume) is None:
            excluded_counts["suspended"] += 1
            non_tradable_reasons[code] = ("停牌或无有效成交剔除",)
            continue

        # Listing age check: require >= min_listing_bars trading bars (and list_date age if provided)
        valid_history_count = sum(1 for bar in by_day.values() if _finite_pos(bar.close) is not None)
        if today.list_date is not None:
            calendar_age = sum(1 for day in days if day >= today.list_date)
            listing_age = min(valid_history_count, calendar_age) if len(days) >= min_listing_bars else calendar_age
        else:
            listing_age = valid_history_count
        if listing_age < min_listing_bars:
            excluded_counts["sub_new_lt_min_bars"] += 1
            non_tradable_reasons[code] = (f"上市不足{min_listing_bars}个交易日({listing_age}日)",)
            continue

        # 20-day avg amount
        recent_20 = days[-20:] if len(days) >= 20 else days
        amts = [
            _finite_pos(by_day[d].amount)
            for d in recent_20
            if d in by_day and not by_day[d].is_suspended and _finite_pos(by_day[d].amount) is not None
        ]
        min_liq_days = min(15, len(recent_20))
        if len(amts) < min_liq_days or _finite_pos(today.amount) is None:
            excluded_counts["missing_liquidity"] += 1
            non_tradable_reasons[code] = ("近20日有效成交额样本不足",)
            continue
        avg_amount_20d = sum(amts) / len(amts)
        pre_tradable[code] = {"today": today, "avg_amount_20d": avg_amount_20d}

    liq_values = [item["avg_amount_20d"] for item in pre_tradable.values()]
    liquidity_cutoff = _quantile(liq_values, min_liquidity_quantile) if len(liq_values) >= 2 else None

    tradable_codes: list[str] = []
    for code, item in pre_tradable.items():
        if liquidity_cutoff is not None and item["avg_amount_20d"] < liquidity_cutoff:
            excluded_counts["low_liquidity_bottom_quantile"] += 1
            non_tradable_reasons[code] = (
                f"近20日日均成交额低于全市场后{min_liquidity_quantile * 100:.0f}%阈值",
            )
            continue
        tradable_codes.append(code)

    # Pass 2: Stock RS across tradable universe
    r5_map = {code: _stock_return(indexed[code], days, 5) for code in tradable_codes}
    r10_map = {code: _stock_return(indexed[code], days, 10) for code in tradable_codes}
    p_r5 = percentile_scores(r5_map)
    p_r10 = percentile_scores(r10_map)

    results: dict[str, StockScreenResult] = {}
    for code in sorted(indexed):
        by_day = indexed[code]
        today = by_day.get(as_of)
        name = stock_names[code]
        if code in non_tradable_reasons:
            results[code] = StockScreenResult(
                stock_code=code,
                stock_name=name,
                trade_date=as_of,
                tradable=False,
                passed=False,
                reject_reasons=non_tradable_reasons[code],
                close=today.close if today else None,
                pct_change=today.pct_change if today else None,
                amount=today.amount if today else None,
                avg_amount_20d=pre_tradable[code]["avg_amount_20d"] if code in pre_tradable else None,
                r5=None,
                r10=None,
                stock_rs=None,
                ma10=None,
                prev_ma10=None,
                ma20=None,
                prev_ma20=None,
                trend_passed=False,
                up_day_avg_amount=None,
                down_day_avg_amount=None,
                up_down_amount_ratio=None,
                volume_price_healthy=False,
                high_volume_bearish=False,
            )
            continue

        assert today is not None
        avg_amount_20d = pre_tradable[code]["avg_amount_20d"]
        r5 = r5_map[code]
        r10 = r10_map[code]
        pr5, pr10 = p_r5[code], p_r10[code]
        stock_rs = (0.5 * pr5 + 0.5 * pr10) if (pr5 is not None and pr10 is not None) else None

        ma10 = _stock_ma(by_day, days, 10, end_offset=0)
        prev_ma10 = _stock_ma(by_day, days, 10, end_offset=1)
        ma20 = _stock_ma(by_day, days, 20, end_offset=0)
        prev_ma20 = _stock_ma(by_day, days, 20, end_offset=1)
        close_val = _finite_pos(today.eff_close)
        today_amt = _finite_pos(today.amount)
        trend_passed = (
            close_val is not None
            and ma10 is not None
            and prev_ma10 is not None
            and ma20 is not None
            and prev_ma20 is not None
            and close_val > ma20
            and ma20 > prev_ma20
            and ma10 > prev_ma10
        )
        pb_eval = _evaluate_surge_pullback(
            by_day,
            days,
            close_val=close_val,
            today_amt=today_amt,
            ma20=ma20,
            prev_ma20=prev_ma20,
            surge_lookback_days=surge_lookback_days,
            surge_min_return=surge_min_return,
            surge_avg_vol_ratio=surge_avg_vol_ratio,
            surge_peak_vol_ratio=surge_peak_vol_ratio,
            pullback_max_days=pullback_max_days,
            pullback_max_vol_ratio=pullback_max_vol_ratio,
            pullback_today_max_vol_ratio=pullback_today_max_vol_ratio,
            pullback_max_retracement=pullback_max_retracement,
            climax_drop_pct=climax_drop_pct,
        )
        pullback_passed = pb_eval.passed
        structure_passed = trend_passed or pullback_passed
        if trend_passed and pullback_passed:
            pattern_type = "uptrend_pullback"
        elif trend_passed:
            pattern_type = "uptrend"
        elif pullback_passed:
            pattern_type = "surge_pullback"
        else:
            pattern_type = "none"
        pattern_label = PATTERN_LABELS[pattern_type]

        # Volume-price supply/demand health over trailing amount_window_days
        win_days = days[-amount_window_days:] if len(days) >= amount_window_days else []
        up_amts: list[float] = []
        down_amts: list[float] = []
        for day in win_days:
            bar = by_day.get(day)
            if bar is None or bar.is_suspended:
                continue
            amt = _finite_pos(bar.amount)
            pct = bar.pct_change
            if amt is None or pct is None or not math.isfinite(pct):
                continue
            if pct > 0:
                up_amts.append(amt)
            elif pct < 0:
                down_amts.append(amt)
        up_avg = sum(up_amts) / len(up_amts) if up_amts else None
        down_avg = sum(down_amts) / len(down_amts) if down_amts else None
        if up_avg is not None and down_avg is not None and down_avg > 0:
            up_down_ratio: float | None = up_avg / down_avg
            supply_demand_ok = up_avg > down_avg
        elif up_avg is not None and not down_amts:
            up_down_ratio = None
            supply_demand_ok = True
        else:
            up_down_ratio = None
            supply_demand_ok = False

        # Climax distribution bar check: sharp bearish drop on >= 2x prior 5d avg amount
        prior5_days = days[-6:-1] if len(days) >= 6 else []
        prior5_amts = [
            _finite_pos(by_day[d].amount)
            for d in prior5_days
            if d in by_day and not by_day[d].is_suspended and _finite_pos(by_day[d].amount) is not None
        ]
        prior5_avg = sum(prior5_amts) / len(prior5_amts) if len(prior5_amts) == 5 else None
        open_val = _finite_pos(today.eff_open)
        high_volume_bearish = bool(
            prior5_avg is not None
            and today_amt is not None
            and today.pct_change is not None
            and open_val is not None
            and close_val is not None
            and today.pct_change <= climax_drop_pct
            and close_val < open_val
            and today_amt >= climax_vol_ratio * prior5_avg
        )

        volume_price_healthy = supply_demand_ok and not high_volume_bearish
        rejects: list[str] = []
        if stock_rs is None:
            rejects.append("个股RS缺失")
        elif stock_rs < rs_min_percentile:
            rejects.append(f"个股RS({stock_rs:.1f})<{rs_min_percentile:.0f}")
        if not structure_passed:
            rejects.append("未满足上涨趋势或先放量上涨后缩量回踩形态")
        if not supply_demand_ok:
            rejects.append("近10日上涨日均成交额未大于下跌日均成交额")
        if high_volume_bearish:
            rejects.append("当日出现高位放巨量长阴派发信号")

        results[code] = StockScreenResult(
            stock_code=code,
            stock_name=name,
            trade_date=as_of,
            tradable=True,
            passed=not rejects,
            reject_reasons=tuple(rejects),
            close=close_val,
            pct_change=today.pct_change,
            amount=today_amt,
            avg_amount_20d=avg_amount_20d,
            r5=r5,
            r10=r10,
            stock_rs=stock_rs,
            ma10=ma10,
            prev_ma10=prev_ma10,
            ma20=ma20,
            prev_ma20=prev_ma20,
            trend_passed=trend_passed,
            pullback_passed=pullback_passed,
            structure_passed=structure_passed,
            pattern_type=pattern_type,
            pattern_label=pattern_label,
            surge_return=pb_eval.surge_return if pullback_passed else None,
            pullback_days=pb_eval.pullback_days if pullback_passed else None,
            pullback_retracement=pb_eval.retracement if pullback_passed else None,
            pullback_vol_ratio=pb_eval.pullback_vol_ratio if pullback_passed else None,
            up_day_avg_amount=up_avg,
            down_day_avg_amount=down_avg,
            up_down_amount_ratio=up_down_ratio,
            volume_price_healthy=volume_price_healthy,
            high_volume_bearish=high_volume_bearish,
        )

    diagnostics = {
        "total_stocks": len(indexed),
        "tradable_count": len(tradable_codes),
        "liquidity_cutoff_20d_amount": liquidity_cutoff,
        "excluded_counts": excluded_counts,
        "layer1_passed_count": sum(1 for r in results.values() if r.passed),
        "pattern_counts": {
            "uptrend": sum(1 for r in results.values() if r.passed and r.pattern_type == "uptrend"),
            "surge_pullback": sum(
                1 for r in results.values() if r.passed and r.pattern_type == "surge_pullback"
            ),
            "uptrend_pullback": sum(
                1 for r in results.values() if r.passed and r.pattern_type == "uptrend_pullback"
            ),
        },
    }
    return results, diagnostics


def _build_lifecycles_for_group(
    sectors: Sequence[SectorSeries],
    benchmark: Sequence[BenchmarkDaily],
    trading_days: Sequence[date],
    *,
    as_of: date,
    history_days: int = 20,
    confirmation_days: int = 2,
) -> dict[str, SectorLifecycle]:
    if not sectors or not benchmark:
        return {}
    calendar = list(trading_days)
    end_idx = calendar.index(as_of)
    # Require 23 days before scoring each lifecycle day; fall back to available days >= 11
    start_idx = max(0, end_idx - history_days + 1)
    target_days = calendar[start_idx: end_idx + 1]
    per_sector_obs: dict[str, list[StageObservation]] = {s.sector_id: [] for s in sectors}
    meta = {s.sector_id: (s.source, s.sector_type, s.sector_name) for s in sectors}

    for day in target_days:
        day_scores = score_hotspots(
            sectors,
            benchmark,
            calendar,
            as_of=day,
            model_version="light_v1",
        )
        by_id = {sc.sector_id: sc for sc in day_scores}
        for sid in per_sector_obs:
            sc = by_id.get(sid)
            if sc is None:
                per_sector_obs[sid].append(StageObservation(day, "未知", data_available=False))
            else:
                per_sector_obs[sid].append(
                    StageObservation(
                        trade_date=day,
                        raw_signal=sc.stage,
                        raw_reasons=sc.stage_reasons,
                        score=sc.total_score,
                        current_rank=sc.current_rank,
                        data_available=sc.current_rank is not None,
                    )
                )

    result: dict[str, SectorLifecycle] = {}
    for sid, obs in per_sector_obs.items():
        source, sector_type, sector_name = meta[sid]
        points = confirm_lifecycle(obs, confirmation_days=confirmation_days)
        result[sid] = SectorLifecycle(
            source=source,
            sector_type=sector_type,
            sector_id=sid,
            sector_name=sector_name,
            history=tuple(points),
        )
    return result


def _populate_snapshot_capture(
    capture: dict[str, Any],
    *,
    trade_date: date,
    trading_days: Sequence[date],
    source: str,
    report_status: str,
    pit_status: str,
    minimum_history: int,
    concept_members: Mapping[str, Sequence[str]],
    industry_members: Mapping[str, Sequence[str]],
    stock_bars: Mapping[str, Sequence[StockDailyBar]],
    concept_breadth: Mapping[str, SectorBreadth],
    industry_breadth: Mapping[str, SectorBreadth],
    stock_screens: Mapping[str, StockScreenResult],
    stock_resonance: Mapping[str, Any],
    ranked_pool: Sequence[tuple[Any, StockScreenResult]],
    maximum_candidates: int,
) -> None:
    """Freeze the complete M3-A universe without affecting report generation."""
    capture_reasons: list[str] = []
    if report_status != "close":
        capture_reasons.append("report_status_not_close")
    if pit_status != "pit_exact":
        capture_reasons.append("pit_status_not_exact")
    if not concept_members or not industry_members:
        capture_reasons.append("members_missing")
    if len([day for day in trading_days if day <= trade_date]) < minimum_history:
        capture_reasons.append("stock_history_not_warmed_up")
    if set(concept_members) - set(concept_breadth):
        capture_reasons.append("concept_breadth_incomplete")
    if set(industry_members) - set(industry_breadth):
        capture_reasons.append("industry_breadth_incomplete")
    breadth_rows = [*concept_breadth.values(), *industry_breadth.values()]
    if not breadth_rows:
        capture_reasons.append("breadth_missing")
    elif any(
        item.source != source
        or item.trade_date != trade_date
        or item.pit_status != "pit_exact"
        for item in breadth_rows
    ):
        capture_reasons.append("breadth_source_or_pit_mismatch")

    concept_codes = {
        str(code) for members in concept_members.values() for code in members
    }
    industry_codes = {
        str(code) for members in industry_members.values() for code in members
    }
    universe = sorted(concept_codes | industry_codes | set(stock_bars))
    pool_rank = {
        resonance.stock_code: rank
        for rank, (resonance, _screen) in enumerate(ranked_pool, 1)
    }
    displayed = {
        resonance.stock_code for resonance, _screen in ranked_pool[:maximum_candidates]
    }

    rows: list[dict[str, Any]] = []
    for code in universe:
        screen = stock_screens.get(code)
        resonance = stock_resonance.get(code)
        series = stock_bars.get(code, ())
        today = next((bar for bar in reversed(series) if bar.trade_date == trade_date), None)
        membership_source = []
        if code in concept_codes:
            membership_source.append("concept")
        if code in industry_codes:
            membership_source.append("industry")
        if code in stock_bars:
            membership_source.append("stock_bars")
        rows.append({
            "stock_code": code,
            "tradable": screen.tradable if screen is not None else False,
            "passed": screen.passed if screen is not None else False,
            "pattern": screen.pattern_type if screen is not None else "unknown",
            "quadrant": resonance.quadrant if resonance is not None else "unknown",
            "pool_rank": pool_rank.get(code),
            "displayed": code in displayed,
            "cluster_id": resonance.cluster_id if resonance is not None else None,
            "composite_score": (
                round(resonance.composite_score, 2)
                if resonance is not None and resonance.composite_score is not None
                else None
            ),
            "details": {
                "membership_source": membership_source,
                "raw_state": {
                    "has_today_bar": today is not None,
                    "is_suspended": (
                        bool(
                            today.is_suspended
                            or _finite_pos(today.close) is None
                            or _finite_pos(today.volume) is None
                        )
                        if today is not None
                        else None
                    ),
                    "declared_suspended": today.is_suspended if today is not None else None,
                    "is_st": today.is_st if today is not None else None,
                    "qfq_available": today.qfq_close is not None if today is not None else None,
                },
                "screen": screen.to_dict() if screen is not None else None,
                "resonance": resonance.to_dict() if resonance is not None else None,
            },
        })

    capture.clear()
    capture.update({
        "eligible": not capture_reasons,
        "reason": ",".join(capture_reasons) if capture_reasons else None,
        "trade_date": trade_date.isoformat(),
        "source": source,
        "pit_status": pit_status,
        "report_status": report_status,
        "rows": rows,
    })


def build_dual_sector_selection(
    *,
    trade_date: date,
    trading_days: Sequence[date],
    concept_series: Sequence[SectorSeries],
    industry_series: Sequence[SectorSeries],
    benchmark: Sequence[BenchmarkDaily],
    concept_members: Mapping[str, Sequence[str]] | None = None,
    industry_members: Mapping[str, Sequence[str]] | None = None,
    stock_bars_by_code: Mapping[str, Sequence[StockDailyBar]] | None = None,
    concept_breadth: Mapping[str, SectorBreadth] | None = None,
    industry_breadth: Mapping[str, SectorBreadth] | None = None,
    concept_lifecycles: Mapping[str, SectorLifecycle] | None = None,
    industry_lifecycles: Mapping[str, SectorLifecycle] | None = None,
    config: Config | None = None,
    pit_status: str = "pit_exact",
    known_at: datetime | None = None,
    report_status: str = "close",
    allow_intraday: bool = False,
    intraday_meta: Mapping[str, Any] | None = None,
    concept_model: ConceptModelVersion | None = None,
    industry_model: IndustryModelVersion | None = None,
    source: str = "tdx",
    snapshot_capture: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run the full M1+M2 dual-sector resonance & Layer-1 strong stock selection pipeline.

    Close-only by default; intraday runs require explicit allow_intraday=True so
    unconfirmed intraday snapshots are never silently treated as closing signals.
    """
    if report_status not in ("close", "intraday"):
        raise ValueError(f"report_status 必须为 'close' 或 'intraday'，收到: {report_status}")
    if report_status == "intraday" and not allow_intraday:
        raise ValueError("双板块共振选股仅支持盘后收盘口径（report_status='close'），盘中必须隔离或显式启用 allow_intraday")
    cfg = config or Config()
    calendar = sorted(set(trading_days))
    if trade_date not in calendar:
        raise ValueError(f"{trade_date.isoformat()} 不在给定交易日历中")

    c_members = concept_members or {}
    i_members = industry_members or {}
    stocks_map = stock_bars_by_code or {}

    # Compute M1 real breadth automatically when stock bars + PIT members are supplied
    if concept_breadth is None and c_members and stocks_map:
        c_breadth_list = compute_sector_breadth(
            source,
            "concept",
            c_members,
            stocks_map,
            calendar,
            as_of=trade_date,
            pit_status=pit_status,
        )
        concept_breadth = {item.sector_id: item for item in c_breadth_list}
    if industry_breadth is None and i_members and stocks_map:
        i_breadth_list = compute_sector_breadth(
            source,
            "industry",
            i_members,
            stocks_map,
            calendar,
            as_of=trade_date,
            pit_status=pit_status,
        )
        industry_breadth = {item.sector_id: item for item in i_breadth_list}

    resolved_concept_model: ConceptModelVersion = concept_model or (
        "concept_heat_v1" if concept_breadth else "concept_light_v1"
    )
    resolved_industry_model: IndustryModelVersion = industry_model or (
        "industry_strength_v1" if industry_breadth else "industry_light_v1"
    )

    concept_scores = score_concept_heat(
        concept_series,
        benchmark,
        calendar,
        as_of=trade_date,
        breadth_by_sector=concept_breadth,
        model_version=resolved_concept_model,
        breadth_coverage_threshold=cfg.breadth_coverage_threshold,
        top_n=cfg.concept_top_n,
        persistence_min_count=cfg.concept_persistence_min_count,
        require_positive_r5_excess=cfg.concept_require_positive_r5_excess,
        min_up_ratio=cfg.weight_distortion_min_up_ratio,
        min_median_pct_change=cfg.weight_distortion_min_median_pct,
        min_vol_up_ratio=cfg.weight_distortion_min_vol_up_ratio,
    )
    industry_scores = score_industry_strength(
        industry_series,
        benchmark,
        calendar,
        as_of=trade_date,
        breadth_by_sector=industry_breadth,
        model_version=resolved_industry_model,
        breadth_coverage_threshold=cfg.breadth_coverage_threshold,
        top_ratio=cfg.industry_top_ratio,
        min_up_ratio=cfg.weight_distortion_min_up_ratio,
        min_median_pct_change=cfg.weight_distortion_min_median_pct,
        min_vol_up_ratio=cfg.weight_distortion_min_vol_up_ratio,
    )

    concept_series_by_id = {s.sector_id: s for s in concept_series}
    clustering = cluster_concepts(
        concept_scores,
        c_members,
        series_by_id=concept_series_by_id,
        trading_days=calendar,
        as_of=trade_date,
        cluster_threshold=cfg.jaccard_cluster_threshold,
        linked_threshold=cfg.jaccard_linked_threshold,
        corr_window=cfg.cluster_corr_window_days,
    )

    # Lifecycle stages (reusing existing lifecycle.py state machine)
    if concept_lifecycles is None:
        concept_lifecycles = _build_lifecycles_for_group(
            concept_series,
            benchmark,
            calendar,
            as_of=trade_date,
            history_days=cfg.lifecycle_history_days,
            confirmation_days=cfg.lifecycle_confirmation_days,
        )
    if industry_lifecycles is None:
        industry_lifecycles = _build_lifecycles_for_group(
            industry_series,
            benchmark,
            calendar,
            as_of=trade_date,
            history_days=cfg.lifecycle_history_days,
            confirmation_days=cfg.lifecycle_confirmation_days,
        )

    resonance: ResonanceResult = evaluate_dual_resonance(
        trade_date=trade_date,
        concept_scores=concept_scores,
        clustering=clustering,
        industry_scores=industry_scores,
        concept_members_by_sector=c_members,
        industry_members_by_sector=i_members,
        concept_lifecycles=concept_lifecycles,
        industry_lifecycles=industry_lifecycles,
        concept_series_by_id=concept_series_by_id,
        trading_days=calendar,
        concept_top_n=cfg.concept_top_n,
        concept_weight=cfg.composite_concept_weight,
        industry_weight=cfg.composite_industry_weight,
        pit_status=pit_status,
    )

    stock_screens: dict[str, StockScreenResult] = {}
    stock_diagnostics: dict[str, Any] = {
        "total_stocks": 0,
        "tradable_count": 0,
        "liquidity_cutoff_20d_amount": None,
        "excluded_counts": {},
        "layer1_passed_count": 0,
    }
    if stocks_map:
        stock_screens, stock_diagnostics = screen_strong_stocks(
            stocks_map,
            calendar,
            as_of=trade_date,
            rs_min_percentile=cfg.stock_rs_min_percentile,
            min_listing_bars=cfg.stock_min_listing_bars,
            min_liquidity_quantile=cfg.stock_min_liquidity_quantile,
            amount_window_days=cfg.stock_amount_window_days,
            climax_vol_ratio=cfg.stock_climax_vol_ratio,
            climax_drop_pct=cfg.stock_climax_drop_pct,
            surge_lookback_days=cfg.stock_surge_lookback_days,
            surge_min_return=cfg.stock_surge_min_return,
            surge_avg_vol_ratio=cfg.stock_surge_avg_vol_ratio,
            surge_peak_vol_ratio=cfg.stock_surge_peak_vol_ratio,
            pullback_max_days=cfg.stock_pullback_max_days,
            pullback_max_vol_ratio=cfg.stock_pullback_max_vol_ratio,
            pullback_today_max_vol_ratio=cfg.stock_pullback_today_max_vol_ratio,
            pullback_max_retracement=cfg.stock_pullback_max_retracement,
        )

    # Assemble ranked Layer-1 candidate observation pools.  The strict pool keeps
    # the dual-sector contract; the independent pool exposes strong stocks that
    # passed Layer 1 but did not qualify for dual resonance.
    candidate_rows: list[dict[str, Any]] = []
    independent_candidate_rows: list[dict[str, Any]] = []
    resonance_pool_rows: list[tuple[StockResonance, StockScreenResult]] = []
    independent_pool_rows: list[tuple[StockResonance, StockScreenResult]] = []
    for code, res in resonance.stocks.items():
        scr = stock_screens.get(code)
        if scr is None or not scr.passed:
            continue
        if res.quadrant == "dual_resonance":
            if res.lifecycle_window not in AVOID_WINDOWS:
                resonance_pool_rows.append((res, scr))
        else:
            independent_pool_rows.append((res, scr))

    resonance_pool_rows.sort(
        key=lambda pair: (
            WINDOW_PRIORITY.get(pair[0].lifecycle_window, 9),
            pair[0].composite_score is None,
            -(pair[0].composite_score if pair[0].composite_score is not None else -1e9),
            -(pair[1].stock_rs if pair[1].stock_rs is not None else -1e9),
            pair[0].stock_code,
        )
    )

    independent_pool_rows.sort(
        key=lambda pair: (
            pair[1].stock_rs is None,
            -(pair[1].stock_rs if pair[1].stock_rs is not None else -1e9),
            -(pair[1].r5 if pair[1].r5 is not None else -1e9),
            pair[0].stock_code,
        )
    )

    def _candidate_row(
        rank_idx: int,
        res: StockResonance,
        scr: StockScreenResult,
        *,
        pool_type: str,
    ) -> dict[str, Any]:
        return {
            "rank": rank_idx,
            "pool_type": pool_type,
            "stock_code": res.stock_code,
            "stock_name": scr.stock_name,
            "quadrant": res.quadrant,
            "quadrant_label": res.quadrant_label,
            "composite_score": round(res.composite_score, 2) if res.composite_score is not None else None,
            "concept_score": round(res.concept_score, 2) if res.concept_score is not None else None,
            "industry_score": round(res.industry_score, 2) if res.industry_score is not None else None,
            "cluster_id": res.cluster_id,
            "cluster_rank": res.cluster_rank,
            "cluster_name": res.cluster_name,
            "matched_concept_names": list(res.matched_concept_names),
            "linked_concept_names": list(res.linked_concept_names),
            "industry_id": res.industry_id,
            "industry_name": res.industry_name,
            "industry_rank": res.industry_rank,
            "concept_stage": res.concept_stage,
            "industry_stage": res.industry_stage,
            "lifecycle_window": res.lifecycle_window,
            "lifecycle_window_label": res.lifecycle_window_label,
            "lifecycle_notes": list(res.lifecycle_notes),
            "close": scr.close,
            "pct_change": scr.pct_change,
            "r5": scr.r5,
            "r10": scr.r10,
            "stock_rs": round(scr.stock_rs, 2) if scr.stock_rs is not None else None,
            "ma10": round(scr.ma10, 4) if scr.ma10 is not None else None,
            "ma20": round(scr.ma20, 4) if scr.ma20 is not None else None,
            "pattern_type": scr.pattern_type,
            "pattern_label": scr.pattern_label,
            "surge_return": round(scr.surge_return, 4) if scr.surge_return is not None else None,
            "pullback_days": scr.pullback_days,
            "pullback_retracement": (
                round(scr.pullback_retracement, 4)
                if scr.pullback_retracement is not None
                else None
            ),
            "pullback_vol_ratio": (
                round(scr.pullback_vol_ratio, 3)
                if scr.pullback_vol_ratio is not None
                else None
            ),
            "up_down_amount_ratio": (
                round(scr.up_down_amount_ratio, 3)
                if scr.up_down_amount_ratio is not None
                else None
            ),
            "pit_status": res.pit_status,
        }

    for rank_idx, (res, scr) in enumerate(resonance_pool_rows[: cfg.stock_max_candidates], 1):
        candidate_rows.append(_candidate_row(rank_idx, res, scr, pool_type="dual_resonance"))

    for rank_idx, (res, scr) in enumerate(independent_pool_rows[: cfg.stock_max_candidates], 1):
        independent_candidate_rows.append(
            _candidate_row(rank_idx, res, scr, pool_type="independent_strength")
        )

    # Attach lifecycle stage onto top concept clusters for reporting
    top_clusters_out: list[dict[str, Any]] = []
    for cl in clustering.clusters[: cfg.concept_top_n]:
        lc = concept_lifecycles.get(cl.representative_id)
        stage = lc.latest.confirmed_stage if lc and lc.latest else "未知"
        item = cl.to_dict()
        item["confirmed_stage"] = stage
        top_clusters_out.append(item)

    industry_leaders_out: list[dict[str, Any]] = []
    for ind in industry_scores:
        if not ind.in_top_pool:
            continue
        lc = industry_lifecycles.get(ind.sector_id)
        stage = lc.latest.confirmed_stage if lc and lc.latest else "未知"
        item = ind.to_dict()
        item["confirmed_stage"] = stage
        industry_leaders_out.append(item)

    qualifying_cluster_count = sum(
        cl.cluster_rank is not None
        and cl.cluster_rank <= cfg.concept_top_n
        and cl.persistence_passed
        and cl.weight_distorted is not True
        for cl in clustering.clusters
    )
    qualifying_industry_count = sum(
        ind.in_top_pool and ind.weight_distorted is not True
        for ind in industry_scores
    )
    if resonance.quadrant_counts.get("dual_resonance", 0) > 0:
        resonance_empty_reason = None
    elif qualifying_cluster_count == 0:
        resonance_empty_reason = (
            f"概念侧没有同时通过 Top{cfg.concept_top_n}、持续性与权重失真过滤的热点簇，"
            "因此没有形成双板块共振。"
        )
    elif qualifying_industry_count == 0:
        resonance_empty_reason = "行业侧没有通过 Top30% 与权重失真过滤的强势行业，因此没有形成双板块共振。"
    else:
        resonance_empty_reason = "概念强势簇与行业强势板块均存在，但其成分股没有交集，因此没有形成双板块共振。"

    distorted_sectors = [
        {
            "sector_type": sc.sector_type,
            "sector_id": sc.sector_id,
            "sector_name": sc.sector_name,
            "rank": sc.rank,
            "total_score": sc.total_score,
            "up_ratio": sc.up_ratio,
            "median_pct_change": sc.median_pct_change,
            "vol_up_ratio": sc.vol_up_ratio,
            "distortion_reasons": list(sc.distortion_reasons),
        }
        for sc in (*concept_scores, *industry_scores)
        if sc.weight_distorted is True
    ]

    effective_known_at = known_at.astimezone(SHANGHAI).isoformat() if known_at else None
    replay_warning = (
        "当前使用历史静态成分股回放（static_members_replay），存在成分股前视偏差，仅限研究观察，不得作为策略有效证据。"
        if pit_status == "static_members_replay"
        else None
    )

    ic_check = validate_index_constituent_consistency(
        concept_series,
        industry_series,
        c_members,
        i_members,
        stocks_map,
        as_of=trade_date,
        report_status=report_status,
        config=cfg,
    )
    sector_latest = max(
        (b.trade_date for s in (*concept_series, *industry_series) for b in s.daily),
        default=None,
    )
    benchmark_latest = max((b.trade_date for b in benchmark), default=None)
    stock_latest = (
        max((b.trade_date for bars in stocks_map.values() for b in bars), default=None)
        if stocks_map
        else None
    )
    date_check = validate_date_alignment(
        target_date=trade_date,
        report_status=report_status,
        benchmark_latest_date=benchmark_latest,
        sector_latest_date=sector_latest,
        stock_latest_date=stock_latest,
        intraday_meta=intraday_meta,
    )

    if snapshot_capture is not None:
        try:
            _populate_snapshot_capture(
                snapshot_capture,
                trade_date=trade_date,
                trading_days=calendar,
                source=source,
                report_status=report_status,
                pit_status=pit_status,
                minimum_history=cfg.stock_min_listing_bars,
                concept_members=c_members,
                industry_members=i_members,
                stock_bars=stocks_map,
                concept_breadth=concept_breadth or {},
                industry_breadth=industry_breadth or {},
                stock_screens=stock_screens,
                stock_resonance=resonance.stocks,
                ranked_pool=resonance_pool_rows,
                maximum_candidates=cfg.stock_max_candidates,
            )
        except Exception as exc:
            # Snapshot tracking is supplementary.  A malformed capture must not
            # suppress an otherwise valid rotation report.
            snapshot_capture.clear()
            snapshot_capture.update({
                "eligible": False,
                "reason": f"capture_failed:{type(exc).__name__}",
                "trade_date": trade_date.isoformat(),
                "source": source,
                "pit_status": pit_status,
                "report_status": report_status,
                "rows": [],
            })

    payload_out: dict[str, Any] = {
        "schema_version": 1,
        "trade_date": trade_date.isoformat(),
        "known_at": effective_known_at,
        "report_status": report_status,
        "pit_status": pit_status,
        "replay_warning": replay_warning,
        "readiness_note": None,
        "research_status": "盘中实时观察" if report_status == "intraday" else "研究观察",
        "research_note": (
            "盘中未收盘实时快照（成交额按已开盘分钟数折算全天口径，板块成分股复用最近收盘快照），"
            "仅作盘中情绪与主线跟踪，绝不写入正式数据库，不构成买卖建议。"
            if report_status == "intraday"
            else (
                "双板块共振权重（概念60%/行业40%）与因子阈值为 V1 初始假设，"
                "未经 M3 独立留出期 V0–V5 消融回测验证前，维持研究观察标签；"
                "本列表仅做选股范围过滤，不构成买卖建议。"
            )
        ),
        "models": {
            "concept_model": resolved_concept_model,
            "industry_model": resolved_industry_model,
        },
        "parameters": cfg.selection_parameters(),
        "clustering": {
            "status": clustering.status,
            "cluster_threshold": clustering.cluster_threshold,
            "linked_threshold": clustering.linked_threshold,
            "cluster_count": len(clustering.clusters),
            "note": clustering.note,
        },
        "resonance_summary": resonance.to_dict(),
        "stock_screen_diagnostics": stock_diagnostics,
        "summary": {
            "concept_scored_count": sum(sc.total_score is not None for sc in concept_scores),
            "industry_scored_count": sum(sc.total_score is not None for sc in industry_scores),
            "dedup_cluster_count": len(clustering.clusters),
            "industry_leader_count": len(industry_leaders_out),
            "weight_distorted_count": len(distorted_sectors),
            "dual_resonance_stock_count": resonance.quadrant_counts.get("dual_resonance", 0),
            "candidate_stock_count": len(candidate_rows),
            "independent_candidate_stock_count": len(independent_candidate_rows),
            "qualifying_concept_cluster_count": qualifying_cluster_count,
            "qualifying_industry_count": qualifying_industry_count,
            "quadrant_labels": dict(QUADRANT_LABELS),
        },
        "concept_leaders": [sc.to_dict() for sc in concept_scores[: cfg.concept_top_n]],
        "concept_clusters": top_clusters_out,
        "industry_leaders": industry_leaders_out,
        "weight_distorted_sectors": distorted_sectors,
        "candidate_stocks": candidate_rows,
        "independent_candidate_stocks": independent_candidate_rows,
        "resonance_empty_reason": resonance_empty_reason,
        "validation_checks": {
            "index_constituent_consistency": ic_check,
            "date_alignment": date_check,
        },
    }
    if intraday_meta is not None:
        payload_out["intraday_meta"] = dict(intraday_meta)
    return payload_out


def load_selection_json(
    path: Any,
    *,
    max_trade_date: date | None = None,
    allow_intraday: bool = False,
) -> dict[str, Any]:
    """Load and validate an M2 selection JSON payload."""
    import json
    from pathlib import Path

    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    allowed_statuses = {"close", "intraday"} if allow_intraday else {"close"}
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != 1
        or payload.get("report_status") not in allowed_statuses
        or not payload.get("trade_date")
    ):
        raise ValueError("选股 JSON 必须为 schema_version=1 且 report_status='close' 的已确认收盘结果")
    trade_day = date.fromisoformat(str(payload["trade_date"]))
    if max_trade_date is not None and trade_day > max_trade_date:
        raise ValueError(
            f"选股 JSON 日期 {trade_day.isoformat()} 晚于允许的收盘基准日 {max_trade_date.isoformat()}"
        )
    return payload


def _readiness_only_payload(
    *,
    trade_date: date | None,
    pit_status: str,
    readiness_note: str,
    cfg: Config,
    known_at: datetime | None = None,
    report_status: str = "close",
    intraday_meta: Mapping[str, Any] | None = None,
    close_baseline: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "schema_version": 1,
        "trade_date": trade_date.isoformat() if trade_date else None,
        "known_at": known_at.astimezone(SHANGHAI).isoformat() if known_at else None,
        "report_status": report_status,
        "pit_status": pit_status,
        "replay_warning": None,
        "readiness_note": readiness_note,
        "research_status": "盘中实时观察" if report_status == "intraday" else "研究观察",
        "research_note": (
            "双板块共振权重（概念60%/行业40%）与因子阈值为 V1 初始假设，"
            "未经 M3 独立留出期 V0–V5 消融回测验证前，维持研究观察标签；"
            "本列表仅做选股范围过滤，不构成买卖建议。"
        ),
        "models": {
            "concept_model": "unscored_pending_data",
            "industry_model": "unscored_pending_data",
        },
        "parameters": cfg.selection_parameters(),
        "clustering": {
            "status": "clustering_unavailable",
            "cluster_threshold": cfg.jaccard_cluster_threshold,
            "linked_threshold": cfg.jaccard_linked_threshold,
            "cluster_count": 0,
            "note": readiness_note,
        },
        "resonance_summary": {
            "trade_date": trade_date.isoformat() if trade_date else None,
            "market_climax_ratio": None,
            "market_overheated": False,
            "quadrant_counts": {key: 0 for key in QUADRANT_LABELS},
            "window_counts": {},
            "pit_status": pit_status,
        },
        "stock_screen_diagnostics": {
            "total_stocks": 0,
            "tradable_count": 0,
            "liquidity_cutoff_20d_amount": None,
            "excluded_counts": {},
            "layer1_passed_count": 0,
        },
        "summary": {
            "concept_scored_count": 0,
            "industry_scored_count": 0,
            "dedup_cluster_count": 0,
            "industry_leader_count": 0,
            "weight_distorted_count": 0,
            "dual_resonance_stock_count": 0,
            "candidate_stock_count": 0,
            "quadrant_labels": dict(QUADRANT_LABELS),
        },
        "concept_leaders": [],
        "concept_clusters": [],
        "industry_leaders": [],
        "weight_distorted_sectors": [],
        "candidate_stocks": [],
    }
    if intraday_meta is not None:
        out["intraday_meta"] = dict(intraday_meta)
    if close_baseline is not None:
        out["close_baseline"] = dict(close_baseline)
    return out


def resolve_selection_for_report(
    raw_dir: Any | None,
    trading_days: Sequence[date],
    *,
    as_of: date,
    report_status: str = "close",
    selection_path: Any | None = None,
    close_selection_path: Any | None = None,
    db_path: Any | None = None,
    benchmark_path: Any | None = None,
    allow_static_members_replay: bool = False,
    known_at: datetime | None = None,
    config: Config | None = None,
    source: str = "tdx",
    intraday_fetcher: Any | None = None,
    benchmark_code: str = "000300",
    benchmark_market: int = 1,
    preloaded_close_series: Mapping[str, list[SectorSeries]] | None = None,
    preloaded_live_series: Mapping[str, list[SectorSeries]] | None = None,
    snapshot_capture: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build or load dual-sector selection payload for HTML report embedding.

    - report_status == 'close': strictly confirmed close-of-day PIT computation.
    - report_status == 'intraday': synthesizes live intraday selection in memory
      (with full-day amount projection and T-1 lifecycle anchoring) AND attaches
      yesterday's confirmed close payload under `close_baseline` for pill-tab comparison.
    """
    from pathlib import Path
    from .hotspots import load_benchmark_csv, load_tdx_probe_series

    cfg = config or Config()
    if snapshot_capture is not None:
        snapshot_capture.clear()
        snapshot_capture.update({
            "eligible": False,
            "reason": "selection_not_built_from_close_inputs",
            "rows": [],
        })
    calendar = sorted(set(trading_days))
    close_day = (
        as_of
        if report_status == "close" and as_of in calendar
        else max((d for d in calendar if d < as_of), default=None)
    )

    if selection_path is not None and Path(selection_path).is_file():
        max_day = as_of if report_status == "intraday" else close_day
        return load_selection_json(
            selection_path,
            max_trade_date=max_day,
            allow_intraday=(report_status == "intraday"),
        )

    # Load preserved close baseline when running intraday, if available
    preserved_close: dict[str, Any] | None = None
    if report_status == "intraday" and close_selection_path is not None and Path(close_selection_path).is_file():
        try:
            candidate_close = load_selection_json(close_selection_path, max_trade_date=close_day)
            if close_day is None or candidate_close.get("trade_date") <= close_day.isoformat():
                preserved_close = candidate_close
        except (OSError, ValueError, KeyError):
            preserved_close = None

    if close_day is None:
        return _readiness_only_payload(
            trade_date=as_of if report_status == "intraday" else None,
            pit_status="insufficient_history",
            readiness_note="交易日历缺少已收盘交易日，暂无法生成双板块共振选股池。",
            cfg=cfg,
            known_at=known_at,
            report_status=report_status,
            close_baseline=preserved_close,
        )

    close_calendar = [d for d in calendar if d <= close_day]
    if len(close_calendar) < 23:
        return _readiness_only_payload(
            trade_date=as_of if report_status == "intraday" else close_day,
            pit_status="insufficient_history",
            readiness_note=f"截至 {close_day.isoformat()} 仅 {len(close_calendar)} 个交易日（至少需要 23 个交易日），暂无法生成双板块共振选股池。",
            cfg=cfg,
            known_at=known_at,
            report_status=report_status,
            close_baseline=preserved_close,
        )

    resolved_db = Path(db_path) if db_path is not None else Path(cfg.db_path)
    c_members: dict[str, list[str]] = {}
    i_members: dict[str, list[str]] = {}
    stock_bars: dict[str, list[StockDailyBar]] = {}
    pit_status = "missing_pit_members"

    if resolved_db.is_file():
        from ..cli import _df_to_members_map, _df_to_stock_bars
        from ..storage.repository import SectorRepository

        repo = SectorRepository(resolved_db, read_only=True)
        try:
            c_df, c_pit = repo.sector_members_on_date(
                source, "concept", close_day, as_of=known_at,
                allow_static_members_replay=allow_static_members_replay,
            )
            i_df, i_pit = repo.sector_members_on_date(
                source, "industry", close_day, as_of=known_at,
                allow_static_members_replay=allow_static_members_replay,
            )
            if c_pit != "missing_pit_members" and i_pit != "missing_pit_members":
                c_members = _df_to_members_map(c_df)
                i_members = _df_to_members_map(i_df)
                pit_status = (
                    "static_members_replay"
                    if "static_members_replay" in (c_pit, i_pit)
                    else "pit_exact"
                )
                stock_window = close_calendar[-max(cfg.stock_min_listing_bars, 65):]
                stock_df = repo.stock_daily_history(source, stock_window, as_of=known_at)
                stock_bars = _df_to_stock_bars(stock_df)
        finally:
            repo.close()

    resolved_bench = Path(benchmark_path) if benchmark_path is not None else (
        Path(cfg.benchmark_csv) if cfg.benchmark_csv else None
    )
    if resolved_bench is None or not resolved_bench.is_file():
        if report_status == "intraday" and preserved_close is not None:
            from .intraday_selection import compute_intraday_projection

            proj = compute_intraday_projection(known_at)
            meta = proj.to_dict()
            meta["members_base_date"] = close_day.isoformat()
            meta["close_baseline_date"] = preserved_close.get("trade_date")
            return _readiness_only_payload(
                trade_date=as_of,
                pit_status=pit_status,
                readiness_note="当前缺少宽基基准 CSV（--benchmark），暂无法实时重算今日盘中选股池；可切换至「昨收确认」查看最近收盘结果。",
                cfg=cfg,
                known_at=known_at,
                report_status="intraday",
                intraday_meta=meta,
                close_baseline=preserved_close,
            )
        missing_parts = ["宽基基准 CSV（--benchmark）"]
        if pit_status == "missing_pit_members":
            missing_parts.append(f"{close_day.isoformat()} 点时板块成分股快照与个股日线（members-sync）")
        return _readiness_only_payload(
            trade_date=as_of if report_status == "intraday" else close_day,
            pit_status=pit_status,
            readiness_note=(
                f"当前缺少 {' 及 '.join(missing_parts)}，尚未生成双板块评分与强势选股池；"
                "请在 16:00 盘后执行 `python -m sector_rotation.cli members-sync` 并配置 `--benchmark`。"
            ),
            cfg=cfg,
            known_at=known_at,
            report_status=report_status,
            close_baseline=preserved_close,
        )

    raw_path = Path(raw_dir) if raw_dir is not None else None
    if preloaded_close_series is not None:
        close_series_by_type = {
            "GN": list(preloaded_close_series.get("GN") or []),
            "HY": list(preloaded_close_series.get("HY") or []),
        }
        if not close_series_by_type["GN"] or not close_series_by_type["HY"]:
            return _readiness_only_payload(
                trade_date=as_of if report_status == "intraday" else close_day,
                pit_status=pit_status,
                readiness_note="DuckDB 缺少 GN/HY 板块历史日线，暂无法生成双板块共振选股池。",
                cfg=cfg,
                known_at=known_at,
                report_status=report_status,
                close_baseline=preserved_close,
            )
    else:
        if raw_path is None or not (raw_path / "catalog_GN.json").is_file() or not (raw_path / "catalog_HY.json").is_file():
            return _readiness_only_payload(
                trade_date=as_of if report_status == "intraday" else close_day,
                pit_status=pit_status,
                readiness_note="原始目录缺少 GN/HY 板块目录与日线，暂无法生成双板块共振选股池。",
                cfg=cfg,
                known_at=known_at,
                report_status=report_status,
                close_baseline=preserved_close,
            )
        _, _, close_series_by_type, _ = load_tdx_probe_series(
            raw_path, close_calendar, as_of=close_day, include_as_of=True, source=source
        )

    benchmark_hist = load_benchmark_csv(resolved_bench, known_at=known_at)
    if report_status == "close":
        payload = build_dual_sector_selection(
            trade_date=close_day,
            trading_days=close_calendar,
            concept_series=close_series_by_type["GN"],
            industry_series=close_series_by_type["HY"],
            benchmark=benchmark_hist,
            concept_members=c_members,
            industry_members=i_members,
            stock_bars_by_code=stock_bars,
            config=cfg,
            pit_status=pit_status,
            known_at=known_at,
            report_status="close",
            source=source,
            snapshot_capture=snapshot_capture,
        )
        if pit_status == "missing_pit_members":
            payload["readiness_note"] = (
                f"缺少 {close_day.isoformat()} 点时成分股快照与个股日线（严禁静默使用当前成分股回填），"
                "当前仅输出纯指数轻量版双板块排名（concept_light_v1 / industry_light_v1）；"
                "盘后执行 `members-sync` 后将自动解锁 Jaccard 去重聚类、权重失真校验与四象限强势股观察池。"
            )
        return payload

    # --- Intraday synthesis branch (report_status == 'intraday') ---
    from .intraday_selection import (
        annotate_vs_close_baseline,
        append_intraday_benchmark,
        compute_intraday_projection,
        fetch_intraday_market_snapshot,
        merge_intraday_stock_bars,
        project_intraday_sector_series,
    )

    if preserved_close is None:
        preserved_close = build_dual_sector_selection(
            trade_date=close_day,
            trading_days=close_calendar,
            concept_series=close_series_by_type["GN"],
            industry_series=close_series_by_type["HY"],
            benchmark=benchmark_hist,
            concept_members=c_members,
            industry_members=i_members,
            stock_bars_by_code=stock_bars,
            config=cfg,
            pit_status=pit_status,
            known_at=known_at,
            report_status="close",
            source=source,
        )
        if pit_status == "missing_pit_members":
            preserved_close["readiness_note"] = (
                f"缺少 {close_day.isoformat()} 点时成分股快照与个股日线，"
                "昨收基准仅包含纯指数轻量版双板块排名。"
            )

    intraday_calendar = sorted(set(close_calendar + [as_of]))
    proj = compute_intraday_projection(known_at)
    intraday_meta: dict[str, Any] = proj.to_dict()
    intraday_meta["members_base_date"] = close_day.isoformat()

    if preloaded_live_series is not None:
        live_series_by_type = {
            "GN": list(preloaded_live_series.get("GN") or []),
            "HY": list(preloaded_live_series.get("HY") or []),
        }
    else:
        assert raw_path is not None
        _, _, live_series_by_type, _ = load_tdx_probe_series(
            raw_path, intraday_calendar, as_of=as_of, include_as_of=True, source=source
        )
    has_today_sector_bars = any(
        any(b.trade_date == as_of for b in s.daily) for s in live_series_by_type["GN"]
    )
    if not has_today_sector_bars:
        intraday_meta["fallback_reason"] = f"原始批次缺少 {as_of.isoformat()} 盘中板块日线"
        readiness = _readiness_only_payload(
            trade_date=as_of,
            pit_status="intraday_sector_bars_missing",
            readiness_note=f"当前批次缺少 {as_of.isoformat()} 盘中板块行情，请切换至「昨收确认」查看 {close_day.isoformat()} 收盘选股池。",
            cfg=cfg,
            known_at=known_at,
            report_status="intraday",
            intraday_meta=intraday_meta,
            close_baseline=preserved_close,
        )
        sector_latest = max(
            (
                b.trade_date
                for s in (*live_series_by_type["GN"], *live_series_by_type["HY"])
                for b in s.daily
            ),
            default=None,
        )
        benchmark_latest = max((b.trade_date for b in benchmark_hist), default=None)
        readiness["validation_checks"] = {
            "date_alignment": validate_date_alignment(
                target_date=as_of,
                report_status="intraday",
                benchmark_latest_date=benchmark_latest,
                sector_latest_date=sector_latest,
                stock_latest_date=None,
                intraday_meta=intraday_meta,
            )
        }
        return readiness

    projected_gn = project_intraday_sector_series(
        live_series_by_type["GN"],
        intraday_date=as_of,
        projection_factor=proj.projection_factor,
    )
    projected_hy = project_intraday_sector_series(
        live_series_by_type["HY"],
        intraday_date=as_of,
        projection_factor=proj.projection_factor,
    )

    # Anchor confirmed lifecycle stages strictly to T-1 close_day to prevent intraday whipsaw
    anchored_gn_lc = _build_lifecycles_for_group(
        close_series_by_type["GN"],
        benchmark_hist,
        close_calendar,
        as_of=close_day,
        history_days=cfg.lifecycle_history_days,
        confirmation_days=cfg.lifecycle_confirmation_days,
    )
    anchored_hy_lc = _build_lifecycles_for_group(
        close_series_by_type["HY"],
        benchmark_hist,
        close_calendar,
        as_of=close_day,
        history_days=cfg.lifecycle_history_days,
        confirmation_days=cfg.lifecycle_confirmation_days,
    )

    fetcher = intraday_fetcher or fetch_intraday_market_snapshot
    live_stock_bars: dict[str, list[StockDailyBar]] = {}
    raw_amounts: dict[str, float] = {}
    live_bench_close: float | None = None
    snapshot_error: str | None = None
    try:
        snap = fetcher(
            trade_date=as_of,
            benchmark_code=benchmark_code,
            benchmark_market=benchmark_market,
            now=known_at,
        )
        live_bench_close = snap.benchmark_close
        intraday_meta["quote_count"] = len(snap.stock_quotes)
        if c_members and i_members and stock_bars and snap.stock_quotes:
            live_stock_bars, raw_amounts = merge_intraday_stock_bars(
                stock_bars,
                snap.stock_quotes,
                intraday_date=as_of,
                projection_factor=proj.projection_factor,
            )
    except Exception as exc:
        snapshot_error = f"{type(exc).__name__}: {exc}"
        intraday_meta["quote_fetch_error"] = snapshot_error

    # Fallback benchmark close to latest available historical benchmark if live index quote failed
    if live_bench_close is None and benchmark_hist:
        live_bench_close = benchmark_hist[-1].close
        intraday_meta["benchmark_fallback_to_prev_close"] = True
    live_benchmark = append_intraday_benchmark(
        benchmark_hist,
        intraday_date=as_of,
        live_close=live_bench_close,
    )

    intraday_pit = (
        "intraday_prev_close_members"
        if (pit_status == "pit_exact" and live_stock_bars)
        else (
            "intraday_static_members_replay"
            if (pit_status == "static_members_replay" and live_stock_bars)
            else "intraday_light_index_only"
        )
    )

    intraday_payload = build_dual_sector_selection(
        trade_date=as_of,
        trading_days=intraday_calendar,
        concept_series=projected_gn,
        industry_series=projected_hy,
        benchmark=live_benchmark,
        concept_members=c_members if live_stock_bars else {},
        industry_members=i_members if live_stock_bars else {},
        stock_bars_by_code=live_stock_bars,
        concept_lifecycles=anchored_gn_lc,
        industry_lifecycles=anchored_hy_lc,
        config=cfg,
        pit_status=intraday_pit,
        known_at=known_at,
        report_status="intraday",
        allow_intraday=True,
        intraday_meta=intraday_meta,
        source=source,
    )

    # Attach unscaled raw intraday amount onto candidate rows for transparency
    for row in intraday_payload.get("candidate_stocks") or []:
        raw_amt = raw_amounts.get(str(row.get("stock_code", "")))
        if raw_amt is not None:
            row["intraday_raw_amount"] = round(raw_amt, 2)

    if not live_stock_bars:
        reason_parts = []
        if pit_status == "missing_pit_members":
            reason_parts.append(f"DuckDB 缺少 {close_day.isoformat()} 收盘成分股与个股日线底座")
        if snapshot_error:
            reason_parts.append(f"全A实时快照拉取失败（{snapshot_error}）")
        elif not intraday_meta.get("quote_count"):
            reason_parts.append("未获取到全A实时报价快照")
        intraday_payload["readiness_note"] = (
            f"盘中仅输出纯指数双板块热度排名（{'；'.join(reason_parts) or '缺少个股实时底座'}），"
            "尚未生成盘中个股候选池；可点击上方「昨收确认」切换查看上一收盘日完整选股结果。"
        )

    annotate_vs_close_baseline(intraday_payload, preserved_close)
    intraday_payload["close_baseline"] = preserved_close
    return intraday_payload
