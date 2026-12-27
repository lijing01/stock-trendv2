"""Pure functions for Volume-Price x Sector-Capital Resonance parallel tracking (P0 & P2).

Design principles (ADR):
- Original baseline_v1 watchlist is strictly read-only and never mutated.
- Strictly point-in-time (PIT): uses only single-group pit_exact industry members with
  available_at <= known_at, and same-batch close industry capital/role data.
- Single-variable v1 filter: industry main_net_amount > 0 (with unique industry mapping,
  same-batch close data, finite amount, and capital_coverage >= 80%).
- Role is display-only (missing -> '未知'); known cross-batch capital/role mix degrades
  to preview-only and never attaches stale roles.
- Pure module: zero DuckDB, filesystem, or network side effects.
"""

from __future__ import annotations

from datetime import date, datetime
import hashlib
import json
import math
import random
from typing import Any, Mapping, Sequence

from .calendar import SHANGHAI
from .volume_price_payoff import ZERO_RETURN_EPS, compute_payoff_metrics


VP_RESONANCE_SCHEMA_VERSION = 1
VP_RESONANCE_RULE_VERSION = "vp_resonance_v2_c"
VP_RESONANCE_SIM_VERSION = "vp_payoff_sim_v1"
VP_RESONANCE_BASELINE_VERSION = "baseline_v1"
VP_RESONANCE_ROLE_MODEL_VERSION = "m4_role_v1"
VP_RESONANCE_MIN_CAPITAL_COVERAGE = 0.80
VP_RESONANCE_MAX_ITEMS = 20

VP_RESONANCE_PRIMARY_HORIZON = 5
VP_RESONANCE_AUX_HORIZON = 3
VP_RESONANCE_HORIZONS = (VP_RESONANCE_PRIMARY_HORIZON, VP_RESONANCE_AUX_HORIZON)
VP_RESONANCE_PRIMARY_COST_BPS = 20.0
VP_RESONANCE_COST_BPS_GRID = (0.0, 20.0, 40.0)

VP_RESONANCE_BOOTSTRAP_RESAMPLES = 2000
VP_RESONANCE_BOOTSTRAP_SEED = 42
VP_RESONANCE_MIN_VALID_RESAMPLE_RATIO = 0.95

VP_RESONANCE_MIN_SIGNAL_DAYS = 60
VP_RESONANCE_MIN_RESONANCE_TRADES = 200
VP_RESONANCE_MIN_RESONANCE_WINS = 30
VP_RESONANCE_MIN_RESONANCE_LOSSES = 30


# ---------------------------------------------------------------------------
# Basic Helpers & Canonical Serialization / Digests
# ---------------------------------------------------------------------------


def _finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _parse_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=SHANGHAI) if value.tzinfo is None else value.astimezone(SHANGHAI)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return None
        return dt.replace(tzinfo=SHANGHAI) if dt.tzinfo is None else dt.astimezone(SHANGHAI)
    return None


def _parse_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(SHANGHAI).date() if value.tzinfo else value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        raw = value.strip()
        if len(raw) >= 10:
            try:
                return date.fromisoformat(raw[:10])
            except ValueError:
                return None
    return None


def _dt_iso(value: Any) -> str | None:
    dt = _parse_dt(value)
    return dt.isoformat() if dt is not None else None


def canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        allow_nan=False,
        separators=(",", ":"),
    )


def sha256_json(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _sanitize_json_value(value: Any) -> Any:
    """Recursively convert datetimes/dates/non-finite floats to JSON-safe canonical values."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, datetime):
        return _dt_iso(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(k): _sanitize_json_value(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_sanitize_json_value(v) for v in value]
    return str(value)


def compute_members_digest(members_by_sector: Mapping[str, Sequence[str]] | None) -> str | None:
    if not members_by_sector:
        return None
    canonical_pairs: list[list[Any]] = []
    for raw_sid in sorted(str(k).strip() for k in members_by_sector.keys()):
        if not raw_sid:
            continue
        raw_codes = members_by_sector.get(raw_sid)
        if raw_codes is None:
            continue
        codes = sorted({str(c).strip() for c in raw_codes if str(c).strip()})
        if codes:
            canonical_pairs.append([raw_sid, codes])
    if not canonical_pairs:
        return None
    return sha256_json(canonical_pairs)


def compute_watch_fingerprint(
    items: Sequence[Mapping[str, Any]],
    *,
    trade_date: str,
    active_version: str = VP_RESONANCE_BASELINE_VERSION,
) -> str:
    canonical_items = []
    for idx, item in enumerate(items, 1):
        score = _finite_float(item.get("score"))
        pct = _finite_float(item.get("pct_change"))
        canonical_items.append(
            {
                "orig_rank": int(item.get("rank") or idx),
                "stock_code": str(item.get("stock_code") or "").strip(),
                "pattern_key": str(item.get("pattern_key") or "").strip(),
                "score": round(score, 4) if score is not None else None,
                "pct_change": round(pct, 6) if pct is not None else None,
            }
        )
    return sha256_json(
        {
            "active_version": str(active_version),
            "trade_date": str(trade_date),
            "items": canonical_items,
        }
    )


def compute_capital_digest(
    capital_rows: Sequence[Mapping[str, Any]] | None,
    *,
    source: str,
    trade_date: str,
) -> str | None:
    if not capital_rows:
        return None
    projected: list[dict[str, Any]] = []
    for row in capital_rows:
        sid = str(row.get("sector_id") or "").strip()
        if not sid:
            continue
        mna = _finite_float(row.get("main_net_amount"))
        cov = _finite_float(row.get("capital_coverage"))
        mc = row.get("member_count")
        projected.append(
            {
                "source": str(source),
                "sector_type": "industry",
                "sector_id": sid,
                "trade_date": str(trade_date),
                "member_count": int(mc) if (mc is not None and not isinstance(mc, bool)) else None,
                "capital_coverage": round(cov, 6) if cov is not None else None,
                "main_net_amount_yuan": round(mna, 2) if mna is not None else None,
                "pit_status": str(row.get("pit_status")) if row.get("pit_status") is not None else None,
                "status": str(row.get("status")) if row.get("status") is not None else None,
            }
        )
    if not projected:
        return None
    projected.sort(key=lambda r: r["sector_id"])
    return sha256_json(projected)


def compute_role_digest(
    role_rows: Sequence[Mapping[str, Any]] | None,
    *,
    source: str,
    trade_date: str,
    model_version: str = VP_RESONANCE_ROLE_MODEL_VERSION,
) -> str | None:
    if not role_rows:
        return None
    projected: list[dict[str, Any]] = []
    for row in role_rows:
        sid = str(row.get("sector_id") or "").strip()
        if not sid:
            continue
        projected.append(
            {
                "source": str(source),
                "sector_type": "industry",
                "sector_id": sid,
                "trade_date": str(trade_date),
                "model_version": str(model_version),
                "role": str(row.get("role")) if row.get("role") is not None else None,
                "role_label": str(row.get("role_label")) if row.get("role_label") is not None else None,
                "data_status": str(row.get("data_status")) if row.get("data_status") is not None else None,
            }
        )
    if not projected:
        return None
    projected.sort(key=lambda r: r["sector_id"])
    return sha256_json(projected)


def compute_resonance_content_digest(payload: Mapping[str, Any]) -> str:
    """Business-content digest excluding runtime timestamps (`known_at`) and filesystem paths."""
    items_proj = []
    for row in payload.get("items") or ():
        items_proj.append(
            {
                "orig_rank": row.get("orig_rank"),
                "new_rank": row.get("new_rank"),
                "stock_code": row.get("stock_code"),
                "pattern_key": row.get("pattern_key"),
                "orig_score": row.get("orig_score"),
                "sector_id": row.get("sector_id"),
                "main_net_amount_yuan": row.get("main_net_amount_yuan"),
                "capital_coverage": row.get("capital_coverage"),
                "role": row.get("role"),
                "selected": bool(row.get("selected")),
                "decision": row.get("decision"),
                "reason_code": row.get("reason_code"),
            }
        )
    batch = payload.get("batch") or {}
    return sha256_json(
        {
            "rule_version": payload.get("rule_version"),
            **({"c_enabled": payload["c_enabled"]} if "c_enabled" in payload else {}),
            "source": payload.get("source"),
            "trade_date": payload.get("trade_date"),
            "watch_fingerprint": payload.get("watch_fingerprint"),
            "members_digest": batch.get("members_digest"),
            "capital_digest": batch.get("capital_digest"),
            "role_digest": batch.get("role_digest"),
            "status": payload.get("status"),
            "formal_eligible": bool(payload.get("formal_eligible")),
            "counts": payload.get("counts"),
            "items": items_proj,
        }
    )


def _dedup_watch_items(raw_items: Sequence[Mapping[str, Any]], max_items: int) -> list[dict[str, Any]]:
    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, Mapping):
            continue
        code = str(item.get("stock_code") or "").strip()
        if not code or code in seen:
            continue
        seen.add(code)
        result.append(dict(item))
        if len(result) >= max_items:
            break
    return result


def _classify_exclusion_category(reasons: Sequence[str]) -> str:
    rset = set(reasons)
    if "validation_block" in rset:
        return "validation_block"
    if "validation_warn" in rset or "validation_not_pass" in rset:
        return "validation_warn"
    if "historical_replay_only" in rset:
        return "historical_replay_only"
    if "role_capital_cross_batch" in rset:
        return "cross_batch"
    if rset & {
        "multiple_observed_at_groups",
        "members_after_known_at",
        "vp_watch_members_digest_mismatch",
        "m4_members_digest_mismatch",
        "capital_member_count_mismatch",
        "capital_members_set_mismatch",
        "duplicate_capital_sector",
        "duplicate_role_sector",
    }:
        return "snapshot_integrity"
    if rset & {
        "watch_unavailable",
        "watch_non_baseline_version",
        "watch_intraday_or_cross_day",
        "missing_pit_members",
        "missing_sector_capital_batch",
    }:
        return "missing_data"
    if "partial_unknown_rows" in rset:
        return "partial_unknown"
    return "other"


# ---------------------------------------------------------------------------
# P0: Core Pure Resonance Builder
# ---------------------------------------------------------------------------


def build_volume_price_resonance(
    *,
    watch_payload: Mapping[str, Any] | None,
    source: str,
    trade_date: date,
    report_status: str,
    known_at: datetime,
    validation_status: str = "pass",
    industry_members_snapshot: Mapping[str, Any] | None = None,
    capital_rows: Sequence[Mapping[str, Any]] | None = None,
    role_rows: Sequence[Mapping[str, Any]] | None = None,
    vp_watch_members_digest: str | None = None,
    m4_members_digest: str | None = None,
    runner_batch_path: str | None = None,
    min_capital_coverage: float = VP_RESONANCE_MIN_CAPITAL_COVERAGE,
    max_items: int = VP_RESONANCE_MAX_ITEMS,
    review: Mapping[str, Any] | None = None,
    prior_confirmed_review: Mapping[str, Any] | None = None,
    historical_replay_only: bool = False,
) -> dict[str, Any]:
    """Pure P0 builder for Volume-Price x Industry Capital Resonance watchlist.

    Does not mutate any input mapping or sequence.
    """
    known_dt = _parse_dt(known_at)
    if known_dt is None:
        raise ValueError("known_at must be a valid datetime")
    td_str = trade_date.isoformat()

    # 1. Intraday mode: never estimate resonance intraday; only surface prior confirmed review
    if report_status != "close":
        eff_review = _sanitize_json_value(prior_confirmed_review) if prior_confirmed_review is not None else None
        payload: dict[str, Any] = {
            "schema_version": VP_RESONANCE_SCHEMA_VERSION,
            "rule_version": VP_RESONANCE_RULE_VERSION,
            "baseline_version": VP_RESONANCE_BASELINE_VERSION,
            "role_model_version": VP_RESONANCE_ROLE_MODEL_VERSION,
            "source": str(source),
            "trade_date": td_str,
            "report_status": str(report_status),
            "status": "waiting_close",
            "status_reason": "盘中等待当日收盘确认，共振榜不对盘中估算生效；以下仅展示最近已确认收盘回顾。",
            "formal_eligible": False,
            "formal_exclusion_reasons": ["intraday_waiting_close"],
            "exclusion_category": "intraday_waiting_close",
            "main_net_amount_unit": "yuan",
            "display_amount_unit": "wan_yuan",
            "min_capital_coverage": float(min_capital_coverage),
            "max_items": int(max_items),
            "watch_fingerprint": None,
            "batch": {
                "known_at": known_dt.isoformat(),
                "runner_batch_path": str(runner_batch_path) if runner_batch_path else None,
                "members_status": None,
                "members_observed_at": None,
                "members_available_at": None,
                "members_digest": None,
                "vp_watch_members_digest": None,
                "m4_members_digest": None,
                "capital_available_at": None,
                "capital_digest": None,
                "role_available_at": None,
                "role_digest": None,
                "role_batch_status": "waiting_close",
                "integrity_issues": [],
            },
            "counts": {
                "orig_count": 0,
                "selected_count": 0,
                "rejected_count": 0,
                "zero_inflow_count": 0,
                "negative_inflow_count": 0,
                "unknown_count": 0,
                "low_coverage_count": 0,
                "positive_before_coverage_count": 0,
                "positive_filtered_by_coverage_count": 0,
                "retention_rate": None,
                "is_empty_baseline": False,
            },
            "items": [],
            "selected_items": [],
            "review": eff_review,
            "research_note": "研究观察指标：仅对收盘确认原榜 baseline_v1 叠加行业主力净流入过滤，盘中不估算，不构成投资建议。",
        }
        payload["content_digest"] = compute_resonance_content_digest(payload)
        return payload

    # 2. Validate original close baseline_v1 watchlist contract
    watch_issues: list[str] = []
    if not isinstance(watch_payload, Mapping):
        watch_issues.append("watch_unavailable")
    else:
        w_status = str(watch_payload.get("status") or "")
        w_active = str(watch_payload.get("active_version") or "")
        w_mode = str(watch_payload.get("mode") or "")
        w_is_intra = bool(watch_payload.get("is_intraday_estimate"))
        w_td = str(watch_payload.get("trade_date") or "")
        w_dd = str(watch_payload.get("display_date") or "")
        if w_status not in ("ready", "empty"):
            watch_issues.append("watch_unavailable")
        if w_active != VP_RESONANCE_BASELINE_VERSION:
            watch_issues.append("watch_non_baseline_version")
        if w_is_intra or w_mode != "close" or w_td != td_str or w_dd != td_str:
            watch_issues.append("watch_intraday_or_cross_day")

    if watch_issues:
        reason_map = {
            "watch_unavailable": "原量价形态观察榜不可用",
            "watch_non_baseline_version": "原榜活动版本非 baseline_v1，拒绝构建共振榜",
            "watch_intraday_or_cross_day": "原榜为盘中估算或跨日回退，拒绝构建收盘共振榜",
        }
        status_reason = "；".join(reason_map[r] for r in watch_issues if r in reason_map)
        payload = {
            "schema_version": VP_RESONANCE_SCHEMA_VERSION,
            "rule_version": VP_RESONANCE_RULE_VERSION,
            "baseline_version": VP_RESONANCE_BASELINE_VERSION,
            "role_model_version": VP_RESONANCE_ROLE_MODEL_VERSION,
            "source": str(source),
            "trade_date": td_str,
            "report_status": "close",
            "status": "insufficient_data",
            "status_reason": status_reason,
            "formal_eligible": False,
            "formal_exclusion_reasons": list(watch_issues),
            "exclusion_category": _classify_exclusion_category(watch_issues),
            "main_net_amount_unit": "yuan",
            "display_amount_unit": "wan_yuan",
            "min_capital_coverage": float(min_capital_coverage),
            "max_items": int(max_items),
            "watch_fingerprint": None,
            "batch": {
                "known_at": known_dt.isoformat(),
                "runner_batch_path": str(runner_batch_path) if runner_batch_path else None,
                "members_status": None,
                "members_observed_at": None,
                "members_available_at": None,
                "members_digest": None,
                "vp_watch_members_digest": vp_watch_members_digest,
                "m4_members_digest": m4_members_digest,
                "capital_available_at": None,
                "capital_digest": None,
                "role_available_at": None,
                "role_digest": None,
                "role_batch_status": "skipped",
                "integrity_issues": list(watch_issues),
            },
            "counts": {
                "orig_count": 0,
                "selected_count": 0,
                "rejected_count": 0,
                "zero_inflow_count": 0,
                "negative_inflow_count": 0,
                "unknown_count": 0,
                "low_coverage_count": 0,
                "positive_before_coverage_count": 0,
                "positive_filtered_by_coverage_count": 0,
                "retention_rate": None,
                "is_empty_baseline": False,
            },
            "items": [],
            "selected_items": [],
            "review": _sanitize_json_value(review) if review is not None else None,
            "research_note": "研究观察指标：仅对收盘确认原榜 baseline_v1 叠加行业主力净流入过滤，不构成投资建议。",
        }
        payload["content_digest"] = compute_resonance_content_digest(payload)
        return payload

    assert isinstance(watch_payload, Mapping)
    orig_items = _dedup_watch_items(watch_payload.get("items") or (), max_items=max_items)
    watch_fp = compute_watch_fingerprint(
        orig_items,
        trade_date=td_str,
        active_version=VP_RESONANCE_BASELINE_VERSION,
    )

    # 3. Validate frozen pit_exact industry members snapshot
    integrity_issues: list[str] = []
    formal_exclusions: list[str] = []

    if historical_replay_only:
        formal_exclusions.append("historical_replay_only")
    if validation_status == "block":
        formal_exclusions.append("validation_block")
    elif validation_status == "warn":
        formal_exclusions.append("validation_warn")
    elif validation_status != "pass":
        formal_exclusions.append("validation_not_pass")

    members_status = "missing"
    members_is_single = False
    members_observed_at: str | None = None
    members_available_at_dt: datetime | None = None
    members_by_sector: dict[str, tuple[str, ...]] = {}
    sector_names: dict[str, str] = {}
    members_digest: str | None = None
    observed_groups: list[str] = []

    if isinstance(industry_members_snapshot, Mapping):
        members_status = str(industry_members_snapshot.get("status") or "missing")
        members_is_single = bool(industry_members_snapshot.get("is_single_group"))
        observed_groups = [str(g) for g in (industry_members_snapshot.get("observed_at_groups") or ())]
        members_observed_at = _dt_iso(industry_members_snapshot.get("observed_at"))
        members_available_at_dt = _parse_dt(industry_members_snapshot.get("available_at"))
        raw_names = industry_members_snapshot.get("sector_names")
        if isinstance(raw_names, Mapping):
            sector_names = {str(k): str(v) for k, v in raw_names.items() if str(k).strip()}

        snap_source = industry_members_snapshot.get("source")
        snap_td = _parse_date(industry_members_snapshot.get("trade_date"))
        snap_stype = industry_members_snapshot.get("sector_type")
        if (
            (snap_source is not None and str(snap_source) != str(source))
            or (snap_td is not None and snap_td != trade_date)
            or (snap_stype is not None and str(snap_stype) != "industry")
        ):
            members_status = "missing"
            members_is_single = False
        elif members_status == "multiple_observed_at_groups" or len(observed_groups) > 1:
            members_status = "multiple_observed_at_groups"
            members_is_single = False
            integrity_issues.append("multiple_observed_at_groups")
            formal_exclusions.append("multiple_observed_at_groups")
        elif members_is_single and members_status == "ok":
            if members_available_at_dt is None or members_available_at_dt > known_dt:
                integrity_issues.append("members_after_known_at")
                formal_exclusions.append("members_after_known_at")
                members_is_single = False
            else:
                raw_m = industry_members_snapshot.get("members_by_sector") or {}
                if isinstance(raw_m, Mapping):
                    for sid, codes in raw_m.items():
                        sid_s = str(sid).strip()
                        if not sid_s:
                            continue
                        norm_codes = tuple(sorted({str(c).strip() for c in (codes or ()) if str(c).strip()}))
                        if norm_codes:
                            members_by_sector[sid_s] = norm_codes
                if not members_by_sector:
                    members_status = "missing"
                    members_is_single = False
                else:
                    members_digest = compute_members_digest(members_by_sector)
                    snap_digest = industry_members_snapshot.get("members_digest")
                    if snap_digest is not None and str(snap_digest) != members_digest:
                        integrity_issues.append("members_digest_inconsistent")
                        formal_exclusions.append("members_digest_inconsistent")

    if not members_is_single and "multiple_observed_at_groups" not in integrity_issues and "members_after_known_at" not in integrity_issues:
        integrity_issues.append("missing_pit_members")
        formal_exclusions.append("missing_pit_members")

    # Three-way members digest verification (original VP watch, M4 close capital, resonance)
    if members_digest is not None:
        if vp_watch_members_digest is not None and vp_watch_members_digest != members_digest:
            integrity_issues.append("vp_watch_members_digest_mismatch")
            formal_exclusions.append("vp_watch_members_digest_mismatch")
        if m4_members_digest is not None and m4_members_digest != members_digest:
            integrity_issues.append("m4_members_digest_mismatch")
            formal_exclusions.append("m4_members_digest_mismatch")

    # 4. Validate same-source, same-day close industry capital rows (available_at <= known_at)
    capital_by_sector: dict[str, dict[str, Any]] = {}
    valid_capital_rows: list[dict[str, Any]] = []
    capital_avail_dts: list[datetime] = []
    capital_fetched_dts: list[datetime] = []
    duplicate_capital_sector = False

    for raw_cap in capital_rows or ():
        if not isinstance(raw_cap, Mapping):
            continue
        if str(raw_cap.get("source") or "") != str(source):
            continue
        if str(raw_cap.get("sector_type") or "") != "industry":
            continue
        if _parse_date(raw_cap.get("trade_date")) != trade_date:
            continue
        if str(raw_cap.get("status") or "") != "final":
            continue
        if str(raw_cap.get("pit_status") or "") != "pit_exact":
            continue
        avail_dt = _parse_dt(raw_cap.get("available_at"))
        if avail_dt is None or avail_dt > known_dt:
            continue
        sid = str(raw_cap.get("sector_id") or "").strip()
        if not sid:
            continue
        if sid in capital_by_sector:
            duplicate_capital_sector = True
            continue
        cap_copy = dict(raw_cap)
        capital_by_sector[sid] = cap_copy
        valid_capital_rows.append(cap_copy)
        capital_avail_dts.append(avail_dt)
        f_dt = _parse_dt(raw_cap.get("fetched_at"))
        if f_dt is not None:
            capital_fetched_dts.append(f_dt)

    if duplicate_capital_sector:
        integrity_issues.append("duplicate_capital_sector")
        formal_exclusions.append("duplicate_capital_sector")

    if not valid_capital_rows:
        integrity_issues.append("missing_sector_capital_batch")
        formal_exclusions.append("missing_sector_capital_batch")
    elif members_is_single and members_by_sector:
        # Cross-check member_count and sector universe against frozen pit_exact members
        count_mismatch = False
        set_mismatch = False
        for sid, cap_row in capital_by_sector.items():
            if sid not in members_by_sector:
                set_mismatch = True
                break
            mc = cap_row.get("member_count")
            if mc is not None and not isinstance(mc, bool) and int(mc) != len(members_by_sector[sid]):
                count_mismatch = True
                break
        if set_mismatch:
            integrity_issues.append("capital_members_set_mismatch")
            formal_exclusions.append("capital_members_set_mismatch")
        if count_mismatch:
            integrity_issues.append("capital_member_count_mismatch")
            formal_exclusions.append("capital_member_count_mismatch")

    capital_digest = compute_capital_digest(valid_capital_rows, source=source, trade_date=td_str)
    capital_available_at = max(capital_avail_dts).isoformat() if capital_avail_dts else None

    # 5. Validate same-source, same-day industry m4_role_v1 rows & guard against cross-batch mix
    candidate_role_by_sector: dict[str, dict[str, Any]] = {}
    candidate_role_rows: list[dict[str, Any]] = []
    duplicate_role_sector = False

    for raw_role in role_rows or ():
        if not isinstance(raw_role, Mapping):
            continue
        if str(raw_role.get("source") or "") != str(source):
            continue
        if str(raw_role.get("sector_type") or "") != "industry":
            continue
        if _parse_date(raw_role.get("trade_date")) != trade_date:
            continue
        if str(raw_role.get("model_version") or "") != VP_RESONANCE_ROLE_MODEL_VERSION:
            continue
        r_avail = _parse_dt(raw_role.get("available_at"))
        if r_avail is None or r_avail > known_dt:
            continue
        sid = str(raw_role.get("sector_id") or "").strip()
        if not sid:
            continue
        if sid in candidate_role_by_sector:
            duplicate_role_sector = True
            continue
        r_copy = dict(raw_role)
        candidate_role_by_sector[sid] = r_copy
        candidate_role_rows.append(r_copy)

    if duplicate_role_sector:
        integrity_issues.append("duplicate_role_sector")
        formal_exclusions.append("duplicate_role_sector")

    # Cross-batch detection: if capital was recomputed AFTER role was computed (or batch tokens mismatch),
    # forbid joining stale roles and degrade to preview-only.
    role_by_sector: dict[str, dict[str, Any]] = {}
    valid_role_rows: list[dict[str, Any]] = []
    role_batch_status = "missing"
    role_available_at: str | None = None
    role_digest: str | None = None

    if candidate_role_rows:
        cross_batch = False
        if valid_capital_rows:
            max_cap_fetch = max(capital_fetched_dts) if capital_fetched_dts else None
            role_comp_dts = [
                dt for dt in (_parse_dt(r.get("computed_at")) for r in candidate_role_rows) if dt is not None
            ]
            min_role_comp = min(role_comp_dts) if role_comp_dts else None
            if max_cap_fetch is not None and min_role_comp is not None and max_cap_fetch > min_role_comp:
                cross_batch = True

            if not cross_batch:
                for sid, r_row in candidate_role_by_sector.items():
                    c_row = capital_by_sector.get(sid)
                    if c_row is None:
                        continue
                    c_fetch = _parse_dt(c_row.get("fetched_at"))
                    r_comp = _parse_dt(r_row.get("computed_at"))
                    if c_fetch is not None and r_comp is not None and c_fetch > r_comp:
                        cross_batch = True
                        break
                    c_avail = _parse_dt(c_row.get("available_at"))
                    r_avail = _parse_dt(r_row.get("available_at"))
                    if c_avail is not None and r_avail is not None and c_avail > r_avail:
                        cross_batch = True
                        break
                    c_token = c_row.get("batch_id") or c_row.get("capital_batch_id")
                    r_token = r_row.get("batch_id") or r_row.get("capital_batch_id")
                    if c_token is not None and r_token is not None and str(c_token) != str(r_token):
                        cross_batch = True
                        break
                    r_cap_digest = r_row.get("capital_digest")
                    if r_cap_digest is not None and capital_digest is not None and str(r_cap_digest) != capital_digest:
                        cross_batch = True
                        break

        if cross_batch:
            role_batch_status = "cross_batch_mismatch"
            integrity_issues.append("role_capital_cross_batch")
            formal_exclusions.append("role_capital_cross_batch")
            # Do NOT join stale roles!
            role_by_sector = {}
            valid_role_rows = []
            role_digest = None
            role_available_at = None
        else:
            role_batch_status = "ok"
            role_by_sector = candidate_role_by_sector
            valid_role_rows = candidate_role_rows
            role_digest = compute_role_digest(
                valid_role_rows,
                source=source,
                trade_date=td_str,
                model_version=VP_RESONANCE_ROLE_MODEL_VERSION,
            )
            r_avail_dts = [
                dt for dt in (_parse_dt(r.get("available_at")) for r in valid_role_rows) if dt is not None
            ]
            role_available_at = max(r_avail_dts).isoformat() if r_avail_dts else None

    # 6. Build stock -> industry mapping ONLY when single complete pit_exact group is verified
    stock_to_industries: dict[str, list[str]] = {}
    if members_is_single and members_by_sector:
        for sid in sorted(members_by_sector.keys()):
            for code in members_by_sector[sid]:
                stock_to_industries.setdefault(code, []).append(sid)

    # 7. Evaluate every deduplicated original watchlist item (preserve original order, no backfill)
    rows_out: list[dict[str, Any]] = []
    selected_rows: list[dict[str, Any]] = []
    next_new_rank = 1

    zero_inflow_count = 0
    negative_inflow_count = 0
    unknown_count = 0
    low_coverage_count = 0
    positive_before_coverage_count = 0
    positive_filtered_by_coverage_count = 0

    for idx, item in enumerate(orig_items, 1):
        code = str(item.get("stock_code") or "").strip()
        name = str(item.get("stock_name") or code)
        orig_rank = int(item.get("rank") or idx)
        pat_key = str(item.get("pattern_key") or "")
        pat_label = str(item.get("pattern_label") or pat_key)
        orig_score = _finite_float(item.get("score"))

        sector_id: str | None = None
        sector_name: str | None = None
        mna_yuan: float | None = None
        mna_wan: float | None = None
        cap_cov: float | None = None
        role_val: str | None = None
        role_label = "未知"
        raw_cap_out: dict[str, Any] | None = None
        raw_role_out: dict[str, Any] | None = None

        decision = "undeterminable"
        selected = False
        reason_code = "missing_industry_mapping"
        reason = "缺少有效行业映射"

        if not members_is_single:
            if "multiple_observed_at_groups" in integrity_issues:
                reason_code = "multiple_observed_at_groups"
                reason = "当日行业快照存在多个 observed_at 组，禁止逐股拼接"
            elif "members_after_known_at" in integrity_issues:
                reason_code = "members_after_known_at"
                reason = "行业快照晚于信息截止时间 known_at"
            else:
                reason_code = "missing_pit_members"
                reason = "缺少当日完整 pit_exact 行业成分快照"
            unknown_count += 1
        else:
            sids = stock_to_industries.get(code) or []
            if len(sids) == 0:
                reason_code = "missing_industry_mapping"
                reason = "当日 pit_exact 行业快照缺少该股映射"
                unknown_count += 1
            elif len(sids) > 1:
                reason_code = "multiple_industry_mappings"
                reason = f"映射多个行业（{','.join(sids)}），不符合唯一行业映射要求"
                unknown_count += 1
            else:
                sector_id = sids[0]
                cap_row = capital_by_sector.get(sector_id)
                role_row = role_by_sector.get(sector_id) if role_batch_status == "ok" else None
                sector_name = (
                    sector_names.get(sector_id)
                    or (str(cap_row.get("sector_name")) if cap_row and cap_row.get("sector_name") else None)
                    or str(item.get("industry_raw_name") or item.get("industry_name") or sector_id)
                )
                if role_row is not None:
                    role_val = str(role_row.get("role")) if role_row.get("role") is not None else None
                    role_label = str(role_row.get("role_label") or role_val or "未知")
                    raw_role_out = _sanitize_json_value(
                        {
                            "sector_id": sector_id,
                            "model_version": role_row.get("model_version"),
                            "role": role_val,
                            "role_label": role_label,
                            "data_status": role_row.get("data_status"),
                            "computed_at": _dt_iso(role_row.get("computed_at")),
                            "available_at": _dt_iso(role_row.get("available_at")),
                        }
                    )

                if cap_row is None:
                    reason_code = "missing_sector_capital"
                    reason = f"行业 {sector_name}({sector_id}) 缺少同批当日收盘资金数据"
                    unknown_count += 1
                else:
                    mna_yuan = _finite_float(cap_row.get("main_net_amount"))
                    cap_cov = _finite_float(cap_row.get("capital_coverage"))
                    mna_wan = round(mna_yuan / 1e4, 2) if mna_yuan is not None else None
                    raw_cap_out = _sanitize_json_value(
                        {
                            "sector_id": sector_id,
                            "sector_name": cap_row.get("sector_name"),
                            "member_count": cap_row.get("member_count"),
                            "capital_valid_count": cap_row.get("capital_valid_count"),
                            "capital_coverage": cap_cov,
                            "main_net_amount": mna_yuan,
                            "net_inflow_ratio": _finite_float(cap_row.get("net_inflow_ratio")),
                            "pit_status": cap_row.get("pit_status"),
                            "status": cap_row.get("status"),
                            "fetched_at": _dt_iso(cap_row.get("fetched_at")),
                            "available_at": _dt_iso(cap_row.get("available_at")),
                        }
                    )
                    if mna_yuan is not None and mna_yuan > 0.0:
                        positive_before_coverage_count += 1

                    if mna_yuan is None:
                        reason_code = "invalid_main_net_amount"
                        reason = f"行业 {sector_name} 主力净流入缺失或非有限值"
                        unknown_count += 1
                    elif cap_cov is None:
                        reason_code = "invalid_capital_coverage"
                        reason = f"行业 {sector_name} 资金覆盖率缺失或非有限值"
                        unknown_count += 1
                    elif cap_cov < float(min_capital_coverage):
                        reason_code = "low_capital_coverage"
                        reason = (
                            f"行业 {sector_name} 资金覆盖率 {cap_cov * 100:.2f}% "
                            f"< {float(min_capital_coverage) * 100:.0f}%，无法判定"
                        )
                        low_coverage_count += 1
                        if mna_yuan > 0.0:
                            positive_filtered_by_coverage_count += 1
                        unknown_count += 1
                    elif mna_yuan > 0.0:
                        decision = "selected"
                        selected = True
                        reason_code = "selected_positive_inflow"
                        reason = f"行业主力净流入为正（+{mna_wan:,.2f}万元，覆盖率{cap_cov * 100:.1f}%）"
                    elif mna_yuan == 0.0:
                        decision = "rejected"
                        selected = False
                        reason_code = "zero_main_net_amount"
                        reason = f"行业主力净流入为零（0.00万元，覆盖率{cap_cov * 100:.1f}%），未入选"
                        zero_inflow_count += 1
                    else:
                        decision = "rejected"
                        selected = False
                        reason_code = "negative_main_net_amount"
                        reason = f"行业主力净流入为负（{mna_wan:,.2f}万元，覆盖率{cap_cov * 100:.1f}%），未入选"
                        negative_inflow_count += 1

        new_rank: int | None = None
        if selected:
            new_rank = next_new_rank
            next_new_rank += 1

        row_dict = {
            "orig_rank": orig_rank,
            "new_rank": new_rank,
            "stock_code": code,
            "stock_name": name,
            "pattern_key": pat_key,
            "pattern_label": pat_label,
            "orig_score": round(orig_score, 4) if orig_score is not None else None,
            "pct_change": _finite_float(item.get("pct_change")),
            "sector_id": sector_id,
            "sector_name": sector_name or "未知",
            "main_net_amount_yuan": round(mna_yuan, 2) if mna_yuan is not None else None,
            "main_net_amount_wan": mna_wan,
            "capital_coverage": round(cap_cov, 6) if cap_cov is not None else None,
            "role": role_val,
            "role_label": role_label,
            "selected": selected,
            "decision": decision,
            "reason_code": reason_code,
            "reason": reason,
            "raw_item": _sanitize_json_value(item),
            "raw_capital": raw_cap_out,
            "raw_role": raw_role_out,
        }
        rows_out.append(row_dict)
        if selected:
            selected_rows.append(row_dict)

    orig_count = len(rows_out)
    selected_count = len(selected_rows)
    rejected_count = zero_inflow_count + negative_inflow_count
    is_empty_baseline = orig_count == 0
    if unknown_count > 0:
        formal_exclusions.append("partial_unknown_rows")

    # Deduplicate exclusion reasons preserving order
    formal_exclusions = list(dict.fromkeys(formal_exclusions))
    integrity_issues = list(dict.fromkeys(integrity_issues))
    formal_eligible = len(formal_exclusions) == 0

    # Determine explicit UI status
    if validation_status == "warn":
        status = "preview_warn"
        status_reason = "当日总校验为告警（warn），共振榜仅预览展示，不计入正式对照统计。"
    elif validation_status == "block":
        status = "insufficient_data"
        status_reason = "当日总校验阻断（block），共振榜不可用。"
    elif (
        "missing_pit_members" in integrity_issues
        or "missing_sector_capital_batch" in integrity_issues
        or (orig_count > 0 and unknown_count == orig_count and "multiple_observed_at_groups" not in integrity_issues)
    ):
        status = "insufficient_data"
        status_reason = "缺少同批当日收盘 pit_exact 行业映射或行业资金数据，数据不足无法判定。"
    elif not formal_eligible:
        status = "preview_only"
        issue_labels = {
            "multiple_observed_at_groups": "存在多个可见 observed_at 行业快照组（禁止逐股拼接）",
            "members_after_known_at": "行业快照晚于信息截止时间 known_at",
            "vp_watch_members_digest_mismatch": "原榜行业快照与共振快照摘要不一致",
            "m4_members_digest_mismatch": "M4 资金行业快照与共振快照摘要不一致",
            "capital_member_count_mismatch": "行业资金成分数与冻结 pit_exact 快照不一致",
            "capital_members_set_mismatch": "行业资金板块集合与冻结 pit_exact 快照不一致",
            "role_capital_cross_batch": "行业资金已重算而角色未同批重算（禁止串批）",
            "partial_unknown_rows": f"存在 {unknown_count} 只无法判定标的，整日退出正式对照",
            "historical_replay_only": "历史库回读仅展示，不新建正式样本",
        }
        parts = [issue_labels.get(code, code) for code in formal_exclusions]
        status_reason = "仅预览（不计入正式对照）：" + "；".join(parts)
    elif is_empty_baseline:
        status = "empty_baseline"
        status_reason = "当日原量价形态观察榜为空，已记录空日。"
    elif selected_count == 0:
        status = "no_hit"
        status_reason = (
            f"原榜 {orig_count} 只均已完成行业资金判定，今日无满足「主力净流入 > 0 且覆盖率 ≥ "
            f"{float(min_capital_coverage) * 100:.0f}%」的共振标的（允许空榜，不补位）。"
        )
    else:
        status = "ready"
        status_reason = (
            f"原榜 {orig_count} 只中命中 {selected_count} 只（保留率 {selected_count / orig_count * 100:.1f}%），"
            "已通过同批收盘快照核验。"
        )

    counts = {
        "orig_count": orig_count,
        "selected_count": selected_count,
        "rejected_count": rejected_count,
        "zero_inflow_count": zero_inflow_count,
        "negative_inflow_count": negative_inflow_count,
        "unknown_count": unknown_count,
        "low_coverage_count": low_coverage_count,
        "positive_before_coverage_count": positive_before_coverage_count,
        "positive_filtered_by_coverage_count": positive_filtered_by_coverage_count,
        "retention_rate": round(selected_count / orig_count, 4) if orig_count > 0 else None,
        "is_empty_baseline": is_empty_baseline,
    }

    payload = {
        "schema_version": VP_RESONANCE_SCHEMA_VERSION,
        "rule_version": VP_RESONANCE_RULE_VERSION,
        "baseline_version": VP_RESONANCE_BASELINE_VERSION,
        "role_model_version": VP_RESONANCE_ROLE_MODEL_VERSION,
        "source": str(source),
        "trade_date": td_str,
        "report_status": "close",
        "status": status,
        "status_reason": status_reason,
        "formal_eligible": formal_eligible,
        "formal_exclusion_reasons": formal_exclusions,
        "exclusion_category": None if formal_eligible else _classify_exclusion_category(formal_exclusions),
        "main_net_amount_unit": "yuan",
        "display_amount_unit": "wan_yuan",
        "min_capital_coverage": float(min_capital_coverage),
        "max_items": int(max_items),
        "watch_fingerprint": watch_fp,
        "batch": {
            "known_at": known_dt.isoformat(),
            "runner_batch_path": str(runner_batch_path) if runner_batch_path else None,
            "members_status": members_status,
            "members_observed_at": members_observed_at,
            "members_observed_at_groups": observed_groups,
            "members_available_at": members_available_at_dt.isoformat() if members_available_at_dt else None,
            "members_digest": members_digest,
            "vp_watch_members_digest": vp_watch_members_digest,
            "m4_members_digest": m4_members_digest,
            "capital_available_at": capital_available_at,
            "capital_digest": capital_digest,
            "role_available_at": role_available_at,
            "role_digest": role_digest,
            "role_batch_status": role_batch_status,
            "integrity_issues": integrity_issues,
        },
        "counts": counts,
        "items": rows_out,
        "selected_items": selected_rows,
        "review": _sanitize_json_value(review) if review is not None else None,
        "research_note": (
            "研究观察指标：仅对原榜 baseline_v1 子集按当日收盘行业主力净流入 > 0 且资金覆盖率 ≥ 80% 过滤，"
            "保留原名次顺序且不补位；行业主力净流入由原始元换算为万元展示；不构成投资建议，任何结果均不自动替换原榜。"
        ),
    }
    if isinstance(watch_payload.get("c_enabled"), bool):
        payload["c_enabled"] = watch_payload["c_enabled"]
    payload["content_digest"] = compute_resonance_content_digest(payload)
    return payload


# ---------------------------------------------------------------------------
# P2: Pure Outcome Classification, Equal-Budget Portfolio, Paired Bootstrap & Gates
# ---------------------------------------------------------------------------


def classify_simulated_trade(sim_result: Mapping[str, Any]) -> tuple[str, bool]:
    """Classify simulate_trade output into (outcome_state, is_final).

    States:
    - 'immature' (is_final=False): scheduled T+hold_days has not yet arrived
    - 'delayed_open' (is_final=False): filled, past T+hold_days, still waiting for sellable open
    - 'unenterable' (is_final=True): T+1 open limit-up or suspended
    - 'data_anomaly' (is_final=True): missing bar, adjustment continuity break, or invalid price
    - 'closed' (is_final=True): filled and cleanly exited (including completed delayed exit)
    """
    entry_status = str(sim_result.get("entry_status") or "")
    if entry_status == "immature":
        return "immature", False
    if entry_status in ("skipped_limit_up", "skipped_suspended"):
        return "unenterable", True
    if entry_status in ("skipped_missing_bar", "skipped_continuity_error", "cross_boundary_excluded"):
        return "data_anomaly", True
    if entry_status == "filled":
        if bool(sim_result.get("is_open_at_end")):
            return "delayed_open", False
        if (not bool(sim_result.get("continuity_ok", True))) or bool(sim_result.get("data_missing_flag", False)):
            return "data_anomaly", True
        if _finite_float(sim_result.get("gross_return")) is None:
            return "data_anomaly", True
        return "closed", True
    return "data_anomaly", True


def _extract_outcome_net_return(outcome: Mapping[str, Any], cost_bps: float) -> float | None:
    bps_int = int(round(cost_bps))
    col = f"net_return_{bps_int}bps"
    if col in outcome and outcome.get(col) is not None:
        return _finite_float(outcome.get(col))
    net_map = outcome.get("net_returns")
    if isinstance(net_map, Mapping):
        key = f"{bps_int}bps"
        if key in net_map and net_map.get(key) is not None:
            return _finite_float(net_map.get(key))
    gross = _finite_float(outcome.get("gross_return"))
    if gross is None:
        return None
    return gross - float(cost_bps) / 10000.0


def _payoff_ratio_from_returns(returns: Sequence[float]) -> float | None:
    wins = [r for r in returns if r > ZERO_RETURN_EPS]
    losses = [r for r in returns if r < -ZERO_RETURN_EPS]
    if not wins or not losses:
        return None
    avg_win = sum(wins) / len(wins)
    avg_loss = sum(losses) / len(losses)
    if abs(avg_loss) <= ZERO_RETURN_EPS:
        return None
    return avg_win / abs(avg_loss)


def _percentile(sorted_vals: Sequence[float], q: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = (len(sorted_vals) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_vals[lo])
    frac = pos - lo
    return float(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac)


def _outcome_to_payoff_trade(outcome: Mapping[str, Any]) -> dict[str, Any]:
    """Convert a vp_resonance_outcome record to the shape expected by compute_payoff_metrics."""
    state = str(outcome.get("outcome_state") or "")
    gross = _finite_float(outcome.get("gross_return"))
    net_returns: dict[str, float | None] = {}
    for bps in VP_RESONANCE_COST_BPS_GRID:
        key = f"{int(round(bps))}bps"
        net_returns[key] = _extract_outcome_net_return(outcome, bps)

    # Ensure data_anomaly outcomes do not enter closed payoff metrics
    if state == "closed":
        entry_status = "filled"
        is_open = False
    elif state == "delayed_open":
        entry_status = "filled"
        is_open = True
    elif state == "immature":
        entry_status = "immature"
        is_open = False
    elif state == "unenterable":
        entry_status = str(outcome.get("entry_status") or "skipped_unenterable")
        if entry_status == "filled":
            entry_status = "skipped_unenterable"
        is_open = False
    else:
        entry_status = str(outcome.get("entry_status") or "data_anomaly")
        if entry_status == "filled":
            entry_status = "data_anomaly"
        is_open = False

    return {
        "trade_date": str(outcome.get("trade_date") or ""),
        "stock_code": str(outcome.get("stock_code") or ""),
        "entry_status": entry_status,
        "is_open_at_end": is_open,
        "unrealized_return": _finite_float(outcome.get("unrealized_return")),
        "data_missing_flag": bool(outcome.get("data_missing_flag")) or state == "data_anomaly",
        "delayed_exit_days": int(outcome.get("delayed_exit_days") or 0),
        "gross_return": gross if state == "closed" else None,
        "net_returns": net_returns if state == "closed" else {f"{int(b)}bps": None for b in VP_RESONANCE_COST_BPS_GRID},
        "mfe": _finite_float(outcome.get("mfe")),
        "mae": _finite_float(outcome.get("mae")),
    }


def compute_daily_equal_budget_series(
    ordered_mature_dates: Sequence[str],
    runs_by_date: Mapping[str, Mapping[str, Any]],
    outcomes_by_date: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    cost_bps: float = VP_RESONANCE_PRIMARY_COST_BPS,
    hold_days: int = VP_RESONANCE_PRIMARY_HORIZON,
) -> dict[str, Any]:
    """Compute equal-budget daily signal portfolio returns across the fixed mature date set.

    Each original watchlist slot on day d gets equal budget weight 1 / orig_count_d.
    Filtered-out and unenterable slots stay in cash (0% return).
    Empty-baseline, empty-resonance, and all-unenterable days remain in the date set with 0.0.
    """
    daily_rows: list[dict[str, Any]] = []
    daily_map: dict[str, dict[str, Any]] = {}

    for d_str in ordered_mature_dates:
        run_info = runs_by_date.get(d_str) or {}
        orig_count = int(run_info.get("orig_count") or 0)
        day_outcomes = list(outcomes_by_date.get(d_str) or ())

        base_closed: list[float] = []
        res_closed: list[float] = []
        max_hold = int(hold_days)

        for out in day_outcomes:
            if str(out.get("outcome_state") or "") != "closed":
                continue
            ret = _extract_outcome_net_return(out, cost_bps)
            if ret is None:
                continue
            base_closed.append(ret)
            if bool(out.get("selected")):
                res_closed.append(ret)
            h_act = out.get("hold_days_actual")
            if h_act is not None and not isinstance(h_act, bool):
                max_hold = max(max_hold, int(h_act))

        if orig_count > 0:
            base_port = sum(base_closed) / orig_count
            res_port = sum(res_closed) / orig_count
        else:
            base_port = 0.0
            res_port = 0.0
        diff = res_port - base_port

        rec = {
            "trade_date": d_str,
            "orig_count": orig_count,
            "selected_count": int(run_info.get("selected_count") or 0),
            "baseline_closed_count": len(base_closed),
            "resonance_closed_count": len(res_closed),
            "baseline_closed_returns": base_closed,
            "resonance_closed_returns": res_closed,
            "baseline_daily_return": round(base_port, 6),
            "resonance_daily_return": round(res_port, 6),
            "daily_diff": round(diff, 6),
            "baseline_daily_return_raw": base_port,
            "resonance_daily_return_raw": res_port,
            "daily_diff_raw": diff,
            "max_hold_days_actual": max_hold,
        }
        daily_rows.append(rec)
        daily_map[d_str] = rec

    n_days = len(daily_rows)
    base_mean = (sum(r["baseline_daily_return_raw"] for r in daily_rows) / n_days) if n_days > 0 else None
    res_mean = (sum(r["resonance_daily_return_raw"] for r in daily_rows) / n_days) if n_days > 0 else None
    diff_mean = (res_mean - base_mean) if (res_mean is not None and base_mean is not None) else None

    return {
        "cost_bps": float(cost_bps),
        "mature_days": n_days,
        "baseline_traded_days": sum(1 for r in daily_rows if r["baseline_closed_count"] > 0),
        "resonance_traded_days": sum(1 for r in daily_rows if r["resonance_closed_count"] > 0),
        "baseline_empty_or_cash_days": sum(1 for r in daily_rows if r["baseline_closed_count"] == 0),
        "resonance_empty_or_cash_days": sum(1 for r in daily_rows if r["resonance_closed_count"] == 0),
        "baseline_mean_daily_return": round(base_mean, 6) if base_mean is not None else None,
        "resonance_mean_daily_return": round(res_mean, 6) if res_mean is not None else None,
        "mean_daily_diff": round(diff_mean, 6) if diff_mean is not None else None,
        "daily_series": [
            {
                "trade_date": r["trade_date"],
                "orig_count": r["orig_count"],
                "selected_count": r["selected_count"],
                "baseline_closed_count": r["baseline_closed_count"],
                "resonance_closed_count": r["resonance_closed_count"],
                "baseline_daily_return": r["baseline_daily_return"],
                "resonance_daily_return": r["resonance_daily_return"],
                "daily_diff": r["daily_diff"],
            }
            for r in daily_rows
        ],
        "_daily_map": daily_map,
    }


def paired_block_bootstrap_resonance(
    ordered_mature_dates: Sequence[str],
    daily_map: Mapping[str, Mapping[str, Any]],
    *,
    hold_days: int = VP_RESONANCE_PRIMARY_HORIZON,
    cost_bps: float = VP_RESONANCE_PRIMARY_COST_BPS,
    n_resamples: int = VP_RESONANCE_BOOTSTRAP_RESAMPLES,
    seed: int = VP_RESONANCE_BOOTSTRAP_SEED,
    min_valid_ratio: float = VP_RESONANCE_MIN_VALID_RESAMPLE_RATIO,
) -> dict[str, Any]:
    """Paired contiguous moving-block bootstrap on the fixed mature signal-date set.

    Rules:
    - Fixed seed 42, 2000 resamples by default.
    - Block length covers the longest actual holding period across mature days.
    - Retains empty/cash days (counted as 0 in equal-budget portfolio).
    - Requires >= 2 complete blocks (n_days >= 2 * block_size); otherwise CI is unestimable.
    - Resamples where either group's payoff ratio is undefined are counted in the n_resamples
      denominator and excluded from valid draws; valid ratio < 95% -> payoff ratio CI unestimable.
    """
    dates = list(ordered_mature_dates)
    n_days = len(dates)

    max_actual_hold = max(
        [max(1, int(hold_days))]
        + [int(daily_map[d].get("max_hold_days_actual") or hold_days) for d in dates if d in daily_map]
    )
    block_size = max(1, max_actual_hold)

    base_all = [r for d in dates for r in (daily_map[d].get("baseline_closed_returns") or ())]
    res_all = [r for d in dates for r in (daily_map[d].get("resonance_closed_returns") or ())]
    base_pr = _payoff_ratio_from_returns(base_all)
    res_pr = _payoff_ratio_from_returns(res_all)
    point_dpr = (res_pr - base_pr) if (res_pr is not None and base_pr is not None) else None

    if n_days > 0:
        base_eb = sum(float(daily_map[d]["baseline_daily_return_raw"]) for d in dates) / n_days
        res_eb = sum(float(daily_map[d]["resonance_daily_return_raw"]) for d in dates) / n_days
        point_deb: float | None = res_eb - base_eb
    else:
        point_deb = None

    complete_blocks = (n_days // block_size) if block_size > 0 else 0
    if n_days == 0 or complete_blocks < 2:
        return {
            "cost_bps": float(cost_bps),
            "n_dates": n_days,
            "block_size": block_size,
            "complete_blocks": complete_blocks,
            "n_resamples": int(n_resamples),
            "seed": int(seed),
            "valid_pr_draws": 0,
            "invalid_pr_draws": int(n_resamples) if n_days > 0 else 0,
            "valid_pr_ratio": 0.0,
            "valid_eb_draws": 0,
            "delta_payoff_ratio": round(point_dpr, 4) if point_dpr is not None else None,
            "delta_payoff_ratio_ci95": [None, None],
            "delta_equal_budget_return": round(point_deb, 6) if point_deb is not None else None,
            "delta_equal_budget_return_ci95": [None, None],
            "payoff_ratio_ci_estimable": False,
            "equal_budget_ci_estimable": False,
            "ci_estimable": False,
            "unestimable_reason": "insufficient_complete_blocks",
            "both_lower_bounds_positive": False,
        }

    max_start = n_days - block_size
    n_blocks = max(1, math.ceil(n_days / block_size))
    rng = random.Random(int(seed))

    dpr_draws: list[float] = []
    deb_draws: list[float] = []
    invalid_pr_draws = 0

    for _ in range(int(n_resamples)):
        sampled: list[str] = []
        for _b in range(n_blocks):
            start = rng.randint(0, max_start) if max_start > 0 else 0
            sampled.extend(dates[start : start + block_size])
        sampled = sampled[:n_days]

        b_rets = [r for d in sampled for r in (daily_map[d].get("baseline_closed_returns") or ())]
        r_rets = [r for d in sampled for r in (daily_map[d].get("resonance_closed_returns") or ())]
        b_pr = _payoff_ratio_from_returns(b_rets)
        r_pr = _payoff_ratio_from_returns(r_rets)
        if b_pr is not None and r_pr is not None:
            dpr_draws.append(r_pr - b_pr)
        else:
            invalid_pr_draws += 1

        b_eb_draw = sum(float(daily_map[d]["baseline_daily_return_raw"]) for d in sampled) / n_days
        r_eb_draw = sum(float(daily_map[d]["resonance_daily_return_raw"]) for d in sampled) / n_days
        deb_draws.append(r_eb_draw - b_eb_draw)

    valid_pr_draws = len(dpr_draws)
    valid_pr_ratio = valid_pr_draws / float(n_resamples) if n_resamples > 0 else 0.0
    valid_eb_draws = len(deb_draws)
    valid_eb_ratio = valid_eb_draws / float(n_resamples) if n_resamples > 0 else 0.0

    # Exact ratio check avoiding binary float edge errors at 0.95 (e.g., 1900/2000 = 0.95 passes, 1899/2000 fails)
    pr_ratio_ok = valid_pr_draws > 0 and (valid_pr_ratio >= float(min_valid_ratio) - 1e-12)
    eb_ratio_ok = valid_eb_draws > 0 and (valid_eb_ratio >= float(min_valid_ratio) - 1e-12)

    dpr_lo: float | None = None
    dpr_hi: float | None = None
    if pr_ratio_ok:
        dpr_draws.sort()
        dpr_lo = _percentile(dpr_draws, 0.025)
        dpr_hi = _percentile(dpr_draws, 0.975)

    deb_lo: float | None = None
    deb_hi: float | None = None
    if eb_ratio_ok:
        deb_draws.sort()
        deb_lo = _percentile(deb_draws, 0.025)
        deb_hi = _percentile(deb_draws, 0.975)

    ci_estimable = bool(pr_ratio_ok and eb_ratio_ok and dpr_lo is not None and deb_lo is not None)
    unestimable_reason: str | None = None
    if not pr_ratio_ok:
        unestimable_reason = "insufficient_valid_resamples"
    elif not eb_ratio_ok:
        unestimable_reason = "insufficient_valid_eb_resamples"

    return {
        "cost_bps": float(cost_bps),
        "n_dates": n_days,
        "block_size": block_size,
        "complete_blocks": complete_blocks,
        "n_resamples": int(n_resamples),
        "seed": int(seed),
        "valid_pr_draws": valid_pr_draws,
        "invalid_pr_draws": invalid_pr_draws,
        "valid_pr_ratio": round(valid_pr_ratio, 6),
        "valid_eb_draws": valid_eb_draws,
        "delta_payoff_ratio": round(point_dpr, 4) if point_dpr is not None else None,
        "delta_payoff_ratio_ci95": [
            round(dpr_lo, 4) if dpr_lo is not None else None,
            round(dpr_hi, 4) if dpr_hi is not None else None,
        ],
        "delta_equal_budget_return": round(point_deb, 6) if point_deb is not None else None,
        "delta_equal_budget_return_ci95": [
            round(deb_lo, 6) if deb_lo is not None else None,
            round(deb_hi, 6) if deb_hi is not None else None,
        ],
        "payoff_ratio_ci_estimable": pr_ratio_ok,
        "equal_budget_ci_estimable": eb_ratio_ok,
        "ci_estimable": ci_estimable,
        "unestimable_reason": unestimable_reason,
        "both_lower_bounds_positive": bool(
            ci_estimable and dpr_lo is not None and dpr_lo > 0.0 and deb_lo is not None and deb_lo > 0.0
        ),
    }


def evaluate_resonance_gates(
    *,
    primary_horizon_summary: Mapping[str, Any],
    min_signal_days: int = VP_RESONANCE_MIN_SIGNAL_DAYS,
    min_resonance_trades: int = VP_RESONANCE_MIN_RESONANCE_TRADES,
    min_resonance_wins: int = VP_RESONANCE_MIN_RESONANCE_WINS,
    min_resonance_losses: int = VP_RESONANCE_MIN_RESONANCE_LOSSES,
) -> dict[str, Any]:
    """Evaluate sample sufficiency and manual-review admission gates on primary T+5 @ 20bps."""
    cost_key = f"{int(round(VP_RESONANCE_PRIMARY_COST_BPS))}bps"
    by_cost = (primary_horizon_summary.get("by_cost") or {}).get(cost_key) or {}
    res_metrics = by_cost.get("resonance") or {}
    eb = by_cost.get("equal_budget") or {}
    boot = by_cost.get("bootstrap") or {}

    res_traded_days = int(eb.get("resonance_traded_days") or 0)
    res_trades = int(res_metrics.get("sample_count") or 0)
    res_wins = int(res_metrics.get("win_count") or 0)
    res_losses = int(res_metrics.get("loss_count") or 0)
    res_expectancy = _finite_float(res_metrics.get("net_expectancy"))

    checks = {
        "resonance_traded_signal_days": {
            "actual": res_traded_days,
            "required": int(min_signal_days),
            "passed": res_traded_days >= int(min_signal_days),
        },
        "resonance_trade_count": {
            "actual": res_trades,
            "required": int(min_resonance_trades),
            "passed": res_trades >= int(min_resonance_trades),
        },
        "resonance_win_count": {
            "actual": res_wins,
            "required": int(min_resonance_wins),
            "passed": res_wins >= int(min_resonance_wins),
        },
        "resonance_loss_count": {
            "actual": res_losses,
            "required": int(min_resonance_losses),
            "passed": res_losses >= int(min_resonance_losses),
        },
    }
    sample_sufficient = all(c["passed"] for c in checks.values())
    ci_estimable = bool(boot.get("ci_estimable"))
    dpr_ci = boot.get("delta_payoff_ratio_ci95") or [None, None]
    deb_ci = boot.get("delta_equal_budget_return_ci95") or [None, None]
    dpr_lo = _finite_float(dpr_ci[0]) if len(dpr_ci) >= 1 else None
    deb_lo = _finite_float(deb_ci[0]) if len(deb_ci) >= 1 else None

    stat_checks = {
        "ci_estimable": ci_estimable,
        "delta_payoff_ratio_ci95_lo_gt_0": bool(dpr_lo is not None and dpr_lo > 0.0),
        "delta_equal_budget_ci95_lo_gt_0": bool(deb_lo is not None and deb_lo > 0.0),
        "resonance_net_expectancy_gt_0": bool(res_expectancy is not None and res_expectancy > 0.0),
    }

    if not sample_sufficient:
        verdict = "observing_insufficient_sample"
        verdict_label = "样本积累中（继续观察）"
        ready_for_manual_review = False
    elif not ci_estimable:
        verdict = "unestimable"
        verdict_label = "区间不可估（继续观察）"
        ready_for_manual_review = False
    elif all(stat_checks.values()):
        verdict = "manual_review"
        verdict_label = "满足门槛，可进入人工复核（不自动替换原榜）"
        ready_for_manual_review = True
    else:
        verdict = "continue_observing"
        verdict_label = "未达人工复核门槛（继续观察）"
        ready_for_manual_review = False

    return {
        "primary_horizon": VP_RESONANCE_PRIMARY_HORIZON,
        "primary_cost_bps": VP_RESONANCE_PRIMARY_COST_BPS,
        "sample_sufficient": sample_sufficient,
        "sample_checks": checks,
        "statistical_checks": stat_checks,
        "verdict": verdict,
        "verdict_label": verdict_label,
        "ready_for_manual_review": ready_for_manual_review,
        "auto_replace_allowed": False,
    }


def evaluate_resonance_review_from_records(
    *,
    source: str,
    rule_version: str,
    as_of: date,
    published_runs: Sequence[Mapping[str, Any]],
    outcomes_by_horizon: Mapping[int, Sequence[Mapping[str, Any]]],
    trading_days: Sequence[date] | None = None,
    exclusion_counts: Mapping[str, int] | None = None,
    cost_bps_grid: Sequence[float] = VP_RESONANCE_COST_BPS_GRID,
    n_resamples: int = VP_RESONANCE_BOOTSTRAP_RESAMPLES,
    seed: int = VP_RESONANCE_BOOTSTRAP_SEED,
    min_valid_ratio: float = VP_RESONANCE_MIN_VALID_RESAMPLE_RATIO,
    min_signal_days: int = VP_RESONANCE_MIN_SIGNAL_DAYS,
    min_resonance_trades: int = VP_RESONANCE_MIN_RESONANCE_TRADES,
    min_resonance_wins: int = VP_RESONANCE_MIN_RESONANCE_WINS,
    min_resonance_losses: int = VP_RESONANCE_MIN_RESONANCE_LOSSES,
) -> dict[str, Any]:
    """Pure P2 aggregator computing common-mature comparisons across T+5 (primary) and T+3 (aux)."""
    runs_sorted = sorted(
        (dict(r) for r in published_runs if _parse_date(r.get("trade_date")) is not None),
        key=lambda r: str(r["trade_date"]),
    )
    runs_by_date: dict[str, dict[str, Any]] = {}
    for r in runs_sorted:
        td_s = _parse_date(r["trade_date"]).isoformat()  # type: ignore[union-attr]
        r["trade_date"] = td_s
        runs_by_date[td_s] = r

    all_days_le_as_of = sorted({d for d in (trading_days or ()) if d <= as_of})
    day_to_idx = {d: i for i, d in enumerate(all_days_le_as_of)}

    horizons_out: dict[str, Any] = {}
    for hold_days in VP_RESONANCE_HORIZONS:
        raw_outs = list(outcomes_by_horizon.get(hold_days) or ())
        outs_by_date: dict[str, list[dict[str, Any]]] = {}
        for out in raw_outs:
            td = _parse_date(out.get("trade_date"))
            if td is None or td > as_of:
                continue
            td_s = td.isoformat()
            if td_s not in runs_by_date:
                continue
            o_copy = dict(out)
            o_copy["trade_date"] = td_s
            outs_by_date.setdefault(td_s, []).append(o_copy)

        mature_dates: list[str] = []
        immature_days = 0
        deferred_delayed_days = 0
        all_outcome_state_counts: dict[str, int] = {
            "closed": 0,
            "immature": 0,
            "unenterable": 0,
            "delayed_open": 0,
            "data_anomaly": 0,
        }
        res_outcome_state_counts: dict[str, int] = {
            "closed": 0,
            "immature": 0,
            "unenterable": 0,
            "delayed_open": 0,
            "data_anomaly": 0,
        }

        for td_s, r_info in sorted(runs_by_date.items()):
            td = date.fromisoformat(td_s)
            orig_count = int(r_info.get("orig_count") or 0)
            day_outs = outs_by_date.get(td_s) or []

            for out in day_outs:
                st = str(out.get("outcome_state") or "data_anomaly")
                all_outcome_state_counts[st] = all_outcome_state_counts.get(st, 0) + 1
                if bool(out.get("selected")):
                    res_outcome_state_counts[st] = res_outcome_state_counts.get(st, 0) + 1

            if orig_count == 0:
                # Empty baseline day: mature once T + hold_days trading day <= as_of
                if all_days_le_as_of:
                    t_idx = day_to_idx.get(td)
                    if t_idx is None or (t_idx + hold_days) >= len(all_days_le_as_of):
                        immature_days += 1
                        continue
                elif td >= as_of:
                    immature_days += 1
                    continue
                mature_dates.append(td_s)
                continue

            # Non-empty day: requires outcomes for all orig_count items and no immature/delayed_open items
            if len(day_outs) < orig_count:
                immature_days += 1
                continue
            states = {str(o.get("outcome_state") or "") for o in day_outs}
            if "immature" in states:
                immature_days += 1
                continue
            if "delayed_open" in states:
                # Defer BOTH groups until delayed exits settle
                deferred_delayed_days += 1
                continue
            mature_dates.append(td_s)

        mature_orig_total = sum(int(runs_by_date[d].get("orig_count") or 0) for d in mature_dates)
        mature_selected_total = sum(int(runs_by_date[d].get("selected_count") or 0) for d in mature_dates)
        retention_rate = round(mature_selected_total / mature_orig_total, 4) if mature_orig_total > 0 else None

        mature_base_trades = [
            _outcome_to_payoff_trade(o)
            for d in mature_dates
            for o in (outs_by_date.get(d) or ())
        ]
        mature_res_trades = [
            _outcome_to_payoff_trade(o)
            for d in mature_dates
            for o in (outs_by_date.get(d) or ())
            if bool(o.get("selected"))
        ]
        base_empty_days = sum(1 for d in mature_dates if int(runs_by_date[d].get("orig_count") or 0) == 0)
        res_empty_days = sum(1 for d in mature_dates if int(runs_by_date[d].get("selected_count") or 0) == 0)

        by_cost: dict[str, Any] = {}
        for cost_bps in cost_bps_grid:
            cost_key = f"{int(round(cost_bps))}bps"
            base_m = compute_payoff_metrics(
                mature_base_trades,
                cost_bps=cost_bps,
                total_eval_days=len(mature_dates),
                empty_board_days=base_empty_days,
            )
            res_m = compute_payoff_metrics(
                mature_res_trades,
                cost_bps=cost_bps,
                total_eval_days=len(mature_dates),
                empty_board_days=res_empty_days,
            )
            eb = compute_daily_equal_budget_series(
                mature_dates,
                runs_by_date,
                outs_by_date,
                cost_bps=cost_bps,
                hold_days=hold_days,
            )
            daily_map = eb.pop("_daily_map")
            boot = paired_block_bootstrap_resonance(
                mature_dates,
                daily_map,
                hold_days=hold_days,
                cost_bps=cost_bps,
                n_resamples=n_resamples,
                seed=seed,
                min_valid_ratio=min_valid_ratio,
            )
            by_cost[cost_key] = {
                "cost_bps": float(cost_bps),
                "baseline": base_m,
                "resonance": res_m,
                "equal_budget": eb,
                "bootstrap": boot,
            }

        horizons_out[f"T+{hold_days}"] = {
            "hold_days": hold_days,
            "is_primary": hold_days == VP_RESONANCE_PRIMARY_HORIZON,
            "published_signal_days": len(runs_by_date),
            "mature_signal_days": len(mature_dates),
            "immature_days": immature_days,
            "deferred_delayed_days": deferred_delayed_days,
            "empty_baseline_days": base_empty_days,
            "empty_resonance_days": res_empty_days,
            "mature_dates": mature_dates,
            "mature_orig_signals": mature_orig_total,
            "mature_selected_signals": mature_selected_total,
            "retention_rate": retention_rate,
            "outcome_state_counts": {
                "baseline": all_outcome_state_counts,
                "resonance": res_outcome_state_counts,
            },
            "by_cost": by_cost,
        }

    primary_h = horizons_out[f"T+{VP_RESONANCE_PRIMARY_HORIZON}"]
    gates = evaluate_resonance_gates(
        primary_horizon_summary=primary_h,
        min_signal_days=min_signal_days,
        min_resonance_trades=min_resonance_trades,
        min_resonance_wins=min_resonance_wins,
        min_resonance_losses=min_resonance_losses,
    )

    sample_dates = sorted(runs_by_date.keys())
    return {
        "schema_version": VP_RESONANCE_SCHEMA_VERSION,
        "rule_version": str(rule_version),
        "sim_version": VP_RESONANCE_SIM_VERSION,
        "source": str(source),
        "as_of": as_of.isoformat(),
        "status": "ready" if primary_h["mature_signal_days"] > 0 else ("collecting" if sample_dates else "empty"),
        "published_run_count": len(sample_dates),
        "sample_start": sample_dates[0] if sample_dates else None,
        "sample_end": sample_dates[-1] if sample_dates else None,
        "exclusion_day_counts": dict(sorted((exclusion_counts or {}).items())),
        "primary_horizon": f"T+{VP_RESONANCE_PRIMARY_HORIZON}",
        "primary_cost_bps": VP_RESONANCE_PRIMARY_COST_BPS,
        "cost_bps_grid": [float(c) for c in cost_bps_grid],
        "horizons": horizons_out,
        "gates": gates,
        "research_note": (
            "独立前向复盘仅统计冻结后正式确认（published）样本；采用 T+1 开盘入、T+5 收盘主口径（T+3 辅）、往返 20bp"
            "（附 0/40bp 敏感性）；空榜日及全未成交日保留在成熟日期全集且组合收益记 0；任何结果均不自动替换原榜。"
        ),
    }
