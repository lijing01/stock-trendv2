"""Offline unit and PIT-causality tests for M1 (PIT members, stock daily, real breadth)."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
import pytest

pytest.importorskip("duckdb")

from sector_rotation.services.breadth import (
    StockDailyBar,
    compute_sector_breadth,
    detect_limit_flags,
    infer_price_limit_ratio,
)
from sector_rotation.services.members_sync import sync_members_and_stocks
from sector_rotation.storage.repository import SectorRepository


TZ = ZoneInfo("Asia/Shanghai")


def _trading_days(n: int = 30, start: date = date(2026, 10, 1)) -> list[date]:
    return [start + timedelta(days=i) for i in range(n)]


def test_price_limit_rules_and_exact_cent_rounding():
    # Main board 10%: 10.00 -> 11.00 / 9.00
    assert infer_price_limit_ratio("600519", "贵州茅台", market=1) == 0.10
    assert detect_limit_flags("600519", 11.00, 10.00, stock_name="贵州茅台", market=1) == (True, False)
    assert detect_limit_flags("600519", 9.00, 10.00, stock_name="贵州茅台", market=1) == (False, True)
    assert detect_limit_flags("600519", 10.99, 10.00, stock_name="贵州茅台", market=1) == (False, False)

    # ChiNext / STAR 20%: 10.00 -> 12.00
    assert infer_price_limit_ratio("300750", "宁德时代", market=0) == 0.20
    assert infer_price_limit_ratio("688981", "中芯国际", market=1) == 0.20
    assert detect_limit_flags("300750", 12.00, 10.00, stock_name="宁德时代", market=0) == (True, False)
    assert detect_limit_flags("688981", 11.00, 10.00, stock_name="中芯国际", market=1) == (False, False)

    # BSE 30%: 10.00 -> 13.00
    assert infer_price_limit_ratio("830799", "北交测试", market=2) == 0.30
    assert infer_price_limit_ratio("920001", "北交新码", market=2) == 0.30
    assert detect_limit_flags("830799", 13.00, 10.00, stock_name="北交测试", market=2) == (True, False)

    # Main board ST 5%: 10.00 -> 10.50 / 9.50
    assert infer_price_limit_ratio("600001", "*ST测试", market=1) == 0.05
    assert detect_limit_flags("600001", 10.50, 10.00, stock_name="*ST测试", market=1) == (True, False)
    assert detect_limit_flags("600001", 9.50, 10.00, stock_name="*ST测试", market=1) == (False, True)

    # Suspended stock never counts as limit up/down
    assert detect_limit_flags("600519", 11.00, 10.00, is_suspended=True) == (False, False)


def test_compute_sector_breadth_metrics_and_no_lookahead():
    days = _trading_days(25)
    as_of = days[22]  # 23rd day; days[23], days[24] are future!

    def make_series(code: str, name: str, closes: list[float], amounts: list[float], *, suspend_on: date | None = None):
        bars = []
        for idx, day in enumerate(days):
            pre = closes[idx - 1] if idx > 0 else closes[0]
            vol = 0.0 if day == suspend_on else 1000.0
            amt = 0.0 if day == suspend_on else amounts[idx]
            bars.append(
                StockDailyBar(
                    stock_code=code,
                    stock_name=name,
                    market=1,
                    trade_date=day,
                    open=pre,
                    high=max(pre, closes[idx]),
                    low=min(pre, closes[idx]),
                    close=closes[idx],
                    pre_close=pre,
                    volume=vol,
                    amount=amt,
                )
            )
        return bars

    # S1: steady uptrend, limit-up (+10%) on as_of, surging amount (200 > 100), close > MA20 & MA20 rising
    c1 = [10.0 + 0.1 * i for i in range(25)]
    c1[22] = round(c1[21] * 1.10, 2)  # exact 10% limit up on as_of
    a1 = [100.0] * 22 + [250.0, 100.0, 100.0]

    # S2: uptrend (+2% on as_of), shrinking amount (80 < 100), close > MA20 & MA20 rising
    c2 = [10.0 + 0.05 * i for i in range(25)]
    c2[22] = round(c2[21] * 1.02, 2)
    a2 = [100.0] * 22 + [80.0, 100.0, 100.0]

    # S3: downtrend (-3% on as_of), below MA20 & MA20 falling; future bar surges (must be ignored!)
    c3 = [20.0 - 0.1 * i for i in range(25)]
    c3[22] = round(c3[21] * 0.97, 2)
    c3[23] = 50.0  # future bar should not leak!
    a3 = [100.0] * 22 + [300.0, 900.0, 900.0]

    # S4: suspended on as_of -> excluded from valid_member_count
    c4 = [10.0] * 25
    a4 = [100.0] * 25

    stock_bars = {
        "600001": make_series("600001", "龙头A", c1, a1),
        "600002": make_series("600002", "中军B", c2, a2),
        "600003": make_series("600003", "弱股C", c3, a3),
        "600004": make_series("600004", "停牌D", c4, a4, suspend_on=as_of),
    }
    members = {"GN001": ["600001", "600002", "600003", "600004"]}

    result = compute_sector_breadth("tdx", "concept", members, stock_bars, days, as_of=as_of)
    assert len(result) == 1
    b = result[0]
    assert b.member_count == 4
    assert b.valid_member_count == 3
    assert b.breadth_coverage == pytest.approx(0.75)
    assert b.up_ratio == pytest.approx(2 / 3)
    assert b.limit_up_ratio == pytest.approx(1 / 3)
    assert b.median_pct_change == pytest.approx(c2[22] / c2[21] - 1.0)
    assert b.vol_up_ratio == pytest.approx(1 / 3)  # only S1 has pct>0 and amount>5d avg
    assert b.above_ma20_up_ratio == pytest.approx(2 / 3)  # S1 & S2


def test_pit_members_cutoff_and_explicit_static_replay_guard(tmp_path):
    repo = SectorRepository(tmp_path / "pit.duckdb")
    try:
        d1, d2 = date(2026, 12, 4), date(2026, 12, 7)
        t_d2_close = datetime(2026, 12, 7, 16, 10, tzinfo=TZ)
        t_d2_before = datetime(2026, 12, 7, 15, 0, tzinfo=TZ)

        repo.upsert_sector_members_snapshot([
            {
                "source": "tdx", "sector_type": "concept", "sector_id": "880001",
                "stock_code": "600001", "stock_name": "甲", "market": 1,
                "trade_date": d2, "observed_at": t_d2_close, "available_at": t_d2_close,
            },
        ])

        # Querying d2 before available_at must return empty / missing_pit_members
        df_before, status_before = repo.sector_members_on_date("tdx", "concept", d2, as_of=t_d2_before)
        assert df_before.empty
        assert status_before == "missing_pit_members"

        # Querying d2 at/after available_at returns pit_exact
        df_after, status_after = repo.sector_members_on_date("tdx", "concept", d2, as_of=t_d2_close)
        assert len(df_after) == 1
        assert status_after == "pit_exact"

        # Querying historical d1 without snapshot MUST refuse silent backfill
        df_hist, status_hist = repo.sector_members_on_date("tdx", "concept", d1, allow_static_members_replay=False)
        assert df_hist.empty
        assert status_hist == "missing_pit_members"

        # Only explicit allow_static_members_replay=True returns replay tagged static_members_replay
        df_replay, status_replay = repo.sector_members_on_date("tdx", "concept", d1, allow_static_members_replay=True)
        assert len(df_replay) == 1
        assert status_replay == "static_members_replay"
        assert df_replay.iloc[0]["pit_status"] == "static_members_replay"
    finally:
        repo.close()


def test_members_sync_enforces_close_cutoff_and_persists_breadth(tmp_path):
    days = _trading_days(25, start=date(2026, 11, 1))
    trade_day = days[-1]

    class FakeTdxClient:
        def get_board_list(self, board_type, count=2000):
            if "GN" in str(board_type):
                return [{"code": "880101", "name": "AI算力"}]
            return [{"code": "880201", "name": "通信设备"}]

        def get_board_members(self, board_symbol):
            return [
                {"code": "600001", "name": "龙头A", "market": 1},
                {"code": "300001", "name": "创业B", "market": 0},
            ]

        def get_stock_quotes_list(self, category, count=6500, fields=None):
            return [
                {
                    "code": "600001", "name": "龙头A", "market": 1,
                    "open": 12.3, "high": 12.5, "low": 12.2, "close": 12.4,
                    "pre_close": 12.3, "vol": 10_000.0, "amount": 250_000.0,
                    "main_net_amount": 10_000.0,
                    "server_update_date": int(trade_day.strftime("%Y%m%d")),
                    "server_update_time": 153300,
                },
                {
                    "code": "300001", "name": "创业B", "market": 0,
                    "open": 12.3, "high": 12.5, "low": 12.2, "close": 12.4,
                    "pre_close": 12.3, "vol": 10_000.0, "amount": 250_000.0,
                    "main_net_amount": 20_000.0,
                    "server_update_date": int(trade_day.strftime("%Y%m%d")),
                    "server_update_time": 153300,
                },
            ]

        def get_stock_kline(self, market, code, period=None, count=80, adjust=None):
            return [
                {
                    "datetime": f"{d.isoformat()} 15:00:00",
                    "open": 10.0 + 0.1 * i,
                    "high": 10.2 + 0.1 * i,
                    "low": 9.9 + 0.1 * i,
                    "close": 10.1 + 0.1 * i,
                    "vol": 10000.0,
                    "amount": 100000.0 if i < 24 else 250000.0,
                }
                for i, d in enumerate(days)
            ]

    repo = SectorRepository(tmp_path / "sync.duckdb")
    try:
        # Before 16:00 close confirmation must raise ValueError
        intraday_now = datetime(trade_day.year, trade_day.month, trade_day.day, 14, 30, tzinfo=TZ)
        with pytest.raises(ValueError, match="16:00"):
            sync_members_and_stocks(
                repo,
                trade_date=trade_day,
                trading_days=days,
                client=FakeTdxClient(),
                now=intraday_now,
            )

        # After 16:00 succeeds and writes PIT members, stock_daily, and sector_breadth_daily
        close_now = datetime(trade_day.year, trade_day.month, trade_day.day, 16, 15, tzinfo=TZ)
        summary = sync_members_and_stocks(
            repo,
            trade_date=trade_day,
            trading_days=days,
            client=FakeTdxClient(),
            now=close_now,
            raw_snapshot_dir=tmp_path / "raw_snap",
        )
        assert summary["stocks_succeeded"] == 2
        assert summary["stocks_failed"] == 0
        assert summary["breadth_rows_written"] == 2
        assert summary["sector_capital"]["written"] is True
        assert (tmp_path / "raw_snap" / f"members_GN_{trade_day.isoformat()}.json").is_file()

        members_df, pit_status = repo.sector_members_on_date("tdx", "concept", trade_day, as_of=close_now)
        assert pit_status == "pit_exact"
        assert members_df["stock_code"].tolist() == ["300001", "600001"]

        breadth_df = repo.sector_breadth_on_date("tdx", "concept", trade_day, as_of=close_now)
        assert len(breadth_df) == 1
        assert breadth_df.iloc[0]["up_ratio"] == pytest.approx(1.0)
        assert breadth_df.iloc[0]["vol_up_ratio"] == pytest.approx(1.0)
        assert breadth_df.iloc[0]["above_ma20_up_ratio"] == pytest.approx(1.0)

        concept_capital = repo.sector_capital_on_date("tdx", "concept", trade_day, as_of=close_now)
        industry_capital = repo.sector_capital_on_date("tdx", "industry", trade_day, as_of=close_now)
        assert concept_capital[0]["sector_name"] == "AI算力"
        assert industry_capital[0]["sector_name"] == "通信设备"
    finally:
        repo.close()
