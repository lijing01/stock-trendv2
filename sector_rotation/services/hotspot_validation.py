"""Rolling calibration/validation benchmark and stage lifecycle evaluation."""

from __future__ import annotations

from datetime import date
import math
from statistics import median
from typing import Any, Mapping, Sequence

from ..config import Config
from .hotspots import (
    FACTOR_WINDOW_DAYS,
    TYPE_LABELS,
    TYPE_TO_SECTOR_TYPE,
    _build_group_lifecycle,
    _has_benchmark_for_day,
    is_confirmed_candidate,
)
from .lifecycle import ACTIVE_STAGES, SectorLifecycle, summarize_lifecycle_stats
from .scoring import BenchmarkDaily, HotspotScore, ModelVersion, SectorSeries


HORIZONS = (3, 5, 10)
STILL_ACTIVE_STAGES = frozenset({"启动", "发酵", "高潮", "分歧"})


def _forward_excess_return(
    sector_closes: Mapping[date, float | None],
    benchmark_closes: Mapping[date, float | None],
    calendar: Sequence[date],
    start_index: int,
    horizon: int,
) -> float | None:
    end_index = start_index + horizon
    if end_index >= len(calendar):
        return None
    d0, d1 = calendar[start_index], calendar[end_index]
    s0, s1 = sector_closes.get(d0), sector_closes.get(d1)
    b0, b1 = benchmark_closes.get(d0), benchmark_closes.get(d1)
    if (
        s0 is None or s1 is None or b0 is None or b1 is None
        or s0 <= 0 or s1 <= 0 or b0 <= 0 or b1 <= 0
    ):
        return None
    return (s1 / s0 - 1.0) - (b1 / b0 - 1.0)


def _forward_max_drawdown(
    sector_closes: Mapping[date, float | None],
    calendar: Sequence[date],
    start_index: int,
    horizon: int,
) -> float | None:
    """Return positive drawdown magnitude in [0, 1] over [t, t+horizon]; lower is better."""
    end_index = start_index + horizon
    if end_index >= len(calendar):
        return None
    path = [sector_closes.get(calendar[idx]) for idx in range(start_index, end_index + 1)]
    if any(value is None or value <= 0 or not math.isfinite(value) for value in path):
        return None
    peak = path[0]
    max_dd = 0.0
    for price in path[1:]:
        if price > peak:
            peak = price
        dd = (peak - price) / peak
        if dd > max_dd:
            max_dd = dd
    return max_dd


def _summarize_samples(
    selected_by_date: Mapping[date, list[str]],
    *,
    sector_closes_map: Mapping[str, Mapping[date, float | None]],
    benchmark_closes: Mapping[date, float | None],
    lifecycles: Mapping[str, SectorLifecycle],
    calendar: Sequence[date],
) -> dict[str, Any]:
    date_to_index = {day: idx for idx, day in enumerate(calendar)}
    lifecycle_by_day: dict[str, dict[date, str]] = {
        sid: {pt.trade_date: pt.confirmed_stage for pt in lc.history}
        for sid, lc in lifecycles.items()
    }

    excess_by_h: dict[int, list[float]] = {h: [] for h in HORIZONS}
    dd_by_h: dict[int, list[float]] = {h: [] for h in HORIZONS}
    still_active_flags: list[bool] = []
    total_samples = 0
    active_dates = 0

    for day, sector_ids in sorted(selected_by_date.items()):
        if not sector_ids:
            continue
        active_dates += 1
        start_index = date_to_index[day]
        for sid in sector_ids:
            total_samples += 1
            closes = sector_closes_map.get(sid, {})
            for h in HORIZONS:
                ex = _forward_excess_return(closes, benchmark_closes, calendar, start_index, h)
                if ex is not None:
                    excess_by_h[h].append(ex)
                dd = _forward_max_drawdown(closes, calendar, start_index, h)
                if dd is not None:
                    dd_by_h[h].append(dd)
            if start_index + 5 < len(calendar):
                day5 = calendar[start_index + 5]
                stage5 = lifecycle_by_day.get(sid, {}).get(day5)
                if stage5 is not None and stage5 != "未知":
                    still_active_flags.append(stage5 in STILL_ACTIVE_STAGES)

    horizons_summary: dict[str, dict[str, Any]] = {}
    for h in HORIZONS:
        ex_vals = excess_by_h[h]
        dd_vals = dd_by_h[h]
        horizons_summary[f"{h}d"] = {
            "sample_count": len(ex_vals),
            "median_excess_return": round(float(median(ex_vals)), 6) if ex_vals else None,
            "positive_excess_ratio": (
                round(sum(v > 0 for v in ex_vals) / len(ex_vals), 4) if ex_vals else None
            ),
            "drawdown_sample_count": len(dd_vals),
            "median_max_drawdown": round(float(median(dd_vals)), 6) if dd_vals else None,
        }

    return {
        "sample_count": total_samples,
        "date_count": active_dates,
        "horizons": horizons_summary,
        "still_active_5d_sample_count": len(still_active_flags),
        "still_active_5d_ratio": (
            round(sum(still_active_flags) / len(still_active_flags), 4)
            if still_active_flags
            else None
        ),
    }


def _evaluate_promotion(
    validation_candidate: Mapping[str, Any],
    validation_baseline: Mapping[str, Any],
    *,
    config: Config,
    is_point_in_time_catalog: bool,
) -> dict[str, Any]:
    cand_5d = validation_candidate["horizons"]["5d"]
    base_5d = validation_baseline["horizons"]["5d"]
    sample_count = cand_5d["sample_count"]
    active_count = validation_candidate["still_active_5d_sample_count"]

    enough_samples = sample_count >= config.validation_min_samples and active_count >= config.validation_min_samples
    excess_improved = (
        cand_5d["median_excess_return"] is not None
        and base_5d["median_excess_return"] is not None
        and cand_5d["median_excess_return"] > base_5d["median_excess_return"]
    )
    persistence_improved = (
        validation_candidate["still_active_5d_ratio"] is not None
        and validation_baseline["still_active_5d_ratio"] is not None
        and validation_candidate["still_active_5d_ratio"] > validation_baseline["still_active_5d_ratio"]
    )
    drawdown_not_worsened = (
        cand_5d["median_max_drawdown"] is not None
        and base_5d["median_max_drawdown"] is not None
        and cand_5d["median_max_drawdown"] <= base_5d["median_max_drawdown"]
    )

    unmet: list[str] = []
    if not is_point_in_time_catalog:
        unmet.append("当前为当前目录回放，缺少历史点时目录与成分，不可作为正式验证晋级依据")
    if not enough_samples:
        unmet.append(
            f"独立验证期 5 日有效样本数不足（当前 {sample_count} / 活跃样本 {active_count}，"
            f"阈值 {config.validation_min_samples}）"
        )
    if not excess_improved:
        unmet.append("独立验证期 5 日超额收益中位数未优于同数量单日涨幅对照")
    if not persistence_improved:
        unmet.append("独立验证期 5 日仍活跃比例未优于同数量单日涨幅对照")
    if not drawdown_not_worsened:
        unmet.append("独立验证期 5 日最大回撤中位数劣于对照或样本不足")

    eligible = not unmet
    return {
        "status": "eligible_for_promotion" if eligible else "research_only",
        "label": "通过研究验证门槛" if eligible else "研究观察",
        "checks": {
            "point_in_time_catalog_verified": is_point_in_time_catalog,
            "sufficient_samples": enough_samples,
            "excess_5d_median_improved": excess_improved,
            "still_active_5d_improved": persistence_improved,
            "max_drawdown_5d_not_worsened": drawdown_not_worsened,
        },
        "sample_count_5d": sample_count,
        "min_required_samples": config.validation_min_samples,
        "unmet_reasons": unmet,
    }


def run_rolling_validation(
    series_by_type: Mapping[str, Sequence[SectorSeries]],
    benchmark: Sequence[BenchmarkDaily],
    trading_days: Sequence[date],
    *,
    config: Config | None = None,
    model_version: ModelVersion = "light_v1",
    split_date: date | None = None,
    calibration_ratio: float = 0.5,
    breadth_by_date: Mapping[tuple[date, str], tuple[float | None, float | None, float | None]] | None = None,
    is_point_in_time_catalog: bool = False,
) -> dict[str, Any]:
    """Run time-split rolling validation comparing candidates against matched same-day top gainers."""
    if not 0 < calibration_ratio < 1:
        raise ValueError("calibration_ratio must be in (0, 1)")
    cfg = config or Config()
    calendar = sorted(set(trading_days))
    if len(calendar) <= FACTOR_WINDOW_DAYS:
        raise ValueError(f"交易日历不足：至少需要 {FACTOR_WINDOW_DAYS + 1} 个交易日")

    scorable_dates = calendar[FACTOR_WINDOW_DAYS:]
    benchmark_by_date = {bar.trade_date: bar for bar in benchmark}
    benchmark_closes = {bar.trade_date: bar.close for bar in benchmark}

    if split_date is not None:
        calibration_dates = [day for day in scorable_dates if day <= split_date]
        validation_dates = [day for day in scorable_dates if day > split_date]
    else:
        cut = max(1, int(len(scorable_dates) * calibration_ratio))
        calibration_dates = scorable_dates[:cut]
        validation_dates = scorable_dates[cut:]

    replay_label = "历史点时目录" if is_point_in_time_catalog else "当前目录回放"
    groups_result: dict[str, Any] = {}

    for type_name, sectors in series_by_type.items():
        lifecycles, daily_scores = _build_group_lifecycle(
            sectors,
            calendar,
            scorable_dates,
            benchmark_by_date=benchmark_by_date,
            breadth_by_date=breadth_by_date,
            config=cfg,
            model_version=model_version,
        )
        sector_closes_map = {
            sector.sector_id: {bar.trade_date: bar.close for bar in sector.daily}
            for sector in sectors
        }
        sector_pct_map = {
            sector.sector_id: {bar.trade_date: bar.pct_change for bar in sector.daily}
            for sector in sectors
        }

        def evaluate_period(period_dates: Sequence[date]) -> dict[str, Any]:
            cand_selected: dict[date, list[str]] = {}
            base_selected: dict[date, list[str]] = {}
            for day in period_dates:
                day_index = calendar.index(day)
                window = calendar[day_index - FACTOR_WINDOW_DAYS + 1 : day_index + 1]
                if not _has_benchmark_for_day(benchmark_by_date, window):
                    continue
                scores_map = daily_scores.get(day, {})
                confirmed = [
                    item for item in scores_map.values()
                    if isinstance(item, HotspotScore) and is_confirmed_candidate(item, cfg)
                ]
                confirmed.sort(key=lambda item: (-(item.total_score or -1.0), item.sector_id))
                selected_candidates = [item.sector_id for item in confirmed[: cfg.candidate_top_n]]
                k = len(selected_candidates)
                if k == 0:
                    continue
                # Same-group, same-date, same-count single-day top gainers baseline
                daily_gainers = [
                    (sid, pct)
                    for sid in sector_pct_map
                    if (pct := sector_pct_map[sid].get(day)) is not None
                ]
                daily_gainers.sort(key=lambda pair: (-pair[1], pair[0]))
                selected_baseline = [sid for sid, _ in daily_gainers[:k]]
                cand_selected[day] = selected_candidates
                base_selected[day] = selected_baseline

            return {
                "start_date": period_dates[0].isoformat() if period_dates else None,
                "end_date": period_dates[-1].isoformat() if period_dates else None,
                "trading_day_count": len(period_dates),
                "candidates": _summarize_samples(
                    cand_selected,
                    sector_closes_map=sector_closes_map,
                    benchmark_closes=benchmark_closes,
                    lifecycles=lifecycles,
                    calendar=calendar,
                ),
                "same_day_top_baseline": _summarize_samples(
                    base_selected,
                    sector_closes_map=sector_closes_map,
                    benchmark_closes=benchmark_closes,
                    lifecycles=lifecycles,
                    calendar=calendar,
                ),
            }

        calibration_summary = evaluate_period(calibration_dates)
        validation_summary = evaluate_period(validation_dates)
        promotion = _evaluate_promotion(
            validation_summary["candidates"],
            validation_summary["same_day_top_baseline"],
            config=cfg,
            is_point_in_time_catalog=is_point_in_time_catalog,
        )
        groups_result[type_name] = {
            "type": type_name,
            "label": TYPE_LABELS.get(type_name, type_name),
            "sector_type": TYPE_TO_SECTOR_TYPE.get(type_name, type_name),
            "calibration": calibration_summary,
            "validation": validation_summary,
            "stage_stats": summarize_lifecycle_stats(list(lifecycles.values())),
            "promotion": promotion,
        }

    return {
        "schema_version": 1,
        "model_version": model_version,
        "replay_label": replay_label,
        "is_point_in_time_catalog": is_point_in_time_catalog,
        "frozen_parameters": cfg.hotspot_parameters(),
        "split": {
            "calibration_dates": [day.isoformat() for day in calibration_dates],
            "validation_dates": [day.isoformat() for day in validation_dates],
            "split_date": calibration_dates[-1].isoformat() if calibration_dates else None,
        },
        "groups": groups_result,
    }
