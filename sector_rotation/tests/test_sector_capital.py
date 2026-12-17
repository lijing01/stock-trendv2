"""Offline unit & integration tests for M4-1 sector capital data foundation."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sector_rotation.config import Config
from sector_rotation.services.breadth import detect_limit_flags, infer_price_limit_ratio
from sector_rotation.services.calendar import SHANGHAI
from sector_rotation.services.clustering import ClusteringResult, ConceptCluster
from sector_rotation.services.intraday_selection import IntradayMarketSnapshot
from sector_rotation.services.members_sync import sync_market_capital_snapshot
from sector_rotation.services.sector_capital import (
    build_intraday_sector_capital_snapshot,
    build_sector_member_details,
    compute_sector_capital_batch,
    load_pit_members_and_names,
    normalize_full_a_quotes,
    persist_sector_capital_close,
    persist_sector_capital_intraday,
    sync_sector_capital_close_snapshot,
)
from sector_rotation.storage.repository import SectorRepository


def _base_quotes() -> list[dict[str, Any]]:
    return [
        {
            "code": "600519",
            "name": "贵州茅台",
            "market": 1,
            "pre_close": 100.0,
            "open": 101.0,
            "high": 106.0,
            "low": 100.0,
            "close": 105.0,  # +5.0%
            "vol": 100000.0,
            "amount": 1_000_000_000.0,  # 10亿
            "turnover": 1.2,
            "main_net_amount": 200_000_000.0,  # +2亿
            "server_update_date": 20261217,
            "server_update_time": 103005,
        },
        {
            "code": "302132",
            "name": "中航成飞",
            "market": 0,
            "pre_close": 50.0,
            "open": 52.0,
            "high": 60.0,
            "low": 51.0,
            "close": 60.0,  # +20.0% ChiNext 302 limit-up
            "vol": 100000.0,
            "amount": 500_000_000.0,  # 5亿
            "turnover": 6.5,
            "main_net_amount": 100_000_000.0,  # +1亿
            "server_update_date": 20261217,
            "server_update_time": 103005,
        },
        {
            "code": "000001",
            "name": "平安银行",
            "market": 0,
            "pre_close": 10.0,
            "open": 9.9,
            "high": 10.0,
            "low": 9.7,
            "close": 9.8,  # -2.0%
            "vol": 200000.0,
            "amount": 200_000_000.0,  # 2亿
            "turnover": 0.8,
            "main_net_amount": -50_000_000.0,  # -0.5亿
            "server_update_date": 20261217,
            "server_update_time": 103005,
        },
        {
            "code": "920876",
            "name": "慧为智能",
            "market": 2,
            "pre_close": 20.0,
            "open": 21.0,
            "high": 26.0,
            "low": 20.5,
            "close": 26.0,  # +30.0% BSE limit-up
            "vol": 50000.0,
            "amount": 300_000_000.0,  # 3亿
            "turnover": 15.0,
            "main_net_amount": 0.0,  # BSE protocol returns 0.0 -> must isolate!
            "server_update_date": 20261217,
            "server_update_time": 103001,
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
            "amount": 0.0,
            "turnover": 0.0,
            "main_net_amount": 0.0,
            "server_update_date": 20261217,
            "server_update_time": 1,
        },
        {
            "code": "002512",
            "name": "ST达华",
            "market": 0,
            "pre_close": 0.0,  # missing quote pre_close -> test db_fallback
            "open": 4.0,
            "high": 4.1,
            "low": 3.8,
            "close": 3.8,
            "vol": 40000.0,
            "amount": 16_000_000.0,
            "turnover": 2.1,
            "main_net_amount": None,  # missing capital -> NEVER zero-fill
            "server_update_date": 20261217,
            "server_update_time": 103005,
        },
        {
            "code": "600036",
            "name": "招商银行",
            "market": 1,
            "pre_close": 40.0,
            "open": 40.0,
            "high": 41.0,
            "low": 39.8,
            "close": 40.8,  # +2.0%
            "vol": 150000.0,
            "amount": 600_000_000.0,  # 6亿
            "turnover": 0.5,
            "main_net_amount": 60_000_000.0,  # +0.6亿
            "server_update_date": 20261217,
            "server_update_time": 103005,
        },
    ]


def test_chinext_302_limit_ratio():
    assert infer_price_limit_ratio("302132", "中航成飞", 0) == 0.20
    up, down = detect_limit_flags("302132", 60.0, 50.0, stock_name="中航成飞", market=0)
    assert up is True and down is False
    # 10% gain on 302132 must NOT be flagged as limit-up
    up10, _ = detect_limit_flags("302132", 55.0, 50.0, stock_name="中航成飞", market=0)
    assert up10 is False


def test_normalize_quotes_bse_isolation_fallback_and_dedup():
    quotes = _base_quotes() + [dict(_base_quotes()[0])]  # duplicate 600519
    by_code, bench, dup_count = normalize_full_a_quotes(
        quotes,
        trade_date=date(2026, 12, 17),
        prev_close_fallback={"600519": 102.0, "002512": 4.0},
        treat_bse_zero_capital_as_missing=True,
    )

    assert dup_count == 1
    assert bench.total_stocks == 7
    assert bench.active_stocks == 6
    assert bench.suspended_stocks == 1
    assert bench.bse_unavailable_stocks == 1
    assert bench.capital_valid_stocks == 4  # 600519, 302132, 000001, 600036

    # Quote pre_close takes precedence over db_fallback for 600519
    assert by_code["600519"].pre_close == 100.0
    assert by_code["600519"].pre_close_source == "quote"

    # Missing quote pre_close falls back cleanly for 002512
    assert by_code["002512"].pre_close == 4.0
    assert by_code["002512"].pre_close_source == "db_fallback"
    assert by_code["002512"].pct_change == pytest.approx(-0.05)
    assert by_code["002512"].capital_available is False
    assert by_code["002512"].main_net_amount is None
    assert by_code["002512"].capital_unavailable_reason == "missing_field"

    # BSE 0.0 isolated as unavailable
    assert by_code["920876"].board == "BSE"
    assert by_code["920876"].capital_available is False
    assert by_code["920876"].main_net_amount is None
    assert by_code["920876"].capital_unavailable_reason == "bse_unsupported"

    # 302132 classified as CHINEXT & limit-up detected at +20%
    assert by_code["302132"].board == "CHINEXT"
    assert by_code["302132"].is_limit_up is True


def test_compute_sector_capital_batch_metrics_overlap_and_missing_values():
    quotes = _base_quotes()
    members_by_type = {
        "industry": {
            # Mixed sector: 302132 (+20%, +1亿/5亿), 920876 (BSE +30%, unavail/3亿), 688001 (suspended), 999999 (unquoted)
            "881001": ["302132", "920876", "688001", "999999"],
            # Missing-only capital sector -> MUST stay None
            "881002": ["002512"],
            # Multi-stock sector: 600519 (+2亿/10亿), 600036 (+0.6亿/6亿), 000001 (-0.5亿/2亿)
            "881003": ["600519", "600036", "000001"],
        },
        "concept": {
            "880001": ["600519", "302132", "920876"],
            "880002": ["600519", "302132", "600036"],
        },
    }
    names_by_type = {
        "industry": {"881001": "军工科技", "881002": "ST测试", "881003": "价值核心"},
        "concept": {"880001": "概念A", "880002": "概念B"},
    }
    fake_cluster = ConceptCluster(
        cluster_id="CL-001",
        cluster_rank=1,
        representative_id="880001",
        representative_name="概念A",
        representative_score=88.0,
        persistence_passed=True,
        weight_distorted=False,
        distortion_reasons=(),
        member_concept_ids=("880001", "880002"),
        member_concept_names=("概念A", "概念B"),
        union_stock_codes=("600519", "302132", "920876", "600036"),
        max_internal_jaccard=0.5,
        avg_internal_return_corr=0.9,
        linked_clusters=(),
    )
    clustering_res = ClusteringResult(
        status="clustered",
        cluster_threshold=0.60,
        linked_threshold=0.30,
        clusters=(fake_cluster,),
        concept_to_cluster={"880001": "CL-001", "880002": "CL-001"},
        stock_to_clusters={"600519": ("CL-001",)},
    )

    batch = compute_sector_capital_batch(
        quotes,
        members_by_type,
        names_by_type,
        trade_date=date(2026, 12, 17),
        mode="intraday",
        captured_at=datetime(2026, 12, 17, 10, 30, tzinfo=SHANGHAI),
        prev_close_fallback={"002512": 4.0},
        clustering_result=clustering_res,
        jaccard_overlap_threshold=0.30,
    )

    hy = {s.sector_id: s for s in batch.by_type["industry"]}
    gn = {s.sector_id: s for s in batch.by_type["concept"]}

    # 881001: quote_coverage = 3/4, active = 2, BSE isolated -> net_inflow_ratio = 1亿 / 5亿 = 0.20 (NOT 1亿 / 8亿!)
    s1 = hy["881001"]
    assert s1.member_count == 4
    assert s1.quoted_count == 3
    assert s1.quote_coverage == pytest.approx(0.75)
    assert s1.active_count == 2
    assert s1.suspended_count == 1
    assert s1.capital_valid_count == 1
    assert s1.capital_unavailable_bse_count == 1
    assert s1.same_scope_amount == pytest.approx(500_000_000.0)
    assert s1.total_active_amount == pytest.approx(800_000_000.0)
    assert s1.net_inflow_ratio == pytest.approx(0.20)
    assert s1.capital_inflow_breadth == pytest.approx(1.0)
    assert s1.limit_up_count == 2
    assert s1.limit_up_density == pytest.approx(1.0)
    assert s1.equal_weight_pct == pytest.approx(25.0)
    assert s1.relative_strength_pct == pytest.approx(25.0 - batch.market_benchmark.active_equal_weight_pct)
    assert s1.gain_leader.stock_code == "920876"
    assert s1.gain_leader.main_net_amount is None  # BSE leader never displays 0.0
    assert s1.capital_leader.stock_code == "302132"
    assert s1.turnover_core.stock_code == "302132"
    assert s1.data_status == "low_quote_coverage"

    # 881002: missing capital stays None
    s2 = hy["881002"]
    assert s2.main_net_amount is None
    assert s2.net_inflow_ratio is None
    assert s2.capital_inflow_breadth is None
    assert s2.top3_positive_concentration is None
    assert s2.capital_leader is None
    assert s2.data_status == "capital_missing"

    # 881003: net = +2.1亿, same_scope = 18亿, breadth = 2/3, top3_pos_conc = 1.0
    s3 = hy["881003"]
    assert s3.main_net_amount == pytest.approx(210_000_000.0)
    assert s3.net_inflow_ratio == pytest.approx(210_000_000.0 / 1_800_000_000.0)
    assert s3.capital_inflow_breadth == pytest.approx(2 / 3)
    assert s3.top3_positive_concentration == pytest.approx(1.0)
    assert s3.data_status == "ok"

    # Concept overlap annotations: Jaccard peer (2/4 = 0.50 >= 0.30), cluster_id, shared capital leader 600519
    assert batch.overlap_summary["concept_capital_additive"] is False
    assert batch.overlap_summary["concept_amount_overlap_multiplier"] > 1.0
    c1 = gn["880001"]
    assert c1.overlap_info["cluster_id"] == "CL-001"
    assert c1.overlap_info["shared_capital_leader_count"] == 2
    assert "概念B" in c1.overlap_info["shared_capital_leader_peers"]
    assert c1.overlap_info["overlap_peers"][0]["sector_id"] == "880002"
    assert c1.overlap_info["overlap_peers"][0]["jaccard"] == pytest.approx(0.5)


def test_consecutive_snapshot_deltas_and_stale_guard():
    quotes1 = _base_quotes()
    members = {"industry": {"881003": ["600519", "600036", "000001"], "881002": ["002512"]}, "concept": {}}
    names = {"industry": {"881003": "价值核心", "881002": "ST测试"}, "concept": {}}

    b1 = compute_sector_capital_batch(
        quotes1, members, names,
        trade_date=date(2026, 12, 17),
        captured_at=datetime(2026, 12, 17, 10, 30, tzinfo=SHANGHAI),
    )
    assert all(s.delta_status == "insufficient_history" for s in b1.by_type["industry"])

    # Unchanged snapshot -> stale_unchanged, deltas stay None
    b_stale = compute_sector_capital_batch(
        quotes1, members, names,
        trade_date=date(2026, 12, 17),
        captured_at=datetime(2026, 12, 17, 10, 31, tzinfo=SHANGHAI),
        previous_batch=b1,
    )
    hy_stale = {s.sector_id: s for s in b_stale.by_type["industry"]}
    assert hy_stale["881003"].delta_status == "stale_unchanged"
    assert hy_stale["881003"].delta_main_net_amount is None

    # Active tick: 600519 inflow rises +50M
    quotes2 = [dict(r) for r in quotes1]
    quotes2[0]["main_net_amount"] = 250_000_000.0
    quotes2[0]["amount"] = 1_050_000_000.0
    quotes2[0]["server_update_time"] = 103105
    b2 = compute_sector_capital_batch(
        quotes2, members, names,
        trade_date=date(2026, 12, 17),
        captured_at=datetime(2026, 12, 17, 10, 31, tzinfo=SHANGHAI),
        previous_batch=b1,
    )
    hy2 = {s.sector_id: s for s in b2.by_type["industry"]}
    assert hy2["881003"].delta_status == "ok"
    assert hy2["881003"].delta_main_net_amount == pytest.approx(50_000_000.0)
    assert hy2["881003"].delta_seconds == pytest.approx(60.0)
    # Missing capital sector stays missing_capital
    assert hy2["881002"].delta_status == "missing_capital"
    assert hy2["881002"].delta_main_net_amount is None


def test_build_sector_member_details_sorting_places_none_last():
    by_code, _, _ = normalize_full_a_quotes(
        _base_quotes(),
        trade_date=date(2026, 12, 17),
        prev_close_fallback={"002512": 4.0},
    )
    codes = ["600519", "000001", "920876", "002512", "999999"]

    desc = build_sector_member_details(codes, by_code, sort_by="main_net_amount", descending=True)
    assert [r["stock_code"] for r in desc[:2]] == ["600519", "000001"]
    # BSE (920876), missing capital (002512), unquoted (999999) all have None -> strictly at tail
    assert all(r["main_net_amount"] is None for r in desc[2:])

    asc = build_sector_member_details(codes, by_code, sort_by="main_net_amount", descending=False)
    assert [r["stock_code"] for r in asc[:2]] == ["000001", "600519"]
    assert all(r["main_net_amount"] is None for r in asc[2:])


def test_storage_close_and_intraday_isolation_and_pit_queries(tmp_path: Path):
    db_path = tmp_path / "m4_1_test.duckdb"
    repo = SectorRepository(db_path)
    try:
        t1 = date(2026, 12, 16)
        t2 = date(2026, 12, 17)
        obs1 = datetime(2026, 12, 16, 16, 5, tzinfo=SHANGHAI)
        obs2 = datetime(2026, 12, 17, 16, 5, tzinfo=SHANGHAI)

        # Seed PIT members on T1 and T2
        repo.upsert_sector_members_snapshot([
            {"source": "tdx", "sector_type": "industry", "sector_id": "881003", "stock_code": "600519", "trade_date": t1, "observed_at": obs1, "available_at": obs1},
            {"source": "tdx", "sector_type": "industry", "sector_id": "881003", "stock_code": "000001", "trade_date": t1, "observed_at": obs1, "available_at": obs1},
            {"source": "tdx", "sector_type": "concept", "sector_id": "880001", "stock_code": "600519", "trade_date": t1, "observed_at": obs1, "available_at": obs1},
            {"source": "tdx", "sector_type": "industry", "sector_id": "881003", "stock_code": "600519", "trade_date": t2, "observed_at": obs2, "available_at": obs2},
            {"source": "tdx", "sector_type": "industry", "sector_id": "881003", "stock_code": "000001", "trade_date": t2, "observed_at": obs2, "available_at": obs2},
            {"source": "tdx", "sector_type": "industry", "sector_id": "881002", "stock_code": "002512", "trade_date": t2, "observed_at": obs2, "available_at": obs2},
            {"source": "tdx", "sector_type": "concept", "sector_id": "880001", "stock_code": "600519", "trade_date": t2, "observed_at": obs2, "available_at": obs2},
        ])
        repo.db.executemany(
            "INSERT INTO sector_info VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("tdx", "industry", "881003", "价值核心", t1, t2),
                ("tdx", "industry", "881002", "ST测试", t2, t2),
                ("tdx", "concept", "880001", "概念A", t1, t2),
            ],
        )

        # 1. Intraday snapshot persisted -> ONLY sector_capital_intraday written, NEVER sector_capital_daily
        members_i, names_i, pit_d, pit_s = load_pit_members_and_names(
            repo, trade_date=t2, as_of=datetime(2026, 12, 17, 10, 30, tzinfo=SHANGHAI), allow_latest_prior=True
        )
        assert pit_d == t1
        assert pit_s == "prior_close_pit_members"

        b_intraday_1 = compute_sector_capital_batch(
            _base_quotes(), members_i, names_i,
            trade_date=t2, mode="intraday",
            captured_at=datetime(2026, 12, 17, 10, 30, tzinfo=SHANGHAI),
            pit_members_date=pit_d, pit_status=pit_s,
        )
        # Pre-16:00 close persist MUST be rejected
        rej = persist_sector_capital_close(repo, b_intraday_1)
        assert rej["written"] is False
        assert rej["reason"] == "not_final_date"

        res_i1 = persist_sector_capital_intraday(repo, b_intraday_1)
        assert res_i1["written"] is True
        assert repo.sector_capital_on_date("tdx", "industry", t2) == []  # close table untouched!

        # Unchanged second intraday snapshot skipped automatically
        b_intraday_stale = compute_sector_capital_batch(
            _base_quotes(), members_i, names_i,
            trade_date=t2, mode="intraday",
            captured_at=datetime(2026, 12, 17, 10, 31, tzinfo=SHANGHAI),
            pit_members_date=pit_d, pit_status=pit_s,
            previous_batch=b_intraday_1,
        )
        res_stale = persist_sector_capital_intraday(repo, b_intraday_stale)
        assert res_stale["written"] is False
        assert res_stale["reason"] == "stale_unchanged_skipped"

        # Changed intraday snapshot written with DB-linked delta
        q2 = [dict(r) for r in _base_quotes()]
        q2[0]["main_net_amount"] = 260_000_000.0
        q2[0]["server_update_time"] = 103500
        snap2 = IntradayMarketSnapshot(
            quote_time=datetime(2026, 12, 17, 10, 35, tzinfo=SHANGHAI),
            stock_quotes=tuple(q2),
            benchmark_close=4000.0,
        )
        b_intraday_2 = build_intraday_sector_capital_snapshot(
            repo, snap2, trade_date=t2, persist_intraday=True
        )
        hy_i2 = {s.sector_id: s for s in b_intraday_2.by_type["industry"]}
        assert hy_i2["881003"].delta_status == "ok"
        assert hy_i2["881003"].delta_main_net_amount == pytest.approx(60_000_000.0)
        series = repo.sector_capital_intraday_series("tdx", "industry", t2, sector_id="881003")
        assert len(series) == 2

        # 2. Close snapshot persisted after 16:00 via sync_sector_capital_close_snapshot
        close_quotes = [dict(r, server_update_date=20261217, server_update_time=153306) for r in _base_quotes()]
        batch_c, res_c = sync_sector_capital_close_snapshot(
            repo,
            trade_date=t2,
            now=datetime(2026, 12, 17, 16, 15, tzinfo=SHANGHAI),
            quote_records=close_quotes,
            config=Config(sector_capital_min_coverage=0.75),
        )
        assert batch_c is not None
        assert res_c["written"] is True
        assert res_c["industry_rows"] == 2
        assert res_c["concept_rows"] == 1

        # PIT visibility check: invisible before 16:00, visible at 16:05
        assert repo.sector_capital_on_date("tdx", "industry", t2, as_of=datetime(2026, 12, 17, 15, 59, tzinfo=SHANGHAI)) == []
        loaded_hy = repo.sector_capital_on_date("tdx", "industry", t2, as_of=datetime(2026, 12, 17, 16, 5, tzinfo=SHANGHAI))
        by_sid = {r["sector_id"]: r for r in loaded_hy}
        assert by_sid["881003"]["main_net_amount"] == pytest.approx(150_000_000.0)
        # Missing capital sector preserved as None in DuckDB (never zero-filled)
        assert by_sid["881002"]["main_net_amount"] is None
        assert by_sid["881002"]["net_inflow_ratio"] is None

        hist = repo.sector_capital_history("tdx", "industry", end_date=t2, limit_days=5)
        assert len(hist) == 2
    finally:
        repo.close()


def test_sync_market_capital_snapshot_fills_both_tables_in_one_call_and_intraday_is_readonly(tmp_path: Path):
    db_path = tmp_path / "m4_1_shared.duckdb"
    t_day = date(2026, 12, 17)
    obs = datetime(2026, 12, 17, 16, 5, tzinfo=SHANGHAI)

    repo = SectorRepository(db_path)
    try:
        repo.upsert_sector_members_snapshot([
            {"source": "tdx", "sector_type": "industry", "sector_id": "881003", "stock_code": "600519", "trade_date": t_day, "observed_at": obs, "available_at": obs},
            {"source": "tdx", "sector_type": "industry", "sector_id": "881003", "stock_code": "600036", "trade_date": t_day, "observed_at": obs, "available_at": obs},
            {"source": "tdx", "sector_type": "concept", "sector_id": "880001", "stock_code": "600519", "trade_date": t_day, "observed_at": obs, "available_at": obs},
        ])
        repo.db.executemany(
            "INSERT INTO sector_info VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("tdx", "industry", "881003", "价值核心", t_day, t_day),
                ("tdx", "concept", "880001", "概念A", t_day, t_day),
            ],
        )

        # Quotes with >80% non-zero capital so both market_capital_daily & sector_capital_daily write
        quotes = [
            {"code": "600519", "name": "贵州茅台", "market": 1, "pre_close": 100.0, "open": 100.0, "high": 105.0, "low": 99.0, "close": 105.0, "vol": 10000.0, "amount": 1e9, "turnover": 1.0, "main_net_amount": 2e8, "server_update_date": 20261217, "server_update_time": 153002},
            {"code": "600036", "name": "招商银行", "market": 1, "pre_close": 40.0, "open": 40.0, "high": 41.0, "low": 39.5, "close": 40.8, "vol": 10000.0, "amount": 6e8, "turnover": 0.5, "main_net_amount": 6e7, "server_update_date": 20261217, "server_update_time": 153002},
        ]

        class _CountingClient:
            def __init__(self):
                self.calls = 0

            def get_stock_quotes_list(self, category: Any, count: int = 6500, fields: Any = None):
                self.calls += 1
                return quotes

        fake = _CountingClient()
        res = sync_market_capital_snapshot(
            repo,
            trade_date=t_day,
            now=datetime(2026, 12, 17, 16, 10, tzinfo=SHANGHAI),
            client=fake,
            config=Config(),
        )
        assert fake.calls == 1  # single shared full-A request!
        assert res["written"] is True
        assert res["sector_capital"]["written"] is True
        assert len(repo.sector_capital_on_date("tdx", "industry", t_day)) == 1
        assert len(repo.sector_capital_on_date("tdx", "concept", t_day)) == 1
    finally:
        repo.close()

    # Verify read-only intraday reuse never touches DuckDB file
    mtime_before = db_path.stat().st_mtime_ns
    ro_repo = SectorRepository(db_path, read_only=True)
    try:
        snap = IntradayMarketSnapshot(
            quote_time=datetime(2026, 12, 18, 10, 30, tzinfo=SHANGHAI),
            stock_quotes=tuple(_base_quotes()),
            benchmark_close=4000.0,
        )
        batch = build_intraday_sector_capital_snapshot(
            ro_repo, snap, trade_date=date(2026, 12, 18), persist_intraday=False
        )
        assert batch.pit_members_date == t_day
        assert batch.pit_status == "prior_close_pit_members"
        assert len(batch.by_type["industry"]) == 1
        assert len(batch.by_type["concept"]) == 1
    finally:
        ro_repo.close()
    assert db_path.stat().st_mtime_ns == mtime_before
