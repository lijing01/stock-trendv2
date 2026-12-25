"""Offline tests for M2 dual-sector scoring, Jaccard clustering, four-quadrant resonance, and stock selector."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import json
from zoneinfo import ZoneInfo
import pytest

from sector_rotation.config import Config
from sector_rotation.services.breadth import SectorBreadth, StockDailyBar
from sector_rotation.services.clustering import cluster_concepts, jaccard_similarity
from sector_rotation.services.dual_scoring import (
    evaluate_weight_distortion,
    score_concept_heat,
    score_industry_strength,
)
from sector_rotation.services.lifecycle import SectorLifecycle, StageObservation, confirm_lifecycle
from sector_rotation.services.resonance import evaluate_dual_resonance
from sector_rotation.services.rotation_report import render_report
from sector_rotation.services.scoring import BenchmarkDaily, SectorDaily, SectorSeries
from sector_rotation.services.stock_selector import (
    build_dual_sector_selection,
    screen_strong_stocks,
)


TZ = ZoneInfo("Asia/Shanghai")


def _days(count: int = 70, start: date = date(2026, 8, 1)) -> list[date]:
    return [start + timedelta(days=i) for i in range(count)]


def _sector_series(
    sector_type: str,
    sector_id: str,
    name: str,
    days: list[date],
    slope: float,
    *,
    recent_amount_mult: float = 2.0,
    tail_pct: float | None = None,
) -> SectorSeries:
    bars = []
    close = 100.0
    for idx, day in enumerate(days):
        prev = close
        step_pct = tail_pct if (tail_pct is not None and idx == len(days) - 1) else slope
        close = prev * (1.0 + step_pct)
        amount = 100.0 * recent_amount_mult if idx >= len(days) - 3 else 100.0
        bars.append(SectorDaily(day, close, amount, step_pct * 100.0))
    return SectorSeries("tdx", sector_type, sector_id, name, tuple(bars))


def _stock_series(
    code: str,
    name: str,
    days: list[date],
    *,
    slope: float = 0.015,
    base_amount: float = 1e8,
    up_mult: float = 1.6,
    down_mult: float = 0.7,
    start_idx: int = 0,
    suspend_last: bool = False,
    climax_drop_last: bool = False,
    alternating_down: bool = True,
) -> list[StockDailyBar]:
    bars = []
    close = 10.0
    for idx in range(start_idx, len(days)):
        day = days[idx]
        prev = close
        is_last = idx == len(days) - 1
        if is_last and climax_drop_last:
            pct = -0.07
            open_p = prev * 1.01
            close = prev * (1.0 + pct)
            amt = base_amount * 3.0
        elif alternating_down and idx >= len(days) - 10 and (idx % 3 == 0) and not is_last:
            pct = -0.005
            open_p = prev
            close = prev * (1.0 + pct)
            amt = base_amount * down_mult
        else:
            pct = slope
            open_p = prev
            close = prev * (1.0 + pct)
            amt = base_amount * up_mult
        vol = 0.0 if (is_last and suspend_last) else amt / max(close, 1.0)
        bars.append(
            StockDailyBar(
                stock_code=code,
                stock_name=name,
                market=1,
                trade_date=day,
                open=open_p,
                high=max(open_p, close) * 1.01,
                low=min(open_p, close) * 0.99,
                close=close,
                pre_close=prev,
                volume=vol,
                amount=0.0 if (is_last and suspend_last) else amt,
            )
        )
    return bars


def test_dual_scoring_formulas_null_propagation_and_weight_distortion():
    days = _days(30)
    as_of = days[-1]
    bench = [BenchmarkDaily(d, 100.0 * (1.001 ** i)) for i, d in enumerate(days)]

    c_strong = _sector_series("concept", "GN1", "AI算力", days, 0.02, recent_amount_mult=3.0)
    c_distorted = _sector_series("concept", "GN2", "权重假拉升", days, 0.015, recent_amount_mult=2.0)
    c_missing_breadth = _sector_series("concept", "GN3", "缺广度概念", days, 0.01, recent_amount_mult=1.5)

    breadth = {
        "GN1": SectorBreadth("tdx", "concept", "GN1", as_of, 10, 10, 1.0, 0.80, 0.20, 0.03, 0.60, 0.80),
        # up_ratio < 0.50 and median <= 0 and vol_up < 0.25 -> distorted
        "GN2": SectorBreadth("tdx", "concept", "GN2", as_of, 10, 10, 1.0, 0.30, 0.10, -0.005, 0.10, 0.40),
        # coverage below threshold -> NULL score in full model
        "GN3": SectorBreadth("tdx", "concept", "GN3", as_of, 10, 7, 0.70, 0.70, 0.10, 0.01, 0.50, 0.60),
    }

    scores = score_concept_heat([c_strong, c_distorted, c_missing_breadth], bench, days, as_of=as_of, breadth_by_sector=breadth)
    by_id = {s.sector_id: s for s in scores}

    # GN1 has highest pct_change, r5_excess, amount_ratio, limit_up_ratio => all percentiles = 100,
    # up_ratio = 80, persistence = 100 => 0.2*100 + 0.2*100 + 0.2*100 + 0.15*80 + 0.15*100 + 0.10*100 = 97.0
    assert by_id["GN1"].total_score == pytest.approx(97.0)
    assert by_id["GN1"].weight_distorted is False
    assert by_id["GN1"].rank == 1

    # GN2 is flagged weight_distorted with explicit reasons
    assert by_id["GN2"].weight_distorted is True
    assert len(by_id["GN2"].distortion_reasons) == 3

    # GN3 lacks breadth coverage -> NULL score, no dynamic reweighting!
    assert by_id["GN3"].total_score is None
    assert "up_ratio" in by_id["GN3"].missing_factors
    assert "limit_up_ratio" in by_id["GN3"].missing_factors

    # Pure-index light model is strictly isolated and scores GN3
    light_scores = score_concept_heat(
        [c_strong, c_distorted, c_missing_breadth],
        bench,
        days,
        as_of=as_of,
        model_version="concept_light_v1",
    )
    assert all(s.model_version == "concept_light_v1" and s.total_score is not None for s in light_scores)

    # Industry strength model (HY Top 30% -> ceil(4 * 0.30) = 2)
    industries = [
        _sector_series("industry", f"HY{i}", f"行业{i}", days, 0.005 * (5 - i), recent_amount_mult=1.0 + 0.5 * (5 - i))
        for i in range(1, 5)
    ]
    ind_breadth = {
        f"HY{i}": SectorBreadth("tdx", "industry", f"HY{i}", as_of, 10, 10, 1.0, 0.8 - 0.1 * i, 0.0, 0.01, 0.5, 0.9 - 0.1 * i)
        for i in range(1, 5)
    }
    ind_scores = score_industry_strength(industries, bench, days, as_of=as_of, breadth_by_sector=ind_breadth)
    assert ind_scores[0].sector_id == "HY1"
    assert ind_scores[0].top_cutoff == 2
    assert [s.sector_id for s in ind_scores if s.in_top_pool] == ["HY1", "HY2"]
    assert evaluate_weight_distortion(None)[0] is None


def test_jaccard_clustering_merges_high_overlap_and_marks_linked():
    days = _days(30)
    as_of = days[-1]
    bench = [BenchmarkDaily(d, 100.0) for d in days]
    c_a = _sector_series("concept", "GN_A", "AI算力", days, 0.03)
    c_b = _sector_series("concept", "GN_B", "CPO光模块", days, 0.02)
    c_c = _sector_series("concept", "GN_C", "数据中心", days, 0.015)
    c_d = _sector_series("concept", "GN_D", "黄金开采", days, 0.01)

    scores = score_concept_heat([c_a, c_b, c_c, c_d], bench, days, as_of=as_of, model_version="concept_light_v1")

    # J(A, B) = 4/5 = 0.80 >= 0.60 -> merged into one cluster, rep = GN_A (higher score)
    # J(A, C) = 2/5 = 0.40 in [0.30, 0.60) -> linked
    # J(*, D) = 0.0 < 0.30 -> independent
    members = {
        "GN_A": ["S1", "S2", "S3", "S4"],
        "GN_B": ["S1", "S2", "S3", "S4", "S5"],
        "GN_C": ["S1", "S2", "S6"],
        "GN_D": ["S9", "S10"],
    }
    assert jaccard_similarity(set(members["GN_A"]), set(members["GN_B"])) == pytest.approx(0.8)
    assert jaccard_similarity(set(members["GN_A"]), set(members["GN_C"])) == pytest.approx(0.4)

    result = cluster_concepts(
        scores,
        members,
        series_by_id={s.sector_id: s for s in (c_a, c_b, c_c, c_d)},
        trading_days=days,
        as_of=as_of,
    )
    assert result.status == "clustered"
    assert len(result.clusters) == 3  # {A,B}, {C}, {D}
    ab_cluster = result.clusters[0]
    assert ab_cluster.representative_id == "GN_A"
    assert set(ab_cluster.member_concept_ids) == {"GN_A", "GN_B"}
    assert ab_cluster.cluster_rank == 1
    assert [link.representative_id for link in ab_cluster.linked_clusters] == ["GN_C"]

    # Missing PIT members must explicitly report clustering_unavailable
    unavail = cluster_concepts(scores, {})
    assert unavail.status == "clustering_unavailable"


def test_four_quadrant_resonance_composite_score_and_lifecycle_windows():
    days = _days(30)
    as_of = days[-1]
    bench = [BenchmarkDaily(d, 100.0 * (1.001 ** i)) for i, d in enumerate(days)]

    # 2 concepts: GN_HOT (strong + persistent), GN_WEAK (weak, negative excess)
    c_hot = _sector_series("concept", "GN_HOT", "强概念", days, 0.025)
    c_weak = _sector_series("concept", "GN_WEAK", "弱概念", days, -0.01)
    c_scores = score_concept_heat([c_hot, c_weak], bench, days, as_of=as_of, model_version="concept_light_v1")

    # 4 industries so Top 30% = ceil(4*0.3) = 2: HY_STRONG1, HY_STRONG2 in Top 30%; HY_WEAK1, HY_WEAK2 outside
    industries = [
        _sector_series("industry", "HY_S1", "强行业1", days, 0.03),
        _sector_series("industry", "HY_S2", "强行业2", days, 0.02),
        _sector_series("industry", "HY_W1", "弱行业1", days, -0.005),
        _sector_series("industry", "HY_W2", "弱行业2", days, -0.01),
    ]
    i_scores = score_industry_strength(industries, bench, days, as_of=as_of, model_version="industry_light_v1")

    c_members = {"GN_HOT": ["S_Q1", "S_Q2", "S_FADE"], "GN_WEAK": ["S_Q3", "S_Q4"]}
    i_members = {"HY_S1": ["S_Q1", "S_Q3"], "HY_S2": ["S_FADE"], "HY_W1": ["S_Q2", "S_Q4"]}
    clustering = cluster_concepts(c_scores, c_members)

    # Confirm lifecycles: GN_HOT in 发酵, HY_S1 in 启动, HY_S2 in 退潮
    lc_c_hot = SectorLifecycle(
        "tdx", "concept", "GN_HOT", "强概念",
        tuple(confirm_lifecycle([StageObservation(days[-2], "发酵"), StageObservation(days[-1], "发酵")])),
    )
    lc_i_s1 = SectorLifecycle(
        "tdx", "industry", "HY_S1", "强行业1",
        tuple(confirm_lifecycle([StageObservation(days[-1], "启动")])),
    )
    lc_i_s2 = SectorLifecycle(
        "tdx", "industry", "HY_S2", "强行业2",
        tuple(confirm_lifecycle([StageObservation(days[-2], "退潮"), StageObservation(days[-1], "退潮")])),
    )

    res = evaluate_dual_resonance(
        trade_date=as_of,
        concept_scores=c_scores,
        clustering=clustering,
        industry_scores=i_scores,
        concept_members_by_sector=c_members,
        industry_members_by_sector=i_members,
        concept_lifecycles={"GN_HOT": lc_c_hot},
        industry_lifecycles={"HY_S1": lc_i_s1, "HY_S2": lc_i_s2},
    )

    assert res.stocks["S_Q1"].quadrant == "dual_resonance"
    assert res.stocks["S_Q1"].lifecycle_window == "ideal_resonance"
    assert res.stocks["S_Q1"].composite_score == pytest.approx(
        0.6 * res.stocks["S_Q1"].concept_score + 0.4 * res.stocks["S_Q1"].industry_score
    )
    assert res.stocks["S_Q2"].quadrant == "concept_only"
    assert res.stocks["S_Q3"].quadrant == "industry_only"
    assert res.stocks["S_Q4"].quadrant == "both_weak"
    # S_FADE is in dual_resonance, but its industry is confirmed 退潮 -> avoid_fade
    assert res.stocks["S_FADE"].quadrant == "dual_resonance"
    assert res.stocks["S_FADE"].lifecycle_window == "avoid_fade"


def test_layer1_stock_screener_filters_and_end_to_end_html_report(monkeypatch):
    days = _days(70)
    as_of = days[-1]
    bench = [BenchmarkDaily(d, 100.0 * (1.001 ** i)) for i, d in enumerate(days)]

    # Build 12 stocks:
    # - 600001: strong leader (passes all Layer 1 filters, top 20% RS)
    # - 600002: ST stock (excluded)
    # - 600003: suspended on as_of (excluded)
    # - 600004: sub-new < 60 bars (excluded)
    # - 600005: low liquidity bottom 20% (excluded)
    # - 600006: climax huge-volume bearish drop on as_of (excluded)
    # - 600007..600012: weaker tradable peers to form cross-sectional RS distribution
    stock_bars = {
        "600001": _stock_series("600001", "真强龙头", days, slope=0.025, base_amount=5e8, up_mult=1.8, down_mult=0.6),
        "600002": _stock_series("600002", "*ST风险", days, slope=0.03, base_amount=5e8),
        "600003": _stock_series("600003", "停牌股", days, slope=0.03, base_amount=5e8, suspend_last=True),
        "600004": _stock_series("600004", "次新股", days, slope=0.03, base_amount=5e8, start_idx=30),
        "600005": _stock_series("600005", "低流动性", days, slope=0.03, base_amount=1e5),
        "600006": _stock_series("600006", "高位长阴", days, slope=0.024, base_amount=5e8, climax_drop_last=True),
    }
    for idx in range(7, 15):
        code = f"6000{idx:02d}"
        # 600007..600009 are mild positive peers inside GN1/HY1; 600010..600014 are weaker peers
        slope_val = 0.004 + 0.001 * (idx - 7) if idx <= 9 else -0.002 * (idx - 9)
        up_m = 1.3 if idx <= 9 else 0.8
        stock_bars[code] = _stock_series(
            code, f"普通股{idx}", days, slope=slope_val, base_amount=2e8, up_mult=up_m, down_mult=1.3
        )
    # Also ensure 600001..600009 have rising volume on as_of so vol_up_ratio passes cleanly
    screens, diag = screen_strong_stocks(stock_bars, days, as_of=as_of)
    assert screens["600001"].passed is True
    assert screens["600001"].stock_rs >= 80.0
    assert screens["600002"].tradable is False
    assert screens["600003"].tradable is False
    assert screens["600004"].tradable is False
    assert screens["600005"].tradable is False
    assert screens["600006"].high_volume_bearish is True
    assert screens["600006"].passed is False
    assert diag["excluded_counts"]["st_or_delisting"] == 1
    assert diag["excluded_counts"]["suspended"] == 1
    assert diag["excluded_counts"]["sub_new_lt_min_bars"] == 1

    # End-to-end build_dual_sector_selection
    concepts = [
        _sector_series("concept", "GN1", "AI算力", days, 0.025, recent_amount_mult=3.0),
        _sector_series("concept", "GN2", "CPO光模块", days, 0.020, recent_amount_mult=2.5),
        _sector_series("concept", "GN3", "弱势题材", days, -0.005, recent_amount_mult=0.8),
    ]
    industries = [
        _sector_series("industry", "HY1", "通信设备", days, 0.022, recent_amount_mult=2.5),
        _sector_series("industry", "HY2", "弱行业1", days, -0.002, recent_amount_mult=0.9),
        _sector_series("industry", "HY3", "弱行业2", days, -0.005, recent_amount_mult=0.8),
        _sector_series("industry", "HY4", "弱行业3", days, -0.008, recent_amount_mult=0.7),
    ]
    c_members = {
        # 699999 deliberately has no stock bars.  M3-A must retain this member in
        # the frozen universe instead of losing it through an inner join.
        "GN1": ["600001", "600006", "600007", "600008", "600009", "699999"],
        "GN2": ["600001", "600006", "600007", "600008"],  # J=4/5=0.80 -> clusters with GN1
        "GN3": ["600010", "600011", "600012"],  # all negative -> flagged weight_distorted
    }
    i_members = {
        "HY1": ["600001", "600007", "600008", "600009"],
        "HY2": ["600006", "600010"],
        "HY3": ["600011", "600012"],
        "HY4": ["600013", "600014"],
    }

    snapshot_capture: dict = {}
    payload = build_dual_sector_selection(
        trade_date=as_of,
        trading_days=days,
        concept_series=concepts,
        industry_series=industries,
        benchmark=bench,
        concept_members=c_members,
        industry_members=i_members,
        stock_bars_by_code=stock_bars,
        config=Config(breadth_coverage_threshold=0.8, weight_distortion_min_vol_up_ratio=0.0),
        pit_status="pit_exact",
        known_at=datetime(as_of.year, as_of.month, as_of.day, 16, 30, tzinfo=TZ),
        snapshot_capture=snapshot_capture,
    )

    assert payload["report_status"] == "close"
    assert payload["research_status"] == "研究观察"
    assert payload["models"]["concept_model"] == "concept_heat_v1"
    assert payload["models"]["industry_model"] == "industry_strength_v1"
    assert payload["clustering"]["cluster_count"] == 2  # {GN1, GN2} merged + {GN3}
    assert any(d["sector_id"] == "GN3" for d in payload["weight_distorted_sectors"])
    assert [row["stock_code"] for row in payload["candidate_stocks"]] == ["600001"]
    assert payload["candidate_stocks"][0]["cluster_name"] == "AI算力"
    assert payload["candidate_stocks"][0]["industry_name"] == "通信设备"

    independent_payload = build_dual_sector_selection(
        trade_date=as_of,
        trading_days=days,
        concept_series=concepts,
        industry_series=industries,
        benchmark=bench,
        concept_members=c_members,
        industry_members=i_members,
        stock_bars_by_code=stock_bars,
        config=Config(
            breadth_coverage_threshold=0.8,
            weight_distortion_min_vol_up_ratio=0.0,
            concept_persistence_min_count=6,
        ),
        pit_status="pit_exact",
    )
    assert independent_payload["candidate_stocks"] == []
    assert [row["stock_code"] for row in independent_payload["independent_candidate_stocks"]] == ["600001"]
    assert independent_payload["independent_candidate_stocks"][0]["pool_type"] == "independent_strength"
    assert independent_payload["summary"]["qualifying_concept_cluster_count"] == 0
    assert "概念侧没有同时通过" in independent_payload["resonance_empty_reason"]

    # Internal M3-A capture is complete, JSON-safe, and does not alter the public
    # report payload.  The ranked pool is frozen before the Top-N report slice.
    assert snapshot_capture["eligible"] is True
    assert snapshot_capture["reason"] is None
    assert len(snapshot_capture["rows"]) == len(stock_bars) + 1
    by_code = {row["stock_code"]: row for row in snapshot_capture["rows"]}
    assert by_code["600001"]["pool_rank"] == 1
    assert by_code["600001"]["displayed"] is True
    assert by_code["600001"]["passed"] is True
    assert by_code["600001"]["quadrant"] == "dual_resonance"
    assert by_code["699999"]["tradable"] is False
    assert by_code["699999"]["details"]["raw_state"]["has_today_bar"] is False
    assert by_code["699999"]["details"]["screen"] is None
    assert by_code["699999"]["details"]["membership_source"] == ["concept"]
    assert by_code["600003"]["details"]["raw_state"]["is_suspended"] is True
    json.dumps(snapshot_capture, ensure_ascii=False)

    replay_capture: dict = {}
    build_dual_sector_selection(
        trade_date=as_of,
        trading_days=days,
        concept_series=concepts,
        industry_series=industries,
        benchmark=bench,
        concept_members=c_members,
        industry_members=i_members,
        stock_bars_by_code=stock_bars,
        config=Config(breadth_coverage_threshold=0.8, weight_distortion_min_vol_up_ratio=0.0),
        pit_status="static_members_replay",
        snapshot_capture=replay_capture,
    )
    assert replay_capture["eligible"] is False
    assert "pit_status_not_exact" in replay_capture["reason"]

    warmup_capture: dict = {}
    build_dual_sector_selection(
        trade_date=days[29],
        trading_days=days[:30],
        concept_series=concepts,
        industry_series=industries,
        benchmark=bench,
        concept_members=c_members,
        industry_members=i_members,
        stock_bars_by_code=stock_bars,
        config=Config(breadth_coverage_threshold=0.8, weight_distortion_min_vol_up_ratio=0.0),
        pit_status="pit_exact",
        snapshot_capture=warmup_capture,
    )
    assert warmup_capture["eligible"] is False
    assert "stock_history_not_warmed_up" in warmup_capture["reason"]

    import sector_rotation.services.stock_selector as stock_selector_module

    def fail_capture(*_args, **_kwargs):
        raise RuntimeError("synthetic capture failure")

    monkeypatch.setattr(stock_selector_module, "_populate_snapshot_capture", fail_capture)
    failed_capture: dict = {}
    unaffected_payload = build_dual_sector_selection(
        trade_date=as_of,
        trading_days=days,
        concept_series=concepts,
        industry_series=industries,
        benchmark=bench,
        concept_members=c_members,
        industry_members=i_members,
        stock_bars_by_code=stock_bars,
        config=Config(breadth_coverage_threshold=0.8, weight_distortion_min_vol_up_ratio=0.0),
        pit_status="pit_exact",
        snapshot_capture=failed_capture,
    )
    assert unaffected_payload["candidate_stocks"] == payload["candidate_stocks"]
    assert failed_capture["reason"] == "capture_failed:RuntimeError"
    assert failed_capture["rows"] == []

    # Must reject intraday report_status
    with pytest.raises(ValueError, match="盘中必须隔离"):
        build_dual_sector_selection(
            trade_date=as_of,
            trading_days=days,
            concept_series=concepts,
            industry_series=industries,
            benchmark=bench,
            report_status="intraday",
        )

    # Render HTML report with selection section (close & intraday isolation)
    target_dates = days[-5:]
    dummy_rank = {
        "GN": {d: [{"sector_id": "GN1", "sector_name": "AI算力", "pct_change": 2.5}] for d in target_dates},
        "HY": {d: [{"sector_id": "HY1", "sector_name": "通信设备", "pct_change": 2.2}] for d in target_dates},
    }
    dummy_cov = {"GN": {d: (1, 1) for d in target_dates}, "HY": {d: (1, 1) for d in target_dates}}
    html_close = render_report(
        target_dates, dummy_rank, dummy_cov,
        generated_at=datetime(as_of.year, as_of.month, as_of.day, 16, 35, tzinfo=TZ),
        source_note="test",
        report_status="close",
        selection=payload,
    )
    assert "双板块共振簇 &amp; 强势候选股观察池（研究观察）" in html_close
    assert "真强龙头" in html_close
    assert "600001" in html_close

    independent_html = render_report(
        target_dates, dummy_rank, dummy_cov,
        generated_at=datetime(as_of.year, as_of.month, as_of.day, 16, 35, tzinfo=TZ),
        source_note="test",
        report_status="close",
        selection=independent_payload,
    )
    assert "独立强势股观察池（非双板块共振，共 1 只）" in independent_html
    assert "概念侧没有同时通过" in independent_html
    assert "真强龙头" in independent_html

    # Intraday report must show explicit isolation banner while keeping close selection
    html_intraday = render_report(
        target_dates, dummy_rank, dummy_cov,
        generated_at=datetime(as_of.year, as_of.month, as_of.day, 10, 35, tzinfo=TZ),
        source_note="test",
        report_status="intraday",
        selection=payload,
    )
    assert "盘中隔离提示" in html_intraday
    # Ensure JSON serializable
    assert json.loads(json.dumps(payload, ensure_ascii=False))["candidate_stocks"][0]["stock_code"] == "600001"


def test_cli_select_enforces_pit_and_explicit_static_replay_flag(tmp_path, monkeypatch, capsys):
    pytest.importorskip("duckdb")
    from sector_rotation.cli import main as cli_main
    from sector_rotation.storage.repository import SectorRepository

    days = _days(30, start=date(2026, 9, 1))
    hist_day = days[-2]
    latest_day = days[-1]
    avail_hist = datetime(hist_day.year, hist_day.month, hist_day.day, 16, 10, tzinfo=TZ)
    avail_latest = datetime(latest_day.year, latest_day.month, latest_day.day, 16, 10, tzinfo=TZ)

    db_path = tmp_path / "cli_select.duckdb"
    repo = SectorRepository(db_path)
    try:
        # Insert concept and industry sector_daily + coverage
        sector_rows = []
        cov_rows = []
        for idx, d in enumerate(days):
            av = datetime(d.year, d.month, d.day, 16, 5, tzinfo=TZ)
            for stype, sid, sname, slope in (
                ("concept", "GN1", "AI算力", 2.0),
                ("concept", "GN2", "弱概念", -0.5),
                ("industry", "HY1", "通信设备", 1.8),
                ("industry", "HY2", "弱行业", -0.4),
            ):
                close = 100.0 * ((1.0 + slope / 100.0) ** idx)
                sector_rows.append((
                    "tdx", stype, sid, d, sname, close, close, close, close,
                    slope, "calculated", 1000.0, 200.0 if idx >= 27 else 100.0,
                    av, av, "final",
                ))
            cov_rows.append(("tdx", "concept", d, 2, 2, "complete", "b1", av))
            cov_rows.append(("tdx", "industry", d, 2, 2, "complete", "b1", av))
        repo.db.executemany(
            "INSERT INTO sector_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            sector_rows,
        )
        repo.db.executemany(
            "INSERT INTO sector_coverage VALUES (?,?,?,?,?,?,?,?)",
            cov_rows,
        )
        # Only snapshot members on latest_day (hist_day has NO PIT snapshot!)
        repo.upsert_sector_members_snapshot([
            {"source": "tdx", "sector_type": "concept", "sector_id": "GN1", "stock_code": "600001", "stock_name": "龙头A", "market": 1, "trade_date": latest_day, "observed_at": avail_latest, "available_at": avail_latest},
            {"source": "tdx", "sector_type": "concept", "sector_id": "GN2", "stock_code": "600002", "stock_name": "弱股B", "market": 1, "trade_date": latest_day, "observed_at": avail_latest, "available_at": avail_latest},
            {"source": "tdx", "sector_type": "industry", "sector_id": "HY1", "stock_code": "600001", "stock_name": "龙头A", "market": 1, "trade_date": latest_day, "observed_at": avail_latest, "available_at": avail_latest},
            {"source": "tdx", "sector_type": "industry", "sector_id": "HY2", "stock_code": "600002", "stock_name": "弱股B", "market": 1, "trade_date": latest_day, "observed_at": avail_latest, "available_at": avail_latest},
        ])
    finally:
        repo.close()

    cal_csv = tmp_path / "calendar.csv"
    cal_csv.write_text("trade_date\n" + "\n".join(d.isoformat() for d in days) + "\n", encoding="utf-8")
    bench_csv = tmp_path / "bench.csv"
    bench_csv.write_text(
        "trade_date,close,available_at\n"
        + "\n".join(f"{d.isoformat()},{100.0 + i * 0.1},{d.isoformat()}T16:00:00+08:00" for i, d in enumerate(days))
        + "\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("SECTOR_DB_PATH", str(db_path))
    monkeypatch.setattr("sector_rotation.cli.Config", lambda: Config(db_path=str(db_path)))

    # 1. Without --allow-static-members-replay, hist_day MUST fail with SystemExit
    with pytest.raises(SystemExit, match="缺少点时板块成分股快照"):
        cli_main([
            "select",
            "--end", hist_day.isoformat(),
            "--calendar", str(cal_csv),
            "--benchmark", str(bench_csv),
            "--known-at", avail_hist.isoformat(),
        ])

    # 2. With --allow-static-members-replay, succeeds and tags static_members_replay
    out_json = tmp_path / "selection.json"
    cli_main([
        "select",
        "--end", hist_day.isoformat(),
        "--calendar", str(cal_csv),
        "--benchmark", str(bench_csv),
        "--known-at", avail_hist.isoformat(),
        "--allow-static-members-replay",
        "--output", str(out_json),
    ])
    capsys.readouterr()
    saved = json.loads(out_json.read_text(encoding="utf-8"))
    assert saved["pit_status"] == "static_members_replay"
    assert saved["replay_warning"] is not None
    assert saved["models"]["concept_model"] == "concept_light_v1"


def test_rotation_report_and_runner_embed_selection_and_isolate_intraday(tmp_path):
    from sector_rotation.services import rotation_report, rotation_runner

    days = _days(30, start=date(2026, 11, 1))
    close_day = days[-2]
    intraday_day = days[-1]

    raw = tmp_path / "raw"
    raw.mkdir()
    catalog = [{"code": "GN1", "name": "AI算力"}, {"code": "GN2", "name": "弱概念"}]
    hy_catalog = [{"code": "HY1", "name": "通信设备"}, {"code": "HY2", "name": "弱行业"}]
    (raw / "catalog_GN.json").write_text(json.dumps(catalog), encoding="utf-8")
    (raw / "catalog_HY.json").write_text(json.dumps(hy_catalog), encoding="utf-8")
    for kind, items in (("GN", catalog), ("HY", hy_catalog)):
        for idx, item in enumerate(items):
            bars = [
                {
                    "datetime": f"{d.isoformat()}T00:00:00",
                    "close": 100.0 + (2.0 if idx == 0 else 0.2) * i,
                    "amount": 200.0 if i >= 27 else 100.0,
                }
                for i, d in enumerate(days)
            ]
            (raw / f"bars_{kind}_{item['code']}.json").write_text(json.dumps(bars), encoding="utf-8")

    cal_json = tmp_path / "calendar.json"
    cal_json.write_text(json.dumps({"trading_dates": [d.isoformat() for d in days]}), encoding="utf-8")

    # 1. Run rotation_report.main without benchmark/db -> renders M1/M2 readiness banner cleanly
    html_readiness = tmp_path / "report_readiness.html"
    rotation_report.main([
        "--raw", str(raw),
        "--calendar", str(cal_json),
        "--as-of", close_day.isoformat(),
        "--report-status", "close",
        "--output", str(html_readiness),
    ])
    html_text = html_readiness.read_text(encoding="utf-8")
    assert "dual-sector-selection" in html_text
    assert "M1/M2 数据就绪提示" in html_text
    assert (tmp_path / "report_readiness-selection.json").is_file()

    # 2. Run rotation_report.main with precomputed close selection JSON -> renders candidate table
    sel_json = tmp_path / "close_sel.json"
    sel_payload = {
        "schema_version": 1,
        "trade_date": close_day.isoformat(),
        "report_status": "close",
        "pit_status": "pit_exact",
        "research_status": "研究观察",
        "research_note": "V1 初始假设",
        "models": {"concept_model": "concept_heat_v1", "industry_model": "industry_strength_v1"},
        "resonance_summary": {"quadrant_counts": {"dual_resonance": 1, "concept_only": 0, "industry_only": 0, "both_weak": 0}},
        "summary": {"dedup_cluster_count": 1, "industry_leader_count": 1, "candidate_stock_count": 1},
        "concept_clusters": [{"representative_name": "AI算力", "member_concept_count": 2, "confirmed_stage": "发酵"}],
        "industry_leaders": [{"sector_name": "通信设备", "total_score": 88.0}],
        "weight_distorted_sectors": [],
        "candidate_stocks": [{
            "rank": 1, "stock_code": "600001", "stock_name": "共振龙头",
            "composite_score": 89.2, "concept_score": 92.0, "industry_score": 85.0,
            "cluster_name": "AI算力", "linked_concept_names": ["光模块"],
            "industry_name": "通信设备", "industry_rank": 1,
            "concept_stage": "发酵", "industry_stage": "启动",
            "lifecycle_window_label": "理想共振窗口",
            "stock_rs": 94.5, "r5": 0.08, "r10": 0.15, "pct_change": 0.04,
            "up_down_amount_ratio": 1.85,
        }],
    }
    sel_json.write_text(json.dumps(sel_payload, ensure_ascii=False), encoding="utf-8")

    html_with_sel = tmp_path / "report_sel.html"
    rotation_report.main([
        "--raw", str(raw),
        "--calendar", str(cal_json),
        "--as-of", close_day.isoformat(),
        "--report-status", "close",
        "--selection", str(sel_json),
        "--output", str(html_with_sel),
    ])
    html_sel_text = html_with_sel.read_text(encoding="utf-8")
    assert "共振龙头" in html_sel_text
    assert "理想共振窗口" in html_sel_text

    # 3. Runner intraday run preserves close_selection cache and isolates intraday
    out_html = tmp_path / "latest.html"
    meta_json = tmp_path / "latest.json"
    close_sel_cache = tmp_path / "latest-selection-close.json"
    close_sel_cache.write_text(json.dumps(sel_payload, ensure_ascii=False), encoding="utf-8")

    def fake_probe(probe_dir, board_types, **kwargs):
        target_raw = probe_dir / "raw"
        target_raw.mkdir(parents=True, exist_ok=True)
        for src_file in raw.iterdir():
            (target_raw / src_file.name).write_bytes(src_file.read_bytes())
        item = {
            "catalog_count": 2, "duplicate_codes": [], "requested": 2,
            "successful": 2, "failed": 0, "coverage": 1.0,
            "bars_with_duplicate_dates": 0, "bars_with_invalid_ohlc": 0,
            "bars_with_missing_prices": 0,
        }
        now_t = datetime(intraday_day.year, intraday_day.month, intraday_day.day, 10, 30, tzinfo=TZ)
        return {
            "started_at": now_t.isoformat(),
            "finished_at": now_t.isoformat(),
            "types": {"GN": dict(item), "HY": dict(item)},
        }

    res = rotation_runner.run(
        out_html,
        meta_json,
        tmp_path / "batches",
        now=datetime(intraday_day.year, intraday_day.month, intraday_day.day, 10, 30, tzinfo=TZ),
        calendar=days,
        probe_fn=fake_probe,
        close_selection_path=close_sel_cache,
    )
    assert res["action"] == "generated"
    assert res["selection_pit_status"] == "missing_pit_members"
    rendered = out_html.read_text(encoding="utf-8")
    assert "盘中实时" in rendered
    assert "昨收确认" in rendered
    assert "盘中隔离提示" in rendered
    assert "共振龙头" in rendered
    # Close selection cache on disk must never be overwritten during intraday runs
    assert json.loads(close_sel_cache.read_text(encoding="utf-8"))["report_status"] == "close"
    meta = json.loads(meta_json.read_text(encoding="utf-8"))
    assert meta["selection_sha256"]
    assert rotation_runner.valid_cached_report(
        out_html, meta_json, report_status="intraday", target_date=intraday_day
    ) is not None


def _custom_stock_bars(
    code: str,
    name: str,
    days: list[date],
    closes: list[float],
    amounts: list[float],
) -> list[StockDailyBar]:
    bars: list[StockDailyBar] = []
    for idx, day in enumerate(days):
        close = closes[idx]
        pre = closes[idx - 1] if idx > 0 else close
        pct = close / pre - 1.0 if idx > 0 and pre > 0 else 0.0
        open_p = pre * (1.0 + 0.3 * pct) if pct >= 0 else pre * (1.0 - 0.1 * pct)
        high = max(open_p, close) * 1.01
        low = min(open_p, close) * 0.99
        amt = amounts[idx]
        vol = amt / close if close > 0 else 0.0
        bars.append(
            StockDailyBar(
                stock_code=code,
                trade_date=day,
                open=open_p,
                high=high,
                low=low,
                close=close,
                pre_close=pre,
                volume=vol,
                amount=amt,
                pct_change=pct,
                stock_name=name,
                list_date=days[0],
            )
        )
    return bars


def test_layer1_surge_pullback_pattern_accepts_and_rejects_edge_cases():
    days = _days(70)
    as_of = days[-1]

    # Build 15 weak/flat baseline peers so test targets reliably land in top 20% Stock RS & liquidity
    stock_bars: dict[str, list[StockDailyBar]] = {}
    for idx in range(1, 16):
        code = f"000{idx:03d}"
        stock_bars[code] = _stock_series(
            code, f"基准股{idx}", days, slope=-0.001 * (idx % 4), base_amount=1.0e8
        )

    # Helper to create 70-day flat base -> surge -> pullback paths
    def _make_path(
        *,
        base_prices: list[float],
        surge_prices: list[float],
        surge_amounts: list[float],
        pullback_prices: list[float],
        pullback_amounts: list[float],
        base_amt: float = 2.0e8,
    ) -> tuple[list[float], list[float]]:
        closes = list(base_prices) + list(surge_prices) + list(pullback_prices)
        amounts = [base_amt] * len(base_prices) + list(surge_amounts) + list(pullback_amounts)
        assert len(closes) == len(days)
        assert len(amounts) == len(days)
        return closes, amounts

    # Case 1: Pure surge_pullback where MA10 dips slightly (Close_T < Close_{T-10}),
    # yet price holds MA20 with rising/flat MA20, +14% volume surge, 2d low-volume pullback (retracement ~28%)
    # Put a mild spike at T-10 (idx 59) of 11.4 so MA10 turns slightly down when T=11.0,
    # while MA20 stays flat/rising and close >= MA20.
    base_c1 = [10.0] * 59 + [11.4, 10.0, 10.0, 10.0, 10.0, 10.0]  # 65 bars (idx 0..64)
    c1, a1 = _make_path(
        base_prices=base_c1,
        surge_prices=[10.5, 11.0, 11.5],           # +15% surge over 3 days (idx 65..67)
        surge_amounts=[3.2e8, 3.6e8, 4.0e8],       # avg 3.6e8 (1.8x), max 4.0e8 (2.0x)
        pullback_prices=[11.2, 11.1],              # 2d pullback, retracement=(11.5-11.1)/1.5=26.7%
        pullback_amounts=[1.6e8, 1.4e8],           # avg 1.5e8 / 3.6e8 = 0.417x <= 0.75x
    )
    stock_bars["601001"] = _custom_stock_bars("601001", "放量首波缩量回踩", days, c1, a1)

    # Case 2: Uptrend + pullback (both MA10 & MA20 rising AND low-volume pullback)
    base_c2 = [9.5 + 0.01 * i for i in range(65)]
    p_base2 = base_c2[-1]
    c2, a2 = _make_path(
        base_prices=base_c2,
        surge_prices=[p_base2 * 1.04, p_base2 * 1.09, p_base2 * 1.15],
        surge_amounts=[3.2e8, 3.8e8, 4.2e8],
        pullback_prices=[p_base2 * 1.13, p_base2 * 1.12],
        pullback_amounts=[1.8e8, 1.6e8],
    )
    stock_bars["601002"] = _custom_stock_bars("601002", "主升浅幅缩量回踩", days, c2, a2)

    # Case 3: Pullback fails volume contraction (high volume during pullback -> rejected)
    c3, a3 = _make_path(
        base_prices=base_c1,
        surge_prices=[10.5, 11.0, 11.5],
        surge_amounts=[3.2e8, 3.6e8, 4.0e8],
        pullback_prices=[11.2, 11.1],
        pullback_amounts=[3.4e8, 3.3e8],           # 0.93x > 0.75x -> reject
    )
    stock_bars["601003"] = _custom_stock_bars("601003", "回踩不缩量", days, c3, a3)

    # Case 4: Deep retracement > 50% (A-shape breakdown -> rejected)
    c4, a4 = _make_path(
        base_prices=base_c1,
        surge_prices=[10.5, 11.0, 11.5],
        surge_amounts=[3.2e8, 3.6e8, 4.0e8],
        pullback_prices=[10.9, 10.6],              # retracement=(11.5-10.6)/1.5=60% > 50% -> reject
        pullback_amounts=[1.6e8, 1.4e8],
    )
    stock_bars["601004"] = _custom_stock_bars("601004", "回撤破半分位", days, c4, a4)

    # Case 5: High-volume dump bar (-6% on >=1.5x pre-surge amount) inside pullback -> rejected
    c5, a5 = _make_path(
        base_prices=base_c1,
        surge_prices=[10.6, 11.2, 12.0],
        surge_amounts=[3.2e8, 3.8e8, 4.4e8],
        pullback_prices=[11.25, 11.30],            # day1 drop=-6.25% on 3.4e8 (>=1.5*2e8) -> reject
        pullback_amounts=[3.4e8, 1.1e8],
    )
    stock_bars["601005"] = _custom_stock_bars("601005", "回踩放量大阴", days, c5, a5)

    # Case 6: Dead-cat bounce inside downtrend (MA20 falling and close < MA20 -> rejected)
    base_c6 = [20.0 - 0.14 * i for i in range(65)]  # down from 20 -> 11.04, MA20 declining
    p_base6 = base_c6[-1]
    c6, a6 = _make_path(
        base_prices=base_c6,
        surge_prices=[p_base6 * 1.04, p_base6 * 1.08, p_base6 * 1.12],
        surge_amounts=[3.2e8, 3.8e8, 4.2e8],
        pullback_prices=[p_base6 * 1.10, p_base6 * 1.09],
        pullback_amounts=[1.5e8, 1.4e8],
    )
    stock_bars["601006"] = _custom_stock_bars("601006", "下跌通道反抽", days, c6, a6)

    screens, diag = screen_strong_stocks(stock_bars, days, as_of=as_of, rs_min_percentile=65.0)

    # Case 1: trend_passed is False (MA10 dipped), but pullback_passed is True -> passes as surge_pullback!
    s1 = screens["601001"]
    assert s1.trend_passed is False
    assert s1.pullback_passed is True
    assert s1.structure_passed is True
    assert s1.passed is True
    assert s1.pattern_type == "surge_pullback"
    assert s1.pattern_label == "缩量回踩"
    assert s1.pullback_days == 2
    assert s1.surge_return is not None and s1.surge_return >= 0.14
    assert s1.pullback_retracement is not None and s1.pullback_retracement < 0.35
    assert s1.pullback_vol_ratio is not None and s1.pullback_vol_ratio < 0.50

    # Case 2: both trend and pullback pass -> uptrend_pullback
    s2 = screens["601002"]
    assert s2.trend_passed is True
    assert s2.pullback_passed is True
    assert s2.passed is True
    assert s2.pattern_type == "uptrend_pullback"
    assert s2.pattern_label == "趋势+回踩"

    # Cases 3, 4, 5, 6 must all be rejected by pullback rules
    assert screens["601003"].pullback_passed is False and screens["601003"].passed is False
    assert screens["601004"].pullback_passed is False and screens["601004"].passed is False
    assert screens["601005"].pullback_passed is False and screens["601005"].passed is False
    assert screens["601006"].pullback_passed is False and screens["601006"].passed is False
    assert diag["pattern_counts"]["surge_pullback"] >= 1
    assert diag["pattern_counts"]["uptrend_pullback"] >= 1

    # Verify HTML report renders pattern badge and pullback metrics cleanly
    html = render_report(
        days[-5:],
        {"GN": {d: [] for d in days[-5:]}, "HY": {d: [] for d in days[-5:]}},
        {"GN": {d: (1, 1) for d in days[-5:]}, "HY": {d: (1, 1) for d in days[-5:]}},
        generated_at=datetime(as_of.year, as_of.month, as_of.day, 16, 30, tzinfo=TZ),
        source_note="test",
        report_status="close",
        selection={
            "schema_version": 1,
            "trade_date": as_of.isoformat(),
            "report_status": "close",
            "pit_status": "pit_exact",
            "research_status": "研究观察",
            "research_note": "test",
            "models": {"concept_model": "concept_heat_v1", "industry_model": "industry_strength_v1"},
            "resonance_summary": {"quadrant_counts": {"dual_resonance": 1}},
            "summary": {"dedup_cluster_count": 1, "industry_leader_count": 1, "candidate_stock_count": 1},
            "concept_clusters": [],
            "industry_leaders": [],
            "weight_distorted_sectors": [],
            "candidate_stocks": [{
                "rank": 1,
                "stock_code": "601001",
                "stock_name": "放量首波缩量回踩",
                "composite_score": 88.0,
                "concept_score": 90.0,
                "industry_score": 85.0,
                "cluster_name": "AI算力",
                "linked_concept_names": [],
                "industry_name": "通信设备",
                "industry_rank": 1,
                "concept_stage": "发酵",
                "industry_stage": "启动",
                "lifecycle_window_label": "理想共振窗口",
                "stock_rs": 91.0,
                "r5": 0.06,
                "r10": 0.11,
                "pct_change": -0.009,
                "up_down_amount_ratio": 2.4,
                "pattern_type": "surge_pullback",
                "pattern_label": "缩量回踩",
                "pullback_days": 2,
                "pullback_retracement": 0.27,
                "pullback_vol_ratio": 0.42,
            }],
        },
    )
    assert "缩量回踩" in html
    assert "回踩2日 撤27% 缩0.42x" in html
    assert "观察池形态分布" in html


def test_layer1_regression_rs_exclusions_and_shared_stage_window():
    """Step-1 regression guard: original amount-based pullback, Stock RS, exclusions, and tie-breaking."""
    from sector_rotation.services.stock_selector import locate_surge_pullback_window

    days = _days(70)
    as_of = days[-1]

    # 1. Verify locate_surge_pullback_window picks the MOST RECENT day on equal peak/base closes
    tie_closes = [10.0] * 62 + [10.0, 10.0, 10.5, 11.5, 11.5, 11.3, 11.2, 11.1]
    tie_bars = _custom_stock_bars("601900", "同价最近日测试", days, tie_closes, [2.0e8] * 70)
    by_day = {b.trade_date: b for b in tie_bars}
    win = locate_surge_pullback_window(by_day, days)
    assert win is not None
    assert win.peak_idx == 66  # idx 65 & 66 both 11.5 -> picks most recent (66)
    assert win.base_idx == 63  # idx 61, 62, 63 all 10.0 in [61..65] -> picks most recent (63)
    assert win.pullback_days == 3

    # 2. Verify original screen_strong_stocks excluded_counts, Stock RS ordering, and amount-based pullback
    stock_bars: dict[str, list[StockDailyBar]] = {}
    # 10 tradable stocks with distinct liquidity & returns
    for i in range(10):
        code = f"002{i:03d}"
        slope = -0.002 + i * 0.0008  # monotonically increasing R5/R10
        base_amt = 1.0e8 + i * 0.5e8
        stock_bars[code] = _stock_series(code, f"正常股{i}", days, slope=slope, base_amount=base_amt)

    # Excluded cases covering every single excluded_counts bucket:
    # a) missing_bar (no bar on as_of)
    stock_bars["003001"] = _stock_series("003001", "缺当日", days[:-1], slope=0.002, base_amount=3e8)
    # b) st_or_delisting
    stock_bars["003002"] = _stock_series("003002", "*ST风险", days, slope=0.002, base_amount=3e8)
    stock_bars["003003"] = _stock_series("003003", "退市整理", days, slope=0.002, base_amount=3e8)
    # c) suspended (zero volume on as_of)
    susp_bars = _stock_series("003004", "停牌股", days, slope=0.002, base_amount=3e8)
    susp_bars[-1] = StockDailyBar(
        "003004", as_of, 10.0, 10.0, 10.0, 10.0, 10.0, 0.0, 0.0,
        pct_change=0.0, stock_name="停牌股", is_suspended=True,
    )
    stock_bars["003004"] = susp_bars
    # d) sub_new_lt_min_bars (< 60 bars)
    stock_bars["003005"] = _stock_series("003005", "次新股", days[-40:], slope=0.003, base_amount=4e8)
    # e) missing_liquidity (amount = 0 in recent 20d)
    noliq = _stock_series("003006", "缺额股", days, slope=0.002, base_amount=3e8)
    for k in range(10):
        b = noliq[-1 - k]
        noliq[-1 - k] = StockDailyBar(
            b.stock_code, b.trade_date, b.open, b.high, b.low, b.close, b.pre_close,
            b.volume, 0.0, pct_change=b.pct_change, stock_name=b.stock_name,
        )
    stock_bars["003006"] = noliq
    # f) original pullback uses amount (even if volume were constant, amount surge/shrink drives original rule)
    pb_closes = [10.0] * 65 + [10.5, 11.0, 11.5, 11.2, 11.1]
    pb_amts = [3.0e8] * 65 + [4.8e8, 5.4e8, 6.0e8, 2.1e8, 2.0e8]
    pb_bars = _custom_stock_bars("601901", "原回踩用额", days, pb_closes, pb_amts)
    # Deliberately set flat volume on pb_bars to prove original rule still relies on amount
    stock_bars["601901"] = [
        StockDailyBar(
            b.stock_code, b.trade_date, b.open, b.high, b.low, b.close, b.pre_close,
            100000.0, b.amount, pct_change=b.pct_change, stock_name=b.stock_name,
        )
        for b in pb_bars
    ]

    screens, diag = screen_strong_stocks(stock_bars, days, as_of=as_of, rs_min_percentile=60.0)
    exc = diag["excluded_counts"]
    assert exc["missing_bar"] == 1
    assert exc["st_or_delisting"] == 2
    assert exc["suspended"] == 1
    assert exc["sub_new_lt_min_bars"] == 1
    assert exc["missing_liquidity"] == 1
    assert exc["low_liquidity_bottom_quantile"] >= 2  # bottom 20% of 11 pre-tradable stocks
    assert diag["tradable_count"] == 11 - exc["low_liquidity_bottom_quantile"]

    # Stock RS strictly respects monotonic R5/R10 ranking among tradable peers
    assert screens["002009"].stock_rs is not None and screens["002005"].stock_rs is not None
    assert screens["002009"].stock_rs > screens["002005"].stock_rs
    # Original pullback still passes based on amount even with constant volume
    assert screens["601901"].pullback_passed is True
    assert screens["601901"].pattern_type in ("surge_pullback", "uptrend_pullback")


