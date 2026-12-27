from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace

from sector_rotation.services import volume_price_watch as watch


def _hit() -> dict[str, object]:
    return {
        "stock_code": "000001",
        "stock_name": "C类样本",
        "primary_pattern": "C",
        "pattern_key": "C",
        "hit_patterns": ["C"],
        "score": 82.0,
        "score_a": None,
        "score_b": None,
        "score_c": 82.0,
        "path_c": {"surge_days": 12, "pullback_days": 4},
        "score_breakdown": {"volume": 30.0, "price": 27.0, "structure": 20.0, "industry": 5.0},
        "industry_breadth_known": False,
    }


def test_trade_detail_preserves_legacy_dual_flag_and_adds_c_contract():
    rec = watch._build_trade_detail_record(
        hit={**_hit(), "pattern_key": "A+B+C", "hit_patterns": ["A", "B", "C"]},
        signal_date=date(2026, 12, 1),
        split_name="tuning",
        pit_industry_available=False,
        all_hits_rank=1,
        passed_rank=1,
        orig_rank=1,
        sim={},
    )

    assert rec["is_dual_hit"] is True
    assert rec["is_multi_hit"] is True
    assert rec["hit_count"] == 3
    assert rec["score_c"] == 82.0
    assert rec["path_c"] == {"surge_days": 12, "pullback_days": 4}


def test_replay_reports_c_counts_distribution_and_forward_group(monkeypatch):
    first = date(2026, 12, 1)
    days = [first + timedelta(days=i) for i in range(7)]
    bars = {
        ("000001", d): SimpleNamespace(
            is_suspended=False,
            eff_open=10.0,
            eff_close=10.5,
            eff_low=9.8,
        )
        for d in days
    }
    context = {
        "status": "ok",
        "all_days": days,
        "day_to_idx": {d: i for i, d in enumerate(days)},
        "indexed_all": {},
        "bar_lookup": bars,
        "eval_days": [first],
        "counts_snapshot_by_day": {first: {}},
        "pit_industry_by_day": {},
        "industry_names": {},
    }
    monkeypatch.setattr(watch, "_load_duckdb_replay_context", lambda *args, **kwargs: context)
    monkeypatch.setattr(
        watch,
        "simulate_trade",
        lambda *args, **kwargs: {
            "entry_status": "filled",
            "is_open_at_end": False,
            "gross_return": 0.05,
            "net_returns": {"0bps": 0.05, "20bps": 0.048, "40bps": 0.046},
            "data_missing_flag": False,
        },
    )
    monkeypatch.setattr(
        watch,
        "build_volume_price_watch",
        lambda *args, **kwargs: {
            "summary": {
                "eligible_stocks": 1,
                "hit_a_count": 0,
                "hit_b_count": 0,
                "hit_c_count": 1,
                "both_hit_count": 0,
                "multi_hit_count": 0,
                "dedup_hit_count": 1,
                "passed_threshold_count": 1,
                "displayed_count": 1,
            },
            "items": [{"stock_code": "000001", "rank": 1}],
            "_all_hits": [_hit()],
        },
    )

    result = watch.replay_volume_price_watch_duckdb("unused.duckdb", include_trade_details=True)

    assert result["replay_params"]["enable_c"] is True
    assert result["daily_averages"]["hit_c"] == 1.0
    assert result["daily_averages"]["pattern_counts"]["C"] == 1.0
    assert result["score_distribution"]["path_c"]["count"] == 1
    assert result["outcomes"]["tuning"]["path_c"]["sample_count"] == 1
    assert result["payoff_summary"]["tuning"]["by_cost_bps"]["20bps"]["displayed_c"]["sample_count"] == 1
