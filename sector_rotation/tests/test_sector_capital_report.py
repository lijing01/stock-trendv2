from __future__ import annotations

from datetime import date, datetime, timedelta
import json
from pathlib import Path
import re
import shutil
import subprocess
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from sector_rotation import cli as sr_cli
from sector_rotation.config import Config
from sector_rotation.services import rotation_runner
from sector_rotation.services.rotation_report import render_report
from sector_rotation.services.sector_capital import (
    compute_sector_capital_batch,
    persist_sector_capital_close,
)
from sector_rotation.services.sector_capital_judge import (
    ROLE_EBBING,
    ROLE_EBBING_CRASH,
    ROLE_MAINLINE,
    ROLE_NEUTRAL_WATCH,
    ROLE_REPAIR_TRIAL,
    ROLE_ROTATION_RELAY,
    SIGNAL_CAPITAL_LEADING,
    SIGNAL_FERMENTING,
    SIGNAL_WARMING,
    evaluate_close_sector_capital_judgment,
    evaluate_intraday_sector_capital_judgment,
    judge_sector_capital_batch,
)
from sector_rotation.services.sector_capital_report import (
    build_sector_capital_report_payload,
    extract_resonance_scores,
    render_sector_capital_section,
    render_standalone_sector_capital_html,
)
from sector_rotation.storage.repository import SectorRepository


TZ = ZoneInfo("Asia/Shanghai")


def _make_quote(
    code: str,
    name: str,
    *,
    pct: float,
    amount: float,
    main_net: float | None,
    market: int = 0,
    turnover: float | None = 5.2,
    update_date: str = "2026-12-17",
    update_time: str = "14:30:05",
    suspended: bool = False,
) -> dict:
    pre_close = 10.0
    close = round(pre_close * (1.0 + pct / 100.0), 4)
    row = {
        "code": code,
        "name": name,
        "market": market,
        "close": 0.0 if suspended else close,
        "pre_close": pre_close,
        "amount": 0.0 if suspended else amount,
        "volume": 0.0 if suspended else round(amount / max(close, 0.01) / 100.0, 2),
        "turnover": None if suspended else turnover,
        "update_date": update_date,
        "update_time": update_time,
    }
    if main_net is not None:
        row["main_net_amount"] = main_net
    return row


def _build_rich_intraday_and_close_payloads():
    """Construct realistic intraday + close batches exercising all 5 roles, dual boards, conflicts & edge cases."""
    day_prev = date(2026, 12, 16)
    day_curr = date(2026, 12, 17)
    t_prev = datetime(2026, 12, 17, 14, 20, 0, tzinfo=TZ)
    t_curr = datetime(2026, 12, 17, 14, 30, 5, tzinfo=TZ)

    # Members across 6 concept sectors + 2 industry sectors
    # Include a BSE stock (830001) to verify missing capital is never zero-filled,
    # and a stock name containing </script> to verify script-escape safety.
    members_by_type = {
        "concept": {
            "GN01": ["000001", "000002", "000003", "830001"],  # mainline + fermenting
            "GN02": ["000004", "000005", "000006"],            # warming + relay/repair
            "GN03": ["000007", "000008", "000009", "000020", "000021"],  # capital_leading (5 stocks so top3 <= 75%)
            "GN04": ["000010", "000011", "000012"],            # ebbing_crash
            "GN05": ["000013", "000014", "000015"],            # ebbing
            "GN06": ["000016", "000017", "000018"],            # repair_trial
            "GN07": ["000001", "000002", "000019"],            # overlap concept sharing leaders with GN01
        },
        "industry": {
            "HY01": ["000001", "000002", "000004"],
            "HY02": ["000010", "000011", "000012"],
        },
    }
    names_by_type = {
        "concept": {
            "GN01": "算力主线",
            "GN02": "机器人升温",
            "GN03": "固态电池先行",
            "GN04": "旧题材杀跌",
            "GN05": "高位退潮",
            "GN06": "超跌修复",
            "GN07": "AI算力重叠",
        },
        "industry": {
            "HY01": "半导体行业",
            "HY02": "煤炭开采",
        },
    }

    prev_quotes = [
        _make_quote("000001", "算力龙头", pct=7.0, amount=8e8, main_net=1.2e8, update_time="14:20:00"),
        _make_quote("000002", "算力中军", pct=2.5, amount=15e8, main_net=0.8e8, update_time="14:20:00"),
        _make_quote("000003", "算力跟风", pct=1.8, amount=4e8, main_net=0.3e8, update_time="14:20:00"),
        _make_quote("830001", "北交算力</script>", pct=1.2, amount=1e8, main_net=0.0, market=2, update_time="14:20:00"),
        _make_quote("000004", "机器甲", pct=0.5, amount=5e8, main_net=0.15e8, update_time="14:20:00"),
        _make_quote("000005", "机器乙", pct=0.4, amount=4e8, main_net=0.10e8, update_time="14:20:00"),
        _make_quote("000006", "机器丙", pct=-0.1, amount=3e8, main_net=0.02e8, update_time="14:20:00"),
        _make_quote("000007", "电池甲", pct=0.1, amount=5e8, main_net=0.45e8, update_time="14:20:00"),
        _make_quote("000008", "电池乙", pct=0.0, amount=4.5e8, main_net=0.40e8, update_time="14:20:00"),
        _make_quote("000009", "电池丙", pct=-0.1, amount=4e8, main_net=0.35e8, update_time="14:20:00"),
        _make_quote("000020", "电池丁", pct=0.0, amount=3.8e8, main_net=0.35e8, update_time="14:20:00"),
        _make_quote("000021", "电池戊", pct=-0.1, amount=3.5e8, main_net=0.30e8, update_time="14:20:00"),
        _make_quote("000010", "杀跌甲", pct=-4.0, amount=6e8, main_net=-1.5e8, update_time="14:20:00"),
        _make_quote("000011", "杀跌乙", pct=-3.5, amount=5e8, main_net=-1.2e8, update_time="14:20:00"),
        _make_quote("000012", "杀跌丙", pct=-2.8, amount=4e8, main_net=-0.9e8, update_time="14:20:00"),
        _make_quote("000013", "退潮甲", pct=-0.5, amount=3e8, main_net=-0.2e8, update_time="14:20:00"),
        _make_quote("000014", "退潮乙", pct=-0.4, amount=3e8, main_net=-0.15e8, update_time="14:20:00"),
        _make_quote("000015", "退潮丙", pct=0.1, amount=2e8, main_net=-0.05e8, update_time="14:20:00"),
        _make_quote("000016", "修复甲", pct=0.5, amount=3e8, main_net=0.12e8, update_time="14:20:00"),
        _make_quote("000017", "修复乙", pct=0.3, amount=2.5e8, main_net=0.08e8, update_time="14:20:00"),
        _make_quote("000018", "修复丙", pct=-0.2, amount=2e8, main_net=0.02e8, update_time="14:20:00"),
        _make_quote("000019", "重叠跟风", pct=1.5, amount=2e8, main_net=0.10e8, update_time="14:20:00"),
    ]

    curr_quotes = [
        _make_quote("000001", "算力龙头", pct=10.0, amount=10e8, main_net=2.2e8),
        _make_quote("000002", "算力中军", pct=4.2, amount=22e8, main_net=1.6e8),
        _make_quote("000003", "算力跟风", pct=2.4, amount=5e8, main_net=0.6e8),
        _make_quote("830001", "北交算力</script>", pct=1.5, amount=1.2e8, main_net=0.0, market=2),
        _make_quote("000004", "机器甲", pct=3.2, amount=7e8, main_net=0.95e8),
        _make_quote("000005", "机器乙", pct=1.4, amount=5e8, main_net=0.45e8),
        _make_quote("000006", "机器丙", pct=-0.1, amount=3.5e8, main_net=0.12e8),
        _make_quote("000007", "电池甲", pct=0.4, amount=6e8, main_net=1.1e8),
        _make_quote("000008", "电池乙", pct=0.2, amount=5.5e8, main_net=1.0e8),
        _make_quote("000009", "电池丙", pct=0.1, amount=5e8, main_net=0.95e8),
        _make_quote("000020", "电池丁", pct=0.1, amount=4.8e8, main_net=0.90e8),
        _make_quote("000021", "电池戊", pct=0.0, amount=4.5e8, main_net=0.85e8),
        _make_quote("000010", "杀跌甲", pct=-6.5, amount=8e8, main_net=-2.6e8),
        _make_quote("000011", "杀跌乙", pct=-5.0, amount=6e8, main_net=-1.9e8),
        _make_quote("000012", "杀跌丙", pct=-3.2, amount=5e8, main_net=-1.3e8),
        _make_quote("000013", "退潮甲", pct=-1.2, amount=3.5e8, main_net=-0.55e8),
        _make_quote("000014", "退潮乙", pct=-0.8, amount=3.2e8, main_net=-0.35e8),
        _make_quote("000015", "退潮丙", pct=0.2, amount=2.1e8, main_net=-0.12e8),
        _make_quote("000016", "修复甲", pct=1.1, amount=4e8, main_net=0.42e8),
        _make_quote("000017", "修复乙", pct=0.8, amount=3e8, main_net=0.26e8),
        _make_quote("000018", "修复丙", pct=-0.2, amount=2.2e8, main_net=0.06e8),
        _make_quote("000019", "重叠跟风", pct=2.0, amount=2.5e8, main_net=0.22e8),
    ]

    prev_batch = compute_sector_capital_batch(
        prev_quotes,
        members_by_type,
        names_by_type,
        trade_date=day_curr,
        mode="intraday",
        captured_at=t_prev,
        pit_members_date=day_prev,
        pit_status="prior_close_pit_members",
    )
    curr_batch = compute_sector_capital_batch(
        curr_quotes,
        members_by_type,
        names_by_type,
        trade_date=day_curr,
        mode="intraday",
        captured_at=t_curr,
        pit_members_date=day_prev,
        pit_status="prior_close_pit_members",
        previous_batch=prev_batch,
    )

    # Supply prior close history so GN02 (relay), GN04 (crash), GN05 (ebbing), GN06 (repair) all trigger cleanly
    history_by_type = {
        "concept": [
            {
                "sector_id": "GN02",
                "sector_name": "机器人升温",
                "trade_date": day_prev,
                "main_net_amount": 0.40e8,
                "net_inflow_ratio": 0.03,
                "equal_weight_pct": 0.8,
                "up_ratio": 0.65,
                "leaders": {"gain_leader": {"stock_code": "000004", "stock_name": "机器甲", "pct_change": 4.0}},
            },
            {
                "sector_id": "GN03",
                "sector_name": "固态电池先行",
                "trade_date": day_prev,
                "main_net_amount": 0.80e8,
                "net_inflow_ratio": 0.05,
                "equal_weight_pct": 0.3,
                "up_ratio": 0.60,
            },
            {
                "sector_id": "GN04",
                "sector_name": "旧题材杀跌",
                "trade_date": day_prev,
                "main_net_amount": 1.80e8,
                "net_inflow_ratio": 0.12,
                "equal_weight_pct": 3.5,
                "up_ratio": 0.85,
                "leaders": {"gain_leader": {"stock_code": "000010", "stock_name": "杀跌甲", "pct_change": 10.0}},
            },
            {
                "sector_id": "GN05",
                "sector_name": "高位退潮",
                "trade_date": day_prev,
                "main_net_amount": 1.20e8,
                "net_inflow_ratio": 0.09,
                "equal_weight_pct": 2.4,
                "up_ratio": 0.80,
                "leaders": {"gain_leader": {"stock_code": "000013", "stock_name": "退潮甲", "pct_change": 6.0}},
            },
            {
                "sector_id": "GN06",
                "sector_name": "超跌修复",
                "trade_date": day_prev,
                "main_net_amount": -0.90e8,
                "net_inflow_ratio": -0.07,
                "equal_weight_pct": -2.5,
                "up_ratio": 0.20,
            },
        ],
        "industry": [],
    }
    prior_roles_by_type = {
        "concept": [
            {"sector_id": "GN04", "trade_date": day_prev, "role": ROLE_MAINLINE},
            {"sector_id": "GN05", "trade_date": day_prev, "role": ROLE_MAINLINE},
            {"sector_id": "GN06", "trade_date": day_prev, "role": ROLE_EBBING},
        ],
        "industry": [],
    }

    judged_intraday = judge_sector_capital_batch(
        curr_batch,
        history_by_type=history_by_type,
        prior_roles_by_type=prior_roles_by_type,
        stock_quotes=curr_quotes,
        config=Config(),
    )

    # Also build a confirmed close baseline for T-1
    close_batch = compute_sector_capital_batch(
        prev_quotes,
        members_by_type,
        names_by_type,
        trade_date=day_prev,
        mode="close",
        captured_at=datetime(2026, 12, 16, 16, 15, 0, tzinfo=TZ),
        pit_members_date=day_prev,
        pit_status="pit_exact",
    )
    judged_close = judge_sector_capital_batch(
        close_batch,
        stock_quotes=prev_quotes,
        config=Config(),
    )

    resonance_scores = {
        "000001": 92.4,
        "000002": 85.1,
        "000003": 76.8,
        # 830001 intentionally has NO resonance score -> must stay None (sorted last)
        "000004": 88.0,
        "000005": 79.5,
    }
    close_payload = build_sector_capital_report_payload(
        judged_close,
        members_by_type=members_by_type,
        quote_records=prev_quotes,
        resonance_scores=resonance_scores,
    )
    intraday_payload = build_sector_capital_report_payload(
        judged_intraday,
        members_by_type=members_by_type,
        quote_records=curr_quotes,
        resonance_scores=resonance_scores,
        close_baseline=close_payload,
    )
    return intraday_payload, close_payload


def test_build_payload_and_render_dual_boards_five_roles_and_constituents():
    intraday_payload, close_payload = _build_rich_intraday_and_close_payloads()

    # Verify all 5 roles + dual boards + capital_leading present in concept pane
    concept = intraday_payload["types"]["concept"]
    assert concept["role_counts"][ROLE_MAINLINE] >= 1
    assert concept["role_counts"][ROLE_EBBING_CRASH] >= 1
    assert concept["role_counts"][ROLE_EBBING] >= 1
    assert concept["role_counts"][ROLE_REPAIR_TRIAL] >= 1
    assert len(concept["realtime_boards"][SIGNAL_FERMENTING]) >= 1
    assert len(concept["realtime_boards"][SIGNAL_WARMING]) >= 1
    assert len(concept["realtime_boards"][SIGNAL_CAPITAL_LEADING]) >= 1

    # Missing capital on BSE stock 830001 must NEVER be zero-filled; missing resonance_score stays None
    bse = intraday_payload["stocks"]["830001"]
    assert bse["m"] is None
    assert bse["nr"] is None
    assert bse["ca"] is False
    assert bse["cr"] == "bse_unsupported"
    assert bse["rs"] is None
    assert intraday_payload["stocks"]["000001"]["rs"] == 92.4

    # Render inside full rotation report with all existing sections intact
    target_dates = [date(2026, 12, d) for d in (11, 14, 15, 16, 17)]
    rankings = {
        kind: {
            day: [{"sector_id": f"{kind}1", "sector_name": f"{kind}板块1", "pct_change": 2.3}]
            for day in target_dates
        }
        for kind in ("GN", "HY")
    }
    coverage = {kind: {day: (1, 1) for day in target_dates} for kind in ("GN", "HY")}
    html = render_report(
        target_dates,
        rankings,
        coverage,
        generated_at=datetime(2026, 12, 17, 14, 31, 0, tzinfo=TZ),
        source_note="test-m4-3",
        report_status="intraday",
        sector_capital=intraday_payload,
    )

    assert 'id="sector-capital-monitor"' in html
    assert "实时发酵榜" in html
    assert "升温潜伏榜" in html
    assert "资金先行（独立观察）" in html
    for role_name in ("主线", "轮动接力", "修复试错", "退潮中", "退潮杀跌", "中性观察"):
        assert role_name in html
    assert "盘中实时" in html and "昨收确认 · 2026-12-16" in html
    assert "概念板块 GN" in html and "行业板块 HY" in html
    assert "展开成分股" in html
    assert "触发证据与明细" in html
    assert "北交所资金隔离" in html
    assert "行业与概念严格分表" in html
    # Script-escape safety: raw </script> from stock name must be escaped inside JSON script block
    m = re.search(
        r'<script type="application/json" id="sector-capital-payload">(.*?)</script>',
        html,
        flags=re.S,
    )
    assert m is not None
    embedded = json.loads(m.group(1).replace("<\\/", "</"))
    assert "cap-intraday" in embedded["views"]
    assert "cap-close" in embedded["views"]
    assert embedded["views"]["cap-intraday"]["stocks"]["830001"]["n"] == "北交算力</script>"
    assert embedded["views"]["cap-intraday"]["stocks"]["830001"]["m"] is None

    # Standalone HTML also renders cleanly
    standalone = render_standalone_sector_capital_html(close_payload, source_note="standalone-test")
    assert 'id="sector-capital-monitor"' in standalone
    assert "板块资金轮动与角色监控" in standalone


def test_short_term_insufficient_history_and_stale_snapshot_anomalies():
    day = date(2026, 12, 17)
    members_by_type = {
        "concept": {"GN01": ["000001", "000002"]},
        "industry": {"HY01": ["000001", "000002"]},
    }
    names_by_type = {"concept": {"GN01": "算力"}, "industry": {"HY01": "半导体"}}
    quotes = [
        _make_quote("000001", "甲", pct=1.2, amount=5e8, main_net=0.8e8),
        _make_quote("000002", "乙", pct=1.0, amount=4e8, main_net=0.5e8),
    ]

    # Case 1: First intraday snapshot (no previous batch) -> warming shows 历史不足
    batch_first = compute_sector_capital_batch(
        quotes,
        members_by_type,
        names_by_type,
        trade_date=day,
        mode="intraday",
        captured_at=datetime(2026, 12, 17, 10, 0, tzinfo=TZ),
        pit_members_date=date(2026, 12, 16),
        pit_status="prior_close_pit_members",
    )
    judged_first = judge_sector_capital_batch(batch_first, stock_quotes=quotes, config=Config())
    payload_first = build_sector_capital_report_payload(
        judged_first, members_by_type=members_by_type, quote_records=quotes
    )
    codes_first = {a["code"] for a in payload_first["anomalies"]}
    assert "short_term_history_insufficient" in codes_first
    html_first = render_sector_capital_section(payload_first, report_status="intraday")
    assert "历史不足" in html_first

    # Case 2: Unchanged second snapshot -> stale_unchanged warning
    batch_stale = compute_sector_capital_batch(
        quotes,
        members_by_type,
        names_by_type,
        trade_date=day,
        mode="intraday",
        captured_at=datetime(2026, 12, 17, 10, 5, tzinfo=TZ),
        pit_members_date=date(2026, 12, 16),
        pit_status="prior_close_pit_members",
        previous_batch=batch_first,
    )
    judged_stale = judge_sector_capital_batch(batch_stale, stock_quotes=quotes, config=Config())
    payload_stale = build_sector_capital_report_payload(
        judged_stale, members_by_type=members_by_type, quote_records=quotes
    )
    codes_stale = {a["code"] for a in payload_stale["anomalies"]}
    assert "stale_unchanged_snapshot" in codes_stale
    html_stale = render_sector_capital_section(payload_stale, report_status="intraday")
    assert "快照未变化" in html_stale


def test_offline_db_close_replay_preserves_missing_non_leader_capital_and_reads_resonance(tmp_path):
    db_path = tmp_path / "m4_report.duckdb"
    repo = SectorRepository(db_path, read_only=False)
    day = date(2026, 12, 16)
    close_at = datetime(2026, 12, 16, 16, 15, tzinfo=TZ)
    try:
        # Insert PIT members & stock_daily
        repo.upsert_sector_members_snapshot([
            {
                "source": "tdx",
                "sector_type": "concept",
                "sector_id": "GN01",
                "stock_code": "000001",
                "stock_name": "龙头股",
                "market": 0,
                "trade_date": day,
                "observed_at": close_at,
                "available_at": close_at,
                "pit_status": "pit_exact",
            },
            {
                "source": "tdx",
                "sector_type": "concept",
                "sector_id": "GN01",
                "stock_code": "000002",
                "stock_name": "跟风股",
                "market": 0,
                "trade_date": day,
                "observed_at": close_at,
                "available_at": close_at,
                "pit_status": "pit_exact",
            },
            {
                "source": "tdx",
                "sector_type": "concept",
                "sector_id": "GN01",
                "stock_code": "000003",
                "stock_name": "普通成分",
                "market": 0,
                "trade_date": day,
                "observed_at": close_at,
                "available_at": close_at,
                "pit_status": "pit_exact",
            },
            {
                "source": "tdx",
                "sector_type": "concept",
                "sector_id": "GN01",
                "stock_code": "000004",
                "stock_name": "第四成分",
                "market": 0,
                "trade_date": day,
                "observed_at": close_at,
                "available_at": close_at,
                "pit_status": "pit_exact",
            },
        ])
        repo.upsert_stock_daily([
            {
                "source": "tdx",
                "stock_code": code,
                "trade_date": day,
                "stock_name": name,
                "market": 0,
                "open": 10.0,
                "high": 11.0,
                "low": 9.8,
                "close": round(10.0 * (1 + pct), 2),
                "pre_close": 10.0,
                "pct_change": pct,
                "volume": 100000.0,
                "amount": amt,
                "is_st": False,
                "is_suspended": False,
                "is_limit_up": pct >= 0.099,
                "is_limit_down": False,
                "fetched_at": close_at,
                "available_at": close_at,
                "status": "final",
            }
            for code, name, pct, amt in (
                ("000001", "龙头股", 0.10, 9e8),
                ("000002", "跟风股", 0.05, 12e8),
                ("000003", "普通成分", 0.02, 5e8),
                ("000004", "第四成分", 0.01, 2e8),
            )
        ])

        quotes = [
            _make_quote("000001", "龙头股", pct=10.0, amount=9e8, main_net=2.0e8, update_date="2026-12-16"),
            _make_quote("000002", "跟风股", pct=5.0, amount=12e8, main_net=1.5e8, update_date="2026-12-16"),
            _make_quote("000003", "普通成分", pct=2.0, amount=5e8, main_net=0.4e8, update_date="2026-12-16"),
            _make_quote("000004", "第四成分", pct=1.0, amount=2e8, main_net=0.1e8, update_date="2026-12-16"),
        ]
        batch = compute_sector_capital_batch(
            quotes,
            {"concept": {"GN01": ["000001", "000002", "000003", "000004"]}, "industry": {}},
            {"concept": {"GN01": "测试概念"}, "industry": {}},
            trade_date=day,
            mode="close",
            captured_at=close_at,
            pit_members_date=day,
            pit_status="pit_exact",
        )
        persist_sector_capital_close(repo, batch, force=True)

        # Evaluate from DB without live quote_records (offline close replay)
        judged, _ = evaluate_close_sector_capital_judgment(
            repo, trade_date=day, as_of=close_at, persist=False
        )
        assert judged is not None
        res_scores = extract_resonance_scores(
            selection={"candidate_stocks": [{"stock_code": "000001", "composite_score": 88.5}]}
        )
        payload = build_sector_capital_report_payload(
            judged,
            resonance_scores=res_scores,
            repo=repo,
            as_of=close_at,
        )
        assert payload["constituent_capital_source"] == "stock_daily_leaders_only"
        assert payload["default_member_sort"] == "pct_change"
        # Leader 000001 keeps persisted main_net_amount; non-leader 000004 keeps None (never zero!)
        assert payload["stocks"]["000001"]["m"] == 2.0e8
        assert payload["stocks"]["000001"]["rs"] == 88.5
        assert payload["stocks"]["000004"]["m"] is None
        assert payload["stocks"]["000004"]["cr"] == "close_daily_no_stock_capital"
        assert payload["stocks"]["000004"]["rs"] is None
        assert any(a["code"] == "close_daily_no_stock_capital" for a in payload["anomalies"])
    finally:
        repo.close()


def test_render_report_backward_compatible_when_sector_capital_is_none():
    target_dates = [date(2026, 12, d) for d in (11, 14, 15, 16, 17)]
    rankings = {
        kind: {day: [{"sector_id": "a", "sector_name": "甲", "pct_change": 1.0}] for day in target_dates}
        for kind in ("GN", "HY")
    }
    coverage = {kind: {day: (1, 1) for day in target_dates} for kind in ("GN", "HY")}
    html = render_report(
        target_dates,
        rankings,
        coverage,
        generated_at=datetime(2026, 12, 17, 16, 30, tzinfo=TZ),
        source_note="legacy-check",
    )
    assert 'id="sector-capital-monitor"' not in html
    assert "sector-capital-payload" not in html
    assert "A股五日热点轮动（盘后）" in html


def test_rotation_runner_builds_and_publishes_sector_capital_report(tmp_path):
    db_path = tmp_path / "runner_m4.duckdb"
    day_close = date(2026, 12, 16)
    day_live = date(2026, 12, 17)
    close_at = datetime(2026, 12, 16, 16, 15, tzinfo=TZ)
    live_at = datetime(2026, 12, 17, 10, 30, tzinfo=TZ)

    repo = SectorRepository(db_path, read_only=False)
    try:
        repo.upsert_sector_members_snapshot([
            {
                "source": "tdx",
                "sector_type": "concept",
                "sector_id": "GN01",
                "stock_code": "000001",
                "stock_name": "算力甲",
                "market": 0,
                "trade_date": day_close,
                "observed_at": close_at,
                "available_at": close_at,
                "pit_status": "pit_exact",
            },
            {
                "source": "tdx",
                "sector_type": "industry",
                "sector_id": "HY01",
                "stock_code": "000001",
                "stock_name": "算力甲",
                "market": 0,
                "trade_date": day_close,
                "observed_at": close_at,
                "available_at": close_at,
                "pit_status": "pit_exact",
            },
        ])
        close_quotes = [_make_quote("000001", "算力甲", pct=6.5, amount=8e8, main_net=1.5e8, update_date="2026-12-16")]
        close_batch = compute_sector_capital_batch(
            close_quotes,
            {"concept": {"GN01": ["000001"]}, "industry": {"HY01": ["000001"]}},
            {"concept": {"GN01": "算力概念"}, "industry": {"HY01": "半导体"}},
            trade_date=day_close,
            mode="close",
            captured_at=close_at,
            pit_members_date=day_close,
            pit_status="pit_exact",
        )
        persist_sector_capital_close(repo, close_batch, force=True)
    finally:
        repo.close()

    # Verify _build_sector_capital_report for close and intraday (with close_baseline)
    close_cap, close_summary = rotation_runner._build_sector_capital_report(
        db_path=db_path,
        calendar=[day_close, day_live],
        target_date=day_close,
        report_status="close",
        finished_at=close_at,
        config=Config(),
    )
    assert close_cap is not None and close_summary is not None
    assert close_cap["mode"] == "close"
    assert close_cap["trade_date"] == "2026-12-16"

    close_cap_file = tmp_path / "latest-capital-close.json"
    close_cap_file.write_text(json.dumps(close_cap, ensure_ascii=False), encoding="utf-8")

    snap = SimpleNamespace(
        quote_time=live_at,
        stock_quotes=[
            _make_quote("000001", "算力甲", pct=9.98, amount=12e8, main_net=2.4e8, update_date="2026-12-17", update_time="10:30:00")
        ],
    )
    live_cap, live_summary = rotation_runner._build_sector_capital_report(
        db_path=db_path,
        calendar=[day_close, day_live],
        target_date=day_live,
        report_status="intraday",
        finished_at=live_at,
        config=Config(),
        close_capital_path=close_cap_file,
        intraday_snapshot=snap,
    )
    assert live_cap is not None and live_summary is not None
    assert live_cap["mode"] == "intraday"
    assert live_cap["close_baseline"]["trade_date"] == "2026-12-16"
    assert live_cap["stocks"]["000001"]["m"] == 2.4e8


def test_cli_sector_capital_html_output_offline(tmp_path):
    db_path = tmp_path / "cli_m4.duckdb"
    day = date(2026, 12, 16)
    close_at = datetime(2026, 12, 16, 16, 15, tzinfo=TZ)
    repo = SectorRepository(db_path, read_only=False)
    try:
        repo.upsert_sector_members_snapshot([
            {
                "source": "tdx",
                "sector_type": "concept",
                "sector_id": "GN01",
                "stock_code": "000001",
                "stock_name": "算力甲",
                "market": 0,
                "trade_date": day,
                "observed_at": close_at,
                "available_at": close_at,
                "pit_status": "pit_exact",
            },
            {
                "source": "tdx",
                "sector_type": "concept",
                "sector_id": "GN01",
                "stock_code": "000002",
                "stock_name": "算力乙",
                "market": 0,
                "trade_date": day,
                "observed_at": close_at,
                "available_at": close_at,
                "pit_status": "pit_exact",
            },
        ])
        repo.upsert_stock_daily([
            {
                "source": "tdx",
                "stock_code": code,
                "trade_date": day,
                "stock_name": name,
                "market": 0,
                "open": 10.0,
                "high": 11.0,
                "low": 9.8,
                "close": round(10.0 * (1 + pct), 2),
                "pre_close": 10.0,
                "pct_change": pct,
                "volume": 100000.0,
                "amount": amt,
                "is_st": False,
                "is_suspended": False,
                "is_limit_up": pct >= 0.099,
                "is_limit_down": False,
                "fetched_at": close_at,
                "available_at": close_at,
                "status": "final",
            }
            for code, name, pct, amt in (("000001", "算力甲", 0.10, 9e8), ("000002", "算力乙", 0.03, 4e8))
        ])
        quotes = [
            _make_quote("000001", "算力甲", pct=10.0, amount=9e8, main_net=1.8e8, update_date="2026-12-16"),
            _make_quote("000002", "算力乙", pct=3.0, amount=4e8, main_net=0.4e8, update_date="2026-12-16"),
        ]
        batch = compute_sector_capital_batch(
            quotes,
            {"concept": {"GN01": ["000001", "000002"]}, "industry": {}},
            {"concept": {"GN01": "算力概念"}, "industry": {}},
            trade_date=day,
            mode="close",
            captured_at=close_at,
            pit_members_date=day,
            pit_status="pit_exact",
        )
        persist_sector_capital_close(repo, batch, force=True)
    finally:
        repo.close()

    html_out = tmp_path / "standalone_m4.html"
    # Without --judge, --html-output must raise SystemExit
    try:
        sr_cli.main([
            "sector-capital",
            "--db", str(db_path),
            "--date", "2026-12-16",
            "--known-at", "2026-12-16T16:15:00+08:00",
            "--html-output", str(html_out),
        ])
    except SystemExit as exc:
        assert "--judge" in str(exc)
    else:
        raise AssertionError("--html-output without --judge should fail with SystemExit")

    sr_cli.main([
        "sector-capital",
        "--db", str(db_path),
        "--date", "2026-12-16",
        "--known-at", "2026-12-16T16:15:00+08:00",
        "--judge",
        "--html-output", str(html_out),
    ])
    assert html_out.exists()
    content = html_out.read_text(encoding="utf-8")
    assert 'id="sector-capital-monitor"' in content
    assert "算力概念" in content
    assert "实时发酵榜" in content
    assert "升温潜伏榜" in content


def _find_chrome_binary() -> str | None:
    candidates = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        shutil.which("google-chrome"),
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
    ]
    for path in candidates:
        if path and Path(path).exists():
            return path
    return None


def _build_full_integrated_report_html() -> str:
    intraday_cap, _ = _build_rich_intraday_and_close_payloads()
    target_dates = [date(2026, 12, d) for d in (11, 14, 15, 16, 17)]
    rankings = {
        kind: {
            day: [
                {"sector_id": f"{kind}{i:02d}", "sector_name": f"{kind}板块{i:02d}", "pct_change": 4.0 - i * 0.5}
                for i in range(1, 4)
            ]
            for day in target_dates
        }
        for kind in ("GN", "HY")
    }
    coverage = {kind: {day: (3, 3) for day in target_dates} for kind in ("GN", "HY")}

    hs_row_cand = {
        "sector_id": "880001",
        "sector_name": "人工智能",
        "roles": ["candidate"],
        "total_score": 88.5,
        "current_rank": 1.0,
        "persistence_count": 3,
        "r5": 0.08,
        "r10": 0.14,
        "r5_excess": 0.06,
        "r10_excess": 0.11,
        "rs_score": 91.0,
        "trend_score": 100.0,
        "amount_ratio": 1.65,
        "confirmed_stage": "发酵",
        "raw_signal": "发酵",
        "stage_start_date": "2026-12-15",
        "stage_start_unknown": False,
        "duration_trading_days": 2,
        "is_today_unknown": False,
        "history": [],
    }
    hs_row_launch = {
        **hs_row_cand,
        "sector_id": "880002",
        "sector_name": "算力租赁",
        "roles": ["launch"],
        "total_score": 82.0,
        "current_rank": 2.0,
        "confirmed_stage": "启动",
        "raw_signal": "启动",
    }
    hotspots = {
        "report_status": "intraday",
        "trade_date": "2026-12-16",
        "catalog_fingerprint": "abcdef1234567890",
        "replay_label": "当前目录回放",
        "research_status": "研究观察",
        "benchmark": {"name": "CSI300"},
        "parameters": {"candidate_min_persistence_count": 2, "candidate_min_rs_score": 70, "candidate_top_n": 20},
        "intraday_isolation": {"note": "盘中隔离"},
        "groups": {
            kind: {
                "type": kind,
                "label": "概念板块" if kind == "GN" else "行业板块",
                "trade_date": "2026-12-16",
                "mode": "scored",
                "quality_gate": {"passed": True, "valid_count": 100, "expected_count": 100, "min_coverage": 1.0, "coverage_threshold": 0.95, "issues": []},
                "models": {
                    "light_v1": {
                        "enabled": True,
                        "confirmed_count": 1,
                        "displayed_count": 2,
                        "confirmed_candidates": [hs_row_cand],
                        "unified_rows": [hs_row_cand, hs_row_launch],
                    },
                    "full_v1": {"enabled": False, "confirmed_candidates": [], "unified_rows": []},
                },
                "stage_summary": {"发酵": 1, "启动": 1},
            }
            for kind in ("GN", "HY")
        },
    }
    regime_close = {
        "report_status": "close",
        "trade_date": "2026-12-16",
        "model_version": "market_regime_full_v1",
        "total_score": 68.4,
        "regime_label": "中性",
        "advice": "昨收中性偏强观察",
        "scores": {"index_trend": 70.0, "volume": 65.0, "breadth": 68.0, "zt_emotion": 72.0, "capital": 64.0},
        "effective_weights": {"index_trend": 0.25, "volume": 0.20, "breadth": 0.25, "zt_emotion": 0.20, "capital": 0.10},
        "components": {
            "index_trend": {"details": []},
            "volume": {"today_yi": 18000.0, "avg20_yi": 17000.0, "delta_pct": 5.8},
            "breadth": {"up_count": 3100, "down_count": 1800, "flat_count": 100, "hy_up_count": 80, "hy_total_count": 120},
            "zt_emotion": {"today_zt_nonst": 65, "today_dt_nonst": 5, "streak_count": 10, "max_streak": 4},
            "capital": {"main_net_yi": 52.3, "non_zero_stocks": 4800, "covered_stocks": 5000},
        },
        "zt_feedback": {"prev_zt_count": 50, "valid_count": 49, "median_pct": 1.2, "mean_pct": 1.5, "positive_ratio": 0.65, "promoted_count": 9, "limit_down_count": 1},
    }
    market_regime = {
        **regime_close,
        "report_status": "intraday",
        "trade_date": "2026-12-17",
        "total_score": 76.2,
        "regime_label": "强势",
        "advice": "盘中强势观察",
        "intraday_meta": {"quote_time": "2026-12-17T14:30:05+08:00", "elapsed_minutes": 210, "projection_factor": 1.14},
        "close_baseline": regime_close,
    }
    sel_close = {
        "report_status": "close",
        "trade_date": "2026-12-16",
        "summary": {"concept_scored_count": 10, "industry_scored_count": 5, "candidate_count": 1},
        "candidate_stocks": [{
            "stock_code": "000001",
            "stock_name": "算力龙头",
            "composite_score": 90.0,
            "concept_score": 91.0,
            "industry_score": 88.0,
            "cluster_name": "算力簇",
            "industry_name": "半导体",
            "industry_rank": 1,
            "concept_stage": "发酵",
            "industry_stage": "启动",
            "lifecycle_window_label": "共振窗口",
            "stock_rs": 92.0,
            "r5": 0.12,
            "r10": 0.20,
            "pct_change": 0.05,
        }],
    }
    selection = {
        **sel_close,
        "report_status": "intraday",
        "trade_date": "2026-12-17",
        "close_baseline": sel_close,
    }
    return render_report(
        target_dates,
        rankings,
        coverage,
        generated_at=datetime(2026, 12, 17, 14, 31, 0, tzinfo=TZ),
        source_note="browser-interactive-test",
        report_status="intraday",
        hotspots=hotspots,
        selection=selection,
        market_regime=market_regime,
        sector_capital=intraday_cap,
    )


def test_browser_interactive_m4_3_and_original_report(tmp_path):
    """Real headless Chrome CDP interactive verification of M4-3 & original report sections."""
    chrome = _find_chrome_binary()
    node = shutil.which("node")
    if not chrome or not node:
        # Environment lacks Chrome or Node; unit tests above still run.
        return

    html_path = tmp_path / "m4_3_integrated_report.html"
    html_path.write_text(_build_full_integrated_report_html(), encoding="utf-8")

    driver_js = r"""
const { spawn } = require('child_process');
const path = require('path');

const chromeBin = process.argv[2];
const htmlFile = process.argv[3];
const userDataDir = process.argv[4];
const fileUrl = 'file://' + path.resolve(htmlFile);

async function run() {
  const proc = spawn(chromeBin, [
    '--headless=new',
    '--no-sandbox',
    '--disable-gpu',
    '--disable-dev-shm-usage',
    '--remote-debugging-port=0',
    `--user-data-dir=${userDataDir}`,
    'about:blank',
  ], { stdio: ['ignore', 'pipe', 'pipe'] });

  let wsBrowserUrl = null;
  let stderrBuf = '';
  try {
    wsBrowserUrl = await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error('Chrome startup timeout: ' + stderrBuf)), 15000);
      proc.stderr.on('data', chunk => {
        stderrBuf += chunk.toString();
        const m = stderrBuf.match(/DevTools listening on (ws:\/\/[^\s]+)/);
        if (m) { clearTimeout(timer); resolve(m[1]); }
      });
      proc.on('exit', code => { clearTimeout(timer); reject(new Error('Chrome exited early: ' + code + ' ' + stderrBuf)); });
    });

    const port = new URL(wsBrowserUrl).port;
    const targets = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
    const pageTarget = targets.find(t => t.type === 'page') || targets[0];
    if (!pageTarget || !pageTarget.webSocketDebuggerUrl) {
      throw new Error('No page target found: ' + JSON.stringify(targets));
    }

    const ws = new WebSocket(pageTarget.webSocketDebuggerUrl);
    await new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; });

    let nextId = 1;
    const pending = new Map();
    const consoleErrors = [];
    const pageExceptions = [];
    let loadResolve = null;

    ws.onmessage = ev => {
      const msg = JSON.parse(ev.data);
      if (msg.id && pending.has(msg.id)) {
        const { res, rej } = pending.get(msg.id);
        pending.delete(msg.id);
        if (msg.error) rej(new Error(JSON.stringify(msg.error)));
        else res(msg.result);
      } else if (msg.method === 'Page.loadEventFired' && loadResolve) {
        loadResolve();
        loadResolve = null;
      } else if (msg.method === 'Runtime.exceptionThrown') {
        pageExceptions.push(msg.params.exceptionDetails);
      } else if (msg.method === 'Runtime.consoleAPICalled' && msg.params.type === 'error') {
        consoleErrors.push(msg.params.args.map(a => a.value || a.description).join(' '));
      }
    };

    const send = (method, params = {}) => new Promise((res, rej) => {
      const id = nextId++;
      pending.set(id, { res, rej });
      ws.send(JSON.stringify({ id, method, params }));
    });

    const evalJs = async expression => {
      const r = await send('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true });
      if (r.exceptionDetails) throw new Error('Eval exception: ' + JSON.stringify(r.exceptionDetails));
      return r.result ? r.result.value : undefined;
    };

    await send('Page.enable');
    await send('Runtime.enable');
    const loaded = new Promise(res => { loadResolve = res; });
    await send('Page.navigate', { url: fileUrl });
    await loaded;

    const result = await evalJs(`(() => {
      const fail = msg => { throw new Error(msg); };
      const eq = (a, b, msg) => {
        const sa = JSON.stringify(a), sb = JSON.stringify(b);
        if (sa !== sb) fail(msg + ': got ' + sa + ', expected ' + sb);
      };

      // 1. Original report interactions: top tabs (GN <-> HY)
      document.querySelector('.tabs button[data-target="HY"]').click();
      eq(document.getElementById('panel-HY').classList.contains('active'), true, 'HY tab active');
      eq(document.getElementById('panel-GN').classList.contains('active'), false, 'GN tab inactive');
      document.querySelector('.tabs button[data-target="GN"]').click();
      eq(document.getElementById('panel-GN').classList.contains('active'), true, 'GN tab restored');

      // 2. Original hotspot filter bar
      const launchFilterBtn = document.querySelector('#panel-GN .filter-bar button[data-filter="launch"]');
      if (!launchFilterBtn) fail('Missing hotspot launch filter button');
      launchFilterBtn.click();
      const visibleHsRows = [...document.querySelectorAll('#hs-GN-light_v1 tbody tr[data-roles]')].filter(tr => !tr.classList.contains('hidden'));
      eq(visibleHsRows.length, 1, 'Hotspot launch filter shows 1 row');
      eq(visibleHsRows[0].firstElementChild.textContent.trim(), '1', 'Filtered hotspot row renumbered to 1');
      document.querySelector('#panel-GN .filter-bar button[data-filter="all"]').click();

      // 3. Original market-regime & selection model-switch tabs
      document.querySelector('#market-regime button[data-model-target="rg-close"]').click();
      eq(document.querySelector('#market-regime [data-model-view="rg-close"]').classList.contains('active'), true, 'regime close view active');
      document.querySelector('#market-regime button[data-model-target="rg-intraday"]').click();
      document.querySelector('#dual-sector-selection button[data-model-target="sel-close"]').click();
      eq(document.querySelector('#dual-sector-selection [data-model-view="sel-close"]').classList.contains('active'), true, 'selection close view active');
      document.querySelector('#dual-sector-selection button[data-model-target="sel-intraday"]').click();

      // 4. M4-3 metadata, timestamps, anomalies, dual boards & capital_leading
      const capRoot = document.getElementById('sector-capital-monitor');
      if (!capRoot) fail('Missing #sector-capital-monitor');
      const liveView = capRoot.querySelector('[data-model-view="cap-intraday"]');
      if (!liveView.classList.contains('active')) fail('cap-intraday should be active by default');
      const metaText = liveView.querySelector('.cap-meta-bar').textContent;
      if (!metaText.includes('2026-12-17') || !metaText.includes('14:30:05') || !metaText.includes('全A参考')) {
        fail('Meta bar missing timestamp or benchmark: ' + metaText);
      }
      const anomText = liveView.querySelector('.cap-anomalies').textContent;
      if (!anomText.includes('北交所资金隔离')) fail('Missing BSE anomaly banner');

      const gnPane = liveView.querySelector('.cap-type-pane[data-cap-type="concept"]');
      if (!gnPane.classList.contains('active')) fail('concept pane should be active by default');
      if (!gnPane.querySelector('.cap-board-ferment').textContent.includes('算力主线')) fail('Fermenting board missing 算力主线');
      if (!gnPane.querySelector('.cap-board-warm').textContent.includes('机器人升温')) fail('Warming board missing 机器人升温');
      if (!gnPane.querySelector('.cap-lead-strip').textContent.includes('固态电池先行')) fail('Capital leading strip missing 固态电池先行');

      // 5. M4-3 role filter pills
      const visibleRoleGroups = () => [...gnPane.querySelectorAll('.cap-role-group')]
        .filter(g => !g.classList.contains('hidden'))
        .map(g => g.dataset.roleGroup);
      eq(visibleRoleGroups().includes('neutral_watch'), false, 'neutral_watch hidden by default');
      gnPane.querySelector('button[data-cap-role-filter="mainline"]').click();
      eq(visibleRoleGroups(), ['mainline'], 'filter mainline');
      gnPane.querySelector('button[data-cap-role-filter="ebbing_crash"]').click();
      eq(visibleRoleGroups(), ['ebbing_crash'], 'filter ebbing_crash');
      gnPane.querySelector('button[data-cap-role-filter="neutral_watch"]').click();
      eq(visibleRoleGroups(), ['neutral_watch'], 'filter neutral_watch');
      gnPane.querySelector('button[data-cap-role-filter="active5"]').click();
      eq(visibleRoleGroups(), ['mainline', 'rotation_relay', 'repair_trial', 'ebbing', 'ebbing_crash'], 'filter active5 restored');

      // 6. Expand constituent stocks on GN01 role card & verify 4-way sort + missing-always-last
      const roleCard = gnPane.querySelector('.cap-roles-section .cap-card[data-sector-key="concept:GN01"]');
      if (!roleCard) fail('Missing role card for concept:GN01');
      const expBtn = roleCard.querySelector('.cap-expand-btn');
      expBtn.click();
      eq(expBtn.getAttribute('aria-expanded'), 'true', 'expand button aria-expanded=true');
      const box = roleCard.querySelector('.cap-members-box');
      eq(box.hidden, false, 'members box visible');

      const getCodes = container => [...container.querySelectorAll('tbody tr.cap-stock-row')].map(r => r.dataset.stockCode);
      // Default sort: main_net_amount desc -> 000001 (2.2e8), 000002 (1.6e8), 000003 (0.6e8), 830001 (null -> last)
      eq(getCodes(box), ['000001', '000002', '000003', '830001'], 'main_net_amount desc order');

      // Verify BSE 830001 displays '—' (never 0) for main_net_amount, net_inflow_ratio, resonance_score, and safely renders </script>
      const bseCells = [...box.querySelector('tbody tr[data-stock-code="830001"]').querySelectorAll('td')].map(td => td.textContent.trim());
      if (!bseCells[1].includes('北交算力</script>')) fail('BSE name not safely rendered: ' + bseCells[1]);
      eq(bseCells[4], '—', 'BSE main_net_amount must be —');
      eq(bseCells[5], '—', 'BSE net_inflow_ratio must be —');
      eq(bseCells[7], '—', 'BSE resonance_score must be —');

      // Toggle main_net_amount to asc -> 830001 (missing) MUST stay last!
      box.querySelector('.cap-sort-btn[data-sort-key="main_net_amount"]').click();
      eq(getCodes(box), ['000003', '000002', '000001', '830001'], 'main_net_amount asc keeps missing last');

      // Sort by amount desc & asc
      box.querySelector('.cap-sort-btn[data-sort-key="amount"]').click();
      eq(getCodes(box), ['000002', '000001', '000003', '830001'], 'amount desc order');
      box.querySelector('.cap-sort-btn[data-sort-key="amount"]').click();
      eq(getCodes(box), ['830001', '000003', '000001', '000002'], 'amount asc order');

      // Sort by pct_change desc & asc
      box.querySelector('.cap-sort-btn[data-sort-key="pct_change"]').click();
      eq(getCodes(box), ['000001', '000002', '000003', '830001'], 'pct_change desc order');
      box.querySelector('.cap-sort-btn[data-sort-key="pct_change"]').click();
      eq(getCodes(box), ['830001', '000003', '000002', '000001'], 'pct_change asc order');

      // Sort by resonance_score desc & asc -> 830001 (missing) MUST stay last in BOTH directions!
      box.querySelector('.cap-sort-btn[data-sort-key="resonance_score"]').click();
      eq(getCodes(box), ['000001', '000002', '000003', '830001'], 'resonance_score desc order');
      box.querySelector('.cap-sort-btn[data-sort-key="resonance_score"]').click();
      eq(getCodes(box), ['000003', '000002', '000001', '830001'], 'resonance_score asc keeps missing last');

      // 7. Click stock row fires sector-capital:stock-select CustomEvent & marks .selected
      let selectedEvent = null;
      capRoot.addEventListener('sector-capital:stock-select', e => { selectedEvent = e.detail; }, { once: true });
      const row000001 = box.querySelector('tbody tr[data-stock-code="000001"]');
      row000001.click();
      eq(row000001.classList.contains('selected'), true, 'clicked stock row gets .selected');
      eq(selectedEvent, { stockCode: '000001', stockName: '算力龙头', sectorKey: 'concept:GN01', viewKey: 'cap-intraday' }, 'stock-select CustomEvent payload');

      // 8. Collapse constituent box
      expBtn.click();
      eq(expBtn.getAttribute('aria-expanded'), 'false', 'collapse button aria-expanded=false');
      eq(box.hidden, true, 'members box hidden after collapse');

      // 9. Expand same sector GN01 from fermenting dual-board card (verifies zero ID collision)
      const boardCard = gnPane.querySelector('.cap-board-ferment .cap-card[data-sector-key="concept:GN01"]');
      if (!boardCard) fail('Missing fermenting board card for concept:GN01');
      boardCard.querySelector('.cap-expand-btn').click();
      const boardBox = boardCard.querySelector('.cap-members-box');
      eq(boardBox.hidden, false, 'board card members box visible independently');
      eq(getCodes(boardBox), ['000001', '000002', '000003', '830001'], 'board card members rendered');
      eq(box.hidden, true, 'role card box remained collapsed');

      // 10. Switch Concept GN <-> Industry HY (strict separation)
      liveView.querySelector('.cap-type-switch button[data-cap-type-target="industry"]').click();
      const hyPane = liveView.querySelector('.cap-type-pane[data-cap-type="industry"]');
      eq(hyPane.classList.contains('active'), true, 'industry pane active');
      eq(gnPane.classList.contains('active'), false, 'concept pane hidden');
      if (!hyPane.textContent.includes('半导体行业') || !hyPane.textContent.includes('煤炭开采')) {
        fail('Industry pane missing expected HY sectors');
      }

      // 11. Switch Intraday <-> Close baseline inside #sector-capital-monitor
      capRoot.querySelector('.model-switch button[data-model-target="cap-close"]').click();
      const closeView = capRoot.querySelector('[data-model-view="cap-close"]');
      eq(closeView.classList.contains('active'), true, 'cap-close view active');
      eq(liveView.classList.contains('active'), false, 'cap-intraday view inactive');
      const closeCard = closeView.querySelector('.cap-roles-section .cap-card[data-sector-key="concept:GN01"]');
      if (!closeCard) fail('Missing close view role card for GN01');
      closeCard.querySelector('.cap-expand-btn').click();
      const closeBox = closeCard.querySelector('.cap-members-box');
      eq(closeBox.hidden, false, 'close view members box visible');
      closeBox.querySelector('.cap-sort-btn[data-sort-key="amount"]').click();
      eq(getCodes(closeBox), ['000002', '000001', '000003', '830001'], 'close view sort works independently');

      return { ok: true, checks: 11 };
    })()`);

    ws.close();
    console.log(JSON.stringify({ result, consoleErrors, pageExceptions }));
    if (consoleErrors.length || pageExceptions.length) {
      process.exitCode = 1;
    }
  } finally {
    proc.kill('SIGKILL');
  }
}

run().catch(err => {
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
});
"""
    script_path = tmp_path / "cdp_verify.js"
    script_path.write_text(driver_js, encoding="utf-8")
    profile_dir = tmp_path / "chrome_profile"
    profile_dir.mkdir()

    proc = subprocess.run(
        [node, str(script_path), chrome, str(html_path), str(profile_dir)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"Browser interactive check failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    summary = json.loads(proc.stdout.strip().splitlines()[-1])
    assert summary["result"] == {"ok": True, "checks": 11}
    assert summary["consoleErrors"] == []
    assert summary["pageExceptions"] == []

