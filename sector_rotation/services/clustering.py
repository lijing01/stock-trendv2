"""Concept hotspot Jaccard deduplication, clustering, and linked-theme detection."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import math
from typing import Any, Mapping, Sequence

from .dual_scoring import ConceptHeatScore
from .scoring import SectorSeries


@dataclass(frozen=True)
class LinkedCluster:
    cluster_id: str
    representative_id: str
    representative_name: str
    jaccard: float
    return_corr: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "cluster_id": self.cluster_id,
            "representative_id": self.representative_id,
            "representative_name": self.representative_name,
            "jaccard": round(self.jaccard, 4),
            "return_corr": round(self.return_corr, 4) if self.return_corr is not None else None,
        }


@dataclass(frozen=True)
class ConceptCluster:
    cluster_id: str
    cluster_rank: int | None
    representative_id: str
    representative_name: str
    representative_score: float | None
    persistence_passed: bool
    weight_distorted: bool | None
    distortion_reasons: tuple[str, ...]
    member_concept_ids: tuple[str, ...]
    member_concept_names: tuple[str, ...]
    union_stock_codes: tuple[str, ...]
    max_internal_jaccard: float | None
    avg_internal_return_corr: float | None
    linked_clusters: tuple[LinkedCluster, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "cluster_id": self.cluster_id,
            "cluster_rank": self.cluster_rank,
            "representative_id": self.representative_id,
            "representative_name": self.representative_name,
            "representative_score": self.representative_score,
            "persistence_passed": self.persistence_passed,
            "weight_distorted": self.weight_distorted,
            "distortion_reasons": list(self.distortion_reasons),
            "member_concept_ids": list(self.member_concept_ids),
            "member_concept_names": list(self.member_concept_names),
            "member_concept_count": len(self.member_concept_ids),
            "union_stock_count": len(self.union_stock_codes),
            "max_internal_jaccard": (
                round(self.max_internal_jaccard, 4) if self.max_internal_jaccard is not None else None
            ),
            "avg_internal_return_corr": (
                round(self.avg_internal_return_corr, 4)
                if self.avg_internal_return_corr is not None
                else None
            ),
            "linked_clusters": [item.to_dict() for item in self.linked_clusters],
        }


@dataclass(frozen=True)
class ClusteringResult:
    status: str  # "clustered" | "clustering_unavailable"
    cluster_threshold: float
    linked_threshold: float
    clusters: tuple[ConceptCluster, ...]
    concept_to_cluster: Mapping[str, str]
    stock_to_clusters: Mapping[str, tuple[str, ...]]
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "cluster_threshold": self.cluster_threshold,
            "linked_threshold": self.linked_threshold,
            "cluster_count": len(self.clusters),
            "note": self.note,
            "clusters": [cluster.to_dict() for cluster in self.clusters],
        }


def jaccard_similarity(left: set[str], right: set[str]) -> float | None:
    """Compute Jaccard similarity |A ∩ B| / |A ∪ B|."""
    union = left | right
    if not union:
        return None
    return len(left & right) / len(union)


def return_correlation(
    series_a: SectorSeries | None,
    series_b: SectorSeries | None,
    trading_days: Sequence[date] | None,
    *,
    as_of: date | None = None,
    window: int = 20,
) -> float | None:
    """Compute Pearson correlation of aligned daily returns over trailing trading days."""
    if series_a is None or series_b is None or not trading_days:
        return None
    calendar = list(trading_days)
    if as_of is not None:
        if as_of not in calendar:
            return None
        calendar = calendar[: calendar.index(as_of) + 1]
    target_days = calendar[-window:] if len(calendar) >= window else calendar
    min_points = min(10, window)
    if len(target_days) < min_points:
        return None

    bars_a = {bar.trade_date: bar.pct_change for bar in series_a.daily}
    bars_b = {bar.trade_date: bar.pct_change for bar in series_b.daily}
    pairs: list[tuple[float, float]] = []
    for day in target_days:
        va = bars_a.get(day)
        vb = bars_b.get(day)
        if (
            va is not None
            and vb is not None
            and math.isfinite(va)
            and math.isfinite(vb)
        ):
            pairs.append((float(va), float(vb)))
    if len(pairs) < min_points:
        return None

    xs = [p[0] for p in pairs]
    ys = [p[1] for p in pairs]
    mean_x = sum(xs) / len(xs)
    mean_y = sum(ys) / len(ys)
    cov = sum((x - mean_x) * (y - mean_y) for x, y in pairs)
    var_x = sum((x - mean_x) ** 2 for x in xs)
    var_y = sum((y - mean_y) ** 2 for y in ys)
    if var_x <= 0.0 or var_y <= 0.0:
        return None
    corr = cov / math.sqrt(var_x * var_y)
    return max(-1.0, min(1.0, corr))


def cluster_concepts(
    concept_scores: Sequence[ConceptHeatScore],
    members_by_sector: Mapping[str, Sequence[str]],
    *,
    series_by_id: Mapping[str, SectorSeries] | None = None,
    trading_days: Sequence[date] | None = None,
    as_of: date | None = None,
    cluster_threshold: float = 0.60,
    linked_threshold: float = 0.30,
    corr_window: int = 20,
) -> ClusteringResult:
    """Deduplicate overlapping concepts via point-in-time constituent Jaccard similarity.

    - J >= cluster_threshold (0.60): merged into one hotspot cluster via connected components;
      the concept with highest concept_heat score becomes cluster representative.
    - linked_threshold (0.30) <= J < cluster_threshold: annotated as linked_clusters.
    - J < linked_threshold: treated as independent themes.
    """
    if not 0.0 < linked_threshold < cluster_threshold <= 1.0:
        raise ValueError("require 0 < linked_threshold < cluster_threshold <= 1")

    score_map = {score.sector_id: score for score in concept_scores}
    member_sets: dict[str, set[str]] = {}
    for score in concept_scores:
        raw_members = members_by_sector.get(score.sector_id)
        if raw_members:
            cleaned = {str(code).strip() for code in raw_members if str(code).strip()}
            if cleaned:
                member_sets[score.sector_id] = cleaned

    if not member_sets:
        return ClusteringResult(
            status="clustering_unavailable",
            cluster_threshold=cluster_threshold,
            linked_threshold=linked_threshold,
            clusters=(),
            concept_to_cluster={},
            stock_to_clusters={},
            note="缺少点时概念成分股数据，无法执行 Jaccard 去重聚类",
        )

    sector_ids = sorted(member_sets)
    parent = {sid: sid for sid in sector_ids}

    def find(node: str) -> str:
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def union(left: str, right: str) -> None:
        ra, rb = find(left), find(right)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    pairwise_jaccard: dict[tuple[str, str], float] = {}
    for i, sid_a in enumerate(sector_ids):
        set_a = member_sets[sid_a]
        for sid_b in sector_ids[i + 1:]:
            sim = jaccard_similarity(set_a, member_sets[sid_b])
            if sim is None:
                continue
            if sim >= linked_threshold:
                pairwise_jaccard[(sid_a, sid_b)] = sim
            if sim >= cluster_threshold:
                union(sid_a, sid_b)

    components: dict[str, list[str]] = {}
    for sid in sector_ids:
        components.setdefault(find(sid), []).append(sid)

    def rep_sort_key(sid: str) -> tuple[bool, float, int, str]:
        sc = score_map[sid]
        return (
            sc.total_score is None,
            -(sc.total_score if sc.total_score is not None else -1e9),
            sc.rank if sc.rank is not None else 999999,
            sid,
        )

    draft_clusters: list[dict[str, Any]] = []
    for member_sids in components.values():
        ordered = sorted(member_sids, key=rep_sort_key)
        rep_id = ordered[0]
        rep = score_map[rep_id]
        union_stocks = sorted({code for sid in ordered for code in member_sets[sid]})

        internal_sims: list[float] = []
        internal_corrs: list[float] = []
        for idx, sid_a in enumerate(ordered):
            for sid_b in ordered[idx + 1:]:
                pair_key = (sid_a, sid_b) if sid_a < sid_b else (sid_b, sid_a)
                sim = pairwise_jaccard.get(pair_key)
                if sim is not None:
                    internal_sims.append(sim)
                if series_by_id is not None:
                    corr = return_correlation(
                        series_by_id.get(sid_a),
                        series_by_id.get(sid_b),
                        trading_days,
                        as_of=as_of,
                        window=corr_window,
                    )
                    if corr is not None:
                        internal_corrs.append(corr)

        draft_clusters.append({
            "cluster_id": f"CL_{rep_id}",
            "rep": rep,
            "ordered_ids": ordered,
            "union_stocks": union_stocks,
            "max_internal_jaccard": max(internal_sims) if internal_sims else None,
            "avg_internal_return_corr": (
                sum(internal_corrs) / len(internal_corrs) if internal_corrs else None
            ),
        })

    draft_clusters.sort(
        key=lambda item: (
            item["rep"].total_score is None,
            -(item["rep"].total_score if item["rep"].total_score is not None else -1e9),
            item["rep"].sector_id,
        )
    )

    cluster_rank_map: dict[str, int] = {}
    rank_counter = 1
    for item in draft_clusters:
        if item["rep"].total_score is not None:
            cluster_rank_map[item["cluster_id"]] = rank_counter
            rank_counter += 1

    # Detect linked clusters (0.30 <= J < 0.60)
    linked_map: dict[str, list[LinkedCluster]] = {item["cluster_id"]: [] for item in draft_clusters}
    for i, left_item in enumerate(draft_clusters):
        for right_item in draft_clusters[i + 1:]:
            best_j = 0.0
            for sid_a in left_item["ordered_ids"]:
                for sid_b in right_item["ordered_ids"]:
                    pair_key = (sid_a, sid_b) if sid_a < sid_b else (sid_b, sid_a)
                    sim = pairwise_jaccard.get(pair_key, 0.0)
                    if sim > best_j:
                        best_j = sim
            if linked_threshold <= best_j < cluster_threshold:
                corr = (
                    return_correlation(
                        series_by_id.get(left_item["rep"].sector_id),
                        series_by_id.get(right_item["rep"].sector_id),
                        trading_days,
                        as_of=as_of,
                        window=corr_window,
                    )
                    if series_by_id is not None
                    else None
                )
                linked_map[left_item["cluster_id"]].append(
                    LinkedCluster(
                        cluster_id=right_item["cluster_id"],
                        representative_id=right_item["rep"].sector_id,
                        representative_name=right_item["rep"].sector_name,
                        jaccard=best_j,
                        return_corr=corr,
                    )
                )
                linked_map[right_item["cluster_id"]].append(
                    LinkedCluster(
                        cluster_id=left_item["cluster_id"],
                        representative_id=left_item["rep"].sector_id,
                        representative_name=left_item["rep"].sector_name,
                        jaccard=best_j,
                        return_corr=corr,
                    )
                )

    clusters: list[ConceptCluster] = []
    concept_to_cluster: dict[str, str] = {}
    stock_to_clusters_sets: dict[str, list[str]] = {}

    for item in draft_clusters:
        cid = item["cluster_id"]
        rep: ConceptHeatScore = item["rep"]
        ordered_ids: list[str] = item["ordered_ids"]
        links = sorted(
            linked_map[cid],
            key=lambda link: (-link.jaccard, link.representative_id),
        )
        cluster = ConceptCluster(
            cluster_id=cid,
            cluster_rank=cluster_rank_map.get(cid),
            representative_id=rep.sector_id,
            representative_name=rep.sector_name,
            representative_score=rep.total_score,
            persistence_passed=rep.persistence_passed,
            weight_distorted=rep.weight_distorted,
            distortion_reasons=rep.distortion_reasons,
            member_concept_ids=tuple(ordered_ids),
            member_concept_names=tuple(score_map[sid].sector_name for sid in ordered_ids),
            union_stock_codes=tuple(item["union_stocks"]),
            max_internal_jaccard=item["max_internal_jaccard"],
            avg_internal_return_corr=item["avg_internal_return_corr"],
            linked_clusters=tuple(links),
        )
        clusters.append(cluster)
        for sid in ordered_ids:
            concept_to_cluster[sid] = cid
        for code in item["union_stocks"]:
            stock_to_clusters_sets.setdefault(code, []).append(cid)

    stock_to_clusters = {
        code: tuple(cids) for code, cids in sorted(stock_to_clusters_sets.items())
    }
    return ClusteringResult(
        status="clustered",
        cluster_threshold=cluster_threshold,
        linked_threshold=linked_threshold,
        clusters=tuple(clusters),
        concept_to_cluster=concept_to_cluster,
        stock_to_clusters=stock_to_clusters,
        note=f"共聚类 {len(sector_ids)} 个概念为 {len(clusters)} 个去重热点簇",
    )
