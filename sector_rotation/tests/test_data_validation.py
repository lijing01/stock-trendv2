"""Offline unit and end-to-end tests for automatic per-run data health validation."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from sector_rotation.config import Config
from sector_rotation.services import rotation_runner
from sector_rotation.services.breadth import StockDailyBar
from sector_rotation.services.data_validation import (
    build_run_validation_report,
    validate_catalog_drift,
    validate_date_alignment,
    validate_index_constituent_consistency,
    validate_members_sync_result,
)
from sector_rotation.services.members_sync import sync_members_and_stocks
from sector_rotation.services.scoring import SectorDaily, SectorSeries


TZ = ZoneInfo("Asia/Shanghai")


def _trading_days(n: int = 30, start: date = date(2026, 11, 1)) -> list[date]:
    return [start + timedelta(days=i) for i in range(n)]


class _MockMembersClient:
    """Fake easy_tdx client for testing members-sync pre-write validation gate."""

    def __init__(
        self,
        *,
        gn_count: int = 50,
        hy_count: int = 50,
        fail_gn_ids: set[str] | None = None,
        fail_stock_codes: set[str] | None = None,
        trade_date: date = date(2026, 11, 30),
    ) -> None:
        self.gn_ids = [f"GN{i:03d}" for i in range(gn_count)]
        self.hy_ids = [f"HY{i:03d}" for i in range(hy_count)]
        self.fail_gn_ids = fail_gn_ids or set()
        self.fail_stock_codes = fail_stock_codes or set()
        self.trade_date = trade_date

    def get_board_list(self, board_type, count=2000):
        label = str(board_type)
        ids = self.gn_ids if "GN" in label else self.hy_ids
        return [{"code": sid, "name": f"板块{sid}"} for sid in ids]

    def get_board_members(self, sector_id: str):
        if sector_id in self.fail_gn_ids:
            raise RuntimeError(f"network timeout for {sector_id}")
        idx = int(sector_id[2:])
        # Give each sector 2 stocks (overlapping nicely across GN & HY)
        c1 = f"60{idx:04d}"
        c2 = f"60{(idx + 1) % 50:04d}"
        return [
            {"code": c1, "name": f"股{c1}", "market": 1},
            {"code": c2, "name": f"股{c2}", "market": 1},
        ]

    def get_stock_kline(self, market, stock_code, period=None, count=80, adjust=None):
        if stock_code in self.fail_stock_codes:
            raise RuntimeError(f"kline timeout for {stock_code}")
        rows = []
        base = self.trade_date - timedelta(days=25)
        for offset in range(26):
            day = base + timedelta(days=offset)
            close = round(10.0 + offset * 0.05, 2)
            rows.append({
                "datetime": day.isoformat(),
                "open": close,
                "high": close * 1.01,
                "low": close * 0.99,
                "close": close,
                "vol": 10000.0,
                "amount": 1.0e8,
            })
        return rows


def test_members_sync_blocks_and_protects_duckdb_when_failure_exceeds_2pct(tmp_path):
    pytest.importorskip("duckdb")
    from sector_rotation.storage.repository import SectorRepository

    days = _trading_days(30)
    trade_date = days[-1]
    now = datetime.combine(trade_date, datetime.min.time(), tzinfo=TZ).replace(hour=16, minute=10)

    db_path = tmp_path / "pit.duckdb"
    repo = SectorRepository(db_path, read_only=False)
    try:
        # 1) Sector failure rate = 2/50 = 4% (> 2% threshold) -> block & write 0 rows
        bad_sector_client = _MockMembersClient(
            gn_count=50,
            hy_count=50,
            fail_gn_ids={"GN001", "GN002"},
            trade_date=trade_date,
        )
        with pytest.raises(ValueError, match="数据体检阻断"):
            sync_members_and_stocks(
                repo,
                trade_date=trade_date,
                trading_days=days,
                client=bad_sector_client,
                now=now,
            )

        assert repo.db.execute("SELECT COUNT(*) FROM sector_members").fetchone()[0] == 0
        assert repo.db.execute("SELECT COUNT(*) FROM stock_daily").fetchone()[0] == 0
        assert repo.db.execute("SELECT COUNT(*) FROM sector_breadth_daily").fetchone()[0] == 0

        # 2) Stock failure rate = 2/50 = 4% (> 2% threshold) -> block & write 0 rows
        bad_stock_client = _MockMembersClient(
            gn_count=50,
            hy_count=50,
            fail_stock_codes={"600001", "600002"},
            trade_date=trade_date,
        )
        with pytest.raises(ValueError, match="数据体检阻断"):
            sync_members_and_stocks(
                repo,
                trade_date=trade_date,
                trading_days=days,
                client=bad_stock_client,
                now=now,
            )

        assert repo.db.execute("SELECT COUNT(*) FROM sector_members").fetchone()[0] == 0
        assert repo.db.execute("SELECT COUNT(*) FROM stock_daily").fetchone()[0] == 0
        assert repo.db.execute("SELECT COUNT(*) FROM sector_breadth_daily").fetchone()[0] == 0

        # 3) skip_validation=True explicitly allows partial sampling write
        debug_summary = sync_members_and_stocks(
            repo,
            trade_date=trade_date,
            trading_days=days,
            client=bad_sector_client,
            now=now,
            skip_validation=True,
        )
        assert debug_summary["validation"]["status"] == "block"
        assert debug_summary["breadth_rows_written"] > 0
        assert repo.db.execute("SELECT COUNT(*) FROM sector_members").fetchone()[0] > 0

        # 4) 1/50 = 2% sector failure (98% == threshold) -> warn, allowed to write
        warn_client = _MockMembersClient(
            gn_count=50,
            hy_count=50,
            fail_gn_ids={"GN003"},
            trade_date=trade_date,
        )
        warn_summary = sync_members_and_stocks(
            repo,
            trade_date=trade_date,
            trading_days=days,
            client=warn_client,
            now=now,
        )
        assert warn_summary["validation"]["status"] == "warn"
        assert warn_summary["validation"]["warnings"]
    finally:
        repo.close()


def _write_catalog(raw_dir: Path, gn: list[tuple[str, str]], hy: list[tuple[str, str]]) -> None:
    raw_dir.mkdir(parents=True, exist_ok=True)
    (raw_dir / "catalog_GN.json").write_text(
        json.dumps([{"code": c, "name": n} for c, n in gn], ensure_ascii=False),
        encoding="utf-8",
    )
    (raw_dir / "catalog_HY.json").write_text(
        json.dumps([{"code": c, "name": n} for c, n in hy], ensure_ascii=False),
        encoding="utf-8",
    )


def test_catalog_drift_block_on_drop_and_floor_warn_on_minor_changes(tmp_path):
    prev_dir = tmp_path / "prev"
    gn_base = [(f"GN{i:03d}", f"概念{i}") for i in range(250)]
    hy_base = [(f"HY{i:03d}", f"行业{i}") for i in range(120)]
    _write_catalog(prev_dir, gn_base, hy_base)

    # 1) Identical catalog -> pass
    same_dir = tmp_path / "same"
    _write_catalog(same_dir, gn_base, hy_base)
    res_pass = validate_catalog_drift(same_dir, prev_dir, enforce_min_floor=True)
    assert res_pass["status"] == "pass"
    assert res_pass["metrics"]["total_count"] == 370

    # 2) Drop > 5% (250 -> 230 = -8.0%) -> block
    drop_dir = tmp_path / "drop"
    _write_catalog(drop_dir, gn_base[:230], hy_base)
    res_drop = validate_catalog_drift(drop_dir, prev_dir, enforce_min_floor=True)
    assert res_drop["status"] == "block"
    assert any("骤降" in err for err in res_drop["errors"])

    # 3) Below safety floor (GN < 200) even without prev -> block
    floor_dir = tmp_path / "floor"
    _write_catalog(floor_dir, gn_base[:180], hy_base)
    res_floor = validate_catalog_drift(floor_dir, None, enforce_min_floor=True)
    assert res_floor["status"] == "block"
    assert any("安全下限" in err for err in res_floor["errors"])

    # 4) Minor drift (add 1, remove 1, rename 1) within <= 5% -> warn with exact names
    minor_gn = list(gn_base[1:])  # removed GN000 (概念0)
    minor_gn[0] = ("GN001", "概念1改名")  # renamed GN001
    minor_gn.append(("GN999", "低空经济新概念"))  # added GN999
    minor_dir = tmp_path / "minor"
    _write_catalog(minor_dir, minor_gn, hy_base)
    res_warn = validate_catalog_drift(minor_dir, prev_dir, enforce_min_floor=True)
    assert res_warn["status"] == "warn"
    gn_meta = res_warn["metrics"]["per_type"]["GN"]
    assert gn_meta["added"] == [{"sector_id": "GN999", "sector_name": "低空经济新概念"}]
    assert gn_meta["removed"] == [{"sector_id": "GN000", "sector_name": "概念0"}]
    assert gn_meta["renamed"] == [{"sector_id": "GN001", "old_name": "概念1", "new_name": "概念1改名"}]


def _make_ic_fixture(
    as_of: date,
    idx_pcts: list[float],
    mem_pcts: list[float],
    *,
    drop_last_n_quotes: int = 0,
):
    """Build synthetic SectorSeries, members, and StockDailyBar for cross-check tests."""
    concept_series: list[SectorSeries] = []
    concept_members: dict[str, list[str]] = {}
    stock_bars: dict[str, list[StockDailyBar]] = {}
    total_stocks = len(idx_pcts) * 2
    for i, (idx_p, mem_p) in enumerate(zip(idx_pcts, mem_pcts)):
        sid = f"GN{i:03d}"
        concept_series.append(
            SectorSeries(
                source="tdx",
                sector_type="concept",
                sector_id=sid,
                sector_name=f"板块{i}",
                daily=(SectorDaily(trade_date=as_of, close=1000.0 * (1 + idx_p), amount=1e9, pct_change=idx_p * 100.0),),
            )
        )
        codes = [f"60{i * 2:04d}", f"60{i * 2 + 1:04d}"]
        concept_members[sid] = codes
        for k, code in enumerate(codes):
            stock_idx = i * 2 + k
            if stock_idx >= total_stocks - drop_last_n_quotes:
                continue
            stock_bars[code] = [
                StockDailyBar(
                    stock_code=code,
                    stock_name=f"股{code}",
                    market=1,
                    trade_date=as_of,
                    open=10.0,
                    high=10.0 * (1 + max(mem_p, 0.0)),
                    low=10.0 * (1 + min(mem_p, 0.0)),
                    close=10.0 * (1 + mem_p),
                    pre_close=10.0,
                    pct_change=mem_p,
                    volume=10000.0,
                    amount=1e8,
                )
            ]
    return concept_series, concept_members, stock_bars


def test_index_constituent_consistency_pass_warn_and_block():
    as_of = date(2026, 12, 8)
    base_rets = [-0.03 + 0.006 * i for i in range(12)]

    # 1) Aligned index & member returns -> pass
    series, members, stocks = _make_ic_fixture(as_of, base_rets, [r + 0.002 for r in base_rets])
    res_pass = validate_index_constituent_consistency(
        series, [], members, {}, stocks, as_of=as_of, report_status="close"
    )
    assert res_pass["status"] == "pass"
    assert res_pass["metrics"]["pearson_corr"] >= 0.99
    assert res_pass["metrics"]["divergent_count"] == 0

    # 2) Isolated single sector heavyweight distortion (1/12 = 8.3% <= 15%, corr still >= 0.80) -> warn
    warn_idx = list(base_rets)
    warn_mem = list(base_rets)
    warn_idx[-1] = 0.065
    warn_mem[-1] = 0.020  # spread 4.5% > 3.0% close threshold
    series_w, members_w, stocks_w = _make_ic_fixture(as_of, warn_idx, warn_mem)
    res_warn = validate_index_constituent_consistency(
        series_w, [], members_w, {}, stocks_w, as_of=as_of, report_status="close"
    )
    assert res_warn["status"] == "warn"
    assert res_warn["metrics"]["pearson_corr"] >= 0.80
    assert res_warn["metrics"]["divergent_count"] == 1
    assert res_warn["metrics"]["top_divergent"][0]["sector_name"] == "板块11"

    # 3) Intraday tolerance (4.0%): 3.5% spread is pass on intraday, warn on close
    intra_idx = list(base_rets)
    intra_mem = list(base_rets)
    intra_idx[-1] = 0.055
    intra_mem[-1] = 0.020  # spread 3.5%
    series_i, members_i, stocks_i = _make_ic_fixture(as_of, intra_idx, intra_mem)
    assert (
        validate_index_constituent_consistency(
            series_i, [], members_i, {}, stocks_i, as_of=as_of, report_status="close"
        )["status"]
        == "warn"
    )
    assert (
        validate_index_constituent_consistency(
            series_i, [], members_i, {}, stocks_i, as_of=as_of, report_status="intraday"
        )["status"]
        == "pass"
    )

    # 4) Misaligned dates (reversed returns -> negative correlation & wide divergence) -> block
    series_b, members_b, stocks_b = _make_ic_fixture(as_of, base_rets, list(reversed(base_rets)))
    res_block = validate_index_constituent_consistency(
        series_b, [], members_b, {}, stocks_b, as_of=as_of, report_status="close"
    )
    assert res_block["status"] == "block"
    assert res_block["metrics"]["pearson_corr"] < 0.80
    assert any("相关性" in e for e in res_block["errors"])

    # 5) Live quote coverage < 90% (drop 4/24 = 16.7% -> 83.3% coverage) -> block
    series_q, members_q, stocks_q = _make_ic_fixture(
        as_of, base_rets, base_rets, drop_last_n_quotes=4
    )
    res_cov = validate_index_constituent_consistency(
        series_q, [], members_q, {}, stocks_q, as_of=as_of, report_status="intraday"
    )
    assert res_cov["status"] == "block"
    assert any("覆盖率" in e for e in res_cov["errors"])


def test_date_alignment_close_block_and_intraday_warn():
    target = date(2026, 12, 8)
    prev = date(2026, 12, 7)

    # Close: aligned -> pass
    ok = validate_date_alignment(
        target_date=target,
        report_status="close",
        benchmark_latest_date=target,
        sector_latest_date=target,
        stock_latest_date=target,
    )
    assert ok["status"] == "pass"

    # Close: benchmark lagged by 1 day -> block
    lag_bench = validate_date_alignment(
        target_date=target,
        report_status="close",
        benchmark_latest_date=prev,
        sector_latest_date=target,
        stock_latest_date=target,
    )
    assert lag_bench["status"] == "block"
    assert any("宽基基准" in e for e in lag_bench["errors"])

    # Close: DuckDB stock_daily lagged -> block
    lag_stock = validate_date_alignment(
        target_date=target,
        report_status="close",
        benchmark_latest_date=target,
        sector_latest_date=target,
        stock_latest_date=prev,
    )
    assert lag_stock["status"] == "block"
    assert any("个股日线" in e for e in lag_stock["errors"])

    # Intraday: benchmark fallback & quote error -> warn (not block)
    intra_warn = validate_date_alignment(
        target_date=target,
        report_status="intraday",
        benchmark_latest_date=target,
        sector_latest_date=target,
        stock_latest_date=None,
        intraday_meta={
            "benchmark_fallback_to_prev_close": True,
            "quote_fetch_error": "TimeoutError: live quotes unavailable",
        },
    )
    assert intra_warn["status"] == "warn"
    assert len(intra_warn["warnings"]) == 2


def _write_synthetic_probe_batch(
    probe_dir: Path,
    days: list[date],
    *,
    gn_items: list[tuple[str, str]],
    hy_items: list[tuple[str, str]],
    now: datetime,
) -> dict:
    raw = probe_dir / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    for type_name, items in (("GN", gn_items), ("HY", hy_items)):
        (raw / f"catalog_{type_name}.json").write_text(
            json.dumps([{"code": c, "name": n} for c, n in items], ensure_ascii=False),
            encoding="utf-8",
        )
        for idx, (code, _) in enumerate(items):
            rows = []
            for d_idx, day in enumerate(days):
                close = round(1000.0 + d_idx * (5.0 + idx * 0.5), 2)
                rows.append({
                    "datetime": day.isoformat(),
                    "open": close,
                    "high": close * 1.01,
                    "low": close * 0.99,
                    "close": close,
                    "vol": 100000.0,
                    "amount": 5.0e8,
                })
            (raw / f"bars_{type_name}_{code}.json").write_text(
                json.dumps(rows, ensure_ascii=False),
                encoding="utf-8",
            )

    def _type_summary(cnt: int) -> dict:
        return {
            "catalog_count": cnt,
            "duplicate_codes": [],
            "requested": cnt,
            "successful": cnt,
            "failed": 0,
            "coverage": 1.0,
            "bars_with_duplicate_dates": 0,
            "bars_with_invalid_ohlc": 0,
            "bars_with_missing_prices": 0,
        }

    return {
        "started_at": (now - timedelta(seconds=5)).isoformat(),
        "finished_at": now.isoformat(),
        "types": {"GN": _type_summary(len(gn_items)), "HY": _type_summary(len(hy_items))},
    }


def _write_benchmark_csv(path: Path, days: list[date]) -> None:
    lines = ["trade_date,close,available_at"]
    for idx, day in enumerate(days):
        close = round(3500.0 + idx * 4.0, 2)
        lines.append(f"{day.isoformat()},{close},{day.isoformat()}T16:00:00+08:00")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_rotation_runner_end_to_end_validation_pass_block_rollback_and_warn(tmp_path):
    days = _trading_days(28, start=date(2026, 11, 1))
    day1 = days[-2]
    day2 = days[-1]

    output = tmp_path / "latest.html"
    metadata_path = tmp_path / "latest.json"
    data_root = tmp_path / "runs"
    bench_csv = tmp_path / "bench.csv"
    isolated_db = tmp_path / "no_db.duckdb"
    _write_benchmark_csv(bench_csv, days[:-1])  # up to day1

    gn_v1 = [(f"GN{i:03d}", f"概念{i}") for i in range(25)]
    hy_v1 = [(f"HY{i:03d}", f"行业{i}") for i in range(12)]
    now1 = datetime.combine(day1, datetime.min.time(), tzinfo=TZ).replace(hour=16, minute=5)

    # 1) Initial close run -> PASS
    res1 = rotation_runner.run(
        output,
        metadata_path,
        data_root,
        now=now1,
        calendar=days,
        probe_fn=lambda d, *a, **kw: _write_synthetic_probe_batch(
            d, days[:-1], gn_items=gn_v1, hy_items=hy_v1, now=now1
        ),
        benchmark_path=bench_csv,
        benchmark_name="CSI300",
        db_path=isolated_db,
    )
    assert res1["action"] == "generated", res1
    assert res1["data_validation"]["status"] == "pass"
    val1_path = Path(res1["validation_path"])
    assert val1_path.is_file()
    meta1 = json.loads(metadata_path.read_text(encoding="utf-8"))
    assert meta1["validation_status"] == "pass"
    html1 = output.read_text(encoding="utf-8")
    assert "数据体检" in html1
    assert "通过" in html1
    assert "目录37" in html1

    # 2) Day 2 close run with lagged benchmark CSV (still up to day1) -> BLOCK & preserve Day 1 report!
    now2 = datetime.combine(day2, datetime.min.time(), tzinfo=TZ).replace(hour=16, minute=5)
    res_block = rotation_runner.run(
        output,
        metadata_path,
        data_root,
        now=now2,
        calendar=days,
        probe_fn=lambda d, *a, **kw: _write_synthetic_probe_batch(
            d, days, gn_items=gn_v1, hy_items=hy_v1, now=now2
        ),
        benchmark_path=bench_csv,  # lagged!
        benchmark_name="CSI300",
        db_path=isolated_db,
    )
    assert res_block["action"] == "failed", res_block
    assert "数据体检阻断发布" in res_block["message"]
    assert "已保留上一份有效报告" in res_block["message"]
    assert res_block["data_validation"]["status"] == "block"
    block_val_path = Path(res_block["validation_path"])
    assert block_val_path.is_file()
    assert json.loads(block_val_path.read_text(encoding="utf-8"))["status"] == "block"
    # Old report and metadata strictly preserved
    assert output.read_text(encoding="utf-8") == html1
    assert json.loads(metadata_path.read_text(encoding="utf-8"))["target_date"] == day1.isoformat()

    # 3) Day 2 close run with catalog drop > 5% (25 -> 20 = -20%) -> BLOCK & preserve Day 1 report!
    _write_benchmark_csv(bench_csv, days)  # fix benchmark to day2
    res_drop_block = rotation_runner.run(
        output,
        metadata_path,
        data_root,
        now=now2 + timedelta(minutes=1),
        calendar=days,
        probe_fn=lambda d, *a, **kw: _write_synthetic_probe_batch(
            d, days, gn_items=gn_v1[:20], hy_items=hy_v1, now=now2 + timedelta(minutes=1)
        ),
        benchmark_path=bench_csv,
        benchmark_name="CSI300",
        db_path=isolated_db,
    )
    assert res_drop_block["action"] == "failed", res_drop_block
    assert "骤降" in res_drop_block["message"]
    assert output.read_text(encoding="utf-8") == html1

    # 4) Day 2 close run with minor catalog add + rename (<= 5% drop) -> WARN & publish with notice!
    gn_v2 = list(gn_v1)
    gn_v2[0] = ("GN000", "概念0更名")
    gn_v2.append(("GN999", "商业航天新概念"))
    res_warn = rotation_runner.run(
        output,
        metadata_path,
        data_root,
        now=now2 + timedelta(minutes=2),
        calendar=days,
        probe_fn=lambda d, *a, **kw: _write_synthetic_probe_batch(
            d, days, gn_items=gn_v2, hy_items=hy_v1, now=now2 + timedelta(minutes=2)
        ),
        benchmark_path=bench_csv,
        benchmark_name="CSI300",
        db_path=isolated_db,
    )
    assert res_warn["action"] == "generated", res_warn
    assert res_warn["data_validation"]["status"] == "warn"
    meta2 = json.loads(metadata_path.read_text(encoding="utf-8"))
    assert meta2["validation_status"] == "warn"
    assert meta2["target_date"] == day2.isoformat()
    html2 = output.read_text(encoding="utf-8")
    assert "数据体检告警" in html2
    assert "商业航天新概念" in html2
    assert "概念0→概念0更名" in html2
