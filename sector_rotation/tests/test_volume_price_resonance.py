"""Comprehensive acceptance tests for Volume-Price x Sector-Capital Resonance (P0/P1/P2).

Covers all 7 sections of `.omx/plans/test-spec-vp-resonance.md`:
1. P0 pure filter logic, original watchlist/tracking deep-equality regression, edge cases, cardinality.
2. P1 runner integration (close/warn/block/intraday/cache/force/rollback), failure isolation, PIT immutability.
3. P2 forward payoff simulation, worked example, identical groups, sample gates, delayed exits, determinism.
4. HTML independent sections, units, collapsible tables, intraday read-only review, Dec 25 read-only diagnostic.
6. Cross-batch capital/role guard, future observed_at group filtering, confirm failure & restart recovery.
7. Publish retry after provable failure, ambiguous isolation, confirmed conflict, multi-group/3-way digest,
   empty/unenterable days in mature set, and 100 vs 101 invalid bootstrap draws (95% boundary).
"""

from __future__ import annotations

import copy
from datetime import date, datetime, timedelta
import hashlib
import json
import math
from pathlib import Path
import random
import shutil
from typing import Any

import duckdb
import pytest

from sector_rotation.config import Config
from sector_rotation.services import rotation_runner
from sector_rotation.services.breadth import StockDailyBar
from sector_rotation.services.calendar import SHANGHAI
from sector_rotation.services.rotation_report import generate_report
from sector_rotation.services.volume_price_payoff import simulate_trade
from sector_rotation.services.volume_price_resonance import (
    VP_RESONANCE_BASELINE_VERSION,
    VP_RESONANCE_ROLE_MODEL_VERSION,
    VP_RESONANCE_RULE_VERSION,
    VP_RESONANCE_SIM_VERSION,
    build_volume_price_resonance,
    classify_simulated_trade,
    compute_members_digest,
    evaluate_resonance_gates,
    evaluate_resonance_review_from_records,
    paired_block_bootstrap_resonance,
)
from sector_rotation.services.volume_price_resonance_tracking import (
    bind_resonance_publication,
    build_confirmed_resonance_review,
    confirm_resonance_publication,
    ensure_vp_resonance_tables,
    reconcile_resonance_on_startup,
    record_resonance_exclusion,
    stage_resonance_run,
    update_resonance_outcomes,
)
from sector_rotation.storage.repository import SectorRepository


REPO_ROOT = Path(__file__).resolve().parents[2]
DAY_T = date(2026, 4, 20)
KNOWN_AT = datetime(2026, 4, 20, 17, 30, tzinfo=SHANGHAI)
CAP_AVAIL = datetime(2026, 4, 20, 16, 0, tzinfo=SHANGHAI)
CAP_FETCH = datetime(2026, 4, 20, 17, 0, tzinfo=SHANGHAI)
ROLE_COMP = datetime(2026, 4, 20, 17, 5, tzinfo=SHANGHAI)


# ---------------------------------------------------------------------------
# Shared Helpers & Synthetic Fixture Builders
# ---------------------------------------------------------------------------


def _trading_days(start: date, count: int) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _make_watch_item(
    rank: int,
    code: str,
    *,
    name: str | None = None,
    pattern_key: str = "A",
    score: float = 85.0,
    pct_change: float = 0.032,
) -> dict[str, Any]:
    return {
        "rank": rank,
        "stock_code": code,
        "stock_name": name or f"测试股{rank}",
        "pattern_key": pattern_key,
        "pattern_label": "放量起爆" if pattern_key == "A" else ("回踩缩量" if pattern_key == "B" else "双形态"),
        "score": round(score, 2),
        "pct_change": pct_change,
        "vol_ratio": 2.4,
        "days_label": "3日",
        "pullback_vol_ratio": 0.65,
        "retracement": 0.25,
        "industry_name": "测试行业",
        "reason": "量价测试命中",
    }


def _make_watch_payload(
    items: list[dict[str, Any]],
    *,
    trade_date: date = DAY_T,
    display_date: date | None = None,
    status: str | None = None,
    active_version: str = VP_RESONANCE_BASELINE_VERSION,
    mode: str = "close",
    is_intraday_estimate: bool = False,
) -> dict[str, Any]:
    eff_status = status or ("ready" if items else "empty")
    return {
        "status": eff_status,
        "mode": mode,
        "active_version": active_version,
        "trade_date": trade_date.isoformat(),
        "display_date": (display_date or trade_date).isoformat(),
        "is_intraday_estimate": is_intraday_estimate,
        "top_n": 20,
        "min_display_score": 70.0,
        "summary": {
            "hit_a_count": len(items),
            "hit_b_count": 0,
            "both_hit_count": 0,
            "dedup_hit_count": len(items),
            "passed_threshold_count": len(items),
            "displayed_count": len(items),
            "eligible_stocks": 100,
            "total_stocks": 120,
        },
        "items": items,
    }


def _make_members_snapshot(
    members_by_sector: dict[str, list[str] | tuple[str, ...]],
    *,
    trade_date: date = DAY_T,
    source: str = "tdx",
    observed_at: datetime = CAP_FETCH,
    available_at: datetime = CAP_AVAIL,
    sector_names: dict[str, str] | None = None,
    status: str = "ok",
    is_single_group: bool = True,
    observed_at_groups: list[str] | None = None,
) -> dict[str, Any]:
    norm = {k: tuple(sorted(set(v))) for k, v in members_by_sector.items()}
    return {
        "source": source,
        "sector_type": "industry",
        "trade_date": trade_date.isoformat(),
        "status": status,
        "is_single_group": is_single_group,
        "observed_at": observed_at.isoformat(),
        "observed_at_groups": observed_at_groups or [observed_at.isoformat()],
        "available_at": available_at.isoformat(),
        "members_digest": compute_members_digest(norm),
        "members_by_sector": norm,
        "sector_names": sector_names or {k: f"行业{k}" for k in norm},
        "row_count": sum(len(v) for v in norm.values()),
    }


def _make_capital_row(
    sector_id: str,
    main_net_amount: float | None,
    *,
    member_count: int = 1,
    capital_coverage: float | None = 0.95,
    sector_name: str | None = None,
    source: str = "tdx",
    sector_type: str = "industry",
    trade_date: date = DAY_T,
    status: str = "final",
    pit_status: str = "pit_exact",
    fetched_at: datetime = CAP_FETCH,
    available_at: datetime = CAP_AVAIL,
) -> dict[str, Any]:
    return {
        "source": source,
        "sector_type": sector_type,
        "sector_id": sector_id,
        "sector_name": sector_name or f"行业{sector_id}",
        "trade_date": trade_date,
        "member_count": member_count,
        "capital_valid_count": member_count,
        "capital_coverage": capital_coverage,
        "main_net_amount": main_net_amount,
        "net_inflow_ratio": 0.05 if (main_net_amount or 0) > 0 else -0.05,
        "fetched_at": fetched_at,
        "available_at": available_at,
        "pit_status": pit_status,
        "status": status,
    }


def _make_role_row(
    sector_id: str,
    *,
    role: str = "main_attack",
    role_label: str = "主攻",
    source: str = "tdx",
    sector_type: str = "industry",
    trade_date: date = DAY_T,
    model_version: str = VP_RESONANCE_ROLE_MODEL_VERSION,
    computed_at: datetime = ROLE_COMP,
    available_at: datetime = CAP_AVAIL,
    data_status: str = "ok",
) -> dict[str, Any]:
    return {
        "source": source,
        "sector_type": sector_type,
        "sector_id": sector_id,
        "trade_date": trade_date,
        "model_version": model_version,
        "role": role,
        "role_label": role_label,
        "data_status": data_status,
        "computed_at": computed_at,
        "available_at": available_at,
    }


def _build_runner_db_and_probe(
    tmp_path: Path,
    *,
    target_date: date,
    calendar: list[date],
    now: datetime,
    hy_main_net: dict[str, float] | None = None,
    hy_coverage: dict[str, float] | None = None,
) -> tuple[Path, Any]:
    """Create a minimal DuckDB with stock_daily (generating Pattern A hits), pit_exact industry members,
    sector_capital_daily, sector_capital_role_daily, plus a fake probe_fn for rotation_runner.run.
    """
    db_path = tmp_path / "test_sector_rotation.duckdb"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    repo = SectorRepository(db_path, read_only=False)
    try:
        hy_sectors = [
            ("HY001", "半导体"),
            ("HY002", "煤炭"),
        ]
        gn_sectors = [
            ("GN001", "人工智能"),
            ("GN002", "算力"),
        ]
        stocks_by_hy = {
            "HY001": ["600001", "600002"],
            "HY002": ["600003", "600004"],
        }
        all_codes = [c for codes in stocks_by_hy.values() for c in codes]
        # Register sector info
        for sid, sname in hy_sectors:
            repo.db.execute(
                """INSERT INTO sector_info (source, sector_type, sector_id, sector_name, first_seen, last_seen)
                   VALUES ('tdx', 'industry', ?, ?, ?, ?)""",
                [sid, sname, target_date, target_date],
            )
        for sid, sname in gn_sectors:
            repo.db.execute(
                """INSERT INTO sector_info (source, sector_type, sector_id, sector_name, first_seen, last_seen)
                   VALUES ('tdx', 'concept', ?, ?, ?, ?)""",
                [sid, sname, target_date, target_date],
            )

        # Insert 65 trading days of stock bars up to target_date matching Path A (MA60 + sideways + breakout)
        hist_days = [d for d in calendar if d <= target_date][-65:]
        obs_dt = datetime(target_date.year, target_date.month, target_date.day, 15, 30, tzinfo=SHANGHAI)
        avail_dt = datetime(target_date.year, target_date.month, target_date.day, 16, 0, tzinfo=SHANGHAI)

        stock_rows = []
        n_days = len(hist_days)
        t_idx = n_days - 1
        bg_start = t_idx - 20
        for idx_c, code in enumerate(all_codes):
            base = 12.0
            base_vol = 15_000_000.0
            bg_amp = 0.06 + idx_c * 0.008
            today_vr = 2.4 - idx_c * 0.1
            prev_c = base
            for i, d in enumerate(hist_days):
                if i < bg_start:
                    c = base
                    o = c * 0.995
                    h = c * 1.005
                    lo = c * 0.995
                    vol = base_vol
                elif i < t_idx:
                    pos = i - bg_start
                    c = base * (1.0 + 0.01 * (pos / 19.0))
                    h = base * (1.0 + bg_amp) if pos == 10 else max(c, base * 1.005)
                    lo = base if pos == 5 else min(c, base * 1.002)
                    o = min(max(c * 0.999, lo), h)
                    vol = base_vol
                else:
                    c = prev_c * 1.022
                    span = max(0.20, c * 0.03)
                    lo = c - 0.88 * span
                    h = lo + span
                    o = min(max(c - 0.05, lo), h)
                    vol = base_vol * today_vr
                pct = (c - prev_c) / prev_c if prev_c > 0 else 0.0
                bar_avail = datetime(d.year, d.month, d.day, 16, 0, tzinfo=SHANGHAI)
                stock_rows.append(
                    [
                        "tdx",
                        code,
                        d,
                        f"样本股{code}",
                        1,
                        round(o, 4),
                        round(h, 4),
                        round(lo, 4),
                        round(c, 4),
                        round(prev_c, 4),
                        round(pct, 6),
                        vol,
                        round(vol * c, 2),
                        False,
                        False,
                        False,
                        False,
                        date(2020, 1, 2),
                        round(o, 4),
                        round(h, 4),
                        round(lo, 4),
                        round(c, 4),
                        1.0,
                        bar_avail,
                        bar_avail,
                        "final",
                    ]
                )
                prev_c = c

        repo.db.executemany(
            """INSERT INTO stock_daily (
                source, stock_code, trade_date, stock_name, market,
                open, high, low, close, pre_close, pct_change, volume, amount,
                is_st, is_suspended, is_limit_up, is_limit_down, list_date,
                qfq_open, qfq_high, qfq_low, qfq_close, adj_factor,
                fetched_at, available_at, status
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            stock_rows,
        )

        # Insert single-group pit_exact industry members on target_date (and T-1 for intraday fallback)
        mem_rows = []
        for d in [hist_days[-2], target_date]:
            d_obs = datetime(d.year, d.month, d.day, 15, 30, tzinfo=SHANGHAI)
            d_avail = datetime(d.year, d.month, d.day, 16, 0, tzinfo=SHANGHAI)
            for sid, codes in stocks_by_hy.items():
                for c in codes:
                    mem_rows.append(["tdx", "industry", sid, c, d, d_obs, d_avail, "pit_exact"])
            for c in all_codes:
                mem_rows.append(["tdx", "concept", "GN001", c, d, d_obs, d_avail, "pit_exact"])
        repo.db.executemany(
            """INSERT INTO sector_members (
                source, sector_type, sector_id, stock_code, trade_date,
                observed_at, available_at, pit_status
            ) VALUES (?,?,?,?,?,?,?,?)""",
            mem_rows,
        )

        # Insert sector_capital_daily & sector_capital_role_daily on target_date
        cap_amounts = hy_main_net if hy_main_net is not None else {"HY001": 50_000_000.0, "HY002": -20_000_000.0}
        cap_covs = hy_coverage if hy_coverage is not None else {"HY001": 1.0, "HY002": 1.0}
        cap_rows = []
        role_rows = []
        for sid, sname in hy_sectors:
            amt = cap_amounts[sid]
            cov = cap_covs[sid]
            cap_rows.append(
                {
                    "source": "tdx",
                    "sector_type": "industry",
                    "sector_id": sid,
                    "sector_name": sname,
                    "trade_date": target_date,
                    "member_count": len(stocks_by_hy[sid]),
                    "capital_valid_count": len(stocks_by_hy[sid]),
                    "capital_coverage": cov,
                    "main_net_amount": amt,
                    "net_inflow_ratio": 0.06 if amt > 0 else -0.04,
                    "fetched_at": obs_dt,
                    "available_at": avail_dt,
                    "pit_status": "pit_exact",
                    "status": "final",
                }
            )
            role_rows.append(
                {
                    "source": "tdx",
                    "sector_type": "industry",
                    "sector_id": sid,
                    "trade_date": target_date,
                    "model_version": VP_RESONANCE_ROLE_MODEL_VERSION,
                    "role": "main_attack" if amt > 0 else "retreat",
                    "role_label": "主攻" if amt > 0 else "撤退",
                    "data_status": "ok",
                    "computed_at": avail_dt,
                    "available_at": avail_dt,
                }
            )
        repo.upsert_sector_capital_daily(cap_rows)
        repo.upsert_sector_capital_role_daily(role_rows)
    finally:
        repo.close()

    return db_path, _make_runner_probe(calendar, target_date, now)


def _make_runner_probe(calendar: list[date], end_date: date, now: datetime) -> Any:
    def fake_probe(
        out_dir: Path,
        types: tuple[str, ...] = ("HY", "GN"),
        *,
        bars: int = 65,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        raw = out_dir / "raw"
        raw.mkdir(parents=True, exist_ok=True)
        hist_days = [d for d in calendar if d <= end_date][-min(bars, 20):]
        catalog_by_type = {
            "HY": [{"code": "HY001", "name": "半导体"}, {"code": "HY002", "name": "煤炭"}],
            "GN": [{"code": "GN001", "name": "人工智能"}, {"code": "GN002", "name": "算力"}],
        }
        types_summary: dict[str, Any] = {}
        for tname in types:
            cats = catalog_by_type[tname]
            (raw / f"catalog_{tname}.json").write_text(json.dumps(cats, ensure_ascii=False), encoding="utf-8")
            for idx_s, c in enumerate(cats):
                bars_json = [
                    {
                        "datetime": d.isoformat(),
                        "open": round(1000.0 + i * (5.0 + idx_s) - 2.0, 2),
                        "high": round(1000.0 + i * (5.0 + idx_s) + 3.0, 2),
                        "low": round(1000.0 + i * (5.0 + idx_s) - 3.0, 2),
                        "close": round(1000.0 + i * (5.0 + idx_s), 2),
                        "volume": 100000.0,
                        "amount": 100000000.0,
                    }
                    for i, d in enumerate(hist_days)
                ]
                (raw / f"bars_{tname}_{c['code']}.json").write_text(
                    json.dumps(bars_json, ensure_ascii=False), encoding="utf-8"
                )
            types_summary[tname] = {
                "catalog_count": len(cats),
                "duplicate_codes": [],
                "requested": len(cats),
                "successful": len(cats),
                "failed": 0,
                "coverage": 1.0,
                "bars_with_duplicate_dates": 0,
                "bars_with_invalid_ohlc": 0,
                "bars_with_missing_prices": 0,
            }
        return {
            "started_at": now.isoformat(),
            "finished_at": now.isoformat(),
            "types": types_summary,
        }

    return fake_probe


def _make_bar(
    code: str,
    d: date,
    o: float,
    h: float,
    lo: float,
    c: float,
    pre_c: float,
    *,
    is_suspended: bool = False,
    is_limit_up: bool = False,
    is_limit_down: bool = False,
    adj_factor: float = 1.0,
    qfq_scale: float | None = None,
) -> StockDailyBar:
    scale = adj_factor if qfq_scale is None else qfq_scale
    return StockDailyBar(
        stock_code=code,
        trade_date=d,
        stock_name=f"股{code}",
        market=1,
        open=o,
        high=h,
        low=lo,
        close=c,
        pre_close=pre_c,
        pct_change=(c - pre_c) / pre_c if pre_c else 0.0,
        volume=0.0 if is_suspended else 100000.0,
        amount=0.0 if is_suspended else 1000000.0,
        is_st=False,
        is_suspended=is_suspended,
        is_limit_up=is_limit_up,
        is_limit_down=is_limit_down,
        list_date=date(2020, 1, 2),
        qfq_open=o * scale,
        qfq_high=h * scale,
        qfq_low=lo * scale,
        qfq_close=c * scale,
        adj_factor=adj_factor,
    )


# ---------------------------------------------------------------------------
# Spec 1: P0 Pure Filter Logic, Regression & Edge Cases
# ---------------------------------------------------------------------------


def test_p0_regression_original_watch_and_tracking_unchanged(tmp_path: Path) -> None:
    """Spec 1: Enabling vp_resonance must leave baseline_v1 watchlist, candidates, and legacy tracking deep-equal."""
    days = _trading_days(date(2026, 2, 1), 65)
    target = days[-1]
    now = datetime(target.year, target.month, target.day, 17, 30, tzinfo=SHANGHAI)

    db_off, fake_probe = _build_runner_db_and_probe(tmp_path / "db_off", target_date=target, calendar=days, now=now)
    db_on = tmp_path / "db_on" / "test_sector_rotation.duckdb"
    db_on.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(db_off, db_on)

    out_off = tmp_path / "rep_off" / "report.html"
    meta_off = tmp_path / "rep_off" / "meta.json"
    out_on = tmp_path / "rep_on" / "report.html"
    meta_on = tmp_path / "rep_on" / "meta.json"

    cfg_off = Config(vp_resonance_enabled=False)
    cfg_on = Config(vp_resonance_enabled=True)

    res_off = rotation_runner.run(
        out_off,
        meta_off,
        tmp_path / "data_off",
        now=now,
        calendar=days,
        probe_fn=fake_probe,
        use_duckdb_sectors=False,
        db_path=db_off,
        auto_sync_close=False,
        config=cfg_off,
        enforce_catalog_floor=False,
    )
    res_on = rotation_runner.run(
        out_on,
        meta_on,
        tmp_path / "data_on",
        now=now,
        calendar=days,
        probe_fn=fake_probe,
        use_duckdb_sectors=False,
        db_path=db_on,
        auto_sync_close=False,
        config=cfg_on,
        enforce_catalog_floor=False,
    )
    assert res_off["action"] == "generated"
    assert res_on["action"] == "generated"

    m_off = json.loads(meta_off.read_text(encoding="utf-8"))
    m_on = json.loads(meta_on.read_text(encoding="utf-8"))
    sel_off = json.loads(Path(m_off["selection_path"]).read_text(encoding="utf-8"))
    sel_on = json.loads(Path(m_on["selection_path"]).read_text(encoding="utf-8"))

    # Original watchlist items, scores, ranks, order, experiment MUST be 100% deep-equal
    assert sel_off["volume_price_watch"] == sel_on["volume_price_watch"]
    assert len(sel_on["volume_price_watch"]["items"]) >= 2
    assert sel_off["candidate_stocks"] == sel_on["candidate_stocks"]
    assert m_off.get("selection_tracking") == m_on.get("selection_tracking")

    # Resonance only present when enabled
    assert "volume_price_resonance" not in sel_off
    assert "volume_price_resonance" in sel_on
    vpr = sel_on["volume_price_resonance"]
    assert vpr["status"] == "ready"
    assert vpr["formal_eligible"] is True
    expected_hy1 = [
        it["stock_code"]
        for it in sel_on["volume_price_watch"]["items"]
        if it["stock_code"] in {"600001", "600002"}
    ]
    assert set(expected_hy1) == {"600001", "600002"}
    assert [it["stock_code"] for it in vpr["selected_items"]] == expected_hy1


def test_p0_single_variable_filter_edge_cases() -> None:
    """Spec 1: Positive/zero/negative/missing/NaN/Inf, 79.99% vs 80%, multi-industry, concept dup, cross-source/day, unknown role."""
    items = [
        _make_watch_item(1, "000001", score=95.0),  # HY_POS: +100000 yuan, cov 0.80 -> selected (new_rank 1)
        _make_watch_item(2, "000002", score=94.0),  # HY_ZERO: 0.0 -> rejected
        _make_watch_item(3, "000003", score=93.0),  # HY_NEG: -50000 -> rejected
        _make_watch_item(4, "000004", score=92.0),  # HY_COV7999: +200000, cov 0.7999 -> low_coverage (undeterminable)
        _make_watch_item(5, "000005", score=91.0),  # HY_NAN: NaN -> undeterminable
        _make_watch_item(6, "000006", score=90.0),  # HY_INF: +Inf -> undeterminable
        _make_watch_item(7, "000007", score=89.0),  # HY_MISS_CAP: no industry capital -> undeterminable
        _make_watch_item(8, "000008", score=88.0),  # MULTI: in HY_POS & HY_NEG -> multiple_industry_mappings
        _make_watch_item(9, "000009", score=87.0),  # UNMAPPED: not in members -> missing_industry_mapping
        _make_watch_item(10, "000010", score=86.0), # HY_NO_ROLE: +300000 yuan, cov 0.90, missing role -> selected (new_rank 2, role='未知')
    ]
    members = {
        "HY_POS": ["000001", "000008"],
        "HY_ZERO": ["000002"],
        "HY_NEG": ["000003", "000008"],
        "HY_COV7999": ["000004"],
        "HY_NAN": ["000005"],
        "HY_INF": ["000006"],
        "HY_MISS_CAP": ["000007"],
        "HY_NO_ROLE": ["000010"],
    }
    snap = _make_members_snapshot(members)
    capital_rows = [
        _make_capital_row("HY_POS", 100_000.0, member_count=2, capital_coverage=0.80),
        _make_capital_row("HY_ZERO", 0.0, member_count=1, capital_coverage=0.95),
        _make_capital_row("HY_NEG", -50_000.0, member_count=2, capital_coverage=0.95),
        _make_capital_row("HY_COV7999", 200_000.0, member_count=1, capital_coverage=0.7999),
        _make_capital_row("HY_NAN", float("nan"), member_count=1, capital_coverage=0.95),
        _make_capital_row("HY_INF", float("inf"), member_count=1, capital_coverage=0.95),
        _make_capital_row("HY_NO_ROLE", 300_000.0, member_count=1, capital_coverage=0.90),
        # Must be ignored: concept row with same ID, cross-source row, cross-day row, non-final row, future available_at
        _make_capital_row("HY_MISS_CAP", 999_999.0, sector_type="concept", member_count=1),
        _make_capital_row("HY_MISS_CAP", 999_999.0, source="other_src", member_count=1),
        _make_capital_row("HY_MISS_CAP", 999_999.0, trade_date=DAY_T - timedelta(days=1), member_count=1),
        _make_capital_row("HY_MISS_CAP", 999_999.0, status="intraday", member_count=1),
        _make_capital_row("HY_MISS_CAP", 999_999.0, available_at=KNOWN_AT + timedelta(minutes=1), member_count=1),
    ]
    role_rows = [
        _make_role_row("HY_POS", role="main_attack", role_label="主攻"),
        # Deliberately omit HY_NO_ROLE -> must show 未知 and NOT fail selection!
    ]

    res = build_volume_price_resonance(
        watch_payload=_make_watch_payload(items),
        source="tdx",
        trade_date=DAY_T,
        report_status="close",
        known_at=KNOWN_AT,
        validation_status="pass",
        industry_members_snapshot=snap,
        capital_rows=capital_rows,
        role_rows=role_rows,
    )

    by_code = {r["stock_code"]: r for r in res["items"]}
    assert [r["stock_code"] for r in res["selected_items"]] == ["000001", "000010"]
    assert [r["new_rank"] for r in res["selected_items"]] == [1, 2]
    assert [r["orig_rank"] for r in res["selected_items"]] == [1, 10]
    assert by_code["000001"]["main_net_amount_yuan"] == 100_000.0
    assert by_code["000001"]["main_net_amount_wan"] == 10.0
    assert by_code["000001"]["role_label"] == "主攻"
    assert by_code["000010"]["role"] is None
    assert by_code["000010"]["role_label"] == "未知"
    assert by_code["000002"]["reason_code"] == "zero_main_net_amount"
    assert by_code["000003"]["reason_code"] == "negative_main_net_amount"
    assert by_code["000004"]["reason_code"] == "low_capital_coverage"
    assert by_code["000005"]["reason_code"] == "invalid_main_net_amount"
    assert by_code["000006"]["reason_code"] == "invalid_main_net_amount"
    assert by_code["000007"]["reason_code"] == "missing_sector_capital"
    assert by_code["000008"]["reason_code"] == "multiple_industry_mappings"
    assert by_code["000009"]["reason_code"] == "missing_industry_mapping"

    c = res["counts"]
    assert c["orig_count"] == 10
    assert c["selected_count"] == 2
    assert c["zero_inflow_count"] == 1
    assert c["negative_inflow_count"] == 1
    assert c["unknown_count"] == 6
    assert c["low_coverage_count"] == 1
    assert c["positive_before_coverage_count"] == 3
    assert c["positive_filtered_by_coverage_count"] == 1
    # Because unknown_count > 0, entire day exits formal stats -> preview_only
    assert res["formal_eligible"] is False
    assert res["status"] == "preview_only"
    assert "partial_unknown_rows" in res["formal_exclusion_reasons"]


def test_p0_cardinality_20_all_pass_partial_no_hit_and_empty_baseline() -> None:
    """Spec 1: 20 all-pass, partial-pass, all-rejected (no_hit), empty baseline."""
    codes20 = [f"60{i:04d}" for i in range(1, 21)]
    items20 = [_make_watch_item(i, code, score=99.0 - i * 0.5) for i, code in enumerate(codes20, 1)]
    members_all = {"HY_A": codes20[:10], "HY_B": codes20[10:]}
    snap = _make_members_snapshot(members_all)

    # 1. All 20 pass
    res_all = build_volume_price_resonance(
        watch_payload=_make_watch_payload(items20),
        source="tdx",
        trade_date=DAY_T,
        report_status="close",
        known_at=KNOWN_AT,
        industry_members_snapshot=snap,
        capital_rows=[
            _make_capital_row("HY_A", 1_000_000.0, member_count=10),
            _make_capital_row("HY_B", 2_000_000.0, member_count=10),
        ],
    )
    assert res_all["status"] == "ready"
    assert res_all["formal_eligible"] is True
    assert res_all["counts"]["selected_count"] == 20
    assert [r["new_rank"] for r in res_all["selected_items"]] == list(range(1, 21))
    assert res_all["counts"]["retention_rate"] == 1.0

    # 2. Partial pass (HY_B positive, HY_A negative -> orig ranks 11..20 become new ranks 1..10)
    res_part = build_volume_price_resonance(
        watch_payload=_make_watch_payload(items20),
        source="tdx",
        trade_date=DAY_T,
        report_status="close",
        known_at=KNOWN_AT,
        industry_members_snapshot=snap,
        capital_rows=[
            _make_capital_row("HY_A", -1_000_000.0, member_count=10),
            _make_capital_row("HY_B", 2_000_000.0, member_count=10),
        ],
    )
    assert res_part["status"] == "ready"
    assert res_part["counts"]["selected_count"] == 10
    assert [r["orig_rank"] for r in res_part["selected_items"]] == list(range(11, 21))
    assert [r["new_rank"] for r in res_part["selected_items"]] == list(range(1, 11))
    assert res_part["counts"]["retention_rate"] == 0.5

    # 3. All rejected -> no_hit (still formal_eligible!)
    res_none = build_volume_price_resonance(
        watch_payload=_make_watch_payload(items20),
        source="tdx",
        trade_date=DAY_T,
        report_status="close",
        known_at=KNOWN_AT,
        industry_members_snapshot=snap,
        capital_rows=[
            _make_capital_row("HY_A", 0.0, member_count=10),
            _make_capital_row("HY_B", -500_000.0, member_count=10),
        ],
    )
    assert res_none["status"] == "no_hit"
    assert res_none["formal_eligible"] is True
    assert res_none["counts"]["selected_count"] == 0
    assert res_none["counts"]["rejected_count"] == 20
    assert res_none["counts"]["retention_rate"] == 0.0

    # 4. Empty baseline -> empty_baseline (still formal_eligible!)
    res_empty = build_volume_price_resonance(
        watch_payload=_make_watch_payload([]),
        source="tdx",
        trade_date=DAY_T,
        report_status="close",
        known_at=KNOWN_AT,
        industry_members_snapshot=snap,
        capital_rows=[
            _make_capital_row("HY_A", 1_000_000.0, member_count=10),
            _make_capital_row("HY_B", 2_000_000.0, member_count=10),
        ],
    )
    assert res_empty["status"] == "empty_baseline"
    assert res_empty["formal_eligible"] is True
    assert res_empty["counts"]["orig_count"] == 0
    assert res_empty["counts"]["is_empty_baseline"] is True


def test_p0_rejects_non_baseline_cross_day_and_intraday_watch() -> None:
    """Spec 1: Rejects non-baseline_v1, cross-day fallback, and intraday estimate watch payloads."""
    snap = _make_members_snapshot({"HY1": ["600001"]})
    caps = [_make_capital_row("HY1", 500_000.0, member_count=1)]
    items = [_make_watch_item(1, "600001")]

    bad_ver = build_volume_price_resonance(
        watch_payload=_make_watch_payload(items, active_version="payoff_exp_v1"),
        source="tdx",
        trade_date=DAY_T,
        report_status="close",
        known_at=KNOWN_AT,
        industry_members_snapshot=snap,
        capital_rows=caps,
    )
    assert bad_ver["status"] == "insufficient_data"
    assert "watch_non_baseline_version" in bad_ver["formal_exclusion_reasons"]

    bad_day = build_volume_price_resonance(
        watch_payload=_make_watch_payload(items, trade_date=DAY_T - timedelta(days=1)),
        source="tdx",
        trade_date=DAY_T,
        report_status="close",
        known_at=KNOWN_AT,
        industry_members_snapshot=snap,
        capital_rows=caps,
    )
    assert bad_day["status"] == "insufficient_data"
    assert "watch_intraday_or_cross_day" in bad_day["formal_exclusion_reasons"]

    bad_intra = build_volume_price_resonance(
        watch_payload=_make_watch_payload(items, mode="intraday", is_intraday_estimate=True),
        source="tdx",
        trade_date=DAY_T,
        report_status="close",
        known_at=KNOWN_AT,
        industry_members_snapshot=snap,
        capital_rows=caps,
    )
    assert bad_intra["status"] == "insufficient_data"
    assert "watch_intraday_or_cross_day" in bad_intra["formal_exclusion_reasons"]

    prior_rev = {"as_of": "2026-04-17", "published_run_count": 3, "horizons": {}, "gates": {}}
    intra = build_volume_price_resonance(
        watch_payload=_make_watch_payload(items, mode="intraday", is_intraday_estimate=True),
        source="tdx",
        trade_date=DAY_T,
        report_status="intraday",
        known_at=datetime(2026, 4, 20, 10, 30, tzinfo=SHANGHAI),
        prior_confirmed_review=prior_rev,
    )
    assert intra["status"] == "waiting_close"
    assert intra["formal_eligible"] is False
    assert intra["review"]["as_of"] == "2026-04-17"


# ---------------------------------------------------------------------------
# Spec 2: P1 Runner Integration, Cache, DB State Machine, Failure Isolation, PIT Immutability
# ---------------------------------------------------------------------------


def test_p1_runner_close_warn_block_intraday_cache_force_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec 2: End-to-end runner test for close, cache hit, old schema=3 refresh, force rerun,
    warn preview, block abort, intraday waiting_close, and vp_resonance_enabled=False rollback.
    """
    days = _trading_days(date(2026, 2, 1), 65)
    target = days[-1]
    close_now = datetime(target.year, target.month, target.day, 17, 30, tzinfo=SHANGHAI)
    db_path, fake_probe = _build_runner_db_and_probe(tmp_path / "db", target_date=target, calendar=days, now=close_now)

    output = tmp_path / "reports" / "latest.html"
    metadata = tmp_path / "reports" / "latest.json"
    data_root = tmp_path / "data"

    # 1. Close run (pass) -> stages, binds, publishes, confirms
    res1 = rotation_runner.run(
        output,
        metadata,
        data_root,
        now=close_now,
        calendar=days,
        probe_fn=fake_probe,
        use_duckdb_sectors=False,
        db_path=db_path,
        auto_sync_close=False,
        config=Config(vp_resonance_enabled=True),
        enforce_catalog_floor=False,
    )
    assert res1["action"] == "generated"
    meta1 = json.loads(metadata.read_text(encoding="utf-8"))
    assert meta1["schema_version"] == 4
    assert meta1["vp_resonance_summary"]["status"] == "ready"
    assert meta1["vp_resonance_summary"]["formal_eligible"] is True

    with duckdb.connect(str(db_path), read_only=True) as db:
        runs = db.execute("SELECT status, orig_count, selected_count FROM vp_resonance_run").fetchall()
        assert len(runs) == 1
        assert runs[0][0] == "published"
        assert runs[0][1] >= 3
        assert runs[0][2] == 2

    # 2. Cache hit (same close day, schema=4)
    res_cached = rotation_runner.run(
        output,
        metadata,
        data_root,
        now=close_now,
        calendar=days,
        probe_fn=fake_probe,
        use_duckdb_sectors=False,
        db_path=db_path,
        auto_sync_close=False,
        config=Config(vp_resonance_enabled=True),
        enforce_catalog_floor=False,
    )
    assert res_cached["action"] == "reuse"

    # 3. Old schema_version=3 cache MUST NOT false-hit; triggers refresh
    old_meta = dict(meta1, schema_version=3)
    metadata.write_text(json.dumps(old_meta, ensure_ascii=False, indent=2), encoding="utf-8")
    res_refresh = rotation_runner.run(
        output,
        metadata,
        data_root,
        now=close_now,
        calendar=days,
        probe_fn=fake_probe,
        use_duckdb_sectors=False,
        db_path=db_path,
        auto_sync_close=False,
        config=Config(vp_resonance_enabled=True),
        enforce_catalog_floor=False,
    )
    assert res_refresh["action"] == "generated"
    meta_refreshed = json.loads(metadata.read_text(encoding="utf-8"))
    assert meta_refreshed["schema_version"] == 4
    # Same business content on already-published day -> idempotent reuse (still 1 run!)
    assert meta_refreshed["vp_resonance_tracking"]["status"] == "reused_published"
    with duckdb.connect(str(db_path), read_only=True) as db:
        assert db.execute("SELECT COUNT(*) FROM vp_resonance_run").fetchone()[0] == 1

    # 4. Force rerun on same day -> still idempotent reuse
    res_force = rotation_runner.run(
        output,
        metadata,
        data_root,
        now=close_now,
        calendar=days,
        probe_fn=fake_probe,
        use_duckdb_sectors=False,
        db_path=db_path,
        auto_sync_close=False,
        force=True,
        config=Config(vp_resonance_enabled=True),
        enforce_catalog_floor=False,
    )
    assert res_force["action"] == "generated"
    with duckdb.connect(str(db_path), read_only=True) as db:
        assert db.execute("SELECT COUNT(*) FROM vp_resonance_run").fetchone()[0] == 1

    # 5. Rollback toggle vp_resonance_enabled=False -> omits section, preserves historical DB rows
    res_off = rotation_runner.run(
        output,
        metadata,
        data_root,
        now=close_now,
        calendar=days,
        probe_fn=fake_probe,
        use_duckdb_sectors=False,
        db_path=db_path,
        auto_sync_close=False,
        force=True,
        config=Config(vp_resonance_enabled=False),
        enforce_catalog_floor=False,
    )
    assert res_off["action"] == "generated"
    sel_off = json.loads(Path(json.loads(metadata.read_text(encoding="utf-8"))["selection_path"]).read_text(encoding="utf-8"))
    assert "volume_price_resonance" not in sel_off
    assert 'id="volume-price-resonance"' not in output.read_text(encoding="utf-8")
    with duckdb.connect(str(db_path), read_only=True) as db:
        assert db.execute("SELECT COUNT(*) FROM vp_resonance_run WHERE status='published'").fetchone()[0] == 1

    # 6. Warn day (on a fresh DB): preview_warn, 0 formal rows, logged in exclusion_log
    db_warn, probe_warn = _build_runner_db_and_probe(tmp_path / "db_warn", target_date=target, calendar=days, now=close_now)
    orig_build_val = rotation_runner.build_run_validation_report

    def fake_warn_val(checks: Any, **kwargs: Any) -> dict[str, Any]:
        rep = orig_build_val(checks, **kwargs)
        rep["status"] = "warn"
        rep["warnings"] = ["injected_warn"]
        return rep

    monkeypatch.setattr(rotation_runner, "build_run_validation_report", fake_warn_val)
    out_w = tmp_path / "rep_warn" / "latest.html"
    meta_w = tmp_path / "rep_warn" / "latest.json"
    res_w = rotation_runner.run(
        out_w,
        meta_w,
        tmp_path / "data_warn",
        now=close_now,
        calendar=days,
        probe_fn=probe_warn,
        use_duckdb_sectors=False,
        db_path=db_warn,
        auto_sync_close=False,
        config=Config(vp_resonance_enabled=True),
        enforce_catalog_floor=False,
    )
    assert res_w["action"] == "generated"
    mw = json.loads(meta_w.read_text(encoding="utf-8"))
    assert mw["vp_resonance_summary"]["status"] == "preview_warn"
    assert mw["vp_resonance_summary"]["formal_eligible"] is False
    with duckdb.connect(str(db_warn), read_only=True) as db:
        assert db.execute("SELECT COUNT(*) FROM vp_resonance_run").fetchone()[0] == 0
        excl = db.execute("SELECT exclusion_category FROM vp_resonance_exclusion_log").fetchall()
        assert excl == [("validation_warn",)]

    # 7. Block day (on a fresh DB): raises ValueError, 0 formal rows, logged in exclusion_log
    db_blk, probe_blk = _build_runner_db_and_probe(tmp_path / "db_blk", target_date=target, calendar=days, now=close_now)

    def fake_block_val(checks: Any, **kwargs: Any) -> dict[str, Any]:
        rep = orig_build_val(checks, **kwargs)
        rep["status"] = "block"
        rep["errors"] = ["injected_block"]
        return rep

    monkeypatch.setattr(rotation_runner, "build_run_validation_report", fake_block_val)
    res_blk = rotation_runner.run(
        tmp_path / "rep_blk" / "latest.html",
        tmp_path / "rep_blk" / "latest.json",
        tmp_path / "data_blk",
        now=close_now,
        calendar=days,
        probe_fn=probe_blk,
        use_duckdb_sectors=False,
        db_path=db_blk,
        auto_sync_close=False,
        config=Config(vp_resonance_enabled=True),
        enforce_catalog_floor=False,
    )
    assert res_blk["action"] == "failed"
    assert "数据体检阻断发布" in str(res_blk.get("message") or "")
    assert not (tmp_path / "rep_blk" / "latest.html").exists()
    with duckdb.connect(str(db_blk), read_only=True) as db:
        assert db.execute("SELECT COUNT(*) FROM vp_resonance_run").fetchone()[0] == 0
        excl_b = db.execute("SELECT exclusion_category FROM vp_resonance_exclusion_log").fetchall()
        assert excl_b == [("validation_block",)]

    # 8. Intraday run: waiting_close, 0 new formal rows, surfaces confirmed review from earlier published day
    monkeypatch.setattr(rotation_runner, "build_run_validation_report", orig_build_val)
    next_day = _trading_days(target + timedelta(days=1), 1)[0]
    days_next = days + [next_day]
    intra_now = datetime(next_day.year, next_day.month, next_day.day, 10, 30, tzinfo=SHANGHAI)
    res_intra = rotation_runner.run(
        output,
        metadata,
        data_root,
        now=intra_now,
        calendar=days_next,
        probe_fn=_make_runner_probe(days_next, next_day, intra_now),
        use_duckdb_sectors=False,
        db_path=db_path,
        auto_sync_close=False,
        force=True,
        config=Config(vp_resonance_enabled=True),
        enforce_catalog_floor=False,
    )
    assert res_intra["action"] == "generated", res_intra
    meta_i = json.loads(metadata.read_text(encoding="utf-8"))
    sel_i = json.loads(Path(meta_i["selection_path"]).read_text(encoding="utf-8"))
    assert sel_i["volume_price_resonance"]["status"] == "waiting_close"
    assert sel_i["volume_price_resonance"]["review"]["published_run_count"] == 1
    with duckdb.connect(str(db_path), read_only=True) as db:
        assert db.execute("SELECT COUNT(*) FROM vp_resonance_run").fetchone()[0] == 1


def test_p1_missing_tables_and_injected_exception_do_not_break_original_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec 2: Missing vp_resonance tables or injected resonance exception must not break original report."""
    days = _trading_days(date(2026, 2, 1), 65)
    target = days[-1]
    now = datetime(target.year, target.month, target.day, 17, 30, tzinfo=SHANGHAI)
    db_path, fake_probe = _build_runner_db_and_probe(tmp_path / "db", target_date=target, calendar=days, now=now)

    # Drop all vp_resonance_* tables explicitly
    with duckdb.connect(str(db_path)) as db:
        for tbl in ("vp_resonance_outcome", "vp_resonance_item", "vp_resonance_run", "vp_resonance_exclusion_log"):
            db.execute(f"DROP TABLE IF EXISTS {tbl}")

    # Inject runtime exception into resonance builder
    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("injected resonance failure")

    monkeypatch.setattr(rotation_runner, "_build_volume_price_resonance_and_stage", boom)

    out = tmp_path / "rep" / "latest.html"
    meta = tmp_path / "rep" / "latest.json"
    res = rotation_runner.run(
        out,
        meta,
        tmp_path / "data",
        now=now,
        calendar=days,
        probe_fn=fake_probe,
        use_duckdb_sectors=False,
        db_path=db_path,
        auto_sync_close=False,
        config=Config(vp_resonance_enabled=True),
        enforce_catalog_floor=False,
    )
    assert res["action"] == "generated"
    m = json.loads(meta.read_text(encoding="utf-8"))
    sel = json.loads(Path(m["selection_path"]).read_text(encoding="utf-8"))
    assert sel["volume_price_watch"]["status"] == "ready"
    assert len(sel["volume_price_watch"]["items"]) >= 2
    assert sel["volume_price_resonance"]["status"] == "insufficient_data"
    assert "injected resonance failure" in sel["volume_price_resonance"]["status_reason"]


def test_p1_pit_immutability_after_future_members_and_capital_mutation(tmp_path: Path) -> None:
    """Spec 2: Mutating future/live sector_members & sector_capital_daily must NOT alter frozen historical signals."""
    days = _trading_days(date(2026, 2, 1), 65)
    target = days[-1]
    now = datetime(target.year, target.month, target.day, 17, 30, tzinfo=SHANGHAI)
    db_path, fake_probe = _build_runner_db_and_probe(tmp_path / "db", target_date=target, calendar=days, now=now)

    out = tmp_path / "rep" / "latest.html"
    meta = tmp_path / "rep" / "latest.json"
    rotation_runner.run(
        out,
        meta,
        tmp_path / "data",
        now=now,
        calendar=days,
        probe_fn=fake_probe,
        use_duckdb_sectors=False,
        db_path=db_path,
        auto_sync_close=False,
        config=Config(vp_resonance_enabled=True),
        enforce_catalog_floor=False,
    )

    with duckdb.connect(str(db_path), read_only=True) as db:
        before_run = db.execute("SELECT * FROM vp_resonance_run").fetchall()
        before_items = db.execute("SELECT stock_code, selected, main_net_amount_yuan FROM vp_resonance_item ORDER BY orig_rank").fetchall()

    # Mutate sector_members & sector_capital_daily directly (simulating future reclassification / backfill)
    with duckdb.connect(str(db_path)) as db:
        db.execute("UPDATE sector_capital_daily SET main_net_amount = -999999999.0")
        db.execute("UPDATE sector_members SET sector_id = 'HY002' WHERE stock_code = '600001'")

    with duckdb.connect(str(db_path), read_only=True) as db:
        after_run = db.execute("SELECT * FROM vp_resonance_run").fetchall()
        after_items = db.execute("SELECT stock_code, selected, main_net_amount_yuan FROM vp_resonance_item ORDER BY orig_rank").fetchall()

    assert after_run == before_run
    assert after_items == before_items


# ---------------------------------------------------------------------------
# Spec 3: P2 Forward Payoff, Worked Example, Identical Groups, Gates & Determinism
# ---------------------------------------------------------------------------


def test_p2_hand_calculable_bar_scenarios_and_frozen_outcomes(tmp_path: Path) -> None:
    """Spec 3: T+1 limit-up, suspension, T+5 limit-down delayed exit, continuity break, immature,
    0/20/40bp costs, same stock on multiple days, and frozen outcome immutability.
    """
    days = _trading_days(date(2026, 3, 2), 15)
    t0 = days[0]  # Signal day 1
    t1 = days[1]  # Signal day 2 (same stock 000001 appears again!)

    db_path = tmp_path / "p2_bars.duckdb"
    repo = SectorRepository(db_path, read_only=False)
    try:
        bars: list[StockDailyBar] = []
        # 000001: normal trade (+10% gross on t0->t0+5: entry open 10.0 on days[1], exit close 11.0 on days[5])
        # Also signaled on t1: entry open 10.2 on days[2], exit close 10.71 (+5%) on days[6]
        prices_1 = [10.0, 10.0, 10.2, 10.5, 10.8, 11.0, 10.71, 10.71, 10.71]
        for i, px in enumerate(prices_1):
            pre = prices_1[i - 1] if i > 0 else 10.0
            bars.append(_make_bar("000001", days[i], px, px * 1.02, px * 0.98, px, pre))

        # 000002: T+1 open limit-up -> unenterable
        bars.append(_make_bar("000002", days[0], 10.0, 10.0, 10.0, 10.0, 10.0))
        bars.append(_make_bar("000002", days[1], 11.0, 11.0, 11.0, 11.0, 10.0, is_limit_up=True))
        for i in range(2, 8):
            bars.append(_make_bar("000002", days[i], 11.0, 11.0, 11.0, 11.0, 11.0))

        # 000003: T+1 suspended -> unenterable
        bars.append(_make_bar("000003", days[0], 10.0, 10.0, 10.0, 10.0, 10.0))
        bars.append(_make_bar("000003", days[1], 10.0, 10.0, 10.0, 10.0, 10.0, is_suspended=True))
        for i in range(2, 8):
            bars.append(_make_bar("000003", days[i], 10.0, 10.0, 10.0, 10.0, 10.0))

        # 000004: T+5 limit-down delayed exit -> open on days[5], sells on days[6] open (9.0 -> -10% gross)
        bars.append(_make_bar("000004", days[0], 10.0, 10.0, 10.0, 10.0, 10.0))
        for i in range(1, 5):
            bars.append(_make_bar("000004", days[i], 10.0, 10.1, 9.9, 10.0, 10.0))
        # days[5] (T+5): limit-down at close (9.0 = 0.9 * 10.0)
        bars.append(_make_bar("000004", days[5], 9.0, 9.0, 9.0, 9.0, 10.0, is_limit_down=True))
        # days[6] (T+6): normal open 8.80 -> delayed exit fills at open 8.80 (-12% gross)
        bars.append(_make_bar("000004", days[6], 8.8, 9.0, 8.7, 8.9, 9.0))
        bars.append(_make_bar("000004", days[7], 8.9, 9.0, 8.8, 8.9, 8.9))

        # 000005: adjustment continuity break between days[2] and days[3] -> data_anomaly
        bars.append(_make_bar("000005", days[0], 10.0, 10.0, 10.0, 10.0, 10.0))
        bars.append(_make_bar("000005", days[1], 10.0, 10.1, 9.9, 10.0, 10.0, adj_factor=1.0, qfq_scale=1.0))
        bars.append(_make_bar("000005", days[2], 10.0, 10.1, 9.9, 10.0, 10.0, adj_factor=1.0, qfq_scale=1.0))
        # Break: raw close jumps from 10 to 5 without matching adj_factor (pre_close mismatch > 1.5%)
        bars.append(_make_bar("000005", days[3], 5.0, 5.1, 4.9, 5.0, 10.0, adj_factor=1.0, qfq_scale=1.0))
        for i in range(4, 8):
            bars.append(_make_bar("000005", days[i], 5.0, 5.1, 4.9, 5.0, 5.0, adj_factor=1.0, qfq_scale=1.0))

        bar_rows = []
        for b in bars:
            av = datetime(b.trade_date.year, b.trade_date.month, b.trade_date.day, 16, 0, tzinfo=SHANGHAI)
            bar_rows.append(
                [
                    "tdx",
                    b.stock_code,
                    b.trade_date,
                    b.stock_name,
                    b.market,
                    b.open,
                    b.high,
                    b.low,
                    b.close,
                    b.pre_close,
                    b.pct_change,
                    b.volume,
                    b.amount,
                    b.is_st,
                    b.is_suspended,
                    b.is_limit_up,
                    b.is_limit_down,
                    b.list_date,
                    b.qfq_open,
                    b.qfq_high,
                    b.qfq_low,
                    b.qfq_close,
                    b.adj_factor,
                    av,
                    av,
                    "final",
                ]
            )
        repo.db.executemany(
            """INSERT INTO stock_daily (
                source, stock_code, trade_date, stock_name, market,
                open, high, low, close, pre_close, pct_change, volume, amount,
                is_st, is_suspended, is_limit_up, is_limit_down, list_date,
                qfq_open, qfq_high, qfq_low, qfq_close, adj_factor,
                fetched_at, available_at, status
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            bar_rows,
        )
        ensure_vp_resonance_tables(repo.db)

        # Insert 2 published runs: day t0 (5 stocks) and day t1 (1 stock: 000001 again!)
        now_t0 = datetime(t0.year, t0.month, t0.day, 17, 30, tzinfo=SHANGHAI)
        now_t1 = datetime(t1.year, t1.month, t1.day, 17, 30, tzinfo=SHANGHAI)
        for run_id, td, n_dt, codes_sel in (
            ("run_t0", t0, now_t0, [("000001", True), ("000002", True), ("000003", False), ("000004", True), ("000005", False)]),
            ("run_t1", t1, now_t1, [("000001", True)]),
        ):
            repo.db.execute(
                """INSERT INTO vp_resonance_run (
                    source, trade_date, rule_version, run_id, status,
                    watch_fingerprint, content_digest, known_at,
                    orig_count, selected_count, rejected_count, unknown_count, is_empty_baseline,
                    created_at, published_at, updated_at
                ) VALUES ('tdx', ?, ?, ?, 'published', 'wfp', ?, ?, ?, ?, 0, 0, FALSE, ?, ?, ?)""",
                [
                    td,
                    VP_RESONANCE_RULE_VERSION,
                    run_id,
                    f"cd_{run_id}",
                    n_dt,
                    len(codes_sel),
                    sum(1 for _, s in codes_sel if s),
                    n_dt,
                    n_dt,
                    n_dt,
                ],
            )
            nr = 1
            for rk, (code, sel) in enumerate(codes_sel, 1):
                repo.db.execute(
                    """INSERT INTO vp_resonance_item (
                        source, trade_date, rule_version, run_id, stock_code,
                        orig_rank, new_rank, selected, decision, reason_code
                    ) VALUES ('tdx', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    [
                        td,
                        VP_RESONANCE_RULE_VERSION,
                        run_id,
                        code,
                        rk,
                        nr if sel else None,
                        sel,
                        "selected" if sel else "rejected",
                        "selected_positive_inflow" if sel else "negative_main_net_amount",
                    ],
                )
                if sel:
                    nr += 1
    finally:
        repo.close()

    # Step A: Evaluate as_of = days[3] -> T+5 is immature!
    update_resonance_outcomes(
        db_path,
        as_of=days[3],
        known_at=datetime(days[3].year, days[3].month, days[3].day, 18, 0, tzinfo=SHANGHAI),
        calendar=days,
    )
    with duckdb.connect(str(db_path), read_only=True) as db:
        st_d3 = db.execute(
            "SELECT stock_code, outcome_state, is_final FROM vp_resonance_outcome WHERE trade_date=? AND hold_days=5 ORDER BY stock_code",
            [t0],
        ).fetchall()
    assert dict((r[0], (r[1], r[2])) for r in st_d3)["000001"] == ("immature", False)

    # Step B: Evaluate as_of = days[5] -> 000001 closed (+10%), 000002/000003 unenterable, 000004 delayed_open, 000005 data_anomaly
    update_resonance_outcomes(
        db_path,
        as_of=days[5],
        known_at=datetime(days[5].year, days[5].month, days[5].day, 18, 0, tzinfo=SHANGHAI),
        calendar=days,
    )
    with duckdb.connect(str(db_path), read_only=True) as db:
        rows_d5 = db.execute(
            """SELECT stock_code, outcome_state, is_final, gross_return, net_return_0bps, net_return_20bps, net_return_40bps
               FROM vp_resonance_outcome WHERE trade_date=? AND hold_days=5 ORDER BY stock_code""",
            [t0],
        ).fetchall()
    m_d5 = {r[0]: r[1:] for r in rows_d5}
    assert m_d5["000001"][0:2] == ("closed", True)
    assert m_d5["000001"][2] == pytest.approx(0.10, abs=1e-6)
    assert m_d5["000001"][3] == pytest.approx(0.10, abs=1e-6)
    assert m_d5["000001"][4] == pytest.approx(0.098, abs=1e-6)
    assert m_d5["000001"][5] == pytest.approx(0.096, abs=1e-6)
    assert m_d5["000002"][0:2] == ("unenterable", True)
    assert m_d5["000003"][0:2] == ("unenterable", True)
    assert m_d5["000004"][0:2] == ("delayed_open", False)
    assert m_d5["000005"][0:2] == ("data_anomaly", True)

    # Because 000004 is delayed_open on days[5], day t0 MUST be deferred for BOTH groups in T+5 review!
    rev_d5 = build_confirmed_resonance_review(db_path, as_of=days[5], calendar=days)
    assert rev_d5["horizons"]["T+5"]["mature_signal_days"] == 0
    assert rev_d5["horizons"]["T+5"]["deferred_delayed_days"] == 1

    # Step C: Update as_of=days[6] -> delayed exit 000004 closes & t1's 000001 closes cleanly at +5%
    res_u6 = update_resonance_outcomes(
        db_path,
        as_of=days[6],
        known_at=datetime(days[6].year, days[6].month, days[6].day, 18, 0, tzinfo=SHANGHAI),
        calendar=days,
    )
    assert res_u6["skipped_already_final"] >= 4

    with duckdb.connect(str(db_path), read_only=True) as db:
        r01_t0 = db.execute(
            "SELECT gross_return, is_final FROM vp_resonance_outcome WHERE trade_date=? AND stock_code='000001' AND hold_days=5",
            [t0],
        ).fetchone()
        r04_t0 = db.execute(
            "SELECT outcome_state, is_final, gross_return, delayed_exit_days, hold_days_actual FROM vp_resonance_outcome WHERE trade_date=? AND stock_code='000004' AND hold_days=5",
            [t0],
        ).fetchone()
        r01_t1 = db.execute(
            "SELECT outcome_state, is_final, gross_return FROM vp_resonance_outcome WHERE trade_date=? AND stock_code='000001' AND hold_days=5",
            [t1],
        ).fetchone()
    assert r01_t0 == (pytest.approx(0.10, abs=1e-6), True)
    # Delayed exit 000004 now closed at 8.8 / 10.0 - 1 = -12%, delayed_exit_days=1, hold_days_actual=6
    assert r04_t0[0] == "closed"
    assert r04_t0[1] is True
    assert r04_t0[2] == pytest.approx(-0.12, abs=1e-6)
    assert r04_t0[3] == 1
    assert r04_t0[4] == 6
    # Same stock 000001 on signal day t1 has independent row (+5% gross)
    assert r01_t1[0] == "closed"
    assert r01_t1[1] is True
    assert r01_t1[2] == pytest.approx(0.05, abs=1e-6)

    # Step D: Mutate days[5] & days[6] bars after outcomes are frozen -> frozen outcomes MUST NOT change!
    with duckdb.connect(str(db_path)) as db:
        db.execute(
            "UPDATE stock_daily SET close=99.0, qfq_close=99.0 WHERE stock_code='000001' AND trade_date IN (?, ?)",
            [days[5], days[6]],
        )
    res_u7 = update_resonance_outcomes(
        db_path,
        as_of=days[7],
        known_at=datetime(days[7].year, days[7].month, days[7].day, 18, 0, tzinfo=SHANGHAI),
        calendar=days,
    )
    assert res_u7["updated"] == 0
    with duckdb.connect(str(db_path), read_only=True) as db:
        r01_t0_after = db.execute(
            "SELECT gross_return, is_final FROM vp_resonance_outcome WHERE trade_date=? AND stock_code='000001' AND hold_days=5",
            [t0],
        ).fetchone()
        r01_t1_after = db.execute(
            "SELECT gross_return, is_final FROM vp_resonance_outcome WHERE trade_date=? AND stock_code='000001' AND hold_days=5",
            [t1],
        ).fetchone()
    assert r01_t0_after == (pytest.approx(0.10, abs=1e-6), True)
    assert r01_t1_after == (pytest.approx(0.05, abs=1e-6), True)


def test_p2_worked_example_equal_budget_and_all_win_payoff_ratio() -> None:
    """Spec 3 exact worked example: orig (+4%, -2%), resonance keeps first (+4%) ->
    orig PR=2.0, resonance PR=None (unestimable), equal-budget +1% vs +2%.
    Also checks all-loss PR=None and empty-board/all-cash days.
    """
    d1 = date(2026, 3, 2)
    runs = [{"trade_date": d1.isoformat(), "orig_count": 2, "selected_count": 1, "is_empty_baseline": False}]
    outs = {
        5: [
            {
                "trade_date": d1.isoformat(),
                "stock_code": "600001",
                "selected": True,
                "outcome_state": "closed",
                "entry_status": "filled",
                "hold_days_actual": 5,
                "gross_return": 0.042,
                "net_return_0bps": 0.042,
                "net_return_20bps": 0.04,
                "net_return_40bps": 0.038,
            },
            {
                "trade_date": d1.isoformat(),
                "stock_code": "600002",
                "selected": False,
                "outcome_state": "closed",
                "entry_status": "filled",
                "hold_days_actual": 5,
                "gross_return": -0.018,
                "net_return_0bps": -0.018,
                "net_return_20bps": -0.02,
                "net_return_40bps": -0.022,
            },
        ],
        3: [],
    }
    rev = evaluate_resonance_review_from_records(
        source="tdx",
        rule_version=VP_RESONANCE_RULE_VERSION,
        as_of=date(2026, 3, 15),
        published_runs=runs,
        outcomes_by_horizon=outs,
    )
    c20 = rev["horizons"]["T+5"]["by_cost"]["20bps"]
    assert c20["baseline"]["payoff_ratio"] == pytest.approx(2.0, abs=1e-4)
    assert c20["resonance"]["payoff_ratio"] is None  # All-win -> unestimable!
    assert c20["equal_budget"]["baseline_mean_daily_return"] == pytest.approx(0.01, abs=1e-6)
    assert c20["equal_budget"]["resonance_mean_daily_return"] == pytest.approx(0.02, abs=1e-6)
    assert c20["equal_budget"]["mean_daily_diff"] == pytest.approx(0.01, abs=1e-6)

    # All-loss day -> both payoff ratios None
    outs_loss = copy.deepcopy(outs)
    outs_loss[5][0]["net_return_20bps"] = -0.03
    outs_loss[5][0]["gross_return"] = -0.028
    rev_loss = evaluate_resonance_review_from_records(
        source="tdx",
        rule_version=VP_RESONANCE_RULE_VERSION,
        as_of=date(2026, 3, 15),
        published_runs=runs,
        outcomes_by_horizon=outs_loss,
    )
    c20_loss = rev_loss["horizons"]["T+5"]["by_cost"]["20bps"]
    assert c20_loss["baseline"]["payoff_ratio"] is None
    assert c20_loss["resonance"]["payoff_ratio"] is None


def test_p2_identical_groups_zero_paired_diff_and_determinism() -> None:
    """Spec 3: When baseline == resonance, paired diffs & 95% CIs are identically 0; seed 42 is deterministic."""
    days = _trading_days(date(2026, 1, 5), 25)
    runs = []
    outs_5 = []
    for i, d in enumerate(days[:15]):
        runs.append({"trade_date": d.isoformat(), "orig_count": 2, "selected_count": 2, "is_empty_baseline": False})
        r_win = 0.03 + 0.002 * (i % 5)
        r_loss = -(0.015 + 0.001 * (i % 4))
        for code, net in (("600001", r_win), ("600002", r_loss)):
            outs_5.append(
                {
                    "trade_date": d.isoformat(),
                    "stock_code": code,
                    "selected": True,
                    "outcome_state": "closed",
                    "entry_status": "filled",
                    "hold_days_actual": 5,
                    "gross_return": net + 0.002,
                    "net_return_0bps": net + 0.002,
                    "net_return_20bps": net,
                    "net_return_40bps": net - 0.002,
                }
            )

    rev_a = evaluate_resonance_review_from_records(
        source="tdx",
        rule_version=VP_RESONANCE_RULE_VERSION,
        as_of=days[-1],
        published_runs=runs,
        outcomes_by_horizon={5: outs_5, 3: outs_5},
    )
    rev_b = evaluate_resonance_review_from_records(
        source="tdx",
        rule_version=VP_RESONANCE_RULE_VERSION,
        as_of=days[-1],
        published_runs=runs,
        outcomes_by_horizon={5: outs_5, 3: outs_5},
    )
    assert rev_a == rev_b
    boot = rev_a["horizons"]["T+5"]["by_cost"]["20bps"]["bootstrap"]
    assert boot["ci_estimable"] is True
    assert boot["delta_payoff_ratio"] == 0.0
    assert boot["delta_payoff_ratio_ci95"] == [0.0, 0.0]
    assert boot["delta_equal_budget_return"] == 0.0
    assert boot["delta_equal_budget_return_ci95"] == [0.0, 0.0]


def test_p2_sample_gates_boundaries_and_insufficient_complete_blocks() -> None:
    """Spec 3: Sample gate lower/upper bounds (59/60 days, 199/200 trades, 29/30 wins/losses),
    manual_review verdict with auto_replace_allowed=False, and <2 complete blocks unestimable.
    """
    def _mock_primary(days_cnt: int, trades: int, wins: int, losses: int, *, ci_ok: bool = True, lo_pos: bool = True) -> dict[str, Any]:
        return {
            "by_cost": {
                "20bps": {
                    "resonance": {
                        "sample_count": trades,
                        "win_count": wins,
                        "loss_count": losses,
                        "net_expectancy": 0.015,
                    },
                    "equal_budget": {"resonance_traded_days": days_cnt},
                    "bootstrap": {
                        "ci_estimable": ci_ok,
                        "delta_payoff_ratio_ci95": [0.12, 0.45] if lo_pos else [-0.05, 0.30],
                        "delta_equal_budget_return_ci95": [0.002, 0.008] if lo_pos else [-0.001, 0.005],
                    },
                }
            }
        }

    # Exact passing boundary: 60 days, 200 trades, 30 wins, 30 losses
    g_pass = evaluate_resonance_gates(primary_horizon_summary=_mock_primary(60, 200, 30, 30))
    assert g_pass["sample_sufficient"] is True
    assert g_pass["ready_for_manual_review"] is True
    assert g_pass["verdict"] == "manual_review"
    assert g_pass["auto_replace_allowed"] is False

    # Each individual boundary -1 MUST fail sample_sufficient
    for args in ((59, 200, 30, 30), (60, 199, 30, 30), (60, 200, 29, 30), (60, 200, 30, 29)):
        g_fail = evaluate_resonance_gates(primary_horizon_summary=_mock_primary(*args))
        assert g_fail["sample_sufficient"] is False
        assert g_fail["ready_for_manual_review"] is False
        assert g_fail["verdict"] == "observing_insufficient_sample"

    # Unestimable CI even with sufficient samples -> verdict='unestimable'
    g_unest = evaluate_resonance_gates(primary_horizon_summary=_mock_primary(65, 220, 110, 110, ci_ok=False))
    assert g_unest["verdict"] == "unestimable"
    assert g_unest["ready_for_manual_review"] is False

    # Less than 2 complete blocks -> unestimable (e.g. 11 days with delayed max hold_days_actual=6 => 11//6=1 < 2)
    days = _trading_days(date(2026, 1, 5), 11)
    dmap = {}
    for i, d in enumerate(days):
        dmap[d.isoformat()] = {
            "baseline_closed_returns": [0.02, -0.01],
            "resonance_closed_returns": [0.02],
            "baseline_daily_return_raw": 0.005,
            "resonance_daily_return_raw": 0.01,
            "max_hold_days_actual": 6 if i == 3 else 5,
        }
    boot = paired_block_bootstrap_resonance([d.isoformat() for d in days], dmap, hold_days=5)
    assert boot["block_size"] == 6
    assert boot["complete_blocks"] == 1
    assert boot["ci_estimable"] is False
    assert boot["unestimable_reason"] == "insufficient_complete_blocks"


# ---------------------------------------------------------------------------
# Spec 4: HTML Independent Sections, Units, Narrow-screen Collapsible & Dec 25 Sample
# ---------------------------------------------------------------------------


def test_html_independent_sections_units_collapsible_and_intraday_review(tmp_path: Path) -> None:
    """Spec 4: Verify two independent sections, dates, 万元 unit, missing/status prompts, collapsible table, review."""
    days = _trading_days(date(2026, 4, 1), 10)
    raw = tmp_path / "raw"
    raw.mkdir()
    for tname in ("GN", "HY"):
        (raw / f"catalog_{tname}.json").write_text(
            json.dumps([{"code": f"{tname}01", "name": f"测试{tname}"}]), encoding="utf-8"
        )
        (raw / f"bars_{tname}").mkdir()
        lines = ["date,open,high,low,close,volume,amount"]
        for i, d in enumerate(days):
            lines.append(f"{d.isoformat()},100,102,99,{100+i},10000,1000000")
        (raw / f"bars_{tname}" / f"{tname}01.csv").write_text("\n".join(lines), encoding="utf-8")

    watch = _make_watch_payload([_make_watch_item(1, "600001", name="中芯样本")], trade_date=days[-1])
    day_obs = datetime(days[-1].year, days[-1].month, days[-1].day, 15, 30, tzinfo=SHANGHAI)
    day_avail = datetime(days[-1].year, days[-1].month, days[-1].day, 16, 0, tzinfo=SHANGHAI)
    snap = _make_members_snapshot(
        {"HY01": ["600001"]},
        trade_date=days[-1],
        observed_at=day_obs,
        available_at=day_avail,
        sector_names={"HY01": "半导体"},
    )
    res_close = build_volume_price_resonance(
        watch_payload=watch,
        source="tdx",
        trade_date=days[-1],
        report_status="close",
        known_at=datetime(days[-1].year, days[-1].month, days[-1].day, 17, 30, tzinfo=SHANGHAI),
        industry_members_snapshot=snap,
        capital_rows=[
            _make_capital_row("HY01", 447_589_400.0, member_count=1, capital_coverage=1.0, sector_name="半导体", trade_date=days[-1],
                              fetched_at=datetime(days[-1].year, days[-1].month, days[-1].day, 17, 0, tzinfo=SHANGHAI),
                              available_at=datetime(days[-1].year, days[-1].month, days[-1].day, 16, 0, tzinfo=SHANGHAI))
        ],
        role_rows=[
            _make_role_row("HY01", role="main_attack", role_label="主攻", trade_date=days[-1],
                           computed_at=datetime(days[-1].year, days[-1].month, days[-1].day, 17, 5, tzinfo=SHANGHAI),
                           available_at=datetime(days[-1].year, days[-1].month, days[-1].day, 16, 0, tzinfo=SHANGHAI))
        ],
        review={
            "as_of": days[-1].isoformat(),
            "published_run_count": 2,
            "sample_start": days[-2].isoformat(),
            "sample_end": days[-1].isoformat(),
            "exclusion_day_counts": {"validation_warn": 1},
            "horizons": {},
            "gates": {"verdict_label": "样本积累中（继续观察）", "sample_checks": {}},
        },
    )
    sel_close = {
        "report_status": "close",
        "trade_date": days[-1].isoformat(),
        "candidate_stocks": [],
        "volume_price_watch": watch,
        "volume_price_resonance": res_close,
    }
    out_close = tmp_path / "close_report.html"
    generate_report(
        raw,
        out_close,
        days,
        as_of=days[-1],
        include_as_of=True,
        report_status="close",
        selection=sel_close,
    )
    html_close = out_close.read_text(encoding="utf-8")
    pos_watch = html_close.index('id="volume-price-watch"')
    pos_res = html_close.index('id="volume-price-resonance"')
    pos_footer = html_close.index("<footer>")
    assert pos_watch < pos_res < pos_footer
    assert 'id="vp-res-details"' in html_close
    assert 'class="table-wrap"' in html_close
    assert "万元" in html_close
    assert "+44,758.94" in html_close
    assert "研究观察" in html_close
    assert "任何结果均不自动替换原榜" in html_close
    assert 'id="vp-res-review-details"' in html_close
    assert "validation_warn:1天" in html_close

    # Intraday HTML: waiting_close banner + read-only prior confirmed review date
    res_intra = build_volume_price_resonance(
        watch_payload=watch,
        source="tdx",
        trade_date=days[-1],
        report_status="intraday",
        known_at=datetime(days[-1].year, days[-1].month, days[-1].day, 10, 30, tzinfo=SHANGHAI),
        prior_confirmed_review={
            "as_of": days[-2].isoformat(),
            "published_run_count": 5,
            "sample_start": days[0].isoformat(),
            "sample_end": days[-2].isoformat(),
            "exclusion_day_counts": {},
            "horizons": {},
            "gates": {"verdict_label": "样本积累中（继续观察）", "sample_checks": {}},
        },
    )
    out_intra = tmp_path / "intra_report.html"
    generate_report(
        raw,
        out_intra,
        days,
        as_of=days[-1],
        include_as_of=True,
        report_status="intraday",
        selection={
            "report_status": "intraday",
            "trade_date": days[-1].isoformat(),
            "candidate_stocks": [],
            "volume_price_watch": watch,
            "volume_price_resonance": res_intra,
        },
    )
    html_intra = out_intra.read_text(encoding="utf-8")
    assert 'data-vp-res-status="waiting_close"' in html_intra
    assert "盘中保护" in html_intra
    assert f"盘中只读 · 截至 {days[-2].isoformat()}" in html_intra


def test_dec25_sample_readonly_diagnostic() -> None:
    """Spec 4: Read-only diagnostic on Dec 25, 2026 sample (never mutates production DB or reports!)."""
    prod_db = REPO_ROOT / "data" / "sector_rotation.duckdb"
    prod_sel = REPO_ROOT / "reports" / "sector-rotation-latest-selection.json"
    prod_meta = REPO_ROOT / "reports" / "sector-rotation-latest.json"
    if not (prod_db.is_file() and prod_sel.is_file() and prod_meta.is_file()):
        pytest.skip("Dec 25 local production sample not present")

    meta = json.loads(prod_meta.read_text(encoding="utf-8"))
    if meta.get("target_date") != "2026-12-25":
        pytest.skip("Latest report is not 2026-12-25 sample")

    sel = json.loads(prod_sel.read_text(encoding="utf-8"))
    watch = sel.get("volume_price_watch")
    assert isinstance(watch, dict)
    td = date(2026, 12, 25)
    known_at = datetime.fromisoformat(meta["finished_at"]).astimezone(SHANGHAI)
    val_status = str(meta.get("validation_status") or "warn")

    repo = SectorRepository(prod_db, read_only=True)
    try:
        snap = repo.pit_exact_industry_members_snapshot("tdx", td, known_at=known_at)
        cap_rows = repo.sector_capital_on_date("tdx", "industry", td, as_of=known_at)
        role_rows = repo.sector_capital_roles_on_date(
            "tdx", "industry", td, model_version=VP_RESONANCE_ROLE_MODEL_VERSION, as_of=known_at
        )
    finally:
        repo.close()

    res = build_volume_price_resonance(
        watch_payload=watch,
        source="tdx",
        trade_date=td,
        report_status="close",
        known_at=known_at,
        validation_status=val_status,
        industry_members_snapshot=snap,
        capital_rows=cap_rows,
        role_rows=role_rows,
        historical_replay_only=True,
    )
    assert res["counts"]["orig_count"] == 13
    assert res["counts"]["positive_before_coverage_count"] == 5
    assert res["counts"]["positive_filtered_by_coverage_count"] == 0
    assert res["counts"]["selected_count"] == 5
    assert res["status"] == "preview_warn"
    assert res["formal_eligible"] is False


# ---------------------------------------------------------------------------
# Spec 6: Cross-Batch Guard, Future observed_at Filtering, Confirm Failure & Restart Recovery
# ---------------------------------------------------------------------------


def test_spec6_cross_batch_capital_recomputed_without_role_rejected() -> None:
    """Spec 6: Same-day capital recomputed after role -> forbid stale role join & degrade to preview_only."""
    items = [_make_watch_item(1, "600001")]
    snap = _make_members_snapshot({"HY1": ["600001"]})
    # Capital fetched at 17:20, role computed earlier at 17:05 -> cross-batch!
    res = build_volume_price_resonance(
        watch_payload=_make_watch_payload(items),
        source="tdx",
        trade_date=DAY_T,
        report_status="close",
        known_at=KNOWN_AT,
        industry_members_snapshot=snap,
        capital_rows=[
            _make_capital_row("HY1", 500_000.0, member_count=1, fetched_at=datetime(2026, 4, 20, 17, 20, tzinfo=SHANGHAI))
        ],
        role_rows=[
            _make_role_row("HY1", role="main_attack", role_label="主攻", computed_at=datetime(2026, 4, 20, 17, 5, tzinfo=SHANGHAI))
        ],
    )
    assert res["batch"]["role_batch_status"] == "cross_batch_mismatch"
    assert "role_capital_cross_batch" in res["formal_exclusion_reasons"]
    assert res["formal_eligible"] is False
    assert res["status"] == "preview_only"
    # Stale role MUST NOT be joined!
    assert res["items"][0]["role"] is None
    assert res["items"][0]["role_label"] == "未知"
    assert res["items"][0]["raw_role"] is None


def test_spec6_two_observed_at_groups_second_after_known_at_uses_first_only(tmp_path: Path) -> None:
    """Spec 6: When 2 observed_at groups exist and the second is after known_at, only the first group is used."""
    db_path = tmp_path / "groups.duckdb"
    repo = SectorRepository(db_path, read_only=False)
    try:
        obs1 = datetime(2026, 4, 20, 15, 30, tzinfo=SHANGHAI)
        avail1 = datetime(2026, 4, 20, 16, 0, tzinfo=SHANGHAI)
        obs2 = datetime(2026, 4, 20, 18, 30, tzinfo=SHANGHAI)
        avail2 = datetime(2026, 4, 20, 18, 30, tzinfo=SHANGHAI)

        repo.db.executemany(
            """INSERT INTO sector_members (
                source, sector_type, sector_id, stock_code, trade_date,
                observed_at, available_at, pit_status
            ) VALUES (?,?,?,?,?,?,?,?)""",
            [
                ["tdx", "industry", "HY1", "600001", DAY_T, obs1, avail1, "pit_exact"],
                ["tdx", "industry", "HY2", "600001", DAY_T, obs2, avail2, "pit_exact"],
            ],
        )

        # known_at = 17:30 -> only obs1 visible!
        snap_before = repo.pit_exact_industry_members_snapshot("tdx", DAY_T, known_at=KNOWN_AT)
        assert snap_before["status"] == "ok"
        assert snap_before["is_single_group"] is True
        assert list(snap_before["members_by_sector"].keys()) == ["HY1"]

        # Verify pure resonance succeeds cleanly with snap_before
        res_ok = build_volume_price_resonance(
            watch_payload=_make_watch_payload([_make_watch_item(1, "600001")]),
            source="tdx",
            trade_date=DAY_T,
            report_status="close",
            known_at=KNOWN_AT,
            industry_members_snapshot=snap_before,
            capital_rows=[_make_capital_row("HY1", 500_000.0, member_count=1)],
        )
        assert res_ok["status"] == "ready"
        assert res_ok["formal_eligible"] is True
    finally:
        repo.close()


def test_spec6_confirm_failure_isolated_until_complete_evidence_confirms_once(tmp_path: Path) -> None:
    """Spec 6: HTML visible but confirm fails -> 0 formal stats; restart with incomplete evidence keeps isolated;
    restart with complete matching evidence confirms ONCE.
    """
    db_path = tmp_path / "confirm_recovery.duckdb"
    out_html = tmp_path / "latest.html"
    sel_json = tmp_path / "latest-selection.json"
    meta_json = tmp_path / "latest.json"

    snap = _make_members_snapshot({"HY1": ["600001"]})
    payload = build_volume_price_resonance(
        watch_payload=_make_watch_payload([_make_watch_item(1, "600001")]),
        source="tdx",
        trade_date=DAY_T,
        report_status="close",
        known_at=KNOWN_AT,
        industry_members_snapshot=snap,
        capital_rows=[_make_capital_row("HY1", 500_000.0, member_count=1)],
    )
    assert payload["formal_eligible"] is True

    # 1. Stage + bind + publish HTML/selection/metadata, but DO NOT call confirm (simulating crash after _publish_bundle)
    staged = stage_resonance_run(db_path, payload, output=out_html, metadata_path=meta_json, selection_path=sel_json, now=KNOWN_AT)
    assert staged["status"] == "staged"

    html_bytes = b"<html><body>published report</body></html>"
    sel_bytes = json.dumps({"volume_price_resonance": payload}, ensure_ascii=False).encode("utf-8")
    r_sha = hashlib.sha256(html_bytes).hexdigest()
    s_sha = hashlib.sha256(sel_bytes).hexdigest()

    assert bind_resonance_publication(db_path, staged, report_sha256=r_sha, selection_sha256=s_sha, now=KNOWN_AT)

    full_meta = {
        "schema_version": 4,
        "report_status": "close",
        "target_date": DAY_T.isoformat(),
        "report_sha256": r_sha,
        "selection_path": str(sel_json),
        "selection_sha256": s_sha,
        "vp_resonance_tracking": staged,
    }
    out_html.write_bytes(html_bytes)
    sel_json.write_bytes(sel_bytes)
    # Deliberately omit metadata first (incomplete evidence!)

    # Formal stats MUST be 0 while unconfirmed!
    rev0 = build_confirmed_resonance_review(db_path, as_of=DAY_T)
    assert rev0["published_run_count"] == 0

    # 2. Restart with incomplete evidence (metadata missing) -> stays unconfirmed & isolated from stats
    rec_inc = reconcile_resonance_on_startup(
        db_path,
        output=out_html,
        metadata_path=meta_json,
        selection_path=sel_json,
        isolate_unprovable=False,
        now=KNOWN_AT,
    )
    assert rec_inc["confirmed"] == 0
    assert rec_inc["kept_staged_unverified"] == 1
    assert build_confirmed_resonance_review(db_path, as_of=DAY_T)["published_run_count"] == 0

    # 3. Restore complete matching evidence -> restart confirms ONCE
    meta_json.write_text(json.dumps(full_meta, ensure_ascii=False), encoding="utf-8")
    rec_ok = reconcile_resonance_on_startup(
        db_path,
        output=out_html,
        metadata_path=meta_json,
        selection_path=sel_json,
        isolate_unprovable=False,
        now=KNOWN_AT,
    )
    assert rec_ok["confirmed"] == 1
    assert build_confirmed_resonance_review(db_path, as_of=DAY_T)["published_run_count"] == 1

    # 4. Subsequent restart does NOT duplicate confirmation
    rec_again = reconcile_resonance_on_startup(
        db_path,
        output=out_html,
        metadata_path=meta_json,
        selection_path=sel_json,
        isolate_unprovable=False,
        now=KNOWN_AT,
    )
    assert rec_again["confirmed"] == 0
    with duckdb.connect(str(db_path), read_only=True) as db:
        assert db.execute("SELECT COUNT(*) FROM vp_resonance_run WHERE status='published'").fetchone()[0] == 1


# ---------------------------------------------------------------------------
# Spec 7: Publish Retry, Unprovable Isolation, Conflict, Multi-Group/3-Way Digest,
#         Empty/Unenterable Days & Bootstrap 100 vs 101 Invalid Draws
# ---------------------------------------------------------------------------


def test_spec7_publish_failure_retry_isolation_and_confirmed_conflict(tmp_path: Path) -> None:
    """Spec 7: Provable failure allows new input to confirm; ambiguous old staged gets isolated first;
    confirmed day with different input creates conflict only.
    """
    snap = _make_members_snapshot({"HY1": ["600001", "600002"]})
    payload_a = build_volume_price_resonance(
        watch_payload=_make_watch_payload([_make_watch_item(1, "600001")]),
        source="tdx",
        trade_date=DAY_T,
        report_status="close",
        known_at=KNOWN_AT,
        industry_members_snapshot=snap,
        capital_rows=[_make_capital_row("HY1", 500_000.0, member_count=2)],
    )
    payload_b = build_volume_price_resonance(
        watch_payload=_make_watch_payload([_make_watch_item(1, "600002")]),
        source="tdx",
        trade_date=DAY_T,
        report_status="close",
        known_at=KNOWN_AT,
        industry_members_snapshot=snap,
        capital_rows=[_make_capital_row("HY1", 600_000.0, member_count=2)],
    )
    assert payload_a["content_digest"] != payload_b["content_digest"]

    def _publish_and_confirm(db_p: Path, payload: dict[str, Any], out: Path, sel: Path, meta: Path) -> dict[str, Any]:
        st = stage_resonance_run(db_p, payload, output=out, metadata_path=meta, selection_path=sel, now=KNOWN_AT)
        assert st["status"] == "staged"
        hb = f"<html>{payload['content_digest']}</html>".encode("utf-8")
        sb = json.dumps({"volume_price_resonance": payload}, ensure_ascii=False).encode("utf-8")
        rs = hashlib.sha256(hb).hexdigest()
        ss = hashlib.sha256(sb).hexdigest()
        assert bind_resonance_publication(db_p, st, report_sha256=rs, selection_sha256=ss, now=KNOWN_AT)
        out.write_bytes(hb)
        sel.write_bytes(sb)
        m = {
            "schema_version": 4,
            "report_status": "close",
            "target_date": DAY_T.isoformat(),
            "report_sha256": rs,
            "selection_path": str(sel),
            "selection_sha256": ss,
            "vp_resonance_tracking": st,
        }
        meta.write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")
        assert confirm_resonance_publication(db_p, m, output=out, selection_path=sel, now=KNOWN_AT) is True
        return st

    # Case A: First publish provably failed (never written to disk) -> second run with different input confirms!
    db_a = tmp_path / "case_a.duckdb"
    out_a, sel_a, meta_a = tmp_path / "a.html", tmp_path / "a_sel.json", tmp_path / "a_meta.json"
    st_a1 = stage_resonance_run(db_a, payload_a, output=out_a, metadata_path=meta_a, selection_path=sel_a, now=KNOWN_AT)
    assert st_a1["status"] == "staged"
    st_a2 = _publish_and_confirm(db_a, payload_b, out_a, sel_a, meta_a)
    with duckdb.connect(str(db_a), read_only=True) as db:
        rows_a = dict(db.execute("SELECT run_id, status FROM vp_resonance_run").fetchall())
    assert rows_a[st_a1["run_id"]] == "failed"
    assert rows_a[st_a2["run_id"]] == "published"

    # Case B: Ambiguous old staged (bound, HTML on disk but metadata missing/corrupt) -> isolated first, then new input confirms!
    db_b = tmp_path / "case_b.duckdb"
    out_b, sel_b, meta_b = tmp_path / "b.html", tmp_path / "b_sel.json", tmp_path / "b_meta.json"
    st_b1 = stage_resonance_run(db_b, payload_a, output=out_b, metadata_path=meta_b, selection_path=sel_b, now=KNOWN_AT)
    assert bind_resonance_publication(db_b, st_b1, report_sha256="abc", selection_sha256="def", now=KNOWN_AT)
    out_b.write_bytes(b"<html>corrupted/partial publish</html>")  # HTML exists, metadata missing -> unprovable!
    st_b2 = _publish_and_confirm(db_b, payload_b, out_b, sel_b, meta_b)
    with duckdb.connect(str(db_b), read_only=True) as db:
        rows_b = dict(db.execute("SELECT run_id, status FROM vp_resonance_run").fetchall())
    assert rows_b[st_b1["run_id"]] == "isolated"
    assert rows_b[st_b2["run_id"]] == "published"

    # Case C: Already confirmed -> same input reuses published; different input records independent conflict only!
    st_same = stage_resonance_run(db_b, payload_b, output=out_b, metadata_path=meta_b, selection_path=sel_b, now=KNOWN_AT)
    assert st_same["status"] == "reused_published"
    st_conf = stage_resonance_run(db_b, payload_a, output=out_b, metadata_path=meta_b, selection_path=sel_b, now=KNOWN_AT)
    assert st_conf["status"] == "conflict"
    assert st_conf["published_run_id"] == st_b2["run_id"]
    with duckdb.connect(str(db_b), read_only=True) as db:
        pub_rows = db.execute("SELECT run_id, content_digest FROM vp_resonance_run WHERE status='published'").fetchall()
        conf_rows = db.execute("SELECT run_id, content_digest FROM vp_resonance_run WHERE status='conflict'").fetchall()
    assert pub_rows == [(st_b2["run_id"], payload_b["content_digest"])]
    assert conf_rows == [(st_conf["run_id"], payload_a["content_digest"])]


def test_spec7_multi_observed_at_groups_both_visible_and_three_way_digest_mismatch(tmp_path: Path) -> None:
    """Spec 7: Two observed_at groups both <= known_at OR 3-way members digest mismatch -> preview_only."""
    db_path = tmp_path / "multi_groups.duckdb"
    repo = SectorRepository(db_path, read_only=False)
    try:
        obs1 = datetime(2026, 4, 20, 15, 30, tzinfo=SHANGHAI)
        obs2 = datetime(2026, 4, 20, 16, 30, tzinfo=SHANGHAI)
        avail = datetime(2026, 4, 20, 16, 0, tzinfo=SHANGHAI)
        repo.db.executemany(
            """INSERT INTO sector_members (
                source, sector_type, sector_id, stock_code, trade_date,
                observed_at, available_at, pit_status
            ) VALUES (?,?,?,?,?,?,?,?)""",
            [
                ["tdx", "industry", "HY1", "600001", DAY_T, obs1, avail, "pit_exact"],
                ["tdx", "industry", "HY1", "600001", DAY_T, obs2, avail, "pit_exact"],
            ],
        )
        snap_multi = repo.pit_exact_industry_members_snapshot("tdx", DAY_T, known_at=KNOWN_AT)
    finally:
        repo.close()

    assert snap_multi["status"] == "multiple_observed_at_groups"
    assert snap_multi["is_single_group"] is False
    assert len(snap_multi["observed_at_groups"]) == 2

    res_multi = build_volume_price_resonance(
        watch_payload=_make_watch_payload([_make_watch_item(1, "600001")]),
        source="tdx",
        trade_date=DAY_T,
        report_status="close",
        known_at=KNOWN_AT,
        industry_members_snapshot=snap_multi,
        capital_rows=[_make_capital_row("HY1", 500_000.0, member_count=1)],
    )
    assert res_multi["status"] == "preview_only"
    assert res_multi["formal_eligible"] is False
    assert "multiple_observed_at_groups" in res_multi["formal_exclusion_reasons"]

    # Three-way members digest mismatch: vp_watch_members_digest or m4_members_digest or capital member_count
    snap_ok = _make_members_snapshot({"HY1": ["600001"]})
    for kwargs, expected_code in (
        ({"vp_watch_members_digest": "different_digest_1"}, "vp_watch_members_digest_mismatch"),
        ({"m4_members_digest": "different_digest_2"}, "m4_members_digest_mismatch"),
        ({"capital_rows": [_make_capital_row("HY1", 500_000.0, member_count=99)]}, "capital_member_count_mismatch"),
    ):
        call_kwargs: dict[str, Any] = {
            "watch_payload": _make_watch_payload([_make_watch_item(1, "600001")]),
            "source": "tdx",
            "trade_date": DAY_T,
            "report_status": "close",
            "known_at": KNOWN_AT,
            "industry_members_snapshot": snap_ok,
            "capital_rows": [_make_capital_row("HY1", 500_000.0, member_count=1)],
        }
        call_kwargs.update(kwargs)
        r = build_volume_price_resonance(**call_kwargs)
        assert r["status"] == "preview_only"
        assert r["formal_eligible"] is False
        assert expected_code in r["formal_exclusion_reasons"]


def test_spec7_empty_and_all_unenterable_days_in_mature_set_without_traded_days() -> None:
    """Spec 7: Empty-baseline, no_hit, and all-unenterable days stay in mature_dates with 0 return
    and do NOT increment resonance_traded_days.
    """
    days = _trading_days(date(2026, 3, 2), 15)
    d_empty, d_nohit, d_unent, d_trd1, d_trd2 = days[:5]
    runs = [
        {"trade_date": d_empty.isoformat(), "orig_count": 0, "selected_count": 0, "is_empty_baseline": True},
        {"trade_date": d_nohit.isoformat(), "orig_count": 1, "selected_count": 0, "is_empty_baseline": False},
        {"trade_date": d_unent.isoformat(), "orig_count": 1, "selected_count": 1, "is_empty_baseline": False},
        {"trade_date": d_trd1.isoformat(), "orig_count": 1, "selected_count": 1, "is_empty_baseline": False},
        {"trade_date": d_trd2.isoformat(), "orig_count": 1, "selected_count": 1, "is_empty_baseline": False},
    ]
    outs_5 = [
        # d_nohit: orig closed (+2%), resonance 0 selected
        {
            "trade_date": d_nohit.isoformat(),
            "stock_code": "600001",
            "selected": False,
            "outcome_state": "closed",
            "entry_status": "filled",
            "hold_days_actual": 5,
            "gross_return": 0.022,
            "net_return_20bps": 0.02,
        },
        # d_unent: all unenterable (limit-up)
        {
            "trade_date": d_unent.isoformat(),
            "stock_code": "600002",
            "selected": True,
            "outcome_state": "unenterable",
            "entry_status": "skipped_limit_up",
            "hold_days_actual": 0,
            "gross_return": None,
            "net_return_20bps": None,
        },
        # d_trd1: closed win (+5%)
        {
            "trade_date": d_trd1.isoformat(),
            "stock_code": "600003",
            "selected": True,
            "outcome_state": "closed",
            "entry_status": "filled",
            "hold_days_actual": 5,
            "gross_return": 0.052,
            "net_return_20bps": 0.05,
        },
        # d_trd2: closed loss (-2%)
        {
            "trade_date": d_trd2.isoformat(),
            "stock_code": "600004",
            "selected": True,
            "outcome_state": "closed",
            "entry_status": "filled",
            "hold_days_actual": 5,
            "gross_return": -0.018,
            "net_return_20bps": -0.02,
        },
    ]
    rev = evaluate_resonance_review_from_records(
        source="tdx",
        rule_version=VP_RESONANCE_RULE_VERSION,
        as_of=days[-1],
        published_runs=runs,
        outcomes_by_horizon={5: outs_5, 3: outs_5},
        trading_days=days,
    )
    h5 = rev["horizons"]["T+5"]
    eb = h5["by_cost"]["20bps"]["equal_budget"]
    assert h5["mature_signal_days"] == 5
    assert h5["mature_dates"] == [d.isoformat() for d in days[:5]]
    assert eb["resonance_traded_days"] == 2
    assert eb["resonance_empty_or_cash_days"] == 3
    # Equal-budget mean across all 5 mature days: resonance = (0 + 0 + 0 + 0.05 - 0.02) / 5 = 0.006
    assert eb["resonance_mean_daily_return"] == pytest.approx(0.006, abs=1e-6)
    # Baseline = (0 + 0.02 + 0 + 0.05 - 0.02) / 5 = 0.01
    assert eb["baseline_mean_daily_return"] == pytest.approx(0.01, abs=1e-6)


def test_spec7_bootstrap_101_vs_100_invalid_pr_draws_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    """Spec 7: Out of 2000 resamples, 101 invalid PR draws (<95%) -> unestimable/no conclusion;
    100 invalid PR draws (==95.0%) -> satisfies valid ratio and estimates CI.
    """
    days = _trading_days(date(2026, 1, 5), 10)
    date_strs = [d.isoformat() for d in days]
    # Block 0 (days 0..4): has only wins (+3%) -> PR undefined if ONLY block 0 is sampled!
    # Block 1 (days 5..9): has both wins (+4%) and losses (-1%) -> PR defined whenever block 1 is sampled!
    dmap: dict[str, dict[str, Any]] = {}
    for i, ds in enumerate(date_strs):
        if i < 5:
            dmap[ds] = {
                "baseline_closed_returns": [0.03],
                "resonance_closed_returns": [0.03],
                "baseline_daily_return_raw": 0.03,
                "resonance_daily_return_raw": 0.03,
                "max_hold_days_actual": 5,
            }
        else:
            dmap[ds] = {
                "baseline_closed_returns": [0.04, -0.02],
                "resonance_closed_returns": [0.05, -0.01],
                "baseline_daily_return_raw": 0.01,
                "resonance_daily_return_raw": 0.02,
                "max_hold_days_actual": 5,
            }

    def _run_with_exact_invalid_count(invalid_target: int) -> dict[str, Any]:
        # n_days=10, block_size=5 => n_blocks=2 per resample; start=0 picks block 0 (win-only), start=5 picks block 1 (win+loss)
        # Returning (0, 0) for `invalid_target` draws produces exact `invalid_target` invalid PR draws,
        # and returning (5, 5) for the remaining `2000 - invalid_target` draws produces valid PR draws.
        seq: list[int] = []
        for idx in range(2000):
            if idx < invalid_target:
                seq.extend([0, 0])
            else:
                seq.extend([5, 5])
        it = iter(seq)

        class _DeterministicRng:
            def __init__(self, _seed: int) -> None:
                pass

            def randint(self, _a: int, _b: int) -> int:
                return next(it)

        monkeypatch.setattr("sector_rotation.services.volume_price_resonance.random.Random", _DeterministicRng)
        return paired_block_bootstrap_resonance(date_strs, dmap, hold_days=5, n_resamples=2000, seed=42)

    # 101 invalid draws => 1899 / 2000 = 0.9495 < 0.95 => unestimable, no conclusion
    b101 = _run_with_exact_invalid_count(101)
    assert b101["invalid_pr_draws"] == 101
    assert b101["valid_pr_draws"] == 1899
    assert b101["payoff_ratio_ci_estimable"] is False
    assert b101["ci_estimable"] is False
    assert b101["unestimable_reason"] == "insufficient_valid_resamples"
    assert b101["delta_payoff_ratio_ci95"] == [None, None]

    g101 = evaluate_resonance_gates(
        primary_horizon_summary={
            "by_cost": {
                "20bps": {
                    "resonance": {"sample_count": 250, "win_count": 130, "loss_count": 120, "net_expectancy": 0.02},
                    "equal_budget": {"resonance_traded_days": 65},
                    "bootstrap": b101,
                }
            }
        }
    )
    assert g101["verdict"] == "unestimable"
    assert g101["ready_for_manual_review"] is False

    # 100 invalid draws => 1900 / 2000 = 0.95 >= 0.95 => satisfies valid ratio!
    b100 = _run_with_exact_invalid_count(100)
    assert b100["invalid_pr_draws"] == 100
    assert b100["valid_pr_draws"] == 1900
    assert b100["valid_pr_ratio"] == pytest.approx(0.95, abs=1e-9)
    assert b100["payoff_ratio_ci_estimable"] is True
    assert b100["ci_estimable"] is True
    assert b100["delta_payoff_ratio_ci95"][0] is not None
    assert b100["delta_payoff_ratio_ci95"][1] is not None


@pytest.mark.parametrize("enabled", [True, False, None])
def test_c_watch_state_and_rank_survive_capital_filter(enabled):
    patterns = ["C", "A+C", "B+C", "A+B+C"] if enabled else ["A", "B"]
    items = [_make_watch_item(rank, f"6000{rank:02}", pattern_key=key)
             for rank, key in enumerate(patterns, 1)]
    watch = _make_watch_payload(items)
    if enabled is not None:
        watch["c_enabled"] = enabled
    result = build_volume_price_resonance(
        watch_payload=watch, source="tdx", trade_date=DAY_T,
        report_status="close", known_at=KNOWN_AT,
        industry_members_snapshot=_make_members_snapshot(
            {"HY_A": [row["stock_code"] for row in items]}),
        capital_rows=[_make_capital_row("HY_A", 1_000_000, member_count=len(items))],
    )
    assert result.get("c_enabled") is enabled
    assert [(row["orig_rank"], row["pattern_key"]) for row in result["selected_items"]] == list(enumerate(patterns, 1))


@pytest.mark.parametrize("mode", ["filter_b_rr_1x", "filter_b_rr_1x_rerank", "rerank_in_pattern", "filter_rr_1x"])
def test_c_experiment_preserves_pattern_slots(mode):
    from sector_rotation.services.volume_price_payoff import build_experimental_watch_selection

    rows = [dict(_make_watch_item(i, f"6000{i:02}", pattern_key=p),
                 primary_pattern=p, space_risk_status="valid",
                 space_risk_ratio=0.5 if p == "C" else 2.0)
            for i, p in enumerate(("C", "B", "A"), 1)]
    result = build_experimental_watch_selection(rows, rows, mode=mode)
    expected = ["B", "A"] if mode == "filter_rr_1x" else ["C", "B", "A"]
    assert [row["primary_pattern"] for row in result["items"]] == expected


def test_c_series_reaches_both_close_tables():
    from sector_rotation.services.rotation_report import (
        _render_volume_price_resonance_section, _render_volume_price_watch_section,
    )
    from sector_rotation.services.volume_price_watch import build_volume_price_watch
    from sector_rotation.tests.path_c_fixtures import make_path_c_series

    days = [DAY_T - timedelta(days=i) for i in range(110, -1, -1)
            if (DAY_T - timedelta(days=i)).weekday() < 5][-75:]
    code = "000888"
    watch = build_volume_price_watch(
        {code: make_path_c_series(code, days)}, days, as_of=DAY_T, include_experiment=True,
    )
    result = build_volume_price_resonance(
        watch_payload=watch, source="tdx", trade_date=DAY_T,
        report_status="close", known_at=KNOWN_AT,
        industry_members_snapshot=_make_members_snapshot({"HY_A": [code]}),
        capital_rows=[_make_capital_row("HY_A", 1_000_000, member_count=1)],
    )
    assert result["selected_items"], (watch["summary"], result["status_reason"], result["counts"])
    assert result["selected_items"][0]["stock_code"] == code
    for html in (_render_volume_price_watch_section(watch), _render_volume_price_resonance_section(result)):
        assert 'data-pattern="C"' in html
        assert '波段上涨缩量回调' in html
