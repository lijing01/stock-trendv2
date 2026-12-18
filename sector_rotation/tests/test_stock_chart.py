"""Tests for M4-4 K-line history backfill, QFQ verification, and Canvas chart linkage."""

from __future__ import annotations

import base64
from datetime import date, datetime, timedelta
import gzip
import json
from pathlib import Path
import re
import shutil
import socket
import subprocess
import time
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from sector_rotation import cli as sr_cli
from sector_rotation.config import Config
from sector_rotation.services import members_sync, rotation_runner
from sector_rotation.services.rotation_report import render_report
from sector_rotation.services.sector_capital import (
    compute_sector_capital_batch,
    persist_sector_capital_close,
)
from sector_rotation.services.sector_capital_judge import judge_sector_capital_batch
from sector_rotation.services.sector_capital_report import (
    build_sector_capital_report_payload,
    render_standalone_sector_capital_html,
)
from sector_rotation.services.stock_chart import (
    QFQ_STATUS_ANOMALY,
    QFQ_STATUS_MISSING_RAW_ONLY,
    QFQ_STATUS_PARTIAL_FALLBACK,
    QFQ_STATUS_VERIFIED,
    QFQ_STATUS_VERIFIED_EX_RIGHTS,
    build_stock_chart_bundle,
    encode_chart_bundle_for_html,
    render_stock_chart_drawer,
    verify_stock_qfq_series,
)
from sector_rotation.storage.repository import SectorRepository

TZ = ZoneInfo("Asia/Shanghai")


def _trading_days(count: int, *, end: date = date(2026, 12, 17)) -> list[date]:
    days: list[date] = []
    cur = end
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur -= timedelta(days=1)
    days.reverse()
    return days


def _synthetic_stock_rows(
    code: str,
    name: str,
    days: list[date],
    *,
    base_price: float = 12.0,
    dividend_idx: int | None = None,
    dividend_cash: float = 0.61,
    split_idx: int | None = None,
    split_ratio: float = 2.0,
    qfq_start_idx: int = 0,
    unadjusted_cliff_idx: int | None = None,
) -> list[dict]:
    """Generate realistic ascending OHLCV + QFQ rows for DuckDB stock_daily."""
    rows: list[dict] = []
    qfq_close = base_price
    prev_qfq = base_price
    for idx, day in enumerate(days):
        # Deterministic gentle wave with small daily changes
        drift = 0.003 * ((idx % 7) - 2.5)
        if unadjusted_cliff_idx is not None and idx == unadjusted_cliff_idx:
            qfq_open = round(prev_qfq * 0.50, 2)
            qfq_close = round(prev_qfq * 0.50, 2)
        else:
            qfq_open = round(prev_qfq * (1.0 + drift * 0.4), 2)
            qfq_close = round(max(1.0, prev_qfq * (1.0 + drift)), 2)
        qfq_high = round(max(qfq_open, qfq_close) * 1.015, 2)
        qfq_low = round(min(qfq_open, qfq_close) * 0.985, 2)

        raw_o, raw_h, raw_l, raw_c = qfq_open, qfq_high, qfq_low, qfq_close
        adj_factor = 1.0
        if dividend_idx is not None and idx < dividend_idx:
            # TDX linear cash-dividend adjustment: raw = qfq + dividend_cash
            raw_o = round(qfq_open + dividend_cash, 2)
            raw_h = round(qfq_high + dividend_cash, 2)
            raw_l = round(qfq_low + dividend_cash, 2)
            raw_c = round(qfq_close + dividend_cash, 2)
            adj_factor = round(qfq_close / raw_c, 6)
        if split_idx is not None and idx < split_idx:
            raw_o = round(raw_o * split_ratio, 2)
            raw_h = round(raw_h * split_ratio, 2)
            raw_l = round(raw_l * split_ratio, 2)
            raw_c = round(raw_c * split_ratio, 2)
            adj_factor = round(qfq_close / raw_c, 6)

        has_qfq = idx >= qfq_start_idx
        close_at = datetime(day.year, day.month, day.day, 16, 15, tzinfo=TZ)
        pre_close = rows[-1]["close"] if rows else raw_o
        pct = (qfq_close - prev_qfq) / prev_qfq if idx > 0 else 0.0
        rows.append(
            {
                "source": "tdx",
                "stock_code": code,
                "trade_date": day,
                "stock_name": name,
                "market": 0 if code.startswith(("0", "3")) else 1,
                "open": raw_o,
                "high": raw_h,
                "low": raw_l,
                "close": raw_c,
                "pre_close": pre_close,
                "pct_change": round(pct, 6),
                "volume": float(120000 + (idx % 11) * 8500),
                "amount": float(raw_c * (120000 + (idx % 11) * 8500) * 100),
                "is_st": False,
                "is_suspended": False,
                "is_limit_up": False,
                "is_limit_down": False,
                "fetched_at": close_at,
                "available_at": close_at,
                "status": "final",
                "qfq_open": qfq_open if has_qfq else None,
                "qfq_high": qfq_high if has_qfq else None,
                "qfq_low": qfq_low if has_qfq else None,
                "qfq_close": qfq_close if has_qfq else None,
                "adj_factor": adj_factor if has_qfq else None,
            }
        )
        prev_qfq = qfq_close
    return rows


def _make_quote(
    code: str,
    name: str,
    *,
    pct: float,
    amount: float,
    main_net: float | None,
    price: float | None = None,
    pre_close: float | None = None,
    update_date: str = "2026-12-17",
    update_time: str = "15:00:00",
) -> dict:
    eff_pre = pre_close if pre_close is not None else 10.0
    eff_close = price if price is not None else round(eff_pre * (1.0 + pct / 100.0), 4)
    return {
        "code": code,
        "name": name,
        "market": 0 if code.startswith(("0", "3")) else 1,
        "close": eff_close,
        "price": eff_close,
        "open": round(eff_pre * 1.005, 2),
        "high": round(max(eff_close, eff_pre) * 1.01, 2),
        "low": round(min(eff_close, eff_pre) * 0.99, 2),
        "pre_close": eff_pre,
        "pct_change": pct,
        "volume": 200000.0,
        "amount": amount,
        "turnover": 5.2,
        "main_net_amount": main_net,
        "super_net_amount": (main_net * 0.6) if main_net is not None else None,
        "big_net_amount": (main_net * 0.4) if main_net is not None else None,
        "medium_net_amount": (-main_net * 0.5) if main_net is not None else None,
        "small_net_amount": (-main_net * 0.5) if main_net is not None else None,
        "update_date": update_date,
        "update_time": update_time,
        "is_suspended": False,
    }


def _decode_packed_series(bundle: dict, code: str) -> tuple[list[dict], list[dict]]:
    """Mirror frontend JS decoder in Python to assert lossless QFQ <-> Raw reconstruction."""
    dates = bundle["d"]
    entry = bundle["s"][code]
    n = len(entry["i"])
    qfq_bars: list[dict] = []
    raw_bars: list[dict] = []
    has_diff = "r" in entry
    d_acc = 0
    c_acc = 0
    for k in range(n):
        d_acc += entry["i"][k]
        oi = c_acc + entry["o"][k]
        hi = oi + entry["h"][k]
        li = oi + entry["l"][k]
        ci = oi + entry["c"][k]
        c_acc = ci
        qbar = {
            "date": dates[d_acc],
            "open": oi / 100.0,
            "high": hi / 100.0,
            "low": li / 100.0,
            "close": ci / 100.0,
        }
        qfq_bars.append(qbar)
        if has_diff:
            r = entry["r"]
            raw_bars.append(
                {
                    "date": dates[d_acc],
                    "open": (oi + r[0][k]) / 100.0,
                    "high": (hi + r[1][k]) / 100.0,
                    "low": (li + r[2][k]) / 100.0,
                    "close": (ci + r[3][k]) / 100.0,
                }
            )
        else:
            raw_bars.append(qbar)
    return qfq_bars, raw_bars


def test_verify_stock_qfq_series_all_cases():
    days = _trading_days(90)

    # 1. Clean series (no ex-rights)
    clean_rows = _synthetic_stock_rows("000001", "干净股", days)
    res_clean = verify_stock_qfq_series(clean_rows)
    assert res_clean.status == QFQ_STATUS_VERIFIED
    assert res_clean.qfq_coverage == 1.0
    assert res_clean.ex_rights_dates == ()
    assert res_clean.issues == ()

    # 2. TDX linear cash-dividend ex-rights (+0.61 shift before day 50)
    div_rows = _synthetic_stock_rows("000002", "分红股", days, dividend_idx=50, dividend_cash=0.61)
    res_div = verify_stock_qfq_series(div_rows)
    assert res_div.status == QFQ_STATUS_VERIFIED_EX_RIGHTS
    assert res_div.ex_rights_dates == (days[50].isoformat(),)
    assert res_div.issues == ()

    # 3. 10-for-10 split (2x raw before day 45)
    split_rows = _synthetic_stock_rows("000003", "送转股", days, split_idx=45, split_ratio=2.0)
    res_split = verify_stock_qfq_series(split_rows)
    assert res_split.status == QFQ_STATUS_VERIFIED_EX_RIGHTS
    assert res_split.ex_rights_dates == (days[45].isoformat(),)
    assert res_split.issues == ()

    # 4. Partial QFQ (first 60 bars missing QFQ)
    partial_rows = _synthetic_stock_rows("000004", "部分复权", days, qfq_start_idx=60)
    res_partial = verify_stock_qfq_series(partial_rows)
    assert res_partial.status == QFQ_STATUS_PARTIAL_FALLBACK
    assert 0.3 < res_partial.qfq_coverage < 0.4

    # 5. Missing QFQ completely
    missing_rows = _synthetic_stock_rows("000005", "无复权", days, qfq_start_idx=90)
    res_missing = verify_stock_qfq_series(missing_rows)
    assert res_missing.status == QFQ_STATUS_MISSING_RAW_ONLY
    assert res_missing.qfq_coverage == 0.0

    # 6. Anomaly: unadjusted 50% cliff without QFQ shift
    cliff_rows = _synthetic_stock_rows("000006", "断层股", days, unadjusted_cliff_idx=40)
    res_cliff = verify_stock_qfq_series(cliff_rows)
    assert res_cliff.status == QFQ_STATUS_ANOMALY
    assert any("unadjusted_cliff" in item for item in res_cliff.issues)

    # 7. Anomaly: broken OHLC invariant
    bad_ohlc = _synthetic_stock_rows("000007", "坏K线", days)
    bad_ohlc[20]["qfq_high"] = bad_ohlc[20]["qfq_low"] - 0.5
    res_bad = verify_stock_qfq_series(bad_ohlc)
    assert res_bad.status == QFQ_STATUS_ANOMALY
    assert any("qfq_ohlc_invariant" in item for item in res_bad.issues)


def test_members_sync_qfq_healing_and_backfill_resumable(tmp_path):
    days = _trading_days(180)
    end_day = days[-1]
    db_path = tmp_path / "m4_backfill.duckdb"
    repo = SectorRepository(db_path, read_only=False)

    # Seed DB:
    # - 000001: 80 bars with partial QFQ (only last 10 have QFQ) -> NEEDS backfill
    # - 000002: 180 bars with full QFQ -> ALREADY READY (must be skipped)
    # - 000003: 180 bars with NULL QFQ -> NEEDS backfill (QFQ healing)
    rows_01_old = _synthetic_stock_rows("000001", "银行甲", days[-80:], qfq_start_idx=70)
    rows_02_ready = _synthetic_stock_rows("000002", "算力乙", days, dividend_idx=110, dividend_cash=0.50)
    rows_03_noqfq = _synthetic_stock_rows("000003", "送转丙", days, split_idx=95, qfq_start_idx=180)
    repo.upsert_stock_daily(rows_01_old + rows_02_ready + rows_03_noqfq)

    # Full 180-bar ground truth served by fake TDX client
    truth = {
        "000001": _synthetic_stock_rows("000001", "银行甲", days, dividend_idx=100, dividend_cash=0.61),
        "000002": rows_02_ready,
        "000003": _synthetic_stock_rows("000003", "送转丙", days, split_idx=95, split_ratio=2.0),
    }

    fetched_calls: list[tuple[str, str, int]] = []

    class FakeTdxClient:
        def get_stock_kline(self, market: int, code: str, period: str = "day", count: int = 180, adjust: str = "none"):
            fetched_calls.append((code, str(adjust).lower(), int(count)))
            series = truth[code][-count:]
            out = []
            for r in series:
                is_qfq = "qfq" in str(adjust).lower()
                out.append(
                    {
                        "datetime": datetime(r["trade_date"].year, r["trade_date"].month, r["trade_date"].day, 15, 0),
                        "open": r["qfq_open"] if is_qfq else r["open"],
                        "high": r["qfq_high"] if is_qfq else r["high"],
                        "low": r["qfq_low"] if is_qfq else r["low"],
                        "close": r["qfq_close"] if is_qfq else r["close"],
                        "vol": r["volume"],
                        "amount": r["amount"],
                    }
                )
            return out

    try:
        # Step 1: resumable backfill with limit=1 should only backfill 000001, skip 000002
        res1 = members_sync.backfill_stock_chart_history(
            repo,
            trade_date=end_day,
            bars=180,
            limit=1,
            chunk_size=1,
            client=FakeTdxClient(),
            now=datetime(2026, 12, 17, 17, 0, tzinfo=TZ),
        )
        assert res1["candidates"] == 3
        assert res1["skipped_complete"] == 1
        assert res1["requested"] == 1
        assert res1["updated"] == 1
        assert res1["failed"] == 0
        assert res1["qfq_audit"]["anomaly"] == 0
        assert res1["qfq_audit"]["verified_with_ex_rights"] == 1
        assert all(c[0] == "000001" for c in fetched_calls)

        # Step 2: second call resumes and backfills 000003 (the QFQ-missing stock), skipping 000001 & 000002
        fetched_calls.clear()
        res2 = members_sync.backfill_stock_chart_history(
            repo,
            trade_date=end_day,
            bars=180,
            chunk_size=10,
            client=FakeTdxClient(),
            now=datetime(2026, 12, 17, 17, 5, tzinfo=TZ),
        )
        assert res2["skipped_complete"] == 2
        assert res2["updated"] == 1
        assert res2["failed"] == 0
        assert res2["qfq_audit"]["anomaly"] == 0
        assert res2["qfq_audit"]["verified_with_ex_rights"] == 1
        assert all(c[0] == "000003" for c in fetched_calls)

        # Step 3: third call skips all 3 (0 fetches)
        fetched_calls.clear()
        res3 = members_sync.backfill_stock_chart_history(
            repo,
            trade_date=end_day,
            bars=180,
            client=FakeTdxClient(),
            now=datetime(2026, 12, 17, 17, 10, tzinfo=TZ),
        )
        assert res3["skipped_complete"] == 3
        assert res3["updated"] == 0
        assert fetched_calls == []

        # Verify coverage in DuckDB is now 180/180 with full QFQ for all 3 stocks
        cov = repo.stock_history_coverage("tdx", end_date=end_day)
        for code in ("000001", "000002", "000003"):
            assert cov[code]["bar_count"] == 180
            assert cov[code]["qfq_bar_count"] == 180
    finally:
        repo.close()


def test_build_stock_chart_bundle_180_85_ex_rights_intraday_and_gzip(tmp_path):
    days = _trading_days(180)
    end_day = days[-1]
    db_path = tmp_path / "m4_bundle.duckdb"
    repo = SectorRepository(db_path, read_only=False)

    rows_clean = _synthetic_stock_rows("000001", "干净龙头", days, base_price=15.0)
    rows_div = _synthetic_stock_rows("000002", "现金分红", days, base_price=12.0, dividend_idx=120, dividend_cash=0.61)
    rows_split = _synthetic_stock_rows("000003", "十送十股", days, base_price=10.0, split_idx=100, split_ratio=2.0)
    rows_short = _synthetic_stock_rows("000004", "次新八五", days[-85:], base_price=20.0)
    repo.upsert_stock_daily(rows_clean + rows_div + rows_split + rows_short)

    try:
        # 1. Close bundle
        bundle = build_stock_chart_bundle(
            repo,
            ["000001", "000002", "000003", "000004"],
            trade_date=end_day,
            as_of=datetime(2026, 12, 17, 17, 0, tzinfo=TZ),
            max_bars=180,
            report_status="close",
        )
        summary = bundle["summary"]
        assert summary["requested_stocks"] == 4
        assert summary["available_stocks"] == 4
        assert summary["ge_60_count"] == 4
        assert summary["ge_120_count"] == 3
        assert summary["ge_180_count"] == 3
        assert summary["full_qfq_count"] == 4
        assert summary["ex_rights_stock_count"] == 2
        assert summary["anomaly_count"] == 0

        # Lossless QFQ <-> Raw reconstruction check for TDX cash dividend & split
        for code, src_rows in (("000002", rows_div), ("000003", rows_split)):
            qfq_dec, raw_dec = _decode_packed_series(bundle, code)
            assert len(qfq_dec) == 180
            for k in (0, 50, 99, 100, 119, 120, 179):
                assert qfq_dec[k]["date"] == src_rows[k]["trade_date"].isoformat()
                assert abs(qfq_dec[k]["close"] - src_rows[k]["qfq_close"]) < 0.011
                assert abs(raw_dec[k]["close"] - src_rows[k]["close"]) < 0.011
                assert abs(raw_dec[k]["open"] - src_rows[k]["open"]) < 0.011

        # Clean stock has no redundant `r` diff array
        assert "r" not in bundle["s"]["000001"]
        assert "r" in bundle["s"]["000002"]
        assert "r" in bundle["s"]["000003"]
        assert len(bundle["s"]["000004"]["i"]) == 85

        # 2. Intraday bundle with live ex-rights rescaling on next trading day
        next_day = date(2026, 12, 18)
        prior_close = rows_clean[-1]["close"]
        ex_pre_close = round(prior_close / 2.0, 2)
        live_price = round(ex_pre_close * 1.03, 2)
        live_bundle = build_stock_chart_bundle(
            repo,
            ["000001"],
            trade_date=next_day,
            as_of=datetime(2026, 12, 18, 10, 30, tzinfo=TZ),
            max_bars=180,
            intraday_quotes=[
                _make_quote(
                    "000001",
                    "干净龙头",
                    pct=3.0,
                    amount=5e8,
                    main_net=1e8,
                    price=live_price,
                    pre_close=ex_pre_close,
                    update_date="2026-12-18",
                    update_time="10:30:00",
                )
            ],
            report_status="intraday",
        )
        entry_live = live_bundle["s"]["000001"]
        assert entry_live.get("live") == 1
        assert entry_live["qs"] == "vx"
        qfq_live, raw_live = _decode_packed_series(live_bundle, "000001")
        assert qfq_live[-1]["date"] == "2026-12-18"
        assert abs(qfq_live[-1]["close"] - live_price) < 0.011
        # Previous bar's QFQ close was rescaled down to ~ex_pre_close while raw stayed at prior_close
        assert abs(qfq_live[-2]["close"] - ex_pre_close) < 0.02
        assert abs(raw_live[-2]["close"] - prior_close) < 0.02

        # 3. Gzip & JSON envelope round-trip
        gz_env = encode_chart_bundle_for_html(bundle, force_gzip=True)
        assert gz_env["encoding"] == "gzip-base64"
        decompressed = json.loads(gzip.decompress(base64.b64decode(gz_env["data"])).decode("utf-8"))
        assert decompressed["d"] == bundle["d"]
        assert set(decompressed["s"].keys()) == {"000001", "000002", "000003", "000004"}

        plain_env = encode_chart_bundle_for_html(bundle, force_gzip=False)
        assert plain_env["encoding"] == "json"
        assert plain_env["data"]["d"] == bundle["d"]
    finally:
        repo.close()


def test_cli_kline_backfill_and_sector_capital_html_charts(tmp_path, monkeypatch):
    days = _trading_days(180)
    end_day = days[-1]
    close_at = datetime(end_day.year, end_day.month, end_day.day, 16, 15, tzinfo=TZ)
    db_path = tmp_path / "cli_m4_4.duckdb"
    repo = SectorRepository(db_path, read_only=False)

    truth_01 = _synthetic_stock_rows("000001", "算力甲", days, dividend_idx=120, dividend_cash=0.61)
    truth_02 = _synthetic_stock_rows("000002", "算力乙", days[-85:])
    try:
        repo.upsert_sector_members_snapshot(
            [
                {
                    "source": "tdx",
                    "sector_type": "concept",
                    "sector_id": "GN01",
                    "stock_code": code,
                    "stock_name": name,
                    "market": 0,
                    "trade_date": end_day,
                    "observed_at": close_at,
                    "available_at": close_at,
                    "pit_status": "pit_exact",
                }
                for code, name in (("000001", "算力甲"), ("000002", "算力乙"))
            ]
        )
        # Seed only partial history for 000001 so CLI kline-backfill has work to do
        repo.upsert_stock_daily(truth_01[-20:] + truth_02)
        quotes = [
            _make_quote("000001", "算力甲", pct=8.5, amount=9e8, main_net=1.9e8, update_date=end_day.isoformat()),
            _make_quote("000002", "算力乙", pct=3.2, amount=4e8, main_net=0.5e8, update_date=end_day.isoformat()),
        ]
        batch = compute_sector_capital_batch(
            quotes,
            {"concept": {"GN01": ["000001", "000002"]}, "industry": {}},
            {"concept": {"GN01": "算力概念"}, "industry": {}},
            trade_date=end_day,
            mode="close",
            captured_at=close_at,
            pit_members_date=end_day,
            pit_status="pit_exact",
        )
        persist_sector_capital_close(repo, batch, force=True)
    finally:
        repo.close()

    truth_map = {"000001": truth_01, "000002": truth_02}

    class FakeClient:
        def get_stock_kline(self, market: int, code: str, period: str = "day", count: int = 180, adjust: str = "none"):
            is_qfq = "qfq" in str(adjust).lower()
            return [
                {
                    "datetime": datetime(r["trade_date"].year, r["trade_date"].month, r["trade_date"].day, 15, 0),
                    "open": r["qfq_open"] if is_qfq else r["open"],
                    "high": r["qfq_high"] if is_qfq else r["high"],
                    "low": r["qfq_low"] if is_qfq else r["low"],
                    "close": r["qfq_close"] if is_qfq else r["close"],
                    "vol": r["volume"],
                    "amount": r["amount"],
                }
                for r in truth_map[code][-count:]
            ]

    monkeypatch.setattr(members_sync, "_default_tdx_client_factory", lambda: FakeClient())
    backfill_out = tmp_path / "backfill.json"
    sr_cli.main(
        [
            "kline-backfill",
            "--db",
            str(db_path),
            "--date",
            end_day.isoformat(),
            "--bars",
            "180",
            "--codes",
            "000001",
            "--output",
            str(backfill_out),
            "--json",
        ]
    )
    bf = json.loads(backfill_out.read_text(encoding="utf-8"))
    assert bf["updated"] == 1
    assert bf["qfq_audit"]["verified_with_ex_rights"] == 1
    assert bf["qfq_audit"]["anomaly"] == 0

    # Standalone HTML from CLI sector-capital --judge --html-output now embeds M4-4 charts
    html_out = tmp_path / "m4_4_standalone.html"
    sr_cli.main(
        [
            "sector-capital",
            "--db",
            str(db_path),
            "--date",
            end_day.isoformat(),
            "--known-at",
            f"{end_day.isoformat()}T16:15:00+08:00",
            "--judge",
            "--html-output",
            str(html_out),
        ]
    )
    html_text = html_out.read_text(encoding="utf-8")
    assert 'id="stock-chart-drawer"' in html_text
    assert 'id="stock-chart-payload"' in html_text
    assert "cap-leader-btn" in html_text

    # rotation_runner._build_stock_charts helper also returns valid bundle
    charts_bundle = rotation_runner._build_stock_charts(
        db_path=db_path,
        target_date=end_day,
        report_status="close",
        finished_at=close_at,
        config=Config(),
        sector_capital={"stocks": {"000001": {}, "000002": {}}},
    )
    assert charts_bundle is not None
    assert charts_bundle["summary"]["available_stocks"] == 2
    assert charts_bundle["summary"]["ge_180_count"] == 1


def test_render_report_omits_chart_assets_when_no_charts():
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
        source_note="no-chart-check",
    )
    assert 'id="stock-chart-drawer"' not in html
    assert 'id="stock-chart-payload"' not in html


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_headless_chrome_cdp_interactive_kline_drawer(tmp_path):
    """End-to-end headless Chrome CDP verification of M4-4 gzip decode, 60/120, QFQ/Raw, MA & leader clicks."""
    chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    node = shutil.which("node")
    if not chrome.is_file() or not node:
        pytest.skip("Headless Chrome or Node.js unavailable")

    days = _trading_days(180)
    end_day = days[-1]
    close_at = datetime(end_day.year, end_day.month, end_day.day, 16, 15, tzinfo=TZ)
    db_path = tmp_path / "cdp_m4_4.duckdb"
    repo = SectorRepository(db_path, read_only=False)

    rows_01 = _synthetic_stock_rows("000001", "龙头干净", days, base_price=15.0)
    rows_02 = _synthetic_stock_rows("000002", "分红除权", days, base_price=12.0, dividend_idx=120, dividend_cash=0.61)
    rows_03 = _synthetic_stock_rows("000003", "送转除权", days, base_price=10.0, split_idx=100, split_ratio=2.0)
    rows_04 = _synthetic_stock_rows("000004", "次新八五", days[-85:], base_price=20.0)
    rows_05 = _synthetic_stock_rows("000005", "弱势甲", days[-70:], base_price=9.0)
    rows_06 = _synthetic_stock_rows("000006", "弱势乙", days[-70:], base_price=8.0)
    try:
        repo.upsert_stock_daily(rows_01 + rows_02 + rows_03 + rows_04 + rows_05 + rows_06)
        quotes = [
            _make_quote("000001", "龙头干净", pct=9.98, amount=14e8, main_net=3.2e8, price=rows_01[-1]["close"]),
            _make_quote("000002", "分红除权", pct=5.40, amount=10e8, main_net=1.6e8, price=rows_02[-1]["close"]),
            _make_quote("000003", "送转除权", pct=4.10, amount=8e8, main_net=1.1e8, price=rows_03[-1]["close"]),
            _make_quote("000004", "次新八五", pct=2.10, amount=5e8, main_net=0.4e8, price=rows_04[-1]["close"]),
            _make_quote("000005", "弱势甲", pct=-4.50, amount=6e8, main_net=-1.5e8, price=rows_05[-1]["close"]),
            _make_quote("000006", "弱势乙", pct=-5.20, amount=7e8, main_net=-2.1e8, price=rows_06[-1]["close"]),
        ]
        members = {
            "concept": {
                "GN01": ["000001", "000002", "000003", "000004"],
                "GN02": ["000005"],
                "GN03": ["000006"],
            },
            "industry": {"HY01": ["000001", "000002"], "HY02": ["000005"]},
        }
        names = {
            "concept": {"GN01": "算力概念", "GN02": "弱概念甲", "GN03": "弱概念乙"},
            "industry": {"HY01": "半导体", "HY02": "传统行业"},
        }
        batch = compute_sector_capital_batch(
            quotes,
            members,
            names,
            trade_date=end_day,
            mode="close",
            captured_at=close_at,
            pit_members_date=end_day,
            pit_status="pit_exact",
        )
        judged = judge_sector_capital_batch(batch, stock_quotes=quotes, config=Config())
        cap_payload = build_sector_capital_report_payload(
            judged,
            members_by_type=members,
            quote_records=quotes,
            resonance_scores={"000001": 91.2},
            repo=repo,
            as_of=close_at,
        )
        chart_bundle = build_stock_chart_bundle(
            repo,
            ["000001", "000002", "000003", "000004", "000005", "000006"],
            trade_date=end_day,
            as_of=close_at,
            max_bars=180,
            report_status="close",
        )
    finally:
        repo.close()

    # Force gzip-base64 so we truly test DecompressionStream('gzip') under file://
    html = render_standalone_sector_capital_html(
        cap_payload,
        stock_charts=chart_bundle,
        generated_at=close_at,
        source_note="cdp-m4-4-test",
    )
    # Replace plain JSON drawer with force_gzip=True drawer to guarantee gzip path is tested
    gz_drawer = render_stock_chart_drawer(chart_bundle, force_gzip=True)
    html = re.sub(
        r'<aside class="kchart-drawer".*?</script>',
        lambda _: gz_drawer,
        html,
        count=1,
        flags=re.S,
    )
    assert '"encoding":"gzip-base64"' in html
    assert '<button type="button" class="cap-leader-btn"' in html

    html_path = tmp_path / "cdp_report.html"
    html_path.write_text(html, encoding="utf-8")

    port = _find_free_port()
    user_data_dir = tmp_path / "chrome_profile"
    proc = subprocess.Popen(
        [
            str(chrome),
            "--headless=new",
            "--disable-gpu",
            "--no-sandbox",
            "--window-size=1280,900",
            f"--remote-debugging-port={port}",
            f"--user-data-dir={user_data_dir}",
            html_path.as_uri(),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        # Wait for DevTools JSON endpoint quietly via stdlib urllib
        import urllib.request

        deadline = time.time() + 12.0
        target_ws = None
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=1.5) as resp:
                    pages = json.loads(resp.read().decode("utf-8"))
                for p in pages:
                    if p.get("type") == "page" and p.get("webSocketDebuggerUrl"):
                        target_ws = p["webSocketDebuggerUrl"]
                        break
                if target_ws:
                    break
            except Exception:
                time.sleep(0.2)
        assert target_ws, "Chrome DevTools endpoint failed to start"

        cdp_script = tmp_path / "cdp_verify.mjs"
        cdp_script.write_text(
            r"""
const wsUrl = process.argv[2];
const ws = new WebSocket(wsUrl);
let seq = 0;
const pending = new Map();
const consoleErrors = [];
const exceptions = [];

function send(method, params = {}) {
  return new Promise((resolve, reject) => {
    const id = ++seq;
    pending.set(id, { resolve, reject });
    ws.send(JSON.stringify({ id, method, params }));
  });
}

ws.addEventListener('message', (ev) => {
  const msg = JSON.parse(ev.data);
  if (msg.id && pending.has(msg.id)) {
    const { resolve, reject } = pending.get(msg.id);
    pending.delete(msg.id);
    if (msg.error) reject(new Error(msg.error.message));
    else resolve(msg.result);
  } else if (msg.method === 'Runtime.exceptionThrown') {
    exceptions.push(msg.params.exceptionDetails?.text || 'exception');
  } else if (msg.method === 'Runtime.consoleAPICalled' && msg.params.type === 'error') {
    consoleErrors.push(msg.params.args.map(a => a.value || a.description).join(' '));
  }
});

async function evalJs(expr) {
  const r = await send('Runtime.evaluate', { expression: expr, awaitPromise: true, returnByValue: true });
  if (r.exceptionDetails) throw new Error('Eval error: ' + JSON.stringify(r.exceptionDetails));
  return r.result.value;
}

async function waitFor(expr, timeoutMs = 4000) {
  const start = Date.now();
  while (Date.now() - start < timeoutMs) {
    const val = await evalJs(expr);
    if (val) return val;
    await new Promise(r => setTimeout(r, 60));
  }
  throw new Error('Timeout waiting for: ' + expr);
}

ws.addEventListener('open', async () => {
  try {
    await send('Runtime.enable');
    await waitFor('document.readyState === "complete" && !!document.getElementById("stock-chart-drawer")');

    // 1. Expand constituent panel and click 000001 row
    await evalJs(`(() => {
      const btn = document.querySelector('#sector-capital-monitor .cap-expand-btn');
      if (!btn) throw new Error('missing expand btn');
      btn.click();
    })()`);
    await waitFor('!!document.querySelector("tr.cap-stock-row[data-stock-code=\\"000001\\"]")');

    await evalJs(`document.querySelector('tr.cap-stock-row[data-stock-code="000001"]').click()`);
    await waitFor('!document.getElementById("stock-chart-drawer").hidden && document.getElementById("stock-chart-drawer").dataset.actualBars === "60"');

    const step1 = await evalJs(`(() => {
      const d = document.getElementById('stock-chart-drawer');
      const c = document.getElementById('stock-chart-canvas');
      const ctx = c.getContext('2d');
      const img = ctx.getImageData(0, 0, c.width, c.height).data;
      let nonWhite = 0;
      for (let i = 0; i < img.length; i += 40) {
        if (img[i] < 250 || img[i+1] < 250 || img[i+2] < 250) nonWhite++;
      }
      return {
        code: d.dataset.stockCode,
        win: d.dataset.window,
        adj: d.dataset.adjust,
        actual: d.dataset.actualBars,
        total: d.dataset.totalBars,
        insuff: d.dataset.historyInsufficient,
        qs: d.dataset.qfqStatus,
        ma60: d.dataset.ma60ValidCount,
        nonWhite,
        readout: document.getElementById('kchart-readout').textContent,
      };
    })()`);

    // 2. Switch 60 -> 120 days on 180-bar stock
    await evalJs(`document.querySelector('#stock-chart-drawer [data-chart-window="120"]').click()`);
    await waitFor('document.getElementById("stock-chart-drawer").dataset.actualBars === "120"');
    const step2 = await evalJs(`(() => {
      const d = document.getElementById('stock-chart-drawer');
      return { win: d.dataset.window, actual: d.dataset.actualBars, ma60: d.dataset.ma60ValidCount, insuff: d.dataset.historyInsufficient };
    })()`);

    // 3. Click 85-bar stock (000004) in 120-day mode -> insufficient history label
    await evalJs(`document.querySelector('tr.cap-stock-row[data-stock-code="000004"]').click()`);
    await waitFor('document.getElementById("stock-chart-drawer").dataset.stockCode === "000004"');
    const step3 = await evalJs(`(() => {
      const d = document.getElementById('stock-chart-drawer');
      return {
        code: d.dataset.stockCode,
        actual: d.dataset.actualBars,
        total: d.dataset.totalBars,
        insuff: d.dataset.historyInsufficient,
        badges: document.getElementById('kchart-badges').textContent,
      };
    })()`);

    // 4. Click ex-rights dividend stock (000002) and toggle QFQ -> Raw -> QFQ
    await evalJs(`document.querySelector('tr.cap-stock-row[data-stock-code="000002"]').click()`);
    await waitFor('document.getElementById("stock-chart-drawer").dataset.stockCode === "000002"');
    const step4Qfq = await evalJs(`(() => {
      const d = document.getElementById('stock-chart-drawer');
      return {
        qs: d.dataset.qfqStatus,
        adj: d.dataset.adjust,
        badges: document.getElementById('kchart-badges').textContent,
        foot: document.getElementById('kchart-foot').textContent,
      };
    })()`);
    await evalJs(`document.querySelector('#stock-chart-drawer [data-chart-adjust="raw"]').click()`);
    await waitFor('document.getElementById("stock-chart-drawer").dataset.adjust === "raw"');
    const step4Raw = await evalJs(`(() => {
      const d = document.getElementById('stock-chart-drawer');
      return {
        adj: d.dataset.adjust,
        badges: document.getElementById('kchart-badges').textContent,
      };
    })()`);
    await evalJs(`document.querySelector('#stock-chart-drawer [data-chart-adjust="qfq"]').click()`);

    // 5. Toggle MA60 off and verify readout drops MA60
    await evalJs(`document.querySelector('#stock-chart-drawer [data-chart-ma="60"]').click()`);
    const step5 = await evalJs(`({
      ma60Active: document.querySelector('#stock-chart-drawer [data-chart-ma="60"]').classList.contains('active'),
      readout: document.getElementById('kchart-readout').textContent,
    })`);

    // 6. Prev/Next navigation
    await evalJs(`document.getElementById('kchart-next').click()`);
    await waitFor('document.getElementById("stock-chart-drawer").dataset.stockCode !== "000002"');
    const step6Next = await evalJs(`document.getElementById('stock-chart-drawer').dataset.stockCode`);

    // 7. Close via Escape, then reopen via sector leader chip button
    await evalJs(`document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))`);
    await waitFor('document.getElementById("stock-chart-drawer").hidden === true');
    const step7Expected = await evalJs(`(() => {
      const btn = document.querySelector('#sector-capital-monitor .cap-leader-btn[data-stock-code="000001"]')
        || document.querySelector('#sector-capital-monitor .cap-leader-btn');
      if (!btn) throw new Error('missing cap-leader-btn');
      const code = btn.dataset.stockCode;
      btn.click();
      return code;
    })()`);
    await waitFor('!document.getElementById("stock-chart-drawer").hidden');
    const step7Leader = await evalJs(`document.getElementById('stock-chart-drawer').dataset.stockCode`);

    console.log(JSON.stringify({
      step1, step2, step3, step4Qfq, step4Raw, step5, step6Next, step7Expected, step7Leader,
      consoleErrors, exceptions,
    }));
    ws.close();
    process.exit(0);
  } catch (err) {
    console.error('CDP_FAIL:', err.stack || err.message);
    ws.close();
    process.exit(1);
  }
});
""",
            encoding="utf-8",
        )
        run_res = subprocess.run(
            [node, str(cdp_script), target_ws],
            capture_output=True,
            text=True,
            timeout=25,
        )
        assert run_res.returncode == 0, f"CDP script failed:\nSTDOUT:{run_res.stdout}\nSTDERR:{run_res.stderr}"
        data = json.loads(run_res.stdout.strip())

        assert data["consoleErrors"] == [], f"Console errors: {data['consoleErrors']}"
        assert data["exceptions"] == [], f"Uncaught exceptions: {data['exceptions']}"

        # Step 1: 60-day view on 180-bar stock
        s1 = data["step1"]
        assert s1["code"] == "000001"
        assert s1["win"] == "60"
        assert s1["adj"] == "qfq"
        assert s1["actual"] == "60"
        assert s1["total"] == "180"
        assert s1["insuff"] == "false"
        assert s1["qs"] == "v"
        assert s1["ma60"] == "60"
        assert s1["nonWhite"] > 200
        assert "MA60" in s1["readout"]

        # Step 2: 120-day view on 180-bar stock has full 120 MA60 points
        s2 = data["step2"]
        assert s2["win"] == "120"
        assert s2["actual"] == "120"
        assert s2["ma60"] == "120"
        assert s2["insuff"] == "false"

        # Step 3: 85-bar stock in 120-day view explicitly marks insufficient history
        s3 = data["step3"]
        assert s3["code"] == "000004"
        assert s3["actual"] == "85"
        assert s3["insuff"] == "true"
        assert "实际 85 日（请求 120 日 · 历史不足）" in s3["badges"]

        # Step 4: Ex-rights dividend stock toggles QFQ <-> Raw cleanly
        assert data["step4Qfq"]["qs"] == "vx"
        assert "除权" in data["step4Qfq"]["badges"]
        assert "除权日" in data["step4Qfq"]["foot"]
        assert data["step4Raw"]["adj"] == "raw"
        assert "不复权" in data["step4Raw"]["badges"]

        # Step 5: MA60 toggle off
        assert data["step5"]["ma60Active"] is False
        assert "MA60" not in data["step5"]["readout"]

        # Step 6: Next stock navigation
        assert data["step6Next"] in {"000001", "000003", "000004"}

        # Step 7: Leader chip re-opened drawer
        assert data["step7Expected"] == "000001"
        assert data["step7Leader"] == "000001"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
