"""Tests for Phase 1: incremental stock/sector K-line sync, overlap fallback, retries & raw cleanup."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip("duckdb")

from sector_rotation.benchmarks.tdx_p0_probe import probe
from sector_rotation.config import Config
from sector_rotation.services.members_sync import sync_members_and_stocks
from sector_rotation.services.rotation_runner import cleanup_old_raw_batches
from sector_rotation.storage.repository import SectorRepository


TZ = ZoneInfo("Asia/Shanghai")


def _trading_days(count: int = 85, start: date = date(2026, 8, 1)) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _build_series_rows(days: list[date], *, base_price: float = 10.0, step: float = 0.08) -> list[dict]:
    rows = []
    for i, d in enumerate(days):
        close = round(base_price + i * step, 2)
        rows.append({
            "datetime": f"{d.isoformat()} 15:00:00",
            "open": round(close - 0.03, 2),
            "high": round(close + 0.05, 2),
            "low": round(close - 0.05, 2),
            "close": close,
            "vol": 10000.0,
            "amount": 200000.0 if i == len(days) - 1 else 100000.0,
        })
    return rows


class _RecordingTdxClient:
    def __init__(self, all_days: list[date], *, series_by_code: dict[str, list[dict]], quotes: list[dict] | None = None):
        self.all_days = all_days
        self.series_by_code = series_by_code
        self.quotes = quotes
        self.kline_calls: list[tuple[str, int, str]] = []

    def get_board_list(self, board_type, count=2000):
        if "GN" in str(board_type):
            return [{"code": "880101", "name": "AI算力"}]
        return [{"code": "880201", "name": "通信设备"}]

    def get_board_members(self, board_symbol):
        return [
            {"code": "600001", "name": "龙头A", "market": 1},
            {"code": "600002", "name": "中军B", "market": 1},
        ]

    def get_stock_quotes_list(self, category, count=6500):
        return self.quotes if self.quotes is not None else []

    def get_stock_kline(self, market, code, period=None, count=80, adjust=None):
        self.kline_calls.append((code, int(count), str(adjust)))
        return self.series_by_code[code][-int(count):]


def test_incremental_members_sync_fetches_minimal_bars_and_matches_full_sync(tmp_path: Path):
    days = _trading_days(80)
    prev_day = days[-2]
    trade_day = days[-1]

    s1_all = _build_series_rows(days, base_price=10.0, step=0.06)
    s2_all = _build_series_rows(days, base_price=20.0, step=0.05)

    # 1) Seed DB up to T-1 (79 bars) via normal cold-start sync
    inc_repo = SectorRepository(tmp_path / "inc.duckdb")
    full_repo = SectorRepository(tmp_path / "full.duckdb")
    try:
        prev_now = datetime(prev_day.year, prev_day.month, prev_day.day, 16, 10, tzinfo=TZ)
        seed_client = _RecordingTdxClient(
            days[:-1],
            series_by_code={"600001": s1_all[:-1], "600002": s2_all[:-1]},
        )
        seed_res = sync_members_and_stocks(
            inc_repo,
            trade_date=prev_day,
            trading_days=days[:-1],
            client=seed_client,
            now=prev_now,
            bars=80,
            sleep_fn=lambda _: None,
        )
        assert seed_res["stocks_full_refreshed"] == 2
        assert seed_res["stocks_incremental"] == 0

        # 2) Run incremental sync on T (gap_days=1 -> count=3, NONE only, zero QFQ calls)
        close_now = datetime(trade_day.year, trade_day.month, trade_day.day, 16, 10, tzinfo=TZ)
        quotes_today = [
            {"code": "600001", "pre_close": s1_all[-2]["close"]},
            {"code": "600002", "pre_close": s2_all[-2]["close"]},
        ]
        inc_client = _RecordingTdxClient(
            days,
            series_by_code={"600001": s1_all, "600002": s2_all},
            quotes=quotes_today,
        )
        inc_res = sync_members_and_stocks(
            inc_repo,
            trade_date=trade_day,
            trading_days=days,
            client=inc_client,
            now=close_now,
            bars=80,
            sleep_fn=lambda _: None,
        )
        assert inc_res["stocks_incremental"] == 2
        assert inc_res["stocks_full_refreshed"] == 0
        assert inc_res["stocks_overlap_fallback"] == 0
        assert inc_res["stocks_ex_rights_refreshed"] == 0
        assert inc_res["stock_bars_written"] == 2  # only 1 new bar per stock!
        assert len(inc_client.kline_calls) == 2
        assert all(cnt == 3 for _, cnt, _ in inc_client.kline_calls)
        assert all("qfq" not in adj.lower() for _, _, adj in inc_client.kline_calls)

        # 3) Compare against fresh full 80-bar sync on T
        full_client = _RecordingTdxClient(
            days,
            series_by_code={"600001": s1_all, "600002": s2_all},
            quotes=quotes_today,
        )
        sync_members_and_stocks(
            full_repo,
            trade_date=trade_day,
            trading_days=days,
            client=full_client,
            now=close_now,
            bars=80,
            full_refresh=True,
            sleep_fn=lambda _: None,
        )

        b_inc = inc_repo.sector_breadth_on_date("tdx", "concept", trade_day, as_of=close_now)
        b_full = full_repo.sector_breadth_on_date("tdx", "concept", trade_day, as_of=close_now)
        assert len(b_inc) == 1 and len(b_full) == 1
        for col in ("up_ratio", "limit_up_ratio", "median_pct_change", "vol_up_ratio", "above_ma20_up_ratio"):
            assert b_inc.iloc[0][col] == pytest.approx(b_full.iloc[0][col])

        h_inc = inc_repo.stock_daily_history("tdx", days, as_of=close_now)
        h_full = full_repo.stock_daily_history("tdx", days, as_of=close_now)
        assert len(h_inc) == len(h_full) == 160
        assert h_inc["close"].tolist() == pytest.approx(h_full["close"].tolist())
        assert h_inc["qfq_close"].tolist() == pytest.approx(h_full["qfq_close"].tolist())
    finally:
        inc_repo.close()
        full_repo.close()


def test_overlap_mismatch_triggers_automatic_full_fallback(tmp_path: Path):
    days = _trading_days(80)
    prev_day = days[-2]
    trade_day = days[-1]

    s1_seed = _build_series_rows(days[:-1], base_price=10.0, step=0.05)
    s1_updated = _build_series_rows(days, base_price=10.0, step=0.05)
    # Upstream revised T-1 close by > 1e-4 relative difference
    s1_updated[-2]["close"] = round(s1_updated[-2]["close"] + 0.50, 2)
    s1_updated[-2]["high"] = max(s1_updated[-2]["high"], s1_updated[-2]["close"])

    s2_all = _build_series_rows(days, base_price=20.0, step=0.04)

    repo = SectorRepository(tmp_path / "overlap.duckdb")
    try:
        prev_now = datetime(prev_day.year, prev_day.month, prev_day.day, 16, 10, tzinfo=TZ)
        sync_members_and_stocks(
            repo,
            trade_date=prev_day,
            trading_days=days[:-1],
            client=_RecordingTdxClient(days[:-1], series_by_code={"600001": s1_seed, "600002": s2_all[:-1]}),
            now=prev_now,
            bars=80,
            sleep_fn=lambda _: None,
        )

        close_now = datetime(trade_day.year, trade_day.month, trade_day.day, 16, 10, tzinfo=TZ)
        client = _RecordingTdxClient(
            days,
            series_by_code={"600001": s1_updated, "600002": s2_all},
            quotes=[
                {"code": "600001", "pre_close": s1_updated[-2]["close"]},
                {"code": "600002", "pre_close": s2_all[-2]["close"]},
            ],
        )
        res = sync_members_and_stocks(
            repo,
            trade_date=trade_day,
            trading_days=days,
            client=client,
            now=close_now,
            bars=80,
            sleep_fn=lambda _: None,
        )
        assert res["stocks_overlap_fallback"] == 1
        assert res["stocks_full_refreshed"] == 1
        assert res["stocks_incremental"] == 1

        # Verify 600001 first tried count=3, then fell back to count=80 (NONE + QFQ)
        calls_600001 = [cnt for code, cnt, _ in client.kline_calls if code == "600001"]
        assert calls_600001 == [3, 80, 80]
        # Verify revised T-1 close is now stored in DuckDB
        stored = repo.db.execute(
            "SELECT close FROM stock_daily WHERE stock_code='600001' AND trade_date=?",
            [prev_day],
        ).fetchone()[0]
        assert stored == pytest.approx(s1_updated[-2]["close"])
    finally:
        repo.close()


def test_members_sync_retries_and_reconnects_on_transient_connection_error(tmp_path: Path):
    days = _trading_days(30)
    trade_day = days[-1]
    close_now = datetime(trade_day.year, trade_day.month, trade_day.day, 16, 15, tzinfo=TZ)
    series = _build_series_rows(days, base_price=12.0, step=0.05)

    state = {"created": 0, "failed_once": False}

    class _FlakyClient:
        def __init__(self, cid: int):
            self.cid = cid
            self.closed = False

        def get_board_list(self, board_type, count=2000):
            return [{"code": "880101" if "GN" in str(board_type) else "880201", "name": "板块"}]

        def get_board_members(self, sector_id):
            return [{"code": "600001", "name": "龙头A", "market": 1}]

        def get_stock_kline(self, market, code, period=None, count=80, adjust=None):
            if not state["failed_once"]:
                state["failed_once"] = True
                raise ConnectionError("socket reset by peer")
            return series

        def close(self):
            self.closed = True

    def factory():
        state["created"] += 1
        return _FlakyClient(state["created"])

    repo = SectorRepository(tmp_path / "retry.duckdb")
    try:
        res = sync_members_and_stocks(
            repo,
            trade_date=trade_day,
            trading_days=days,
            client_factory=factory,
            now=close_now,
            retries=3,
            retry_backoff=0.0,
            sleep_fn=lambda _: None,
        )
        assert res["stocks_succeeded"] == 1
        assert res["stocks_failed"] == 0
        assert res["retries_triggered"] == 1
        assert res["reconnects_triggered"] == 1
        assert state["created"] == 2
    finally:
        repo.close()


def test_tdx_probe_incremental_splice_and_overlap_fallback(tmp_path: Path):
    days = _trading_days(66)
    base_days = days[:-1]  # 65 confirmed close bars

    base_raw = tmp_path / "base_close" / "raw"
    base_raw.mkdir(parents=True)
    gn1_all = _build_series_rows(days, base_price=1000.0, step=2.0)
    gn2_all = _build_series_rows(days, base_price=1500.0, step=1.5)
    gn3_all = _build_series_rows(days, base_price=800.0, step=1.0)

    # Write confirmed close base for GN001 and GN002 (GN003 is brand new)
    (base_raw / "bars_GN_GN001.json").write_text(json.dumps(gn1_all[:-1]), encoding="utf-8")
    gn2_base = [dict(r) for r in gn2_all[:-1]]
    gn2_base[-1]["close"] = round(gn2_base[-1]["close"] + 25.0, 2)  # deliberate drift on T-1
    (base_raw / "bars_GN_GN002.json").write_text(json.dumps(gn2_base), encoding="utf-8")

    kline_calls: list[tuple[str, int]] = []

    class _FakeProbeClient:
        _host = "127.0.0.1"
        _port = 7709

        def get_board_list(self, board_type, count=2000):
            return [
                {"code": "GN001", "name": "老板块正常", "market": 1},
                {"code": "GN002", "name": "老板块修正", "market": 1},
                {"code": "GN003", "name": "新增板块", "market": 1},
            ]

        def get_stock_kline(self, market, code, period=None, count=65, adjust=None):
            kline_calls.append((code, int(count)))
            mapping = {"GN001": gn1_all, "GN002": gn2_all, "GN003": gn3_all}
            return mapping[code][-int(count):]

    out_dir = tmp_path / "intraday_probe"
    summary = probe(
        out_dir,
        ("GN",),
        bars=65,
        base_raw_dir=base_raw,
        incremental_bars=2,
        client=_FakeProbeClient(),
        sleep_fn=lambda _: None,
    )
    gn_sum = summary["types"]["GN"]
    assert gn_sum["successful"] == 3
    assert gn_sum["incremental_reused"] == 1
    assert gn_sum["full_fetched"] == 2

    # GN001 only requested count=2; GN002 tried 2 then fell back to 65; GN003 directly fetched 65
    assert [c for code, c in kline_calls if code == "GN001"] == [2]
    assert [c for code, c in kline_calls if code == "GN002"] == [2, 65]
    assert [c for code, c in kline_calls if code == "GN003"] == [65]

    merged_gn1 = json.loads((out_dir / "raw" / "bars_GN_GN001.json").read_text(encoding="utf-8"))
    assert len(merged_gn1) == 65
    assert merged_gn1[-1]["datetime"][:10] == days[-1].isoformat()
    assert merged_gn1[0]["datetime"][:10] == days[1].isoformat()


def test_cleanup_old_raw_batches_enforces_retention_and_protects_active_refs(tmp_path: Path):
    # Create 5 intraday dirs + 9 close dirs across 9 dates
    intraday_dirs: list[Path] = []
    for minute in range(5):
        d = tmp_path / f"tdx-report-20261210-100{minute}00-000000"
        d.mkdir()
        intraday_dirs.append(d)

    close_dirs: list[Path] = []
    for day_offset in range(9):
        day = date(2026, 12, 1) + timedelta(days=day_offset)
        d = tmp_path / f"tdx-report-{day.strftime('%Y%m%d')}-161000-000000"
        d.mkdir()
        close_dirs.append(d)

    # Protect the oldest close dir (via its raw subdir) and oldest intraday dir
    protected_close = close_dirs[0]
    protected_intraday = intraday_dirs[0]

    removed = cleanup_old_raw_batches(
        tmp_path,
        protected_dirs=[protected_close / "raw", protected_intraday],
        retain_intraday=2,
        retain_close_days=5,
    )

    # Protected dirs must NEVER be removed
    assert protected_close.is_dir()
    assert protected_intraday.is_dir()
    # Latest 2 non-protected intraday dirs kept (indices 3, 4); indices 1, 2 removed
    assert intraday_dirs[3].is_dir() and intraday_dirs[4].is_dir()
    assert not intraday_dirs[1].exists() and not intraday_dirs[2].exists()
    # Latest 5 non-protected close dates kept (indices 4..8); indices 1, 2, 3 removed
    for idx in range(4, 9):
        assert close_dirs[idx].is_dir()
    for idx in (1, 2, 3):
        assert not close_dirs[idx].exists()
    assert len(removed) == 5
