"""Tests for Phase 3: TdxLiveProvider, 16:00 finality sync, and DuckDB single-track runner."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import json
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from sector_rotation.config import Config
from sector_rotation.providers import TdxLiveProvider
from sector_rotation.services import rotation_runner
from sector_rotation.services.sync import sync
from sector_rotation.storage.repository import SectorRepository


SHANGHAI = ZoneInfo("Asia/Shanghai")


def _make_trading_calendar(start: date, count: int) -> list[date]:
    days: list[date] = []
    curr = start
    while len(days) < count:
        if curr.weekday() < 5:
            days.append(curr)
        curr += timedelta(days=1)
    return days


class FakeMacClient:
    """Offline fake implementing easy_tdx.MacClient's board_list + stock_kline contract."""

    def __init__(
        self,
        calendar: list[date],
        *,
        fail_first_kline: bool = False,
        duplicate_board: bool = False,
    ) -> None:
        self.calendar = list(calendar)
        self.fail_first_kline = fail_first_kline
        self.duplicate_board = duplicate_board
        self.board_calls: list[Any] = []
        self.kline_calls: list[dict[str, Any]] = []
        self.closed = False
        self._kline_attempts = 0
        self._boards = {
            "GN": [
                {"market": 1, "code": "880501", "name": "算力概念", "price": 120.0, "pre_close": 115.0},
                {"market": 1, "code": "880502", "name": "机器人", "price": 105.0, "pre_close": 100.0},
            ],
            "HY": [
                {"market": 1, "code": "880301", "name": "半导体", "price": 210.0, "pre_close": 200.0},
                {"market": 1, "code": "880302", "name": "通信设备", "price": 155.0, "pre_close": 150.0},
            ],
        }
        self._base_prices = {
            "880501": 100.0,
            "880502": 95.0,
            "880301": 180.0,
            "880302": 140.0,
        }
        self._daily_drift = {
            "880501": 0.006,
            "880502": 0.003,
            "880301": 0.005,
            "880302": 0.002,
        }

    def close(self) -> None:
        self.closed = True

    def get_board_list(self, *, board_type: Any, count: int = 2000) -> pd.DataFrame:
        from easy_tdx import BoardType

        kind = "HY" if board_type == BoardType.HY else "GN"
        self.board_calls.append((kind, count))
        rows = list(self._boards[kind])
        if self.duplicate_board:
            rows.append(dict(rows[0]))
        return pd.DataFrame(rows)

    def get_stock_kline(
        self,
        *,
        market: int,
        code: str,
        period: Any,
        count: int,
        adjust: Any,
    ) -> pd.DataFrame:
        self._kline_attempts += 1
        self.kline_calls.append({"market": market, "code": code, "count": count})
        if self.fail_first_kline and self._kline_attempts == 1:
            raise ConnectionResetError("connection reset by peer")
        base = self._base_prices[code]
        drift = self._daily_drift[code]
        selected_days = self.calendar[-count:]
        rows = []
        for idx, day in enumerate(self.calendar):
            close = round(base * ((1.0 + drift) ** (idx + 1)), 4)
            if day in selected_days:
                rows.append(
                    {
                        "datetime": datetime(day.year, day.month, day.day, 15, 0),
                        "open": round(close * 0.995, 4),
                        "high": round(close * 1.01, 4),
                        "low": round(close * 0.99, 4),
                        "close": close,
                        "vol": 100000.0 + idx * 100.0,
                        "amount": 5_000_000_000.0 + idx * 10_000_000.0,
                    }
                )
        return pd.DataFrame(rows)


def _write_benchmark_csv(path: Path, calendar: list[date]) -> None:
    lines = ["trade_date,close,available_at"]
    for idx, day in enumerate(calendar):
        close = round(3500.0 * (1.001 ** idx), 2)
        avail = datetime(day.year, day.month, day.day, 16, 0, tzinfo=SHANGHAI).isoformat()
        lines.append(f"{day.isoformat()},{close},{avail}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_tdx_live_provider_lazy_connect_and_catalog_validation() -> None:
    cal = _make_trading_calendar(date(2026, 9, 1), 10)
    created = 0

    def factory() -> FakeMacClient:
        nonlocal created
        created += 1
        return FakeMacClient(cal)

    provider = TdxLiveProvider(client_factory=factory, request_interval=0, backoff_base=0)
    assert created == 0

    sectors = provider.list_sectors("concept")
    assert created == 1
    assert [(s.sector_id, s.sector_name, s.mapping_quality) for s in sectors] == [
        ("880501", "算力概念", "stable_id"),
        ("880502", "机器人", "stable_id"),
    ]
    provider.close()
    assert provider._client is None

    dup_provider = TdxLiveProvider(
        client=FakeMacClient(cal, duplicate_board=True),
        request_interval=0,
        backoff_base=0,
    )
    with pytest.raises(ValueError, match="duplicate TDX sector code"):
        dup_provider.list_sectors("concept")


def test_tdx_live_provider_finality_cutoff_and_incremental_count() -> None:
    cal = _make_trading_calendar(date(2026, 9, 1), 15)
    today = cal[-1]
    prev_day = cal[-2]
    client = FakeMacClient(cal)

    # Before 16:00 -> today is incomplete (available_at=None), prev_day is final (16:00)
    intraday_now = datetime(today.year, today.month, today.day, 15, 30, tzinfo=SHANGHAI)
    provider_intraday = TdxLiveProvider(
        client=client,
        request_interval=0,
        backoff_base=0,
        now_fn=lambda: intraday_now,
    )
    bars_before = provider_intraday.fetch_daily("concept", "880501", prev_day, today)
    assert [b.trade_date for b in bars_before] == [prev_day, today]
    assert bars_before[0].status == "final"
    assert bars_before[0].available_at == datetime(prev_day.year, prev_day.month, prev_day.day, 16, 0, tzinfo=SHANGHAI)
    assert bars_before[1].status == "incomplete"
    assert bars_before[1].available_at is None
    # Incremental count should be small (not full 65/800)
    assert client.kline_calls[-1]["count"] <= 15

    # After 16:00 -> today is final with 16:00 available_at
    close_now = datetime(today.year, today.month, today.day, 16, 5, tzinfo=SHANGHAI)
    provider_close = TdxLiveProvider(
        client=client,
        request_interval=0,
        backoff_base=0,
        now_fn=lambda: close_now,
    )
    bars_after = provider_close.fetch_daily("concept", "880501", prev_day, today)
    assert bars_after[1].status == "final"
    assert bars_after[1].available_at == datetime(today.year, today.month, today.day, 16, 0, tzinfo=SHANGHAI)


def test_tdx_live_provider_snapshot_reuses_listing_cache() -> None:
    cal = _make_trading_calendar(date(2026, 9, 1), 5)
    client = FakeMacClient(cal)
    provider = TdxLiveProvider(client=client, request_interval=0, backoff_base=0, listing_cache_ttl=30.0)

    provider.list_sectors("concept")
    snaps = provider.fetch_snapshot("concept")

    assert len(client.board_calls) == 1
    assert len(snaps) == 2
    assert snaps[0].sector_id == "880501"
    assert snaps[0].status == "realtime"
    assert snaps[0].pct_change == pytest.approx(100.0 * (120.0 / 115.0 - 1.0))


def test_tdx_live_provider_reconnects_on_transient_connection_error() -> None:
    cal = _make_trading_calendar(date(2026, 9, 1), 10)
    clients: list[FakeMacClient] = []

    def factory() -> FakeMacClient:
        c = FakeMacClient(cal, fail_first_kline=(len(clients) == 0))
        clients.append(c)
        return c

    close_now = datetime(cal[-1].year, cal[-1].month, cal[-1].day, 16, 10, tzinfo=SHANGHAI)
    provider = TdxLiveProvider(
        client_factory=factory,
        request_interval=0,
        max_retries=2,
        backoff_base=0,
        sleep=lambda _: None,
        now_fn=lambda: close_now,
    )
    bars = provider.fetch_daily("concept", "880501", cal[-2], cal[-1])
    assert len(bars) == 2
    assert len(clients) == 2
    assert clients[0].closed is True
    provider.close()
    assert clients[1].closed is True


def test_sync_with_tdx_live_provider_enforces_1600_finality_and_pit_replay(tmp_path) -> None:
    cal = _make_trading_calendar(date(2026, 9, 1), 10)
    today = cal[-1]
    prev_day = cal[-2]
    sync_dates = cal[-5:]
    db_path = tmp_path / "sectors.duckdb"
    repo = SectorRepository(db_path)

    try:
        # 1) Intraday at 15:30: today MUST NOT be written as final
        now_1530 = datetime(today.year, today.month, today.day, 15, 30, tzinfo=SHANGHAI)
        client_1 = FakeMacClient(cal)
        provider_1 = TdxLiveProvider(client=client_1, request_interval=0, backoff_base=0, now_fn=lambda: now_1530)
        res_1530 = sync(repo, provider_1, "concept", sync_dates, cal, now=now_1530)
        assert today.isoformat() in res_1530["incomplete_dates"]
        stored_dates_1 = {
            row[0]
            for row in repo.db.execute(
                "SELECT DISTINCT trade_date FROM sector_daily WHERE source='tdx' AND sector_type='concept'"
            ).fetchall()
        }
        assert today not in stored_dates_1
        assert prev_day in stored_dates_1

        # 2) Post-close at 16:05: incrementally fetches ONLY today (1 missing day)
        now_1605 = datetime(today.year, today.month, today.day, 16, 5, tzinfo=SHANGHAI)
        client_2 = FakeMacClient(cal)
        provider_2 = TdxLiveProvider(client=client_2, request_interval=0, backoff_base=0, now_fn=lambda: now_1605)
        res_1605 = sync(repo, provider_2, "concept", sync_dates, cal, now=now_1605)
        assert res_1605["incomplete_dates"] == []
        assert res_1605["bars"] == 2
        assert res_1605["fetched_sectors"] == 2
        assert all(call["count"] <= 15 for call in client_2.kline_calls)

        # PIT replay verification: 15:59 excludes today, 16:00 includes today
        df_1559 = repo.scoring_history(
            "tdx",
            "concept",
            sync_dates,
            as_of=datetime(today.year, today.month, today.day, 15, 59, tzinfo=SHANGHAI),
        )
        df_1600 = repo.scoring_history(
            "tdx",
            "concept",
            sync_dates,
            as_of=datetime(today.year, today.month, today.day, 16, 0, tzinfo=SHANGHAI),
        )
        assert today not in set(pd.to_datetime(df_1559["trade_date"]).dt.date)
        assert today in set(pd.to_datetime(df_1600["trade_date"]).dt.date)

        # 3) Second run at 16:10: pure skip, zero kline network calls
        now_1610 = datetime(today.year, today.month, today.day, 16, 10, tzinfo=SHANGHAI)
        client_3 = FakeMacClient(cal)
        provider_3 = TdxLiveProvider(client=client_3, request_interval=0, backoff_base=0, now_fn=lambda: now_1610)
        res_1610 = sync(repo, provider_3, "concept", sync_dates, cal, now=now_1610)
        assert res_1610["fetched_sectors"] == 0
        assert res_1610["skipped_sectors"] == 2
        assert client_3.kline_calls == []
    finally:
        repo.close()


def test_rotation_runner_duckdb_single_track_close_and_intraday(tmp_path) -> None:
    cal = _make_trading_calendar(date(2026, 8, 3), 32)
    close_day = cal[-2]
    intraday_day = cal[-1]

    bench_csv = tmp_path / "benchmark.csv"
    _write_benchmark_csv(bench_csv, cal[:-1])
    db_path = tmp_path / "sector_rotation.duckdb"
    data_root = tmp_path / "reports"
    output = data_root / "latest.html"
    metadata_path = data_root / "latest.json"

    # --- 1) Close run on T-1 at 16:10 (DuckDB single-track, zero bars_*.json) ---
    close_now = datetime(close_day.year, close_day.month, close_day.day, 16, 10, tzinfo=SHANGHAI)
    close_client = FakeMacClient(cal[:-1])
    close_provider = TdxLiveProvider(
        client=close_client,
        request_interval=0,
        backoff_base=0,
        now_fn=lambda: close_now,
    )
    close_res = rotation_runner.run(
        output,
        metadata_path,
        data_root,
        now=close_now,
        calendar=cal,
        sector_provider=close_provider,
        benchmark_path=bench_csv,
        benchmark_name="CSI300",
        db_path=db_path,
        config=Config(db_path=str(db_path)),
    )
    assert close_res["action"] == "generated", close_res
    assert close_res["report_status"] == "close"
    assert close_res["storage_mode"] == "duckdb"
    assert output.is_file()
    assert list(data_root.rglob("bars_*.json")) == []
    assert list(data_root.rglob("catalog_*.json")) == []

    meta_close = json.loads(metadata_path.read_text(encoding="utf-8"))
    assert meta_close["storage_mode"] == "duckdb"
    assert meta_close["close_trade_date"] == close_day.isoformat()

    repo = SectorRepository(db_path, read_only=True)
    try:
        max_dt_row = repo.db.execute(
            "SELECT MAX(trade_date), COUNT(*) FROM sector_daily WHERE source='tdx' AND status='final'"
        ).fetchone()
        assert max_dt_row[0] == close_day
        assert max_dt_row[1] > 0
    finally:
        repo.close()

    # --- 2) Intraday run on T at 10:30: reads T-1 from DuckDB + overlays T in memory ONLY ---
    intraday_now = datetime(intraday_day.year, intraday_day.month, intraday_day.day, 10, 30, tzinfo=SHANGHAI)
    intraday_client = FakeMacClient(cal)
    intraday_provider = TdxLiveProvider(
        client=intraday_client,
        request_interval=0,
        backoff_base=0,
        now_fn=lambda: intraday_now,
    )
    intraday_res = rotation_runner.run(
        output,
        metadata_path,
        data_root,
        now=intraday_now,
        calendar=cal,
        sector_provider=intraday_provider,
        benchmark_path=bench_csv,
        benchmark_name="CSI300",
        db_path=db_path,
        config=Config(db_path=str(db_path)),
    )
    assert intraday_res["action"] == "generated", intraday_res
    assert intraday_res["report_status"] == "intraday"
    assert intraday_res["storage_mode"] == "duckdb"
    # Intraday only fetches count=2 per sector (4 sectors total)
    assert len(intraday_client.kline_calls) == 4
    assert all(call["count"] == 2 for call in intraday_client.kline_calls)
    # Zero bars_*.json files written
    assert list(data_root.rglob("bars_*.json")) == []

    # DuckDB MUST NOT contain any rows for intraday_day
    repo = SectorRepository(db_path, read_only=True)
    try:
        today_cnt = repo.db.execute(
            "SELECT COUNT(*) FROM sector_daily WHERE trade_date=?",
            [intraday_day],
        ).fetchone()[0]
        assert today_cnt == 0
    finally:
        repo.close()

    # Hotspots stay anchored to T-1 close while HTML shows today's intraday date
    hotspots_payload = json.loads(Path(intraday_res["hotspots"]).read_text(encoding="utf-8"))
    assert hotspots_payload["trade_date"] == close_day.isoformat()
    assert hotspots_payload["intraday_date"] == intraday_day.isoformat()
    html_text = output.read_text(encoding="utf-8")
    assert intraday_day.isoformat() in html_text


def test_rotation_runner_intraday_cold_bootstraps_confirmed_db_and_dump_raw(tmp_path) -> None:
    cal = _make_trading_calendar(date(2026, 8, 3), 32)
    close_day = cal[-2]
    intraday_day = cal[-1]

    bench_csv = tmp_path / "benchmark.csv"
    _write_benchmark_csv(bench_csv, cal[:-1])
    db_path = tmp_path / "fresh.duckdb"
    data_root = tmp_path / "reports"
    output = data_root / "latest.html"
    metadata_path = data_root / "latest.json"

    intraday_now = datetime(intraday_day.year, intraday_day.month, intraday_day.day, 10, 30, tzinfo=SHANGHAI)
    client = FakeMacClient(cal)
    provider = TdxLiveProvider(
        client=client,
        request_interval=0,
        backoff_base=0,
        now_fn=lambda: intraday_now,
    )
    res = rotation_runner.run(
        output,
        metadata_path,
        data_root,
        now=intraday_now,
        calendar=cal,
        sector_provider=provider,
        dump_raw=True,
        benchmark_path=bench_csv,
        benchmark_name="CSI300",
        db_path=db_path,
        config=Config(db_path=str(db_path)),
    )
    assert res["action"] == "generated", res
    assert res["storage_mode"] == "duckdb"
    # dump_raw=True explicitly exports debug JSON files
    assert len(list(data_root.rglob("catalog_*.json"))) == 2
    assert len(list(data_root.rglob("bars_*.json"))) == 4

    # Cold bootstrap wrote confirmed <= T-1 to DuckDB and NEVER wrote intraday T
    repo = SectorRepository(db_path, read_only=True)
    try:
        max_dt = repo.db.execute("SELECT MAX(trade_date) FROM sector_daily").fetchone()[0]
        assert max_dt == close_day
    finally:
        repo.close()
