"""M3-A selection-effectiveness review built from frozen close snapshots."""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from statistics import fmean, median
from typing import Any, Iterable, Mapping


QUADRANTS = ("dual_resonance", "concept_only", "industry_only", "both_weak")
GROUP_LABELS = {
    "tradable": "可交易股票池",
    "passed": "量价通过池",
    "dual_resonance": "双板块共振",
    "concept_only": "仅概念强势",
    "industry_only": "仅行业强势",
    "both_weak": "双弱",
    "displayed": "展示候选池",
    "top10": "展示候选 Top10",
    "ranked_pool": "截断前合格候选",
}


def _mean(values: Iterable[float | None]) -> float | None:
    clean = [float(value) for value in values if value is not None]
    return fmean(clean) if clean else None


def _median(values: Iterable[float | None]) -> float | None:
    clean = [float(value) for value in values if value is not None]
    return median(clean) if clean else None


def _belongs(row: Mapping[str, Any], group: str) -> bool:
    if group == "tradable":
        return bool(row["tradable"])
    if group == "passed":
        return bool(row["passed"])
    if group in QUADRANTS:
        return bool(row["passed"]) and row["quadrant"] == group
    if group == "displayed":
        return bool(row["displayed"])
    if group == "top10":
        return bool(row["displayed"]) and row["pool_rank"] is not None and row["pool_rank"] <= 10
    if group == "ranked_pool":
        return row["pool_rank"] is not None
    return False


def _group_metrics(rows: list[dict[str, Any]], group: str) -> dict[str, Any]:
    run_dates = {row["trade_date"] for row in rows}
    displayed_counts: dict[date, int] = defaultdict(int)
    for row in rows:
        if row["displayed"]:
            displayed_counts[row["trade_date"]] += 1
    eligible_top10_dates = {
        day
        for day in run_dates
        if displayed_counts[day] >= 10
    }
    selected = [
        row
        for row in rows
        if _belongs(row, group)
        and (group != "top10" or row["trade_date"] in eligible_top10_dates)
    ]
    expected = [row for row in selected if row["target_date"] is not None and row["target_date"] <= row["as_of"]]
    valid = [row for row in expected if row["effective_status"] == "valid"]
    returns = [row["return_pct"] for row in valid]
    excess = [
        row["return_pct"] - row["benchmark_pct"]
        for row in valid
        if row["return_pct"] is not None and row["benchmark_pct"] is not None
    ]
    return {
        "label": GROUP_LABELS[group],
        "selected_count": len(selected),
        "expected_count": len(expected),
        "valid_count": len(valid),
        "pending_count": len(selected) - len(expected),
        "delisted_count": sum(row["effective_status"] == "delisted" for row in expected),
        "suspended_count": sum(row["effective_status"] == "suspended_end" for row in expected),
        "coverage": len(valid) / len(expected) if expected else None,
        "mean_return_pct": _mean(returns),
        "median_return_pct": _median(returns),
        "mean_excess_pct": _mean(excess),
        "benchmark_win_rate": (
            sum(value > 0 for value in excess) / len(excess) if excess else None
        ),
        "mean_mfe_pct": _mean(row["mfe_pct"] for row in valid),
        "mean_mae_pct": _mean(row["mae_pct"] for row in valid),
        "empty_pool_days": len(run_dates - {row["trade_date"] for row in selected}),
    }


def _paired_effect(rows: list[dict[str, Any]]) -> dict[str, Any]:
    buckets: dict[tuple[date, str], dict[str, list[float]]] = defaultdict(
        lambda: {"dual": [], "other": []}
    )
    eligible = [
        row
        for row in rows
        if row["passed"]
        and row["quadrant"] in QUADRANTS
        and row["effective_status"] == "valid"
        and row["return_pct"] is not None
    ]
    for row in eligible:
        side = "dual" if row["quadrant"] == "dual_resonance" else "other"
        buckets[(row["trade_date"], row["pattern"] or "unknown")][side].append(
            float(row["return_pct"])
        )

    daily: dict[date, list[tuple[float, int]]] = defaultdict(list)
    unpaired = 0
    for (trade_date, _pattern), sides in buckets.items():
        if not sides["dual"] or not sides["other"]:
            unpaired += 1
            continue
        difference = fmean(sides["dual"]) - fmean(sides["other"])
        daily[trade_date].append((difference, len(sides["dual"])))

    daily_differences: list[float] = []
    for values in daily.values():
        weight = sum(item[1] for item in values)
        daily_differences.append(
            sum(difference * count for difference, count in values) / weight
        )
    return {
        "mean_difference_pct": _mean(daily_differences),
        "median_difference_pct": _median(daily_differences),
        "positive_day_rate": (
            sum(value > 0 for value in daily_differences) / len(daily_differences)
            if daily_differences
            else None
        ),
        "valid_days": len(daily_differences),
        "unpaired_day_patterns": unpaired,
    }


def _concentration(rows: list[dict[str, Any]]) -> dict[str, Any]:
    by_day: dict[date, list[str]] = defaultdict(list)
    for row in rows:
        if row["displayed"] and row["cluster_id"]:
            by_day[row["trade_date"]].append(str(row["cluster_id"]))
    values = []
    for clusters in by_day.values():
        counts = {cluster: clusters.count(cluster) for cluster in set(clusters)}
        values.append(max(counts.values()) / len(clusters))
    return {
        "mean_max_cluster_share": _mean(values),
        "observed_days": len(values),
    }


def _ranking_effect(rows: list[dict[str, Any]]) -> dict[str, Any]:
    daily_differences = []
    skipped_days = 0
    ranked_by_day: dict[date, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        if row["pool_rank"] is not None:
            ranked_by_day[row["trade_date"]].append(row)
    all_days = {row["trade_date"] for row in rows}
    for day in sorted(all_days):
        ranked = ranked_by_day[day]
        if len(ranked) < 20:
            skipped_days += 1
            continue
        ranked.sort(key=lambda row: row["pool_rank"])
        top_codes = {row["stock_code"] for row in ranked[:10]}
        bottom_codes = {row["stock_code"] for row in ranked[-10:]}
        top_returns = [
            float(row["return_pct"])
            for row in ranked
            if row["stock_code"] in top_codes
            and row["effective_status"] == "valid"
            and row["return_pct"] is not None
        ]
        bottom_returns = [
            float(row["return_pct"])
            for row in ranked
            if row["stock_code"] in bottom_codes
            and row["effective_status"] == "valid"
            and row["return_pct"] is not None
        ]
        if not top_returns or not bottom_returns:
            skipped_days += 1
            continue
        daily_differences.append(fmean(top_returns) - fmean(bottom_returns))
    return {
        "mean_top_bottom_difference_pct": _mean(daily_differences),
        "valid_days": len(daily_differences),
        "skipped_days": skipped_days,
    }


def build_selection_review(db: Any, *, source: str, as_of: date) -> dict[str, Any]:
    """Summarize only published primary runs and labels observable by ``as_of``."""
    run_dates: dict[str, date] = {}
    horizons = []
    for requested_horizon in (1, 3, 5, 10):
        try:
            raw_rows = db.execute(
            """
            WITH recent_dates AS (
                SELECT DISTINCT trade_date
                  FROM selection_run
                 WHERE source = ? AND status = 'published' AND is_primary
                   AND trade_date <= ?
                 ORDER BY trade_date DESC
                 LIMIT 60
            )
            SELECT r.run_id, r.trade_date, s.stock_code, s.tradable, s.passed,
                   s.pattern, s.quadrant, s.pool_rank, s.displayed, s.cluster_id,
                   o.horizon, o.status, o.return_pct, o.mfe_pct, o.mae_pct,
                   o.benchmark_pct, o.target_date
              FROM selection_run r
              JOIN recent_dates d ON d.trade_date = r.trade_date
              JOIN selection_snapshot s ON s.run_id = r.run_id
              LEFT JOIN (
                  SELECT * FROM selection_outcome
                  WHERE horizon = ? AND (computed_at AT TIME ZONE 'Asia/Shanghai')::DATE <= ?
                  QUALIFY row_number() OVER (
                      PARTITION BY run_id, stock_code ORDER BY label_version DESC
                  ) = 1
              ) o
                ON o.run_id = s.run_id AND o.stock_code = s.stock_code
             WHERE r.source = ? AND r.status = 'published' AND r.is_primary
             ORDER BY r.trade_date, s.stock_code
            """,
                [source, as_of, requested_horizon, as_of, source],
            ).fetchall()
        except Exception as error:
            # Old databases are expected during the rollout. Keep reports available and
            # surface a machine-readable reason instead of failing report publication.
            return {
                "schema_version": 1,
                "status": "unavailable",
                "as_of": as_of.isoformat(),
                "reason": f"selection_tracking_unavailable:{type(error).__name__}",
                "run_count": 0,
                "horizons": [],
            }

        horizon = requested_horizon
        h_rows: list[dict[str, Any]] = []
        for values in raw_rows:
            (
                run_id, trade_date, stock_code, tradable, passed, pattern, quadrant,
                pool_rank, displayed, cluster_id, _stored_horizon, status, return_pct,
                mfe_pct, mae_pct, benchmark_pct, target_date,
            ) = values
            run_dates[str(run_id)] = trade_date
            effective_status = str(status or "pending")
            if target_date is not None and target_date > as_of:
                effective_status = "pending"
                return_pct = mfe_pct = mae_pct = benchmark_pct = None
            h_rows.append({
                "run_id": str(run_id),
                "trade_date": trade_date,
                "stock_code": str(stock_code),
                "tradable": bool(tradable),
                "passed": bool(passed),
                "pattern": str(pattern or "unknown"),
                "quadrant": str(quadrant or "unknown"),
                "pool_rank": int(pool_rank) if pool_rank is not None else None,
                "displayed": bool(displayed),
                "cluster_id": cluster_id,
                "horizon": horizon,
                "target_date": target_date,
                "as_of": as_of,
                "effective_status": effective_status,
                "return_pct": return_pct,
                "mfe_pct": mfe_pct,
                "mae_pct": mae_pct,
                "benchmark_pct": benchmark_pct,
            })
        if not h_rows:
            continue
        status_counts: dict[str, int] = defaultdict(int)
        for row in h_rows:
            if row["tradable"]:
                status_counts[row["effective_status"]] += 1
        groups = {
            group: _group_metrics(h_rows, group)
            for group in GROUP_LABELS
        }
        benchmark_by_day = {
            row["trade_date"]: row["benchmark_pct"] for row in h_rows
            if row["effective_status"] == "valid" and row["benchmark_pct"] is not None
        }
        horizons.append({
            "benchmark_mean_pct": _mean(benchmark_by_day.values()),
            "horizon": horizon,
            "status_counts": dict(sorted(status_counts.items())),
            "groups": groups,
            "paired_effect": _paired_effect(h_rows),
            "ranking_effect": _ranking_effect(h_rows),
            "concentration": _concentration(h_rows),
        })

    sample_dates = sorted(set(run_dates.values()))
    valid_count = sum(
        count
        for horizon in horizons
        for status, count in horizon["status_counts"].items()
        if status == "valid"
    )
    return {
        "schema_version": 1,
        "status": "ready" if valid_count else "collecting",
        "as_of": as_of.isoformat(),
        "sample_start": sample_dates[0].isoformat() if sample_dates else None,
        "sample_end": sample_dates[-1].isoformat() if sample_dates else None,
        "run_count": len(run_dates),
        "window_trading_days": 60,
        "horizons": horizons,
        "research_note": "样本用于流程核对与研究观察，不构成买卖建议或参数晋级依据。",
    }
