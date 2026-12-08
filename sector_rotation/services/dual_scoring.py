"""Dual-track independent scoring for Concept Heat (GN) and Industry Strength (HY)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import math
from typing import Any, Iterable, Literal, Mapping, Sequence

from .breadth import SectorBreadth
from .scoring import (
    BenchmarkDaily,
    SectorDaily,
    SectorSeries,
    _amount_ratio,
    _benchmark_return,
    _daily_ranks,
    _rank_window,
    _return,
    _subtract,
    _validate_series,
    _value,
    percentile_scores,
)


ConceptModelVersion = Literal["concept_heat_v1", "concept_light_v1"]
IndustryModelVersion = Literal["industry_strength_v1", "industry_light_v1"]


@dataclass(frozen=True)
class ConceptHeatScore:
    source: str
    sector_type: str
    sector_id: str
    sector_name: str
    trade_date: date
    model_version: ConceptModelVersion
    total_score: float | None
    rank: int | None
    in_top_pool: bool
    persistence_passed: bool
    pct_change: float | None
    pct_change_score: float | None
    r5: float | None
    r5_excess: float | None
    r5_score: float | None
    amount_ratio: float | None
    amount_score: float | None
    up_ratio: float | None
    up_ratio_score: float | None
    limit_up_ratio: float | None
    limit_up_score: float | None
    persistence_count: int | None
    persistence_score: float | None
    median_pct_change: float | None
    vol_up_ratio: float | None
    breadth_coverage: float | None
    weight_distorted: bool | None
    distortion_reasons: tuple[str, ...]
    missing_factors: tuple[str, ...]
    pit_status: str = "pit_exact"

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "sector_type": self.sector_type,
            "sector_id": self.sector_id,
            "sector_name": self.sector_name,
            "trade_date": self.trade_date.isoformat(),
            "model_version": self.model_version,
            "total_score": self.total_score,
            "rank": self.rank,
            "in_top_pool": self.in_top_pool,
            "persistence_passed": self.persistence_passed,
            "pct_change": self.pct_change,
            "pct_change_score": self.pct_change_score,
            "r5": self.r5,
            "r5_excess": self.r5_excess,
            "r5_score": self.r5_score,
            "amount_ratio": self.amount_ratio,
            "amount_score": self.amount_score,
            "up_ratio": self.up_ratio,
            "up_ratio_score": self.up_ratio_score,
            "limit_up_ratio": self.limit_up_ratio,
            "limit_up_score": self.limit_up_score,
            "persistence_count": self.persistence_count,
            "persistence_score": self.persistence_score,
            "median_pct_change": self.median_pct_change,
            "vol_up_ratio": self.vol_up_ratio,
            "breadth_coverage": self.breadth_coverage,
            "weight_distorted": self.weight_distorted,
            "distortion_reasons": list(self.distortion_reasons),
            "missing_factors": list(self.missing_factors),
            "pit_status": self.pit_status,
        }


@dataclass(frozen=True)
class IndustryStrengthScore:
    source: str
    sector_type: str
    sector_id: str
    sector_name: str
    trade_date: date
    model_version: IndustryModelVersion
    total_score: float | None
    rank: int | None
    top_cutoff: int | None
    in_top_pool: bool
    r5: float | None
    r5_excess: float | None
    r5_score: float | None
    r20: float | None
    r20_excess: float | None
    r20_score: float | None
    amount_ratio: float | None
    amount_score: float | None
    up_ratio: float | None
    up_ratio_score: float | None
    above_ma20_up_ratio: float | None
    above_ma20_up_score: float | None
    median_pct_change: float | None
    vol_up_ratio: float | None
    breadth_coverage: float | None
    weight_distorted: bool | None
    distortion_reasons: tuple[str, ...]
    missing_factors: tuple[str, ...]
    pit_status: str = "pit_exact"

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "sector_type": self.sector_type,
            "sector_id": self.sector_id,
            "sector_name": self.sector_name,
            "trade_date": self.trade_date.isoformat(),
            "model_version": self.model_version,
            "total_score": self.total_score,
            "rank": self.rank,
            "top_cutoff": self.top_cutoff,
            "in_top_pool": self.in_top_pool,
            "r5": self.r5,
            "r5_excess": self.r5_excess,
            "r5_score": self.r5_score,
            "r20": self.r20,
            "r20_excess": self.r20_excess,
            "r20_score": self.r20_score,
            "amount_ratio": self.amount_ratio,
            "amount_score": self.amount_score,
            "up_ratio": self.up_ratio,
            "up_ratio_score": self.up_ratio_score,
            "above_ma20_up_ratio": self.above_ma20_up_ratio,
            "above_ma20_up_score": self.above_ma20_up_score,
            "median_pct_change": self.median_pct_change,
            "vol_up_ratio": self.vol_up_ratio,
            "breadth_coverage": self.breadth_coverage,
            "weight_distorted": self.weight_distorted,
            "distortion_reasons": list(self.distortion_reasons),
            "missing_factors": list(self.missing_factors),
            "pit_status": self.pit_status,
        }


def _valid_ratio(value: float | None) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return value if 0.0 <= value <= 1.0 else None


def evaluate_weight_distortion(
    breadth: SectorBreadth | None,
    *,
    breadth_coverage_threshold: float = 0.90,
    min_up_ratio: float = 0.50,
    min_median_pct_change: float = 0.0,
    min_vol_up_ratio: float = 0.25,
) -> tuple[bool | None, tuple[str, ...]]:
    """Detect sectors pulled up by only a few heavyweight constituents."""
    if (
        breadth is None
        or breadth.breadth_coverage is None
        or breadth.breadth_coverage < breadth_coverage_threshold
    ):
        return None, ("缺少满足覆盖率要求的成分股广度数据，无法校验权重失真",)

    reasons: list[str] = []
    if breadth.up_ratio is not None and breadth.up_ratio < min_up_ratio:
        reasons.append(f"上涨家数占比{breadth.up_ratio * 100:.1f}%<{min_up_ratio * 100:.0f}%")
    if breadth.median_pct_change is not None and breadth.median_pct_change <= min_median_pct_change:
        reasons.append(
            f"成分股涨幅中位数{breadth.median_pct_change * 100:+.2f}%≤{min_median_pct_change * 100:+.2f}%"
        )
    if breadth.vol_up_ratio is not None and breadth.vol_up_ratio < min_vol_up_ratio:
        reasons.append(f"放量上涨股占比{breadth.vol_up_ratio * 100:.1f}%<{min_vol_up_ratio * 100:.0f}%")

    if reasons:
        return True, tuple(reasons)
    if breadth.up_ratio is None or breadth.median_pct_change is None:
        return None, ("成分广度关键字段缺失，无法完成权重失真校验",)
    return False, ()


def _assign_ranks(items: list[dict[str, Any]]) -> dict[str, int]:
    valid = [item for item in items if item["total_score"] is not None]
    valid.sort(key=lambda item: (-item["total_score"], item["sector_id"]))
    return {item["sector_id"]: position for position, item in enumerate(valid, 1)}


def score_concept_heat(
    sectors: Iterable[SectorSeries],
    benchmark: Sequence[BenchmarkDaily],
    trading_days: Sequence[date],
    *,
    as_of: date,
    breadth_by_sector: Mapping[str, SectorBreadth] | None = None,
    model_version: ConceptModelVersion = "concept_heat_v1",
    breadth_coverage_threshold: float = 0.90,
    top_n: int = 20,
    persistence_min_count: int = 2,
    require_positive_r5_excess: bool = True,
    min_up_ratio: float = 0.50,
    min_median_pct_change: float = 0.0,
    min_vol_up_ratio: float = 0.25,
) -> list[ConceptHeatScore]:
    """Compute independent Concept Heat scores (GN) without mixing with Industry."""
    if model_version not in ("concept_heat_v1", "concept_light_v1"):
        raise ValueError(f"unknown concept model_version: {model_version}")
    if not 0 < breadth_coverage_threshold <= 1:
        raise ValueError("breadth_coverage_threshold must be in (0, 1]")
    calendar = list(trading_days)
    if calendar != sorted(set(calendar)) or as_of not in calendar:
        raise ValueError("trading_days must be sorted, unique, and contain as_of")

    days = calendar[: calendar.index(as_of) + 1]
    sector_list = list(sectors)
    _validate_series(sector_list, benchmark)
    if not sector_list:
        return []
    for sector in sector_list:
        if sector.sector_type != "concept":
            raise ValueError(f"score_concept_heat only accepts concept sectors, got {sector.sector_type}")

    benchmark_by_date = {bar.trade_date: bar for bar in benchmark}
    market_r5 = _benchmark_return(benchmark_by_date, days, 5)
    by_sector = {item.sector_id: {bar.trade_date: bar for bar in item.daily} for item in sector_list}
    daily_ranks = _daily_ranks(sector_list, by_sector, days)
    breadth_map = breadth_by_sector or {}

    raw: dict[str, dict[str, Any]] = {}
    for sector in sector_list:
        bars = by_sector[sector.sector_id]
        pct_change = _value(bars, as_of, "pct_change")
        r5 = _return(bars, days, 5)
        r5_excess = _subtract(r5, market_r5)
        amount_ratio = _amount_ratio(bars, days)
        recent_ranks = _rank_window(daily_ranks, sector.sector_id, days, 5, include_current=True)
        persistence_count = None if recent_ranks is None else sum(r <= 20 for r in recent_ranks)
        persistence_score = None if persistence_count is None else persistence_count / 5.0 * 100.0

        breadth = breadth_map.get(sector.sector_id)
        breadth_ok = (
            breadth is not None
            and breadth.breadth_coverage is not None
            and breadth.breadth_coverage >= breadth_coverage_threshold
        )
        up_ratio = _valid_ratio(breadth.up_ratio) if breadth_ok and breadth is not None else None
        limit_up_ratio = _valid_ratio(breadth.limit_up_ratio) if breadth_ok and breadth is not None else None
        distorted, distortion_reasons = evaluate_weight_distortion(
            breadth,
            breadth_coverage_threshold=breadth_coverage_threshold,
            min_up_ratio=min_up_ratio,
            min_median_pct_change=min_median_pct_change,
            min_vol_up_ratio=min_vol_up_ratio,
        )
        raw[sector.sector_id] = {
            "sector": sector,
            "pct_change": pct_change,
            "r5": r5,
            "r5_excess": r5_excess,
            "amount_ratio": amount_ratio,
            "up_ratio": up_ratio,
            "limit_up_ratio": limit_up_ratio,
            "persistence_count": persistence_count,
            "persistence_score": persistence_score,
            "median_pct_change": breadth.median_pct_change if breadth is not None else None,
            "vol_up_ratio": breadth.vol_up_ratio if breadth is not None else None,
            "breadth_coverage": breadth.breadth_coverage if breadth is not None else None,
            "weight_distorted": distorted,
            "distortion_reasons": distortion_reasons,
            "pit_status": breadth.pit_status if breadth is not None else "no_breadth",
        }

    p_pct = percentile_scores({sid: item["pct_change"] for sid, item in raw.items()})
    p_r5 = percentile_scores({sid: item["r5_excess"] for sid, item in raw.items()})
    p_amt = percentile_scores({sid: item["amount_ratio"] for sid, item in raw.items()})
    p_limit = percentile_scores({sid: item["limit_up_ratio"] for sid, item in raw.items()})

    weights = (
        {
            "pct_change": 0.20,
            "r5_excess": 0.20,
            "amount_ratio": 0.20,
            "up_ratio": 0.15,
            "limit_up_ratio": 0.15,
            "persistence": 0.10,
        }
        if model_version == "concept_heat_v1"
        else {
            "pct_change": 0.35,
            "r5_excess": 0.35,
            "persistence": 0.30,
        }
    )

    staged: list[dict[str, Any]] = []
    for sid, item in raw.items():
        up_score = None if item["up_ratio"] is None else item["up_ratio"] * 100.0
        factor_scores = {
            "pct_change": p_pct[sid],
            "r5_excess": p_r5[sid],
            "amount_ratio": p_amt[sid],
            "up_ratio": up_score,
            "limit_up_ratio": p_limit[sid],
            "persistence": item["persistence_score"],
        }
        missing = tuple(name for name in weights if factor_scores[name] is None)
        total = None if missing else sum(factor_scores[name] * weight for name, weight in weights.items())
        staged.append({
            "sector_id": sid,
            "item": item,
            "factor_scores": factor_scores,
            "missing": missing,
            "total_score": total,
        })

    ranks = _assign_ranks(staged)
    output: list[ConceptHeatScore] = []
    for entry in staged:
        sid = entry["sector_id"]
        item = entry["item"]
        sector = item["sector"]
        rank = ranks.get(sid)
        pcount = item["persistence_count"]
        r5_excess = item["r5_excess"]
        persistence_passed = (
            pcount is not None
            and pcount >= persistence_min_count
            and (not require_positive_r5_excess or (r5_excess is not None and r5_excess > 0.0))
        )
        output.append(
            ConceptHeatScore(
                source=sector.source,
                sector_type=sector.sector_type,
                sector_id=sid,
                sector_name=sector.sector_name,
                trade_date=as_of,
                model_version=model_version,
                total_score=entry["total_score"],
                rank=rank,
                in_top_pool=(rank is not None and rank <= top_n),
                persistence_passed=persistence_passed,
                pct_change=item["pct_change"],
                pct_change_score=entry["factor_scores"]["pct_change"],
                r5=item["r5"],
                r5_excess=r5_excess,
                r5_score=entry["factor_scores"]["r5_excess"],
                amount_ratio=item["amount_ratio"],
                amount_score=entry["factor_scores"]["amount_ratio"],
                up_ratio=item["up_ratio"],
                up_ratio_score=entry["factor_scores"]["up_ratio"],
                limit_up_ratio=item["limit_up_ratio"],
                limit_up_score=entry["factor_scores"]["limit_up_ratio"],
                persistence_count=pcount,
                persistence_score=item["persistence_score"],
                median_pct_change=item["median_pct_change"],
                vol_up_ratio=item["vol_up_ratio"],
                breadth_coverage=item["breadth_coverage"],
                weight_distorted=item["weight_distorted"],
                distortion_reasons=item["distortion_reasons"],
                missing_factors=entry["missing"],
                pit_status=item["pit_status"],
            )
        )

    output.sort(key=lambda row: (row.rank is None, row.rank or 999999, row.sector_id))
    return output


def score_industry_strength(
    sectors: Iterable[SectorSeries],
    benchmark: Sequence[BenchmarkDaily],
    trading_days: Sequence[date],
    *,
    as_of: date,
    breadth_by_sector: Mapping[str, SectorBreadth] | None = None,
    model_version: IndustryModelVersion = "industry_strength_v1",
    breadth_coverage_threshold: float = 0.90,
    top_ratio: float = 0.30,
    min_up_ratio: float = 0.50,
    min_median_pct_change: float = 0.0,
    min_vol_up_ratio: float = 0.25,
) -> list[IndustryStrengthScore]:
    """Compute independent Industry Strength scores (HY) without mixing with Concept."""
    if model_version not in ("industry_strength_v1", "industry_light_v1"):
        raise ValueError(f"unknown industry model_version: {model_version}")
    if not 0 < breadth_coverage_threshold <= 1:
        raise ValueError("breadth_coverage_threshold must be in (0, 1]")
    if not 0 < top_ratio <= 1:
        raise ValueError("top_ratio must be in (0, 1]")
    calendar = list(trading_days)
    if calendar != sorted(set(calendar)) or as_of not in calendar:
        raise ValueError("trading_days must be sorted, unique, and contain as_of")

    days = calendar[: calendar.index(as_of) + 1]
    sector_list = list(sectors)
    _validate_series(sector_list, benchmark)
    if not sector_list:
        return []
    for sector in sector_list:
        if sector.sector_type != "industry":
            raise ValueError(f"score_industry_strength only accepts industry sectors, got {sector.sector_type}")

    benchmark_by_date = {bar.trade_date: bar for bar in benchmark}
    market_r5 = _benchmark_return(benchmark_by_date, days, 5)
    market_r20 = _benchmark_return(benchmark_by_date, days, 20)
    by_sector = {item.sector_id: {bar.trade_date: bar for bar in item.daily} for item in sector_list}
    breadth_map = breadth_by_sector or {}

    raw: dict[str, dict[str, Any]] = {}
    for sector in sector_list:
        bars = by_sector[sector.sector_id]
        r5 = _return(bars, days, 5)
        r20 = _return(bars, days, 20)
        r5_excess = _subtract(r5, market_r5)
        r20_excess = _subtract(r20, market_r20)
        amount_ratio = _amount_ratio(bars, days)

        breadth = breadth_map.get(sector.sector_id)
        breadth_ok = (
            breadth is not None
            and breadth.breadth_coverage is not None
            and breadth.breadth_coverage >= breadth_coverage_threshold
        )
        up_ratio = _valid_ratio(breadth.up_ratio) if breadth_ok and breadth is not None else None
        above_ma20_up_ratio = (
            _valid_ratio(breadth.above_ma20_up_ratio) if breadth_ok and breadth is not None else None
        )
        distorted, distortion_reasons = evaluate_weight_distortion(
            breadth,
            breadth_coverage_threshold=breadth_coverage_threshold,
            min_up_ratio=min_up_ratio,
            min_median_pct_change=min_median_pct_change,
            min_vol_up_ratio=min_vol_up_ratio,
        )
        raw[sector.sector_id] = {
            "sector": sector,
            "r5": r5,
            "r20": r20,
            "r5_excess": r5_excess,
            "r20_excess": r20_excess,
            "amount_ratio": amount_ratio,
            "up_ratio": up_ratio,
            "above_ma20_up_ratio": above_ma20_up_ratio,
            "median_pct_change": breadth.median_pct_change if breadth is not None else None,
            "vol_up_ratio": breadth.vol_up_ratio if breadth is not None else None,
            "breadth_coverage": breadth.breadth_coverage if breadth is not None else None,
            "weight_distorted": distorted,
            "distortion_reasons": distortion_reasons,
            "pit_status": breadth.pit_status if breadth is not None else "no_breadth",
        }

    p_r5 = percentile_scores({sid: item["r5_excess"] for sid, item in raw.items()})
    p_r20 = percentile_scores({sid: item["r20_excess"] for sid, item in raw.items()})
    p_amt = percentile_scores({sid: item["amount_ratio"] for sid, item in raw.items()})

    weights = (
        {
            "r5_excess": 0.25,
            "r20_excess": 0.25,
            "amount_ratio": 0.20,
            "up_ratio": 0.15,
            "above_ma20_up_ratio": 0.15,
        }
        if model_version == "industry_strength_v1"
        else {
            "r5_excess": 0.50,
            "r20_excess": 0.50,
        }
    )

    staged: list[dict[str, Any]] = []
    for sid, item in raw.items():
        up_score = None if item["up_ratio"] is None else item["up_ratio"] * 100.0
        ma20_score = None if item["above_ma20_up_ratio"] is None else item["above_ma20_up_ratio"] * 100.0
        factor_scores = {
            "r5_excess": p_r5[sid],
            "r20_excess": p_r20[sid],
            "amount_ratio": p_amt[sid],
            "up_ratio": up_score,
            "above_ma20_up_ratio": ma20_score,
        }
        missing = tuple(name for name in weights if factor_scores[name] is None)
        total = None if missing else sum(factor_scores[name] * weight for name, weight in weights.items())
        staged.append({
            "sector_id": sid,
            "item": item,
            "factor_scores": factor_scores,
            "missing": missing,
            "total_score": total,
        })

    ranks = _assign_ranks(staged)
    valid_count = len(ranks)
    top_cutoff = max(1, math.ceil(valid_count * top_ratio)) if valid_count > 0 else None

    output: list[IndustryStrengthScore] = []
    for entry in staged:
        sid = entry["sector_id"]
        item = entry["item"]
        sector = item["sector"]
        rank = ranks.get(sid)
        output.append(
            IndustryStrengthScore(
                source=sector.source,
                sector_type=sector.sector_type,
                sector_id=sid,
                sector_name=sector.sector_name,
                trade_date=as_of,
                model_version=model_version,
                total_score=entry["total_score"],
                rank=rank,
                top_cutoff=top_cutoff,
                in_top_pool=(rank is not None and top_cutoff is not None and rank <= top_cutoff),
                r5=item["r5"],
                r5_excess=item["r5_excess"],
                r5_score=entry["factor_scores"]["r5_excess"],
                r20=item["r20"],
                r20_excess=item["r20_excess"],
                r20_score=entry["factor_scores"]["r20_excess"],
                amount_ratio=item["amount_ratio"],
                amount_score=entry["factor_scores"]["amount_ratio"],
                up_ratio=item["up_ratio"],
                up_ratio_score=entry["factor_scores"]["up_ratio"],
                above_ma20_up_ratio=item["above_ma20_up_ratio"],
                above_ma20_up_score=entry["factor_scores"]["above_ma20_up_ratio"],
                median_pct_change=item["median_pct_change"],
                vol_up_ratio=item["vol_up_ratio"],
                breadth_coverage=item["breadth_coverage"],
                weight_distorted=item["weight_distorted"],
                distortion_reasons=item["distortion_reasons"],
                missing_factors=entry["missing"],
                pit_status=item["pit_status"],
            )
        )

    output.sort(key=lambda row: (row.rank is None, row.rank or 999999, row.sector_id))
    return output
