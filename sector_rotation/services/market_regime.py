"""Pure TDX market regime scoring (0-100) and yesterday limit-up feedback service.

Zero external data sources: strictly uses local DuckDB (`index_daily`, `stock_daily`,
`sector_daily`, `market_capital_daily`) and in-memory `easy_tdx` snapshots.
"""

from __future__ import annotations

from datetime import date, datetime
import math
from statistics import median
from typing import Any, Mapping, Sequence

from ..config import Config
from .benchmark_sync import CORE_INDICES
from .breadth import StockDailyBar, enrich_stock_bar
from .calendar import SHANGHAI, is_final_date
from .data_validation import validate_market_regime_data
from .intraday_selection import (
    FULL_TRADING_MINUTES,
    IntradayMarketSnapshot,
    IntradayProjection,
)
from .members_sync import _infer_market, _parse_bar_date, _shanghai


MODEL_FULL = "market_regime_full_v1"
MODEL_LIGHT = "market_regime_light_v1"

TREND_INDICES: tuple[tuple[str, str], ...] = (
    ("000001", "上证指数"),
    ("000300", "沪深300"),
    ("399001", "深证成指"),
)
AMOUNT_ALL_A_CODE = "880003"
AMOUNT_HS_CODES: tuple[str, str] = ("000001", "399106")
ALL_CORE_CODES: tuple[str, ...] = tuple(code for _, code, _ in CORE_INDICES)

RESEARCH_STATUS = "研究观察"
RESEARCH_NOTE = (
    "五维权重、涨停情绪修正参数与分档阈值均为 V1 研究默认假设，"
    "未经独立留出期消融回测验证前仅作研究观察，不构成投资建议。"
)


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, float(value)))


def _finite(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _finite_pos(value: Any) -> float | None:
    parsed = _finite(value)
    return parsed if parsed is not None and parsed > 0 else None


def _regime_label_and_advice(score: float, cfg: Config) -> tuple[str, str]:
    if score >= cfg.regime_strong_threshold:
        return (
            "强势",
            "市场处于强势区间，赚钱效应与趋势共振，可重点观察主线共振板块中的顺势强势与缩量回踩标的（研究观察）。",
        )
    if score >= cfg.regime_neutral_threshold:
        return (
            "中性",
            "市场处于中性区间，结构性轮动为主，优先观察双板块共振且缩量回踩结构，控制追高节奏（研究观察）。",
        )
    return (
        "弱势",
        "市场处于弱势区间，亏钱效应或趋势压制偏强，建议以防守观望为主，严控仓位与追高接力（研究观察）。",
    )


def compute_index_trend_score(
    index_series_map: Mapping[str, Sequence[Mapping[str, Any]]],
    target_date: date,
) -> dict[str, Any]:
    """Score major indices (000001/000300/399001) on close vs MA20 and 5-day MA20 slope."""
    details: list[dict[str, Any]] = []
    valid_scores: list[float] = []
    partial_flags = False

    for code, name in TREND_INDICES:
        raw_bars = index_series_map.get(code) or ()
        by_day: dict[date, Mapping[str, Any]] = {}
        for row in raw_bars:
            raw_d = row.get("trade_date") or row.get("datetime") or row.get("date")
            if raw_d is None:
                continue
            day = raw_d.date() if isinstance(raw_d, datetime) else (
                raw_d if isinstance(raw_d, date) else date.fromisoformat(str(raw_d)[:10])
            )
            if day <= target_date:
                close_v = _finite_pos(row.get("close"))
                if close_v is not None:
                    by_day[day] = row

        ordered_days = sorted(by_day)
        closes = [_finite_pos(by_day[d].get("close")) for d in ordered_days]
        closes_f = [c for c in closes if c is not None]
        if not ordered_days:
            partial_flags = True
            details.append({
                "index_code": code,
                "index_name": name,
                "trade_date": None,
                "close": None,
                "pct_change": None,
                "ma20": None,
                "ma20_prev5": None,
                "above_ma20": None,
                "ma20_rising": None,
                "score": None,
                "data_status": "missing",
            })
            continue

        last_day = ordered_days[-1]
        last_close = closes_f[-1]
        pct_change = _finite(by_day[last_day].get("pct_change"))
        if pct_change is None and len(closes_f) >= 2 and closes_f[-2] > 0:
            pct_change = (last_close / closes_f[-2] - 1.0) * 100.0

        if len(closes_f) < 20:
            partial_flags = True
            details.append({
                "index_code": code,
                "index_name": name,
                "trade_date": last_day.isoformat(),
                "close": round(last_close, 2),
                "pct_change": round(pct_change, 2) if pct_change is not None else None,
                "ma20": None,
                "ma20_prev5": None,
                "above_ma20": None,
                "ma20_rising": None,
                "score": None,
                "data_status": "partial",
            })
            continue

        ma20 = sum(closes_f[-20:]) / 20.0
        above_ma20 = last_close > ma20
        if len(closes_f) >= 25:
            ma20_prev5 = sum(closes_f[-25:-5]) / 20.0
            ma20_rising = ma20 > ma20_prev5
            idx_status = "complete"
        else:
            # At least 20 bars exist, compare with earliest available 20-bar MA if >20 else neutral
            partial_flags = True
            ma20_prev5 = sum(closes_f[:20]) / 20.0 if len(closes_f) > 20 else ma20
            ma20_rising = ma20 > ma20_prev5
            idx_status = "partial"

        if above_ma20 and ma20_rising:
            idx_score = 100.0
        elif above_ma20 and not ma20_rising:
            idx_score = 60.0
        elif (not above_ma20) and ma20_rising:
            idx_score = 40.0
        else:
            idx_score = 0.0

        valid_scores.append(idx_score)
        details.append({
            "index_code": code,
            "index_name": name,
            "trade_date": last_day.isoformat(),
            "close": round(last_close, 2),
            "pct_change": round(pct_change, 2) if pct_change is not None else None,
            "ma20": round(ma20, 2),
            "ma20_prev5": round(ma20_prev5, 2),
            "above_ma20": above_ma20,
            "ma20_rising": ma20_rising,
            "score": round(idx_score, 1),
            "data_status": idx_status,
        })

    if not valid_scores:
        return {
            "score": 50.0,
            "data_status": "partial",
            "valid_indices": 0,
            "details": details,
        }

    avg_score = sum(valid_scores) / len(valid_scores)
    return {
        "score": round(avg_score, 1),
        "data_status": "partial" if (partial_flags or len(valid_scores) < len(TREND_INDICES)) else "complete",
        "valid_indices": len(valid_scores),
        "details": details,
    }


def compute_volume_score(
    today_amount_yi: float | None,
    prev20_amounts_yi: Sequence[float],
    *,
    hs_today_yi: float | None = None,
    hs_prev20_yi: Sequence[float] | None = None,
    min_history_days: int = 5,
    raw_today_yi: float | None = None,
    projection_factor: float | None = None,
    basis: str = "all_a_880003",
) -> dict[str, Any]:
    """Score market turnover against trailing 20-day mean (default full-A 880003, with HS comparison)."""
    valid_hist = [float(v) for v in prev20_amounts_yi if _finite_pos(v) is not None][-20:]
    today_v = _finite_pos(today_amount_yi)

    hs_valid_hist = [float(v) for v in (hs_prev20_yi or ()) if _finite_pos(v) is not None][-20:]
    hs_today_v = _finite_pos(hs_today_yi)
    hs_avg20 = (sum(hs_valid_hist) / len(hs_valid_hist)) if len(hs_valid_hist) >= min_history_days else None
    hs_ratio = (hs_today_v / hs_avg20) if (hs_today_v is not None and hs_avg20 and hs_avg20 > 0) else None
    hs_score = round(_clamp(50.0 + (hs_ratio - 1.0) * 150.0), 1) if hs_ratio is not None else None

    if today_v is None or len(valid_hist) < min_history_days:
        return {
            "score": 50.0,
            "data_status": "partial",
            "basis": basis,
            "today_yi": round(today_v, 2) if today_v is not None else None,
            "raw_today_yi": round(float(raw_today_yi), 2) if _finite_pos(raw_today_yi) is not None else (
                round(today_v, 2) if today_v is not None else None
            ),
            "projection_factor": round(float(projection_factor), 4) if projection_factor is not None else None,
            "avg20_yi": round(sum(valid_hist) / len(valid_hist), 2) if valid_hist else None,
            "history_days": len(valid_hist),
            "ratio": None,
            "delta_pct": None,
            "hs_today_yi": round(hs_today_v, 2) if hs_today_v is not None else None,
            "hs_avg20_yi": round(hs_avg20, 2) if hs_avg20 is not None else None,
            "hs_ratio": round(hs_ratio, 4) if hs_ratio is not None else None,
            "hs_score": hs_score,
        }

    avg20 = sum(valid_hist) / len(valid_hist)
    ratio = today_v / avg20
    score = _clamp(50.0 + (ratio - 1.0) * 150.0, 0.0, 100.0)
    return {
        "score": round(score, 1),
        "data_status": "complete",
        "basis": basis,
        "today_yi": round(today_v, 2),
        "raw_today_yi": round(float(raw_today_yi), 2) if _finite_pos(raw_today_yi) is not None else round(today_v, 2),
        "projection_factor": round(float(projection_factor), 4) if projection_factor is not None else None,
        "avg20_yi": round(avg20, 2),
        "history_days": len(valid_hist),
        "ratio": round(ratio, 4),
        "delta_pct": round((ratio - 1.0) * 100.0, 2),
        "hs_today_yi": round(hs_today_v, 2) if hs_today_v is not None else None,
        "hs_avg20_yi": round(hs_avg20, 2) if hs_avg20 is not None else None,
        "hs_ratio": round(hs_ratio, 4) if hs_ratio is not None else None,
        "hs_score": hs_score,
    }


def compute_breadth_score(
    up_count: int,
    down_count: int,
    flat_count: int,
    suspended_count: int,
    hy_up_count: int,
    hy_total_count: int,
    *,
    hy_top: Sequence[Mapping[str, Any]] = (),
    hy_bottom: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Score market-wide money-making breadth: 70% full-A active up ratio + 30% HY up ratio."""
    up = max(0, int(up_count))
    down = max(0, int(down_count))
    flat = max(0, int(flat_count))
    susp = max(0, int(suspended_count))
    active = up + down + flat
    total = active + susp
    ex_flat = up + down

    up_ratio = (up / active) if active > 0 else None
    up_ratio_ex_flat = (up / ex_flat) if ex_flat > 0 else None
    hy_tot = max(0, int(hy_total_count))
    hy_up = max(0, min(int(hy_up_count), hy_tot))
    hy_up_ratio = (hy_up / hy_tot) if hy_tot > 0 else None

    if up_ratio is not None and hy_up_ratio is not None:
        score = _clamp(up_ratio * 70.0 + hy_up_ratio * 30.0)
        legacy_score = _clamp((up_ratio_ex_flat if up_ratio_ex_flat is not None else up_ratio) * 70.0 + hy_up_ratio * 30.0)
        data_status = "complete"
    elif up_ratio is not None:
        score = _clamp(up_ratio * 100.0)
        legacy_score = _clamp((up_ratio_ex_flat if up_ratio_ex_flat is not None else up_ratio) * 100.0)
        data_status = "partial"
    elif hy_up_ratio is not None:
        score = _clamp(hy_up_ratio * 100.0)
        legacy_score = score
        data_status = "partial"
    else:
        score = 50.0
        legacy_score = 50.0
        data_status = "partial"

    return {
        "score": round(score, 1),
        "legacy_score_ex_flat": round(legacy_score, 1),
        "data_status": data_status,
        "total_stocks": total,
        "active_stocks": active,
        "suspended_stocks": susp,
        "up_count": up,
        "down_count": down,
        "flat_count": flat,
        "up_ratio": round(up_ratio, 4) if up_ratio is not None else None,
        "up_ratio_ex_flat": round(up_ratio_ex_flat, 4) if up_ratio_ex_flat is not None else None,
        "hy_up_count": hy_up,
        "hy_total_count": hy_tot,
        "hy_up_ratio": round(hy_up_ratio, 4) if hy_up_ratio is not None else None,
        "hy_top": list(hy_top),
        "hy_bottom": list(hy_bottom),
    }


def compute_zt_feedback(
    prev_zt_rows: Sequence[Mapping[str, Any]],
    *,
    prev_trade_date: date | None = None,
    trade_date: date | None = None,
) -> dict[str, Any]:
    """Compute today's performance of yesterday's non-ST limit-up cohort without survivorship dropping."""
    total = len(prev_zt_rows)
    valid_pcts: list[float] = []
    suspended_count = 0
    missing_count = 0
    promoted_count = 0
    limit_down_count = 0
    positive_count = 0
    best_item: dict[str, Any] | None = None
    worst_item: dict[str, Any] | None = None

    for row in prev_zt_rows:
        code = str(row.get("stock_code") or "")
        name = str(row.get("stock_name") or code)
        is_susp = bool(row.get("today_is_suspended"))
        pct_raw = _finite(row.get("today_pct_change"))
        t_close = _finite_pos(row.get("today_close"))

        if is_susp:
            suspended_count += 1
            continue
        if pct_raw is None or t_close is None:
            missing_count += 1
            continue

        pct_points = pct_raw * 100.0
        valid_pcts.append(pct_points)
        if pct_points > 0:
            positive_count += 1
        if bool(row.get("today_is_limit_up")):
            promoted_count += 1
        if bool(row.get("today_is_limit_down")):
            limit_down_count += 1

        entry = {"stock_code": code, "stock_name": name, "pct_change": round(pct_points, 2)}
        if best_item is None or pct_points > best_item["pct_change"]:
            best_item = entry
        if worst_item is None or pct_points < worst_item["pct_change"]:
            worst_item = entry

    valid_n = len(valid_pcts)
    med_pct = round(float(median(valid_pcts)), 2) if valid_n > 0 else None
    mean_pct = round(sum(valid_pcts) / valid_n, 2) if valid_n > 0 else None
    pos_ratio = round(positive_count / valid_n, 4) if valid_n > 0 else None
    promoted_ratio = round(promoted_count / valid_n, 4) if valid_n > 0 else None

    return {
        "prev_trade_date": prev_trade_date.isoformat() if prev_trade_date else None,
        "trade_date": trade_date.isoformat() if trade_date else None,
        "cohort_scope": "non_st_limit_up",
        "prev_zt_count": total,
        "valid_count": valid_n,
        "suspended_count": suspended_count,
        "missing_count": missing_count,
        "positive_count": positive_count,
        "positive_ratio": pos_ratio,
        "median_pct": med_pct,
        "mean_pct": mean_pct,
        "promoted_count": promoted_count,
        "promoted_ratio": promoted_ratio,
        "limit_down_count": limit_down_count,
        "best": best_item,
        "worst": worst_item,
    }


def compute_zt_emotion_score(
    today_zt_nonst: int,
    prev20_zt_nonst: Sequence[int],
    max_streak: int,
    streak_count: int,
    today_dt_nonst: int,
    feedback: Mapping[str, Any] | None = None,
    *,
    mode: str = "tdx_v1",
    min_history_days: int = 5,
    today_zt_all: int | None = None,
    today_dt_all: int | None = None,
    top_streaks: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Compute limit-up emotion score under both `tdx_v1` and `legacy` formulas."""
    zt_n = max(0, int(today_zt_nonst))
    dt_n = max(0, int(today_dt_nonst))
    max_s = max(0, int(max_streak))
    streak_n = max(0, int(streak_count))
    hist = [max(0, int(x)) for x in prev20_zt_nonst][-20:]
    has_hist = len(hist) >= min_history_days
    avg20 = (sum(hist) / len(hist)) if hist else None

    # Legacy stock-trend formula (for comparison / ablation)
    if max_s >= 5:
        legacy_bonus = 20.0
    elif max_s >= 3:
        legacy_bonus = 10.0
    elif max_s >= 2:
        legacy_bonus = 5.0
    else:
        legacy_bonus = 0.0
    if has_hist and avg20 is not None:
        legacy_score = _clamp(50.0 + (zt_n - avg20) * 1.5 + legacy_bonus)
    else:
        legacy_score = _clamp(50.0 + legacy_bonus)

    # tdx_v1: 50% activity + 20% height + 30% relay feedback & DT loss-effect protection
    if has_hist and avg20 is not None:
        activity_score = _clamp(50.0 + (zt_n - avg20) * 1.2)
    else:
        activity_score = 50.0

    if max_s >= 5:
        height_score = 100.0
    elif max_s >= 4:
        height_score = 80.0
    elif max_s >= 3:
        height_score = 65.0
    elif max_s >= 2:
        height_score = 45.0
    else:
        height_score = 20.0

    dt_penalty = max(0, dt_n - 3) * 2.0
    fb_valid = int((feedback or {}).get("valid_count") or 0)
    fb_pos_ratio = _finite((feedback or {}).get("positive_ratio"))
    fb_median = _finite((feedback or {}).get("median_pct"))
    if fb_valid > 0 and fb_pos_ratio is not None and fb_median is not None:
        relay_score = _clamp(fb_pos_ratio * 100.0 + fb_median * 10.0 - dt_penalty)
    else:
        relay_score = _clamp(50.0 - dt_penalty)

    tdx_v1_score = _clamp(
        0.50 * activity_score + 0.20 * height_score + 0.30 * relay_score
    )
    selected_mode = "legacy" if mode == "legacy" else "tdx_v1"
    score = legacy_score if selected_mode == "legacy" else tdx_v1_score

    return {
        "score": round(score, 1),
        "mode": selected_mode,
        "tdx_v1_score": round(tdx_v1_score, 1),
        "legacy_score": round(legacy_score, 1),
        "data_status": "complete" if has_hist else "partial",
        "today_zt_nonst": zt_n,
        "today_dt_nonst": dt_n,
        "today_zt_all": int(today_zt_all) if today_zt_all is not None else zt_n,
        "today_dt_all": int(today_dt_all) if today_dt_all is not None else dt_n,
        "avg20_zt_nonst": round(avg20, 1) if avg20 is not None else None,
        "history_days": len(hist),
        "max_streak": max_s,
        "streak_count": streak_n,
        "sub_scores": {
            "activity_score": round(activity_score, 1),
            "height_score": round(height_score, 1),
            "relay_score": round(relay_score, 1),
            "dt_penalty": round(dt_penalty, 1),
        },
        "top_streaks": list(top_streaks),
    }


def compute_capital_score(
    main_net_yi: float | None,
    *,
    raw_main_net_yi: float | None = None,
    projection_factor: float | None = None,
    covered_stocks: int | None = None,
    non_zero_stocks: int | None = None,
    coverage_ratio: float | None = None,
    server_update_date: date | None = None,
    server_update_time: str | None = None,
    missing_reason: str | None = None,
) -> dict[str, Any]:
    """Score full-A TDX main-force net inflow (0x122B). Never fabricates 50.0 when missing."""
    val = _finite(main_net_yi)
    raw_v = _finite(raw_main_net_yi)
    if val is None:
        return {
            "score": None,
            "data_status": "missing",
            "missing_reason": missing_reason or "capital_snapshot_missing",
            "main_net_yi": None,
            "raw_main_net_yi": round(raw_v, 2) if raw_v is not None else None,
            "projection_factor": round(float(projection_factor), 4) if projection_factor is not None else None,
            "covered_stocks": covered_stocks,
            "non_zero_stocks": non_zero_stocks,
            "coverage_ratio": round(float(coverage_ratio), 4) if coverage_ratio is not None else None,
            "server_update_date": server_update_date.isoformat() if server_update_date else None,
            "server_update_time": server_update_time,
        }

    score = _clamp(50.0 + val * 0.06, 0.0, 100.0)
    return {
        "score": round(score, 1),
        "data_status": "complete",
        "missing_reason": None,
        "main_net_yi": round(val, 2),
        "raw_main_net_yi": round(raw_v, 2) if raw_v is not None else round(val, 2),
        "projection_factor": round(float(projection_factor), 4) if projection_factor is not None else None,
        "covered_stocks": covered_stocks,
        "non_zero_stocks": non_zero_stocks,
        "coverage_ratio": round(float(coverage_ratio), 4) if coverage_ratio is not None else None,
        "server_update_date": server_update_date.isoformat() if server_update_date else None,
        "server_update_time": server_update_time,
    }


def combine_market_regime(
    *,
    index_trend: Mapping[str, Any],
    volume: Mapping[str, Any],
    breadth: Mapping[str, Any],
    zt_emotion: Mapping[str, Any],
    capital: Mapping[str, Any],
    zt_feedback: Mapping[str, Any],
    trade_date: date,
    report_status: str,
    config: Config | None = None,
    source: str = "tdx",
    known_at: datetime | None = None,
) -> dict[str, Any]:
    """Combine 5 factors (full_v1) or 4 factors excluding capital (light_v1) with strict isolation."""
    cfg = config or Config()
    cap_score = _finite(capital.get("score"))
    has_capital = cap_score is not None and capital.get("data_status") != "missing"

    w_idx = cfg.regime_weight_index_trend
    w_vol = cfg.regime_weight_volume
    w_brd = cfg.regime_weight_breadth
    w_zt = cfg.regime_weight_zt_emotion
    w_cap = cfg.regime_weight_capital

    s_idx = float(index_trend["score"])
    s_vol = float(volume["score"])
    s_brd = float(breadth["score"])
    s_zt = float(zt_emotion["score"])

    if has_capital:
        model_version = MODEL_FULL
        weight_denom = w_idx + w_vol + w_brd + w_zt + w_cap
        total_raw = (
            s_idx * w_idx + s_vol * w_vol + s_brd * w_brd + s_zt * w_zt + float(cap_score) * w_cap
        ) / weight_denom
        effective_weights = {
            "index_trend": round(w_idx / weight_denom, 4),
            "volume": round(w_vol / weight_denom, 4),
            "breadth": round(w_brd / weight_denom, 4),
            "zt_emotion": round(w_zt / weight_denom, 4),
            "capital": round(w_cap / weight_denom, 4),
        }
        active_statuses = [
            index_trend.get("data_status"),
            volume.get("data_status"),
            breadth.get("data_status"),
            zt_emotion.get("data_status"),
            capital.get("data_status"),
        ]
    else:
        model_version = MODEL_LIGHT
        weight_denom = w_idx + w_vol + w_brd + w_zt
        total_raw = (s_idx * w_idx + s_vol * w_vol + s_brd * w_brd + s_zt * w_zt) / weight_denom
        effective_weights = {
            "index_trend": round(w_idx / weight_denom, 4),
            "volume": round(w_vol / weight_denom, 4),
            "breadth": round(w_brd / weight_denom, 4),
            "zt_emotion": round(w_zt / weight_denom, 4),
            "capital": 0.0,
        }
        active_statuses = [
            index_trend.get("data_status"),
            volume.get("data_status"),
            breadth.get("data_status"),
            zt_emotion.get("data_status"),
        ]

    total_score = round(_clamp(total_raw), 1)
    label, advice = _regime_label_and_advice(total_score, cfg)
    data_status = "partial" if any(st != "complete" for st in active_statuses) else "complete"

    components = {
        "index_trend": dict(index_trend),
        "volume": dict(volume),
        "breadth": dict(breadth),
        "zt_emotion": dict(zt_emotion),
        "capital": dict(capital),
    }

    return {
        "schema_version": 1,
        "source": source,
        "trade_date": trade_date.isoformat(),
        "report_status": report_status,
        "model_version": model_version,
        "weight_denominator": round(weight_denom, 4),
        "effective_weights": effective_weights,
        "total_score": total_score,
        "regime_label": label,
        "advice": advice,
        "data_status": data_status,
        "research_status": RESEARCH_STATUS,
        "research_note": RESEARCH_NOTE,
        "known_at": _shanghai(known_at).isoformat() if known_at is not None else None,
        "scores": {
            "index_trend": round(s_idx, 1),
            "volume": round(s_vol, 1),
            "breadth": round(s_brd, 1),
            "zt_emotion": round(s_zt, 1),
            "capital": round(float(cap_score), 1) if has_capital else None,
        },
        "components": components,
        "zt_feedback": dict(zt_feedback),
        "prev_close_delta": None,
        "parameters": cfg.regime_parameters(),
    }


def _df_to_index_series_map(df: Any) -> dict[str, list[dict[str, Any]]]:
    mapping: dict[str, list[dict[str, Any]]] = {}
    if df is None or getattr(df, "empty", True):
        return mapping
    for row in df.itertuples():
        td = row.trade_date.date() if hasattr(row.trade_date, "date") else row.trade_date
        mapping.setdefault(str(row.index_code), []).append({
            "index_code": str(row.index_code),
            "index_name": str(row.index_name) if getattr(row, "index_name", None) else str(row.index_code),
            "trade_date": td,
            "close": _finite(row.close),
            "pct_change": _finite(row.pct_change),
            "volume": _finite(row.volume),
            "amount": _finite(row.amount),
        })
    return mapping


def _extract_prev_close_delta(
    current_payload: Mapping[str, Any],
    prev_row: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Compute delta vs previous confirmed close ONLY when model_version matches."""
    if prev_row is None:
        return None
    if prev_row.get("model_version") != current_payload.get("model_version"):
        return None
    prev_total = _finite(prev_row.get("total_score"))
    curr_total = _finite(current_payload.get("total_score"))
    if prev_total is None or curr_total is None:
        return None

    prev_td = prev_row.get("trade_date")
    prev_td_str = prev_td.isoformat() if isinstance(prev_td, date) else str(prev_td)
    curr_scores = current_payload.get("scores") or {}

    def _diff(curr_val: Any, prev_val: Any) -> float | None:
        c = _finite(curr_val)
        p = _finite(prev_val)
        return round(c - p, 1) if (c is not None and p is not None) else None

    return {
        "prev_trade_date": prev_td_str,
        "model_version": prev_row.get("model_version"),
        "prev_total_score": round(prev_total, 1),
        "total_delta": round(curr_total - prev_total, 1),
        "component_deltas": {
            "index_trend": _diff(curr_scores.get("index_trend"), prev_row.get("index_trend_score")),
            "volume": _diff(curr_scores.get("volume"), prev_row.get("volume_score")),
            "breadth": _diff(curr_scores.get("breadth"), prev_row.get("breadth_score")),
            "zt_emotion": _diff(curr_scores.get("zt_emotion"), prev_row.get("zt_emotion_score")),
            "capital": _diff(curr_scores.get("capital"), prev_row.get("capital_score")),
        },
    }


def _extract_amount_history(
    index_series_map: Mapping[str, Sequence[Mapping[str, Any]]],
    target_date: date,
) -> tuple[float | None, list[float], float | None, list[float], float | None]:
    """Return (all_a_today_yi, all_a_prev20_yi, hs_today_yi, hs_prev20_yi, all_a_today_raw_rmb)."""
    all_a_bars = sorted(
        index_series_map.get(AMOUNT_ALL_A_CODE) or (),
        key=lambda r: r["trade_date"],
    )
    all_a_today_raw: float | None = None
    all_a_prev: list[float] = []
    for bar in all_a_bars:
        amt = _finite_pos(bar.get("amount"))
        if amt is None:
            continue
        if bar["trade_date"] == target_date:
            all_a_today_raw = amt
        elif bar["trade_date"] < target_date:
            all_a_prev.append(amt / 1e8)

    sh_by_day = {
        bar["trade_date"]: _finite_pos(bar.get("amount"))
        for bar in (index_series_map.get(AMOUNT_HS_CODES[0]) or ())
    }
    sz_by_day = {
        bar["trade_date"]: _finite_pos(bar.get("amount"))
        for bar in (index_series_map.get(AMOUNT_HS_CODES[1]) or ())
    }
    hs_today_yi: float | None = None
    hs_prev: list[float] = []
    for day in sorted(set(sh_by_day) & set(sz_by_day)):
        sh_a = sh_by_day[day]
        sz_a = sz_by_day[day]
        if sh_a is None or sz_a is None:
            continue
        tot_yi = (sh_a + sz_a) / 1e8
        if day == target_date:
            hs_today_yi = tot_yi
        elif day < target_date:
            hs_prev.append(tot_yi)

    all_a_today_yi = (all_a_today_raw / 1e8) if all_a_today_raw is not None else None
    return all_a_today_yi, all_a_prev[-20:], hs_today_yi, hs_prev[-20:], all_a_today_raw


def build_close_market_regime(
    repo: Any,
    target_date: date,
    *,
    trading_days: Sequence[date] | None = None,
    known_at: datetime | None = None,
    config: Config | None = None,
    source: str = "tdx",
    zt_mode: str | None = None,
    persist: bool = False,
) -> dict[str, Any]:
    """Assemble and optionally persist confirmed post-close market regime score from DuckDB."""
    cfg = config or Config()
    cutoff = _shanghai(known_at) if known_at is not None else None
    mode = zt_mode or cfg.regime_zt_mode

    prev_trade_date: date | None = None
    if trading_days:
        prior_days = [d for d in sorted(set(trading_days)) if d < target_date]
        if prior_days:
            prev_trade_date = prior_days[-1]

    # 1. Core index daily history (PIT-filtered)
    index_df = repo.index_daily_history(source, ALL_CORE_CODES, end_date=target_date, as_of=cutoff)
    index_series_map = _df_to_index_series_map(index_df)
    latest_dates = repo.latest_index_dates(source, ALL_CORE_CODES, as_of=cutoff)

    index_trend = compute_index_trend_score(index_series_map, target_date)

    # 2. Breadth & stock_daily history (PIT-filtered)
    breadth_hist = repo.market_breadth_history(source, end_date=target_date, as_of=cutoff, limit=25)
    today_breadth_row = next((r for r in breadth_hist if r["trade_date"] == target_date), None)
    prev_breadth_rows = [r for r in breadth_hist if r["trade_date"] < target_date]
    if prev_trade_date is None and prev_breadth_rows:
        prev_trade_date = prev_breadth_rows[-1]["trade_date"]

    # 3. Turnover (primary: 880003; fallback: stock_daily sum if 880003 missing)
    all_a_today_yi, all_a_prev20_yi, hs_today_yi, hs_prev20_yi, all_a_today_raw = _extract_amount_history(
        index_series_map, target_date
    )
    stock_sum_amount_today = (
        float(today_breadth_row["stock_sum_amount"])
        if today_breadth_row is not None and today_breadth_row.get("stock_sum_amount")
        else None
    )
    vol_basis = "all_a_880003"
    if all_a_today_yi is None and stock_sum_amount_today is not None and stock_sum_amount_today > 0:
        all_a_today_yi = stock_sum_amount_today / 1e8
        all_a_prev20_yi = [
            float(r["stock_sum_amount"]) / 1e8
            for r in prev_breadth_rows[-20:]
            if r.get("stock_sum_amount") and float(r["stock_sum_amount"]) > 0
        ]
        vol_basis = "stock_daily_sum"

    volume = compute_volume_score(
        all_a_today_yi,
        all_a_prev20_yi,
        hs_today_yi=hs_today_yi,
        hs_prev20_yi=hs_prev20_yi,
        min_history_days=cfg.regime_min_history_days,
        basis=vol_basis,
    )

    # 4. Breadth (full-A stock_daily + HY sector_daily)
    hy_info = repo.industry_day_returns(source, target_date, prev_trade_date, as_of=cutoff)
    breadth = compute_breadth_score(
        up_count=int(today_breadth_row["up_count"]) if today_breadth_row else 0,
        down_count=int(today_breadth_row["down_count"]) if today_breadth_row else 0,
        flat_count=int(today_breadth_row["flat_count"]) if today_breadth_row else 0,
        suspended_count=int(today_breadth_row["suspended_stocks"]) if today_breadth_row else 0,
        hy_up_count=int(hy_info["hy_up"]),
        hy_total_count=int(hy_info["hy_total"]),
        hy_top=hy_info.get("top") or (),
        hy_bottom=hy_info.get("bottom") or (),
    )

    # 5. Limit-up streaks & yesterday non-ST ZT cohort today feedback
    zt_raw = repo.zt_streak_and_feedback(
        source,
        trade_date=target_date,
        prev_trade_date=prev_trade_date,
        as_of=cutoff,
    )
    zt_feedback = compute_zt_feedback(
        zt_raw.get("prev_zt_rows") or (),
        prev_trade_date=prev_trade_date,
        trade_date=target_date,
    )
    prev20_zt_nonst = [int(r["zt_nonst"]) for r in prev_breadth_rows[-20:]]
    zt_emotion = compute_zt_emotion_score(
        today_zt_nonst=int(today_breadth_row["zt_nonst"]) if today_breadth_row else int(zt_raw["today_zt_nonst"]),
        prev20_zt_nonst=prev20_zt_nonst,
        max_streak=int(zt_raw["max_streak_nonst"]),
        streak_count=int(zt_raw["streak_count_nonst"]),
        today_dt_nonst=int(today_breadth_row["dt_nonst"]) if today_breadth_row else 0,
        feedback=zt_feedback,
        mode=mode,
        min_history_days=cfg.regime_min_history_days,
        today_zt_all=int(today_breadth_row["zt_all"]) if today_breadth_row else int(zt_raw["today_zt_all"]),
        today_dt_all=int(today_breadth_row["dt_all"]) if today_breadth_row else 0,
        top_streaks=zt_raw.get("top_streaks_nonst") or (),
    )

    # 6. Capital flow snapshot & validation check
    cap_row = repo.market_capital_on_date(source, target_date, as_of=cutoff)
    cap_cov_ratio: float | None = None
    cap_upd_date: date | None = None
    cap_present = False
    if cap_row is not None and cap_row.get("main_net_amount") is not None:
        cap_present = True
        covered = cap_row.get("covered_stocks") or 0
        non_zero = cap_row.get("non_zero_stocks") or 0
        cap_cov_ratio = (non_zero / covered) if covered > 0 else 0.0
        cap_upd_date = cap_row.get("server_update_date")

    validation_check = validate_market_regime_data(
        target_date=target_date,
        report_status="close",
        core_index_latest_dates=latest_dates,
        index_all_a_amount=all_a_today_raw,
        stock_sum_amount=stock_sum_amount_today,
        capital_snapshot_date=cap_upd_date,
        capital_coverage_ratio=cap_cov_ratio,
        capital_present=cap_present,
        config=cfg,
    )
    capital_valid = bool((validation_check.get("metrics") or {}).get("capital_valid"))

    if cap_present and capital_valid and cap_row is not None:
        capital = compute_capital_score(
            float(cap_row["main_net_amount"]) / 1e8,
            covered_stocks=cap_row.get("covered_stocks"),
            non_zero_stocks=cap_row.get("non_zero_stocks"),
            coverage_ratio=cap_cov_ratio,
            server_update_date=cap_upd_date,
            server_update_time=cap_row.get("server_update_time"),
        )
    else:
        reason = "capital_snapshot_missing"
        if cap_present and not capital_valid:
            reason = "capital_validation_failed"
        capital = compute_capital_score(
            None,
            covered_stocks=cap_row.get("covered_stocks") if cap_row else None,
            non_zero_stocks=cap_row.get("non_zero_stocks") if cap_row else None,
            coverage_ratio=cap_cov_ratio,
            server_update_date=cap_upd_date,
            server_update_time=cap_row.get("server_update_time") if cap_row else None,
            missing_reason=reason,
        )

    payload = combine_market_regime(
        index_trend=index_trend,
        volume=volume,
        breadth=breadth,
        zt_emotion=zt_emotion,
        capital=capital,
        zt_feedback=zt_feedback,
        trade_date=target_date,
        report_status="close",
        config=cfg,
        source=source,
        known_at=cutoff,
    )

    prev_regime_row = repo.latest_close_market_regime(
        source,
        before_date=target_date,
        model_version=payload["model_version"],
        as_of=cutoff,
    )
    payload["prev_close_delta"] = _extract_prev_close_delta(payload, prev_regime_row)
    payload["validation_check"] = validation_check

    if persist:
        now_check = cutoff or datetime.now(SHANGHAI)
        if is_final_date(target_date, now_check):
            avail = datetime(target_date.year, target_date.month, target_date.day, 16, 0, tzinfo=SHANGHAI)
            repo.upsert_market_regime_daily({
                "source": source,
                "trade_date": target_date,
                "model_version": payload["model_version"],
                "total_score": payload["total_score"],
                "regime_label": payload["regime_label"],
                "advice": payload["advice"],
                "index_trend_score": payload["scores"]["index_trend"],
                "volume_score": payload["scores"]["volume"],
                "breadth_score": payload["scores"]["breadth"],
                "zt_emotion_score": payload["scores"]["zt_emotion"],
                "capital_score": payload["scores"]["capital"],
                "raw_observations": payload["components"],
                "zt_feedback": payload["zt_feedback"],
                "available_at": avail,
                "data_status": payload["data_status"],
            })

    return payload


def _overlay_intraday_index_series(
    db_index_map: Mapping[str, Sequence[Mapping[str, Any]]],
    live_index_bars: Mapping[str, Sequence[Mapping[str, Any]]],
    target_date: date,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, date | None]]:
    """Overlay in-memory live index bars onto confirmed DB history without writing to DB."""
    merged: dict[str, list[dict[str, Any]]] = {}
    latest_dates: dict[str, date | None] = {}
    name_map = {code: name for _, code, name in CORE_INDICES}

    for code in ALL_CORE_CODES:
        by_day: dict[date, dict[str, Any]] = {}
        for bar in db_index_map.get(code) or ():
            td = bar["trade_date"]
            if td < target_date:
                by_day[td] = dict(bar)
        for row in live_index_bars.get(code) or ():
            td = _parse_bar_date(row)
            if td is None or td > target_date:
                continue
            close_v = _finite_pos(row.get("close"))
            if close_v is None:
                continue
            if td == target_date or td not in by_day:
                amt_v = _finite(row.get("amount"))
                vol_v = _finite(row.get("vol") if "vol" in row else row.get("volume"))
                by_day[td] = {
                    "index_code": code,
                    "index_name": name_map.get(code, code),
                    "trade_date": td,
                    "close": close_v,
                    "pct_change": _finite(row.get("pct_change")),
                    "volume": vol_v,
                    "amount": amt_v if amt_v is not None and amt_v >= 0 else None,
                }
        ordered = [by_day[d] for d in sorted(by_day)]
        # Recompute pct_change on target_date if missing
        if len(ordered) >= 2 and ordered[-1]["trade_date"] == target_date:
            if ordered[-1].get("pct_change") is None:
                prev_c = _finite_pos(ordered[-2].get("close"))
                curr_c = _finite_pos(ordered[-1].get("close"))
                if prev_c is not None and curr_c is not None:
                    ordered[-1]["pct_change"] = (curr_c / prev_c - 1.0) * 100.0
        merged[code] = ordered
        latest_dates[code] = ordered[-1]["trade_date"] if ordered else None

    return merged, latest_dates


def _compute_hy_from_series(
    hy_series: Sequence[Any],
    target_date: date,
    prev_trade_date: date | None,
) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    for series in hy_series:
        by_day = {bar.trade_date: bar for bar in series.daily}
        today_bar = by_day.get(target_date)
        if today_bar is None:
            continue
        pct = _finite(today_bar.pct_change)
        if pct is None and prev_trade_date is not None:
            prev_bar = by_day.get(prev_trade_date)
            c_now = _finite_pos(today_bar.close)
            c_prev = _finite_pos(prev_bar.close) if prev_bar is not None else None
            if c_now is not None and c_prev is not None:
                pct = (c_now / c_prev - 1.0) * 100.0
        if pct is not None:
            items.append({
                "sector_id": str(series.sector_id),
                "sector_name": str(series.sector_name),
                "pct_change": round(pct, 2),
            })
    items.sort(key=lambda r: (-r["pct_change"], r["sector_id"]))
    return {
        "hy_total": len(items),
        "hy_up": sum(1 for r in items if r["pct_change"] > 0),
        "hy_down": sum(1 for r in items if r["pct_change"] < 0),
        "hy_flat": sum(1 for r in items if r["pct_change"] == 0),
        "top": items[:5],
        "bottom": list(reversed(items[-3:])) if len(items) >= 3 else list(reversed(items)),
    }


def _intraday_blend_weight(elapsed_minutes: float) -> float:
    """Progressive weight of intraday score vs previous close anchor (0 at ~40m, 1 at ~180m)."""
    progress = max(0.0, min(1.0, float(elapsed_minutes) / FULL_TRADING_MINUTES))
    return max(0.0, min(1.0, (progress - 0.17) / (0.75 - 0.17)))


def build_intraday_market_regime(
    repo: Any,
    intraday_snapshot: IntradayMarketSnapshot,
    intraday_hy_series: Sequence[Any],
    *,
    target_date: date,
    trading_days: Sequence[date],
    projection: IntradayProjection,
    close_anchor: Mapping[str, Any] | None = None,
    known_at: datetime | None = None,
    config: Config | None = None,
    source: str = "tdx",
    zt_mode: str | None = None,
) -> dict[str, Any]:
    """Compute strictly in-memory intraday market regime score without extrapolating discrete counts.

    - Projects ONLY flow metrics (turnover and main-force net inflow) by projection_factor.
    - NEVER extrapolates discrete counts (up/down/flat stocks, ZT/DT counts, streaks).
    - NEVER mutates DuckDB or close baseline artifacts.
    """
    cfg = config or Config()
    cutoff = _shanghai(known_at or intraday_snapshot.quote_time)
    mode = zt_mode or cfg.regime_zt_mode
    prior_days = [d for d in sorted(set(trading_days)) if d < target_date]
    prev_trade_date = prior_days[-1] if prior_days else None

    # 1. Core indices (DB confirmed < target_date + live intraday bars in memory)
    db_index_df = (
        repo.index_daily_history(source, ALL_CORE_CODES, end_date=prev_trade_date, as_of=cutoff)
        if prev_trade_date is not None
        else None
    )
    db_index_map = _df_to_index_series_map(db_index_df)
    merged_index_map, latest_dates = _overlay_intraday_index_series(
        db_index_map, intraday_snapshot.index_bars, target_date
    )
    index_trend = compute_index_trend_score(merged_index_map, target_date)

    # 2. Live full-A quotes -> exact discrete breadth, ZT/DT, raw stock sum amount (NO extrapolation of counts!)
    up_cnt = 0
    down_cnt = 0
    flat_cnt = 0
    susp_cnt = 0
    zt_all = 0
    dt_all = 0
    zt_nonst = 0
    dt_nonst = 0
    stock_sum_amount_raw = 0.0
    live_bar_by_code: dict[str, StockDailyBar] = {}
    today_zt_nonst_codes: dict[str, str] = {}

    seen_codes: set[str] = set()
    for row in intraday_snapshot.stock_quotes:
        raw_code = row.get("code") or row.get("stock_code")
        if raw_code is None:
            continue
        code = str(raw_code).strip()
        if not code or code.lower() == "nan" or code in seen_codes:
            continue
        seen_codes.add(code)

        raw_name = row.get("name") or row.get("stock_name")
        name = str(raw_name).strip() if raw_name is not None and str(raw_name).lower() != "nan" else code
        market = _infer_market(code, row.get("market"))
        close_v = _finite(row.get("close") if row.get("close") is not None else row.get("price"))
        pre_v = _finite_pos(row.get("pre_close") if row.get("pre_close") is not None else row.get("last_close"))
        open_v = _finite(row.get("open"))
        high_v = _finite(row.get("high"))
        low_v = _finite(row.get("low"))
        vol_v = _finite(row.get("vol") if "vol" in row else row.get("volume"))
        amt_v = _finite(row.get("amount"))
        if amt_v is not None and amt_v > 0:
            stock_sum_amount_raw += amt_v

        bar = enrich_stock_bar(
            StockDailyBar(
                stock_code=code,
                trade_date=target_date,
                open=open_v,
                high=high_v,
                low=low_v,
                close=close_v,
                pre_close=pre_v,
                volume=vol_v,
                amount=amt_v,
                stock_name=name,
                market=market,
            )
        )
        live_bar_by_code[code] = bar
        if bar.is_suspended:
            susp_cnt += 1
            continue
        if bar.pct_change is not None:
            if bar.pct_change > 0:
                up_cnt += 1
            elif bar.pct_change < 0:
                down_cnt += 1
            else:
                flat_cnt += 1
        if bar.is_limit_up:
            zt_all += 1
            if not bar.is_st:
                zt_nonst += 1
                today_zt_nonst_codes[code] = name
        if bar.is_limit_down:
            dt_all += 1
            if not bar.is_st:
                dt_nonst += 1

    # 3. Turnover (project flow metric ONLY)
    all_a_raw_yi, all_a_prev20_yi, hs_raw_yi, hs_prev20_yi, all_a_raw_rmb = _extract_amount_history(
        merged_index_map, target_date
    )
    factor = projection.projection_factor
    vol_basis = "all_a_880003"
    prev_breadth_rows = (
        repo.market_breadth_history(source, end_date=prev_trade_date, as_of=cutoff, limit=25)
        if prev_trade_date is not None
        else []
    )
    if all_a_raw_yi is None and stock_sum_amount_raw > 0:
        all_a_raw_yi = stock_sum_amount_raw / 1e8
        all_a_prev20_yi = [
            float(r["stock_sum_amount"]) / 1e8
            for r in prev_breadth_rows[-20:]
            if r.get("stock_sum_amount") and float(r["stock_sum_amount"]) > 0
        ]
        vol_basis = "stock_quotes_sum"

    proj_all_a_yi = (all_a_raw_yi * factor) if all_a_raw_yi is not None else None
    proj_hs_yi = (hs_raw_yi * factor) if hs_raw_yi is not None else None
    volume = compute_volume_score(
        proj_all_a_yi,
        all_a_prev20_yi,
        hs_today_yi=proj_hs_yi,
        hs_prev20_yi=hs_prev20_yi,
        min_history_days=cfg.regime_min_history_days,
        raw_today_yi=all_a_raw_yi,
        projection_factor=factor,
        basis=vol_basis,
    )

    # 4. Breadth (live stock quotes + live HY series — NEVER extrapolated)
    hy_info = _compute_hy_from_series(intraday_hy_series, target_date, prev_trade_date)
    breadth = compute_breadth_score(
        up_count=up_cnt,
        down_count=down_cnt,
        flat_count=flat_cnt,
        suspended_count=susp_cnt,
        hy_up_count=hy_info["hy_up"],
        hy_total_count=hy_info["hy_total"],
        hy_top=hy_info["top"],
        hy_bottom=hy_info["bottom"],
    )

    # 5. Live streaks (from DB T-1 streaks + today live ZT) & live yesterday-ZT feedback
    prev_zt_live_rows: list[dict[str, Any]] = []
    prev_streak_map: dict[str, int] = {}
    if prev_trade_date is not None:
        prev_zt_info = repo.zt_streak_and_feedback(
            source,
            trade_date=prev_trade_date,
            prev_trade_date=None,
            as_of=cutoff,
        )
        # Query full T-1 non-ST ZT cohort from stock_daily via zt_streak_and_feedback(trade_date=target_date, prev_trade_date=prev_trade_date)
        # Note: target_date is not in DB, so prev_zt_rows has exact T-1 non-ST ZT codes and names
        cohort_info = repo.zt_streak_and_feedback(
            source,
            trade_date=target_date,
            prev_trade_date=prev_trade_date,
            as_of=cutoff,
        )
        for item in prev_zt_info.get("top_streaks_nonst") or ():
            prev_streak_map[str(item["stock_code"])] = int(item["streak"])
        for row in cohort_info.get("prev_zt_rows") or ():
            code = str(row["stock_code"])
            live_bar = live_bar_by_code.get(code)
            prev_streak_map.setdefault(code, 1)
            if live_bar is None:
                prev_zt_live_rows.append({
                    "stock_code": code,
                    "stock_name": row.get("stock_name") or code,
                    "today_pct_change": None,
                    "today_is_limit_up": False,
                    "today_is_limit_down": False,
                    "today_is_suspended": False,
                    "today_close": None,
                })
            else:
                prev_zt_live_rows.append({
                    "stock_code": code,
                    "stock_name": row.get("stock_name") or live_bar.stock_name or code,
                    "today_pct_change": live_bar.pct_change,
                    "today_is_limit_up": bool(live_bar.is_limit_up),
                    "today_is_limit_down": bool(live_bar.is_limit_down),
                    "today_is_suspended": bool(live_bar.is_suspended),
                    "today_close": live_bar.close,
                })

    live_streaks: list[tuple[int, str, str]] = []
    for code, name in today_zt_nonst_codes.items():
        s = prev_streak_map.get(code, 0) + 1
        live_streaks.append((s, code, name))
    live_streaks.sort(key=lambda x: (-x[0], x[1]))

    zt_feedback = compute_zt_feedback(
        prev_zt_live_rows,
        prev_trade_date=prev_trade_date,
        trade_date=target_date,
    )
    prev20_zt_nonst = [int(r["zt_nonst"]) for r in prev_breadth_rows[-20:]]
    zt_emotion = compute_zt_emotion_score(
        today_zt_nonst=zt_nonst,
        prev20_zt_nonst=prev20_zt_nonst,
        max_streak=max((s for s, _, _ in live_streaks), default=0),
        streak_count=sum(1 for s, _, _ in live_streaks if s >= 2),
        today_dt_nonst=dt_nonst,
        feedback=zt_feedback,
        mode=mode,
        min_history_days=cfg.regime_min_history_days,
        today_zt_all=zt_all,
        today_dt_all=dt_all,
        top_streaks=[
            {"stock_code": code, "stock_name": name, "streak": s}
            for s, code, name in live_streaks[:8]
        ],
    )

    # 6. Capital flow (project flow metric ONLY) + validation check
    cap_snap = intraday_snapshot.capital_summary
    cap_present = isinstance(cap_snap, Mapping) and cap_snap.get("main_net_amount") is not None
    cap_cov = _finite(cap_snap.get("coverage_ratio")) if isinstance(cap_snap, Mapping) else None
    cap_upd_date = cap_snap.get("server_update_date") if isinstance(cap_snap, Mapping) else None
    if isinstance(cap_upd_date, str):
        try:
            cap_upd_date = date.fromisoformat(cap_upd_date[:10])
        except ValueError:
            cap_upd_date = None

    validation_check = validate_market_regime_data(
        target_date=target_date,
        report_status="intraday",
        core_index_latest_dates=latest_dates,
        index_all_a_amount=all_a_raw_rmb,
        stock_sum_amount=stock_sum_amount_raw if stock_sum_amount_raw > 0 else None,
        capital_snapshot_date=cap_upd_date,
        capital_coverage_ratio=cap_cov,
        capital_present=cap_present,
        config=cfg,
    )
    capital_valid = bool((validation_check.get("metrics") or {}).get("capital_valid"))

    if cap_present and capital_valid and isinstance(cap_snap, Mapping):
        raw_net_yi = float(cap_snap["main_net_amount"]) / 1e8
        proj_net_yi = raw_net_yi * factor
        capital = compute_capital_score(
            proj_net_yi,
            raw_main_net_yi=raw_net_yi,
            projection_factor=factor,
            covered_stocks=cap_snap.get("covered_stocks"),
            non_zero_stocks=cap_snap.get("non_zero_stocks"),
            coverage_ratio=cap_cov,
            server_update_date=cap_upd_date,
            server_update_time=cap_snap.get("server_update_time"),
        )
    else:
        capital = compute_capital_score(
            None,
            covered_stocks=cap_snap.get("covered_stocks") if isinstance(cap_snap, Mapping) else None,
            non_zero_stocks=cap_snap.get("non_zero_stocks") if isinstance(cap_snap, Mapping) else None,
            coverage_ratio=cap_cov,
            server_update_date=cap_upd_date,
            server_update_time=cap_snap.get("server_update_time") if isinstance(cap_snap, Mapping) else None,
            missing_reason="capital_validation_failed" if cap_present else "capital_snapshot_missing",
        )

    payload = combine_market_regime(
        index_trend=index_trend,
        volume=volume,
        breadth=breadth,
        zt_emotion=zt_emotion,
        capital=capital,
        zt_feedback=zt_feedback,
        trade_date=target_date,
        report_status="intraday",
        config=cfg,
        source=source,
        known_at=cutoff,
    )

    # Progressive blending with previous close anchor (without mutating raw intraday score)
    raw_intraday_score = payload["total_score"]
    blend_w = _intraday_blend_weight(projection.elapsed_minutes)
    anchor_score = (
        _finite(close_anchor.get("total_score"))
        if isinstance(close_anchor, Mapping)
        else None
    )
    anchor_date = (
        str(close_anchor.get("trade_date"))
        if isinstance(close_anchor, Mapping) and close_anchor.get("trade_date")
        else None
    )
    if anchor_score is not None:
        blended_score = round(_clamp(anchor_score * (1.0 - blend_w) + raw_intraday_score * blend_w), 1)
        label, advice = _regime_label_and_advice(blended_score, cfg)
        payload["total_score"] = blended_score
        payload["regime_label"] = label
        payload["advice"] = advice
    else:
        blended_score = raw_intraday_score

    payload["intraday_meta"] = {
        **projection.to_dict(),
        "raw_intraday_score": raw_intraday_score,
        "blended_score": blended_score,
        "blend_weight": round(blend_w, 4),
        "close_anchor_score": round(anchor_score, 1) if anchor_score is not None else None,
        "close_anchor_date": anchor_date,
        "discrete_counts_extrapolated": False,
        "flow_metrics_projected": ["volume", "capital"],
    }
    if isinstance(close_anchor, Mapping) and close_anchor.get("report_status") == "close":
        payload["close_baseline"] = dict(close_anchor)
    payload["validation_check"] = validation_check
    return payload
