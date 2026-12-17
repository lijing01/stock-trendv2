"""Offline unit tests for M4-0 TDX capital & intraday quote probe."""

from __future__ import annotations

from datetime import date, datetime
import json
from pathlib import Path
from typing import Any

import duckdb
import pytest

from sector_rotation.benchmarks.tdx_m4_capital_probe import (
    aggregate_sector_capital_sample,
    analyze_quote_fields,
    classify_board,
    compare_consecutive_snapshots,
    cross_check_capital_flow,
    derive_missing_field_rules,
    detect_session_phase,
    render_probe_markdown,
    run_m4_probe,
)
from sector_rotation.services.calendar import SHANGHAI


def _sample_quotes() -> list[dict[str, Any]]:
    return [
        {
            "code": "600519",
            "name": "贵州茅台",
            "market": 1,
            "pre_close": 1500.0,
            "open": 1505.0,
            "high": 1525.0,
            "low": 1495.0,
            "close": 1515.0,
            "vol": 20000.0,  # hands (2,000,000 shares)
            "vol_ratio": 1.2,
            "amount": 3_020_000_000.0,  # VWAP = 1510.0 in [1495, 1525]
            "float_shares": 125619.78,  # 10k shares -> expected turnover = 20000/125619.78 = 0.15921%
            "turnover": 0.1592,
            "speed_pct": 0.1,
            "main_net_amount": 302_000_000.0,  # +10% of amount
            "main_net_ratio": 1.5,  # intentionally mismatched raw ratio
            "main_net_5m_amount": 15_000_000.0,
            "main_buy_net_amount": -50_000_000.0,  # intentionally opposite sign
            "retail_net_amount": -120.5,
            "server_update_date": 20261217,
            "server_update_time": 153002,
        },
        {
            "code": "302132",
            "name": "中航成飞",
            "market": 0,
            "pre_close": 50.0,
            "open": 51.0,
            "high": 60.0,
            "low": 50.5,
            "close": 60.0,  # +20% ChiNext limit-up
            "vol": 100000.0,
            "vol_ratio": 2.0,
            "amount": 550_000_000.0,  # VWAP = 55.0
            "float_shares": 20000.0,  # expected turnover = 5.0%
            "turnover": 5.0,
            "speed_pct": 0.5,
            "main_net_amount": 110_000_000.0,  # +20% of amount
            "main_net_ratio": 2.1,
            "main_net_5m_amount": 20_000_000.0,
            "main_buy_net_amount": 90_000_000.0,
            "retail_net_amount": -220.0,
            "server_update_date": 20261217,
            "server_update_time": 153306,
        },
        {
            "code": "000001",
            "name": "平安银行",
            "market": 0,
            "pre_close": 10.0,
            "open": 9.9,
            "high": 10.1,
            "low": 9.7,
            "close": 9.8,
            "vol": 200000.0,
            "vol_ratio": 0.9,
            "amount": 198_000_000.0,  # VWAP = 9.9
            "float_shares": 100000.0,  # expected turnover = 2.0%
            "turnover": 2.0,
            "speed_pct": -0.2,
            "main_net_amount": -40_000_000.0,
            "main_net_ratio": -0.8,
            "main_net_5m_amount": -5_000_000.0,
            "main_buy_net_amount": -60_000_000.0,
            "retail_net_amount": 80.0,
            "server_update_date": 20261217,
            "server_update_time": 153306,
        },
        {
            "code": "920876",
            "name": "慧为智能",
            "market": 2,
            "pre_close": 20.0,
            "open": 21.0,
            "high": 26.0,
            "low": 20.5,
            "close": 26.0,  # +30% BSE limit-up
            "vol": 50000.0,
            "vol_ratio": 3.0,
            "amount": 120_000_000.0,  # VWAP = 24.0
            "float_shares": 4000.0,  # expected turnover = 12.5%
            "turnover": 12.5,
            "speed_pct": 1.2,
            "main_net_amount": 0.0,  # BSE protocol returns 0.0
            "main_net_ratio": 0.0,
            "main_net_5m_amount": 0.0,
            "main_buy_net_amount": 0.0,
            "retail_net_amount": 0.0,
            "server_update_date": 20261217,
            "server_update_time": 150001,
        },
        {
            "code": "688001",
            "name": "华兴源创",
            "market": 1,
            "pre_close": 30.0,
            "open": 0.0,
            "high": 0.0,
            "low": 0.0,
            "close": 0.0,  # suspended
            "vol": 0.0,
            "vol_ratio": 0.0,
            "amount": 0.0,
            "float_shares": 10000.0,
            "turnover": 0.0,
            "speed_pct": 0.0,
            "main_net_amount": 0.0,
            "main_net_ratio": 0.0,
            "main_net_5m_amount": 0.0,
            "main_buy_net_amount": 0.0,
            "retail_net_amount": 0.0,
            "server_update_date": 20261217,
            "server_update_time": 1,
        },
        {
            "code": "002512",
            "name": "ST达华",
            "market": 0,
            "pre_close": 4.0,
            "open": 4.0,
            "high": 4.2,
            "low": 3.8,
            "close": 3.8,
            "vol": 50000.0,
            "vol_ratio": 1.1,
            "amount": 19_500_000.0,  # VWAP = 3.9
            "float_shares": 25000.0,
            "turnover": 2.0,
            "speed_pct": -0.1,
            "main_net_amount": None,  # explicitly missing capital -> MUST NOT zero-fill
            "main_net_ratio": None,
            "main_net_5m_amount": None,
            "main_buy_net_amount": None,
            "retail_net_amount": None,
            "server_update_date": 20261217,
            "server_update_time": 153306,
        },
    ]


def test_classify_board_and_session_phase():
    assert classify_board("600519", 1) == "SH_MAIN"
    assert classify_board("000001", 0) == "SZ_MAIN"
    assert classify_board("300750", 0) == "CHINEXT"
    assert classify_board("301236", 0) == "CHINEXT"
    assert classify_board("302132", 0) == "CHINEXT"
    assert classify_board("688981", 1) == "STAR"
    assert classify_board("920876", 2) == "BSE"
    assert classify_board("830799", None) == "BSE"

    assert detect_session_phase(datetime(2026, 12, 17, 9, 20, tzinfo=SHANGHAI)) == "call_auction"
    assert detect_session_phase(datetime(2026, 12, 17, 10, 30, tzinfo=SHANGHAI)) == "intraday_morning"
    assert detect_session_phase(datetime(2026, 12, 17, 12, 0, tzinfo=SHANGHAI)) == "lunch_break"
    assert detect_session_phase(datetime(2026, 12, 17, 14, 15, tzinfo=SHANGHAI)) == "intraday_afternoon"
    assert detect_session_phase(datetime(2026, 12, 17, 16, 30, tzinfo=SHANGHAI)) == "post_close"
    assert detect_session_phase(datetime(2026, 12, 19, 10, 0, tzinfo=SHANGHAI)) == "weekend"


def test_analyze_quote_fields_units_boards_and_semantics():
    quotes = _sample_quotes()
    # Provide DB prev_close with one ex-rights diff on 600519 (1510 vs 1500)
    prev_close_map = {
        "600519": 1510.0,
        "302132": 50.0,
        "000001": 10.0,
        "920876": 20.0,
        "688001": 30.0,
        "002512": 4.0,
    }
    report = analyze_quote_fields(
        quotes,
        prev_close_map=prev_close_map,
        target_date=date(2026, 12, 17),
    )

    assert report["total_unique_stocks"] == 6
    assert report["active_stocks"] == 5
    assert report["suspended_stocks"] == 1
    assert report["duplicate_code_rows"] == 0

    # Turnover verified 100% as percent (0-100)
    assert report["turnover_check"]["inferred_unit"] == "percent_0_to_100"
    assert report["turnover_check"]["compared_stocks"] == 5
    assert report["turnover_check"]["within_1pct_ratio"] == 1.0

    # Amount / vol verified 100% via VWAP in [low, high]
    assert report["amount_check"]["vwap_checked_stocks"] == 5
    assert report["amount_check"]["vwap_in_low_high_ratio"] == 1.0

    # Board stratification catches BSE 0.0% capital and ChiNext 302132
    assert report["by_board"]["BSE"]["main_net_non_zero_ratio"] == 0.0
    assert report["by_board"]["CHINEXT"]["count"] == 1
    assert report["by_board"]["ST"]["count"] == 1
    assert report["by_board"]["SUSPENDED"]["count"] == 1

    # Semantics audit flags mismatched raw main_net_ratio & opposite-sign main_buy_net_amount
    sem = report["capital_field_semantics"]
    assert sem["main_net_ratio_within_0_5pct_ratio"] == 0.0
    assert sem["main_buy_net_vs_main_net_sign_match_ratio"] == pytest.approx(2 / 3, rel=1e-3)
    assert sem["recommendation"] == "compute_from_main_net_amount_and_amount"

    # pre_close diff detects exact 1 ex-rights diff
    pc = report["pre_close_check"]
    assert pc["compared_stocks"] == 6
    assert pc["diff_count"] == 1
    assert pc["diff_samples"][0]["code"] == "600519"

    # Timestamp check
    ts = report["timestamp_check"]
    assert ts["dominant_server_update_date"] == "2026-12-17"
    assert ts["stale_date_count"] == 0


def test_cross_check_capital_flow():
    quote_by_code = {
        "600519": {"code": "600519", "name": "贵州茅台", "board": "SH_MAIN", "main_net_amount": 302_000_000.0},
        "000001": {"code": "000001", "name": "平安银行", "board": "SZ_MAIN", "main_net_amount": -40_000_000.0},
        "920876": {"code": "920876", "name": "慧为智能", "board": "BSE", "main_net_amount": 0.0},
    }
    flow_by_code = {
        "600519": {"main_in": 900_000_000.0, "main_out": 598_000_000.0, "main_net": 302_000_000.0},
        "000001": {"main_in": 100_000_000.0, "main_out": 140_000_000.0, "main_net": -40_000_000.0},
        "920876": {"main_in": 0.0, "main_out": 0.0, "main_net": 0.0},
    }
    res = cross_check_capital_flow(quote_by_code, flow_by_code)
    assert res["sampled_stocks"] == 3
    assert res["compared_non_zero_stocks"] == 2
    assert res["sign_match_count"] == 2
    assert res["exact_match_ratio"] == 1.0


def test_aggregate_sector_capital_bse_isolation_and_no_zero_fill():
    quotes = _sample_quotes()
    members_by_type = {
        "industry": {
            # Mixed sector: 302132 (valid +1.1亿, amt 5.5亿), 920876 (BSE 0.0 -> isolated, amt 1.2亿), 688001 (suspended)
            "881001": ["302132", "920876", "688001"],
            # Missing-only capital sector: 002512 has None main_net_amount -> must stay None, NOT 0.0
            "881002": ["002512"],
            # Normal two-stock sector: 600519 (+3.02亿 / 30.2亿) + 000001 (-0.40亿 / 1.98亿)
            "881003": ["600519", "000001"],
        },
        "concept": {
            # Overlap concepts sharing 302132 and 600519
            "880001": ["600519", "302132", "920876"],
            "880002": ["600519", "302132", "000001"],
        },
    }
    names_by_type = {
        "industry": {"881001": "国防科技", "881002": "ST测试", "881003": "大消费金融"},
        "concept": {"880001": "核心概念A", "880002": "核心概念B"},
    }
    board_rankings = {
        "industry": [
            {"code": "881001", "main_net_amount": 110_000_000.0, "amount": 670_000_000.0, "up_count": 2, "member_count": 3},
            {"code": "881003", "main_net_amount": 262_000_000.0, "amount": 3_218_000_000.0, "up_count": 1, "member_count": 2},
        ],
        "concept": [
            {"code": "880001", "main_net_amount": 412_000_000.0, "amount": 3_690_000_000.0, "up_count": 3, "member_count": 3},
            {"code": "880002", "main_net_amount": 372_000_000.0, "amount": 3_768_000_000.0, "up_count": 2, "member_count": 3},
        ],
    }

    agg = aggregate_sector_capital_sample(
        quotes,
        members_by_type,
        names_by_type,
        trade_date=date(2026, 12, 17),
        board_rankings=board_rankings,
        treat_bse_zero_capital_as_missing=True,
    )

    hy_map = {s["sector_id"]: s for s in agg["types"]["industry"]["all_sectors"]}

    # 881001: suspended excluded from active; BSE 920876 isolated from capital scope
    s1 = hy_map["881001"]
    assert s1["active_count"] == 2
    assert s1["suspended_count"] == 1
    assert s1["capital_valid_count"] == 1
    assert s1["capital_unavailable_bse_count"] == 1
    assert s1["capital_coverage"] == 0.5
    # net_inflow_ratio uses SAME scope: 110M / 550M = 0.20 (NOT 110M / 670M!)
    assert s1["same_scope_amount_yi"] == 5.5
    assert s1["total_active_amount_yi"] == 6.7
    assert s1["net_inflow_ratio"] == pytest.approx(0.20, abs=1e-5)
    # capital_inflow_breadth uses valid_cap_stocks denominator (1/1 = 1.0, not diluted by BSE)
    assert s1["capital_inflow_breadth"] == 1.0
    # BSE gain_leader must report main_net_yi = None, not 0.0
    assert s1["gain_leader"]["code"] == "920876"
    assert s1["gain_leader"]["main_net_yi"] is None

    # 881002: all-missing capital MUST NOT zero-fill
    s2 = hy_map["881002"]
    assert s2["capital_valid_count"] == 0
    assert s2["main_net_amount"] is None
    assert s2["main_net_amount_yi"] is None
    assert s2["net_inflow_ratio"] is None
    assert s2["capital_inflow_breadth"] is None

    # 881003: exact same-scope net_inflow_ratio
    s3 = hy_map["881003"]
    assert s3["main_net_amount_yi"] == 2.62
    assert s3["net_inflow_ratio"] == pytest.approx(262_000_000.0 / 3_218_000_000.0, abs=1e-4)
    assert s3["capital_inflow_breadth"] == 0.5
    assert s3["top3_positive_concentration"] == 1.0

    # Board ranking cross-check
    hy_rk = agg["types"]["industry"]["board_ranking_cross_check"]
    assert hy_rk["provided"] is True
    assert hy_rk["paired_sectors"] == 2
    assert hy_rk["main_net_corr"] == 1.0

    # Concept overlap multiplier > 1.0 and shared capital leader detected
    gn = agg["types"]["concept"]
    assert gn["amount_overlap_multiplier_vs_market"] > 1.5
    assert any("600519" in item["stock"] for item in gn["shared_capital_leaders_top5"])


def test_compare_consecutive_snapshots():
    snap1 = _sample_quotes()
    snap2 = [dict(r) for r in snap1]
    # Mutate 600519 to simulate live intraday tick
    snap2[0]["close"] = 1520.0
    snap2[0]["amount"] = 3_050_000_000.0
    snap2[0]["main_net_amount"] = 312_000_000.0
    snap2[0]["server_update_time"] = 103105

    cmp = compare_consecutive_snapshots(
        snap1,
        snap2,
        trade_date=date(2026, 12, 17),
        snap1_at=datetime(2026, 12, 17, 10, 30, tzinfo=SHANGHAI),
        snap2_at=datetime(2026, 12, 17, 10, 31, tzinfo=SHANGHAI),
    )
    assert cmp["common_stocks"] == 6
    assert cmp["update_time_changed_count"] == 1
    assert cmp["price_changed_count"] == 1
    assert cmp["amount_changed_count"] == 1
    assert cmp["main_net_changed_count"] == 1
    assert cmp["market_main_net_delta_yi"] == pytest.approx(0.10, abs=1e-4)
    assert cmp["top_main_net_deltas"][0]["code"] == "600519"


def test_run_m4_probe_end_to_end_readonly_duckdb(tmp_path: Path):
    # Create a tiny DuckDB with PIT members, sector_info, and stock_daily
    db_path = tmp_path / "probe_test.duckdb"
    con = duckdb.connect(str(db_path))
    try:
        con.execute(
            """CREATE TABLE sector_members (
                source VARCHAR, sector_type VARCHAR, sector_id VARCHAR,
                stock_code VARCHAR, trade_date DATE
            )"""
        )
        con.execute(
            """CREATE TABLE sector_info (
                source VARCHAR, sector_type VARCHAR, sector_id VARCHAR, sector_name VARCHAR
            )"""
        )
        con.execute(
            """CREATE TABLE sector_daily (
                source VARCHAR, sector_type VARCHAR, sector_id VARCHAR, sector_name VARCHAR, trade_date DATE
            )"""
        )
        con.execute(
            """CREATE TABLE stock_daily (
                source VARCHAR, stock_code VARCHAR, trade_date DATE, close DOUBLE, status VARCHAR
            )"""
        )
        con.executemany(
            "INSERT INTO sector_members VALUES (?, ?, ?, ?, ?)",
            [
                ("tdx", "industry", "881001", "600519", date(2026, 12, 16)),
                ("tdx", "industry", "881001", "302132", date(2026, 12, 16)),
                ("tdx", "industry", "881001", "920876", date(2026, 12, 16)),
                ("tdx", "concept", "880001", "600519", date(2026, 12, 16)),
                ("tdx", "concept", "880001", "302132", date(2026, 12, 16)),
            ],
        )
        con.executemany(
            "INSERT INTO sector_info VALUES (?, ?, ?, ?)",
            [
                ("tdx", "industry", "881001", "白酒科技"),
                ("tdx", "concept", "880001", "测试概念"),
            ],
        )
        con.executemany(
            "INSERT INTO stock_daily VALUES (?, ?, ?, ?, ?)",
            [
                ("tdx", "600519", date(2026, 12, 16), 1500.0, "final"),
                ("tdx", "302132", date(2026, 12, 16), 50.0, "final"),
                ("tdx", "000001", date(2026, 12, 16), 10.0, "final"),
                ("tdx", "920876", date(2026, 12, 16), 20.0, "final"),
            ],
        )
    finally:
        con.close()

    mtime_before = db_path.stat().st_mtime_ns
    quotes = _sample_quotes()

    class _FakeTdxClient:
        host = "fake-tdx"
        port = 7709

        def get_stock_quotes_list(self, category: Any, count: int = 6500, fields: Any = None):
            return [dict(r) for r in quotes]

        def get_capital_flow(self, market: int, code: str):
            q = next((x for x in quotes if x["code"] == code), None)
            mn = float(q["main_net_amount"] or 0.0) if q else 0.0
            return [{"date": "2026-12-17", "main_in": max(mn, 0.0) + 1e7, "main_out": max(-mn, 0.0) + 1e7, "main_net": mn}]

        def get_board_ranking(self, board_type: Any, top_n: int = 200):
            if str(board_type).endswith("HY"):
                return [{"code": "881001", "main_net_amount": 412_000_000.0, "amount": 3_690_000_000.0, "up_count": 3, "member_count": 3}]
            return [{"code": "880001", "main_net_amount": 412_000_000.0, "amount": 3_570_000_000.0, "up_count": 2, "member_count": 2}]

    out_dir = tmp_path / "m4-probe-out"
    summary = run_m4_probe(
        out_dir,
        db_path=db_path,
        snapshots=2,
        interval_sec=0.0,
        capital_flow_sample_size=6,
        now=datetime(2026, 12, 17, 16, 40, tzinfo=SHANGHAI),
        client=_FakeTdxClient(),
    )

    # DB untouched (read-only guarantee)
    assert db_path.stat().st_mtime_ns == mtime_before

    # All 4 reproducible artifacts written and valid
    for fname in ("summary.json", "sample_quotes.json", "sector_aggregation_sample.json", "report.md"):
        assert (out_dir / fname).is_file(), f"Missing artifact {fname}"

    loaded = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
    assert loaded["environment"]["session_phase"] == "post_close"
    assert loaded["environment"]["db_members_date"] == "2026-12-16"
    assert loaded["capital_flow_cross_check"]["exact_match_ratio"] == 1.0
    assert len(loaded["missing_field_rules"]) == 7

    md = (out_dir / "report.md").read_text(encoding="utf-8")
    assert "M4-0 纯 TDX 板块资金与盘中行情数据探测报告" in md
    assert "0x122B vs 0x1218" in md
    assert "bse_zero_capital_isolation" in md
    assert render_probe_markdown(summary) == md
    assert len(derive_missing_field_rules(summary["field_report"], summary["capital_flow_cross_check"], summary["sector_aggregation"])) == 7
