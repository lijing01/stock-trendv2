from __future__ import annotations

from datetime import date, timedelta
import json

import duckdb

from sector_rotation.services.vp_stock_flow import STOCK_CAPITAL_VERSION
from sector_rotation.services.vp_stock_flow_stats import (
    build_stock_flow_stats,
    evaluate_stock_flow_forward_review,
    evaluate_stock_flow_gates,
    normalize_stock_flow_state,
)


def _out(day: date, code: str, value: float, *, state: str = "closed") -> dict:
    return {
        "trade_date": day, "stock_code": code, "selected": True,
        "outcome_state": state, "entry_status": "filled" if state == "closed" else state,
        "gross_return": value if state == "closed" else None,
        "net_return_0bps": value if state == "closed" else None,
        "net_return_20bps": value - 0.002 if state == "closed" else None,
        "net_return_40bps": value - 0.004 if state == "closed" else None,
        "hold_days_actual": 5,
    }


def test_normalize_stock_flow_state() -> None:
    assert normalize_stock_flow_state({"resonance_status": "positive"}) == "positive"
    assert normalize_stock_flow_state({"resonance_status": "资金背离"}) == "negative"
    assert normalize_stock_flow_state({"resonance_status": "flat"}) == "flat"
    assert normalize_stock_flow_state({"resonance_status": "unknown", "main_net_amount_yuan": 1}) == "unknown"
    assert normalize_stock_flow_state({"main_net_amount_yuan": 0.01}) == "positive"
    assert normalize_stock_flow_state({"main_net_amount_yuan": -0.01}) == "negative"
    assert normalize_stock_flow_state({"main_net_amount_yuan": 0}) == "flat"
    assert normalize_stock_flow_state({"main_net_amount_yuan": float("nan")}) == "unknown"


def test_complete_groups_and_unknown_as_cash() -> None:
    day1 = date(2026, 1, 5)
    day2 = day1 + timedelta(days=1)
    calendar = [day1 + timedelta(days=i) for i in range(12)]
    runs = [{"trade_date": day1, "selected_count": 3}, {"trade_date": day2, "selected_count": 2}]
    observations = [
        {"trade_date": day1, "stock_code": "1", "resonance_status": "positive", "ratio_pct": 8},
        {"trade_date": day1, "stock_code": "2", "resonance_status": "negative", "ratio_pct": -4},
        {"trade_date": day1, "stock_code": "3", "resonance_status": "flat", "ratio_pct": 0},
        {"trade_date": day2, "stock_code": "4", "resonance_status": "positive", "ratio_pct": 2},
        {"trade_date": day2, "stock_code": "5", "resonance_status": "unknown"},
    ]
    outcomes = [
        _out(day1, "1", .10), _out(day1, "2", -.05), _out(day1, "3", .02),
        _out(day2, "4", .04), _out(day2, "5", .20),
    ]
    review = evaluate_stock_flow_forward_review(
        source="tdx", rule_version="r1", observation_version="v1", as_of=calendar[-1],
        published_runs=runs, observations=observations,
        outcomes_by_horizon={3: outcomes, 5: outcomes}, trading_days=calendar, n_resamples=20,
    )
    horizon = review["horizons"]["T+5"]
    assert horizon["complete_observation_days"] == 1
    assert horizon["excluded_incomplete_observation_days"] == 1
    assert horizon["missing_observation_count"] == 1
    assert horizon["observation_missing_rate"] == .2
    assert horizon["ratio_pct_distribution"]["median"] == 1.0
    complete = horizon["complete_days_analysis"]["20bps"]
    assert [complete["groups"][g]["signal_count"] for g in "ABC"] == [3, 1, 1]
    assert complete["groups"]["B"]["retention_rate"] == .3333
    sensitivity = horizon["all_days_unknown_as_cash"]["20bps"]
    assert [sensitivity["groups"][g]["signal_count"] for g in "AB"] == [5, 2]
    assert sensitivity["daily_series"][1]["B_daily_return"] == .019
    assert review["hard_filter_enabled"] is False
    assert review["gates"]["auto_filter_allowed"] is False


def test_duplicate_conflict_excludes_primary_day() -> None:
    day = date(2026, 2, 2)
    calendar = [day + timedelta(days=i) for i in range(8)]
    review = evaluate_stock_flow_forward_review(
        source="tdx", rule_version="r1", observation_version="v1", as_of=calendar[-1],
        published_runs=[{"trade_date": day, "selected_count": 1}],
        observations=[
            {"trade_date": day, "stock_code": "1", "resonance_status": "positive"},
            {"trade_date": day, "stock_code": "1", "resonance_status": "negative"},
        ],
        outcomes_by_horizon={3: [_out(day, "1", .1)], 5: [_out(day, "1", .1)]},
        trading_days=calendar, n_resamples=10,
    )
    horizon = review["horizons"]["T+5"]
    assert horizon["complete_observation_days"] == 0
    assert horizon["excluded_incomplete_observation_dates"] == [day.isoformat()]


def test_gate_never_enables_filter() -> None:
    primary = {
        "groups": {"B": {"traded_signal_days": 60, "metrics": {
            "sample_count": 200, "win_count": 100, "loss_count": 100, "net_expectancy": .01,
        }}},
        "B_minus_A": {"ci_estimable": True, "delta_payoff_ratio_ci95": [.01, .2],
                       "delta_equal_budget_return_ci95": [.001, .01]},
    }
    gate = evaluate_stock_flow_gates(primary)
    assert gate["verdict"] == "manual_review"
    assert gate["ready_for_manual_review"] is True
    assert gate["auto_filter_allowed"] is False


def test_loader_reads_only_current_version_published_outcomes(tmp_path) -> None:
    path = tmp_path / "stats.duckdb"
    day = date(2026, 3, 2)
    with duckdb.connect(str(path)) as db:
        db.execute("CREATE TABLE vp_resonance_run(source VARCHAR, trade_date DATE, rule_version VARCHAR, run_id VARCHAR, selected_count INTEGER, status VARCHAR, payload_summary JSON)")
        db.execute("CREATE TABLE vp_stock_capital_observation(source VARCHAR, trade_date DATE, rule_version VARCHAR, run_id VARCHAR, stock_code VARCHAR, observation_version VARCHAR, resonance_status VARCHAR, main_net_amount_yuan DOUBLE, ratio_pct DOUBLE)")
        db.execute("CREATE TABLE vp_resonance_outcome(source VARCHAR, trade_date DATE, rule_version VARCHAR, run_id VARCHAR, stock_code VARCHAR, hold_days INTEGER, sim_version VARCHAR, selected BOOLEAN, orig_rank INTEGER, outcome_state VARCHAR, entry_status VARCHAR, gross_return DOUBLE, net_return_0bps DOUBLE, net_return_20bps DOUBLE, net_return_40bps DOUBLE, hold_days_actual INTEGER, as_of_date DATE)")
        payload = json.dumps({"stock_capital_version": STOCK_CAPITAL_VERSION})
        db.execute("INSERT INTO vp_resonance_run VALUES ('tdx', ?, 'r1', 'run1', 1, 'published', ?)", [day, payload])
        db.execute("INSERT INTO vp_stock_capital_observation VALUES ('tdx', ?, 'r1', 'run1', '1', ?, 'positive', 100, 2)", [day, STOCK_CAPITAL_VERSION])
        for horizon in (3, 5):
            db.execute("INSERT INTO vp_resonance_outcome VALUES ('tdx', ?, 'r1', 'run1', '1', ?, 'vp_payoff_sim_v1', TRUE, 1, 'closed', 'filled', .1, .1, .098, .096, ?, ?)", [day, horizon, horizon, day + timedelta(days=horizon)])
    calendar = [day + timedelta(days=i) for i in range(8)]
    review = build_stock_flow_stats(path, source="tdx", rule_version="r1", as_of=calendar[-1], calendar=calendar)
    assert review["status"] == "ready"
    assert review["observation_version"] == STOCK_CAPITAL_VERSION
    assert review["horizons"]["T+5"]["complete_observation_days"] == 1
    group_b = review["horizons"]["T+5"]["complete_days_analysis"]["20bps"]["groups"]["B"]
    assert group_b["signal_count"] == 1


def test_no_positive_and_unenterable_slots_stay_cash():
    start = date(2026, 3, 2)
    days = [start + timedelta(days=i) for i in range(7)]
    runs = [dict(trade_date=d, selected_count=1) for d in days[:3]]
    flows = [dict(trade_date=d, stock_code="1", resonance_status=state)
             for d, state in zip(days, ("negative", "positive", "flat"))]
    outcomes = [_out(start, "1", -.1), _out(days[1], "1", 0, state="unenterable"),
                _out(days[2], "1", 0, state="unenterable")]
    data = evaluate_stock_flow_forward_review(
        source="tdx", rule_version="r", observation_version="v", as_of=days[-1],
        published_runs=runs, observations=flows, outcomes_by_horizon={5: outcomes},
        trading_days=days,
    )["horizons"]["T+5"]
    assert data["complete_observation_days"] == 2
    assert data["immature_days"] == 1
    assert data["observation_state_counts"]["flat"] == 0
    result = data["complete_days_analysis"]["20bps"]
    assert result["groups"]["B"]["traded_signal_days"] == 0
    assert result["equal_budget_mean_return"]["B"] == 0
    assert result["equal_budget_mean_return"]["A"] == -.051
    assert result["B_minus_A"]["ci_estimable"] is False
