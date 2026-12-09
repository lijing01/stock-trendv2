import json
from datetime import date, datetime

from sector_rotation.services.rotation_report import load_rankings, render_report


def test_report_excludes_as_of_and_uses_stable_tie_break(tmp_path):
    raw = tmp_path / "raw"
    raw.mkdir()
    catalog = [{"code": "b", "name": "乙"}, {"code": "a", "name": "甲"}]
    (raw / "catalog_GN.json").write_text(json.dumps(catalog), encoding="utf-8")
    (raw / "catalog_HY.json").write_text(json.dumps(catalog), encoding="utf-8")
    bars = [
        {"datetime": "2026-11-27T00:00:00", "close": 100},
        {"datetime": "2026-11-30T00:00:00", "close": 101},
        {"datetime": "2026-12-01T00:00:00", "close": 102},
        {"datetime": "2026-12-02T00:00:00", "close": 103},
        {"datetime": "2026-12-03T00:00:00", "close": 104},
        {"datetime": "2026-12-04T00:00:00", "close": 105},
        {"datetime": "2026-12-07T00:00:00", "close": 200},
    ]
    for kind in ("GN", "HY"):
        for code in ("a", "b"):
            (raw / f"bars_{kind}_{code}.json").write_text(json.dumps(bars), encoding="utf-8")
    calendar = [date(2026, 11, 27), date(2026, 11, 30), date(2026, 12, 1),
                date(2026, 12, 2), date(2026, 12, 3), date(2026, 12, 4), date(2026, 12, 7)]

    dates, rankings, coverage = load_rankings(
        raw, calendar, as_of=date(2026, 12, 7), days=5, top=20,
    )

    assert dates == calendar[1:6]
    assert [row["sector_id"] for row in rankings["GN"][dates[-1]]] == ["a", "b"]
    assert coverage["HY"][dates[-1]] == (2, 2)
    html = render_report(
        dates, rankings, coverage,
        generated_at=datetime(2026, 12, 7, 10, 0), source_note="test",
    )
    assert "2026-12-04" in html
    assert "2026-12-07</th>" not in html
    assert "概念板块" in html and "行业板块" in html


def test_intraday_report_includes_as_of_and_labels_latest_column(tmp_path):
    raw = tmp_path / "raw"
    raw.mkdir()
    catalog = [{"code": "a", "name": "甲"}]
    for kind in ("GN", "HY"):
        (raw / f"catalog_{kind}.json").write_text(json.dumps(catalog), encoding="utf-8")
        (raw / f"bars_{kind}_a.json").write_text(json.dumps([
            {"datetime": f"2026-12-{day:02d}T00:00:00", "close": 100 + day}
            for day in range(1, 8)
        ]), encoding="utf-8")
    calendar = [date(2026, 12, day) for day in range(1, 8)]

    dates, rankings, coverage = load_rankings(
        raw, calendar, as_of=date(2026, 12, 7), include_as_of=True,
    )

    assert dates == calendar[-5:]
    html = render_report(
        dates, rankings, coverage,
        generated_at=datetime(2026, 12, 7, 10, 5),
        source_note="test",
        report_status="intraday",
        collection_started_at=datetime(2026, 12, 7, 10, 4),
        collection_finished_at=datetime(2026, 12, 7, 10, 5),
    )
    assert "A股五日热点轮动（盘中）" in html
    assert "2026-12-07 <em>盘中</em>" in html
    assert "最新日期为采集时的盘中值，不是收盘价" in html
    assert "采集开始：2026-12-07 10:04:00 CST" in html
    assert "采集完成：2026-12-07 10:05:00 CST" in html


def test_report_rejects_unknown_status():
    try:
        render_report([], {}, {}, generated_at=datetime.now(), source_note="test", report_status="draft")
    except ValueError as error:
        assert "report_status" in str(error)
    else:
        raise AssertionError("unknown report status must be rejected")


def test_render_report_includes_hotspots_candidates_launch_and_lifecycle():
    target_dates = [date(2026, 12, day) for day in (1, 2, 3, 4, 7)]
    rankings = {
        kind: {day: [{"sector_id": "a", "sector_name": "甲", "pct_change": 2.5}] for day in target_dates}
        for kind in ("GN", "HY")
    }
    coverage = {kind: {day: (1, 1) for day in target_dates} for kind in ("GN", "HY")}
    row = {
        "sector_id": "880001",
        "sector_name": "人工智能",
        "model_version": "light_v1",
        "total_score": 88.5,
        "current_rank": 2.0,
        "r5": 0.08,
        "r10": 0.14,
        "r5_excess": 0.06,
        "r10_excess": 0.11,
        "rs_score": 91.0,
        "persistence_count": 3,
        "trend_score": 100.0,
        "amount_ratio": 1.65,
        "breadth_score": None,
        "rising_member_ratio": None,
        "breadth_coverage": None,
        "raw_signal": "发酵",
        "stage_evidence": ["近5日至少3次Top20", "RS得分≥70", "趋势得分≥75"],
        "confirmed_stage": "发酵",
        "stage_start_date": "2026-12-04",
        "stage_start_unknown": False,
        "duration_trading_days": 2,
        "observed_duration_days": 2,
        "last_confirmed_stage": "发酵",
        "last_confirmed_date": "2026-12-07",
        "is_today_unknown": False,
        "change_reason": "连续2个有效交易日出现发酵信号，由启动切换为发酵",
        "status_note": "维持发酵",
        "missing_factors": [],
        "data_status": "research_default|current_catalog_replay",
    }
    group_payload = {
        "type": "GN",
        "label": "概念板块",
        "trade_date": "2026-12-07",
        "mode": "scored",
        "quality_gate": {
            "passed": True,
            "valid_count": 269,
            "expected_count": 269,
            "min_coverage": 1.0,
            "coverage_threshold": 0.95,
            "issues": [],
        },
        "models": {
            "light_v1": {
                "enabled": True,
                "confirmed_count": 1,
                "displayed_count": 1,
                "confirmed_candidates": [row],
            },
            "full_v1": {
                "enabled": False,
                "reason": "缺少成分广度，暂保留 light_v1",
                "confirmed_candidates": [],
            },
        },
        "launch_signals": [{**row, "sector_id": "880002", "sector_name": "算力租赁", "confirmed_stage": "启动", "raw_signal": "启动"}],
        "lifecycle_dates": ["2026-12-04", "2026-12-07"],
        "lifecycle_history": [{
            "sector_id": "880001",
            "sector_name": "人工智能",
            "latest": row,
            "history": [
                {"trade_date": "2026-12-04", "raw_signal": "发酵", "confirmed_stage": "启动"},
                {"trade_date": "2026-12-07", "raw_signal": "发酵", "confirmed_stage": "发酵"},
            ],
        }],
        "stage_summary": {"发酵": 1, "启动": 1},
    }
    hotspots = {
        "report_status": "intraday",
        "trade_date": "2026-12-07",
        "catalog_fingerprint": "abcdef1234567890",
        "replay_label": "当前目录回放",
        "research_status": "研究观察",
        "benchmark": {"name": "CSI300"},
        "parameters": {"candidate_min_persistence_count": 2, "candidate_min_rs_score": 70, "candidate_top_n": 20},
        "intraday_isolation": {"note": "盘中仅更新五日盘中榜，收盘候选榜与阶段历史保持2026-12-07收盘批次"},
        "groups": {"GN": group_payload, "HY": {**group_payload, "type": "HY", "label": "行业板块"}},
    }
    html = render_report(
        target_dates, rankings, coverage,
        generated_at=datetime(2026, 12, 8, 10, 30),
        source_note="test",
        report_status="intraday",
        hotspots=hotspots,
    )
    assert "收盘热点与生命周期" in html
    assert html.count('class="hs-table"') == 2  # one unified table per group (GN & HY)
    assert 'data-filter="candidate"' in html
    assert 'data-filter="launch"' in html
    assert "持续候选" in html and "启动信号" in html
    assert "人工智能" in html and "880001" in html
    assert "算力租赁" in html and "880002" in html
    assert "盘中已隔离" in html
    assert "abcdef123456" in html


def test_render_report_caps_ranking_top15_and_concept_hotspots_top20():
    target_dates = [date(2026, 12, day) for day in (1, 2, 3, 4, 7)]
    rankings = {
        kind: {
            day: [
                {"sector_id": f"{kind}{i:02d}", "sector_name": f"{kind}板块{i:02d}", "pct_change": 10.0 - i * 0.2}
                for i in range(1, 21)
            ]
            for day in target_dates
        }
        for kind in ("GN", "HY")
    }
    coverage = {kind: {day: (20, 20) for day in target_dates} for kind in ("GN", "HY")}

    def _make_unified_rows(prefix: str, count: int):
        return [
            {
                "sector_id": f"{prefix}_{i:02d}",
                "sector_name": f"{prefix}热点{i:02d}",
                "roles": ["candidate"] if i <= 10 else ["lifecycle"],
                "total_score": 95.0 - i,
                "current_rank": float(i),
                "persistence_count": 3,
                "r5": 0.05,
                "r10": 0.09,
                "r5_excess": 0.03,
                "r10_excess": 0.06,
                "rs_score": 85.0,
                "trend_score": 80.0,
                "amount_ratio": 1.3,
                "confirmed_stage": "发酵",
                "raw_signal": "发酵",
                "stage_start_date": "2026-12-04",
                "stage_start_unknown": False,
                "duration_trading_days": 2,
                "is_today_unknown": False,
                "history": [],
            }
            for i in range(1, count + 1)
        ]

    gn_rows = _make_unified_rows("GNHS", 30)
    hy_rows = _make_unified_rows("HYHS", 25)
    hotspots = {
        "report_status": "close",
        "trade_date": "2026-12-07",
        "catalog_fingerprint": "1234567890ab",
        "replay_label": "当前目录回放",
        "research_status": "研究观察",
        "benchmark": {"name": "CSI300"},
        "parameters": {"candidate_min_persistence_count": 2, "candidate_min_rs_score": 70, "candidate_top_n": 20},
        "groups": {
            "GN": {
                "type": "GN",
                "label": "概念板块",
                "trade_date": "2026-12-07",
                "mode": "scored",
                "quality_gate": {"passed": True, "valid_count": 269, "expected_count": 269, "min_coverage": 1.0, "coverage_threshold": 0.95, "issues": []},
                "models": {
                    "light_v1": {"enabled": True, "confirmed_count": 10, "displayed_count": 10, "confirmed_candidates": gn_rows[:10], "unified_rows": gn_rows},
                    "full_v1": {"enabled": False, "confirmed_candidates": [], "unified_rows": []},
                },
                "stage_summary": {"发酵": 30},
            },
            "HY": {
                "type": "HY",
                "label": "行业板块",
                "trade_date": "2026-12-07",
                "mode": "scored",
                "quality_gate": {"passed": True, "valid_count": 128, "expected_count": 128, "min_coverage": 1.0, "coverage_threshold": 0.95, "issues": []},
                "models": {
                    "light_v1": {"enabled": True, "confirmed_count": 10, "displayed_count": 10, "confirmed_candidates": hy_rows[:10], "unified_rows": hy_rows},
                    "full_v1": {"enabled": False, "confirmed_candidates": [], "unified_rows": []},
                },
                "stage_summary": {"发酵": 25},
            },
        },
    }

    html = render_report(
        target_dates, rankings, coverage,
        generated_at=datetime(2026, 12, 7, 16, 30),
        source_note="test",
        report_status="close",
        hotspots=hotspots,
    )
    # 1. Rankings show Top 15 only (15 present, 16..20 absent) while input rankings still hold 20 rows
    assert "每日 Top 15" in html
    assert "GN板块15" in html and "HY板块15" in html
    assert "GN板块16" not in html and "HY板块16" not in html
    assert len(rankings["GN"][target_dates[-1]]) == 20

    # 2. Concept hotspots table capped at 20 rows (GNHS热点20 present, GNHS热点21 absent); input list untouched
    assert "GNHS热点20" in html
    assert "GNHS热点21" not in html
    assert 'data-table="hs-GN-light_v1">全部 (20)</button>' in html
    assert len(gn_rows) == 30
    # Industry hotspots table retains its full rows
    assert "HYHS热点25" in html
