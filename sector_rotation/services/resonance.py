"""Four-quadrant dual-sector resonance mapping and lifecycle timing synergy (M2)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Mapping, Sequence

from .clustering import ClusteringResult, ConceptCluster
from .dual_scoring import ConceptHeatScore, IndustryStrengthScore
from .lifecycle import SectorLifecycle
from .scoring import SectorSeries, _moving_average, _value


QUADRANT_LABELS = {
    "dual_resonance": "双板块共振",
    "concept_only": "纯题材驱动",
    "industry_only": "行业独立走强",
    "both_weak": "双弱无主线",
}

WINDOW_LABELS = {
    "ideal_resonance": "理想共振窗口",
    "active_resonance": "双板块共振观察",
    "caution_market_climax": "谨慎：市场全面高潮",
    "avoid_fade": "规避：已确认退潮",
    "avoid_dual_climax": "规避：概念与行业双高潮",
    "observe_only": "非核心共振象限",
}


@dataclass(frozen=True)
class StockResonance:
    stock_code: str
    trade_date: date
    quadrant: str
    quadrant_label: str
    composite_score: float | None
    concept_score: float | None
    industry_score: float | None
    concept_strong: bool
    industry_strong: bool
    cluster_id: str | None
    cluster_rank: int | None
    cluster_name: str | None
    representative_concept_id: str | None
    matched_concept_names: tuple[str, ...]
    linked_concept_names: tuple[str, ...]
    industry_id: str | None
    industry_name: str | None
    industry_rank: int | None
    concept_stage: str
    industry_stage: str
    lifecycle_window: str
    lifecycle_window_label: str
    lifecycle_notes: tuple[str, ...]
    excluded_distorted_concepts: tuple[str, ...]
    pit_status: str = "pit_exact"

    def to_dict(self) -> dict[str, Any]:
        return {
            "stock_code": self.stock_code,
            "trade_date": self.trade_date.isoformat(),
            "quadrant": self.quadrant,
            "quadrant_label": self.quadrant_label,
            "composite_score": (
                round(self.composite_score, 2) if self.composite_score is not None else None
            ),
            "concept_score": (
                round(self.concept_score, 2) if self.concept_score is not None else None
            ),
            "industry_score": (
                round(self.industry_score, 2) if self.industry_score is not None else None
            ),
            "concept_strong": self.concept_strong,
            "industry_strong": self.industry_strong,
            "cluster_id": self.cluster_id,
            "cluster_rank": self.cluster_rank,
            "cluster_name": self.cluster_name,
            "representative_concept_id": self.representative_concept_id,
            "matched_concept_names": list(self.matched_concept_names),
            "linked_concept_names": list(self.linked_concept_names),
            "industry_id": self.industry_id,
            "industry_name": self.industry_name,
            "industry_rank": self.industry_rank,
            "concept_stage": self.concept_stage,
            "industry_stage": self.industry_stage,
            "lifecycle_window": self.lifecycle_window,
            "lifecycle_window_label": self.lifecycle_window_label,
            "lifecycle_notes": list(self.lifecycle_notes),
            "excluded_distorted_concepts": list(self.excluded_distorted_concepts),
            "pit_status": self.pit_status,
        }


@dataclass(frozen=True)
class ResonanceResult:
    trade_date: date
    market_climax_ratio: float | None
    market_overheated: bool
    stocks: Mapping[str, StockResonance]
    quadrant_counts: Mapping[str, int]
    window_counts: Mapping[str, int]
    pit_status: str = "pit_exact"

    def to_dict(self) -> dict[str, Any]:
        return {
            "trade_date": self.trade_date.isoformat(),
            "market_climax_ratio": (
                round(self.market_climax_ratio, 4)
                if self.market_climax_ratio is not None
                else None
            ),
            "market_overheated": self.market_overheated,
            "quadrant_counts": dict(self.quadrant_counts),
            "window_counts": dict(self.window_counts),
            "pit_status": self.pit_status,
        }


def _latest_stage(lifecycles: Mapping[str, SectorLifecycle] | None, sector_id: str | None) -> str:
    if not lifecycles or not sector_id:
        return "未知"
    lc = lifecycles.get(sector_id)
    if lc is None or lc.latest is None:
        return "未知"
    return lc.latest.confirmed_stage


def _sector_above_ma10(
    series_by_id: Mapping[str, SectorSeries] | None,
    sector_id: str | None,
    trading_days: Sequence[date] | None,
    as_of: date,
) -> bool | None:
    if not series_by_id or not sector_id or not trading_days:
        return None
    series = series_by_id.get(sector_id)
    if series is None or as_of not in trading_days:
        return None
    days = list(trading_days)[: list(trading_days).index(as_of) + 1]
    bars = {bar.trade_date: bar for bar in series.daily}
    close = _value(bars, as_of, "close")
    ma10 = _moving_average(bars, days, 10)
    if close is None or ma10 is None:
        return None
    return close >= ma10


def _cluster_sort_key(cluster: ConceptCluster) -> tuple[bool, float, int, str]:
    return (
        cluster.representative_score is None,
        -(cluster.representative_score if cluster.representative_score is not None else -1e9),
        cluster.cluster_rank if cluster.cluster_rank is not None else 999999,
        cluster.cluster_id,
    )


def _industry_sort_key(score: IndustryStrengthScore) -> tuple[bool, float, int, str]:
    return (
        score.total_score is None,
        -(score.total_score if score.total_score is not None else -1e9),
        score.rank if score.rank is not None else 999999,
        score.sector_id,
    )


def evaluate_dual_resonance(
    *,
    trade_date: date,
    concept_scores: Sequence[ConceptHeatScore],
    clustering: ClusteringResult,
    industry_scores: Sequence[IndustryStrengthScore],
    concept_members_by_sector: Mapping[str, Sequence[str]],
    industry_members_by_sector: Mapping[str, Sequence[str]],
    concept_lifecycles: Mapping[str, SectorLifecycle] | None = None,
    industry_lifecycles: Mapping[str, SectorLifecycle] | None = None,
    concept_series_by_id: Mapping[str, SectorSeries] | None = None,
    trading_days: Sequence[date] | None = None,
    concept_top_n: int = 20,
    concept_weight: float = 0.60,
    industry_weight: float = 0.40,
    market_climax_threshold: float = 0.30,
    pit_status: str = "pit_exact",
) -> ResonanceResult:
    """Map every constituent stock onto the four dual-sector resonance quadrants."""
    if abs((concept_weight + industry_weight) - 1.0) > 1e-6:
        raise ValueError("concept_weight + industry_weight must equal 1.0")

    cluster_by_id = {cluster.cluster_id: cluster for cluster in clustering.clusters}
    concept_score_by_id = {score.sector_id: score for score in concept_scores}
    industry_score_by_id = {score.sector_id: score for score in industry_scores}

    # Build stock -> concept names & clusters
    stock_to_concept_ids: dict[str, list[str]] = {}
    for sector_id, members in concept_members_by_sector.items():
        if sector_id not in concept_score_by_id:
            continue
        for code in members:
            code_str = str(code).strip()
            if code_str:
                stock_to_concept_ids.setdefault(code_str, []).append(sector_id)

    stock_to_industry_ids: dict[str, list[str]] = {}
    for sector_id, members in industry_members_by_sector.items():
        if sector_id not in industry_score_by_id:
            continue
        for code in members:
            code_str = str(code).strip()
            if code_str:
                stock_to_industry_ids.setdefault(code_str, []).append(sector_id)

    # Market-wide climax check among top deduplicated non-distorted clusters
    top_clusters = [
        cl for cl in clustering.clusters
        if cl.cluster_rank is not None and cl.cluster_rank <= concept_top_n and cl.weight_distorted is not True
    ]
    if top_clusters and concept_lifecycles:
        climax_cnt = sum(
            _latest_stage(concept_lifecycles, cl.representative_id) == "高潮"
            for cl in top_clusters
        )
        market_climax_ratio: float | None = climax_cnt / len(top_clusters)
        market_overheated = market_climax_ratio >= market_climax_threshold
    else:
        market_climax_ratio = None
        market_overheated = False

    all_stocks = sorted(set(stock_to_concept_ids) | set(stock_to_industry_ids))
    stock_results: dict[str, StockResonance] = {}
    quadrant_counts = {key: 0 for key in QUADRANT_LABELS}
    window_counts = {key: 0 for key in WINDOW_LABELS}

    for stock_code in all_stocks:
        # 1. Concept side (via deduplicated clusters)
        matched_cids = sorted(set(stock_to_concept_ids.get(stock_code, [])))
        cluster_ids = sorted({
            clustering.concept_to_cluster[sid]
            for sid in matched_cids
            if sid in clustering.concept_to_cluster
        })
        clusters = [cluster_by_id[cid] for cid in cluster_ids if cid in cluster_by_id]
        valid_clusters = [cl for cl in clusters if cl.weight_distorted is not True]
        distorted_clusters = [cl for cl in clusters if cl.weight_distorted is True]
        excluded_distorted = tuple(
            f"{cl.representative_name}({'；'.join(cl.distortion_reasons)})"
            for cl in sorted(distorted_clusters, key=_cluster_sort_key)
        )

        # Prefer highest-scoring qualifying cluster; otherwise highest-scoring valid cluster
        qualifying_clusters = [
            cl for cl in valid_clusters
            if cl.cluster_rank is not None
            and cl.cluster_rank <= concept_top_n
            and cl.persistence_passed
        ]
        best_cluster: ConceptCluster | None = None
        if qualifying_clusters:
            best_cluster = sorted(qualifying_clusters, key=_cluster_sort_key)[0]
        elif valid_clusters:
            best_cluster = sorted(valid_clusters, key=_cluster_sort_key)[0]

        concept_strong = bool(qualifying_clusters)
        concept_score = best_cluster.representative_score if best_cluster is not None else None
        matched_concept_names = tuple(
            concept_score_by_id[sid].sector_name
            for sid in matched_cids
            if sid in concept_score_by_id
        )
        linked_names = (
            tuple(link.representative_name for link in best_cluster.linked_clusters)
            if best_cluster is not None
            else ()
        )

        # 2. Industry side
        matched_iids = sorted(set(stock_to_industry_ids.get(stock_code, [])))
        industries = [industry_score_by_id[sid] for sid in matched_iids if sid in industry_score_by_id]
        valid_industries = [ind for ind in industries if ind.weight_distorted is not True]
        best_industry = (
            sorted(valid_industries, key=_industry_sort_key)[0]
            if valid_industries
            else (sorted(industries, key=_industry_sort_key)[0] if industries else None)
        )
        industry_strong = bool(
            best_industry is not None
            and best_industry.weight_distorted is not True
            and best_industry.in_top_pool
        )
        industry_score = (
            best_industry.total_score
            if best_industry is not None and best_industry.weight_distorted is not True
            else None
        )

        # 3. Composite score S = 0.6 * S_concept + 0.4 * S_industry (strictly NULL if either missing)
        if concept_score is not None and industry_score is not None:
            composite_score: float | None = (
                concept_weight * concept_score + industry_weight * industry_score
            )
        else:
            composite_score = None

        # 4. Four quadrants
        if concept_strong and industry_strong:
            quadrant = "dual_resonance"
        elif concept_strong and not industry_strong:
            quadrant = "concept_only"
        elif not concept_strong and industry_strong:
            quadrant = "industry_only"
        else:
            quadrant = "both_weak"

        # 5. Lifecycle synergy
        rep_id = best_cluster.representative_id if best_cluster is not None else None
        ind_id = best_industry.sector_id if best_industry is not None else None
        concept_stage = _latest_stage(concept_lifecycles, rep_id)
        industry_stage = _latest_stage(industry_lifecycles, ind_id)
        lifecycle_notes: list[str] = []

        if concept_stage == "退潮" or industry_stage == "退潮":
            window = "avoid_fade"
            lifecycle_notes.append(f"概念({concept_stage})/行业({industry_stage})存在已确认退潮，暂停新开仓")
        elif concept_stage == "高潮" and industry_stage == "高潮":
            window = "avoid_dual_climax"
            lifecycle_notes.append("概念与行业双双处于高潮阶段，规避追高")
        elif quadrant == "dual_resonance" and market_overheated:
            window = "caution_market_climax"
            lifecycle_notes.append(
                f"Top{concept_top_n}概念高潮占比{(market_climax_ratio or 0) * 100:.1f}%，市场偏全面高潮"
            )
        elif quadrant == "dual_resonance":
            above_ma10 = (
                _sector_above_ma10(concept_series_by_id, rep_id, trading_days, trade_date)
                if concept_stage == "分歧"
                else None
            )
            if concept_stage == "发酵":
                window = "ideal_resonance"
                lifecycle_notes.append("概念已确认发酵且行业进入强度Top30%共振")
            elif concept_stage == "分歧" and above_ma10 is not False:
                window = "ideal_resonance"
                lifecycle_notes.append("概念分歧且收盘不破MA10，行业同步共振")
            else:
                window = "active_resonance"
                lifecycle_notes.append(f"双板块共振成立（概念阶段:{concept_stage}，行业阶段:{industry_stage}）")
        else:
            window = "observe_only"
            lifecycle_notes.append(f"当前象限为{QUADRANT_LABELS[quadrant]}，不纳入核心共振选股池")

        quadrant_counts[quadrant] += 1
        window_counts[window] += 1
        stock_results[stock_code] = StockResonance(
            stock_code=stock_code,
            trade_date=trade_date,
            quadrant=quadrant,
            quadrant_label=QUADRANT_LABELS[quadrant],
            composite_score=composite_score,
            concept_score=concept_score,
            industry_score=industry_score,
            concept_strong=concept_strong,
            industry_strong=industry_strong,
            cluster_id=best_cluster.cluster_id if best_cluster is not None else None,
            cluster_rank=best_cluster.cluster_rank if best_cluster is not None else None,
            cluster_name=best_cluster.representative_name if best_cluster is not None else None,
            representative_concept_id=rep_id,
            matched_concept_names=matched_concept_names,
            linked_concept_names=linked_names,
            industry_id=ind_id,
            industry_name=best_industry.sector_name if best_industry is not None else None,
            industry_rank=best_industry.rank if best_industry is not None else None,
            concept_stage=concept_stage,
            industry_stage=industry_stage,
            lifecycle_window=window,
            lifecycle_window_label=WINDOW_LABELS[window],
            lifecycle_notes=tuple(lifecycle_notes),
            excluded_distorted_concepts=excluded_distorted,
            pit_status=pit_status,
        )

    return ResonanceResult(
        trade_date=trade_date,
        market_climax_ratio=market_climax_ratio,
        market_overheated=market_overheated,
        stocks=stock_results,
        quadrant_counts=quadrant_counts,
        window_counts=window_counts,
        pit_status=pit_status,
    )
