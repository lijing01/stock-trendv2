"""Deterministic lifecycle confirmation state machine and stage statistics."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from statistics import median
from typing import Any, Sequence


ACTIVE_STAGES = frozenset({"启动", "发酵", "高潮", "分歧", "退潮"})
ALREADY_ACTIVE_STAGES = frozenset({"发酵", "高潮", "分歧", "退潮"})
VALID_RAW_STAGES = frozenset({"启动", "发酵", "高潮", "分歧", "退潮", "普通", "未知"})
UNCONFIRMED_MARKERS = frozenset({"未确认", "未知"})


@dataclass(frozen=True)
class StageObservation:
    trade_date: date
    raw_signal: str
    raw_reasons: tuple[str, ...] = ()
    score: float | None = None
    current_rank: float | None = None
    data_available: bool = True


@dataclass(frozen=True)
class LifecyclePoint:
    trade_date: date
    raw_signal: str
    raw_reasons: tuple[str, ...]
    confirmed_stage: str
    confirmation_status: str
    stage_start_date: date | None
    stage_start_unknown: bool
    duration_trading_days: int | None
    observed_duration_days: int
    last_confirmed_stage: str | None
    last_confirmed_date: date | None
    is_today_unknown: bool
    is_refermentation: bool
    change_reason: str
    status_note: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "trade_date": self.trade_date.isoformat(),
            "raw_signal": self.raw_signal,
            "raw_reasons": list(self.raw_reasons),
            "confirmed_stage": self.confirmed_stage,
            "confirmation_status": self.confirmation_status,
            "stage_start_date": (
                self.stage_start_date.isoformat() if self.stage_start_date else None
            ),
            "stage_start_unknown": self.stage_start_unknown,
            "duration_trading_days": self.duration_trading_days,
            "observed_duration_days": self.observed_duration_days,
            "last_confirmed_stage": self.last_confirmed_stage,
            "last_confirmed_date": (
                self.last_confirmed_date.isoformat() if self.last_confirmed_date else None
            ),
            "is_today_unknown": self.is_today_unknown,
            "is_refermentation": self.is_refermentation,
            "change_reason": self.change_reason,
            "status_note": self.status_note,
        }


@dataclass(frozen=True)
class SectorLifecycle:
    source: str
    sector_type: str
    sector_id: str
    sector_name: str
    history: tuple[LifecyclePoint, ...]

    @property
    def latest(self) -> LifecyclePoint | None:
        return self.history[-1] if self.history else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "sector_type": self.sector_type,
            "sector_id": self.sector_id,
            "sector_name": self.sector_name,
            "latest": self.latest.to_dict() if self.latest else None,
            "history": [point.to_dict() for point in self.history],
        }


def confirm_lifecycle(
    observations: Sequence[StageObservation],
    *,
    confirmation_days: int = 2,
) -> list[LifecyclePoint]:
    """Apply reproducible stage confirmation rules over ordered trading days.

    Rules:
    - "启动" enters observation on the same trading day (1 valid day).
    - All other stages require ``confirmation_days`` (default 2) consecutive
      valid trading days with the same raw signal to confirm a transition.
    - Re-fermentation ("分歧" -> "发酵") is explicitly allowed and labeled.
    - "未知" (or unavailable day) never triggers a transition, interrupts any
      pending confirmation streak, preserves the last confirmed stage & date,
      and marks the current day as unknown.
    - If the first day in history is already active (发酵/高潮/分歧/退潮),
      the stage start date is marked unknown (left-censored).
    """
    if confirmation_days < 1:
        raise ValueError("confirmation_days must be >= 1")
    if not observations:
        return []
    for idx in range(1, len(observations)):
        if observations[idx].trade_date <= observations[idx - 1].trade_date:
            raise ValueError("observations must be sorted with unique trade_date")

    points: list[LifecyclePoint] = []
    confirmed_stage = "未确认"
    confirmation_status = "待确认"
    stage_start_date: date | None = None
    stage_start_unknown = False
    duration_trading_days: int | None = None
    observed_duration_days = 0
    last_confirmed_stage: str | None = None
    last_confirmed_date: date | None = None
    change_reason = ""

    pending_stage: str | None = None
    pending_count = 0
    pending_start_date: date | None = None
    pending_from_first_day = False

    for index, obs in enumerate(observations):
        raw = obs.raw_signal if obs.data_available else "未知"
        if raw not in VALID_RAW_STAGES:
            raise ValueError(f"unknown stage signal: {raw}")
        reasons = tuple(obs.raw_reasons)
        if not obs.data_available and not reasons:
            reasons = ("当日行情缺失",)

        is_today_unknown = False
        is_refermentation = False

        if raw == "未知":
            pending_stage = None
            pending_count = 0
            pending_start_date = None
            pending_from_first_day = False
            is_today_unknown = True
            if index == 0:
                confirmed_stage = "未知"
                confirmation_status = "未知"
                stage_start_date = None
                stage_start_unknown = True
                duration_trading_days = None
                observed_duration_days = 0
                change_reason = "历史首日状态未知，尚无已确认阶段"
                status_note = "当日状态未知，不触发迁移且尚无历史已确认阶段"
            elif last_confirmed_stage is not None and last_confirmed_date is not None:
                status_note = (
                    f"当日状态未知，不触发迁移且打断连续确认；"
                    f"最近已确认阶段：{last_confirmed_stage}（{last_confirmed_date.isoformat()}）"
                )
            else:
                confirmed_stage = "未知"
                confirmation_status = "未知"
                status_note = "当日状态未知，不触发迁移且打断连续确认；尚无历史已确认阶段"
        elif index == 0:
            if raw == "启动":
                confirmed_stage = "启动"
                confirmation_status = "启动观察"
                stage_start_date = obs.trade_date
                stage_start_unknown = False
                duration_trading_days = 1
                observed_duration_days = 1
                last_confirmed_stage = "启动"
                last_confirmed_date = obs.trade_date
                change_reason = "同日触发启动信号，进入启动观察"
                status_note = "启动同日进入观察"
            elif raw == "普通":
                confirmed_stage = "普通"
                confirmation_status = "已确认"
                stage_start_date = obs.trade_date
                stage_start_unknown = False
                duration_trading_days = 1
                observed_duration_days = 1
                last_confirmed_stage = "普通"
                last_confirmed_date = obs.trade_date
                change_reason = "历史首日处于普通状态"
                status_note = "普通基线"
            else:
                # History first day is already in an active stage -> start unknown
                if confirmation_days == 1:
                    confirmed_stage = raw
                    confirmation_status = "已确认"
                    stage_start_date = None
                    stage_start_unknown = True
                    duration_trading_days = None
                    observed_duration_days = 1
                    last_confirmed_stage = raw
                    last_confirmed_date = obs.trade_date
                    change_reason = f"历史首日已活跃({raw})，起点未知"
                    status_note = change_reason
                else:
                    confirmed_stage = "未确认"
                    confirmation_status = "待确认"
                    stage_start_date = None
                    stage_start_unknown = True
                    duration_trading_days = None
                    observed_duration_days = 0
                    pending_stage = raw
                    pending_count = 1
                    pending_start_date = obs.trade_date
                    pending_from_first_day = True
                    change_reason = f"历史首日已活跃({raw})，起点未知，等待连续{confirmation_days}日确认"
                    status_note = f"待确认：{raw} (1/{confirmation_days})，历史首日已活跃，起点未知"
        elif raw == "启动":
            pending_stage = None
            pending_count = 0
            pending_start_date = None
            pending_from_first_day = False
            if confirmed_stage == "启动":
                observed_duration_days += 1
                if not stage_start_unknown and duration_trading_days is not None:
                    duration_trading_days += 1
                last_confirmed_stage = "启动"
                last_confirmed_date = obs.trade_date
                status_note = "维持启动观察"
            else:
                previous = confirmed_stage
                confirmed_stage = "启动"
                confirmation_status = "启动观察"
                stage_start_date = obs.trade_date
                stage_start_unknown = False
                duration_trading_days = 1
                observed_duration_days = 1
                last_confirmed_stage = "启动"
                last_confirmed_date = obs.trade_date
                if previous not in UNCONFIRMED_MARKERS:
                    change_reason = f"当日触发启动信号，由{previous}进入启动观察"
                else:
                    change_reason = "当日触发启动信号，进入启动观察"
                status_note = "启动同日进入观察"
        elif raw == confirmed_stage:
            pending_stage = None
            pending_count = 0
            pending_start_date = None
            pending_from_first_day = False
            observed_duration_days += 1
            if not stage_start_unknown and duration_trading_days is not None:
                duration_trading_days += 1
            last_confirmed_stage = confirmed_stage
            last_confirmed_date = obs.trade_date
            status_note = f"维持{confirmed_stage}"
        else:
            if pending_stage == raw:
                pending_count += 1
            else:
                pending_stage = raw
                pending_count = 1
                pending_start_date = obs.trade_date
                pending_from_first_day = False

            if pending_count >= confirmation_days:
                previous = confirmed_stage
                is_refermentation = previous == "分歧" and raw == "发酵"
                confirmed_stage = raw
                confirmation_status = "已确认"
                if pending_from_first_day and raw in ALREADY_ACTIVE_STAGES:
                    stage_start_date = None
                    stage_start_unknown = True
                    duration_trading_days = None
                    observed_duration_days = pending_count
                else:
                    stage_start_date = pending_start_date
                    stage_start_unknown = False
                    duration_trading_days = pending_count
                    observed_duration_days = pending_count
                last_confirmed_stage = confirmed_stage
                last_confirmed_date = obs.trade_date
                pending_stage = None
                pending_count = 0
                pending_start_date = None
                pending_from_first_day = False
                if is_refermentation:
                    change_reason = f"连续{confirmation_days}个有效交易日出现发酵信号，由分歧重新发酵"
                elif previous in UNCONFIRMED_MARKERS:
                    suffix = "（历史首日已活跃，起点未知）" if stage_start_unknown else ""
                    change_reason = (
                        f"连续{confirmation_days}个有效交易日出现{confirmed_stage}信号，"
                        f"确认进入{confirmed_stage}{suffix}"
                    )
                else:
                    change_reason = (
                        f"连续{confirmation_days}个有效交易日出现{confirmed_stage}信号，"
                        f"由{previous}切换为{confirmed_stage}"
                    )
                status_note = change_reason
            else:
                if confirmed_stage not in UNCONFIRMED_MARKERS:
                    observed_duration_days += 1
                    if not stage_start_unknown and duration_trading_days is not None:
                        duration_trading_days += 1
                    last_confirmed_date = obs.trade_date
                    status_note = (
                        f"当日出现{raw}信号({pending_count}/{confirmation_days})，"
                        f"未达确认阈值，维持{confirmed_stage}"
                    )
                else:
                    status_note = f"当日出现{raw}信号({pending_count}/{confirmation_days})，待确认"

        points.append(
            LifecyclePoint(
                trade_date=obs.trade_date,
                raw_signal=raw,
                raw_reasons=reasons,
                confirmed_stage=confirmed_stage,
                confirmation_status=confirmation_status,
                stage_start_date=stage_start_date,
                stage_start_unknown=stage_start_unknown,
                duration_trading_days=duration_trading_days,
                observed_duration_days=observed_duration_days,
                last_confirmed_stage=last_confirmed_stage,
                last_confirmed_date=last_confirmed_date,
                is_today_unknown=is_today_unknown,
                is_refermentation=is_refermentation,
                change_reason=change_reason,
                status_note=status_note,
            )
        )
    return points


def summarize_lifecycle_stats(lifecycles: Sequence[SectorLifecycle]) -> dict[str, Any]:
    """Compute per-stage duration, transition rates, and post-divergence recovery rate."""
    completed_durations: dict[str, list[int]] = {}
    censored_spells: dict[str, int] = {}
    ongoing_spells: dict[str, int] = {}
    transitions: dict[str, dict[str, int]] = {}
    divergence_recovered = 0
    divergence_resolved = 0
    refermentation_count = 0

    for lifecycle in lifecycles:
        active_stage: str | None = None
        active_start_unknown = False
        active_duration: int | None = None

        for point in lifecycle.history:
            stage = point.confirmed_stage
            if stage in UNCONFIRMED_MARKERS:
                continue
            if point.is_refermentation:
                refermentation_count += 1
            if active_stage is None:
                active_stage = stage
                active_start_unknown = point.stage_start_unknown
                active_duration = point.duration_trading_days
            elif stage != active_stage:
                if active_start_unknown or active_duration is None:
                    censored_spells[active_stage] = censored_spells.get(active_stage, 0) + 1
                else:
                    completed_durations.setdefault(active_stage, []).append(active_duration)
                row = transitions.setdefault(active_stage, {})
                row[stage] = row.get(stage, 0) + 1
                if active_stage == "分歧":
                    divergence_resolved += 1
                    if stage in ("发酵", "高潮"):
                        divergence_recovered += 1
                active_stage = stage
                active_start_unknown = point.stage_start_unknown
                active_duration = point.duration_trading_days
            else:
                if not point.is_today_unknown:
                    active_start_unknown = point.stage_start_unknown
                    active_duration = point.duration_trading_days

        if active_stage is not None:
            ongoing_spells[active_stage] = ongoing_spells.get(active_stage, 0) + 1

    all_stages = sorted(
        set(completed_durations) | set(censored_spells) | set(ongoing_spells) | set(transitions)
    )
    duration_stats: dict[str, dict[str, Any]] = {}
    for stage in all_stages:
        samples = completed_durations.get(stage, [])
        duration_stats[stage] = {
            "completed_spells": len(samples),
            "censored_spells": censored_spells.get(stage, 0),
            "ongoing_spells": ongoing_spells.get(stage, 0),
            "median_trading_days": float(median(samples)) if samples else None,
            "mean_trading_days": round(sum(samples) / len(samples), 4) if samples else None,
        }

    transition_rates: dict[str, dict[str, Any]] = {}
    for src, targets in sorted(transitions.items()):
        total = sum(targets.values())
        transition_rates[src] = {
            "total_transitions": total,
            "to": {
                dst: {
                    "count": count,
                    "rate": round(count / total, 4) if total else None,
                }
                for dst, count in sorted(targets.items())
            },
        }

    return {
        "sector_count": len(lifecycles),
        "stage_durations": duration_stats,
        "transition_rates": transition_rates,
        "refermentation_count": refermentation_count,
        "divergence_recovery": {
            "recovered_count": divergence_recovered,
            "resolved_count": divergence_resolved,
            "recovery_rate": (
                round(divergence_recovered / divergence_resolved, 4)
                if divergence_resolved
                else None
            ),
        },
    }
