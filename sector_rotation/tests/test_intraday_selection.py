from datetime import date, datetime, timedelta
import json
import math
from pathlib import Path

from sector_rotation.config import Config
from sector_rotation.services import rotation_runner
from sector_rotation.services.calendar import SHANGHAI
from sector_rotation.services.intraday_selection import (
    EARLY_OPEN_WARNING_MESSAGE,
    IntradayMarketSnapshot,
    compute_intraday_projection,
)
from sector_rotation.services.rotation_report import render_report
from sector_rotation.services.stock_selector import resolve_selection_for_report
from sector_rotation.storage.repository import SectorRepository


def _make_trading_days(count: int, start: date = date(2026, 9, 1)) -> list[date]:
    days: list[date] = []
    curr = start
    while len(days) < count:
        if curr.weekday() < 5:
            days.append(curr)
        curr += timedelta(days=1)
    return days


def test_intraday_projection_factor_and_early_open_warning():
    # 09:35 -> 5m elapsed -> clamped to 15m -> 16.0x + early warning
    p_early = compute_intraday_projection(datetime(2026, 12, 8, 9, 35, tzinfo=SHANGHAI))
    assert math.isclose(p_early.elapsed_minutes, 5.0)
    assert math.isclose(p_early.effective_minutes, 15.0)
    assert math.isclose(p_early.projection_factor, 16.0)
    assert p_early.early_open_warning is True
    assert p_early.to_dict()["early_open_note"] == EARLY_OPEN_WARNING_MESSAGE

    # 09:45 -> 15m elapsed -> 16.0x, early warning ends at 09:45
    p_945 = compute_intraday_projection(datetime(2026, 12, 8, 9, 45, tzinfo=SHANGHAI))
    assert math.isclose(p_945.projection_factor, 16.0)
    assert p_945.early_open_warning is False

    # 10:00 -> 30m elapsed -> 8.0x
    p_1000 = compute_intraday_projection(datetime(2026, 12, 8, 10, 0, tzinfo=SHANGHAI))
    assert math.isclose(p_1000.elapsed_minutes, 30.0)
    assert math.isclose(p_1000.projection_factor, 8.0)

    # 12:00 lunch break -> 120m elapsed -> 2.0x
    p_noon = compute_intraday_projection(datetime(2026, 12, 8, 12, 0, tzinfo=SHANGHAI))
    assert math.isclose(p_noon.elapsed_minutes, 120.0)
    assert math.isclose(p_noon.projection_factor, 2.0)

    # 14:30 -> 210m elapsed -> 240/210
    p_1430 = compute_intraday_projection(datetime(2026, 12, 8, 14, 30, tzinfo=SHANGHAI))
    assert math.isclose(p_1430.elapsed_minutes, 210.0)
    assert math.isclose(p_1430.projection_factor, 240.0 / 210.0)


def test_intraday_dual_sector_selection_pill_tabs_and_zero_db_mutation(tmp_path: Path):
    days = _make_trading_days(70)
    close_day = days[-2]
    intraday_day = days[-1]

    # 1. Prepare benchmark CSV up to close_day only (verify intraday does not mutate it)
    bench_csv = tmp_path / "benchmark_csi300.csv"
    bench_lines = ["trade_date,close,available_at"]
    for idx, d in enumerate(days[:-1]):
        bench_lines.append(f"{d.isoformat()},{4000.0 + idx * 1.5:.4f},{d.isoformat()}T16:00:00+08:00")
    bench_csv.write_text("\n".join(bench_lines) + "\n", encoding="utf-8")
    bench_bytes_before = bench_csv.read_bytes()

    # 2. Seed DuckDB with T-1 (close_day) PIT members and 69 days of confirmed stock_daily
    db_path = tmp_path / "test_intraday.duckdb"
    repo = SectorRepository(db_path, read_only=False)
    try:
        avail_close = datetime(close_day.year, close_day.month, close_day.day, 16, 10, tzinfo=SHANGHAI)
        stock_specs = [
            # code, name, gn_id, hy_id, daily_growth, base_amt
            ("600001", "昨收龙头", "880501", "881101", 0.012, 5.0e8),
            ("600002", "盘中新晋龙", "880501", "881101", 0.008, 4.5e8),
            ("600003", "同簇跟涨股", "880501", "881101", 0.007, 4.0e8),
            ("000001", "弱势题材股", "880502", "881102", -0.003, 2.0e8),
            ("000002", "低流动小票", "880502", "881102", -0.002, 1.0e7),
        ]
        member_rows = []
        for code, name, gn_id, hy_id, _, _ in stock_specs:
            mkt = 1 if code.startswith("6") else 0
            member_rows.append({
                "source": "tdx", "sector_type": "concept", "sector_id": gn_id,
                "stock_code": code, "stock_name": name, "market": mkt,
                "trade_date": close_day, "observed_at": avail_close, "available_at": avail_close,
            })
            member_rows.append({
                "source": "tdx", "sector_type": "industry", "sector_id": hy_id,
                "stock_code": code, "stock_name": name, "market": mkt,
                "trade_date": close_day, "observed_at": avail_close, "available_at": avail_close,
            })
        repo.upsert_sector_members_snapshot(member_rows)

        stock_rows = []
        for code, name, _, _, growth, base_amt in stock_specs:
            mkt = 1 if code.startswith("6") else 0
            price = 20.0
            for idx, d in enumerate(days[:-1]):
                av = datetime(d.year, d.month, d.day, 16, 5, tzinfo=SHANGHAI)
                pre = price
                # Alternate slight pullback every 4th day with smaller volume so up_avg > down_avg
                if idx % 4 == 1 and growth > 0:
                    pct = -0.3
                    price = pre * (1.0 + pct / 100.0)
                    amt = base_amt * 0.6
                else:
                    pct = growth * 100.0
                    price = pre * (1.0 + growth)
                    amt = base_amt * (1.2 if idx >= len(days) - 6 else 1.0)
                # Make 600002 dip slightly on close_day so it wasn't strong enough or make 600002 newly surge intraday
                if code == "600002" and d == close_day:
                    price = pre * 0.995
                    pct = -0.5
                    amt = base_amt * 0.5
                stock_rows.append({
                    "source": "tdx", "stock_code": code, "trade_date": d,
                    "stock_name": name, "market": mkt,
                    "open": pre, "high": max(pre, price) * 1.01, "low": min(pre, price) * 0.99,
                    "close": price, "pre_close": pre, "pct_change": pct,
                    "volume": amt / price, "amount": amt,
                    "is_st": False, "is_suspended": False,
                    "is_limit_up": False, "is_limit_down": False,
                    "list_date": days[0], "fetched_at": av, "available_at": av, "status": "final",
                })
        repo.upsert_stock_daily(stock_rows)
        db_stock_count_before = repo.db.execute("SELECT COUNT(*) FROM stock_daily").fetchone()[0]
        db_max_date_before = repo.db.execute("SELECT MAX(trade_date) FROM stock_daily").fetchone()[0]
    finally:
        repo.close()

    # 3. Create raw probe directory containing GN/HY daily bars up through intraday_day
    # Note: on intraday_day (09:40 -> 10m elapsed -> projected 16x), raw intraday amount is 1/10th of full day!
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir(parents=True)
    (raw_dir / "catalog_GN.json").write_text(
        json.dumps([{"code": "880501", "name": "AI算力"}, {"code": "880502", "name": "传统题材"}]),
        encoding="utf-8",
    )
    (raw_dir / "catalog_HY.json").write_text(
        json.dumps([
            {"code": "881101", "name": "通信设备"},
            {"code": "881102", "name": "传统行业A"},
            {"code": "881103", "name": "传统行业B"},
            {"code": "881104", "name": "传统行业C"},
        ]),
        encoding="utf-8",
    )
    for btype, code, daily_ret, full_amt in (
        ("GN", "880501", 0.015, 2.0e10),
        ("GN", "880502", -0.003, 5.0e9),
        ("HY", "881101", 0.013, 3.0e10),
        ("HY", "881102", -0.002, 8.0e9),
        ("HY", "881103", -0.001, 7.0e9),
        ("HY", "881104", -0.004, 6.0e9),
    ):
        bars = []
        lvl = 1000.0
        for d in days:
            is_intra = d == intraday_day
            lvl = lvl * (1.0 + (daily_ret * 2.0 if (is_intra and code in ("880501", "881101")) else daily_ret))
            # Intraday raw amount is only 10% of full day (would fail vol_up/amount without 16x projection!)
            amt = full_amt * 0.10 if is_intra else full_amt
            bars.append({"datetime": d.isoformat(), "open": lvl * 0.99, "high": lvl * 1.01, "low": lvl * 0.98, "close": lvl, "amount": amt})
        (raw_dir / f"bars_{btype}_{code}.json").write_text(json.dumps(bars), encoding="utf-8")

    # 4. Build T-1 close selection first and save as close_selection_path
    close_known = datetime(close_day.year, close_day.month, close_day.day, 16, 30, tzinfo=SHANGHAI)
    cfg = Config(stock_rs_min_percentile=50.0, industry_top_ratio=0.30)
    close_payload = resolve_selection_for_report(
        raw_dir,
        days[:-1],
        as_of=close_day,
        report_status="close",
        db_path=db_path,
        benchmark_path=bench_csv,
        known_at=close_known,
        config=cfg,
    )
    assert close_payload["report_status"] == "close"
    close_sel_file = tmp_path / "latest-selection-close.json"
    close_sel_file.write_text(json.dumps(close_payload, ensure_ascii=False), encoding="utf-8")
    close_sel_bytes_before = close_sel_file.read_bytes()

    # 5. Fake intraday live snapshot at 09:40 (early open < 09:45 -> 16x projection + early warning!)
    early_now = datetime(intraday_day.year, intraday_day.month, intraday_day.day, 9, 40, tzinfo=SHANGHAI)
    # Retrieve T-1 closes from DB to build realistic live quotes (raw amount = 10% of daily -> projected 1.6x daily > 5d avg!)
    repo_ro = SectorRepository(db_path, read_only=True)
    try:
        last_closes = dict(
            repo_ro.db.execute(
                "SELECT stock_code, close FROM stock_daily WHERE trade_date = ?",
                [close_day],
            ).fetchall()
        )
    finally:
        repo_ro.close()

    def fake_intraday_fetcher(*, trade_date, benchmark_code="000300", benchmark_market=1, now=None):
        assert trade_date == intraday_day
        quotes = [
            {"market": 1, "code": "600001", "name": "昨收龙头", "pre_close": last_closes["600001"], "open": last_closes["600001"], "high": last_closes["600001"] * 1.05, "low": last_closes["600001"], "close": last_closes["600001"] * 1.04, "vol": 100000, "amount": 5.0e7},
            {"market": 1, "code": "600002", "name": "盘中新晋龙", "pre_close": last_closes["600002"], "open": last_closes["600002"], "high": last_closes["600002"] * 1.09, "low": last_closes["600002"], "close": last_closes["600002"] * 1.08, "vol": 120000, "amount": 6.0e7},
            {"market": 1, "code": "600003", "name": "同簇跟涨股", "pre_close": last_closes["600003"], "open": last_closes["600003"], "high": last_closes["600003"] * 1.03, "low": last_closes["600003"], "close": last_closes["600003"] * 1.025, "vol": 90000, "amount": 4.0e7},
            {"market": 0, "code": "000001", "name": "弱势题材股", "pre_close": last_closes["000001"], "open": last_closes["000001"], "high": last_closes["000001"], "low": last_closes["000001"] * 0.98, "close": last_closes["000001"] * 0.985, "vol": 50000, "amount": 1.5e7},
            {"market": 0, "code": "000002", "name": "低流动小票", "pre_close": last_closes["000002"], "open": last_closes["000002"], "high": last_closes["000002"], "low": last_closes["000002"] * 0.99, "close": last_closes["000002"] * 0.99, "vol": 10000, "amount": 8.0e5},
        ]
        return IntradayMarketSnapshot(
            quote_time=early_now,
            stock_quotes=tuple(quotes),
            benchmark_close=4110.0,
            benchmark_date=intraday_day,
        )

    # 6. Run rotation_runner in intraday mode end-to-end
    out_html = tmp_path / "latest.html"
    meta_json = tmp_path / "latest.json"
    sel_out = tmp_path / "latest-selection.json"

    def fake_probe(probe_dir, board_types, **kwargs):
        target_raw = probe_dir / "raw"
        target_raw.mkdir(parents=True, exist_ok=True)
        for f in raw_dir.iterdir():
            (target_raw / f.name).write_bytes(f.read_bytes())
        return {
            "started_at": early_now.isoformat(),
            "finished_at": early_now.isoformat(),
            "types": {
                "GN": {"catalog_count": 2, "duplicate_codes": [], "requested": 2, "successful": 2, "failed": 0, "coverage": 1.0, "bars_with_duplicate_dates": 0, "bars_with_invalid_ohlc": 0, "bars_with_missing_prices": 0},
                "HY": {"catalog_count": 4, "duplicate_codes": [], "requested": 4, "successful": 4, "failed": 0, "coverage": 1.0, "bars_with_duplicate_dates": 0, "bars_with_invalid_ohlc": 0, "bars_with_missing_prices": 0},
            },
        }

    res = rotation_runner.run(
        out_html,
        meta_json,
        tmp_path / "batches",
        now=early_now,
        calendar=days,
        probe_fn=fake_probe,
        benchmark_path=bench_csv,
        benchmark_name="CSI300",
        db_path=db_path,
        selection_output=sel_out,
        close_selection_path=close_sel_file,
        intraday_fetcher=fake_intraday_fetcher,
        config=cfg,
    )
    assert res["action"] == "generated"
    assert res["report_status"] == "intraday"
    assert res["selection_pit_status"] == "intraday_prev_close_members"

    # Verify zero mutation of DuckDB, benchmark CSV, and preserved close selection JSON
    assert bench_csv.read_bytes() == bench_bytes_before
    assert close_sel_file.read_bytes() == close_sel_bytes_before
    repo_check = SectorRepository(db_path, read_only=True)
    try:
        assert repo_check.db.execute("SELECT COUNT(*) FROM stock_daily").fetchone()[0] == db_stock_count_before
        assert repo_check.db.execute("SELECT MAX(trade_date) FROM stock_daily").fetchone()[0] == db_max_date_before
    finally:
        repo_check.close()

    # Verify generated intraday selection payload
    live_sel = json.loads(sel_out.read_text(encoding="utf-8"))
    assert live_sel["report_status"] == "intraday"
    assert live_sel["trade_date"] == intraday_day.isoformat()
    assert live_sel["intraday_meta"]["early_open_warning"] is True
    assert live_sel["intraday_meta"]["members_base_date"] == close_day.isoformat()
    assert live_sel["close_baseline"]["trade_date"] == close_day.isoformat()
    live_codes = [r["stock_code"] for r in live_sel["candidate_stocks"]]
    assert "600001" in live_codes
    assert "600002" in live_codes
    # AI算力 must NOT be falsely rejected as weight_distorted thanks to amount projection
    assert not any(d["sector_id"] == "880501" for d in live_sel["weight_distorted_sectors"])

    # Verify HTML renders dual pill tabs + 09:45 early-open warning + vs-close badges
    html = out_html.read_text(encoding="utf-8")
    assert 'data-model-target="sel-intraday"' in html
    assert 'data-model-target="sel-close"' in html
    assert "盘中实时 (" in html
    assert f"昨收确认 · {close_day.isoformat()}" in html
    assert "开盘前15分钟量能折算波动较大" in html
    assert "盘中实时生成说明" in html
    assert "昨收龙头" in html
    assert "盘中新晋龙" in html
