"""M4-2 sector capital role classification, real-time signals, evolution tags & evidence.

Design invariants from `docs/sector-capital-monitor-plan.md`:
- Capital role is an independent dimension alongside the existing lifecycle state machine.
- All thresholds are centralized in `Config` and labeled `research_unverified_defaults`.
- Industry (`industry`) and concept (`concept`) are ranked and judged strictly separately.
- Missing values are NEVER zero-filled; checks explicitly distinguish `pass`, `fail`,
  `missing`, and `insufficient_history`.
- Conflicts among the 5 roles are resolved deterministically by priority:
    退潮杀跌 > 主线 > 修复试错 > 退潮中 > 轮动接力
  while retaining all matched secondary roles and full per-rule evidence.
- Short-term real-time indicators (`warming` / intraday `capital_leading`) strictly require
  consecutive valid changed snapshots (`delta_status == "ok"`); otherwise explicitly report
  `insufficient_history`.
- Confirmed close role persistence (`sector_capital_role_daily`) is strictly separated from
  in-memory intraday evaluation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import math
from typing import Any, Mapping, Sequence

from ..config import Config
from .calendar import SHANGHAI, is_final_date
from .members_sync import _shanghai
from .sector_capital import (
    SECTOR_TYPES,
    SectorCapitalBatch,
    SectorCapitalSnapshot,
    SectorLeaderRef,
    StockQuoteNormalized,
    normalize_full_a_quotes,
)


ROLE_MODEL_VERSION = "m4_role_v1"

ROLE_EBBING_CRASH = "ebbing_crash"
ROLE_MAINLINE = "mainline"
ROLE_REPAIR_TRIAL = "repair_trial"
ROLE_EBBING = "ebbing"
ROLE_ROTATION_RELAY = "rotation_relay"
ROLE_NEUTRAL_WATCH = "neutral_watch"

# First-edition conflict priority from docs/sector-capital-monitor-plan.md
ROLE_PRIORITY: tuple[str, ...] = (
    ROLE_EBBING_CRASH,
    ROLE_MAINLINE,
    ROLE_REPAIR_TRIAL,
    ROLE_EBBING,
    ROLE_ROTATION_RELAY,
)
ALL_ROLES: tuple[str, ...] = ROLE_PRIORITY + (ROLE_NEUTRAL_WATCH,)

ROLE_LABELS: dict[str, str] = {
    ROLE_EBBING_CRASH: "退潮杀跌",
    ROLE_MAINLINE: "主线",
    ROLE_REPAIR_TRIAL: "修复试错",
    ROLE_EBBING: "退潮中",
    ROLE_ROTATION_RELAY: "轮动接力",
    ROLE_NEUTRAL_WATCH: "中性观察",
}

SIGNAL_FERMENTING = "fermenting"
SIGNAL_WARMING = "warming"
SIGNAL_CAPITAL_LEADING = "capital_leading"
ALL_SIGNALS: tuple[str, ...] = (
    SIGNAL_FERMENTING,
    SIGNAL_WARMING,
    SIGNAL_CAPITAL_LEADING,
)
SIGNAL_LABELS: dict[str, str] = {
    SIGNAL_FERMENTING: "实时发酵",
    SIGNAL_WARMING: "升温潜伏",
    SIGNAL_CAPITAL_LEADING: "资金先行",
}

TAG_NEW_LAUNCH = "new_launch"
TAG_CONTINUATION = "continuation"
TAG_RE_STRENGTHEN = "re_strengthen"
TAG_WEAK_TO_STRONG = "weak_to_strong"
EVOLUTION_TAG_LABELS: dict[str, str] = {
    TAG_NEW_LAUNCH: "新启动",
    TAG_CONTINUATION: "延续",
    TAG_RE_STRENGTHEN: "再度走强",
    TAG_WEAK_TO_STRONG: "弱转强",
}

STRONG_ROLES = frozenset({ROLE_MAINLINE, ROLE_ROTATION_RELAY})
EBBING_ROLES = frozenset({ROLE_EBBING, ROLE_EBBING_CRASH})


def _finite(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _parse_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _fmt_yi(amount_yuan: float | None) -> str:
    if amount_yuan is None:
        return "缺失"
    return f"{amount_yuan / 1e8:+.2f}亿"


def _fmt_pct(pct_points: float | None) -> str:
    if pct_points is None:
        return "缺失"
    return f"{pct_points:+.2f}%"


def _fmt_ratio_pct(ratio: float | None) -> str:
    if ratio is None:
        return "缺失"
    return f"{ratio * 100.0:.1f}%"


def _fmt_signed_ratio_pct(ratio: float | None) -> str:
    if ratio is None:
        return "缺失"
    return f"{ratio * 100.0:+.2f}%"


@dataclass(frozen=True)
class RuleCheck:
    key: str
    label: str
    status: str  # "pass" | "fail" | "missing" | "insufficient_history"
    passed: bool
    actual: Any = None
    threshold: Any = None
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "status": self.status,
            "passed": self.passed,
            "actual": self.actual,
            "threshold": self.threshold,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class RuleEvaluation:
    code: str
    label: str
    matched: bool
    status: str  # "matched" | "not_matched" | "insufficient_history" | "missing_data"
    checks: tuple[RuleCheck, ...]
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "label": self.label,
            "matched": self.matched,
            "status": self.status,
            "summary": self.summary,
            "checks": [c.to_dict() for c in self.checks],
        }


@dataclass(frozen=True)
class EvolutionTag:
    code: str
    label: str
    evidence: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "label": self.label,
            "evidence": self.evidence,
        }


@dataclass(frozen=True)
class LeaderSummary:
    stock_code: str
    stock_name: str
    board: str | None = None
    pct_change: float | None = None  # percentage points e.g. +5.0
    amount: float | None = None
    main_net_amount: float | None = None
    turnover: float | None = None
    is_limit_up: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "stock_code": self.stock_code,
            "stock_name": self.stock_name,
            "board": self.board,
            "pct_change": round(self.pct_change, 2) if self.pct_change is not None else None,
            "amount": round(self.amount, 2) if self.amount is not None else None,
            "amount_yi": round(self.amount / 1e8, 2) if self.amount is not None else None,
            "main_net_amount": (
                round(self.main_net_amount, 2) if self.main_net_amount is not None else None
            ),
            "main_net_yi": (
                round(self.main_net_amount / 1e8, 2) if self.main_net_amount is not None else None
            ),
            "turnover": round(self.turnover, 2) if self.turnover is not None else None,
            "is_limit_up": self.is_limit_up,
        }


@dataclass(frozen=True)
class SectorCapitalPoint:
    source: str
    sector_type: str
    sector_id: str
    sector_name: str
    trade_date: date
    member_count: int | None
    quoted_count: int | None
    active_count: int | None
    suspended_count: int | None
    quote_coverage: float | None
    capital_valid_count: int | None
    capital_coverage: float | None
    main_net_amount: float | None
    same_scope_amount: float | None
    total_active_amount: float | None
    net_inflow_ratio: float | None
    equal_weight_pct: float | None
    relative_strength_pct: float | None
    up_count: int | None
    down_count: int | None
    flat_count: int | None
    up_ratio: float | None
    limit_up_count: int | None
    limit_up_density: float | None
    capital_inflow_breadth: float | None
    top3_positive_concentration: float | None
    gain_leader: LeaderSummary | None
    capital_leader: LeaderSummary | None
    turnover_core: LeaderSummary | None
    overlap_info: dict[str, Any] = field(default_factory=dict)
    delta_main_net_amount: float | None = None
    delta_net_inflow_ratio: float | None = None
    delta_relative_strength_pct: float | None = None
    delta_snapshot_id: str | None = None
    delta_seconds: float | None = None
    delta_status: str = "insufficient_history"
    snapshot_id: str | None = None
    captured_at: datetime | None = None
    server_update_date: date | None = None
    server_update_time: str | None = None
    pit_members_date: date | None = None
    pit_status: str = "pit_exact"
    data_status: str = "ok"

    def leaders_dict(self) -> dict[str, Any]:
        return {
            "gain_leader": self.gain_leader.to_dict() if self.gain_leader else None,
            "capital_leader": self.capital_leader.to_dict() if self.capital_leader else None,
            "turnover_core": self.turnover_core.to_dict() if self.turnover_core else None,
        }


@dataclass(frozen=True)
class CapitalStrengthRank:
    inflow_score: float  # 0..100
    inflow_rank: int  # 1-based competition rank (1 = strongest inflow)
    inflow_top_pct: float  # 0.0..1.0 (<= 0.20 means top 20%)
    outflow_score: float  # 0..100
    outflow_rank: int  # 1-based competition rank (1 = strongest outflow)
    outflow_top_pct: float  # 0.0..1.0 (<= 0.20 means top 20% outflow)
    valid_sector_count: int


@dataclass(frozen=True)
class SectorCapitalJudgment:
    source: str
    sector_type: str
    sector_id: str
    sector_name: str
    trade_date: date
    mode: str  # "close" | "intraday"
    model_version: str
    role: str
    role_label: str
    matched_roles: tuple[str, ...]
    secondary_roles: tuple[str, ...]
    conflict_resolved: bool
    conflict_note: str | None
    role_evaluations: Mapping[str, RuleEvaluation]
    signal_evaluations: Mapping[str, RuleEvaluation]
    fermenting: bool
    warming: bool
    capital_leading: bool
    evolution_tags: tuple[EvolutionTag, ...]
    history_days: int
    history_window_days: int
    history_status: str  # "sufficient" | "partial" | "insufficient"
    history_note: str
    consecutive_inflow_days: int | None
    intraday_positive_delta_streak: int | None
    capital_strength: CapitalStrengthRank | None
    point: SectorCapitalPoint
    data_quality_warnings: tuple[str, ...] = ()

    @property
    def primary_role_evidence(self) -> RuleEvaluation | None:
        return self.role_evaluations.get(self.role)

    def to_dict(self) -> dict[str, Any]:
        p = self.point
        cs = self.capital_strength
        return {
            "source": self.source,
            "sector_type": self.sector_type,
            "sector_id": self.sector_id,
            "sector_name": self.sector_name,
            "trade_date": self.trade_date.isoformat(),
            "mode": self.mode,
            "model_version": self.model_version,
            "role": self.role,
            "role_label": self.role_label,
            "matched_roles": list(self.matched_roles),
            "matched_role_labels": [ROLE_LABELS[r] for r in self.matched_roles],
            "secondary_roles": list(self.secondary_roles),
            "secondary_role_labels": [ROLE_LABELS[r] for r in self.secondary_roles],
            "conflict_resolved": self.conflict_resolved,
            "conflict_note": self.conflict_note,
            "evolution_tags": [t.to_dict() for t in self.evolution_tags],
            "evolution_tag_labels": [t.label for t in self.evolution_tags],
            "history_days": self.history_days,
            "history_window_days": self.history_window_days,
            "history_status": self.history_status,
            "history_note": self.history_note,
            "consecutive_inflow_days": self.consecutive_inflow_days,
            "intraday_positive_delta_streak": self.intraday_positive_delta_streak,
            "fermenting": self.fermenting,
            "warming": self.warming,
            "capital_leading": self.capital_leading,
            "capital_strength_score": round(cs.inflow_score, 2) if cs else None,
            "capital_strength_rank": cs.inflow_rank if cs else None,
            "capital_strength_top_pct": round(cs.inflow_top_pct, 4) if cs else None,
            "outflow_strength_score": round(cs.outflow_score, 2) if cs else None,
            "outflow_strength_rank": cs.outflow_rank if cs else None,
            "outflow_strength_top_pct": round(cs.outflow_top_pct, 4) if cs else None,
            "valid_capital_sector_count": cs.valid_sector_count if cs else 0,
            "metrics": {
                "equal_weight_pct": round(p.equal_weight_pct, 2) if p.equal_weight_pct is not None else None,
                "relative_strength_pct": (
                    round(p.relative_strength_pct, 2) if p.relative_strength_pct is not None else None
                ),
                "main_net_amount": round(p.main_net_amount, 2) if p.main_net_amount is not None else None,
                "main_net_amount_yi": (
                    round(p.main_net_amount / 1e8, 2) if p.main_net_amount is not None else None
                ),
                "net_inflow_ratio": round(p.net_inflow_ratio, 5) if p.net_inflow_ratio is not None else None,
                "up_ratio": round(p.up_ratio, 4) if p.up_ratio is not None else None,
                "limit_up_count": p.limit_up_count,
                "limit_up_density": round(p.limit_up_density, 4) if p.limit_up_density is not None else None,
                "capital_inflow_breadth": (
                    round(p.capital_inflow_breadth, 4) if p.capital_inflow_breadth is not None else None
                ),
                "top3_positive_concentration": (
                    round(p.top3_positive_concentration, 4)
                    if p.top3_positive_concentration is not None
                    else None
                ),
                "delta_main_net_amount": (
                    round(p.delta_main_net_amount, 2) if p.delta_main_net_amount is not None else None
                ),
                "delta_main_net_yi": (
                    round(p.delta_main_net_amount / 1e8, 3)
                    if p.delta_main_net_amount is not None
                    else None
                ),
                "delta_net_inflow_ratio": (
                    round(p.delta_net_inflow_ratio, 5) if p.delta_net_inflow_ratio is not None else None
                ),
                "delta_relative_strength_pct": (
                    round(p.delta_relative_strength_pct, 3)
                    if p.delta_relative_strength_pct is not None
                    else None
                ),
                "delta_status": p.delta_status,
                "delta_seconds": round(p.delta_seconds, 1) if p.delta_seconds is not None else None,
                "quote_coverage": round(p.quote_coverage, 4) if p.quote_coverage is not None else None,
                "capital_coverage": (
                    round(p.capital_coverage, 4) if p.capital_coverage is not None else None
                ),
                "member_count": p.member_count,
                "active_count": p.active_count,
            },
            "leaders": p.leaders_dict(),
            "overlap_info": dict(p.overlap_info),
            "role_evidence": {k: v.to_dict() for k, v in self.role_evaluations.items()},
            "signal_evidence": {k: v.to_dict() for k, v in self.signal_evaluations.items()},
            "data_status": p.data_status,
            "data_quality_warnings": list(self.data_quality_warnings),
            "server_update_date": p.server_update_date.isoformat() if p.server_update_date else None,
            "server_update_time": p.server_update_time,
            "pit_members_date": p.pit_members_date.isoformat() if p.pit_members_date else None,
            "pit_status": p.pit_status,
        }

    def to_daily_db_row(self, *, computed_at: datetime, available_at: datetime) -> dict[str, Any]:
        cs = self.capital_strength
        return {
            "source": self.source,
            "sector_type": self.sector_type,
            "sector_id": self.sector_id,
            "trade_date": self.trade_date,
            "model_version": self.model_version,
            "sector_name": self.sector_name,
            "role": self.role,
            "role_label": self.role_label,
            "matched_roles": list(self.matched_roles),
            "conflict_resolved": self.conflict_resolved,
            "evolution_tags": [t.to_dict() for t in self.evolution_tags],
            "history_days": self.history_days,
            "history_status": self.history_status,
            "fermenting": self.fermenting,
            "warming": self.warming,
            "capital_leading": self.capital_leading,
            "capital_strength_score": cs.inflow_score if cs else None,
            "capital_strength_rank": cs.inflow_rank if cs else None,
            "capital_strength_top_pct": cs.inflow_top_pct if cs else None,
            "outflow_strength_rank": cs.outflow_rank if cs else None,
            "outflow_strength_top_pct": cs.outflow_top_pct if cs else None,
            "role_evidence": {
                "conflict_note": self.conflict_note,
                "secondary_roles": list(self.secondary_roles),
                "history_note": self.history_note,
                "data_quality_warnings": list(self.data_quality_warnings),
                "evaluations": {k: v.to_dict() for k, v in self.role_evaluations.items()},
            },
            "signal_evidence": {k: v.to_dict() for k, v in self.signal_evaluations.items()},
            "data_status": self.point.data_status,
            "computed_at": computed_at,
            "available_at": available_at,
        }


@dataclass(frozen=True)
class SectorCapitalJudgmentBatch:
    source: str
    trade_date: date
    mode: str  # "close" | "intraday"
    model_version: str
    captured_at: datetime
    snapshot_id: str | None
    session_phase: str | None
    pit_members_date: date | None
    pit_status: str | None
    parameters: Mapping[str, Any]
    by_type: Mapping[str, tuple[SectorCapitalJudgment, ...]]
    market_benchmark: Mapping[str, Any] | None = None
    overlap_summary: Mapping[str, Any] | None = None

    def _sort_role_items(self, role: str, items: Sequence[SectorCapitalJudgment]) -> list[SectorCapitalJudgment]:
        if role in (ROLE_EBBING_CRASH, ROLE_EBBING):
            return sorted(
                items,
                key=lambda j: (
                    0 if j.capital_strength is not None else 1,
                    j.capital_strength.outflow_rank if j.capital_strength else 10**9,
                    j.point.equal_weight_pct if j.point.equal_weight_pct is not None else 1e9,
                    j.sector_id,
                ),
            )
        return sorted(
            items,
            key=lambda j: (
                0 if j.capital_strength is not None else 1,
                j.capital_strength.inflow_rank if j.capital_strength else 10**9,
                -(j.point.equal_weight_pct if j.point.equal_weight_pct is not None else -1e9),
                j.sector_id,
            ),
        )

    def summary_dict(self, *, top_n: int = 5) -> dict[str, Any]:
        """Compact summary suitable for rotation_runner metadata."""
        types_summary: dict[str, Any] = {}
        for stype in SECTOR_TYPES:
            items = self.by_type.get(stype) or ()
            role_counts = {r: 0 for r in ALL_ROLES}
            for j in items:
                role_counts[j.role] = role_counts.get(j.role, 0) + 1
            ferment = sorted(
                (j for j in items if j.fermenting),
                key=lambda j: (-(j.point.equal_weight_pct or -1e9), -(j.point.main_net_amount or -1e18), j.sector_id),
            )
            warm = sorted(
                (j for j in items if j.warming),
                key=lambda j: (-(j.point.delta_main_net_amount or -1e18), -(j.point.equal_weight_pct or -1e9), j.sector_id),
            )
            cap_lead = sorted(
                (j for j in items if j.capital_leading),
                key=lambda j: (
                    j.capital_strength.inflow_rank if j.capital_strength else 10**9,
                    -(j.point.main_net_amount or -1e18),
                    j.sector_id,
                ),
            )
            mainlines = self._sort_role_items(ROLE_MAINLINE, [j for j in items if j.role == ROLE_MAINLINE])
            crashes = self._sort_role_items(ROLE_EBBING_CRASH, [j for j in items if j.role == ROLE_EBBING_CRASH])
            types_summary[stype] = {
                "sector_count": len(items),
                "valid_capital_sectors": sum(1 for j in items if j.point.main_net_amount is not None),
                "history_days_max": max((j.history_days for j in items), default=0),
                "short_term_history_available": any(j.point.delta_status == "ok" for j in items),
                "conflict_count": sum(1 for j in items if j.conflict_resolved),
                "role_counts": role_counts,
                "signal_counts": {
                    SIGNAL_FERMENTING: len(ferment),
                    SIGNAL_WARMING: len(warm),
                    SIGNAL_CAPITAL_LEADING: len(cap_lead),
                },
                "top_mainline": [j.sector_name for j in mainlines[:top_n]],
                "top_ebbing_crash": [j.sector_name for j in crashes[:top_n]],
                "top_fermenting": [j.sector_name for j in ferment[:top_n]],
                "top_warming": [j.sector_name for j in warm[:top_n]],
                "top_capital_leading": [j.sector_name for j in cap_lead[:top_n]],
            }
        return {
            "model_version": self.model_version,
            "mode": self.mode,
            "trade_date": self.trade_date.isoformat(),
            "types": types_summary,
        }

    def to_dict(self, *, top_n: int | None = None) -> dict[str, Any]:
        types_payload: dict[str, Any] = {}
        for stype in SECTOR_TYPES:
            items = self.by_type.get(stype) or ()
            role_counts = {r: 0 for r in ALL_ROLES}
            by_role_raw: dict[str, list[SectorCapitalJudgment]] = {r: [] for r in ALL_ROLES}
            hist_counts = {"sufficient": 0, "partial": 0, "insufficient": 0}
            for j in items:
                role_counts[j.role] = role_counts.get(j.role, 0) + 1
                by_role_raw.setdefault(j.role, []).append(j)
                hist_counts[j.history_status] = hist_counts.get(j.history_status, 0) + 1

            by_role_out: dict[str, list[dict[str, Any]]] = {}
            for r in ALL_ROLES:
                ordered_r = self._sort_role_items(r, by_role_raw.get(r, ()))
                sliced_r = ordered_r[:top_n] if top_n is not None else ordered_r
                by_role_out[r] = [j.to_dict() for j in sliced_r]

            ferment = sorted(
                (j for j in items if j.fermenting),
                key=lambda j: (
                    -(j.point.equal_weight_pct if j.point.equal_weight_pct is not None else -1e9),
                    -(j.point.net_inflow_ratio if j.point.net_inflow_ratio is not None else -1e9),
                    j.sector_id,
                ),
            )
            warm = sorted(
                (j for j in items if j.warming),
                key=lambda j: (
                    -(j.point.delta_main_net_amount if j.point.delta_main_net_amount is not None else -1e18),
                    -(j.point.delta_relative_strength_pct if j.point.delta_relative_strength_pct is not None else -1e9),
                    j.sector_id,
                ),
            )
            cap_lead = sorted(
                (j for j in items if j.capital_leading),
                key=lambda j: (
                    j.capital_strength.inflow_rank if j.capital_strength else 10**9,
                    -(j.point.main_net_amount if j.point.main_net_amount is not None else -1e18),
                    j.sector_id,
                ),
            )
            ordered_all = sorted(
                items,
                key=lambda j: (
                    0 if j.capital_strength is not None else 1,
                    j.capital_strength.inflow_rank if j.capital_strength else 10**9,
                    j.sector_id,
                ),
            )
            selected_all = ordered_all[:top_n] if top_n is not None else ordered_all

            types_payload[stype] = {
                "sector_count": len(items),
                "valid_capital_sectors": sum(1 for j in items if j.point.main_net_amount is not None),
                "history_days_max": max((j.history_days for j in items), default=0),
                "history_status_counts": hist_counts,
                "conflict_count": sum(1 for j in items if j.conflict_resolved),
                "role_counts": role_counts,
                "signal_counts": {
                    SIGNAL_FERMENTING: len(ferment),
                    SIGNAL_WARMING: len(warm),
                    SIGNAL_CAPITAL_LEADING: len(cap_lead),
                    "warming_insufficient_history": sum(
                        1
                        for j in items
                        if j.signal_evaluations[SIGNAL_WARMING].status == "insufficient_history"
                    ),
                    "capital_leading_insufficient_history": sum(
                        1
                        for j in items
                        if j.signal_evaluations[SIGNAL_CAPITAL_LEADING].status == "insufficient_history"
                    ),
                },
                "by_role": by_role_out,
                "realtime_boards": {
                    "short_term_history_available": any(j.point.delta_status == "ok" for j in items),
                    SIGNAL_FERMENTING: [
                        j.to_dict() for j in (ferment[:top_n] if top_n is not None else ferment)
                    ],
                    SIGNAL_WARMING: [
                        j.to_dict() for j in (warm[:top_n] if top_n is not None else warm)
                    ],
                    SIGNAL_CAPITAL_LEADING: [
                        j.to_dict() for j in (cap_lead[:top_n] if top_n is not None else cap_lead)
                    ],
                },
                "sectors": [j.to_dict() for j in selected_all],
            }

        return {
            "source": self.source,
            "trade_date": self.trade_date.isoformat(),
            "mode": self.mode,
            "model_version": self.model_version,
            "captured_at": self.captured_at.isoformat(),
            "snapshot_id": self.snapshot_id,
            "session_phase": self.session_phase,
            "pit_members_date": self.pit_members_date.isoformat() if self.pit_members_date else None,
            "pit_status": self.pit_status,
            "role_priority": list(ROLE_PRIORITY),
            "role_labels": dict(ROLE_LABELS),
            "signal_labels": dict(SIGNAL_LABELS),
            "evolution_tag_labels": dict(EVOLUTION_TAG_LABELS),
            "parameters": dict(self.parameters),
            "market_benchmark": dict(self.market_benchmark) if self.market_benchmark else None,
            "overlap_summary": dict(self.overlap_summary) if self.overlap_summary else None,
            "types": types_payload,
        }


def _leader_from_obj(raw: Any) -> LeaderSummary | None:
    if raw is None:
        return None
    if isinstance(raw, LeaderSummary):
        return raw
    if isinstance(raw, SectorLeaderRef):
        return LeaderSummary(
            stock_code=str(raw.stock_code),
            stock_name=str(raw.stock_name),
            board=raw.board,
            pct_change=_finite(raw.pct_change),
            amount=_finite(raw.amount),
            main_net_amount=_finite(raw.main_net_amount),
            turnover=_finite(raw.turnover),
            is_limit_up=bool(raw.is_limit_up),
        )
    if isinstance(raw, Mapping):
        code = str(raw.get("stock_code") or "").strip()
        if not code:
            return None
        name = str(raw.get("stock_name") or code).strip()
        return LeaderSummary(
            stock_code=code,
            stock_name=name,
            board=str(raw["board"]) if raw.get("board") is not None else None,
            pct_change=_finite(raw.get("pct_change")),
            amount=_finite(raw.get("amount")),
            main_net_amount=_finite(raw.get("main_net_amount")),
            turnover=_finite(raw.get("turnover")),
            is_limit_up=bool(raw.get("is_limit_up", False)),
        )
    return None


def point_from_snapshot_or_row(
    item: SectorCapitalPoint | SectorCapitalSnapshot | Mapping[str, Any],
    *,
    default_source: str = "tdx",
    default_sector_type: str | None = None,
    default_trade_date: date | None = None,
) -> SectorCapitalPoint:
    """Normalize either an in-memory `SectorCapitalSnapshot` or a DuckDB dict row."""
    if isinstance(item, SectorCapitalPoint):
        return item
    if isinstance(item, SectorCapitalSnapshot):
        return SectorCapitalPoint(
            source=item.source,
            sector_type=item.sector_type,
            sector_id=str(item.sector_id),
            sector_name=str(item.sector_name),
            trade_date=item.trade_date,
            member_count=item.member_count,
            quoted_count=item.quoted_count,
            active_count=item.active_count,
            suspended_count=item.suspended_count,
            quote_coverage=item.quote_coverage,
            capital_valid_count=item.capital_valid_count,
            capital_coverage=item.capital_coverage,
            main_net_amount=_finite(item.main_net_amount),
            same_scope_amount=_finite(item.same_scope_amount),
            total_active_amount=_finite(item.total_active_amount),
            net_inflow_ratio=_finite(item.net_inflow_ratio),
            equal_weight_pct=_finite(item.equal_weight_pct),
            relative_strength_pct=_finite(item.relative_strength_pct),
            up_count=item.up_count,
            down_count=item.down_count,
            flat_count=item.flat_count,
            up_ratio=_finite(item.up_ratio),
            limit_up_count=item.limit_up_count,
            limit_up_density=_finite(item.limit_up_density),
            capital_inflow_breadth=_finite(item.capital_inflow_breadth),
            top3_positive_concentration=_finite(item.top3_positive_concentration),
            gain_leader=_leader_from_obj(item.gain_leader),
            capital_leader=_leader_from_obj(item.capital_leader),
            turnover_core=_leader_from_obj(item.turnover_core),
            overlap_info=dict(item.overlap_info or {}),
            delta_main_net_amount=_finite(item.delta_main_net_amount),
            delta_net_inflow_ratio=_finite(item.delta_net_inflow_ratio),
            delta_relative_strength_pct=_finite(item.delta_relative_strength_pct),
            delta_snapshot_id=item.delta_snapshot_id,
            delta_seconds=_finite(item.delta_seconds),
            delta_status=item.delta_status or "insufficient_history",
            server_update_date=item.server_update_date,
            server_update_time=item.server_update_time,
            pit_members_date=item.pit_members_date,
            pit_status=item.pit_status or "pit_exact",
            data_status=item.data_status or "ok",
        )

    leaders = item.get("leaders") if isinstance(item.get("leaders"), Mapping) else {}
    gain_l = _leader_from_obj(item.get("gain_leader") if "gain_leader" in item else leaders.get("gain_leader"))
    cap_l = _leader_from_obj(item.get("capital_leader") if "capital_leader" in item else leaders.get("capital_leader"))
    core_l = _leader_from_obj(item.get("turnover_core") if "turnover_core" in item else leaders.get("turnover_core"))

    td = _parse_date(item.get("trade_date")) or default_trade_date
    if td is None:
        raise ValueError("trade_date is required on sector capital row")
    stype = str(item.get("sector_type") or default_sector_type or "")
    sid = str(item.get("sector_id") or "")
    sname = str(item.get("sector_name") or sid)

    cap_valid_cnt = item.get("capital_valid_count")
    main_net = _finite(item.get("main_net_amount"))
    quote_cov = _finite(item.get("quote_coverage"))
    cap_cov = _finite(item.get("capital_coverage"))
    explicit_status = item.get("data_status")
    if explicit_status:
        d_status = str(explicit_status)
    elif main_net is None or (cap_valid_cnt is not None and int(cap_valid_cnt) == 0):
        d_status = "capital_missing"
    elif quote_cov is not None and quote_cov < 0.90:
        d_status = "low_quote_coverage"
    elif cap_cov is not None and cap_cov < 0.80:
        d_status = "low_capital_coverage"
    else:
        d_status = "ok"

    cap_at_raw = item.get("captured_at")
    cap_at = _shanghai(cap_at_raw) if isinstance(cap_at_raw, datetime) else None

    return SectorCapitalPoint(
        source=str(item.get("source") or default_source),
        sector_type=stype,
        sector_id=sid,
        sector_name=sname,
        trade_date=td,
        member_count=int(item["member_count"]) if item.get("member_count") is not None else None,
        quoted_count=int(item["quoted_count"]) if item.get("quoted_count") is not None else None,
        active_count=int(item["active_count"]) if item.get("active_count") is not None else None,
        suspended_count=int(item["suspended_count"]) if item.get("suspended_count") is not None else None,
        quote_coverage=quote_cov,
        capital_valid_count=int(cap_valid_cnt) if cap_valid_cnt is not None else None,
        capital_coverage=cap_cov,
        main_net_amount=main_net,
        same_scope_amount=_finite(item.get("same_scope_amount")),
        total_active_amount=_finite(item.get("total_active_amount")),
        net_inflow_ratio=_finite(item.get("net_inflow_ratio")),
        equal_weight_pct=_finite(item.get("equal_weight_pct")),
        relative_strength_pct=_finite(item.get("relative_strength_pct")),
        up_count=int(item["up_count"]) if item.get("up_count") is not None else None,
        down_count=int(item["down_count"]) if item.get("down_count") is not None else None,
        flat_count=int(item["flat_count"]) if item.get("flat_count") is not None else None,
        up_ratio=_finite(item.get("up_ratio")),
        limit_up_count=int(item["limit_up_count"]) if item.get("limit_up_count") is not None else None,
        limit_up_density=_finite(item.get("limit_up_density")),
        capital_inflow_breadth=_finite(item.get("capital_inflow_breadth")),
        top3_positive_concentration=_finite(item.get("top3_positive_concentration")),
        gain_leader=gain_l,
        capital_leader=cap_l,
        turnover_core=core_l,
        overlap_info=dict(item.get("overlap_info") or {}) if isinstance(item.get("overlap_info"), Mapping) else {},
        delta_main_net_amount=_finite(item.get("delta_main_net_amount")),
        delta_net_inflow_ratio=_finite(item.get("delta_net_inflow_ratio")),
        delta_relative_strength_pct=_finite(item.get("delta_relative_strength_pct")),
        delta_snapshot_id=str(item["delta_snapshot_id"]) if item.get("delta_snapshot_id") is not None else None,
        delta_seconds=_finite(item.get("delta_seconds")),
        delta_status=str(item.get("delta_status") or "insufficient_history"),
        snapshot_id=str(item["snapshot_id"]) if item.get("snapshot_id") is not None else None,
        captured_at=cap_at,
        server_update_date=_parse_date(item.get("server_update_date")),
        server_update_time=str(item["server_update_time"]) if item.get("server_update_time") is not None else None,
        pit_members_date=_parse_date(item.get("pit_members_date")),
        pit_status=str(item.get("pit_status") or "pit_exact"),
        data_status=d_status,
    )


def _midrank_percentiles(values: Mapping[str, float]) -> dict[str, float]:
    """Compute ascending mid-rank percentiles in [0.0, 1.0] (higher value -> closer to 1.0)."""
    n = len(values)
    if n == 0:
        return {}
    if n == 1:
        only_key = next(iter(values))
        return {only_key: 1.0}
    sorted_vals = sorted(values.values())
    out: dict[str, float] = {}
    for key, val in values.items():
        below = 0
        equal = 0
        for v in sorted_vals:
            if v < val:
                below += 1
            elif v == val:
                equal += 1
            else:
                break
        out[key] = (below + 0.5 * (equal - 1)) / (n - 1)
    return out


def compute_capital_strength_rankings(
    points: Sequence[SectorCapitalPoint],
) -> dict[str, CapitalStrengthRank]:
    """Rank valid-capital sectors within one sector_type for inflow and outflow strength.

    Composite strength combines `main_net_amount` percentile and `net_inflow_ratio`
    percentile equally (falling back to `main_net_amount` percentile if ratio is missing).
    Sectors with missing `main_net_amount` are strictly excluded from the denominator.
    """
    valid = [p for p in points if p.main_net_amount is not None]
    n = len(valid)
    if n == 0:
        return {}

    inflow_amt_map = {p.sector_id: p.main_net_amount for p in valid if p.main_net_amount is not None}
    inflow_ratio_map = {
        p.sector_id: p.net_inflow_ratio for p in valid if p.net_inflow_ratio is not None
    }
    inflow_amt_pct = _midrank_percentiles(inflow_amt_map)
    inflow_ratio_pct = _midrank_percentiles(inflow_ratio_map)

    outflow_amt_map = {sid: -val for sid, val in inflow_amt_map.items()}
    outflow_ratio_map = {sid: -val for sid, val in inflow_ratio_map.items()}
    outflow_amt_pct = _midrank_percentiles(outflow_amt_map)
    outflow_ratio_pct = _midrank_percentiles(outflow_ratio_map)

    inflow_scores: dict[str, float] = {}
    outflow_scores: dict[str, float] = {}
    for p in valid:
        sid = p.sector_id
        if sid in inflow_ratio_pct:
            inflow_scores[sid] = 0.5 * inflow_amt_pct[sid] + 0.5 * inflow_ratio_pct[sid]
            outflow_scores[sid] = 0.5 * outflow_amt_pct[sid] + 0.5 * outflow_ratio_pct[sid]
        else:
            inflow_scores[sid] = inflow_amt_pct[sid]
            outflow_scores[sid] = outflow_amt_pct[sid]

    eps = 1e-12
    all_in_vals = list(inflow_scores.values())
    all_out_vals = list(outflow_scores.values())
    result: dict[str, CapitalStrengthRank] = {}
    for p in valid:
        sid = p.sector_id
        in_s = inflow_scores[sid]
        out_s = outflow_scores[sid]
        in_better = sum(1 for v in all_in_vals if v > in_s + eps)
        out_better = sum(1 for v in all_out_vals if v > out_s + eps)
        in_top_pct = (in_better / (n - 1)) if n > 1 else 0.0
        out_top_pct = (out_better / (n - 1)) if n > 1 else 0.0
        result[sid] = CapitalStrengthRank(
            inflow_score=round(in_s * 100.0, 2),
            inflow_rank=in_better + 1,
            inflow_top_pct=in_top_pct,
            outflow_score=round(out_s * 100.0, 2),
            outflow_rank=out_better + 1,
            outflow_top_pct=out_top_pct,
            valid_sector_count=n,
        )
    return result


def _finalize_rule(code: str, label: str, checks: Sequence[RuleCheck]) -> RuleEvaluation:
    checks_t = tuple(checks)
    if all(c.passed for c in checks_t):
        summary = "；".join(c.detail for c in checks_t if c.detail)
        return RuleEvaluation(
            code=code,
            label=label,
            matched=True,
            status="matched",
            checks=checks_t,
            summary=summary,
        )
    failed = [c for c in checks_t if c.status == "fail"]
    missing = [c for c in checks_t if c.status == "missing"]
    insuff = [c for c in checks_t if c.status == "insufficient_history"]
    if failed:
        status = "not_matched"
        reasons = failed
    elif missing:
        status = "missing_data"
        reasons = missing
    else:
        status = "insufficient_history"
        reasons = insuff
    summary = "；".join(c.detail for c in reasons if c.detail)
    return RuleEvaluation(
        code=code,
        label=label,
        matched=False,
        status=status,
        checks=checks_t,
        summary=summary,
    )


def _normalize_stock_quote_lookup(
    stock_quotes: Mapping[str, StockQuoteNormalized | Mapping[str, Any]] | Sequence[Mapping[str, Any]] | None,
    *,
    trade_date: date,
) -> dict[str, dict[str, Any]] | None:
    """Normalize optional stock-level quote lookup to `{code: {pct_change_pct, is_limit_down, stock_name}}`."""
    if stock_quotes is None:
        return None
    out: dict[str, dict[str, Any]] = {}
    if isinstance(stock_quotes, Mapping):
        for raw_code, val in stock_quotes.items():
            code = str(raw_code).strip()
            if not code:
                continue
            if isinstance(val, StockQuoteNormalized):
                out[code] = {
                    "stock_name": val.stock_name,
                    "pct_change_pct": val.pct_change_pct,
                    "is_limit_down": bool(val.is_limit_down),
                    "is_suspended": bool(val.is_suspended),
                }
            elif isinstance(val, Mapping):
                pct_pct = _finite(val.get("pct_change_pct"))
                if pct_pct is None:
                    raw_pct = _finite(val.get("pct_change"))
                    if raw_pct is not None:
                        # Heuristic: stock_daily / StockQuoteNormalized store decimal ratios,
                        # unless caller explicitly flags pct_unit="percent".
                        unit = str(val.get("pct_unit") or "ratio")
                        pct_pct = raw_pct if unit == "percent" else raw_pct * 100.0
                out[code] = {
                    "stock_name": str(val.get("stock_name") or val.get("name") or code),
                    "pct_change_pct": pct_pct,
                    "is_limit_down": bool(val.get("is_limit_down", False)),
                    "is_suspended": bool(val.get("is_suspended", False)),
                }
        return out

    norm_map, _, _ = normalize_full_a_quotes(stock_quotes, trade_date=trade_date)
    for code, q in norm_map.items():
        out[code] = {
            "stock_name": q.stock_name,
            "pct_change_pct": q.pct_change_pct,
            "is_limit_down": bool(q.is_limit_down),
            "is_suspended": bool(q.is_suspended),
        }
    return out


def _is_prior_day_strong(
    point: SectorCapitalPoint,
    rank: CapitalStrengthRank | None,
    prior_role: str | None,
    cfg: Config,
) -> tuple[bool, str | None]:
    if prior_role in STRONG_ROLES:
        return True, f"{point.trade_date.isoformat()}曾为{ROLE_LABELS[prior_role]}"
    if point.main_net_amount is None or point.main_net_amount <= 0:
        return False, None
    inflow_ok = rank is not None and rank.inflow_top_pct <= cfg.role_relay_capital_top_pct
    gain_ok = point.equal_weight_pct is not None and point.equal_weight_pct >= cfg.role_mainline_min_gain_pct
    up_ok = point.up_ratio is not None and point.up_ratio >= cfg.role_mainline_min_up_ratio
    if inflow_ok and gain_ok and up_ok:
        return (
            True,
            f"{point.trade_date.isoformat()}资金前{rank.inflow_top_pct * 100.0:.0f}%/涨{_fmt_pct(point.equal_weight_pct)}/上涨比{_fmt_ratio_pct(point.up_ratio)}",
        )
    if (
        point.equal_weight_pct is not None
        and point.equal_weight_pct >= 1.5
        and point.up_ratio is not None
        and point.up_ratio >= 0.60
    ):
        return (
            True,
            f"{point.trade_date.isoformat()}净流入{_fmt_yi(point.main_net_amount)}且涨{_fmt_pct(point.equal_weight_pct)}",
        )
    return False, None


def _is_prior_day_ebbing(
    point: SectorCapitalPoint,
    rank: CapitalStrengthRank | None,
    prior_role: str | None,
    cfg: Config,
) -> tuple[bool, str | None]:
    if prior_role in EBBING_ROLES:
        return True, f"{point.trade_date.isoformat()}曾为{ROLE_LABELS[prior_role]}"
    if point.main_net_amount is None or point.main_net_amount >= 0:
        return False, None
    if (
        point.equal_weight_pct is not None
        and point.equal_weight_pct <= -0.5
        and point.up_ratio is not None
        and point.up_ratio <= 0.45
    ):
        return (
            True,
            f"{point.trade_date.isoformat()}净流出{_fmt_yi(point.main_net_amount)}/涨{_fmt_pct(point.equal_weight_pct)}/上涨比{_fmt_ratio_pct(point.up_ratio)}",
        )
    if (
        rank is not None
        and rank.outflow_top_pct <= 0.30
        and point.equal_weight_pct is not None
        and point.equal_weight_pct < 0.0
    ):
        return (
            True,
            f"{point.trade_date.isoformat()}净流出前{rank.outflow_top_pct * 100.0:.0f}%且涨{_fmt_pct(point.equal_weight_pct)}",
        )
    return False, None


def _compute_inflow_streaks(
    point: SectorCapitalPoint,
    prior_points: Sequence[SectorCapitalPoint],
    intraday_points: Sequence[SectorCapitalPoint],
) -> tuple[int | None, bool, int | None, bool]:
    """Return (consecutive_close_inflow_days, has_prior_capital_day, intraday_pos_delta_streak, has_intraday_valid_delta)."""
    has_prior_capital = bool(prior_points and prior_points[-1].main_net_amount is not None)
    if point.main_net_amount is None:
        close_streak: int | None = None
    elif point.main_net_amount <= 0:
        close_streak = 0
    else:
        streak = 1
        for prev in reversed(prior_points):
            if prev.main_net_amount is not None and prev.main_net_amount > 0:
                streak += 1
            else:
                break
        close_streak = streak

    # Intraday consecutive positive delta streak
    series = list(intraday_points)
    if not series or (
        point.snapshot_id is not None and series[-1].snapshot_id != point.snapshot_id
    ) or (
        point.captured_at is not None
        and series[-1].captured_at is not None
        and point.captured_at > series[-1].captured_at
    ):
        series.append(point)
    elif series and point.delta_status == "ok" and series[-1].delta_status != "ok":
        series[-1] = point

    valid_deltas = [
        p.delta_main_net_amount
        for p in series
        if p.delta_status == "ok" and p.delta_main_net_amount is not None
    ]
    if valid_deltas:
        pos_streak = 0
        for dval in reversed(valid_deltas):
            if dval > 0:
                pos_streak += 1
            else:
                break
        return close_streak, has_prior_capital, pos_streak, True
    if point.delta_status == "ok" and point.delta_main_net_amount is not None:
        return close_streak, has_prior_capital, (1 if point.delta_main_net_amount > 0 else 0), True
    return close_streak, has_prior_capital, None, False


def _eval_mainline(
    point: SectorCapitalPoint,
    rank: CapitalStrengthRank | None,
    cfg: Config,
) -> RuleEvaluation:
    checks: list[RuleCheck] = []

    # 1. Net inflow positive
    if point.main_net_amount is None:
        checks.append(RuleCheck("net_inflow_positive", "主力净流入为正", "missing", False, None, "> 0", "主力净额缺失"))
    elif point.main_net_amount > 0:
        checks.append(RuleCheck("net_inflow_positive", "主力净流入为正", "pass", True, round(point.main_net_amount / 1e8, 2), "> 0", f"主力净额{_fmt_yi(point.main_net_amount)} > 0"))
    else:
        checks.append(RuleCheck("net_inflow_positive", "主力净流入为正", "fail", False, round(point.main_net_amount / 1e8, 2), "> 0", f"主力净额{_fmt_yi(point.main_net_amount)} <= 0"))

    # 2. Capital strength top 20%
    thr_top = cfg.role_mainline_capital_top_pct
    if rank is None:
        checks.append(RuleCheck("capital_strength_top", "资金强度排名", "missing", False, None, f"<= {thr_top * 100:.0f}%", "资金排名缺失"))
    elif rank.inflow_top_pct <= thr_top + 1e-12:
        checks.append(RuleCheck("capital_strength_top", "资金强度排名", "pass", True, round(rank.inflow_top_pct, 4), thr_top, f"资金强度第{rank.inflow_rank}/{rank.valid_sector_count}(前{rank.inflow_top_pct * 100:.1f}% <= {thr_top * 100:.0f}%)"))
    else:
        checks.append(RuleCheck("capital_strength_top", "资金强度排名", "fail", False, round(rank.inflow_top_pct, 4), thr_top, f"资金强度第{rank.inflow_rank}/{rank.valid_sector_count}(前{rank.inflow_top_pct * 100:.1f}% > {thr_top * 100:.0f}%)"))

    # 3. Gain >= 0.5%
    thr_gain = cfg.role_mainline_min_gain_pct
    if point.equal_weight_pct is None:
        checks.append(RuleCheck("gain_min", "板块涨幅", "missing", False, None, f">= {thr_gain:.2f}%", "板块涨幅缺失"))
    elif point.equal_weight_pct >= thr_gain - 1e-12:
        checks.append(RuleCheck("gain_min", "板块涨幅", "pass", True, round(point.equal_weight_pct, 2), thr_gain, f"板块均涨{_fmt_pct(point.equal_weight_pct)} >= {thr_gain:+.2f}%"))
    else:
        checks.append(RuleCheck("gain_min", "板块涨幅", "fail", False, round(point.equal_weight_pct, 2), thr_gain, f"板块均涨{_fmt_pct(point.equal_weight_pct)} < {thr_gain:+.2f}%"))

    # 4. Up ratio >= 55%
    thr_up = cfg.role_mainline_min_up_ratio
    if point.up_ratio is None:
        checks.append(RuleCheck("up_ratio_min", "上涨比例", "missing", False, None, f">= {thr_up * 100:.0f}%", "上涨比例缺失"))
    elif point.up_ratio >= thr_up - 1e-12:
        checks.append(RuleCheck("up_ratio_min", "上涨比例", "pass", True, round(point.up_ratio, 4), thr_up, f"上涨比例{_fmt_ratio_pct(point.up_ratio)} >= {thr_up * 100:.0f}%"))
    else:
        checks.append(RuleCheck("up_ratio_min", "上涨比例", "fail", False, round(point.up_ratio, 4), thr_up, f"上涨比例{_fmt_ratio_pct(point.up_ratio)} < {thr_up * 100:.0f}%"))

    # 5. Leader >= 5% or limit-up
    thr_leader = cfg.role_mainline_leader_min_gain_pct
    zt_cnt = point.limit_up_count or 0
    leader_pct = point.gain_leader.pct_change if point.gain_leader else None
    if zt_cnt >= 1:
        leader_desc = f"{point.gain_leader.stock_name}({_fmt_pct(leader_pct)})" if point.gain_leader else ""
        checks.append(RuleCheck("leader_strong", "龙头或涨停", "pass", True, {"limit_up_count": zt_cnt, "leader_pct": leader_pct}, f"涨停>=1 或 龙头>={thr_leader:.1f}%", f"涨停{zt_cnt}家 {leader_desc}".strip()))
    elif leader_pct is None:
        checks.append(RuleCheck("leader_strong", "龙头或涨停", "missing", False, None, f"涨停>=1 或 龙头>={thr_leader:.1f}%", "龙头行情缺失"))
    elif leader_pct >= thr_leader - 1e-12:
        checks.append(RuleCheck("leader_strong", "龙头或涨停", "pass", True, round(leader_pct, 2), thr_leader, f"涨幅龙头{point.gain_leader.stock_name}({_fmt_pct(leader_pct)}) >= +{thr_leader:.1f}%"))
    else:
        checks.append(RuleCheck("leader_strong", "龙头或涨停", "fail", False, round(leader_pct, 2), thr_leader, f"无涨停且龙头{_fmt_pct(leader_pct)} < +{thr_leader:.1f}%"))

    return _finalize_rule(ROLE_MAINLINE, ROLE_LABELS[ROLE_MAINLINE], checks)


def _eval_rotation_relay(
    point: SectorCapitalPoint,
    rank: CapitalStrengthRank | None,
    *,
    mode: str,
    close_inflow_days: int | None,
    has_prior_capital: bool,
    intraday_pos_delta_streak: int | None,
    has_intraday_valid_delta: bool,
    cfg: Config,
) -> RuleEvaluation:
    checks: list[RuleCheck] = []

    # 1. Net inflow positive
    if point.main_net_amount is None:
        checks.append(RuleCheck("net_inflow_positive", "主力净流入为正", "missing", False, None, "> 0", "主力净额缺失"))
    elif point.main_net_amount > 0:
        checks.append(RuleCheck("net_inflow_positive", "主力净流入为正", "pass", True, round(point.main_net_amount / 1e8, 2), "> 0", f"主力净额{_fmt_yi(point.main_net_amount)} > 0"))
    else:
        checks.append(RuleCheck("net_inflow_positive", "主力净流入为正", "fail", False, round(point.main_net_amount / 1e8, 2), "> 0", f"主力净额{_fmt_yi(point.main_net_amount)} <= 0"))

    # 2. Capital strength top 30%
    thr_top = cfg.role_relay_capital_top_pct
    if rank is None:
        checks.append(RuleCheck("capital_strength_top", "资金强度排名", "missing", False, None, f"<= {thr_top * 100:.0f}%", "资金排名缺失"))
    elif rank.inflow_top_pct <= thr_top + 1e-12:
        checks.append(RuleCheck("capital_strength_top", "资金强度排名", "pass", True, round(rank.inflow_top_pct, 4), thr_top, f"资金强度第{rank.inflow_rank}/{rank.valid_sector_count}(前{rank.inflow_top_pct * 100:.1f}% <= {thr_top * 100:.0f}%)"))
    else:
        checks.append(RuleCheck("capital_strength_top", "资金强度排名", "fail", False, round(rank.inflow_top_pct, 4), thr_top, f"资金强度第{rank.inflow_rank}/{rank.valid_sector_count}(前{rank.inflow_top_pct * 100:.1f}% > {thr_top * 100:.0f}%)"))

    # 3. Sustained inflow (multi-day or intraday continuous positive delta)
    req_days = max(2, int(cfg.role_relay_min_inflow_days))
    if point.main_net_amount is None:
        checks.append(RuleCheck("sustained_inflow", "持续流入", "missing", False, None, f"连续>={req_days}日或盘中增量>0", "主力净额缺失"))
    elif point.main_net_amount <= 0:
        checks.append(RuleCheck("sustained_inflow", "持续流入", "fail", False, 0, f"连续>={req_days}日或盘中增量>0", "当日未净流入"))
    elif close_inflow_days is not None and close_inflow_days >= req_days:
        checks.append(RuleCheck("sustained_inflow", "持续流入", "pass", True, {"consecutive_days": close_inflow_days}, req_days, f"连续{close_inflow_days}个交易日净流入"))
    elif mode == "intraday" and has_intraday_valid_delta and (intraday_pos_delta_streak or 0) >= 1:
        checks.append(RuleCheck("sustained_inflow", "持续流入", "pass", True, {"intraday_delta_streak": intraday_pos_delta_streak, "delta_main_net_yi": round((point.delta_main_net_amount or 0.0) / 1e8, 3)}, "盘中Δ净额 > 0", f"盘中持续流入(Δ{_fmt_yi(point.delta_main_net_amount)})"))
    elif has_prior_capital or (mode == "intraday" and has_intraday_valid_delta):
        checks.append(RuleCheck("sustained_inflow", "持续流入", "fail", False, {"consecutive_days": close_inflow_days, "intraday_delta_streak": intraday_pos_delta_streak}, f"连续>={req_days}日或盘中增量>0", "未形成跨日或盘中持续流入"))
    else:
        checks.append(RuleCheck("sustained_inflow", "持续流入", "insufficient_history", False, None, f"连续>={req_days}日或盘中增量>0", "缺少前日收盘或连续盘中快照，持续流入历史不足"))

    # 4. Relative strength stronger than market
    thr_rs = cfg.role_relay_min_rs_pct
    if point.relative_strength_pct is None:
        checks.append(RuleCheck("relative_strength_positive", "相对市场走强", "missing", False, None, f"> {thr_rs:.2f}%", "相对强度缺失"))
    elif (point.relative_strength_pct > thr_rs) if thr_rs == 0.0 else (point.relative_strength_pct >= thr_rs - 1e-12):
        checks.append(RuleCheck("relative_strength_positive", "相对市场走强", "pass", True, round(point.relative_strength_pct, 2), thr_rs, f"相对全A强度{_fmt_pct(point.relative_strength_pct)} > {thr_rs:+.2f}%"))
    else:
        checks.append(RuleCheck("relative_strength_positive", "相对市场走强", "fail", False, round(point.relative_strength_pct, 2), thr_rs, f"相对全A强度{_fmt_pct(point.relative_strength_pct)}未走强"))

    # 5. Has leading stock
    thr_lead = cfg.role_relay_leader_min_gain_pct
    zt_cnt = point.limit_up_count or 0
    leader_pct = point.gain_leader.pct_change if point.gain_leader else None
    if zt_cnt >= 1:
        checks.append(RuleCheck("has_leader", "存在领涨股", "pass", True, {"limit_up_count": zt_cnt, "leader_pct": leader_pct}, f"涨停>=1 或 领涨>={thr_lead:.1f}%", f"涨停{zt_cnt}家"))
    elif leader_pct is None:
        checks.append(RuleCheck("has_leader", "存在领涨股", "missing", False, None, f"涨停>=1 或 领涨>={thr_lead:.1f}%", "领涨股数据缺失"))
    elif leader_pct >= thr_lead - 1e-12:
        checks.append(RuleCheck("has_leader", "存在领涨股", "pass", True, round(leader_pct, 2), thr_lead, f"领涨股{point.gain_leader.stock_name}({_fmt_pct(leader_pct)}) >= +{thr_lead:.1f}%"))
    else:
        checks.append(RuleCheck("has_leader", "存在领涨股", "fail", False, round(leader_pct, 2), thr_lead, f"无涨停且最高涨幅{_fmt_pct(leader_pct)} < +{thr_lead:.1f}%"))

    return _finalize_rule(ROLE_ROTATION_RELAY, ROLE_LABELS[ROLE_ROTATION_RELAY], checks)


def _eval_ebbing(
    point: SectorCapitalPoint,
    prior_points: Sequence[SectorCapitalPoint],
    recent_strong_notes: Sequence[str],
    cfg: Config,
) -> RuleEvaluation:
    checks: list[RuleCheck] = []
    prev_1 = prior_points[-1] if prior_points else None
    prev_2 = prior_points[-2] if len(prior_points) >= 2 else None

    # 1. Capital outflow or sustained weakening
    if point.main_net_amount is None:
        checks.append(RuleCheck("capital_outflow_or_weakening", "资金流出或减弱", "missing", False, None, "< 0 或持续减弱", "主力净额缺失"))
    elif point.main_net_amount < 0:
        checks.append(RuleCheck("capital_outflow_or_weakening", "资金流出或减弱", "pass", True, round(point.main_net_amount / 1e8, 2), "< 0", f"主力净流出{_fmt_yi(point.main_net_amount)}"))
    elif prev_1 is None or prev_1.main_net_amount is None:
        if point.delta_status == "ok" and point.delta_main_net_amount is not None and point.delta_main_net_amount < 0:
            checks.append(RuleCheck("capital_outflow_or_weakening", "资金流出或减弱", "pass", True, round(point.delta_main_net_amount / 1e8, 3), "Δ净额 < 0", f"盘中资金减弱(Δ{_fmt_yi(point.delta_main_net_amount)})"))
        else:
            checks.append(RuleCheck("capital_outflow_or_weakening", "资金流出或减弱", "insufficient_history", False, round(point.main_net_amount / 1e8, 2), "< 0 或较前日减弱", "缺少前日资金历史，无法判断资金减弱"))
    else:
        shrunk_sharply = (
            prev_1.main_net_amount > 0
            and point.main_net_amount <= prev_1.main_net_amount * (1.0 - cfg.role_ebbing_weaken_ratio)
        )
        two_step_decay = (
            prev_2 is not None
            and prev_2.main_net_amount is not None
            and prev_2.main_net_amount > prev_1.main_net_amount > point.main_net_amount
        )
        intraday_decay = (
            point.main_net_amount < prev_1.main_net_amount
            and point.delta_status == "ok"
            and point.delta_main_net_amount is not None
            and point.delta_main_net_amount < 0
        )
        if shrunk_sharply or two_step_decay or intraday_decay:
            checks.append(RuleCheck("capital_outflow_or_weakening", "资金流出或减弱", "pass", True, {"today_yi": round(point.main_net_amount / 1e8, 2), "prev_yi": round(prev_1.main_net_amount / 1e8, 2)}, "净额明显衰减", f"主力净额由{_fmt_yi(prev_1.main_net_amount)}减弱至{_fmt_yi(point.main_net_amount)}"))
        else:
            checks.append(RuleCheck("capital_outflow_or_weakening", "资金流出或减弱", "fail", False, {"today_yi": round(point.main_net_amount / 1e8, 2), "prev_yi": round(prev_1.main_net_amount / 1e8, 2)}, "< 0 或明显减弱", f"主力净额{_fmt_yi(point.main_net_amount)}未流出或明显减弱"))

    # 2. Gain and up_ratio pullback
    if point.equal_weight_pct is None or point.up_ratio is None:
        checks.append(RuleCheck("gain_and_breadth_pullback", "涨幅及上涨比例回落", "missing", False, None, "较近期高点/前日回落", "涨幅或上涨比例缺失"))
    elif not prior_points:
        checks.append(RuleCheck("gain_and_breadth_pullback", "涨幅及上涨比例回落", "insufficient_history", False, None, "较近期高点/前日回落", "缺少前日历史，无法确认回落"))
    else:
        prior_gains = [p.equal_weight_pct for p in prior_points if p.equal_weight_pct is not None]
        prior_ups = [p.up_ratio for p in prior_points if p.up_ratio is not None]
        if not prior_gains or not prior_ups:
            checks.append(RuleCheck("gain_and_breadth_pullback", "涨幅及上涨比例回落", "insufficient_history", False, None, "较近期高点/前日回落", "历史涨幅或上涨比例缺失"))
        else:
            ref_gain = max(prior_gains)
            ref_up = max(prior_ups)
            pulled_back = point.equal_weight_pct < ref_gain and point.up_ratio < ref_up
            softened = (
                point.equal_weight_pct <= cfg.role_ebbing_max_gain_pct + 1e-12
                and point.up_ratio <= cfg.role_ebbing_max_up_ratio + 1e-12
            )
            if pulled_back and softened:
                checks.append(RuleCheck("gain_and_breadth_pullback", "涨幅及上涨比例回落", "pass", True, {"gain_pct": round(point.equal_weight_pct, 2), "up_ratio": round(point.up_ratio, 4), "ref_gain_pct": round(ref_gain, 2), "ref_up_ratio": round(ref_up, 4)}, f"涨<={cfg.role_ebbing_max_gain_pct:.2f}%且上涨比<={cfg.role_ebbing_max_up_ratio * 100:.0f}%并较前高回落", f"涨幅由{_fmt_pct(ref_gain)}回落至{_fmt_pct(point.equal_weight_pct)}，上涨比由{_fmt_ratio_pct(ref_up)}回落至{_fmt_ratio_pct(point.up_ratio)}"))
            else:
                checks.append(RuleCheck("gain_and_breadth_pullback", "涨幅及上涨比例回落", "fail", False, {"gain_pct": round(point.equal_weight_pct, 2), "up_ratio": round(point.up_ratio, 4)}, f"涨<={cfg.role_ebbing_max_gain_pct:.2f}%且上涨比<={cfg.role_ebbing_max_up_ratio * 100:.0f}%", f"涨幅{_fmt_pct(point.equal_weight_pct)}、上涨比{_fmt_ratio_pct(point.up_ratio)}未达回落条件"))

    # 3. Recent 5d was strong
    if not prior_points:
        checks.append(RuleCheck("recent_5d_was_strong", "近五日曾强势", "insufficient_history", False, 0, "近5日>=1日强势", "近5日历史不足(0日)"))
    elif recent_strong_notes:
        checks.append(RuleCheck("recent_5d_was_strong", "近五日曾强势", "pass", True, len(recent_strong_notes), "近5日>=1日强势", f"近{len(prior_points)}日曾强势({recent_strong_notes[-1]})"))
    else:
        checks.append(RuleCheck("recent_5d_was_strong", "近五日曾强势", "fail", False, 0, "近5日>=1日强势", f"近{len(prior_points)}日未出现强势表现"))

    return _finalize_rule(ROLE_EBBING, ROLE_LABELS[ROLE_EBBING], checks)


def _eval_prior_leaders_pullback(
    point: SectorCapitalPoint,
    prior_points: Sequence[SectorCapitalPoint],
    stock_quote_lookup: Mapping[str, Mapping[str, Any]] | None,
    cfg: Config,
) -> RuleCheck:
    thr_drop = cfg.role_crash_leader_drop_pct
    if not prior_points:
        return RuleCheck(
            "prior_leaders_pullback",
            "前期强势股明显回落",
            "insufficient_history",
            False,
            None,
            f"<= -{thr_drop:.1f}% 或跌停",
            "近5日历史不足(0日)，无法核验前期强势股回落",
        )

    prior_leaders: dict[str, tuple[str, str]] = {}
    for prev in reversed(prior_points):
        for role_tag, ref in (
            ("涨幅龙头", prev.gain_leader),
            ("资金龙头", prev.capital_leader),
            ("成交中军", prev.turnover_core),
        ):
            if ref is not None and ref.stock_code and ref.stock_code not in prior_leaders:
                prior_leaders[ref.stock_code] = (ref.stock_name, role_tag)

    if not prior_leaders:
        return RuleCheck(
            "prior_leaders_pullback",
            "前期强势股明显回落",
            "missing",
            False,
            None,
            f"<= -{thr_drop:.1f}% 或跌停",
            "近5日历史缺失前期龙头记录",
        )

    today_leaders_by_code: dict[str, LeaderSummary] = {}
    for ref in (point.gain_leader, point.capital_leader, point.turnover_core):
        if ref is not None and ref.stock_code:
            today_leaders_by_code[ref.stock_code] = ref

    observed: list[tuple[str, str, float, bool]] = []
    for code, (name, _) in prior_leaders.items():
        if stock_quote_lookup is not None and code in stock_quote_lookup:
            q = stock_quote_lookup[code]
            pct = _finite(q.get("pct_change_pct"))
            if pct is not None and not q.get("is_suspended"):
                observed.append((code, str(q.get("stock_name") or name), pct, bool(q.get("is_limit_down", False))))
                continue
        if code in today_leaders_by_code and today_leaders_by_code[code].pct_change is not None:
            ref = today_leaders_by_code[code]
            observed.append((code, ref.stock_name, float(ref.pct_change), False))

    if observed:
        observed.sort(key=lambda x: (0 if x[3] else 1, x[2], x[0]))
        worst_code, worst_name, worst_pct, worst_dt = observed[0]
        pulled = [item for item in observed if item[3] or item[2] <= -thr_drop + 1e-12]
        if pulled:
            return RuleCheck(
                "prior_leaders_pullback",
                "前期强势股明显回落",
                "pass",
                True,
                {"worst_code": worst_code, "worst_name": worst_name, "worst_pct": round(worst_pct, 2), "pulled_count": len(pulled), "observed_count": len(observed)},
                f"<= -{thr_drop:.1f}% 或跌停",
                f"前期强势股{worst_name}({worst_code}) {_fmt_pct(worst_pct)}{'(跌停)' if worst_dt else ''}，{len(pulled)}/{len(observed)}只明显回落",
            )
        return RuleCheck(
            "prior_leaders_pullback",
            "前期强势股明显回落",
            "fail",
            False,
            {"worst_code": worst_code, "worst_name": worst_name, "worst_pct": round(worst_pct, 2), "observed_count": len(observed)},
            f"<= -{thr_drop:.1f}% 或跌停",
            f"前期强势股未明显回落(最弱{worst_name} {_fmt_pct(worst_pct)} > -{thr_drop:.1f}%)",
        )

    # No stock-level quotes provided: use sector core/leader proxy ONLY if stock_quote_lookup is None
    if stock_quote_lookup is None:
        proxy_candidates = [
            ref for ref in (point.turnover_core, point.capital_leader)
            if ref is not None and ref.pct_change is not None
        ]
        if proxy_candidates:
            worst = min(proxy_candidates, key=lambda r: float(r.pct_change or 0.0))
            if float(worst.pct_change or 0.0) <= -thr_drop + 1e-12:
                return RuleCheck(
                    "prior_leaders_pullback",
                    "前期强势股明显回落",
                    "pass",
                    True,
                    {"proxy_code": worst.stock_code, "proxy_pct": round(float(worst.pct_change), 2), "mode": "sector_core_proxy"},
                    f"<= -{thr_drop:.1f}%",
                    f"中军/资金龙头{worst.stock_name}({_fmt_pct(worst.pct_change)})明显回落(未提供全量个股行情，使用代理)",
                )
            return RuleCheck(
                "prior_leaders_pullback",
                "前期强势股明显回落",
                "fail",
                False,
                {"proxy_code": worst.stock_code, "proxy_pct": round(float(worst.pct_change), 2), "mode": "sector_core_proxy"},
                f"<= -{thr_drop:.1f}%",
                f"中军/资金龙头{worst.stock_name}({_fmt_pct(worst.pct_change)})未跌破-{thr_drop:.1f}%",
            )

    return RuleCheck(
        "prior_leaders_pullback",
        "前期强势股明显回落",
        "missing",
        False,
        None,
        f"<= -{thr_drop:.1f}% 或跌停",
        "前期强势股当日行情缺失，无法核验回落",
    )


def _eval_ebbing_crash(
    point: SectorCapitalPoint,
    rank: CapitalStrengthRank | None,
    prior_points: Sequence[SectorCapitalPoint],
    stock_quote_lookup: Mapping[str, Mapping[str, Any]] | None,
    cfg: Config,
) -> RuleEvaluation:
    checks: list[RuleCheck] = []

    # 1. Net outflow negative
    if point.main_net_amount is None:
        checks.append(RuleCheck("net_outflow_negative", "主力净流出", "missing", False, None, "< 0", "主力净额缺失"))
    elif point.main_net_amount < 0:
        checks.append(RuleCheck("net_outflow_negative", "主力净流出", "pass", True, round(point.main_net_amount / 1e8, 2), "< 0", f"主力净流出{_fmt_yi(point.main_net_amount)}"))
    else:
        checks.append(RuleCheck("net_outflow_negative", "主力净流出", "fail", False, round(point.main_net_amount / 1e8, 2), "< 0", f"主力净额{_fmt_yi(point.main_net_amount)} >= 0"))

    # 2. Outflow strength top 20%
    thr_top = cfg.role_crash_outflow_top_pct
    if rank is None:
        checks.append(RuleCheck("outflow_strength_top", "净流出强度排名", "missing", False, None, f"<= {thr_top * 100:.0f}%", "资金排名缺失"))
    elif rank.outflow_top_pct <= thr_top + 1e-12:
        checks.append(RuleCheck("outflow_strength_top", "净流出强度排名", "pass", True, round(rank.outflow_top_pct, 4), thr_top, f"净流出强度第{rank.outflow_rank}/{rank.valid_sector_count}(前{rank.outflow_top_pct * 100:.1f}% <= {thr_top * 100:.0f}%)"))
    else:
        checks.append(RuleCheck("outflow_strength_top", "净流出强度排名", "fail", False, round(rank.outflow_top_pct, 4), thr_top, f"净流出强度第{rank.outflow_rank}/{rank.valid_sector_count}(前{rank.outflow_top_pct * 100:.1f}% > {thr_top * 100:.0f}%)"))

    # 3. Drop >= 2%
    thr_drop = cfg.role_crash_min_drop_pct
    if point.equal_weight_pct is None:
        checks.append(RuleCheck("drop_min", "板块跌幅", "missing", False, None, f"<= -{thr_drop:.2f}%", "板块涨幅缺失"))
    elif point.equal_weight_pct <= -thr_drop + 1e-12:
        checks.append(RuleCheck("drop_min", "板块跌幅", "pass", True, round(point.equal_weight_pct, 2), -thr_drop, f"板块均跌{_fmt_pct(point.equal_weight_pct)} <= -{thr_drop:.2f}%"))
    else:
        checks.append(RuleCheck("drop_min", "板块跌幅", "fail", False, round(point.equal_weight_pct, 2), -thr_drop, f"板块涨幅{_fmt_pct(point.equal_weight_pct)} > -{thr_drop:.2f}%"))

    # 4. Up ratio <= 25%
    thr_up = cfg.role_crash_max_up_ratio
    if point.up_ratio is None:
        checks.append(RuleCheck("up_ratio_max", "上涨比例上限", "missing", False, None, f"<= {thr_up * 100:.0f}%", "上涨比例缺失"))
    elif point.up_ratio <= thr_up + 1e-12:
        checks.append(RuleCheck("up_ratio_max", "上涨比例上限", "pass", True, round(point.up_ratio, 4), thr_up, f"上涨比例{_fmt_ratio_pct(point.up_ratio)} <= {thr_up * 100:.0f}%"))
    else:
        checks.append(RuleCheck("up_ratio_max", "上涨比例上限", "fail", False, round(point.up_ratio, 4), thr_up, f"上涨比例{_fmt_ratio_pct(point.up_ratio)} > {thr_up * 100:.0f}%"))

    # 5. Prior strong stocks pulled back clearly
    checks.append(_eval_prior_leaders_pullback(point, prior_points, stock_quote_lookup, cfg))

    return _finalize_rule(ROLE_EBBING_CRASH, ROLE_LABELS[ROLE_EBBING_CRASH], checks)


def _eval_repair_trial(
    point: SectorCapitalPoint,
    prior_points: Sequence[SectorCapitalPoint],
    recent_ebbing_notes: Sequence[str],
    cfg: Config,
) -> RuleEvaluation:
    checks: list[RuleCheck] = []
    prev_1 = prior_points[-1] if prior_points else None

    # 1. Capital turned negative -> positive OR strong reflow
    if point.main_net_amount is None:
        checks.append(RuleCheck("capital_turn_positive_or_reflow", "资金转正或明显回流", "missing", False, None, "由负转正或明显回流", "主力净额缺失"))
    elif prev_1 is None or prev_1.main_net_amount is None:
        checks.append(RuleCheck("capital_turn_positive_or_reflow", "资金转正或明显回流", "insufficient_history", False, round(point.main_net_amount / 1e8, 2), "由负转正或明显回流", "缺少前日资金数据，无法判断资金转正或回流"))
    else:
        turned_pos = prev_1.main_net_amount < 0 and point.main_net_amount > 0
        ratio_rebound = (
            point.net_inflow_ratio is not None
            and prev_1.net_inflow_ratio is not None
            and (point.net_inflow_ratio - prev_1.net_inflow_ratio) >= cfg.role_repair_min_ratio_rebound - 1e-12
        )
        strong_pos_reflow = (
            point.main_net_amount > 0
            and point.main_net_amount > prev_1.main_net_amount
            and ratio_rebound
        )
        deep_outflow_shrink = (
            prev_1.main_net_amount < 0
            and point.main_net_amount >= prev_1.main_net_amount * (1.0 - cfg.role_repair_outflow_shrink_ratio)
            and ratio_rebound
        )
        if turned_pos:
            checks.append(RuleCheck("capital_turn_positive_or_reflow", "资金转正或明显回流", "pass", True, {"prev_yi": round(prev_1.main_net_amount / 1e8, 2), "today_yi": round(point.main_net_amount / 1e8, 2)}, "由负转正", f"主力净额由{_fmt_yi(prev_1.main_net_amount)}转正至{_fmt_yi(point.main_net_amount)}"))
        elif strong_pos_reflow or deep_outflow_shrink:
            checks.append(RuleCheck("capital_turn_positive_or_reflow", "资金转正或明显回流", "pass", True, {"prev_yi": round(prev_1.main_net_amount / 1e8, 2), "today_yi": round(point.main_net_amount / 1e8, 2), "ratio_rebound": round((point.net_inflow_ratio or 0.0) - (prev_1.net_inflow_ratio or 0.0), 4)}, f"净占比回升>={cfg.role_repair_min_ratio_rebound * 100:.1f}pp", f"资金明显回流({_fmt_yi(prev_1.main_net_amount)}->{_fmt_yi(point.main_net_amount)}，净占比{_fmt_signed_ratio_pct(prev_1.net_inflow_ratio)}->{_fmt_signed_ratio_pct(point.net_inflow_ratio)})"))
        else:
            checks.append(RuleCheck("capital_turn_positive_or_reflow", "资金转正或明显回流", "fail", False, {"prev_yi": round(prev_1.main_net_amount / 1e8, 2), "today_yi": round(point.main_net_amount / 1e8, 2)}, "由负转正或明显回流", f"主力净额({_fmt_yi(prev_1.main_net_amount)}->{_fmt_yi(point.main_net_amount)})未转正或明显回流"))

    # 2. Gain turned positive (> 0.0)
    thr_gain = cfg.role_repair_min_gain_pct
    if point.equal_weight_pct is None:
        checks.append(RuleCheck("gain_positive", "涨幅转正", "missing", False, None, f"> {thr_gain:.2f}%", "板块涨幅缺失"))
    elif (point.equal_weight_pct > thr_gain) if thr_gain == 0.0 else (point.equal_weight_pct >= thr_gain - 1e-12):
        checks.append(RuleCheck("gain_positive", "涨幅转正", "pass", True, round(point.equal_weight_pct, 2), thr_gain, f"板块涨幅转正({_fmt_pct(point.equal_weight_pct)})"))
    else:
        checks.append(RuleCheck("gain_positive", "涨幅转正", "fail", False, round(point.equal_weight_pct, 2), thr_gain, f"板块涨幅{_fmt_pct(point.equal_weight_pct)}未转正"))

    # 3. Up ratio >= 50%
    thr_up = cfg.role_repair_min_up_ratio
    if point.up_ratio is None:
        checks.append(RuleCheck("up_ratio_min", "上涨比例", "missing", False, None, f">= {thr_up * 100:.0f}%", "上涨比例缺失"))
    elif point.up_ratio >= thr_up - 1e-12:
        checks.append(RuleCheck("up_ratio_min", "上涨比例", "pass", True, round(point.up_ratio, 4), thr_up, f"上涨比例{_fmt_ratio_pct(point.up_ratio)} >= {thr_up * 100:.0f}%"))
    else:
        checks.append(RuleCheck("up_ratio_min", "上涨比例", "fail", False, round(point.up_ratio, 4), thr_up, f"上涨比例{_fmt_ratio_pct(point.up_ratio)} < {thr_up * 100:.0f}%"))

    # 4. Recent 5d was ebbing
    if not prior_points:
        checks.append(RuleCheck("recent_5d_was_ebbing", "近五日曾退潮", "insufficient_history", False, 0, "近5日>=1日退潮", "近5日历史不足(0日)"))
    elif recent_ebbing_notes:
        checks.append(RuleCheck("recent_5d_was_ebbing", "近五日曾退潮", "pass", True, len(recent_ebbing_notes), "近5日>=1日退潮", f"近{len(prior_points)}日曾退潮({recent_ebbing_notes[-1]})"))
    else:
        checks.append(RuleCheck("recent_5d_was_ebbing", "近五日曾退潮", "fail", False, 0, "近5日>=1日退潮", f"近{len(prior_points)}日无退潮记录"))

    return _finalize_rule(ROLE_REPAIR_TRIAL, ROLE_LABELS[ROLE_REPAIR_TRIAL], checks)


def _eval_fermenting(point: SectorCapitalPoint, cfg: Config) -> RuleEvaluation:
    checks: list[RuleCheck] = []

    thr_gain = cfg.signal_ferment_min_gain_pct
    if point.equal_weight_pct is None:
        checks.append(RuleCheck("gain_min", "板块涨幅", "missing", False, None, f">= {thr_gain:.2f}%", "板块涨幅缺失"))
    elif point.equal_weight_pct >= thr_gain - 1e-12:
        checks.append(RuleCheck("gain_min", "板块涨幅", "pass", True, round(point.equal_weight_pct, 2), thr_gain, f"板块均涨{_fmt_pct(point.equal_weight_pct)} >= +{thr_gain:.2f}%"))
    else:
        checks.append(RuleCheck("gain_min", "板块涨幅", "fail", False, round(point.equal_weight_pct, 2), thr_gain, f"板块均涨{_fmt_pct(point.equal_weight_pct)} < +{thr_gain:.2f}%"))

    thr_up = cfg.signal_ferment_min_up_ratio
    if point.up_ratio is None:
        checks.append(RuleCheck("up_ratio_min", "上涨比例", "missing", False, None, f">= {thr_up * 100:.0f}%", "上涨比例缺失"))
    elif point.up_ratio >= thr_up - 1e-12:
        checks.append(RuleCheck("up_ratio_min", "上涨比例", "pass", True, round(point.up_ratio, 4), thr_up, f"上涨比例{_fmt_ratio_pct(point.up_ratio)} >= {thr_up * 100:.0f}%"))
    else:
        checks.append(RuleCheck("up_ratio_min", "上涨比例", "fail", False, round(point.up_ratio, 4), thr_up, f"上涨比例{_fmt_ratio_pct(point.up_ratio)} < {thr_up * 100:.0f}%"))

    if point.main_net_amount is None:
        checks.append(RuleCheck("net_inflow_positive", "主力净额为正", "missing", False, None, "> 0", "主力净额缺失"))
    elif point.main_net_amount > 0:
        checks.append(RuleCheck("net_inflow_positive", "主力净额为正", "pass", True, round(point.main_net_amount / 1e8, 2), "> 0", f"主力净额{_fmt_yi(point.main_net_amount)} > 0"))
    else:
        checks.append(RuleCheck("net_inflow_positive", "主力净额为正", "fail", False, round(point.main_net_amount / 1e8, 2), "> 0", f"主力净额{_fmt_yi(point.main_net_amount)} <= 0"))

    thr_lead = cfg.signal_ferment_leader_min_gain_pct
    zt_cnt = point.limit_up_count or 0
    leader_pct = point.gain_leader.pct_change if point.gain_leader else None
    if zt_cnt >= 1:
        checks.append(RuleCheck("leader_or_limit_up", "涨停或明显领涨股", "pass", True, {"limit_up_count": zt_cnt, "leader_pct": leader_pct}, f"涨停>=1 或 领涨>={thr_lead:.1f}%", f"涨停{zt_cnt}家"))
    elif leader_pct is None:
        checks.append(RuleCheck("leader_or_limit_up", "涨停或明显领涨股", "missing", False, None, f"涨停>=1 或 领涨>={thr_lead:.1f}%", "领涨股数据缺失"))
    elif leader_pct >= thr_lead - 1e-12:
        checks.append(RuleCheck("leader_or_limit_up", "涨停或明显领涨股", "pass", True, round(leader_pct, 2), thr_lead, f"明显领涨股{point.gain_leader.stock_name}({_fmt_pct(leader_pct)}) >= +{thr_lead:.1f}%"))
    else:
        checks.append(RuleCheck("leader_or_limit_up", "涨停或明显领涨股", "fail", False, round(leader_pct, 2), thr_lead, f"无涨停且龙头{_fmt_pct(leader_pct)} < +{thr_lead:.1f}%"))

    return _finalize_rule(SIGNAL_FERMENTING, SIGNAL_LABELS[SIGNAL_FERMENTING], checks)


def _eval_warming(point: SectorCapitalPoint, cfg: Config) -> RuleEvaluation:
    checks: list[RuleCheck] = []

    min_g = cfg.signal_warming_min_gain_pct
    max_g = cfg.signal_warming_max_gain_pct
    if point.equal_weight_pct is None:
        checks.append(RuleCheck("gain_range", "板块涨幅区间", "missing", False, None, f"[{min_g:.2f}%, {max_g:.2f}%)", "板块涨幅缺失"))
    elif min_g - 1e-12 <= point.equal_weight_pct < max_g - 1e-12:
        checks.append(RuleCheck("gain_range", "板块涨幅区间", "pass", True, round(point.equal_weight_pct, 2), [min_g, max_g], f"板块均涨{_fmt_pct(point.equal_weight_pct)} 处于[{min_g:.1f}%, {max_g:.1f}%)"))
    else:
        checks.append(RuleCheck("gain_range", "板块涨幅区间", "fail", False, round(point.equal_weight_pct, 2), [min_g, max_g], f"板块均涨{_fmt_pct(point.equal_weight_pct)} 不在[{min_g:.1f}%, {max_g:.1f}%)"))

    thr_up = cfg.signal_warming_min_up_ratio
    if point.up_ratio is None:
        checks.append(RuleCheck("up_ratio_min", "上涨比例", "missing", False, None, f">= {thr_up * 100:.0f}%", "上涨比例缺失"))
    elif point.up_ratio >= thr_up - 1e-12:
        checks.append(RuleCheck("up_ratio_min", "上涨比例", "pass", True, round(point.up_ratio, 4), thr_up, f"上涨比例{_fmt_ratio_pct(point.up_ratio)} >= {thr_up * 100:.0f}%"))
    else:
        checks.append(RuleCheck("up_ratio_min", "上涨比例", "fail", False, round(point.up_ratio, 4), thr_up, f"上涨比例{_fmt_ratio_pct(point.up_ratio)} < {thr_up * 100:.0f}%"))

    if point.main_net_amount is None:
        checks.append(RuleCheck("net_inflow_positive", "资金净流入", "missing", False, None, "> 0", "主力净额缺失"))
    elif point.main_net_amount > 0:
        checks.append(RuleCheck("net_inflow_positive", "资金净流入", "pass", True, round(point.main_net_amount / 1e8, 2), "> 0", f"主力净额{_fmt_yi(point.main_net_amount)} > 0"))
    else:
        checks.append(RuleCheck("net_inflow_positive", "资金净流入", "fail", False, round(point.main_net_amount / 1e8, 2), "> 0", f"主力净额{_fmt_yi(point.main_net_amount)} <= 0"))

    # Short-term capital delta (strictly requires consecutive valid snapshots)
    if point.delta_status in ("insufficient_history", "stale_unchanged"):
        reason = "无连续有效快照(历史不足)" if point.delta_status == "insufficient_history" else "快照行情未推进(历史不足)"
        checks.append(RuleCheck("short_term_capital_improving", "短时资金改善", "insufficient_history", False, None, "Δ主力净额 > 0", reason))
    elif point.delta_status == "missing_capital" or point.delta_main_net_amount is None:
        checks.append(RuleCheck("short_term_capital_improving", "短时资金改善", "missing", False, None, "Δ主力净额 > 0", "短时主力净额增量缺失"))
    elif point.delta_main_net_amount > 0:
        checks.append(RuleCheck("short_term_capital_improving", "短时资金改善", "pass", True, round(point.delta_main_net_amount / 1e8, 3), "> 0", f"短时主力净额{_fmt_yi(point.delta_main_net_amount)} > 0"))
    else:
        checks.append(RuleCheck("short_term_capital_improving", "短时资金改善", "fail", False, round(point.delta_main_net_amount / 1e8, 3), "> 0", f"短时主力净额{_fmt_yi(point.delta_main_net_amount)} <= 0"))

    # Short-term relative strength delta
    thr_drs = cfg.signal_warming_min_delta_rs_pct
    if point.delta_status in ("insufficient_history", "stale_unchanged"):
        reason = "无连续有效快照(历史不足)" if point.delta_status == "insufficient_history" else "快照行情未推进(历史不足)"
        checks.append(RuleCheck("short_term_rs_improving", "短时相对强度改善", "insufficient_history", False, None, f"Δ相对强度 > {thr_drs:.2f}%", reason))
    elif point.delta_relative_strength_pct is None:
        checks.append(RuleCheck("short_term_rs_improving", "短时相对强度改善", "missing", False, None, f"Δ相对强度 > {thr_drs:.2f}%", "短时相对强度增量缺失"))
    elif (point.delta_relative_strength_pct > thr_drs) if thr_drs == 0.0 else (point.delta_relative_strength_pct >= thr_drs - 1e-12):
        checks.append(RuleCheck("short_term_rs_improving", "短时相对强度改善", "pass", True, round(point.delta_relative_strength_pct, 3), thr_drs, f"短时相对强度{_fmt_pct(point.delta_relative_strength_pct)} > {thr_drs:+.2f}%"))
    else:
        checks.append(RuleCheck("short_term_rs_improving", "短时相对强度改善", "fail", False, round(point.delta_relative_strength_pct, 3), thr_drs, f"短时相对强度{_fmt_pct(point.delta_relative_strength_pct)}未改善"))

    return _finalize_rule(SIGNAL_WARMING, SIGNAL_LABELS[SIGNAL_WARMING], checks)


def _eval_capital_leading(
    point: SectorCapitalPoint,
    rank: CapitalStrengthRank | None,
    *,
    mode: str,
    close_inflow_days: int | None,
    has_prior_capital: bool,
    intraday_pos_delta_streak: int | None,
    has_intraday_valid_delta: bool,
    cfg: Config,
) -> RuleEvaluation:
    checks: list[RuleCheck] = []

    min_g = cfg.signal_capital_lead_min_gain_pct
    max_g = cfg.signal_capital_lead_max_gain_pct
    if point.equal_weight_pct is None:
        checks.append(RuleCheck("gain_range", "板块涨幅区间", "missing", False, None, f"[{min_g:.2f}%, {max_g:.2f}%)", "板块涨幅缺失"))
    elif min_g - 1e-12 <= point.equal_weight_pct < max_g - 1e-12:
        checks.append(RuleCheck("gain_range", "板块涨幅区间", "pass", True, round(point.equal_weight_pct, 2), [min_g, max_g], f"板块均涨{_fmt_pct(point.equal_weight_pct)} 处于[{min_g:.1f}%, {max_g:.1f}%)"))
    else:
        checks.append(RuleCheck("gain_range", "板块涨幅区间", "fail", False, round(point.equal_weight_pct, 2), [min_g, max_g], f"板块均涨{_fmt_pct(point.equal_weight_pct)} 不在[{min_g:.1f}%, {max_g:.1f}%)"))

    if point.main_net_amount is None:
        checks.append(RuleCheck("net_inflow_positive", "主力净额为正", "missing", False, None, "> 0", "主力净额缺失"))
    elif point.main_net_amount > 0:
        checks.append(RuleCheck("net_inflow_positive", "主力净额为正", "pass", True, round(point.main_net_amount / 1e8, 2), "> 0", f"主力净额{_fmt_yi(point.main_net_amount)} > 0"))
    else:
        checks.append(RuleCheck("net_inflow_positive", "主力净额为正", "fail", False, round(point.main_net_amount / 1e8, 2), "> 0", f"主力净额{_fmt_yi(point.main_net_amount)} <= 0"))

    thr_top = cfg.signal_capital_lead_top_pct
    if rank is None:
        checks.append(RuleCheck("capital_rank_top", "资金排名靠前", "missing", False, None, f"<= {thr_top * 100:.0f}%", "资金排名缺失"))
    elif rank.inflow_top_pct <= thr_top + 1e-12:
        checks.append(RuleCheck("capital_rank_top", "资金排名靠前", "pass", True, round(rank.inflow_top_pct, 4), thr_top, f"资金强度第{rank.inflow_rank}/{rank.valid_sector_count}(前{rank.inflow_top_pct * 100:.1f}% <= {thr_top * 100:.0f}%)"))
    else:
        checks.append(RuleCheck("capital_rank_top", "资金排名靠前", "fail", False, round(rank.inflow_top_pct, 4), thr_top, f"资金强度第{rank.inflow_rank}/{rank.valid_sector_count}(前{rank.inflow_top_pct * 100:.1f}% > {thr_top * 100:.0f}%)"))

    # Consecutive inflow: intraday requires valid consecutive snapshots; close requires multi-day inflow
    if point.main_net_amount is None:
        checks.append(RuleCheck("consecutive_inflow", "连续流入", "missing", False, None, "连续净流入", "主力净额缺失"))
    elif point.main_net_amount <= 0:
        checks.append(RuleCheck("consecutive_inflow", "连续流入", "fail", False, 0, "连续净流入", "当日未净流入"))
    elif mode == "intraday":
        req_deltas = max(1, int(cfg.signal_capital_lead_min_intraday_deltas))
        if not has_intraday_valid_delta:
            if point.delta_status == "missing_capital":
                checks.append(RuleCheck("consecutive_inflow", "连续流入", "missing", False, None, f"盘中连续{req_deltas}次有效净流入", "盘中资金增量缺失"))
            else:
                checks.append(RuleCheck("consecutive_inflow", "连续流入", "insufficient_history", False, None, f"盘中连续{req_deltas}次有效净流入", "短时连续流入依赖连续有效快照，当前历史不足"))
        elif (intraday_pos_delta_streak or 0) >= req_deltas:
            checks.append(RuleCheck("consecutive_inflow", "连续流入", "pass", True, {"intraday_delta_streak": intraday_pos_delta_streak, "delta_main_net_yi": round((point.delta_main_net_amount or 0.0) / 1e8, 3)}, req_deltas, f"盘中连续{intraday_pos_delta_streak}次有效净流入(Δ{_fmt_yi(point.delta_main_net_amount)})"))
        else:
            checks.append(RuleCheck("consecutive_inflow", "连续流入", "fail", False, {"intraday_delta_streak": intraday_pos_delta_streak}, req_deltas, f"盘中连续有效净流入次数({intraday_pos_delta_streak or 0}) < {req_deltas}"))
    else:
        req_days = max(2, int(cfg.signal_capital_lead_min_close_days))
        if not has_prior_capital:
            checks.append(RuleCheck("consecutive_inflow", "连续流入", "insufficient_history", False, close_inflow_days, req_days, "缺少前日收盘资金历史，连续流入历史不足"))
        elif (close_inflow_days or 0) >= req_days:
            checks.append(RuleCheck("consecutive_inflow", "连续流入", "pass", True, close_inflow_days, req_days, f"收盘连续{close_inflow_days}日净流入"))
        else:
            checks.append(RuleCheck("consecutive_inflow", "连续流入", "fail", False, close_inflow_days, req_days, f"收盘连续净流入{close_inflow_days or 0}日 < {req_days}日"))

    thr_conc = cfg.signal_capital_lead_max_top3_conc
    if point.top3_positive_concentration is None:
        checks.append(RuleCheck("not_over_concentrated", "不过度集中", "missing", False, None, f"<= {thr_conc * 100:.0f}%", "前3正资金集中度缺失"))
    elif point.top3_positive_concentration <= thr_conc + 1e-12:
        checks.append(RuleCheck("not_over_concentrated", "不过度集中", "pass", True, round(point.top3_positive_concentration, 4), thr_conc, f"前3正资金集中度{_fmt_ratio_pct(point.top3_positive_concentration)} <= {thr_conc * 100:.0f}%"))
    else:
        checks.append(RuleCheck("not_over_concentrated", "不过度集中", "fail", False, round(point.top3_positive_concentration, 4), thr_conc, f"前3正资金集中度{_fmt_ratio_pct(point.top3_positive_concentration)} > {thr_conc * 100:.0f}%(过度集中)"))

    return _finalize_rule(SIGNAL_CAPITAL_LEADING, SIGNAL_LABELS[SIGNAL_CAPITAL_LEADING], checks)


def _compute_evolution_tags(
    *,
    role: str,
    point: SectorCapitalPoint,
    fermenting: bool,
    warming: bool,
    prior_points: Sequence[SectorCapitalPoint],
    prior_strong_flags: Sequence[bool],
    prior_ebbing_flags: Sequence[bool],
    cfg: Config,
) -> tuple[tuple[EvolutionTag, ...], str, str]:
    """Compute 5-day evolution tags (`新启动`/`延续`/`再度走强`/`弱转强`) and explicit history notes."""
    window = max(1, int(cfg.role_history_window_days))
    hist_days = len(prior_points)
    if hist_days == 0:
        return (), "insufficient", f"近{window}日历史不足(0/{window}日)，未判定演化标签"
    history_status = "sufficient" if hist_days >= window else "partial"

    is_strong_today = (
        role in STRONG_ROLES
        or fermenting
        or (
            point.main_net_amount is not None
            and point.main_net_amount > 0
            and point.equal_weight_pct is not None
            and point.equal_weight_pct >= cfg.role_mainline_min_gain_pct
            and point.up_ratio is not None
            and point.up_ratio >= cfg.role_mainline_min_up_ratio
        )
    )
    is_rebound_today = (
        role in (ROLE_MAINLINE, ROLE_REPAIR_TRIAL, ROLE_ROTATION_RELAY)
        or (
            point.main_net_amount is not None
            and point.main_net_amount > 0
            and point.equal_weight_pct is not None
            and point.equal_weight_pct > 0.0
            and point.up_ratio is not None
            and point.up_ratio >= cfg.role_repair_min_up_ratio
        )
    )

    tags: list[EvolutionTag] = []
    prev_1 = prior_points[-1]
    prev_1_strong = prior_strong_flags[-1]
    prev_1_weak = prior_ebbing_flags[-1] or (
        prev_1.main_net_amount is not None
        and prev_1.main_net_amount < 0
        and prev_1.equal_weight_pct is not None
        and prev_1.equal_weight_pct <= -0.5
    )

    # 1. 弱转强: T-1 weak/ebbing -> today strong/repair
    if prev_1_weak and is_rebound_today:
        tags.append(
            EvolutionTag(
                code=TAG_WEAK_TO_STRONG,
                label=EVOLUTION_TAG_LABELS[TAG_WEAK_TO_STRONG],
                evidence=f"前日({prev_1.trade_date.isoformat()})走弱/退潮，今日转为{ROLE_LABELS[role]}(涨{_fmt_pct(point.equal_weight_pct)}/净额{_fmt_yi(point.main_net_amount)})",
            )
        )

    # 2. 延续: T-1 strong -> today strong
    if prev_1_strong and is_strong_today:
        streak = 1
        for flag in reversed(prior_strong_flags):
            if flag:
                streak += 1
            else:
                break
        tags.append(
            EvolutionTag(
                code=TAG_CONTINUATION,
                label=EVOLUTION_TAG_LABELS[TAG_CONTINUATION],
                evidence=f"连续{streak}个交易日保持强势",
            )
        )

    # 3. 再度走强: strong earlier in [T-5..T-2], cooled down on T-1, strong again today
    if is_strong_today and hist_days >= 2 and not prev_1_strong and any(prior_strong_flags[:-1]):
        last_strong_idx = max(i for i, fl in enumerate(prior_strong_flags[:-1]) if fl)
        last_strong_day = prior_points[last_strong_idx].trade_date.isoformat()
        tags.append(
            EvolutionTag(
                code=TAG_RE_STRENGTHEN,
                label=EVOLUTION_TAG_LABELS[TAG_RE_STRENGTHEN],
                evidence=f"{last_strong_day}曾强势，经休整后今日再度走强",
            )
        )

    # 4. 新启动: strong/warming today and NOT strong in any of full 5 prior trading days
    if (is_strong_today or warming) and not any(prior_strong_flags):
        if hist_days >= window:
            tags.append(
                EvolutionTag(
                    code=TAG_NEW_LAUNCH,
                    label=EVOLUTION_TAG_LABELS[TAG_NEW_LAUNCH],
                    evidence=f"近{window}日首次走强/升温",
                )
            )

    if history_status == "sufficient":
        history_note = f"近{window}日历史完整({hist_days}/{window}日)"
    else:
        history_note = f"近{window}日历史不足({hist_days}/{window}日)，新启动等全窗口标签暂未确认"

    return tuple(tags), history_status, history_note


def judge_sector_capital_batch(
    batch: SectorCapitalBatch | None = None,
    *,
    current_by_type: Mapping[str, Sequence[SectorCapitalPoint | SectorCapitalSnapshot | Mapping[str, Any]]] | None = None,
    history_by_type: Mapping[str, Sequence[SectorCapitalPoint | SectorCapitalSnapshot | Mapping[str, Any]]] | None = None,
    intraday_series_by_type: Mapping[str, Sequence[SectorCapitalPoint | SectorCapitalSnapshot | Mapping[str, Any]]] | None = None,
    prior_roles_by_type: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    stock_quotes: Mapping[str, StockQuoteNormalized | Mapping[str, Any]] | Sequence[Mapping[str, Any]] | None = None,
    trade_date: date | None = None,
    mode: str | None = None,
    captured_at: datetime | None = None,
    source: str = "tdx",
    config: Config | None = None,
) -> SectorCapitalJudgmentBatch:
    """Evaluate M4-2 capital roles, 5-day evolution tags, and real-time signals for HY & GN.

    Industry (`industry`) and concept (`concept`) are ranked and judged strictly separately.
    """
    cfg = config or Config()
    eff_source = batch.source if batch is not None else source
    eff_mode = mode or (batch.mode if batch is not None else "close")
    eff_trade_date = trade_date or (batch.trade_date if batch is not None else None)
    eff_captured_at = _shanghai(captured_at or (batch.captured_at if batch is not None else None))

    raw_current: dict[str, Sequence[Any]] = {}
    if batch is not None:
        for stype in SECTOR_TYPES:
            raw_current[stype] = batch.by_type.get(stype) or ()
    elif current_by_type is not None:
        for stype in SECTOR_TYPES:
            raw_current[stype] = current_by_type.get(stype) or ()
    else:
        raise ValueError("Either batch or current_by_type must be provided")

    if eff_trade_date is None:
        for stype in SECTOR_TYPES:
            for item in raw_current[stype]:
                td = item.trade_date if isinstance(item, (SectorCapitalSnapshot, SectorCapitalPoint)) else _parse_date(item.get("trade_date"))
                if td is not None:
                    eff_trade_date = td
                    break
            if eff_trade_date is not None:
                break
    if eff_trade_date is None:
        eff_trade_date = eff_captured_at.date()

    stock_quote_lookup = _normalize_stock_quote_lookup(stock_quotes, trade_date=eff_trade_date)
    window_days = max(1, int(cfg.role_history_window_days))

    judged_by_type: dict[str, tuple[SectorCapitalJudgment, ...]] = {}

    for stype in SECTOR_TYPES:
        cur_points = [
            point_from_snapshot_or_row(
                item,
                default_source=eff_source,
                default_sector_type=stype,
                default_trade_date=eff_trade_date,
            )
            for item in raw_current.get(stype) or ()
        ]
        cur_rankings = compute_capital_strength_rankings(cur_points)

        # Build prior confirmed close history strictly before eff_trade_date, capped at window_days dates
        hist_raw = (history_by_type or {}).get(stype) or ()
        hist_points = [
            point_from_snapshot_or_row(
                item,
                default_source=eff_source,
                default_sector_type=stype,
            )
            for item in hist_raw
        ]
        hist_points = [p for p in hist_points if p.trade_date < eff_trade_date]
        distinct_hist_dates = sorted({p.trade_date for p in hist_points})[-window_days:]
        allowed_hist_dates = set(distinct_hist_dates)
        hist_points = [p for p in hist_points if p.trade_date in allowed_hist_dates]

        hist_by_date: dict[date, list[SectorCapitalPoint]] = {}
        hist_by_sector: dict[str, list[SectorCapitalPoint]] = {}
        for hp in hist_points:
            hist_by_date.setdefault(hp.trade_date, []).append(hp)
            hist_by_sector.setdefault(hp.sector_id, []).append(hp)
        for sid in hist_by_sector:
            hist_by_sector[sid].sort(key=lambda p: p.trade_date)

        hist_ranks_by_date: dict[date, dict[str, CapitalStrengthRank]] = {
            d: compute_capital_strength_rankings(pts) for d, pts in hist_by_date.items()
        }

        # Index optional prior persisted daily roles
        prior_role_lookup: dict[tuple[str, date], str] = {}
        for rrow in (prior_roles_by_type or {}).get(stype) or ():
            r_sid = str(rrow.get("sector_id") or "")
            r_date = _parse_date(rrow.get("trade_date"))
            r_code = str(rrow.get("role") or "")
            if r_sid and r_date is not None and r_date in allowed_hist_dates and r_code:
                prior_role_lookup[(r_sid, r_date)] = r_code

        # Index optional intraday snapshot series on eff_trade_date
        intraday_by_sector: dict[str, list[SectorCapitalPoint]] = {}
        for irow in (intraday_series_by_type or {}).get(stype) or ():
            ip = point_from_snapshot_or_row(
                irow,
                default_source=eff_source,
                default_sector_type=stype,
                default_trade_date=eff_trade_date,
            )
            if ip.trade_date == eff_trade_date:
                intraday_by_sector.setdefault(ip.sector_id, []).append(ip)
        for sid in intraday_by_sector:
            intraday_by_sector[sid].sort(
                key=lambda p: (
                    p.captured_at or datetime.min.replace(tzinfo=SHANGHAI),
                    p.snapshot_id or "",
                )
            )

        judgments: list[SectorCapitalJudgment] = []
        for point in cur_points:
            rank = cur_rankings.get(point.sector_id)
            prior_pts = hist_by_sector.get(point.sector_id, ())

            prior_strong_flags: list[bool] = []
            recent_strong_notes: list[str] = []
            prior_ebbing_flags: list[bool] = []
            recent_ebbing_notes: list[str] = []
            for pp in prior_pts:
                p_rank = hist_ranks_by_date.get(pp.trade_date, {}).get(pp.sector_id)
                p_role = prior_role_lookup.get((pp.sector_id, pp.trade_date))
                s_ok, s_note = _is_prior_day_strong(pp, p_rank, p_role, cfg)
                e_ok, e_note = _is_prior_day_ebbing(pp, p_rank, p_role, cfg)
                prior_strong_flags.append(s_ok)
                if s_ok and s_note:
                    recent_strong_notes.append(s_note)
                prior_ebbing_flags.append(e_ok)
                if e_ok and e_note:
                    recent_ebbing_notes.append(e_note)

            close_inflow_days, has_prior_cap, intra_pos_streak, has_intra_delta = _compute_inflow_streaks(
                point,
                prior_pts,
                intraday_by_sector.get(point.sector_id, ()),
            )

            eval_crash = _eval_ebbing_crash(point, rank, prior_pts, stock_quote_lookup, cfg)
            eval_mainline = _eval_mainline(point, rank, cfg)
            eval_repair = _eval_repair_trial(point, prior_pts, recent_ebbing_notes, cfg)
            eval_ebbing = _eval_ebbing(point, prior_pts, recent_strong_notes, cfg)
            eval_relay = _eval_rotation_relay(
                point,
                rank,
                mode=eff_mode,
                close_inflow_days=close_inflow_days,
                has_prior_capital=has_prior_cap,
                intraday_pos_delta_streak=intra_pos_streak,
                has_intraday_valid_delta=has_intra_delta,
                cfg=cfg,
            )
            role_evals: dict[str, RuleEvaluation] = {
                ROLE_EBBING_CRASH: eval_crash,
                ROLE_MAINLINE: eval_mainline,
                ROLE_REPAIR_TRIAL: eval_repair,
                ROLE_EBBING: eval_ebbing,
                ROLE_ROTATION_RELAY: eval_relay,
            }

            matched_roles = tuple(r for r in ROLE_PRIORITY if role_evals[r].matched)
            if matched_roles:
                chosen_role = matched_roles[0]
                secondary_roles = matched_roles[1:]
                conflict_resolved = len(matched_roles) > 1
                conflict_note = (
                    f"同时命中[{'、'.join(ROLE_LABELS[r] for r in matched_roles)}]，"
                    f"按优先级取{ROLE_LABELS[chosen_role]}，保留其余触发证据"
                    if conflict_resolved
                    else None
                )
            else:
                chosen_role = ROLE_NEUTRAL_WATCH
                secondary_roles = ()
                conflict_resolved = False
                conflict_note = None

            eval_ferment = _eval_fermenting(point, cfg)
            eval_warm = _eval_warming(point, cfg)
            eval_cap_lead = _eval_capital_leading(
                point,
                rank,
                mode=eff_mode,
                close_inflow_days=close_inflow_days,
                has_prior_capital=has_prior_cap,
                intraday_pos_delta_streak=intra_pos_streak,
                has_intraday_valid_delta=has_intra_delta,
                cfg=cfg,
            )
            signal_evals: dict[str, RuleEvaluation] = {
                SIGNAL_FERMENTING: eval_ferment,
                SIGNAL_WARMING: eval_warm,
                SIGNAL_CAPITAL_LEADING: eval_cap_lead,
            }

            evo_tags, hist_status, hist_note = _compute_evolution_tags(
                role=chosen_role,
                point=point,
                fermenting=eval_ferment.matched,
                warming=eval_warm.matched,
                prior_points=prior_pts,
                prior_strong_flags=prior_strong_flags,
                prior_ebbing_flags=prior_ebbing_flags,
                cfg=cfg,
            )

            warnings: list[str] = []
            if point.main_net_amount is None:
                warnings.append("主力净额缺失(未按零填充)")
            if point.equal_weight_pct is None:
                warnings.append("板块涨跌幅缺失")
            if point.up_ratio is None:
                warnings.append("上涨比例缺失")
            if point.quote_coverage is not None and point.quote_coverage < cfg.sector_capital_quote_min_coverage:
                warnings.append(
                    f"行情覆盖率偏低({point.quote_coverage * 100.0:.1f}% < {cfg.sector_capital_quote_min_coverage * 100.0:.0f}%)"
                )
            if point.capital_coverage is not None and point.capital_coverage < cfg.sector_capital_min_coverage:
                warnings.append(
                    f"资金覆盖率偏低({point.capital_coverage * 100.0:.1f}% < {cfg.sector_capital_min_coverage * 100.0:.0f}%)"
                )
            if eff_mode == "intraday" and point.delta_status in ("insufficient_history", "stale_unchanged"):
                warnings.append("短时增量指标历史不足(等待连续有效快照)")

            judgments.append(
                SectorCapitalJudgment(
                    source=eff_source,
                    sector_type=stype,
                    sector_id=point.sector_id,
                    sector_name=point.sector_name,
                    trade_date=eff_trade_date,
                    mode=eff_mode,
                    model_version=ROLE_MODEL_VERSION,
                    role=chosen_role,
                    role_label=ROLE_LABELS[chosen_role],
                    matched_roles=matched_roles,
                    secondary_roles=secondary_roles,
                    conflict_resolved=conflict_resolved,
                    conflict_note=conflict_note,
                    role_evaluations=role_evals,
                    signal_evaluations=signal_evals,
                    fermenting=eval_ferment.matched,
                    warming=eval_warm.matched,
                    capital_leading=eval_cap_lead.matched,
                    evolution_tags=evo_tags,
                    history_days=len(prior_pts),
                    history_window_days=window_days,
                    history_status=hist_status,
                    history_note=hist_note,
                    consecutive_inflow_days=close_inflow_days,
                    intraday_positive_delta_streak=intra_pos_streak,
                    capital_strength=rank,
                    point=point,
                    data_quality_warnings=tuple(warnings),
                )
            )

        judged_by_type[stype] = tuple(judgments)

    return SectorCapitalJudgmentBatch(
        source=eff_source,
        trade_date=eff_trade_date,
        mode=eff_mode,
        model_version=ROLE_MODEL_VERSION,
        captured_at=eff_captured_at,
        snapshot_id=batch.snapshot_id if batch is not None else None,
        session_phase=batch.session_phase if batch is not None else None,
        pit_members_date=batch.pit_members_date if batch is not None else None,
        pit_status=batch.pit_status if batch is not None else None,
        parameters=cfg.sector_capital_judge_parameters(),
        by_type=judged_by_type,
        market_benchmark=batch.market_benchmark.to_dict() if batch is not None else None,
        overlap_summary=dict(batch.overlap_summary) if batch is not None else None,
    )


def _extract_prior_leader_codes(
    history_by_type: Mapping[str, Sequence[Mapping[str, Any]]],
) -> list[str]:
    codes: set[str] = set()
    for stype in SECTOR_TYPES:
        for row in history_by_type.get(stype) or ():
            leaders = row.get("leaders") if isinstance(row.get("leaders"), Mapping) else {}
            for key in ("gain_leader", "capital_leader", "turnover_core"):
                ref = leaders.get(key)
                if isinstance(ref, Mapping) and ref.get("stock_code"):
                    codes.add(str(ref["stock_code"]).strip())
    return sorted(c for c in codes if c)


def _load_stock_daily_leader_lookup(
    repo: Any,
    *,
    source: str,
    trade_date: date,
    stock_codes: Sequence[str],
    as_of: datetime | None,
) -> dict[str, dict[str, Any]] | None:
    if not stock_codes or not hasattr(repo, "stock_daily_history"):
        return None
    df = repo.stock_daily_history(source, [trade_date], stock_codes=stock_codes, as_of=as_of)
    if df is None or df.empty:
        return None
    lookup: dict[str, dict[str, Any]] = {}
    for row in df.to_dict(orient="records"):
        code = str(row.get("stock_code") or "").strip()
        if not code:
            continue
        raw_pct = _finite(row.get("pct_change"))
        lookup[code] = {
            "stock_name": str(row.get("stock_name") or code),
            "pct_change_pct": raw_pct * 100.0 if raw_pct is not None else None,
            "is_limit_down": bool(row.get("is_limit_down")) if row.get("is_limit_down") is not None else False,
            "is_suspended": bool(row.get("is_suspended")) if row.get("is_suspended") is not None else False,
        }
    return lookup


def persist_sector_capital_roles_close(
    repo: Any,
    judgment_batch: SectorCapitalJudgmentBatch,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Persist confirmed post-close daily role judgments to `sector_capital_role_daily`."""
    if judgment_batch.mode != "close" and not force:
        return {"written": False, "reason": "not_close_mode", "rows_written": 0}
    if not force and not is_final_date(judgment_batch.trade_date, judgment_batch.captured_at):
        return {"written": False, "reason": "not_final_date", "rows_written": 0}

    avail = datetime(
        judgment_batch.trade_date.year,
        judgment_batch.trade_date.month,
        judgment_batch.trade_date.day,
        16,
        0,
        tzinfo=SHANGHAI,
    )
    rows: list[dict[str, Any]] = []
    counts_by_type: dict[str, int] = {}
    for stype in SECTOR_TYPES:
        items = judgment_batch.by_type.get(stype) or ()
        counts_by_type[stype] = len(items)
        for j in items:
            rows.append(j.to_daily_db_row(computed_at=judgment_batch.captured_at, available_at=avail))

    if not rows:
        return {"written": False, "reason": "no_judgment_rows", "rows_written": 0}
    written = repo.upsert_sector_capital_role_daily(rows)
    return {
        "written": True,
        "trade_date": judgment_batch.trade_date.isoformat(),
        "model_version": judgment_batch.model_version,
        "rows_written": written,
        "industry_rows": counts_by_type.get("industry", 0),
        "concept_rows": counts_by_type.get("concept", 0),
    }


def evaluate_intraday_sector_capital_judgment(
    repo: Any,
    batch: SectorCapitalBatch,
    *,
    stock_quotes: Mapping[str, StockQuoteNormalized | Mapping[str, Any]] | Sequence[Mapping[str, Any]] | None = None,
    source: str | None = None,
    as_of: datetime | None = None,
    config: Config | None = None,
) -> SectorCapitalJudgmentBatch:
    """Evaluate intraday M4-2 roles & real-time signals strictly read-only (in-memory)."""
    cfg = config or Config()
    eff_source = source or batch.source
    cutoff = _shanghai(as_of or batch.captured_at)
    prev_end = batch.trade_date - timedelta(days=1)

    history_by_type: dict[str, list[dict[str, Any]]] = {}
    prior_roles_by_type: dict[str, list[dict[str, Any]]] = {}
    intraday_series_by_type: dict[str, list[dict[str, Any]]] = {}

    for stype in SECTOR_TYPES:
        history_by_type[stype] = (
            repo.sector_capital_history(
                eff_source,
                stype,
                end_date=prev_end,
                as_of=cutoff,
                limit_days=cfg.role_history_window_days,
            )
            if hasattr(repo, "sector_capital_history")
            else []
        )
        prior_roles_by_type[stype] = (
            repo.sector_capital_role_history(
                eff_source,
                stype,
                end_date=prev_end,
                model_version=ROLE_MODEL_VERSION,
                as_of=cutoff,
                limit_days=cfg.role_history_window_days,
            )
            if hasattr(repo, "sector_capital_role_history")
            else []
        )
        intraday_series_by_type[stype] = (
            repo.sector_capital_intraday_series(eff_source, stype, batch.trade_date)
            if hasattr(repo, "sector_capital_intraday_series")
            else []
        )

    return judge_sector_capital_batch(
        batch,
        history_by_type=history_by_type,
        intraday_series_by_type=intraday_series_by_type,
        prior_roles_by_type=prior_roles_by_type,
        stock_quotes=stock_quotes,
        source=eff_source,
        config=cfg,
    )


def evaluate_close_sector_capital_judgment(
    repo: Any,
    *,
    trade_date: date,
    batch: SectorCapitalBatch | None = None,
    stock_quotes: Mapping[str, StockQuoteNormalized | Mapping[str, Any]] | Sequence[Mapping[str, Any]] | None = None,
    source: str = "tdx",
    as_of: datetime | None = None,
    config: Config | None = None,
    persist: bool = False,
    force: bool = False,
) -> tuple[SectorCapitalJudgmentBatch | None, dict[str, Any]]:
    """Evaluate confirmed close M4-2 roles from DuckDB or a fresh close batch."""
    cfg = config or Config()
    cutoff = _shanghai(as_of)
    prev_end = trade_date - timedelta(days=1)

    current_by_type: dict[str, list[dict[str, Any]]] | None = None
    if batch is None:
        current_by_type = {
            stype: repo.sector_capital_on_date(source, stype, trade_date, as_of=cutoff)
            for stype in SECTOR_TYPES
        }
        if not any(current_by_type.values()):
            return None, {"written": False, "reason": "no_sector_capital_on_date", "rows_written": 0}

    history_by_type: dict[str, list[dict[str, Any]]] = {}
    prior_roles_by_type: dict[str, list[dict[str, Any]]] = {}
    for stype in SECTOR_TYPES:
        history_by_type[stype] = (
            repo.sector_capital_history(
                source,
                stype,
                end_date=prev_end,
                as_of=cutoff,
                limit_days=cfg.role_history_window_days,
            )
            if hasattr(repo, "sector_capital_history")
            else []
        )
        prior_roles_by_type[stype] = (
            repo.sector_capital_role_history(
                source,
                stype,
                end_date=prev_end,
                model_version=ROLE_MODEL_VERSION,
                as_of=cutoff,
                limit_days=cfg.role_history_window_days,
            )
            if hasattr(repo, "sector_capital_role_history")
            else []
        )

    eff_quotes: Any = stock_quotes
    if eff_quotes is None:
        prior_leader_codes = _extract_prior_leader_codes(history_by_type)
        eff_quotes = _load_stock_daily_leader_lookup(
            repo,
            source=source,
            trade_date=trade_date,
            stock_codes=prior_leader_codes,
            as_of=cutoff,
        )

    judged = judge_sector_capital_batch(
        batch,
        current_by_type=current_by_type,
        history_by_type=history_by_type,
        prior_roles_by_type=prior_roles_by_type,
        stock_quotes=eff_quotes,
        trade_date=trade_date,
        mode="close",
        captured_at=cutoff,
        source=source,
        config=cfg,
    )
    if not persist:
        return judged, {"written": False, "reason": "read_only_preview", "rows_written": 0}
    persist_res = persist_sector_capital_roles_close(repo, judged, force=force)
    return judged, persist_res
