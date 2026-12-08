"""Pure calculations for the V3 sector persistence score and stage labels."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import math
from typing import Iterable, Literal, Mapping, Sequence


ModelVersion = Literal["full_v1", "light_v1"]


@dataclass(frozen=True)
class SectorDaily:
    trade_date: date
    close: float | None
    amount: float | None
    pct_change: float | None


@dataclass(frozen=True)
class SectorSeries:
    source: str
    sector_type: str
    sector_id: str
    sector_name: str
    daily: Sequence[SectorDaily]
    rising_member_ratio: float | None = None
    above_ma10_member_ratio: float | None = None
    breadth_coverage: float | None = None


@dataclass(frozen=True)
class BenchmarkDaily:
    trade_date: date
    close: float | None


@dataclass(frozen=True)
class HotspotScore:
    source: str
    sector_type: str
    sector_id: str
    sector_name: str
    trade_date: date
    model_version: ModelVersion
    total_score: float | None
    stage: str
    stage_reasons: tuple[str, ...]
    current_rank: float | None
    r3: float | None
    r5_excess: float | None
    r10_excess: float | None
    rs_score: float | None
    persistence_count: int | None
    persistence_score: float | None
    amount_ratio: float | None
    amount_score: float | None
    trend_score: float | None
    breadth_score: float | None
    missing_factors: tuple[str, ...]
    r5: float | None = None
    r10: float | None = None


@dataclass(frozen=True)
class BasicObservation:
    source: str
    sector_type: str
    sector_id: str
    sector_name: str
    trade_date: date
    current_rank: float | None
    r3: float | None
    r5: float | None
    r10: float | None
    persistence_count: int | None
    persistence_score: float | None
    amount_ratio: float | None
    trend_score: float | None
    breadth_score: float | None
    stage: str
    stage_reasons: tuple[str, ...]
    missing_factors: tuple[str, ...]


def percentile_scores(values: Mapping[str, float | None]) -> dict[str, float | None]:
    """Return 0..100 average-rank percentiles; a one-item sample has no score."""
    valid = [
        (key, value) for key, value in values.items()
        if value is not None and math.isfinite(value)
    ]
    result = {key: None for key in values}
    if len(valid) < 2:
        return result
    ordered = sorted(valid, key=lambda item: item[1])
    position = 0
    while position < len(ordered):
        end = position + 1
        while end < len(ordered) and ordered[end][1] == ordered[position][1]:
            end += 1
        average_rank = ((position + 1) + end) / 2
        score = (average_rank - 1) / (len(ordered) - 1) * 100
        for key, _ in ordered[position:end]:
            result[key] = score
        position = end
    return result


def score_hotspots(
    sectors: Iterable[SectorSeries],
    benchmark: Sequence[BenchmarkDaily],
    trading_days: Sequence[date],
    *,
    as_of: date,
    model_version: ModelVersion = "full_v1",
    breadth_coverage_threshold: float = 0.9,
) -> list[HotspotScore]:
    """Score sectors using only closed observations on the supplied trading calendar."""
    if model_version not in ("full_v1", "light_v1"):
        raise ValueError("unknown model_version")
    if not 0 < breadth_coverage_threshold <= 1:
        raise ValueError("breadth_coverage_threshold must be in (0, 1]")
    calendar = list(trading_days)
    if calendar != sorted(set(calendar)) or as_of not in calendar:
        raise ValueError("trading_days must be sorted, unique, and contain as_of")
    end = calendar.index(as_of)
    days = calendar[: end + 1]
    sector_list = list(sectors)
    _validate_series(sector_list, benchmark)

    benchmark_by_date = {bar.trade_date: bar for bar in benchmark}
    groups: dict[tuple[str, str], list[SectorSeries]] = {}
    for sector in sector_list:
        groups.setdefault((sector.source, sector.sector_type), []).append(sector)

    output: list[HotspotScore] = []
    for group in groups.values():
        by_sector = {item.sector_id: {bar.trade_date: bar for bar in item.daily} for item in group}
        daily_ranks = _daily_ranks(group, by_sector, days)
        raw = {}
        for sector in group:
            bars = by_sector[sector.sector_id]
            r5 = _return(bars, days, 5)
            r10 = _return(bars, days, 10)
            market_r5 = _benchmark_return(benchmark_by_date, days, 5)
            market_r10 = _benchmark_return(benchmark_by_date, days, 10)
            raw[sector.sector_id] = {
                "r3": _return(bars, days, 3),
                "r5": r5,
                "r10": r10,
                "r5_excess": _subtract(r5, market_r5),
                "r10_excess": _subtract(r10, market_r10),
                "amount_ratio": _amount_ratio(bars, days),
                "trend_score": _trend_score(bars, days),
                "breadth_score": _breadth_score(sector, breadth_coverage_threshold),
            }
        p5 = percentile_scores({key: values["r5_excess"] for key, values in raw.items()})
        p10 = percentile_scores({key: values["r10_excess"] for key, values in raw.items()})
        amount_scores = percentile_scores({key: values["amount_ratio"] for key, values in raw.items()})

        for sector in group:
            item = raw[sector.sector_id]
            rs_score = _mean(p5[sector.sector_id], p10[sector.sector_id])
            recent_ranks = _rank_window(daily_ranks, sector.sector_id, days, 5, include_current=True)
            persistence_count = None if recent_ranks is None else sum(rank <= 20 for rank in recent_ranks)
            persistence_score = None if persistence_count is None else persistence_count / 5 * 100
            factors = {
                "rs": rs_score,
                "persistence": persistence_score,
                "amount": amount_scores[sector.sector_id],
                "trend": item["trend_score"],
                "breadth": item["breadth_score"],
            }
            weights = (
                {"rs": 0.25, "persistence": 0.25, "amount": 0.20, "trend": 0.15, "breadth": 0.15}
                if model_version == "full_v1"
                else {"rs": 0.40, "persistence": 0.35, "trend": 0.25}
            )
            missing = tuple(key for key in weights if factors[key] is None)
            total = None if missing else sum(factors[key] * weight for key, weight in weights.items())
            current_rank = daily_ranks.get(as_of, {}).get(sector.sector_id)
            prior_five = _rank_window(daily_ranks, sector.sector_id, days, 5, include_current=False)
            prior_three = _rank_window(daily_ranks, sector.sector_id, days, 3, include_current=False)
            stage, reasons = _stage(
                current_rank=current_rank,
                prior_five=prior_five,
                recent_five=recent_ranks,
                prior_three=prior_three,
                r3=item["r3"],
                pct_change=_value(by_sector[sector.sector_id], as_of, "pct_change"),
                close=_value(by_sector[sector.sector_id], as_of, "close"),
                ma10=_moving_average(by_sector[sector.sector_id], days, 10),
                amount_ratio=item["amount_ratio"],
                rising_ratio=_covered_ratio(
                    sector.rising_member_ratio,
                    sector.breadth_coverage,
                    breadth_coverage_threshold,
                ),
                rs_score=rs_score,
                trend_score=item["trend_score"],
            )
            output.append(HotspotScore(
                source=sector.source, sector_type=sector.sector_type,
                sector_id=sector.sector_id, sector_name=sector.sector_name,
                trade_date=as_of, model_version=model_version, total_score=total,
                stage=stage, stage_reasons=reasons, current_rank=current_rank,
                r3=item["r3"], r5_excess=item["r5_excess"], r10_excess=item["r10_excess"],
                rs_score=rs_score, persistence_count=persistence_count,
                persistence_score=persistence_score, amount_ratio=item["amount_ratio"],
                amount_score=amount_scores[sector.sector_id], trend_score=item["trend_score"],
                breadth_score=item["breadth_score"], missing_factors=missing,
                r5=item["r5"], r10=item["r10"],
            ))
    return output


def observe_basic(
    sectors: Iterable[SectorSeries],
    trading_days: Sequence[date],
    *,
    as_of: date,
    breadth_coverage_threshold: float = 0.9,
) -> list[BasicObservation]:
    """Compute benchmark-free observations without producing light_v1/full_v1 scores."""
    if not 0 < breadth_coverage_threshold <= 1:
        raise ValueError("breadth_coverage_threshold must be in (0, 1]")
    calendar = list(trading_days)
    if calendar != sorted(set(calendar)) or as_of not in calendar:
        raise ValueError("trading_days must be sorted, unique, and contain as_of")
    end = calendar.index(as_of)
    days = calendar[: end + 1]
    sector_list = list(sectors)
    _validate_series(sector_list, ())

    groups: dict[tuple[str, str], list[SectorSeries]] = {}
    for sector in sector_list:
        groups.setdefault((sector.source, sector.sector_type), []).append(sector)

    output: list[BasicObservation] = []
    for group in groups.values():
        by_sector = {item.sector_id: {bar.trade_date: bar for bar in item.daily} for item in group}
        daily_ranks = _daily_ranks(group, by_sector, days)
        for sector in group:
            bars = by_sector[sector.sector_id]
            r3 = _return(bars, days, 3)
            r5 = _return(bars, days, 5)
            r10 = _return(bars, days, 10)
            amount_ratio = _amount_ratio(bars, days)
            trend_score = _trend_score(bars, days)
            breadth_score = _breadth_score(sector, breadth_coverage_threshold)
            recent_ranks = _rank_window(daily_ranks, sector.sector_id, days, 5, include_current=True)
            persistence_count = None if recent_ranks is None else sum(rank <= 20 for rank in recent_ranks)
            persistence_score = None if persistence_count is None else persistence_count / 5 * 100
            current_rank = daily_ranks.get(as_of, {}).get(sector.sector_id)
            prior_five = _rank_window(daily_ranks, sector.sector_id, days, 5, include_current=False)
            prior_three = _rank_window(daily_ranks, sector.sector_id, days, 3, include_current=False)
            stage, reasons = _stage(
                current_rank=current_rank,
                prior_five=prior_five,
                recent_five=recent_ranks,
                prior_three=prior_three,
                r3=r3,
                pct_change=_value(bars, as_of, "pct_change"),
                close=_value(bars, as_of, "close"),
                ma10=_moving_average(bars, days, 10),
                amount_ratio=amount_ratio,
                rising_ratio=_covered_ratio(
                    sector.rising_member_ratio,
                    sector.breadth_coverage,
                    breadth_coverage_threshold,
                ),
                rs_score=None,
                trend_score=trend_score,
            )
            missing = tuple(
                name
                for name, value in (
                    ("benchmark", None),
                    ("r5", r5),
                    ("r10", r10),
                    ("persistence", persistence_score),
                    ("trend", trend_score),
                )
                if value is None
            )
            output.append(BasicObservation(
                source=sector.source,
                sector_type=sector.sector_type,
                sector_id=sector.sector_id,
                sector_name=sector.sector_name,
                trade_date=as_of,
                current_rank=current_rank,
                r3=r3,
                r5=r5,
                r10=r10,
                persistence_count=persistence_count,
                persistence_score=persistence_score,
                amount_ratio=amount_ratio,
                trend_score=trend_score,
                breadth_score=breadth_score,
                stage=stage,
                stage_reasons=reasons,
                missing_factors=missing,
            ))
    return output


def _validate_series(sectors: Sequence[SectorSeries], benchmark: Sequence[BenchmarkDaily]) -> None:
    identities = set()
    for sector in sectors:
        identity = (sector.source, sector.sector_type, sector.sector_id)
        if identity in identities:
            raise ValueError("duplicate sector identity")
        identities.add(identity)
        dates = [bar.trade_date for bar in sector.daily]
        if len(dates) != len(set(dates)):
            raise ValueError(f"duplicate daily bar for {sector.sector_id}")
    benchmark_dates = [bar.trade_date for bar in benchmark]
    if len(benchmark_dates) != len(set(benchmark_dates)):
        raise ValueError("duplicate benchmark bar")


def _daily_ranks(group, by_sector, days):
    result = {}
    for day in days:
        values = {sector.sector_id: _value(by_sector[sector.sector_id], day, "pct_change") for sector in group}
        valid = [(key, value) for key, value in values.items() if value is not None]
        ordered = sorted(valid, key=lambda item: (-item[1], item[0]))
        ranks = {key: float(position) for position, (key, _) in enumerate(ordered, 1)}
        result[day] = ranks
    return result


def _rank_window(ranks, sector_id, days, size, *, include_current):
    stop = len(days) if include_current else len(days) - 1
    start = stop - size
    if start < 0:
        return None
    values = [ranks.get(day, {}).get(sector_id) for day in days[start:stop]]
    return None if any(value is None for value in values) else values


def _return(bars, days, periods):
    if len(days) <= periods:
        return None
    current = _value(bars, days[-1], "close")
    previous = _value(bars, days[-periods - 1], "close")
    if current is None or previous is None or current <= 0 or previous <= 0:
        return None
    return current / previous - 1


def _benchmark_return(bars, days, periods):
    if len(days) <= periods:
        return None
    current = bars.get(days[-1])
    previous = bars.get(days[-periods - 1])
    if (
        current is None or previous is None or current.close is None or previous.close is None
        or not math.isfinite(current.close) or not math.isfinite(previous.close)
        or current.close <= 0 or previous.close <= 0
    ):
        return None
    return current.close / previous.close - 1


def _amount_ratio(bars, days):
    if len(days) < 23:
        return None
    recent = [_value(bars, day, "amount") for day in days[-3:]]
    baseline = [_value(bars, day, "amount") for day in days[-23:-3]]
    if any(value is None or value < 0 for value in recent + baseline):
        return None
    denominator = sum(baseline) / 20
    return None if denominator <= 0 else (sum(recent) / 3) / denominator


def _moving_average(bars, days, size, *, end_offset=0):
    stop = len(days) - end_offset
    start = stop - size
    if start < 0:
        return None
    values = [_value(bars, day, "close") for day in days[start:stop]]
    if any(value is None or value <= 0 for value in values):
        return None
    return sum(values) / size


def _trend_score(bars, days):
    close = _value(bars, days[-1], "close")
    ma5 = _moving_average(bars, days, 5)
    ma10 = _moving_average(bars, days, 10)
    previous_ma5 = _moving_average(bars, days, 5, end_offset=1)
    previous_ma10 = _moving_average(bars, days, 10, end_offset=1)
    if None in (close, ma5, ma10, previous_ma5, previous_ma10):
        return None
    return 25.0 * sum((close > ma5, close > ma10, ma5 > previous_ma5, ma10 > previous_ma10))


def _breadth_score(sector, threshold):
    values = (sector.rising_member_ratio, sector.above_ma10_member_ratio, sector.breadth_coverage)
    if any(value is None for value in values) or sector.breadth_coverage < threshold:
        return None
    if not all(0 <= value <= 1 for value in values):
        return None
    return 50 * sector.rising_member_ratio + 50 * sector.above_ma10_member_ratio


def _covered_ratio(value, coverage, threshold):
    if value is None or coverage is None or coverage < threshold:
        return None
    if not math.isfinite(value) or not math.isfinite(coverage):
        return None
    return value if 0 <= value <= 1 and 0 <= coverage <= 1 else None


def _stage(**values):
    prior_five = values["prior_five"]
    recent_five = values["recent_five"]
    prior_three = values["prior_three"]
    previous_count = None if prior_five is None else sum(rank <= 20 for rank in prior_five)
    recent_count = None if recent_five is None else sum(rank <= 20 for rank in recent_five)
    current_rank = values["current_rank"]
    close_at_ma10 = _compare(values["close"], values["ma10"], lambda left, right: left >= right)
    rules = [
        ("退潮", _all(_compare(previous_count, 2, lambda a, b: a >= b), _compare(current_rank, 50, lambda a, b: a > b), _compare(values["r3"], 0, lambda a, b: a < b)),
         ("前5日至少2次Top20", "当前排名>50", "R3<0")),
        ("分歧", _all(_compare(previous_count, 2, lambda a, b: a >= b), _compare(values["pct_change"], 0, lambda a, b: a < b), close_at_ma10),
         ("前5日至少2次Top20", "当日涨幅<0", "收盘≥MA10")),
        ("高潮", _all(_compare(current_rank, 5, lambda a, b: a <= b), _compare(values["amount_ratio"], 1.8, lambda a, b: a >= b), _compare(values["rising_ratio"], 0.8, lambda a, b: a >= b)),
         ("当前Top5", "成交额比≥1.8", "上涨家数占比≥0.8")),
        ("发酵", _all(_compare(recent_count, 3, lambda a, b: a >= b), _compare(values["rs_score"], 70, lambda a, b: a >= b), _compare(values["trend_score"], 75, lambda a, b: a >= b)),
         ("近5日至少3次Top20", "RS得分≥70", "趋势得分≥75")),
        ("启动", _all(_compare(current_rank, 20, lambda a, b: a <= b), None if prior_three is None else all(rank > 20 for rank in prior_three), _compare(values["pct_change"], 0, lambda a, b: a > b)),
         ("当前Top20", "前3日均未进Top20", "当日涨幅>0")),
    ]
    for label, matched, reasons in rules:
        if matched is True:
            return label, reasons
        if matched is None:
            return "未知", ("更高优先级阶段的关键字段缺失",)
    return "普通", ("未触发阶段规则",)


def _compare(left, right, operation):
    return None if left is None or right is None else operation(left, right)


def _all(*values):
    if False in values:
        return False
    return None if None in values else True


def _value(bars, day, attribute):
    bar = bars.get(day)
    if bar is None:
        return None
    value = getattr(bar, attribute)
    return value if isinstance(value, (int, float)) and math.isfinite(value) else None


def _subtract(left, right):
    return None if left is None or right is None else left - right


def _mean(left, right):
    return None if left is None or right is None else (left + right) / 2
