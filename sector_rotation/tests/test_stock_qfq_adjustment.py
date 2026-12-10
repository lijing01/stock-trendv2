"""Tests for Phase 2: dual-adjustment (NONE + QFQ) ex-rights handling across close & intraday."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip("duckdb")

from sector_rotation.services.breadth import StockDailyBar
from sector_rotation.services.intraday_selection import merge_intraday_stock_bars
from sector_rotation.services.members_sync import sync_members_and_stocks
from sector_rotation.services.stock_selector import screen_strong_stocks
from sector_rotation.storage.repository import SectorRepository


TZ = ZoneInfo("Asia/Shanghai")


def _trading_days(count: int = 80, start: date = date(2026, 8, 1)) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def test_ex_rights_10_for_10_split_triggers_targeted_qfq_refresh_and_preserves_limit_accuracy(tmp_path):
    days = _trading_days(80)
    prev_day = days[-2]
    ex_day = days[-1]

    # 600001: smooth uptrend from 16.00 to 20.00 on T-1, then 10-for-10 split on T
    # On T: ex-rights reference pre_close = 10.00, open = 10.10, close = 10.50 (+5.0%)
    s1_raw: list[dict] = []
    s1_qfq: list[dict] = []
    for i, d in enumerate(days[:-1]):
        raw_c = round(16.0 + (4.0 * i / (len(days) - 2)), 2)
        s1_raw.append({
            "datetime": f"{d.isoformat()} 15:00:00",
            "open": round(raw_c - 0.04, 2),
            "high": round(raw_c + 0.06, 2),
            "low": round(raw_c - 0.06, 2),
            "close": raw_c,
            "vol": 10000.0,
            "amount": 1.0e8,
        })
        qfq_c = round(raw_c * 0.5, 4)
        s1_qfq.append({
            "datetime": f"{d.isoformat()} 15:00:00",
            "open": round((raw_c - 0.04) * 0.5, 4),
            "high": round((raw_c + 0.06) * 0.5, 4),
            "low": round((raw_c - 0.06) * 0.5, 4),
            "close": qfq_c,
            "vol": 10000.0,
            "amount": 1.0e8,
        })
    # Day T (ex-rights day): raw == qfq == 10.50
    ex_bar = {
        "datetime": f"{ex_day.isoformat()} 15:00:00",
        "open": 10.10,
        "high": 10.60,
        "low": 10.05,
        "close": 10.50,
        "vol": 20000.0,
        "amount": 2.0e8,
    }
    s1_raw.append(ex_bar)
    s1_qfq.append(dict(ex_bar))

    # 600002: normal non-ex-rights uptrend stock
    s2_raw = [
        {
            "datetime": f"{d.isoformat()} 15:00:00",
            "open": round(15.0 + 0.05 * i, 2),
            "high": round(15.1 + 0.05 * i, 2),
            "low": round(14.95 + 0.05 * i, 2),
            "close": round(15.05 + 0.05 * i, 2),
            "vol": 10000.0,
            "amount": 2.0e8 if i == len(days) - 1 else 1.0e8,
        }
        for i, d in enumerate(days)
    ]

    class _DualAdjustClient:
        def __init__(self, *, is_ex_day: bool):
            self.is_ex_day = is_ex_day
            self.calls: list[tuple[str, int, str]] = []

        def get_board_list(self, board_type, count=2000):
            return [{"code": "880101" if "GN" in str(board_type) else "880201", "name": "板块"}]

        def get_board_members(self, sector_id):
            return [
                {"code": "600001", "name": "送转龙头", "market": 1},
                {"code": "600002", "name": "常规中军", "market": 1},
            ]

        def get_stock_quotes_list(self, category, count=6500):
            if not self.is_ex_day:
                return []
            return [
                {"code": "600001", "pre_close": 10.00},  # exchange ex-rights pre_close vs 20.00 raw close!
                {"code": "600002", "pre_close": s2_raw[-2]["close"]},
            ]

        def get_stock_kline(self, market, code, period=None, count=80, adjust=None):
            adj_label = str(adjust).lower()
            self.calls.append((code, int(count), adj_label))
            if not self.is_ex_day:
                rows = s1_raw[:-1] if code == "600001" else s2_raw[:-1]
                return rows[-int(count):]
            if code == "600001":
                rows = s1_qfq if "qfq" in adj_label else s1_raw
                return rows[-int(count):]
            return s2_raw[-int(count):]

    repo = SectorRepository(tmp_path / "qfq.duckdb")
    try:
        # 1) Seed up to T-1 (before split)
        prev_now = datetime(prev_day.year, prev_day.month, prev_day.day, 16, 10, tzinfo=TZ)
        sync_members_and_stocks(
            repo,
            trade_date=prev_day,
            trading_days=days[:-1],
            client=_DualAdjustClient(is_ex_day=False),
            now=prev_now,
            bars=80,
            sleep_fn=lambda _: None,
        )

        # 2) Sync on ex-rights day T
        ex_now = datetime(ex_day.year, ex_day.month, ex_day.day, 16, 10, tzinfo=TZ)
        ex_client = _DualAdjustClient(is_ex_day=True)
        res = sync_members_and_stocks(
            repo,
            trade_date=ex_day,
            trading_days=days,
            client=ex_client,
            now=ex_now,
            bars=80,
            sleep_fn=lambda _: None,
        )

        # 600001 triggered targeted QFQ full refresh; 600002 stayed fast incremental with ZERO QFQ calls
        assert res["stocks_ex_rights_refreshed"] == 1
        assert res["stocks_full_refreshed"] == 1
        assert res["stocks_incremental"] == 1

        calls_600002 = [c for c in ex_client.calls if c[0] == "600002"]
        assert len(calls_600002) == 1
        assert calls_600002[0][1] == 3
        assert "qfq" not in calls_600002[0][2]

        calls_600001 = [c for c in ex_client.calls if c[0] == "600001"]
        assert any("qfq" in adj and cnt == 80 for _, cnt, adj in calls_600001)

        # Check DuckDB stored values for 600001 on T-1 and T
        df = repo.stock_daily_history("tdx", [prev_day, ex_day], stock_codes=["600001"], as_of=ex_now)
        assert len(df) == 2
        row_prev = df[df["trade_date"].dt.date == prev_day].iloc[0]
        row_ex = df[df["trade_date"].dt.date == ex_day].iloc[0]

        # Raw NONE close preserved for historical fidelity; QFQ close rescaled to 10.00!
        assert row_prev["close"] == pytest.approx(20.00)
        assert row_prev["qfq_close"] == pytest.approx(10.00)
        assert row_prev["adj_factor"] == pytest.approx(0.50)

        # Ex-rights day uses exchange pre_close=10.00 -> +5% gain, NOT -47.5% crash/limit-down!
        assert row_ex["close"] == pytest.approx(10.50)
        assert row_ex["pre_close"] == pytest.approx(10.00)
        assert row_ex["pct_change"] == pytest.approx(0.05)
        assert bool(row_ex["is_limit_down"]) is False
        assert bool(row_ex["is_limit_up"]) is False
        assert row_ex["qfq_close"] == pytest.approx(10.50)
        assert row_ex["adj_factor"] == pytest.approx(1.0)

        # Breadth MA20 must recognize 600001 is ABOVE rising MA20 (not broken by 20->10 raw drop)
        breadth = repo.sector_breadth_on_date("tdx", "concept", ex_day, as_of=ex_now)
        assert breadth.iloc[0]["above_ma20_up_ratio"] == pytest.approx(1.0)
        assert breadth.iloc[0]["up_ratio"] == pytest.approx(1.0)
    finally:
        repo.close()


def test_stock_selector_uses_qfq_for_trend_and_rs_across_split():
    days = _trading_days(70)
    as_of = days[-1]
    split_idx = len(days) - 4  # 10-for-10 split occurred 3 days ago

    def make_split_stock(code: str, name: str) -> list[StockDailyBar]:
        bars: list[StockDailyBar] = []
        for i, d in enumerate(days):
            qfq_c = round(10.0 + 0.08 * i, 4)
            is_pre_split = i < split_idx
            factor = 0.5 if is_pre_split else 1.0
            raw_c = round(qfq_c / factor, 2)
            prev_qfq = round(10.0 + 0.08 * (i - 1), 4) if i > 0 else qfq_c
            pre_close = round(prev_qfq / factor, 2)
            bars.append(
                StockDailyBar(
                    stock_code=code,
                    stock_name=name,
                    market=1,
                    trade_date=d,
                    open=round(raw_c * 0.995, 2),
                    high=round(raw_c * 1.01, 2),
                    low=round(raw_c * 0.99, 2),
                    close=raw_c,
                    pre_close=pre_close,
                    volume=50000.0,
                    amount=5.0e8,
                    pct_change=raw_c / pre_close - 1.0,
                    list_date=days[0],
                    qfq_open=round(qfq_c * 0.995, 4),
                    qfq_high=round(qfq_c * 1.01, 4),
                    qfq_low=round(qfq_c * 0.99, 4),
                    qfq_close=qfq_c,
                    adj_factor=factor,
                )
            )
        return bars

    # Add a weak flat peer so percentile RS works cleanly
    weak_bars = [
        StockDailyBar(
            stock_code="600009",
            stock_name="弱势对照",
            market=1,
            trade_date=d,
            open=10.0,
            high=10.1,
            low=9.9,
            close=10.0 - 0.01 * i,
            pre_close=10.0 - 0.01 * max(i - 1, 0),
            volume=50000.0,
            amount=4.0e8,
            list_date=days[0],
        )
        for i, d in enumerate(days)
    ]

    results, _ = screen_strong_stocks(
        {"600001": make_split_stock("600001", "除权强股"), "600009": weak_bars},
        days,
        as_of=as_of,
        rs_min_percentile=50.0,
        min_listing_bars=60,
        min_liquidity_quantile=0.0,
    )
    r = results["600001"]
    assert r.tradable is True
    assert r.r5 is not None and r.r5 > 0
    assert r.r10 is not None and r.r10 > 0
    assert r.trend_passed is True
    assert r.passed is True
    # Displayed price is the real raw price (~15.52), while MA20 is continuous in QFQ space (~14.76)
    assert r.close == pytest.approx(10.0 + 0.08 * (len(days) - 1), rel=1e-3)
    assert r.ma20 is not None and r.ma20 < r.close


def test_intraday_merge_rescales_historical_qfq_on_live_ex_rights_day():
    days = _trading_days(25)
    intraday_day = days[-1]
    hist_days = days[:-1]

    hist_bars = [
        StockDailyBar(
            stock_code="600001",
            stock_name="除权股",
            market=1,
            trade_date=d,
            open=19.8 + 0.01 * i,
            high=20.1 + 0.01 * i,
            low=19.7 + 0.01 * i,
            close=round(19.77 + 0.01 * i, 2),
            pre_close=round(19.76 + 0.01 * i, 2),
            volume=10000.0,
            amount=2.0e8,
            qfq_open=19.8 + 0.01 * i,
            qfq_high=20.1 + 0.01 * i,
            qfq_low=19.7 + 0.01 * i,
            qfq_close=round(19.77 + 0.01 * i, 2),
            adj_factor=1.0,
        )
        for i, d in enumerate(hist_days)
    ]
    # T-1 raw close is 20.00
    assert hist_bars[-1].close == pytest.approx(20.00)

    # Today live quote: 10-for-10 ex-rights -> pre_close=10.00, close=10.60 (+6%)
    quotes = [
        {
            "code": "600001",
            "name": "除权股",
            "market": 1,
            "pre_close": 10.00,
            "open": 10.10,
            "high": 10.70,
            "low": 10.05,
            "close": 10.60,
            "vol": 15000.0,
            "amount": 5.0e7,
        }
    ]
    merged, _ = merge_intraday_stock_bars(
        {"600001": hist_bars},
        quotes,
        intraday_date=intraday_day,
        projection_factor=4.0,
    )
    series = merged["600001"]
    assert len(series) == len(days)
    # T-1 raw close preserved as 20.00, while in-memory QFQ close rescaled to 10.00
    assert series[-2].close == pytest.approx(20.00)
    assert series[-2].qfq_close == pytest.approx(10.00)
    assert series[-2].adj_factor == pytest.approx(0.50)
    # Today live bar has +6% return, not limit-down, and QFQ close = 10.60
    today_bar = series[-1]
    assert today_bar.close == pytest.approx(10.60)
    assert today_bar.qfq_close == pytest.approx(10.60)
    assert today_bar.pct_change == pytest.approx(0.06)
    assert today_bar.is_limit_down is False
