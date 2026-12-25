"""Offline unit and integration tests for pure TDX market regime scoring & yesterday ZT feedback."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import json
from pathlib import Path
from typing import Any

import pytest

from sector_rotation.cli import main as cli_main
from sector_rotation.config import Config
from sector_rotation.services import rotation_runner
from sector_rotation.services.benchmark_sync import CORE_INDICES, sync_core_indices
from sector_rotation.services.calendar import SHANGHAI
from sector_rotation.services.data_validation import validate_market_regime_data
from sector_rotation.services.intraday_selection import (
    IntradayMarketSnapshot,
    compute_intraday_projection,
)
from sector_rotation.services.market_regime import (
    MODEL_FULL,
    MODEL_LIGHT,
    build_close_market_regime,
    build_intraday_market_regime,
    combine_market_regime,
    compute_breadth_score,
    compute_capital_score,
    compute_index_trend_score,
    compute_volume_score,
    compute_zt_emotion_score,
    compute_zt_feedback,
)
from sector_rotation.services.members_sync import (
    summarize_market_capital_quotes,
    sync_market_capital_snapshot,
)
from sector_rotation.services.rotation_report import render_report
from sector_rotation.services.scoring import SectorDaily, SectorSeries
from sector_rotation.storage.repository import SectorRepository


def _make_weekdays(start: date, count: int) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


# ---------------------------------------------------------------------------
# 1. Pure 5-factor calculation boundary tests
# ---------------------------------------------------------------------------


def test_index_trend_score_all_four_regimes_and_partial():
    days = _make_weekdays(date(2026, 10, 1), 30)
    target = days[-1]

    # 000001: steadily rising -> above MA20 & MA20 rising -> 100
    rising = [{"trade_date": d, "close": 3000.0 + i * 10.0} for i, d in enumerate(days)]
    # 000300: down for 24 days then jumps above MA20 -> above MA20 & MA20 falling -> 60
    rebound = [
        {"trade_date": d, "close": 4200.0 - i * 15.0 if i < 29 else 4100.0}
        for i, d in enumerate(days)
    ]
    # 399001: steadily rising then drops below MA20 on last day -> below MA20 & MA20 rising -> 40
    dip = [
        {"trade_date": d, "close": 10000.0 + i * 30.0 if i < 29 else 10100.0}
        for i, d in enumerate(days)
    ]

    res = compute_index_trend_score({"000001": rising, "000300": rebound, "399001": dip}, target)
    by_code = {d["index_code"]: d for d in res["details"]}
    assert by_code["000001"]["score"] == 100.0
    assert by_code["000300"]["score"] == 60.0
    assert by_code["399001"]["score"] == 40.0
    assert res["score"] == round((100.0 + 60.0 + 40.0) / 3.0, 1)
    assert res["data_status"] == "complete"

    # All falling below falling MA20 -> 0
    bear = [{"trade_date": d, "close": 5000.0 - i * 20.0} for i, d in enumerate(days)]
    res_bear = compute_index_trend_score({"000001": bear, "000300": bear, "399001": bear}, target)
    assert res_bear["score"] == 0.0

    # Insufficient bars (<20) -> partial fallback 50.0
    short = [{"trade_date": d, "close": 3500.0} for d in days[-10:]]
    res_short = compute_index_trend_score({"000001": short, "000300": short, "399001": short}, target)
    assert res_short["score"] == 50.0
    assert res_short["data_status"] == "partial"


def test_volume_score_baseline_hs_comparison_and_short_history_guard():
    # 2026-12-10 verified reference: 16786.55 / 16518.43 -> 52.4
    vol = compute_volume_score(
        16786.55,
        [16518.43] * 20,
        hs_today_yi=16672.76,
        hs_prev20_yi=[16391.10] * 20,
    )
    assert vol["data_status"] == "complete"
    assert vol["score"] == 52.4
    assert vol["hs_score"] == 52.6

    # < 5 history days -> partial 50.0 protection
    short = compute_volume_score(20000.0, [15000.0] * 4, min_history_days=5)
    assert short["data_status"] == "partial"
    assert short["score"] == 50.0


def test_breadth_score_active_vs_ex_flat_and_suspended():
    # 2026-12-10 verified reference: 4673 up / 787 down / 123 flat / 4 suspended; HY 117/128
    brd = compute_breadth_score(4673, 787, 123, 4, 117, 128)
    assert brd["total_stocks"] == 5587
    assert brd["active_stocks"] == 5583
    assert brd["suspended_stocks"] == 4
    assert brd["score"] == 86.0
    assert brd["legacy_score_ex_flat"] == 87.3
    assert brd["data_status"] == "complete"


def test_zt_emotion_tdx_v1_vs_legacy_and_dt_penalty():
    fb = {
        "valid_count": 53,
        "positive_ratio": 33 / 53,
        "median_pct": 2.29,
    }
    zt = compute_zt_emotion_score(
        today_zt_nonst=61,
        prev20_zt_nonst=[84, 85] * 10,  # avg = 84.5
        max_streak=4,
        streak_count=13,
        today_dt_nonst=1,
        feedback=fb,
        mode="tdx_v1",
        today_zt_all=67,
        today_dt_all=9,
    )
    assert zt["legacy_score"] == 24.8
    assert zt["tdx_v1_score"] > zt["legacy_score"]
    assert zt["score"] == zt["tdx_v1_score"]
    assert zt["sub_scores"]["dt_penalty"] == 0.0

    # High DT count (>3) triggers dt_penalty and lowers relay_score
    zt_crash = compute_zt_emotion_score(
        today_zt_nonst=61,
        prev20_zt_nonst=[84, 85] * 10,
        max_streak=4,
        streak_count=13,
        today_dt_nonst=23,  # (23-3)*2 = 40 penalty
        feedback=fb,
        mode="tdx_v1",
    )
    assert zt_crash["sub_scores"]["dt_penalty"] == 40.0
    assert zt_crash["sub_scores"]["relay_score"] < zt["sub_scores"]["relay_score"]
    assert zt_crash["score"] < zt["score"]

    # Explicit legacy mode selects legacy_score
    zt_leg = compute_zt_emotion_score(
        today_zt_nonst=61,
        prev20_zt_nonst=[84, 85] * 10,
        max_streak=4,
        streak_count=13,
        today_dt_nonst=1,
        feedback=fb,
        mode="legacy",
    )
    assert zt_leg["score"] == 24.8


def test_capital_score_clamping_and_missing_never_fills_50():
    assert compute_capital_score(239.83)["score"] == 64.4
    assert compute_capital_score(5000.0)["score"] == 100.0
    assert compute_capital_score(-5000.0)["score"] == 0.0

    missing = compute_capital_score(None)
    assert missing["score"] is None
    assert missing["data_status"] == "missing"


def test_combine_strict_full_vs_light_model_isolation():
    cfg = Config()
    idx = {"score": 60.0, "data_status": "complete"}
    vol = {"score": 52.4, "data_status": "complete"}
    brd = {"score": 86.0, "data_status": "complete"}
    zt = {"score": 52.5, "data_status": "complete"}
    cap_ok = compute_capital_score(239.83)
    cap_missing = compute_capital_score(None)
    fb = compute_zt_feedback([])

    full = combine_market_regime(
        index_trend=idx,
        volume=vol,
        breadth=brd,
        zt_emotion=zt,
        capital=cap_ok,
        zt_feedback=fb,
        trade_date=date(2026, 12, 10),
        report_status="close",
        config=cfg,
    )
    assert full["model_version"] == MODEL_FULL
    assert full["weight_denominator"] == 1.0
    assert full["scores"]["capital"] == 64.4

    light = combine_market_regime(
        index_trend=idx,
        volume=vol,
        breadth=brd,
        zt_emotion=zt,
        capital=cap_missing,
        zt_feedback=fb,
        trade_date=date(2026, 12, 10),
        report_status="close",
        config=cfg,
    )
    assert light["model_version"] == MODEL_LIGHT
    assert light["weight_denominator"] == 0.9
    assert light["scores"]["capital"] is None
    assert light["effective_weights"]["capital"] == 0.0
    expected_light = round((60.0 * 0.25 + 52.4 * 0.20 + 86.0 * 0.25 + 52.5 * 0.20) / 0.90, 1)
    assert light["total_score"] == expected_light


# ---------------------------------------------------------------------------
# 2. Yesterday non-ST ZT feedback completeness (no survivorship dropping)
# ---------------------------------------------------------------------------


def test_zt_feedback_preserves_down_limit_down_suspended_and_missing():
    rows = [
        {"stock_code": "000001", "stock_name": "晋级A", "today_pct_change": 0.10, "today_is_limit_up": True, "today_is_limit_down": False, "today_is_suspended": False, "today_close": 11.0},
        {"stock_code": "000002", "stock_name": "小涨B", "today_pct_change": 0.03, "today_is_limit_up": False, "today_is_limit_down": False, "today_is_suspended": False, "today_close": 10.3},
        {"stock_code": "000003", "stock_name": "核按钮C", "today_pct_change": -0.10, "today_is_limit_up": False, "today_is_limit_down": True, "today_is_suspended": False, "today_close": 9.0},
        {"stock_code": "000004", "stock_name": "停牌D", "today_pct_change": 0.0, "today_is_limit_up": False, "today_is_limit_down": False, "today_is_suspended": True, "today_close": 10.0},
        {"stock_code": "000005", "stock_name": "缺价E", "today_pct_change": None, "today_is_limit_up": False, "today_is_limit_down": False, "today_is_suspended": False, "today_close": None},
    ]
    fb = compute_zt_feedback(rows, prev_trade_date=date(2026, 12, 9), trade_date=date(2026, 12, 10))
    assert fb["prev_zt_count"] == 5
    assert fb["valid_count"] == 3
    assert fb["suspended_count"] == 1
    assert fb["missing_count"] == 1
    assert fb["positive_count"] == 2
    assert fb["positive_ratio"] == round(2 / 3, 4)
    assert fb["median_pct"] == 3.0
    assert fb["promoted_count"] == 1
    assert fb["limit_down_count"] == 1
    assert fb["worst"]["stock_code"] == "000003"
    assert fb["best"]["stock_code"] == "000001"


# ---------------------------------------------------------------------------
# 3. DuckDB PIT isolation, core index sync, capital sync & intraday zero-mutation
# ---------------------------------------------------------------------------


def _seed_regime_db(
    db_path: Path,
    days: list[date],
    *,
    include_capital_on: set[date] | None = None,
    all_a_amount_override: dict[date, float] | None = None,
    skip_index_on_last_day: bool = False,
) -> SectorRepository:
    repo = SectorRepository(db_path, read_only=False)
    include_capital_on = include_capital_on or set()
    all_a_amount_override = all_a_amount_override or {}

    index_rows = []
    stock_rows = []
    sector_rows = []

    for day_idx, d in enumerate(days):
        avail = datetime(d.year, d.month, d.day, 16, 0, tzinfo=SHANGHAI)
        is_last = day_idx == len(days) - 1

        if not (skip_index_on_last_day and is_last):
            for mkt, code, name in CORE_INDICES:
                base_c = 3500.0 + day_idx * 5.0
                amt = all_a_amount_override.get(d, 1_650_000_000_000.0) if code == "880003" else 800_000_000_000.0
                index_rows.append({
                    "source": "tdx",
                    "index_code": code,
                    "trade_date": d,
                    "index_name": name,
                    "market": mkt,
                    "open": base_c - 2.0,
                    "high": base_c + 5.0,
                    "low": base_c - 5.0,
                    "close": base_c,
                    "pct_change": 0.5,
                    "volume": 1000000.0,
                    "amount": amt,
                    "fetched_at": avail,
                    "available_at": avail,
                    "status": "final",
                })

        # 10 synthetic stocks per day matching total turnover ~1.65T (each 165B)
        for s_idx in range(10):
            code = f"0000{s_idx:02d}"
            is_st = s_idx == 9
            name = f"*ST样本{s_idx}" if is_st else f"样本股{s_idx}"
            # Make stocks 0..7 up, 8 down, 9 flat; stock 0 & 1 limit-up on last 2 days
            is_zt = s_idx in (0, 1) and day_idx >= len(days) - 2
            is_dt = s_idx == 8 and is_last
            pct = 0.10 if is_zt else (-0.10 if is_dt else (0.03 if s_idx < 7 else (-0.02 if s_idx == 7 else 0.0)))
            stock_rows.append({
                "source": "tdx",
                "stock_code": code,
                "stock_name": name,
                "market": 0,
                "trade_date": d,
                "open": 10.0,
                "high": 11.0,
                "low": 9.0,
                "close": round(10.0 * (1.0 + pct), 2),
                "pre_close": 10.0,
                "volume": 1000.0,
                "amount": 165_000_000_000.0,
                "pct_change": pct,
                "is_st": is_st,
                "is_suspended": False,
                "is_limit_up": is_zt,
                "is_limit_down": is_dt,
                "fetched_at": avail,
                "available_at": avail,
                "status": "final",
            })

        # 4 HY sectors (3 up, 1 down)
        for h_idx in range(4):
            h_pct = 1.5 if h_idx < 3 else -0.8
            sector_rows.append({
                "source": "tdx",
                "sector_type": "industry",
                "sector_id": f"8801{h_idx:02d}",
                "sector_name": f"行业{h_idx}",
                "trade_date": d,
                "open": 100.0,
                "high": 102.0,
                "low": 99.0,
                "close": 100.0 + day_idx + (0.5 if h_idx < 3 else -0.5),
                "pct_change": h_pct,
                "volume": 1000.0,
                "amount": 10000.0,
                "fetched_at": avail,
                "available_at": avail,
                "status": "final",
                "expected_count": 4,
                "universe_status": "complete",
            })

        if d in include_capital_on:
            repo.upsert_market_capital_daily({
                "source": "tdx",
                "trade_date": d,
                "main_net_amount": 20_000_000_000.0,  # +200亿
                "main_buy_net_amount": 10_000_000_000.0,
                "total_amount": 1_650_000_000_000.0,
                "covered_stocks": 10,
                "non_zero_stocks": 9,
                "server_update_date": d,
                "server_update_time": "15:30:00",
                "fetched_at": avail,
                "available_at": avail,
                "status": "final",
            })

    repo.upsert_index_daily(index_rows)
    repo.upsert_stock_daily(stock_rows)
    repo.db.executemany(
        """INSERT INTO sector_daily
           (source, sector_type, sector_id, trade_date, sector_name,
            open, high, low, close, pct_change, pct_method, volume, amount,
            fetched_at, available_at, status)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        [
            [
                r["source"], r["sector_type"], r["sector_id"], r["trade_date"],
                r["sector_name"], r["open"], r["high"], r["low"], r["close"],
                r["pct_change"], "close_to_close", r["volume"], r["amount"],
                r["fetched_at"], r["available_at"], r["status"],
            ]
            for r in sector_rows
        ],
    )
    return repo


def test_close_regime_pit_isolation_model_version_and_cli(tmp_path: Path, monkeypatch, capsys):
    days = _make_weekdays(date(2026, 10, 12), 28)
    prev_day = days[-2]
    target = days[-1]
    db_path = tmp_path / "regime.duckdb"
    repo = _seed_regime_db(db_path, days, include_capital_on={target})

    try:
        # 1. History day without capital snapshot -> strictly light_v1, never fills 50.0
        prev_known = datetime(prev_day.year, prev_day.month, prev_day.day, 16, 5, tzinfo=SHANGHAI)
        prev_res = build_close_market_regime(
            repo, prev_day, trading_days=days, known_at=prev_known, persist=True
        )
        assert prev_res["model_version"] == MODEL_LIGHT
        assert prev_res["scores"]["capital"] is None
        assert prev_res["weight_denominator"] == 0.9

        # 2. Target day with capital snapshot -> full_v1; delta vs prev_day is None because model_version differs!
        target_known = datetime(target.year, target.month, target.day, 16, 5, tzinfo=SHANGHAI)
        curr_res = build_close_market_regime(
            repo, target, trading_days=days, known_at=target_known, persist=True
        )
        assert curr_res["model_version"] == MODEL_FULL
        assert curr_res["scores"]["capital"] == 62.0  # 50 + 200 * 0.06
        assert curr_res["prev_close_delta"] is None  # light_v1 vs full_v1 never mixed!
        assert curr_res["zt_feedback"]["prev_zt_count"] == 2
        assert curr_res["zt_feedback"]["promoted_count"] == 2
        assert curr_res["validation_check"]["status"] == "pass"

        # 3. PIT cutoff strictly before 16:00 on target_date does NOT see target_date's 16:00 bars!
        pre_close_cutoff = datetime(target.year, target.month, target.day, 15, 30, tzinfo=SHANGHAI)
        pit_res = build_close_market_regime(
            repo, target, trading_days=days, known_at=pre_close_cutoff, persist=False
        )
        assert pit_res["validation_check"]["status"] == "block"
        assert pit_res["model_version"] == MODEL_LIGHT
    finally:
        repo.close()

    # 4. CLI `regime --date ... --db ... --json` works cleanly
    cli_main([
        "regime",
        "--date",
        target.isoformat(),
        "--db",
        str(db_path),
        "--known-at",
        datetime(target.year, target.month, target.day, 16, 10, tzinfo=SHANGHAI).isoformat(),
        "--json",
    ])
    out = json.loads(capsys.readouterr().out)
    assert out["trade_date"] == target.isoformat()
    assert out["model_version"] == MODEL_FULL
    assert out["total_score"] == curr_res["total_score"]


def test_sync_core_indices_and_capital_snapshot_validation(tmp_path: Path):
    days = _make_weekdays(date(2026, 11, 2), 10)
    target = days[-1]
    now = datetime(target.year, target.month, target.day, 16, 10, tzinfo=SHANGHAI)

    class FakeTdxClient:
        def __init__(self):
            self.calls = []

        def get_stock_kline(self, market, code, period=None, count=120, adjust=None):
            self.calls.append((market, code))
            return [
                {
                    "datetime": f"{d.isoformat()} 15:00:00",
                    "open": 100.0 + i,
                    "high": 105.0 + i,
                    "low": 98.0 + i,
                    "close": 102.0 + i,
                    "vol": 1000.0,
                    "amount": 1_500_000_000_000.0,
                }
                for i, d in enumerate(days)
            ]

        def get_stock_quotes_list(self, category, count=6500, fields=None):
            return [
                {
                    "code": f"0000{i:02d}",
                    "pre_close": 10.0,
                    "amount": 1e8,
                    "main_net_amount": 5e8 if i < 9 else 0.0,
                    "main_buy_net_amount": 2e8,
                    "server_update_date": int(target.strftime("%Y%m%d")),
                    "server_update_time": 153333,
                }
                for i in range(10)
            ]

    db_path = tmp_path / "sync.duckdb"
    bench_csv = tmp_path / "benchmark_csi300.csv"
    fake = FakeTdxClient()
    res = sync_core_indices(bench_csv, db_path=db_path, now=now, client=fake)
    assert bench_csv.is_file()
    assert len(fake.calls) == 5
    assert res["index_rows_written"] == 50

    repo = SectorRepository(db_path, read_only=False)
    try:
        latest = repo.latest_index_dates("tdx", [c for _, c, _ in CORE_INDICES], as_of=now)
        assert all(latest.get(c) == target for _, c, _ in CORE_INDICES)

        # Matching date -> writes market_capital_daily
        cap_ok = sync_market_capital_snapshot(repo, trade_date=target, now=now, client=fake)
        assert cap_ok["written"] is True
        assert cap_ok["main_net_amount_yi"] == 45.0

        # Mismatched server_update_date -> refuses write!
        next_day = target + timedelta(days=1)
        next_now = datetime(next_day.year, next_day.month, next_day.day, 16, 10, tzinfo=SHANGHAI)
        cap_bad = sync_market_capital_snapshot(repo, trade_date=next_day, now=next_now, client=fake)
        assert cap_bad["written"] is False
        assert cap_bad["reason"] == "server_update_date_mismatch"
        assert repo.market_capital_on_date("tdx", next_day, as_of=next_now) is None
    finally:
        repo.close()


def test_intraday_regime_no_discrete_extrapolation_and_zero_db_mutation(tmp_path: Path):
    days = _make_weekdays(date(2026, 10, 12), 29)
    close_day = days[-2]
    intraday_day = days[-1]
    db_path = tmp_path / "intraday.duckdb"
    repo = _seed_regime_db(db_path, days[:-1], include_capital_on={close_day})

    try:
        close_known = datetime(close_day.year, close_day.month, close_day.day, 16, 10, tzinfo=SHANGHAI)
        close_anchor = build_close_market_regime(
            repo, close_day, trading_days=days[:-1], known_at=close_known, persist=True
        )
        # Snapshot DB row counts before intraday call
        idx_before = repo.db.execute("SELECT COUNT(*) FROM index_daily").fetchone()[0]
        cap_before = repo.db.execute("SELECT COUNT(*) FROM market_capital_daily").fetchone()[0]
        reg_before = repo.db.execute("SELECT COUNT(*) FROM market_regime_daily").fetchone()[0]

        # Midday 10:30 (60 elapsed minutes -> projection_factor = 4.0)
        midday = datetime(intraday_day.year, intraday_day.month, intraday_day.day, 10, 30, tzinfo=SHANGHAI)
        projection = compute_intraday_projection(midday)
        assert projection.projection_factor == pytest.approx(4.0, abs=1e-3)

        live_quotes = tuple(
            {
                "code": f"0000{i:02d}",
                "name": f"样本股{i}",
                "market": 0,
                "open": 10.0,
                "high": 11.0 if i == 0 else 10.5,
                "low": 9.8,
                "close": 11.0 if i == 0 else (10.3 if i < 6 else 9.7),
                "pre_close": 10.0,
                "vol": 500.0,
                "amount": 50_000_000_000.0,  # 10 stocks -> 500B raw -> 2000B projected
                "main_net_amount": 5_000_000_000.0 if i < 9 else 0.0,  # +450亿 raw -> +1800亿 projected
                "server_update_date": int(intraday_day.strftime("%Y%m%d")),
                "server_update_time": 103000,
            }
            for i in range(10)
        )
        live_idx_bars = {
            code: (
                {
                    "datetime": f"{intraday_day.isoformat()} 10:30:00",
                    "close": 3700.0,
                    "amount": 500_000_000_000.0 if code == "880003" else 250_000_000_000.0,
                },
            )
            for _, code, _ in CORE_INDICES
        }
        snapshot = IntradayMarketSnapshot(
            quote_time=midday,
            stock_quotes=live_quotes,
            benchmark_close=3700.0,
            benchmark_date=intraday_day,
            index_bars=live_idx_bars,
            capital_summary=summarize_market_capital_quotes(live_quotes),
        )
        hy_series = [
            SectorSeries(
                "tdx",
                "industry",
                f"8801{i:02d}",
                f"行业{i}",
                (
                    SectorDaily(close_day, 100.0, 1000.0, 0.5),
                    SectorDaily(intraday_day, 102.0 if i < 3 else 99.0, 500.0, 2.0 if i < 3 else -1.0),
                ),
            )
            for i in range(4)
        ]

        intra = build_intraday_market_regime(
            repo,
            snapshot,
            hy_series,
            target_date=intraday_day,
            trading_days=days,
            projection=projection,
            close_anchor=close_anchor,
            known_at=midday,
        )

        # Discrete counts MUST NOT be extrapolated (10 stocks total: 6 up, 4 down, 1 ZT)
        assert intra["intraday_meta"]["discrete_counts_extrapolated"] is False
        assert intra["components"]["breadth"]["up_count"] == 6
        assert intra["components"]["breadth"]["down_count"] == 4
        assert intra["components"]["zt_emotion"]["today_zt_nonst"] == 1
        assert intra["components"]["zt_emotion"]["max_streak"] == 3  # 2-day streak + today ZT

        # Flow metrics ARE projected by 4.0x
        assert intra["components"]["volume"]["raw_today_yi"] == 5000.0
        assert intra["components"]["volume"]["today_yi"] == 20000.0
        assert intra["components"]["capital"]["raw_main_net_yi"] == 450.0
        assert intra["components"]["capital"]["main_net_yi"] == 1800.0

        # Close baseline attached for dual-tab switching
        assert intra["close_baseline"]["trade_date"] == close_day.isoformat()

        # Zero DB mutation invariant
        assert repo.db.execute("SELECT COUNT(*) FROM index_daily").fetchone()[0] == idx_before
        assert repo.db.execute("SELECT COUNT(*) FROM market_capital_daily").fetchone()[0] == cap_before
        assert repo.db.execute("SELECT COUNT(*) FROM market_regime_daily").fetchone()[0] == reg_before
    finally:
        repo.close()


# ---------------------------------------------------------------------------
# 4. Data validation gate (block / warn / fallback) & HTML rendering
# ---------------------------------------------------------------------------


def test_market_regime_validation_gates_block_and_warn():
    target = date(2026, 12, 10)
    prev = date(2026, 12, 9)
    full_dates = {c: target for _, c, _ in CORE_INDICES}

    # All aligned, <2% diff, valid capital -> pass
    ok = validate_market_regime_data(
        target_date=target,
        report_status="close",
        core_index_latest_dates=full_dates,
        index_all_a_amount=16786.5e8,
        stock_sum_amount=16786.0e8,
        capital_snapshot_date=target,
        capital_coverage_ratio=0.92,
        capital_present=True,
    )
    assert ok["status"] == "pass"
    assert ok["metrics"]["capital_valid"] is True

    # Lagging core index on close -> block
    lagging = dict(full_dates)
    lagging["880003"] = prev
    blk_idx = validate_market_regime_data(
        target_date=target,
        report_status="close",
        core_index_latest_dates=lagging,
        index_all_a_amount=16786.5e8,
        stock_sum_amount=16786.0e8,
    )
    assert blk_idx["status"] == "block"

    # Turnover cross-check >10% -> block; 2-10% -> warn
    blk_amt = validate_market_regime_data(
        target_date=target,
        report_status="close",
        core_index_latest_dates=full_dates,
        index_all_a_amount=16000e8,
        stock_sum_amount=12000e8,
    )
    assert blk_amt["status"] == "block"

    warn_amt = validate_market_regime_data(
        target_date=target,
        report_status="close",
        core_index_latest_dates=full_dates,
        index_all_a_amount=16500e8,
        stock_sum_amount=15900e8,
    )
    assert warn_amt["status"] == "warn"

    # Capital date mismatch -> warn & capital_valid=False (triggers light_v1)
    warn_cap = validate_market_regime_data(
        target_date=target,
        report_status="close",
        core_index_latest_dates=full_dates,
        index_all_a_amount=16786.5e8,
        stock_sum_amount=16786.0e8,
        capital_snapshot_date=prev,
        capital_coverage_ratio=0.95,
        capital_present=True,
    )
    assert warn_cap["status"] == "warn"
    assert warn_cap["metrics"]["capital_valid"] is False


def test_rotation_runner_blocks_on_lagging_core_index_and_preserves_old_report(tmp_path: Path):
    days = _make_weekdays(date(2026, 10, 12), 28)
    target = days[-1]
    now = datetime(target.year, target.month, target.day, 16, 15, tzinfo=SHANGHAI)
    db_path = tmp_path / "gate.duckdb"
    # Seed DB with index_daily missing on target (lagging by 1 day) -> must BLOCK!
    repo = _seed_regime_db(db_path, days, skip_index_on_last_day=True)
    repo.close()

    output = tmp_path / "reports" / "latest.html"
    metadata = tmp_path / "reports" / "latest.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    old_html = b"<html>OLD-GOOD-REPORT</html>"
    output.write_bytes(old_html)
    import hashlib
    metadata.write_text(
        json.dumps({
            "schema_version": rotation_runner.REPORT_CACHE_SCHEMA_VERSION,
            "report_status": "close",
            "target_date": days[-2].isoformat(),
            "finished_at": datetime(days[-2].year, days[-2].month, days[-2].day, 16, 10, tzinfo=SHANGHAI).isoformat(),
            "report_sha256": hashlib.sha256(old_html).hexdigest(),
        }),
        encoding="utf-8",
    )

    def fake_probe(probe_dir: Path, types, bars=65):
        raw_dir = probe_dir / "raw"
        raw_dir.mkdir(parents=True, exist_ok=True)
        for t in ("GN", "HY"):
            (raw_dir / f"catalog_{t}.json").write_text(
                json.dumps([{"code": f"{t}1", "name": f"{t}板块1"}]), encoding="utf-8"
            )
            (raw_dir / f"bars_{t}_{t}1.json").write_text(
                json.dumps([{"datetime": d.isoformat(), "close": 100.0 + i, "amount": 1000.0} for i, d in enumerate(days)]),
                encoding="utf-8",
            )
        return {
            "started_at": now.isoformat(),
            "finished_at": now.isoformat(),
            "types": {
                t: {
                    "catalog_count": 1,
                    "duplicate_codes": [],
                    "requested": 1,
                    "successful": 1,
                    "failed": 0,
                    "coverage": 1.0,
                    "bars_with_duplicate_dates": 0,
                    "bars_with_invalid_ohlc": 0,
                    "bars_with_missing_prices": 0,
                }
                for t in ("GN", "HY")
            },
        }

    res = rotation_runner.run(
        output,
        metadata,
        tmp_path / "data_root",
        now=now,
        calendar=days,
        probe_fn=fake_probe,
        db_path=db_path,
        enforce_catalog_floor=False,
    )
    assert res["action"] == "failed"
    assert "数据体检阻断发布" in res["message"]
    assert "已保留上一份有效报告" in res["message"]
    assert output.read_bytes() == old_html


def test_render_report_market_regime_close_intraday_and_weak_selection_gate():
    days = _make_weekdays(date(2026, 12, 4), 5)
    rankings = {
        t: {d: [{"sector_id": f"{t}1", "sector_name": f"{t}领涨", "pct_change": 2.5}] for d in days}
        for t in ("GN", "HY")
    }
    coverage = {t: {d: (1, 1) for d in days} for t in ("GN", "HY")}
    now = datetime(days[-1].year, days[-1].month, days[-1].day, 16, 10, tzinfo=SHANGHAI)

    close_regime = combine_market_regime(
        index_trend={"score": 40.0, "data_status": "complete", "details": [{"index_code": "000001", "index_name": "上证指数", "close": 3400.0, "ma20": 3500.0, "above_ma20": False, "ma20_rising": True, "score": 40.0}]},
        volume=compute_volume_score(12000.0, [16000.0] * 20),
        breadth=compute_breadth_score(1200, 4000, 100, 5, 20, 128),
        zt_emotion=compute_zt_emotion_score(25, [70] * 20, 2, 3, 15, {"valid_count": 30, "positive_ratio": 0.3, "median_pct": -2.5}),
        capital=compute_capital_score(-350.0, covered_stocks=5500, non_zero_stocks=5200, server_update_date=days[-1], server_update_time="15:30:00"),
        zt_feedback={"prev_trade_date": days[-2].isoformat(), "prev_zt_count": 30, "valid_count": 30, "median_pct": -2.5, "mean_pct": -2.1, "positive_ratio": 0.3, "promoted_count": 3, "limit_down_count": 5, "suspended_count": 0, "missing_count": 0},
        trade_date=days[-1],
        report_status="close",
    )
    assert close_regime["regime_label"] == "弱势"

    selection = {
        "schema_version": 1,
        "report_status": "close",
        "trade_date": days[-1].isoformat(),
        "pit_status": "pit_exact",
        "models": {"concept_model": "full_v1", "industry_model": "full_v1"},
        "summary": {"dedup_cluster_count": 1, "industry_leader_count": 1, "quadrant_counts": {"dual_resonance": 1}},
        "candidate_stocks": [],
        "market_regime_gate": {
            "trade_date": close_regime["trade_date"],
            "report_status": "close",
            "model_version": close_regime["model_version"],
            "total_score": close_regime["total_score"],
            "regime_label": close_regime["regime_label"],
            "advice": close_regime["advice"],
        },
    }

    html_close = render_report(
        days, rankings, coverage, generated_at=now, source_note="test",
        report_status="close", market_regime=close_regime, selection=selection,
    )
    assert 'id="market-regime"' in html_close
    assert "市场环境评分（研究观察）" in html_close
    assert "昨日涨停股今日反馈" in html_close
    assert "原始观测、双口径对照与数据核验明细" in html_close
    assert "市场环境弱势提示" in html_close
    # Regime card appears BEFORE the 5-day rotation tabs
    assert html_close.index('id="market-regime"') < html_close.index('<div class="tabs">')

    # Intraday dual-tab rendering
    intra_regime = dict(close_regime)
    intra_regime["report_status"] = "intraday"
    intra_regime["intraday_meta"] = {
        "quote_time": now.isoformat(),
        "elapsed_minutes": 90.0,
        "projection_factor": 2.6667,
        "raw_intraday_score": 55.0,
        "close_anchor_score": close_regime["total_score"],
        "close_anchor_date": days[-2].isoformat(),
        "blend_weight": 0.35,
        "early_open_warning": False,
    }
    intra_regime["close_baseline"] = close_regime
    html_intra = render_report(
        days, rankings, coverage, generated_at=now, source_note="test",
        report_status="intraday", market_regime=intra_regime,
    )
    assert 'data-model-target="rg-intraday"' in html_intra
    assert 'data-model-target="rg-close"' in html_intra
    assert "禁外推离散家数" in html_intra
