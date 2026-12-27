"""Forward validation for stock-level capital flow observations."""

from __future__ import annotations

from datetime import date
import math
from pathlib import Path
from typing import Any, Mapping, Sequence

from .volume_price_payoff import compute_payoff_metrics
from .volume_price_resonance import (
    VP_RESONANCE_BOOTSTRAP_RESAMPLES,
    VP_RESONANCE_BOOTSTRAP_SEED,
    VP_RESONANCE_COST_BPS_GRID,
    VP_RESONANCE_HORIZONS,
    VP_RESONANCE_MIN_VALID_RESAMPLE_RATIO,
    VP_RESONANCE_PRIMARY_COST_BPS,
    VP_RESONANCE_PRIMARY_HORIZON,
    VP_RESONANCE_MIN_SIGNAL_DAYS as DEFAULT_MIN_SIGNAL_DAYS,
    VP_RESONANCE_MIN_RESONANCE_TRADES as DEFAULT_MIN_TRADES,
    VP_RESONANCE_MIN_RESONANCE_WINS as DEFAULT_MIN_WINS,
    VP_RESONANCE_MIN_RESONANCE_LOSSES as DEFAULT_MIN_LOSSES,
    _percentile,
    _extract_outcome_net_return,
    _outcome_to_payoff_trade,
    paired_block_bootstrap_resonance,
)

STOCK_FLOW_STATS_SCHEMA_VERSION = 1

_POSITIVE = frozenset({"positive", "triple_resonance", "三重共振"})
_NEGATIVE = frozenset({"negative", "capital_divergence", "资金背离"})
_FLAT = frozenset({"flat", "zero", "持平"})


def _parse_date(value: Any) -> date | None:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _finite(value: Any) -> float | None:
    if value is None or isinstance(value, bool) or value == "":
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def normalize_stock_flow_state(observation: Mapping[str, Any]) -> str:
    raw = str(observation.get("resonance_status") or observation.get("flow_state") or observation.get("status") or "").strip().lower()
    if raw in _POSITIVE:
        return "positive"
    if raw in _NEGATIVE:
        return "negative"
    if raw in _FLAT:
        return "flat"
    if raw and raw not in {"known", "valid", "available"}:
        return "unknown"
    amount = _finite(observation.get("main_net_amount_yuan", observation.get("main_net_amount")))
    if amount is None:
        return "unknown"
    return "positive" if amount > 0 else ("negative" if amount < 0 else "flat")


def _observation_index(
    observations: Sequence[Mapping[str, Any]], valid_dates: set[str]
) -> dict[tuple[str, str], str]:
    index: dict[tuple[str, str], str] = {}
    conflicts: set[tuple[str, str]] = set()
    for row in observations:
        td = _parse_date(row.get("trade_date"))
        code = str(row.get("stock_code") or "").strip()
        if td is None or td.isoformat() not in valid_dates or not code:
            continue
        key = (td.isoformat(), code)
        state = normalize_stock_flow_state(row)
        if key in index and index[key] != state:
            conflicts.add(key)
        else:
            index[key] = state
    for key in conflicts:
        index[key] = "unknown"
    return index


def _ratio_distribution(observations, states):
    ratios_by_key = {}
    for row in observations:
        day = _parse_date(row.get("trade_date"))
        key = (day.isoformat() if day else "", str(row.get("stock_code") or "").strip())
        ratio = _finite(row.get("ratio_pct"))
        if states.get(key, "unknown") != "unknown" and ratio is not None:
            ratios_by_key[key] = ratio
    ratios = sorted(ratios_by_key.values())
    return {
        "count": len(ratios),
        "min": round(ratios[0], 4) if ratios else None,
        "p25": round(_percentile(ratios, 0.25), 4) if ratios else None,
        "median": round(_percentile(ratios, 0.5), 4) if ratios else None,
        "p75": round(_percentile(ratios, 0.75), 4) if ratios else None,
        "max": round(ratios[-1], 4) if ratios else None,
    }


def _prepare_horizon(
    *,
    as_of: date,
    published_runs: Sequence[Mapping[str, Any]],
    observations: Sequence[Mapping[str, Any]],
    outcomes: Sequence[Mapping[str, Any]],
    hold_days: int,
    trading_days: Sequence[date] | None,
) -> dict[str, Any]:
    runs: dict[str, dict[str, Any]] = {}
    for raw in published_runs:
        td = _parse_date(raw.get("trade_date"))
        selected_count = int(raw.get("selected_count") or 0)
        if td is None or td > as_of or selected_count <= 0:
            continue
        runs[td.isoformat()] = {**raw, "trade_date": td.isoformat(), "selected_count": selected_count}

    flow_index = _observation_index(observations, set(runs))
    by_date: dict[str, list[dict[str, Any]]] = {}
    for raw in outcomes:
        td = _parse_date(raw.get("trade_date"))
        code = str(raw.get("stock_code") or "").strip()
        if td is None or td.isoformat() not in runs or not code or not bool(raw.get("selected", True)):
            continue
        row = {**raw, "trade_date": td.isoformat(), "stock_code": code}
        row["flow_state"] = flow_index.get((td.isoformat(), code), "unknown")
        by_date.setdefault(td.isoformat(), []).append(row)

    mature: list[str] = []
    complete: list[str] = []
    immature: list[str] = []
    delayed: list[str] = []
    incomplete: list[str] = []
    missing_count = 0
    calendar = sorted({day for day in (trading_days or ()) if day <= as_of})
    calendar_index = {day: index for index, day in enumerate(calendar)}
    for td_s, run in sorted(runs.items()):
        rows = by_date.get(td_s) or []
        td = date.fromisoformat(td_s)
        if calendar and (td not in calendar_index or calendar_index[td] + hold_days >= len(calendar)):
            immature.append(td_s)
            continue
        if (len(rows) != run["selected_count"] or len({row["stock_code"] for row in rows}) != len(rows)
                or any(row.get("outcome_state") == "immature" for row in rows)):
            immature.append(td_s)
            continue
        if any(row.get("outcome_state") == "delayed_open" for row in rows):
            delayed.append(td_s)
            continue
        mature.append(td_s)
        known = sum(row["flow_state"] != "unknown" for row in rows)
        if known == run["selected_count"]:
            complete.append(td_s)
        else:
            incomplete.append(td_s)
            missing_count += max(0, run["selected_count"] - known)
    mature_states = {(day, row["stock_code"]): row["flow_state"]
                     for day in mature for row in by_date[day]}
    flow_counts = dict.fromkeys(("positive", "negative", "flat", "unknown"), 0)
    for state in mature_states.values():
        flow_counts[state] += 1
    return {
        "runs": runs,
        "by_date": by_date,
        "mature": mature,
        "complete": complete,
        "immature": immature,
        "delayed": delayed,
        "incomplete": incomplete,
        "missing_count": missing_count,
        "flow_counts": flow_counts,
        "ratio_distribution": _ratio_distribution(observations, mature_states),
    }


def _group_metrics(
    dates: Sequence[str],
    runs: Mapping[str, Mapping[str, Any]],
    by_date: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    hold_days: int,
    cost_bps: float,
    n_resamples: int,
    seed: int,
    min_valid_ratio: float,
) -> dict[str, Any]:
    accepted: dict[str, frozenset[str] | None] = {
        "A": None,
        "B": frozenset({"positive"}),
        "C": frozenset({"negative"}),
    }
    labels = {"A": "全部双重共振", "B": "正流入（三重共振）", "C": "负流入（诊断）"}
    trades: dict[str, list[dict[str, Any]]] = {group: [] for group in accepted}
    signal_counts = {group: 0 for group in accepted}
    traded_days = {group: 0 for group in accepted}
    empty_days = {group: 0 for group in accepted}
    daily_map: dict[str, dict[str, Any]] = {}

    for td_s in dates:
        rows = list(by_date.get(td_s) or ())
        denominator = int((runs.get(td_s) or {}).get("selected_count") or 0)
        returns: dict[str, list[float]] = {group: [] for group in accepted}
        day_signals = {group: 0 for group in accepted}
        max_hold = hold_days
        for row in rows:
            state = str(row.get("flow_state") or "unknown")
            payoff_trade = _outcome_to_payoff_trade(row)
            for group, states in accepted.items():
                if states is None or state in states:
                    day_signals[group] += 1
                    signal_counts[group] += 1
                    trades[group].append(payoff_trade)
                    if row.get("outcome_state") == "closed":
                        value = _extract_outcome_net_return(row, cost_bps)
                        if value is not None:
                            returns[group].append(value)
            actual_hold = row.get("hold_days_actual")
            if actual_hold is not None and not isinstance(actual_hold, bool):
                max_hold = max(max_hold, int(actual_hold))
        for group in accepted:
            traded_days[group] += bool(returns[group])
            empty_days[group] += day_signals[group] == 0
        daily = {
            group: (sum(returns[group]) / denominator if denominator > 0 else 0.0)
            for group in accepted
        }
        daily_map[td_s] = {
            "baseline_closed_returns": returns["A"],
            "resonance_closed_returns": returns["B"],
            "baseline_daily_return_raw": daily["A"],
            "resonance_daily_return_raw": daily["B"],
            "max_hold_days_actual": max_hold,
            "A_daily_return": round(daily["A"], 6),
            "B_daily_return": round(daily["B"], 6),
            "C_daily_return": round(daily["C"], 6),
            "B_minus_A": round(daily["B"] - daily["A"], 6),
        }

    group_output: dict[str, Any] = {}
    for group in accepted:
        group_output[group] = {
            "label": labels[group],
            "signal_count": signal_counts[group],
            "retention_rate": round(signal_counts[group] / signal_counts["A"], 4) if signal_counts["A"] else None,
            "traded_signal_days": traded_days[group],
            "metrics": compute_payoff_metrics(
                trades[group],
                cost_bps=cost_bps,
                total_eval_days=len(dates),
                empty_board_days=empty_days[group],
            ),
        }

    bootstrap = paired_block_bootstrap_resonance(
        dates,
        daily_map,
        hold_days=hold_days,
        cost_bps=cost_bps,
        n_resamples=n_resamples,
        seed=seed,
        min_valid_ratio=min_valid_ratio,
    )
    means = {
        group: round(sum(daily_map[d][f"{group}_daily_return"] for d in dates) / len(dates), 6)
        if dates else None
        for group in accepted
    }
    return {
        "cost_bps": float(cost_bps),
        "mature_signal_days": len(dates),
        "groups": group_output,
        "equal_budget_mean_return": means,
        "daily_series": [
            {"trade_date": d, **{key: daily_map[d][key] for key in ("A_daily_return", "B_daily_return", "C_daily_return", "B_minus_A")}}
            for d in dates
        ],
        "B_minus_A": bootstrap,
    }


def evaluate_stock_flow_gates(
    primary: Mapping[str, Any],
    *,
    min_signal_days: int = DEFAULT_MIN_SIGNAL_DAYS,
    min_trades: int = DEFAULT_MIN_TRADES,
    min_wins: int = DEFAULT_MIN_WINS,
    min_losses: int = DEFAULT_MIN_LOSSES,
) -> dict[str, Any]:
    group_b = ((primary.get("groups") or {}).get("B") or {})
    metrics = group_b.get("metrics") or {}
    bootstrap = primary.get("B_minus_A") or {}
    checks = {
        "B_traded_signal_days": [int(group_b.get("traded_signal_days") or 0), min_signal_days],
        "B_trade_count": [int(metrics.get("sample_count") or 0), min_trades],
        "B_win_count": [int(metrics.get("win_count") or 0), min_wins],
        "B_loss_count": [int(metrics.get("loss_count") or 0), min_losses],
    }
    sample_checks = {
        key: {"actual": actual, "required": required, "passed": actual >= required}
        for key, (actual, required) in checks.items()
    }
    sample_sufficient = all(check["passed"] for check in sample_checks.values())
    payoff_ci = bootstrap.get("delta_payoff_ratio_ci95") or [None, None]
    budget_ci = bootstrap.get("delta_equal_budget_return_ci95") or [None, None]
    payoff_lo = _finite(payoff_ci[0]) if payoff_ci else None
    budget_lo = _finite(budget_ci[0]) if budget_ci else None
    expectancy = _finite(metrics.get("net_expectancy"))
    statistical_checks = {
        "ci_estimable": bool(bootstrap.get("ci_estimable")),
        "B_minus_A_payoff_ratio_ci95_lo_gt_0": bool(payoff_lo is not None and payoff_lo > 0),
        "B_minus_A_equal_budget_ci95_lo_gt_0": bool(budget_lo is not None and budget_lo > 0),
        "B_net_expectancy_gt_0": bool(expectancy is not None and expectancy > 0),
    }
    ready = sample_sufficient and all(statistical_checks.values())
    if not sample_sufficient:
        verdict, label = "observing_insufficient_sample", "样本积累中（继续观察）"
    elif not statistical_checks["ci_estimable"]:
        verdict, label = "unestimable", "区间不可估（继续观察）"
    elif ready:
        verdict, label = "manual_review", "满足门槛，可进入人工复核"
    else:
        verdict, label = "continue_observing", "未达人工复核门槛（继续观察）"
    return {
        "sample_sufficient": sample_sufficient,
        "sample_checks": sample_checks,
        "statistical_checks": statistical_checks,
        "verdict": verdict,
        "verdict_label": label,
        "ready_for_manual_review": ready,
        "auto_filter_allowed": False,
    }


def evaluate_stock_flow_forward_review(
    *,
    source: str,
    rule_version: str,
    observation_version: str,
    as_of: date,
    published_runs: Sequence[Mapping[str, Any]],
    observations: Sequence[Mapping[str, Any]],
    outcomes_by_horizon: Mapping[int, Sequence[Mapping[str, Any]]],
    trading_days: Sequence[date] | None = None,
    cost_bps_grid: Sequence[float] = VP_RESONANCE_COST_BPS_GRID,
    n_resamples: int = VP_RESONANCE_BOOTSTRAP_RESAMPLES,
    seed: int = VP_RESONANCE_BOOTSTRAP_SEED,
    min_valid_ratio: float = VP_RESONANCE_MIN_VALID_RESAMPLE_RATIO,
    min_signal_days: int = DEFAULT_MIN_SIGNAL_DAYS,
    min_trades: int = DEFAULT_MIN_TRADES,
    min_wins: int = DEFAULT_MIN_WINS,
    min_losses: int = DEFAULT_MIN_LOSSES,
) -> dict[str, Any]:
    horizons: dict[str, Any] = {}
    for hold_days in VP_RESONANCE_HORIZONS:
        prepared = _prepare_horizon(
            as_of=as_of,
            published_runs=published_runs,
            observations=observations,
            outcomes=outcomes_by_horizon.get(hold_days) or (),
            hold_days=hold_days,
            trading_days=trading_days,
        )
        complete_by_cost: dict[str, Any] = {}
        all_by_cost: dict[str, Any] = {}
        for cost_bps in cost_bps_grid:
            key = f"{int(round(cost_bps))}bps"
            common = dict(
                runs=prepared["runs"], by_date=prepared["by_date"], hold_days=hold_days,
                cost_bps=cost_bps, n_resamples=n_resamples, seed=seed, min_valid_ratio=min_valid_ratio,
            )
            complete_by_cost[key] = _group_metrics(prepared["complete"], **common)
            all_by_cost[key] = (
                complete_by_cost[key]
                if prepared["mature"] == prepared["complete"]
                else _group_metrics(prepared["mature"], **common)
            )
        mature_selected = sum(prepared["runs"][day]["selected_count"] for day in prepared["mature"])
        horizons[f"T+{hold_days}"] = {
            "hold_days": hold_days,
            "is_primary": hold_days == VP_RESONANCE_PRIMARY_HORIZON,
            "mature_signal_days": len(prepared["mature"]),
            "complete_observation_days": len(prepared["complete"]),
            "complete_observation_dates": prepared["complete"],
            "excluded_incomplete_observation_days": len(prepared["incomplete"]),
            "excluded_incomplete_observation_dates": prepared["incomplete"],
            "missing_observation_count": prepared["missing_count"],
            "observation_missing_rate": round(prepared["missing_count"] / mature_selected, 4) if mature_selected else None,
            "immature_days": len(prepared["immature"]),
            "deferred_delayed_days": len(prepared["delayed"]),
            "observation_state_counts": prepared["flow_counts"],
            "ratio_pct_distribution": prepared["ratio_distribution"],
            "complete_days_analysis": complete_by_cost,
            "all_days_unknown_as_cash": all_by_cost,
        }

    primary_horizon = horizons[f"T+{VP_RESONANCE_PRIMARY_HORIZON}"]
    primary = primary_horizon["complete_days_analysis"][f"{int(VP_RESONANCE_PRIMARY_COST_BPS)}bps"]
    gates = evaluate_stock_flow_gates(
        primary, min_signal_days=min_signal_days, min_trades=min_trades,
        min_wins=min_wins, min_losses=min_losses,
    )
    sample_dates = sorted({
        td.isoformat() for row in published_runs
        if (td := _parse_date(row.get("trade_date"))) is not None
        and td <= as_of and int(row.get("selected_count") or 0) > 0
    })
    return {
        "schema_version": STOCK_FLOW_STATS_SCHEMA_VERSION,
        "source": source,
        "rule_version": rule_version,
        "observation_version": observation_version,
        "as_of": as_of.isoformat(),
        "status": "ready" if primary_horizon["complete_observation_days"] else ("collecting" if sample_dates else "empty"),
        "sample_start": sample_dates[0] if sample_dates else None,
        "sample_end": sample_dates[-1] if sample_dates else None,
        "primary_horizon": f"T+{VP_RESONANCE_PRIMARY_HORIZON}",
        "primary_cost_bps": VP_RESONANCE_PRIMARY_COST_BPS,
        "cost_bps_grid": [float(value) for value in cost_bps_grid],
        "groups": {"A": "全部双重共振", "B": "正流入（三重共振）", "C": "负流入（诊断）"},
        "horizons": horizons,
        "gates": gates,
        "research_only": True,
        "hard_filter_enabled": False,
    }


def _rows_as_dicts(cursor: Any) -> list[dict[str, Any]]:
    names = [str(column[0]) for column in cursor.description]
    return [dict(zip(names, values)) for values in cursor.fetchall()]


def build_stock_flow_stats(
    db_path: Path | str,
    *,
    source: str,
    rule_version: str,
    as_of: date,
    calendar: Sequence[date] | None = None,
) -> dict[str, Any]:
    """Load frozen published records from DuckDB and build the research review.

    Runs are restricted to the current observation version through payload_summary.
    This includes runs whose observation collection failed and wrote no item rows, so
    they remain visible as incomplete days once their outcomes mature.
    """
    import duckdb
    from .vp_stock_flow import STOCK_CAPITAL_VERSION
    from .volume_price_resonance import VP_RESONANCE_SIM_VERSION

    path = Path(db_path)
    if not path.is_file():
        return evaluate_stock_flow_forward_review(
            source=source, rule_version=rule_version,
            observation_version=STOCK_CAPITAL_VERSION, as_of=as_of,
            published_runs=(), observations=(), outcomes_by_horizon={}, trading_days=calendar,
        )
    required = {"vp_resonance_run", "vp_stock_capital_observation", "vp_resonance_outcome"}
    with duckdb.connect(str(path), read_only=True) as db:
        tables = {row[0] for row in db.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema='main'"
        ).fetchall()}
        if not required.issubset(tables):
            return evaluate_stock_flow_forward_review(
                source=source, rule_version=rule_version,
                observation_version=STOCK_CAPITAL_VERSION, as_of=as_of,
                published_runs=(), observations=(), outcomes_by_horizon={}, trading_days=calendar,
            )
        run_cursor = db.execute(
            """SELECT source, trade_date, rule_version, run_id, selected_count,
                      json_extract_string(payload_summary, '$.stock_capital_version') AS stock_capital_version
               FROM vp_resonance_run
               WHERE source=? AND rule_version=? AND status='published' AND trade_date<=?
                 AND json_extract_string(payload_summary, '$.stock_capital_version')=?
               ORDER BY trade_date""",
            [source, rule_version, as_of, STOCK_CAPITAL_VERSION],
        )
        runs = _rows_as_dicts(run_cursor)
        if not runs:
            return evaluate_stock_flow_forward_review(
                source=source, rule_version=rule_version,
                observation_version=STOCK_CAPITAL_VERSION, as_of=as_of,
                published_runs=(), observations=(), outcomes_by_horizon={}, trading_days=calendar,
            )
        observations = _rows_as_dicts(db.execute(
            """SELECT o.* FROM vp_stock_capital_observation o
               JOIN vp_resonance_run r USING(source, trade_date, rule_version, run_id)
               WHERE r.source=? AND r.rule_version=? AND r.status='published'
                 AND r.trade_date<=? AND o.observation_version=?
                 AND json_extract_string(r.payload_summary, '$.stock_capital_version')=?
               ORDER BY o.trade_date, o.stock_code""",
            [source, rule_version, as_of, STOCK_CAPITAL_VERSION, STOCK_CAPITAL_VERSION],
        ))
        outcomes_by_horizon: dict[int, list[dict[str, Any]]] = {}
        for horizon in VP_RESONANCE_HORIZONS:
            outcomes_by_horizon[horizon] = _rows_as_dicts(db.execute(
                """SELECT o.* FROM vp_resonance_outcome o
                   JOIN vp_resonance_run r USING(source, trade_date, rule_version, run_id)
                   WHERE r.source=? AND r.rule_version=? AND r.status='published'
                     AND r.trade_date<=? AND o.hold_days=? AND o.selected
                     AND o.sim_version=? AND o.as_of_date<=?
                     AND json_extract_string(r.payload_summary, '$.stock_capital_version')=?
                   ORDER BY o.trade_date, o.orig_rank""",
                [source, rule_version, as_of, horizon, VP_RESONANCE_SIM_VERSION, as_of, STOCK_CAPITAL_VERSION],
            ))
    return evaluate_stock_flow_forward_review(
        source=source,
        rule_version=rule_version,
        observation_version=STOCK_CAPITAL_VERSION,
        as_of=as_of,
        published_runs=runs,
        observations=observations,
        outcomes_by_horizon=outcomes_by_horizon,
        trading_days=calendar,
    )
