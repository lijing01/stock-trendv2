"""Offline TDX hotspot candidate board, quality gates, and lifecycle pipeline."""

from __future__ import annotations

from copy import deepcopy
import csv
from datetime import date, datetime
import hashlib
import json
import math
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..config import Config
from .calendar import SHANGHAI, is_final_date
from .lifecycle import (
    ACTIVE_STAGES,
    SectorLifecycle,
    StageObservation,
    confirm_lifecycle,
    summarize_lifecycle_stats,
)
from .scoring import (
    BasicObservation,
    BenchmarkDaily,
    HotspotScore,
    ModelVersion,
    SectorDaily,
    SectorSeries,
    observe_basic,
    score_hotspots,
)


TYPE_LABELS = {"GN": "概念板块", "HY": "行业板块"}
TYPE_TO_SECTOR_TYPE = {"GN": "concept", "HY": "industry"}
FACTOR_WINDOW_DAYS = 23
SAME_SOURCE_DISCLOSURE = (
    "同源检查（两个批次均来自 easy_tdx），仅校验同源前后批次收盘值与前收/历史值一致性，"
    "不等同于独立第三方行情一致性验证。"
)


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _finite_positive(value: Any) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) and parsed > 0 else None


def _finite_nonnegative(value: Any) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) and parsed >= 0 else None


def _optional_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    parsed = float(value)
    return parsed if math.isfinite(parsed) else None


def _aware_datetime(value: datetime | str, field: str) -> datetime:
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    if parsed.tzinfo is None:
        raise ValueError(f"{field} 必须包含时区")
    return parsed.astimezone(SHANGHAI)


def _csv_rows(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def load_benchmark_csv(
    path: Path,
    *,
    known_at: datetime | None = None,
) -> list[BenchmarkDaily]:
    """Load traceable benchmark CSV following cli.py's trade_date,close,available_at contract."""
    rows = _csv_rows(path)
    required = {"trade_date", "close", "available_at"}
    if not rows or not required.issubset(rows[0]):
        raise ValueError("基准 CSV 必须包含 trade_date,close,available_at 列")
    cutoff = _aware_datetime(known_at, "known_at") if known_at is not None else None
    seen: set[date] = set()
    bars: list[BenchmarkDaily] = []
    for row in rows:
        day = date.fromisoformat(row["trade_date"])
        if day in seen:
            raise ValueError(f"基准 CSV 存在重复日期: {day}")
        seen.add(day)
        available_at = _aware_datetime(row["available_at"], "benchmark.available_at")
        if cutoff is not None and available_at > cutoff:
            continue
        bars.append(BenchmarkDaily(day, _finite_positive(row["close"])))
    return sorted(bars, key=lambda item: item.trade_date)


def load_breadth_csv(
    path: Path,
    *,
    known_at: datetime | None = None,
) -> dict[tuple[date, str], tuple[float | None, float | None, float | None]]:
    """Load optional constituent breadth CSV following cli.py's contract."""
    rows = _csv_rows(path)
    required = {
        "trade_date",
        "sector_id",
        "rising_member_ratio",
        "above_ma10_member_ratio",
        "breadth_coverage",
        "available_at",
    }
    if not rows or not required.issubset(rows[0]):
        raise ValueError("广度 CSV 字段不完整")
    cutoff = _aware_datetime(known_at, "known_at") if known_at is not None else None
    seen: set[tuple[date, str]] = set()
    result: dict[tuple[date, str], tuple[float | None, float | None, float | None]] = {}
    for row in rows:
        day = date.fromisoformat(row["trade_date"])
        sector_id = str(row["sector_id"])
        key = (day, sector_id)
        if key in seen:
            raise ValueError(f"广度 CSV 存在重复记录: {day}/{sector_id}")
        seen.add(key)
        available_at = _aware_datetime(row["available_at"], "breadth.available_at")
        if cutoff is not None and available_at > cutoff:
            continue
        result[key] = (
            _optional_float(row["rising_member_ratio"]),
            _optional_float(row["above_ma10_member_ratio"]),
            _optional_float(row["breadth_coverage"]),
        )
    return result


def compute_catalog_fingerprint(catalogs: Mapping[str, Mapping[str, str]]) -> str:
    canonical = {
        kind: sorted((code, name) for code, name in catalogs.get(kind, {}).items())
        for kind in sorted(TYPE_LABELS)
    }
    payload = json.dumps(canonical, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _load_catalog(raw_dir: Path, type_name: str) -> dict[str, str]:
    catalog = _read_json(raw_dir / f"catalog_{type_name}.json")
    sectors: dict[str, str] = {}
    for item in catalog:
        code, name = str(item.get("code", "")), str(item.get("name", ""))
        if not code or not name or code in sectors:
            raise ValueError(f"{type_name} 目录存在空值或重复代码: {code}")
        sectors[code] = name
    return sectors


def _load_raw_bars(raw_dir: Path, type_name: str, code: str) -> dict[date, tuple[float | None, float | None]]:
    path = raw_dir / f"bars_{type_name}_{code}.json"
    if not path.exists():
        return {}
    bars: dict[date, tuple[float | None, float | None]] = {}
    for row in _read_json(path):
        day = date.fromisoformat(str(row.get("datetime", ""))[:10])
        if day in bars:
            raise ValueError(f"{type_name}/{code} 日线日期重复: {day}")
        bars[day] = (_finite_positive(row.get("close")), _finite_nonnegative(row.get("amount")))
    return bars


def load_tdx_probe_series(
    raw_dir: Path,
    trading_days: Sequence[date],
    *,
    as_of: date,
    include_as_of: bool = True,
    source: str = "tdx",
) -> tuple[list[date], dict[str, dict[str, str]], dict[str, list[SectorSeries]], str]:
    """Load TDX probe files into SectorSeries using rotation_report.py close-to-close rules."""
    calendar = sorted({
        day for day in trading_days
        if day < as_of or (include_as_of and day == as_of)
    })
    previous = {calendar[index]: calendar[index - 1] for index in range(1, len(calendar))}
    catalogs: dict[str, dict[str, str]] = {}
    series_by_type: dict[str, list[SectorSeries]] = {}

    for type_name in TYPE_LABELS:
        sectors = _load_catalog(raw_dir, type_name)
        catalogs[type_name] = sectors
        sector_type = TYPE_TO_SECTOR_TYPE[type_name]
        items: list[SectorSeries] = []
        for code in sorted(sectors):
            raw_bars = _load_raw_bars(raw_dir, type_name, code)
            daily: list[SectorDaily] = []
            for day in calendar:
                entry = raw_bars.get(day)
                if entry is None:
                    continue
                close_value, amount_value = entry
                prior_day = previous.get(day)
                prior_close = raw_bars.get(prior_day, (None, None))[0] if prior_day else None
                pct_change = (
                    (close_value / prior_close - 1) * 100
                    if close_value is not None and prior_close is not None
                    else None
                )
                daily.append(
                    SectorDaily(
                        trade_date=day,
                        close=close_value,
                        amount=amount_value,
                        pct_change=pct_change,
                    )
                )
            items.append(
                SectorSeries(
                    source=source,
                    sector_type=sector_type,
                    sector_id=code,
                    sector_name=sectors[code],
                    daily=tuple(daily),
                )
            )
        series_by_type[type_name] = items

    fingerprint = compute_catalog_fingerprint(catalogs)
    return calendar, catalogs, series_by_type, fingerprint


def compare_close_consistency(
    close_raw_dir: Path,
    next_raw_dir: Path,
    trade_date: date,
    *,
    tolerance: float = 1e-4,
) -> dict[str, Any]:
    """Same-source close consistency check against next batch's pre_close and historical bar."""
    groups: dict[str, Any] = {}
    for type_name in TYPE_LABELS:
        close_catalog = _load_catalog(close_raw_dir, type_name)
        next_catalog_raw = _read_json(next_raw_dir / f"catalog_{type_name}.json")
        next_pre_close: dict[str, float | None] = {}
        for item in next_catalog_raw:
            code = str(item.get("code", ""))
            if code and code not in next_pre_close:
                next_pre_close[code] = _finite_positive(item.get("pre_close"))

        bar_checked = bar_matched = bar_mismatched = bar_missing = 0
        pre_checked = pre_matched = pre_mismatched = pre_missing = 0
        bar_max_abs = 0.0
        bar_max_rel = 0.0
        pre_max_abs = 0.0
        pre_max_rel = 0.0
        bar_samples: list[dict[str, Any]] = []
        pre_samples: list[dict[str, Any]] = []

        for code in sorted(close_catalog):
            close_bars = _load_raw_bars(close_raw_dir, type_name, code)
            close_val = close_bars.get(trade_date, (None, None))[0]
            next_bars = _load_raw_bars(next_raw_dir, type_name, code)
            next_hist_val = next_bars.get(trade_date, (None, None))[0]
            pre_val = next_pre_close.get(code)

            if close_val is None or next_hist_val is None:
                bar_missing += 1
            else:
                bar_checked += 1
                abs_diff = abs(close_val - next_hist_val)
                rel_diff = abs_diff / close_val if close_val else 0.0
                bar_max_abs = max(bar_max_abs, abs_diff)
                bar_max_rel = max(bar_max_rel, rel_diff)
                if rel_diff <= tolerance:
                    bar_matched += 1
                else:
                    bar_mismatched += 1
                    if len(bar_samples) < 10:
                        bar_samples.append({
                            "sector_id": code,
                            "sector_name": close_catalog[code],
                            "close_batch_value": close_val,
                            "next_batch_bar_value": next_hist_val,
                            "abs_diff": round(abs_diff, 6),
                            "rel_diff": round(rel_diff, 6),
                        })

            if close_val is None or pre_val is None:
                pre_missing += 1
            else:
                pre_checked += 1
                abs_diff = abs(close_val - pre_val)
                rel_diff = abs_diff / close_val if close_val else 0.0
                pre_max_abs = max(pre_max_abs, abs_diff)
                pre_max_rel = max(pre_max_rel, rel_diff)
                if rel_diff <= tolerance:
                    pre_matched += 1
                else:
                    pre_mismatched += 1
                    if len(pre_samples) < 10:
                        pre_samples.append({
                            "sector_id": code,
                            "sector_name": close_catalog[code],
                            "close_batch_value": close_val,
                            "next_batch_pre_close": pre_val,
                            "abs_diff": round(abs_diff, 6),
                            "rel_diff": round(rel_diff, 6),
                        })

        groups[type_name] = {
            "label": TYPE_LABELS[type_name],
            "expected_count": len(close_catalog),
            "vs_next_historical_bar": {
                "checked": bar_checked,
                "matched": bar_matched,
                "mismatched": bar_mismatched,
                "missing": bar_missing,
                "max_abs_diff": round(bar_max_abs, 6),
                "max_rel_diff": round(bar_max_rel, 6),
                "mismatches_sample": bar_samples,
            },
            "vs_next_catalog_pre_close": {
                "checked": pre_checked,
                "matched": pre_matched,
                "mismatched": pre_mismatched,
                "missing": pre_missing,
                "max_abs_diff": round(pre_max_abs, 6),
                "max_rel_diff": round(pre_max_rel, 6),
                "mismatches_sample": pre_samples,
            },
        }

    return {
        "check_type": "same_source_check",
        "trade_date": trade_date.isoformat(),
        "close_batch": str(close_raw_dir),
        "compare_batch": str(next_raw_dir),
        "tolerance": tolerance,
        "disclosure": SAME_SOURCE_DISCLOSURE,
        "groups": groups,
    }


def is_confirmed_candidate(score: HotspotScore, config: Config) -> bool:
    if score.total_score is None:
        return False
    if (
        score.persistence_count is None
        or score.persistence_count < config.candidate_min_persistence_count
    ):
        return False
    if score.rs_score is None or score.rs_score < config.candidate_min_rs_score:
        return False
    if config.candidate_require_positive_excess:
        if (
            score.r5_excess is None
            or score.r10_excess is None
            or score.r5_excess <= 0
            or score.r10_excess <= 0
        ):
            return False
    return True


def _slice_series(
    sectors: Sequence[SectorSeries],
    cutoff: date,
    breadth_by_date: Mapping[tuple[date, str], tuple[float | None, float | None, float | None]] | None = None,
) -> list[SectorSeries]:
    result: list[SectorSeries] = []
    for sector in sectors:
        bars = tuple(bar for bar in sector.daily if bar.trade_date <= cutoff)
        ratios = (
            breadth_by_date.get((cutoff, sector.sector_id), (None, None, None))
            if breadth_by_date
            else (None, None, None)
        )
        result.append(
            SectorSeries(
                source=sector.source,
                sector_type=sector.sector_type,
                sector_id=sector.sector_id,
                sector_name=sector.sector_name,
                daily=bars,
                rising_member_ratio=ratios[0],
                above_ma10_member_ratio=ratios[1],
                breadth_coverage=ratios[2],
            )
        )
    return result


def _has_benchmark_for_day(benchmark_by_date: Mapping[date, BenchmarkDaily], window: Sequence[date]) -> bool:
    if len(window) < 11:
        return False
    required = (window[-1], window[-6], window[-11])
    for day in required:
        bar = benchmark_by_date.get(day)
        if bar is None or bar.close is None or bar.close <= 0:
            return False
    return True


def _daily_valid_counts(
    sectors: Sequence[SectorSeries],
    dates: Sequence[date],
    *,
    require_pct_change: bool = True,
) -> dict[date, int]:
    by_sector = {
        sector.sector_id: {bar.trade_date: bar for bar in sector.daily}
        for sector in sectors
    }
    counts: dict[date, int] = {}
    for day in dates:
        valid = 0
        for bars in by_sector.values():
            bar = bars.get(day)
            if bar is None or bar.close is None or bar.close <= 0:
                continue
            if require_pct_change and bar.pct_change is None:
                continue
            valid += 1
        counts[day] = valid
    return counts


def _evaluate_group_quality(
    type_name: str,
    sectors: Sequence[SectorSeries],
    calendar: Sequence[date],
    *,
    close_as_of: date | None,
    config: Config,
    known_at: datetime | None,
    report_status: str,
    collection_started_at: str | None,
    collection_finished_at: str | None,
) -> dict[str, Any]:
    expected = len(sectors)
    issues: list[str] = []
    if expected == 0:
        issues.append("板块目录为空")
    if close_as_of is None:
        issues.append("缺少可用收盘交易日")
        return {
            "type": type_name,
            "label": TYPE_LABELS[type_name],
            "status": "insufficient_data",
            "passed": False,
            "expected_count": expected,
            "valid_count": 0,
            "coverage": 0.0,
            "min_coverage": 0.0,
            "coverage_threshold": config.coverage_threshold,
            "window_days_loaded": 0,
            "required_window_days": FACTOR_WINDOW_DAYS,
            "prior_close_date": None,
            "collection_started_at": collection_started_at,
            "collection_finished_at": collection_finished_at,
            "missing_dates": [],
            "low_coverage_dates": [],
            "issues": issues,
        }

    if known_at is not None and report_status == "close" and not is_final_date(close_as_of, known_at):
        issues.append(f"无法确认 {close_as_of.isoformat()} 收盘口径（采集/截止时间早于 16:00）")

    if close_as_of not in calendar:
        issues.append(f"收盘交易日 {close_as_of.isoformat()} 不在交易日历中")
        end_index = -1
    else:
        end_index = calendar.index(close_as_of)

    if end_index < FACTOR_WINDOW_DAYS:
        issues.append(
            f"交易日不足：需要至少 {FACTOR_WINDOW_DAYS} 个交易日及首个计算日的前一收盘"
            f"（共 {FACTOR_WINDOW_DAYS + 1} 个交易日），当前仅 {end_index + 1} 个"
        )
        window_days = list(calendar[: end_index + 1]) if end_index >= 0 else []
        prior_close_date = None
    else:
        window_days = list(calendar[end_index - FACTOR_WINDOW_DAYS + 1 : end_index + 1])
        prior_close_date = calendar[end_index - FACTOR_WINDOW_DAYS]

    window_counts = _daily_valid_counts(sectors, window_days, require_pct_change=True)
    prior_count = (
        _daily_valid_counts(sectors, [prior_close_date], require_pct_change=False).get(prior_close_date, 0)
        if prior_close_date is not None
        else 0
    )

    missing_dates: list[str] = []
    low_coverage_dates: list[dict[str, Any]] = []
    coverages: list[float] = []

    if prior_close_date is not None and expected > 0:
        prior_cov = prior_count / expected
        coverages.append(prior_cov)
        if prior_count == 0:
            missing_dates.append(prior_close_date.isoformat())
            issues.append(f"缺少首个计算日所需前一收盘({prior_close_date.isoformat()})")
        elif prior_cov < config.coverage_threshold:
            low_coverage_dates.append({
                "trade_date": prior_close_date.isoformat(),
                "valid_count": prior_count,
                "expected_count": expected,
                "coverage": round(prior_cov, 4),
                "role": "prior_close",
            })
            issues.append(
                f"前一收盘日 {prior_close_date.isoformat()} 覆盖率不足 "
                f"({prior_count}/{expected}={prior_cov:.1%})"
            )

    for day in window_days:
        valid = window_counts.get(day, 0)
        cov = valid / expected if expected else 0.0
        coverages.append(cov)
        if valid == 0:
            missing_dates.append(day.isoformat())
        elif cov < config.coverage_threshold:
            low_coverage_dates.append({
                "trade_date": day.isoformat(),
                "valid_count": valid,
                "expected_count": expected,
                "coverage": round(cov, 4),
                "role": "factor_window",
            })

    if missing_dates:
        issues.append("缺失交易日数据：" + ",".join(missing_dates))
    if low_coverage_dates:
        issues.append(
            f"存在 {len(low_coverage_dates)} 个交易日覆盖率低于阈值 {config.coverage_threshold:.0%}"
        )

    latest_valid = window_counts.get(close_as_of, 0)
    latest_coverage = latest_valid / expected if expected else 0.0
    min_coverage = min(coverages) if coverages else 0.0
    passed = not issues

    return {
        "type": type_name,
        "label": TYPE_LABELS[type_name],
        "status": "ok" if passed else "insufficient_data",
        "passed": passed,
        "expected_count": expected,
        "valid_count": latest_valid,
        "coverage": round(latest_coverage, 4),
        "min_coverage": round(min_coverage, 4),
        "coverage_threshold": config.coverage_threshold,
        "window_days_loaded": len(window_days),
        "required_window_days": FACTOR_WINDOW_DAYS,
        "prior_close_date": prior_close_date.isoformat() if prior_close_date else None,
        "collection_started_at": collection_started_at,
        "collection_finished_at": collection_finished_at,
        "missing_dates": missing_dates,
        "low_coverage_dates": low_coverage_dates,
        "issues": issues,
    }


def _round_opt(value: float | None, digits: int = 6) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return round(float(value), digits)


def _format_candidate_row(
    score: HotspotScore,
    lifecycle: SectorLifecycle | None,
    breadth_ratios: tuple[float | None, float | None, float | None],
    *,
    data_status: str,
) -> dict[str, Any]:
    latest = lifecycle.latest if lifecycle else None
    return {
        "sector_id": score.sector_id,
        "sector_name": score.sector_name,
        "model_version": score.model_version,
        "total_score": _round_opt(score.total_score, 2),
        "current_rank": _round_opt(score.current_rank, 1),
        "r3": _round_opt(score.r3, 6),
        "r5": _round_opt(score.r5, 6),
        "r10": _round_opt(score.r10, 6),
        "r5_excess": _round_opt(score.r5_excess, 6),
        "r10_excess": _round_opt(score.r10_excess, 6),
        "rs_score": _round_opt(score.rs_score, 2),
        "persistence_count": score.persistence_count,
        "persistence_score": _round_opt(score.persistence_score, 2),
        "trend_score": _round_opt(score.trend_score, 2),
        "amount_ratio": _round_opt(score.amount_ratio, 4),
        "amount_score": _round_opt(score.amount_score, 2),
        "breadth_score": _round_opt(score.breadth_score, 2),
        "rising_member_ratio": _round_opt(breadth_ratios[0], 4),
        "above_ma10_member_ratio": _round_opt(breadth_ratios[1], 4),
        "breadth_coverage": _round_opt(breadth_ratios[2], 4),
        "raw_signal": latest.raw_signal if latest else score.stage,
        "stage_evidence": list(latest.raw_reasons if latest else score.stage_reasons),
        "confirmed_stage": latest.confirmed_stage if latest else score.stage,
        "confirmation_status": latest.confirmation_status if latest else "单日",
        "stage_start_date": (
            latest.stage_start_date.isoformat() if latest and latest.stage_start_date else None
        ),
        "stage_start_unknown": latest.stage_start_unknown if latest else True,
        "duration_trading_days": latest.duration_trading_days if latest else None,
        "observed_duration_days": latest.observed_duration_days if latest else 1,
        "last_confirmed_stage": latest.last_confirmed_stage if latest else None,
        "last_confirmed_date": (
            latest.last_confirmed_date.isoformat() if latest and latest.last_confirmed_date else None
        ),
        "is_today_unknown": latest.is_today_unknown if latest else (score.stage == "未知"),
        "is_refermentation": latest.is_refermentation if latest else False,
        "change_reason": latest.change_reason if latest else "",
        "status_note": latest.status_note if latest else "",
        "missing_factors": list(score.missing_factors),
        "data_status": data_status,
    }


def _format_basic_row(
    obs: BasicObservation,
    lifecycle: SectorLifecycle | None,
    breadth_ratios: tuple[float | None, float | None, float | None],
    *,
    data_status: str,
) -> dict[str, Any]:
    latest = lifecycle.latest if lifecycle else None
    return {
        "sector_id": obs.sector_id,
        "sector_name": obs.sector_name,
        "model_version": "basic_observation",
        "total_score": None,
        "current_rank": _round_opt(obs.current_rank, 1),
        "r3": _round_opt(obs.r3, 6),
        "r5": _round_opt(obs.r5, 6),
        "r10": _round_opt(obs.r10, 6),
        "r5_excess": None,
        "r10_excess": None,
        "rs_score": None,
        "persistence_count": obs.persistence_count,
        "persistence_score": _round_opt(obs.persistence_score, 2),
        "trend_score": _round_opt(obs.trend_score, 2),
        "amount_ratio": _round_opt(obs.amount_ratio, 4),
        "amount_score": None,
        "breadth_score": _round_opt(obs.breadth_score, 2),
        "rising_member_ratio": _round_opt(breadth_ratios[0], 4),
        "above_ma10_member_ratio": _round_opt(breadth_ratios[1], 4),
        "breadth_coverage": _round_opt(breadth_ratios[2], 4),
        "raw_signal": latest.raw_signal if latest else obs.stage,
        "stage_evidence": list(latest.raw_reasons if latest else obs.stage_reasons),
        "confirmed_stage": latest.confirmed_stage if latest else obs.stage,
        "confirmation_status": latest.confirmation_status if latest else "单日",
        "stage_start_date": (
            latest.stage_start_date.isoformat() if latest and latest.stage_start_date else None
        ),
        "stage_start_unknown": latest.stage_start_unknown if latest else True,
        "duration_trading_days": latest.duration_trading_days if latest else None,
        "observed_duration_days": latest.observed_duration_days if latest else 1,
        "last_confirmed_stage": latest.last_confirmed_stage if latest else None,
        "last_confirmed_date": (
            latest.last_confirmed_date.isoformat() if latest and latest.last_confirmed_date else None
        ),
        "is_today_unknown": latest.is_today_unknown if latest else (obs.stage == "未知"),
        "is_refermentation": latest.is_refermentation if latest else False,
        "change_reason": latest.change_reason if latest else "",
        "status_note": latest.status_note if latest else "",
        "missing_factors": list(obs.missing_factors),
        "data_status": data_status,
    }


def _build_group_lifecycle(
    sectors: Sequence[SectorSeries],
    calendar: Sequence[date],
    history_dates: Sequence[date],
    *,
    benchmark_by_date: Mapping[date, BenchmarkDaily],
    breadth_by_date: Mapping[tuple[date, str], tuple[float | None, float | None, float | None]] | None,
    config: Config,
    model_version: ModelVersion | None,
) -> tuple[dict[str, SectorLifecycle], dict[date, dict[str, HotspotScore | BasicObservation]]]:
    """Compute strictly causal day-by-day scores and confirmed lifecycle history."""
    expected = len(sectors)
    valid_counts = _daily_valid_counts(sectors, history_dates, require_pct_change=True)
    obs_by_sector: dict[str, list[StageObservation]] = {sector.sector_id: [] for sector in sectors}
    daily_scores: dict[date, dict[str, HotspotScore | BasicObservation]] = {}

    for day in history_dates:
        day_index = calendar.index(day)
        window = calendar[day_index - FACTOR_WINDOW_DAYS + 1 : day_index + 1]
        cov = valid_counts.get(day, 0) / expected if expected else 0.0
        if cov < config.coverage_threshold:
            daily_scores[day] = {}
            for sector in sectors:
                obs_by_sector[sector.sector_id].append(
                    StageObservation(
                        trade_date=day,
                        raw_signal="未知",
                        raw_reasons=(f"当日覆盖率不足({cov:.1%}<{config.coverage_threshold:.0%})",),
                        data_available=False,
                    )
                )
            continue

        sliced = _slice_series(sectors, day, breadth_by_date)
        day_calendar = calendar[: day_index + 1]
        if model_version is not None and _has_benchmark_for_day(benchmark_by_date, window):
            bench_slice = [
                bar for bar_day, bar in sorted(benchmark_by_date.items()) if bar_day <= day
            ]
            scored = score_hotspots(
                sliced,
                bench_slice,
                day_calendar,
                as_of=day,
                model_version=model_version,
                breadth_coverage_threshold=config.breadth_coverage_threshold,
            )
            by_id = {item.sector_id: item for item in scored}
            daily_scores[day] = by_id
            for sector in sectors:
                item = by_id.get(sector.sector_id)
                if item is None:
                    obs_by_sector[sector.sector_id].append(
                        StageObservation(
                            trade_date=day,
                            raw_signal="未知",
                            raw_reasons=("当日行情缺失",),
                            data_available=False,
                        )
                    )
                else:
                    obs_by_sector[sector.sector_id].append(
                        StageObservation(
                            trade_date=day,
                            raw_signal=item.stage,
                            raw_reasons=item.stage_reasons,
                            score=item.total_score,
                            current_rank=item.current_rank,
                            data_available=item.stage != "未知",
                        )
                    )
        else:
            observed = observe_basic(
                sliced,
                day_calendar,
                as_of=day,
                breadth_coverage_threshold=config.breadth_coverage_threshold,
            )
            by_id = {item.sector_id: item for item in observed}
            daily_scores[day] = by_id
            for sector in sectors:
                item = by_id.get(sector.sector_id)
                if item is None:
                    obs_by_sector[sector.sector_id].append(
                        StageObservation(
                            trade_date=day,
                            raw_signal="未知",
                            raw_reasons=("当日行情缺失",),
                            data_available=False,
                        )
                    )
                else:
                    obs_by_sector[sector.sector_id].append(
                        StageObservation(
                            trade_date=day,
                            raw_signal=item.stage,
                            raw_reasons=item.stage_reasons,
                            score=None,
                            current_rank=item.current_rank,
                            data_available=item.stage != "未知",
                        )
                    )

    lifecycles: dict[str, SectorLifecycle] = {}
    for sector in sectors:
        points = confirm_lifecycle(
            obs_by_sector[sector.sector_id],
            confirmation_days=config.lifecycle_confirmation_days,
        )
        lifecycles[sector.sector_id] = SectorLifecycle(
            source=sector.source,
            sector_type=sector.sector_type,
            sector_id=sector.sector_id,
            sector_name=sector.sector_name,
            history=tuple(points),
        )
    return lifecycles, daily_scores


def _load_summary_timestamps(
    raw_dir: Path | None,
    summary: Mapping[str, Any] | None,
) -> tuple[str | None, str | None]:
    if summary is None and raw_dir is not None:
        candidate = raw_dir.parent / "summary.json"
        if candidate.is_file():
            try:
                summary = _read_json(candidate)
            except (OSError, json.JSONDecodeError):
                summary = None
    if not isinstance(summary, Mapping):
        return None, None
    started = summary.get("started_at")
    finished = summary.get("finished_at")
    return (
        str(started) if started is not None else None,
        str(finished) if finished is not None else None,
    )


def build_hotspot_report(
    raw_dir: Path | None,
    trading_days: Sequence[date],
    *,
    as_of: date,
    report_status: str = "close",
    config: Config | None = None,
    benchmark: Sequence[BenchmarkDaily] | None = None,
    benchmark_path: Path | None = None,
    benchmark_name: str | None = None,
    breadth_path: Path | None = None,
    breadth_by_date: Mapping[tuple[date, str], tuple[float | None, float | None, float | None]] | None = None,
    known_at: datetime | None = None,
    summary: Mapping[str, Any] | None = None,
    same_source_check: dict[str, Any] | None = None,
    is_point_in_time_catalog: bool = False,
    source: str = "tdx",
    preloaded_series: tuple[
        list[date],
        dict[str, dict[str, str]],
        dict[str, list[SectorSeries]],
        str,
    ] | None = None,
    storage_note: str | None = None,
) -> dict[str, Any]:
    """Build reproducible closing hotspot candidate board, lifecycle history, and machine-readable JSON."""
    if report_status not in {"close", "intraday"}:
        raise ValueError("report_status 必须为 close 或 intraday")
    cfg = config or Config()
    started_at, finished_at = _load_summary_timestamps(raw_dir, summary)
    effective_known_at = known_at
    if effective_known_at is None and finished_at is not None:
        try:
            effective_known_at = _aware_datetime(finished_at, "summary.finished_at")
        except ValueError:
            effective_known_at = None

    sorted_cal = sorted(set(trading_days))
    if report_status == "intraday":
        closed_days = [day for day in sorted_cal if day < as_of]
        close_as_of = closed_days[-1] if closed_days else None
        intraday_date_str = as_of.isoformat()
    else:
        closed_days = [day for day in sorted_cal if day <= as_of]
        close_as_of = closed_days[-1] if closed_days else None
        intraday_date_str = None

    if benchmark is None and benchmark_path is None and cfg.benchmark_csv:
        benchmark_path = Path(cfg.benchmark_csv)
    if breadth_by_date is None and breadth_path is None and cfg.breadth_csv:
        breadth_path = Path(cfg.breadth_csv)

    resolved_benchmark_name = benchmark_name or (cfg.benchmark_name if benchmark_path or benchmark else None)
    benchmark_error: str | None = None
    if benchmark is not None:
        benchmark_bars = list(benchmark)
    elif benchmark_path is not None:
        if benchmark_path.is_file():
            benchmark_bars = load_benchmark_csv(benchmark_path, known_at=effective_known_at)
        else:
            benchmark_bars = []
            benchmark_error = f"基准文件不存在: {benchmark_path}"
    else:
        benchmark_bars = []
    benchmark_by_date = {bar.trade_date: bar for bar in benchmark_bars}

    breadth_map = dict(breadth_by_date) if breadth_by_date is not None else None
    breadth_error: str | None = None
    if breadth_map is None and breadth_path is not None:
        if breadth_path.is_file():
            breadth_map = load_breadth_csv(breadth_path, known_at=effective_known_at)
        else:
            breadth_error = f"广度文件不存在: {breadth_path}"

    if preloaded_series is not None:
        calendar, catalogs, series_by_type, catalog_fingerprint = preloaded_series
    elif close_as_of is not None:
        if raw_dir is None:
            raise ValueError("未提供 raw_dir 且未传入 preloaded_series")
        calendar, catalogs, series_by_type, catalog_fingerprint = load_tdx_probe_series(
            raw_dir,
            sorted_cal,
            as_of=close_as_of,
            include_as_of=True,
            source=source,
        )
    else:
        calendar = []
        catalogs = (
            {kind: _load_catalog(raw_dir, kind) for kind in TYPE_LABELS}
            if raw_dir is not None
            else {kind: {} for kind in TYPE_LABELS}
        )
        series_by_type = {kind: [] for kind in TYPE_LABELS}
        catalog_fingerprint = compute_catalog_fingerprint(catalogs)

    replay_label = "历史点时目录" if is_point_in_time_catalog else "当前目录回放"
    replay_code = "point_in_time_catalog" if is_point_in_time_catalog else "current_catalog_replay"

    quality_gates: dict[str, dict[str, Any]] = {}
    groups_output: dict[str, dict[str, Any]] = {}

    for type_name, label in TYPE_LABELS.items():
        sectors = series_by_type[type_name]
        gate = _evaluate_group_quality(
            type_name,
            sectors,
            calendar,
            close_as_of=close_as_of,
            config=cfg,
            known_at=effective_known_at,
            report_status=report_status,
            collection_started_at=started_at,
            collection_finished_at=finished_at,
        )
        quality_gates[type_name] = gate

        if not gate["passed"] or close_as_of is None:
            groups_output[type_name] = {
                "type": type_name,
                "label": label,
                "sector_type": TYPE_TO_SECTOR_TYPE[type_name],
                "trade_date": close_as_of.isoformat() if close_as_of else None,
                "data_status": f"insufficient_data|{replay_code}",
                "mode": "insufficient_data",
                "quality_gate": gate,
                "confirmed_candidate_count": 0,
                "basic_observation": {"enabled": False, "rows": []},
                "models": {
                    "light_v1": {
                        "enabled": False,
                        "reason": "该组数据不足，未产出评分与候选榜",
                        "confirmed_candidates": [],
                        "confirmed_count": 0,
                        "launch_signals": [],
                    },
                    "full_v1": {
                        "enabled": False,
                        "reason": "该组数据不足，未产出评分与候选榜",
                        "confirmed_candidates": [],
                        "confirmed_count": 0,
                        "launch_signals": [],
                    },
                },
                "launch_signals": [],
                "lifecycle_dates": [],
                "lifecycle_history": [],
                "unified_rows": [],
                "stage_summary": {},
                "lifecycle_stats": {},
            }
            continue

        end_index = calendar.index(close_as_of)
        earliest_scorable_index = FACTOR_WINDOW_DAYS
        history_start_index = max(earliest_scorable_index, end_index - cfg.lifecycle_history_days + 1)
        history_dates = calendar[history_start_index : end_index + 1]
        latest_window = calendar[end_index - FACTOR_WINDOW_DAYS + 1 : end_index + 1]
        benchmark_ready = _has_benchmark_for_day(benchmark_by_date, latest_window)
        full_enabled = bool(benchmark_ready and breadth_map is not None and cfg.amount_verified)

        if not benchmark_ready:
            missing_bench_reason = (
                benchmark_error
                or "缺少可追溯基准 CSV 或基准未覆盖 R5/R10 窗口，仅展示基础观察，不产出 light_v1/full_v1 分数"
            )
            lifecycles, daily_scores = _build_group_lifecycle(
                sectors,
                calendar,
                history_dates,
                benchmark_by_date={},
                breadth_by_date=breadth_map,
                config=cfg,
                model_version=None,
            )
            latest_obs_map = daily_scores.get(close_as_of, {})
            status_tag = f"basic_observation|missing_benchmark|{replay_code}"
            basic_rows = [
                _format_basic_row(
                    obs,
                    lifecycles.get(obs.sector_id),
                    (breadth_map or {}).get((close_as_of, obs.sector_id), (None, None, None)),
                    data_status=status_tag,
                )
                for obs in latest_obs_map.values()
                if isinstance(obs, BasicObservation)
            ]
            basic_rows.sort(
                key=lambda row: (
                    -(row["persistence_count"] if row["persistence_count"] is not None else -1),
                    -(row["trend_score"] if row["trend_score"] is not None else -1.0),
                    -(row["r5"] if row["r5"] is not None else -999.0),
                    row["sector_id"],
                )
            )
            launch_rows = [
                row for row in basic_rows
                if row["raw_signal"] == "启动" or row["confirmed_stage"] == "启动"
            ]
            launch_rows.sort(key=lambda row: (row["current_rank"] or 9999.0, row["sector_id"]))

            active_lifecycles = _select_lifecycle_display(lifecycles, basic_rows[: cfg.candidate_top_n], launch_rows)
            basic_by_id = {row["sector_id"]: row for row in basic_rows}
            unified_basic = _build_unified_rows(
                primary_rows=basic_rows[: cfg.candidate_top_n],
                primary_role="basic",
                launch_rows=launch_rows[: cfg.candidate_top_n],
                all_rows_by_id=basic_by_id,
                lifecycles=lifecycles,
            )
            groups_output[type_name] = {
                "type": type_name,
                "label": label,
                "sector_type": TYPE_TO_SECTOR_TYPE[type_name],
                "trade_date": close_as_of.isoformat(),
                "data_status": status_tag,
                "mode": "basic_observation",
                "quality_gate": gate,
                "confirmed_candidate_count": 0,
                "basic_observation": {
                    "enabled": True,
                    "label": "基础观察",
                    "note": "缺基准仅展示绝对收益、排名持续性与趋势，不产出 light_v1/full_v1 分数，不计入确认候选数。",
                    "total_observed": len(basic_rows),
                    "rows": basic_rows[: cfg.candidate_top_n],
                },
                "models": {
                    "light_v1": {
                        "enabled": False,
                        "reason": missing_bench_reason,
                        "confirmed_candidates": [],
                        "confirmed_count": 0,
                        "launch_signals": [],
                        "unified_rows": [],
                    },
                    "full_v1": {
                        "enabled": False,
                        "reason": missing_bench_reason,
                        "confirmed_candidates": [],
                        "confirmed_count": 0,
                        "launch_signals": [],
                        "unified_rows": [],
                    },
                },
                "launch_signals": launch_rows[: cfg.candidate_top_n],
                "lifecycle_dates": [day.isoformat() for day in history_dates],
                "lifecycle_history": active_lifecycles,
                "unified_rows": unified_basic,
                "stage_summary": _stage_counts(lifecycles),
                "lifecycle_stats": summarize_lifecycle_stats(list(lifecycles.values())),
            }
            continue

        # Benchmark is available -> run light_v1 (and full_v1 separately if breadth + amount verified)
        light_lifecycles, light_daily = _build_group_lifecycle(
            sectors,
            calendar,
            history_dates,
            benchmark_by_date=benchmark_by_date,
            breadth_by_date=breadth_map,
            config=cfg,
            model_version="light_v1",
        )
        light_latest = [
            item for item in light_daily.get(close_as_of, {}).values()
            if isinstance(item, HotspotScore)
        ]
        light_status = f"research_default|{replay_code}"
        if breadth_map is None:
            light_status += "|missing_breadth"

        light_all_rows_by_id = {
            item.sector_id: _format_candidate_row(
                item,
                light_lifecycles.get(item.sector_id),
                (breadth_map or {}).get((close_as_of, item.sector_id), (None, None, None)),
                data_status=light_status,
            )
            for item in light_latest
        }
        light_confirmed_all = [
            light_all_rows_by_id[item.sector_id]
            for item in light_latest
            if is_confirmed_candidate(item, cfg)
        ]
        light_confirmed_all.sort(key=lambda row: (-(row["total_score"] or -1.0), row["sector_id"]))
        light_confirmed_top = light_confirmed_all[: cfg.candidate_top_n]

        light_launch = [
            light_all_rows_by_id[item.sector_id]
            for item in light_latest
            if (
                item.stage == "启动"
                or (
                    light_lifecycles.get(item.sector_id) is not None
                    and light_lifecycles[item.sector_id].latest is not None
                    and light_lifecycles[item.sector_id].latest.confirmed_stage == "启动"
                )
            )
        ]
        light_launch.sort(
            key=lambda row: (
                -(row["total_score"] if row["total_score"] is not None else -1.0),
                row["current_rank"] or 9999.0,
                row["sector_id"],
            )
        )
        light_unified = _build_unified_rows(
            primary_rows=light_confirmed_top,
            primary_role="candidate",
            launch_rows=light_launch[: cfg.candidate_top_n],
            all_rows_by_id=light_all_rows_by_id,
            lifecycles=light_lifecycles,
        )

        full_model_block: dict[str, Any]
        if full_enabled:
            full_lifecycles, full_daily = _build_group_lifecycle(
                sectors,
                calendar,
                history_dates,
                benchmark_by_date=benchmark_by_date,
                breadth_by_date=breadth_map,
                config=cfg,
                model_version="full_v1",
            )
            full_latest = [
                item for item in full_daily.get(close_as_of, {}).values()
                if isinstance(item, HotspotScore)
            ]
            full_status = f"research_default|{replay_code}|external_breadth_pit_unverified"
            full_all_rows_by_id = {
                item.sector_id: _format_candidate_row(
                    item,
                    full_lifecycles.get(item.sector_id),
                    (breadth_map or {}).get((close_as_of, item.sector_id), (None, None, None)),
                    data_status=full_status,
                )
                for item in full_latest
            }
            full_confirmed_all = [
                full_all_rows_by_id[item.sector_id]
                for item in full_latest
                if is_confirmed_candidate(item, cfg)
            ]
            full_confirmed_all.sort(key=lambda row: (-(row["total_score"] or -1.0), row["sector_id"]))
            full_launch = [
                full_all_rows_by_id[item.sector_id]
                for item in full_latest
                if item.stage == "启动"
            ]
            full_launch.sort(
                key=lambda row: (
                    -(row["total_score"] if row["total_score"] is not None else -1.0),
                    row["current_rank"] or 9999.0,
                    row["sector_id"],
                )
            )
            full_unified = _build_unified_rows(
                primary_rows=full_confirmed_all[: cfg.candidate_top_n],
                primary_role="candidate",
                launch_rows=full_launch[: cfg.candidate_top_n],
                all_rows_by_id=full_all_rows_by_id,
                lifecycles=full_lifecycles,
            )
            full_model_block = {
                "enabled": True,
                "model_version": "full_v1",
                "confirmed_count": len(full_confirmed_all),
                "displayed_count": len(full_confirmed_all[: cfg.candidate_top_n]),
                "confirmed_candidates": full_confirmed_all[: cfg.candidate_top_n],
                "launch_signals": full_launch[: cfg.candidate_top_n],
                "unified_rows": full_unified,
            }
            primary_lifecycles = full_lifecycles
        else:
            reasons_full = []
            if breadth_map is None:
                reasons_full.append(breadth_error or "缺少历史成分与成分广度数据")
            if not cfg.amount_verified:
                reasons_full.append("成交额口径尚未校验（SECTOR_AMOUNT_VERIFIED=false）")
            full_model_block = {
                "enabled": False,
                "model_version": "full_v1",
                "reason": "；".join(reasons_full) + "，暂保留 light_v1",
                "confirmed_count": 0,
                "displayed_count": 0,
                "confirmed_candidates": [],
                "launch_signals": [],
                "unified_rows": [],
            }
            primary_lifecycles = light_lifecycles

        lifecycle_display = _select_lifecycle_display(
            primary_lifecycles,
            light_confirmed_top,
            light_launch[: cfg.candidate_top_n],
        )

        groups_output[type_name] = {
            "type": type_name,
            "label": label,
            "sector_type": TYPE_TO_SECTOR_TYPE[type_name],
            "trade_date": close_as_of.isoformat(),
            "data_status": light_status,
            "mode": "scored",
            "quality_gate": gate,
            "confirmed_candidate_count": len(light_confirmed_all),
            "basic_observation": {"enabled": False, "rows": []},
            "models": {
                "light_v1": {
                    "enabled": True,
                    "model_version": "light_v1",
                    "confirmed_count": len(light_confirmed_all),
                    "displayed_count": len(light_confirmed_top),
                    "confirmed_candidates": light_confirmed_top,
                    "launch_signals": light_launch[: cfg.candidate_top_n],
                    "unified_rows": light_unified,
                },
                "full_v1": full_model_block,
            },
            "launch_signals": light_launch[: cfg.candidate_top_n],
            "lifecycle_dates": [day.isoformat() for day in history_dates],
            "lifecycle_history": lifecycle_display,
            "unified_rows": light_unified,
            "stage_summary": _stage_counts(primary_lifecycles),
            "lifecycle_stats": summarize_lifecycle_stats(list(primary_lifecycles.values())),
        }

    return {
        "schema_version": 1,
        "source": source,
        "report_status": report_status,
        "trade_date": close_as_of.isoformat() if close_as_of else None,
        "intraday_date": intraday_date_str,
        "catalog_fingerprint": catalog_fingerprint,
        "replay_label": replay_label,
        "replay_code": replay_code,
        "research_status": "研究观察",
        "research_only": True,
        "research_note": (
            "当前候选筛选与阶段确认规则处于研究观察阶段（待验证默认值），"
            "须在独立验证期内满足同数量对照 5 日超额收益中位数与持续率均改善且 5 日最大回撤中位数不恶化，"
            "并补齐历史点时目录与成分后再评估正式启用。"
        ),
        "benchmark": {
            "configured": bool(benchmark_bars),
            "name": resolved_benchmark_name,
            "path": str(benchmark_path) if benchmark_path else None,
            "bar_count": len(benchmark_bars),
            "error": benchmark_error,
        },
        "breadth": {
            "configured": breadth_map is not None,
            "path": str(breadth_path) if breadth_path else None,
            "record_count": len(breadth_map) if breadth_map is not None else 0,
            "error": breadth_error,
        },
        "parameters": cfg.hotspot_parameters(),
        "input_batch": {
            "raw_dir": str(raw_dir) if raw_dir is not None else None,
            "storage_source": storage_note or (str(raw_dir) if raw_dir is not None else "duckdb"),
            "batch_name": (
                (raw_dir.parent.name if raw_dir.name == "raw" else raw_dir.name)
                if raw_dir is not None
                else (storage_note or "duckdb")
            ),
            "collection_started_at": started_at,
            "collection_finished_at": finished_at,
            "known_at": effective_known_at.isoformat() if effective_known_at else None,
        },
        "intraday_isolation": {
            "isolated": report_status == "intraday",
            "preserved_close_trade_date": close_as_of.isoformat() if close_as_of else None,
            "preserved_close_batch": str(raw_dir) if raw_dir is not None else (storage_note or "duckdb"),
            "intraday_batch": (
                (str(raw_dir) if raw_dir is not None else (storage_note or "duckdb+intraday"))
                if report_status == "intraday"
                else None
            ),
            "note": (
                f"盘中仅更新五日盘中榜，已隔离 {intraday_date_str} 盘中未收盘数据，"
                f"收盘候选榜与阶段历史保持 {close_as_of.isoformat() if close_as_of else '无'} 收盘口径。"
                if report_status == "intraday"
                else "当前为盘后收盘批次。"
            ),
        },
        "quality_gates": quality_gates,
        "same_source_check": same_source_check,
        "groups": groups_output,
    }


def preserve_close_hotspots_for_intraday(
    preserved_close_payload: Mapping[str, Any],
    *,
    intraday_date: date,
    intraday_raw_dir: Path | None = None,
    intraday_summary: Mapping[str, Any] | None = None,
    same_source_check: dict[str, Any] | None = None,
    intraday_batch_label: str | None = None,
) -> dict[str, Any]:
    """Keep latest close batch's candidate board and lifecycle history untouched during intraday."""
    payload = deepcopy(dict(preserved_close_payload))
    started_at, finished_at = _load_summary_timestamps(intraday_raw_dir, intraday_summary)
    close_trade_date = payload.get("trade_date")
    input_batch = payload.get("input_batch") or {}
    close_batch = input_batch.get("raw_dir") or input_batch.get("storage_source") or "duckdb"
    intraday_batch_str = (
        str(intraday_raw_dir)
        if intraday_raw_dir is not None
        else (intraday_batch_label or "duckdb+intraday_overlay")
    )
    payload["report_status"] = "intraday"
    payload["intraday_date"] = intraday_date.isoformat()
    payload["intraday_isolation"] = {
        "isolated": True,
        "preserved_from_close_cache": True,
        "preserved_close_trade_date": close_trade_date,
        "preserved_close_batch": close_batch,
        "intraday_batch": intraday_batch_str,
        "intraday_collection_started_at": started_at,
        "intraday_collection_finished_at": finished_at,
        "note": (
            f"盘中仅更新五日盘中榜；收盘候选榜与阶段历史保持最近收盘批次"
            f"（{close_trade_date}，来源：{close_batch}）。"
        ),
    }
    if same_source_check is not None:
        payload["same_source_check"] = same_source_check
    return payload


def _stage_counts(lifecycles: Mapping[str, SectorLifecycle]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for lifecycle in lifecycles.values():
        latest = lifecycle.latest
        stage = latest.confirmed_stage if latest else "未知"
        counts[stage] = counts.get(stage, 0) + 1
    return dict(sorted(counts.items()))


def _select_lifecycle_display(
    lifecycles: Mapping[str, SectorLifecycle],
    highlighted_rows: Sequence[Mapping[str, Any]],
    launch_rows: Sequence[Mapping[str, Any]],
    *,
    limit: int = 30,
) -> list[dict[str, Any]]:
    selected_ids: list[str] = []
    seen: set[str] = set()
    for row in (*highlighted_rows, *launch_rows):
        sid = str(row["sector_id"])
        if sid not in seen and sid in lifecycles:
            seen.add(sid)
            selected_ids.append(sid)

    remaining = [
        lifecycle for sid, lifecycle in sorted(lifecycles.items())
        if sid not in seen and lifecycle.latest is not None
        and (
            lifecycle.latest.confirmed_stage in ACTIVE_STAGES
            or lifecycle.latest.raw_signal in ACTIVE_STAGES
            or lifecycle.latest.is_today_unknown
        )
    ]
    for lifecycle in remaining:
        if len(selected_ids) >= limit:
            break
        selected_ids.append(lifecycle.sector_id)
        seen.add(lifecycle.sector_id)

    return [lifecycles[sid].to_dict() for sid in selected_ids[:limit]]


def _compact_history(lifecycle: SectorLifecycle | None, *, tail: int = 10) -> list[dict[str, Any]]:
    if lifecycle is None:
        return []
    return [
        {
            "trade_date": point.trade_date.isoformat(),
            "raw_signal": point.raw_signal,
            "confirmed_stage": point.confirmed_stage,
            "is_today_unknown": point.is_today_unknown,
        }
        for point in lifecycle.history[-tail:]
    ]


def _build_unified_rows(
    *,
    primary_rows: Sequence[Mapping[str, Any]],
    primary_role: str,
    launch_rows: Sequence[Mapping[str, Any]],
    all_rows_by_id: Mapping[str, Mapping[str, Any]],
    lifecycles: Mapping[str, SectorLifecycle],
    limit: int = 40,
) -> list[dict[str, Any]]:
    """Merge primary candidates/basic observations, launch signals, and active lifecycle rows uniquely."""
    stage_order = {"高潮": 0, "发酵": 1, "启动": 2, "分歧": 3, "退潮": 4, "未知": 5, "未确认": 6, "普通": 7}
    launch_ids = {str(row["sector_id"]) for row in launch_rows}
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()

    def attach(base_row: Mapping[str, Any], roles: list[str]) -> None:
        sid = str(base_row["sector_id"])
        row = dict(base_row)
        row["roles"] = roles
        row["history"] = _compact_history(lifecycles.get(sid))
        merged.append(row)
        seen.add(sid)

    for row in primary_rows:
        sid = str(row["sector_id"])
        if sid in seen:
            continue
        roles = [primary_role]
        if sid in launch_ids:
            roles.append("launch")
        attach(row, roles)

    for row in launch_rows:
        sid = str(row["sector_id"])
        if sid in seen:
            continue
        attach(row, ["launch"])

    active_candidates: list[tuple[int, float, str, SectorLifecycle]] = []
    for sid, lifecycle in lifecycles.items():
        if sid in seen or lifecycle.latest is None:
            continue
        latest = lifecycle.latest
        if (
            latest.confirmed_stage in ACTIVE_STAGES
            or latest.raw_signal in ACTIVE_STAGES
            or latest.is_today_unknown
        ):
            row_info = all_rows_by_id.get(sid)
            rank_val = (
                float(row_info["current_rank"])
                if row_info and row_info.get("current_rank") is not None
                else 9999.0
            )
            active_candidates.append(
                (stage_order.get(latest.confirmed_stage, 9), rank_val, sid, lifecycle)
            )
    active_candidates.sort(key=lambda item: (item[0], item[1], item[2]))

    for _, _, sid, _ in active_candidates:
        if len(merged) >= limit:
            break
        base_row = all_rows_by_id.get(sid)
        if base_row is not None:
            attach(base_row, ["lifecycle"])

    return merged[:limit]
