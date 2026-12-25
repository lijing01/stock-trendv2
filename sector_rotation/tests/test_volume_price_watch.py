"""Comprehensive tests for Volume-Price Pattern Watchlist Top 20."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import hashlib
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo

import pytest

from sector_rotation.services import rotation_runner
from sector_rotation.services.intraday_selection import IntradayMarketSnapshot
from sector_rotation.services.rotation_report import render_report
from sector_rotation.services.stock_chart import build_stock_chart_bundle
from sector_rotation.services.stock_selector import StockDailyBar
from sector_rotation.services.volume_price_payoff import (
    build_experimental_watch_selection,
    compute_payoff_metrics,
    compute_space_risk_metrics,
    evaluate_intraday_close_retention,
    paired_block_bootstrap,
    simulate_equal_budget_portfolio,
    simulate_trade,
)
from sector_rotation.services.volume_price_watch import (
    VP_WATCH_BASELINE_VERSION,
    VP_WATCH_EXPERIMENTAL_VERSION,
    VolumePriceWatchConfig,
    build_volume_price_watch,
    detect_volume_unit,
    evaluate_path_a,
    evaluate_path_b,
    merge_intraday_bars_for_watch,
    replay_volume_price_watch_duckdb,
    resolve_volume_price_watch,
)
from sector_rotation.storage.repository import SectorRepository


SHANGHAI = ZoneInfo("Asia/Shanghai")


def _make_calendar(n: int = 75, start: date = date(2026, 7, 1)) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < n:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _bar(
    code: str,
    day: date,
    *,
    o: float,
    h: float,
    l: float,
    c: float,
    pre: float,
    vol_shares: float = 1_000_000.0,
    name: str | None = None,
    market: int = 0,
    is_suspended: bool = False,
    is_st: bool = False,
    qfq_scale: float = 1.0,
) -> StockDailyBar:
    avg_p = (o + h + l + c) / 4.0
    amt = vol_shares * avg_p
    pct = (c / pre - 1.0) if pre > 0 else 0.0
    return StockDailyBar(
        stock_code=code,
        trade_date=day,
        open=o,
        high=h,
        low=l,
        close=c,
        pre_close=pre,
        volume=vol_shares,
        amount=amt,
        pct_change=pct,
        stock_name=name or f"测试{code}",
        market=market,
        is_st=is_st,
        is_suspended=is_suspended,
        qfq_open=o * qfq_scale,
        qfq_high=h * qfq_scale,
        qfq_low=l * qfq_scale,
        qfq_close=c * qfq_scale,
        adj_factor=qfq_scale,
    )


def _make_path_a_series(
    code: str,
    days: list[date],
    *,
    bg_mode: str = "sideways",
    bg_amp: float = 0.08,
    bg_ret: float = 0.01,
    today_pct: float = 0.02,
    today_vol_ratio: float = 2.2,
    today_close_pos: float = 0.85,
    today_close_gt_open: bool = True,
    base_vol: float = 1_000_000.0,
    base_price: float = 10.0,
) -> list[StockDailyBar]:
    """Build 70+ bar series matching Path A with configurable boundary parameters."""
    n = len(days)
    t_idx = n - 1
    bg_start = t_idx - 20
    bars: list[StockDailyBar] = []
    prev_c = base_price

    for idx, d in enumerate(days):
        if idx < bg_start:
            c = base_price
            bars.append(_bar(code, d, o=c * 0.995, h=c * 1.005, l=c * 0.995, c=c, pre=prev_c, vol_shares=base_vol))
            prev_c = c
        elif idx < t_idx:
            pos = idx - bg_start  # 0..19
            if bg_mode == "sideways":
                # Keep highs/lows strictly within [base_price, base_price*(1+bg_amp)]
                # First close = base_price, last close = base_price*(1+bg_ret)
                c = base_price * (1.0 + bg_ret * (pos / 19.0))
                h = base_price * (1.0 + bg_amp) if pos == 10 else max(c, base_price * 1.005)
                l = base_price if pos == 5 else min(c, base_price * 1.002)
                o = min(max(c * 0.999, l), h)
            else:
                # Downtrend: first close = base_price, last close = base_price*(1+bg_ret)
                # Ensure last close is in lower half unless caller sets bg_ret > -0.05
                c = base_price * (1.0 + bg_ret * (pos / 19.0))
                h = base_price if pos == 0 else c * 1.005
                l = base_price * (1.0 + bg_ret) * 0.99 if pos == 19 else c * 0.995
                o = min(max(c * 1.001, l), h)
            bars.append(_bar(code, d, o=o, h=h, l=l, c=c, pre=prev_c, vol_shares=base_vol))
            prev_c = c
        else:
            c = prev_c * (1.0 + today_pct)
            # Construct [l, h] so (c - l) / (h - l) == today_close_pos
            span = max(0.20, c * 0.03)
            l = c - today_close_pos * span
            h = l + span
            o = (c - 0.05) if today_close_gt_open else (c + 0.05)
            o = min(max(o, l), h)
            bars.append(_bar(code, d, o=o, h=h, l=l, c=c, pre=prev_c, vol_shares=base_vol * today_vol_ratio))
    return bars


def _make_path_b_series(
    code: str,
    days: list[date],
    *,
    surge_return: float = 0.14,
    surge_up_vol_ratio: float = 1.8,
    surge_peak_vol_ratio: float = 2.0,
    pullback_days: int = 3,
    retracement: float = 0.28,
    pullback_vol_ratio: float = 0.55,
    today_vol_ratio: float | None = None,
    base_vol: float = 1_000_000.0,
    base_price: float = 10.0,
    climax_drop_in_pullback: bool = False,
    break_ma20: bool = False,
    falling_ma20: bool = False,
    pullback_last_day_green: bool = False,
) -> list[StockDailyBar]:
    """Build 70+ bar series matching Path B with configurable parameters."""
    n = len(days)
    t_idx = n - 1
    peak_idx = t_idx - pullback_days
    surge_days = 3
    base_idx = peak_idx - surge_days
    bars: list[StockDailyBar] = []
    prev_c = base_price
    peak_price = base_price * (1.0 + surge_return)
    today_price = peak_price - retracement * (peak_price - base_price)
    u_vol = base_vol * surge_up_vol_ratio
    pb_vol = u_vol * pullback_vol_ratio
    today_v = u_vol * (today_vol_ratio if today_vol_ratio is not None else pullback_vol_ratio)

    for idx, d in enumerate(days):
        if idx <= base_idx:
            # Flat at base_price (or gentle drift up to base_idx-6, then flat so base_idx is exact tie winner)
            if falling_ma20:
                # Place a high close at t_idx - 20 (which drops out of MA20 on day T) so MA20 falls > 0.2%
                c = base_price * 1.40 if idx <= t_idx - 20 else base_price
            elif idx <= base_idx - 5:
                c = base_price * 0.96
            else:
                c = base_price
            bars.append(_bar(code, d, o=c * 0.995, h=c * 1.005, l=c * 0.995, c=c, pre=prev_c, vol_shares=base_vol))
            prev_c = c
        elif idx <= peak_idx:
            step = idx - base_idx  # 1..surge_days
            c = base_price + (peak_price - base_price) * (step / surge_days)
            if step == surge_days:
                # Choose vol so average over surge_days equals u_vol while max hits surge_peak_vol_ratio
                v = base_vol * surge_peak_vol_ratio
            else:
                rem = max(surge_days - 1, 1)
                v = max(base_vol * 0.5, (u_vol * surge_days - base_vol * surge_peak_vol_ratio) / rem)
            bars.append(_bar(code, d, o=prev_c * 1.001, h=c * 1.008, l=prev_c * 0.998, c=c, pre=prev_c, vol_shares=v))
            prev_c = c
        else:
            step = idx - peak_idx  # 1..pullback_days
            if step < pullback_days:
                if climax_drop_in_pullback and step == 1:
                    c = prev_c * 0.94  # -6% climax dump
                    v = u_vol * 1.05
                elif pullback_last_day_green and step == pullback_days - 1:
                    # Dip slightly below today_price so final day closes slightly green while keeping R
                    c = today_price * 0.99
                    v = pb_vol
                else:
                    c = peak_price - (peak_price - today_price) * (step / pullback_days)
                    v = pb_vol
            else:
                c = (base_price * 0.88) if break_ma20 else today_price
                v = today_v
            o = min(prev_c, c) if (pullback_last_day_green and step == pullback_days) else max(prev_c, c)
            h = max(o, c) * 1.005
            l = min(o, c) * 0.995
            bars.append(_bar(code, d, o=o, h=h, l=l, c=c, pre=prev_c, vol_shares=v))
            prev_c = c
    return bars


def _index_bars(bars: list[StockDailyBar]) -> dict[date, StockDailyBar]:
    return {b.trade_date: b for b in bars}


def test_path_a_boundaries_t_exclusion_and_long_upper_shadow():
    days = _make_calendar(75)

    # Valid sideways Path A
    ok_bars = _make_path_a_series("000001", days, bg_amp=0.12, bg_ret=0.05, today_pct=0.005, today_vol_ratio=1.5, today_close_pos=0.65)
    ev = evaluate_path_a(_index_bars(ok_bars), days)
    assert ev.passed is True
    assert ev.background == "sideways"
    assert "横盘 20 日" in ev.reason and "今日放量" in ev.reason

    # Amplitude > 12% fails sideways
    fail_amp = _make_path_a_series("000002", days, bg_amp=0.125, bg_ret=0.01)
    assert evaluate_path_a(_index_bars(fail_amp), days).passed is False

    # Return outside [-5%, 5%] fails sideways
    fail_ret = _make_path_a_series("000003", days, bg_amp=0.08, bg_ret=0.055)
    assert evaluate_path_a(_index_bars(fail_ret), days).passed is False

    # Valid downtrend Path A (-15%, lower half)
    ok_dn = _make_path_a_series("000004", days, bg_mode="downtrend", bg_ret=-0.15, today_pct=0.035, today_vol_ratio=4.0, today_close_pos=0.70)
    ev_dn = evaluate_path_a(_index_bars(ok_dn), days)
    assert ev_dn.passed is True
    assert ev_dn.background == "downtrend"

    # High-volume stagnation / long upper shadow (L = 0.64 < 0.65) rejected
    long_shadow = _make_path_a_series("000005", days, today_close_pos=0.64)
    assert evaluate_path_a(_index_bars(long_shadow), days).passed is False

    # Close <= Open rejected even when pct_change > 0.5%
    red_fake = _make_path_a_series("000006", days, today_pct=0.02, today_close_gt_open=False)
    assert evaluate_path_a(_index_bars(red_fake), days).passed is False

    # Extreme volume ratio (> 4.0) or insufficient (< 1.5) rejected
    assert evaluate_path_a(_index_bars(_make_path_a_series("000007", days, today_vol_ratio=1.49)), days).passed is False
    assert evaluate_path_a(_index_bars(_make_path_a_series("000008", days, today_vol_ratio=4.01)), days).passed is False

    # Verify T NEVER enters 5-day avg volume or 20-day background!
    # If T entered 5-day avg vol, a 2.0x true ratio would become 2.0 / ((4 + 2)/5) = 1.667 instead of 2.0.
    t_excl = _make_path_a_series("000009", days, bg_amp=0.08, today_pct=0.02, today_vol_ratio=2.0)
    ev_t = evaluate_path_a(_index_bars(t_excl), days)
    assert ev_t.passed is True
    assert ev_t.vol_ratio_5d == pytest.approx(2.0, abs=1e-6)
    assert ev_t.bg_amplitude == pytest.approx(0.08, abs=1e-4)


def test_path_b_boundaries_climax_drop_support_break_and_green_final_day():
    days = _make_calendar(75)

    # Valid Path B (including slight green last pullback day)
    ok_b = _make_path_b_series(
        "000010", days,
        surge_return=0.14, surge_up_vol_ratio=1.8, surge_peak_vol_ratio=2.0,
        pullback_days=3, retracement=0.25, pullback_vol_ratio=0.55,
        pullback_last_day_green=True,
    )
    ev_ok = evaluate_path_b(_index_bars(ok_b), days)
    assert ev_ok.passed is True
    assert ev_ok.pullback_days == 3
    assert ev_ok.retracement == pytest.approx(0.25, abs=1e-4)

    # High-volume dump during pullback (<= -5% & vol >= U) rejected
    climax = _make_path_b_series("000011", days, climax_drop_in_pullback=True)
    assert evaluate_path_b(_index_bars(climax), days).passed is False

    # Broken MA20 support rejected
    broken = _make_path_b_series("000012", days, break_ma20=True)
    assert evaluate_path_b(_index_bars(broken), days).passed is False

    # Falling MA20 (< 99.8% of prev MA20) rejected
    falling = _make_path_b_series("000013", days, falling_ma20=True)
    assert evaluate_path_b(_index_bars(falling), days).passed is False

    # Retracement > 50% rejected
    deep_r = _make_path_b_series("000014", days, retracement=0.52)
    assert evaluate_path_b(_index_bars(deep_r), days).passed is False

    # Pullback volume ratio > 0.75 or today volume > 0.80 * U rejected
    no_shrink = _make_path_b_series("000015", days, pullback_vol_ratio=0.76)
    assert evaluate_path_b(_index_bars(no_shrink), days).passed is False
    today_heavy = _make_path_b_series("000016", days, pullback_vol_ratio=0.60, today_vol_ratio=0.82)
    assert evaluate_path_b(_index_bars(today_heavy), days).passed is False


def test_dual_hit_no_score_stacking_tie_break_zero_hit_and_top20_truncation():
    days = _make_calendar(75)
    as_of = days[-1]

    # 1. Dual hit (A+B): sideways 20d background (amp <= 12%, |ret| <= 5%) + surge >= 8% + pullback + today rebound
    dual_bars: list[StockDailyBar] = []
    t_idx = len(days) - 1  # 74
    bg_start = t_idx - 20  # 54
    prev_c = 10.0
    for idx, d in enumerate(days):
        if idx <= t_idx - 5:  # 0..69: steady at 10.00 (base_idx = 69, close = 10.00)
            c = 10.00
            v = 1_000_000.0
            o, h, l = 10.00, 10.05, 9.95
        elif idx == t_idx - 4:  # surge day 1 (idx 70)
            c = 10.45
            v = 5_000_000.0
            o, h, l = 10.05, 10.50, 10.00
        elif idx == t_idx - 3:  # surge peak day (idx 71): +9.0% >= 8%, U = 5M (5x base), 20d amp = 10.95/9.95 - 1 = 10.05% <= 12%
            c = 10.90
            v = 5_000_000.0
            o, h, l = 10.50, 10.95, 10.45
        elif idx == t_idx - 2:  # pullback day 1 (idx 72)
            c = 10.55
            v = 1_000_000.0
            o, h, l = 10.80, 10.85, 10.50
        elif idx == t_idx - 1:  # pullback day 2 (idx 73): bg_end = 10.35 -> bg_ret = +3.5% <= 5%
            c = 10.35
            v = 1_000_000.0
            o, h, l = 10.50, 10.55, 10.30
        else:  # T (idx 74): +2.0% to 10.557, R = (10.90-10.557)/(10.90-10.00) = 0.381 <= 0.50, MA20 rising!
            # prior 5d avg vol (69..73) = (1+5+5+1+1)/5 = 2.6M; T vol = 3.95M -> 1.52x 5d avg & 0.79 * U (<= 0.80);
            # pullback avg vol (72,73,74) = (1+1+3.95)/3 = 1.98M -> 0.397 * U (<= 0.75)
            c = 10.35 * 1.02
            v = 3_950_000.0
            l = 10.35
            h = c + 0.02
            o = 10.38
        dual_bars.append(_bar("000888", d, o=o, h=h, l=l, c=c, pre=prev_c, vol_shares=v))
        prev_c = c

    ev_a_dual = evaluate_path_a(_index_bars(dual_bars), days)
    ev_b_dual = evaluate_path_b(_index_bars(dual_bars), days)
    assert ev_a_dual.passed is True
    assert ev_b_dual.passed is True

    # Build a 25-stock universe: 1 dual-hit + 24 valid Path A stocks (including exact ties)
    universe: dict[str, list[StockDailyBar]] = {"000888": dual_bars}
    # Add 2 exact-tie stocks with identical OHLCV
    for tie_code in ("000020", "000010"):
        universe[tie_code] = _make_path_a_series(
            tie_code, days, bg_amp=0.04, bg_ret=0.0, today_pct=0.02, today_vol_ratio=2.25, today_close_pos=0.95
        )
    # Add 22 more Path A stocks with slightly varied scores (all >= 70)
    for i in range(22):
        code = f"600{100 + i:03d}"
        universe[code] = _make_path_a_series(
            code,
            days,
            bg_amp=0.05 + (i % 5) * 0.01,
            bg_ret=0.01,
            today_pct=0.02,
            today_vol_ratio=2.0 + (i % 4) * 0.15,
            today_close_pos=0.90,
            base_vol=1_500_000.0 + i * 50_000.0,
        )
    # Add 10 low-liquidity stocks so bottom-20% filter drops only them, keeping all 25 test stocks eligible
    for i in range(10):
        code = f"300{900 + i:03d}"
        universe[code] = _make_path_a_series(code, days, base_vol=10_000.0)

    # Industry membership: give 000010/000020 a 12-member industry (11 peers >= 10, all up -> 10.0 pts)
    # and give 600100 a 5-member industry (< 10 peers -> neutral 5.0 pts, "未知")
    ind_members = {
        "HY_BIG": ["000010", "000020"] + [f"600{101 + k:03d}" for k in range(10)],
        "HY_SMALL": ["600100", "600101", "600102"],
    }
    res = build_volume_price_watch(
        universe,
        days,
        as_of=as_of,
        industry_members=ind_members,
        industry_names={"HY_BIG": "半导体", "HY_SMALL": "小行业"},
    )
    assert res["status"] == "ready"
    assert res["summary"]["both_hit_count"] == 1
    assert res["summary"]["passed_threshold_count"] > 20
    assert res["summary"]["displayed_count"] == 20
    assert len(res["items"]) == 20

    # Tie-breaking: 000010 and 000020 have identical score, 000010 MUST rank ahead of 000020
    item_10 = next(it for it in res["items"] if it["stock_code"] == "000010")
    item_20 = next(it for it in res["items"] if it["stock_code"] == "000020")
    assert item_10["score"] == item_20["score"]
    assert item_10["rank"] < item_20["rank"]
    assert item_10["industry_name"] == "半导体"

    # Dual hit: max(score_a, score_b) without stacking, both tags retained
    res_all = build_volume_price_watch(
        {"000888": dual_bars, "000010": universe["000010"]},
        days,
        as_of=as_of,
        return_all_hits=True,
    )
    dual_hit = next(it for it in res_all["_all_hits"] if it["stock_code"] == "000888")
    assert dual_hit["pattern_key"] == "A+B"
    assert set(dual_hit["hit_patterns"]) == {"A", "B"}
    assert dual_hit["score"] == max(dual_hit["score_a"], dual_hit["score_b"])
    assert dual_hit["score"] <= 100.0
    assert dual_hit["industry_name"] == "未知"
    assert dual_hit["score_breakdown"]["industry"] == 5.0

    # Zero hits -> status == "empty" (distinct from "unavailable")
    flat_bars = {
        f"000{200 + i:03d}": [
            _bar(f"000{200 + i:03d}", d, o=10.0, h=10.1, l=9.9, c=10.0, pre=10.0, vol_shares=1_000_000.0)
            for d in days
        ]
        for i in range(6)
    }
    empty_res = build_volume_price_watch(flat_bars, days, as_of=as_of)
    assert empty_res["status"] == "empty"
    assert empty_res["items"] == []
    assert empty_res["summary"]["displayed_count"] == 0


def test_intraday_lunch_projection_early_fallback_unit_check_and_missing_vol():
    days = _make_calendar(75)
    prior_day = days[-2]
    intraday_day = days[-1]

    # Historical bars up to prior_day (in shares)
    hist_bars: dict[str, list[StockDailyBar]] = {}
    for i in range(6):
        code = f"000{300 + i:03d}"
        full = _make_path_a_series(code, days, bg_amp=0.06, today_pct=0.02, today_vol_ratio=2.2, base_vol=1_000_000.0)
        hist_bars[code] = full[:-1]  # strictly < intraday_day

    # 1. Unit verification: shares vs lots vs corrupted/missing
    assert detect_volume_unit([(9.8, 10.2, 1_000_000, 10_000_000)]).unit == "shares"
    assert detect_volume_unit([(9.8, 10.2, 10_000, 10_000_000)]).unit == "lots"
    assert detect_volume_unit([(9.8, 10.2, 500, 10_000_000)]).unit == "unknown"
    assert detect_volume_unit([(9.8, 10.2, 0, 10_000_000)]).unit == "unknown"

    # 2. Lunch break (12:15 -> 120 elapsed minutes -> 2.0x factor) with live quotes in LOTS (手)
    # Historical 5d avg vol = 1,000,000 shares.
    # At lunch (half day), cumulative vol = 11,000 lots = 1,100,000 shares -> projected 2,200,000 shares = 2.2x!
    lunch_time = datetime(intraday_day.year, intraday_day.month, intraday_day.day, 12, 15, tzinfo=SHANGHAI)
    live_quotes_lots = []
    for code, series in hist_bars.items():
        prev_c = series[-1].close
        c = round(prev_c * 1.02, 2)
        live_quotes_lots.append(
            {
                "code": code,
                "name": f"测试{code}",
                "market": 0,
                "open": round(c - 0.05, 2),
                "high": round(c + 0.02, 2),
                "low": round(c - 0.18, 2),
                "close": c,
                "pre_close": prev_c,
                "vol": 11_000.0,  # LOTS (11,000 * 100 = 1,100,000 shares)
                "amount": 1_100_000.0 * c,
                "update_date": intraday_day.strftime("%Y%m%d"),
            }
        )

    res_lunch = resolve_volume_price_watch(
        hist_bars,
        days,
        as_of=intraday_day,
        report_status="intraday",
        known_at=lunch_time,
        intraday_quotes=live_quotes_lots,
        quote_time=lunch_time,
    )
    assert res_lunch["status"] == "ready"
    assert res_lunch["is_intraday_estimate"] is True
    assert res_lunch["elapsed_minutes"] == pytest.approx(120.0)
    assert res_lunch["projection_factor"] == pytest.approx(2.0)
    assert res_lunch["items"][0]["vol_ratio_5d"] == pytest.approx(2.2, abs=0.05)

    # 3. < 30 minutes (09:50 -> 20 trading minutes): MUST fall back to dated prior-close board
    early_time = datetime(intraday_day.year, intraday_day.month, intraday_day.day, 9, 50, tzinfo=SHANGHAI)
    prior_close_watch = {
        "schema_version": 1,
        "status": "ready",
        "mode": "close",
        "trade_date": prior_day.isoformat(),
        "display_date": prior_day.isoformat(),
        "is_intraday_estimate": False,
        "summary": {"displayed_count": 1, "hit_a_count": 1, "hit_b_count": 0, "both_hit_count": 0, "dedup_hit_count": 1, "passed_threshold_count": 1, "total_stocks": 6, "eligible_stocks": 5},
        "items": [{"rank": 1, "stock_code": "000300", "stock_name": "测试000300", "pattern_key": "A", "pattern_label": "A 放量小涨", "score": 82.0, "reason": "昨收示范"}],
    }
    res_early = resolve_volume_price_watch(
        hist_bars,
        days,
        as_of=intraday_day,
        report_status="intraday",
        known_at=early_time,
        intraday_quotes=live_quotes_lots,
        quote_time=early_time,
        close_baseline_watch=prior_close_watch,
    )
    assert res_early["status"] == "close_fallback_early_intraday"
    assert res_early["is_intraday_estimate"] is False
    assert res_early["display_date"] == prior_day.isoformat()
    assert res_early["items"][0]["stock_code"] == "000300"

    # 4. Missing volume / unconfirmable unit -> unavailable
    bad_quotes = [dict(q, vol=0.0) for q in live_quotes_lots]
    res_bad_vol = resolve_volume_price_watch(
        hist_bars,
        days,
        as_of=intraday_day,
        report_status="intraday",
        known_at=lunch_time,
        intraday_quotes=bad_quotes,
        quote_time=lunch_time,
    )
    assert res_bad_vol["status"] == "unavailable"
    assert res_bad_vol["items"] == []

    # 5. Stale snapshot date -> unavailable
    stale_quotes = [dict(q, update_date=prior_day.strftime("%Y%m%d")) for q in live_quotes_lots]
    res_stale = resolve_volume_price_watch(
        hist_bars,
        days,
        as_of=intraday_day,
        report_status="intraday",
        known_at=lunch_time,
        intraday_quotes=stale_quotes,
        quote_time=lunch_time,
    )
    assert res_stale["status"] == "unavailable"
    assert "失效" in res_stale["unavailable_reason"]


def _seed_runner_db(db_path: Path, days: list[date], stock_series: dict[str, list[StockDailyBar]]) -> None:
    repo = SectorRepository(db_path, read_only=False)
    try:
        as_of_dt = datetime(days[-1].year, days[-1].month, days[-1].day, 16, 0, tzinfo=SHANGHAI)
        daily_rows = []
        for code, bars in stock_series.items():
            for b in bars:
                daily_rows.append(
                    {
                        "source": "tdx",
                        "stock_code": code,
                        "trade_date": b.trade_date,
                        "stock_name": b.stock_name,
                        "market": b.market,
                        "open": b.open,
                        "high": b.high,
                        "low": b.low,
                        "close": b.close,
                        "pre_close": b.pre_close,
                        "pct_change": b.pct_change,
                        "volume": b.volume,
                        "amount": b.amount,
                        "is_st": False,
                        "is_suspended": False,
                        "is_limit_up": False,
                        "is_limit_down": False,
                        "qfq_open": b.qfq_open,
                        "qfq_high": b.qfq_high,
                        "qfq_low": b.qfq_low,
                        "qfq_close": b.qfq_close,
                        "adj_factor": b.adj_factor,
                        "status": "final",
                        "fetched_at": datetime(b.trade_date.year, b.trade_date.month, b.trade_date.day, 15, 30, tzinfo=SHANGHAI),
                        "available_at": datetime(b.trade_date.year, b.trade_date.month, b.trade_date.day, 15, 30, tzinfo=SHANGHAI),
                    }
                )
        repo.upsert_stock_daily(daily_rows)

        # Seed sector_info and PIT sector_members on last 2 days
        repo.db.execute(
            "INSERT INTO sector_info (source, sector_type, sector_id, sector_name) VALUES ('tdx', 'industry', 'HY01', '电子元件')"
        )
        all_codes = sorted(stock_series.keys())
        mem_rows = []
        for d in days[-2:]:
            av = datetime(d.year, d.month, d.day, 15, 30, tzinfo=SHANGHAI)
            for code in all_codes:
                mem_rows.append(
                    {
                        "source": "tdx",
                        "sector_type": "industry",
                        "sector_id": "HY01",
                        "stock_code": code,
                        "stock_name": f"测试{code}",
                        "market": 0,
                        "trade_date": d,
                        "observed_at": av,
                        "available_at": av,
                        "pit_status": "pit_exact",
                    }
                )
        repo.upsert_sector_members_snapshot(mem_rows)
    finally:
        repo.close()


def _write_minimal_probe_raw(raw_dir: Path, days: list[date]) -> None:
    raw_dir.mkdir(parents=True, exist_ok=True)
    for t in ("GN", "HY"):
        (raw_dir / f"catalog_{t}.json").write_text(
            json.dumps([{"code": f"{t}01", "name": f"{t}板块1"}], ensure_ascii=False),
            encoding="utf-8",
        )
        (raw_dir / f"bars_{t}_{t}01.json").write_text(
            json.dumps(
                [
                    {
                        "datetime": d.isoformat(),
                        "open": 100.0 + i * 0.2,
                        "high": 101.0 + i * 0.2,
                        "low": 99.5 + i * 0.2,
                        "close": 100.5 + i * 0.2,
                        "amount": 1e8,
                    }
                    for i, d in enumerate(days)
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )


def _extract_html_watch_rows(html: str) -> list[tuple[int, str]]:
    section_m = re.search(r'<section[^>]+id="volume-price-watch".*?</section>', html, re.S)
    assert section_m is not None
    section = section_m.group(0)
    return [
        (int(rank), code)
        for rank, code in re.findall(
            r'<tr class="vp-watch-row" data-rank="(\d+)" data-stock-code="([^"]+)"',
            section,
        )
    ]


def test_runner_close_intraday_consistency_cache_refresh_failure_resilience_and_zero_db_write(tmp_path, monkeypatch):
    days = _make_calendar(70)
    close_day = days[-2]
    intraday_day = days[-1]

    # Seed 15 valid Path A stocks up to close_day (so intraday_day is NOT in DB!)
    stock_series: dict[str, list[StockDailyBar]] = {}
    for i in range(15):
        code = f"000{400 + i:03d}"
        stock_series[code] = _make_path_a_series(
            code,
            days[:-1],  # ends on close_day
            bg_amp=0.05 + (i % 4) * 0.015,
            today_pct=0.02,
            today_vol_ratio=1.9 + (i % 3) * 0.25,
            today_close_pos=0.88,
            base_vol=1_200_000.0 + i * 20_000.0,
        )
    db_path = tmp_path / "test.duckdb"
    _seed_runner_db(db_path, days[:-1], stock_series)

    output = tmp_path / "reports" / "latest.html"
    metadata = tmp_path / "reports" / "latest.json"
    data_root = tmp_path / "data"
    close_now = datetime(close_day.year, close_day.month, close_day.day, 16, 10, tzinfo=SHANGHAI)

    # 1. Old cache (schema_version=1) MUST trigger refresh!
    output.parent.mkdir(parents=True, exist_ok=True)
    old_html = b"<html>old schema v1</html>"
    output.write_bytes(old_html)
    metadata.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "report_status": "close",
                "target_date": close_day.isoformat(),
                "finished_at": close_now.isoformat(),
                "report_sha256": hashlib.sha256(old_html).hexdigest(),
            }
        ),
        encoding="utf-8",
    )

    def fake_probe(probe_dir: Path, board_types, **kwargs):
        _write_minimal_probe_raw(probe_dir / "raw", days[:-1])
        return {
            "started_at": close_now.isoformat(),
            "finished_at": close_now.isoformat(),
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

    res_close = rotation_runner.run(
        output,
        metadata,
        data_root,
        now=close_now,
        calendar=days,
        probe_fn=fake_probe,
        use_duckdb_sectors=False,
        db_path=db_path,
        auto_sync_close=False,
    )
    assert res_close["action"] == "generated"
    meta_after = json.loads(metadata.read_text(encoding="utf-8"))
    assert meta_after["schema_version"] == rotation_runner.REPORT_CACHE_SCHEMA_VERSION
    assert meta_after["schema_version"] == 3

    # Check selection.json has volume_price_watch + side-by-side experiment, default active_version is baseline_v1,
    # and HTML ranks (main + collapsible experimental table) match JSON 100%
    sel_json = json.loads(Path(meta_after["selection_path"]).read_text(encoding="utf-8"))
    vp_close = sel_json["volume_price_watch"]
    assert vp_close["status"] == "ready"
    assert vp_close["active_version"] == VP_WATCH_BASELINE_VERSION
    assert isinstance(vp_close.get("experiment"), dict)
    assert vp_close["experiment"]["version"] == VP_WATCH_EXPERIMENTAL_VERSION
    assert len(vp_close["items"]) > 0
    html_close = output.read_text(encoding="utf-8")
    assert html_close.index('id="dual-sector-selection"') < html_close.index('id="volume-price-watch"') < html_close.index("<footer>")
    html_rows = _extract_html_watch_rows(html_close)
    json_rows = [(int(it["rank"]), str(it["stock_code"])) for it in vp_close["items"]]
    assert html_rows == json_rows
    assert 'id="vp-exp-details"' in html_close
    assert "空间风险比" in html_close and "历史统计盈亏比" in html_close
    # Stock chart drawer is injected and links to watch buttons even without sector_capital
    assert 'id="stock-chart-drawer"' in html_close
    assert 'class="vp-stock-btn"' in html_close

    # 2. Failure resilience: if watch module raises, original report STILL publishes with status="unavailable"
    # and original candidate_stocks is completely unchanged
    orig_candidates = list(sel_json.get("candidate_stocks") or [])
    monkeypatch.setattr(
        rotation_runner,
        "_build_volume_price_watch",
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("simulated watch failure")),
    )
    res_fail = rotation_runner.run(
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
    )
    assert res_fail["action"] == "generated"
    sel_fail = json.loads(Path(json.loads(metadata.read_text(encoding="utf-8"))["selection_path"]).read_text(encoding="utf-8"))
    assert sel_fail["candidate_stocks"] == orig_candidates
    assert sel_fail["volume_price_watch"]["status"] == "unavailable"
    assert "simulated watch failure" in sel_fail["volume_price_watch"]["unavailable_reason"]
    assert "量价形态观察榜暂不可用" in output.read_text(encoding="utf-8")
    monkeypatch.undo()

    # 3. Intraday run: verify HTML/JSON rank consistency AND zero writes to stock_daily in DuckDB!
    repo_before = SectorRepository(db_path, read_only=True)
    db_rows_before = repo_before.db.execute("SELECT COUNT(*), MAX(trade_date) FROM stock_daily").fetchone()
    repo_before.close()

    intraday_now = datetime(intraday_day.year, intraday_day.month, intraday_day.day, 11, 30, tzinfo=SHANGHAI)
    live_quotes = []
    for code, series in stock_series.items():
        prev_c = series[-1].close
        c = round(prev_c * 1.022, 2)
        live_quotes.append(
            {
                "code": code,
                "name": f"测试{code}",
                "market": 0,
                "open": round(c - 0.04, 2),
                "high": round(c + 0.02, 2),
                "low": round(c - 0.16, 2),
                "close": c,
                "pre_close": prev_c,
                "vol": 13_000.0,  # LOTS at lunch -> 1.3M shares -> 2.6M projected
                "amount": 1_300_000.0 * c,
                "update_date": intraday_day.strftime("%Y%m%d"),
            }
        )

    def fake_probe_intraday(probe_dir: Path, board_types, **kwargs):
        _write_minimal_probe_raw(probe_dir / "raw", days)
        return {
            "started_at": intraday_now.isoformat(),
            "finished_at": intraday_now.isoformat(),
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

    # Inject shared intraday snapshot via intraday_fetcher (reused by runner!)
    def fake_intraday_fetcher(*args, **kwargs):
        return IntradayMarketSnapshot(
            quote_time=intraday_now,
            stock_quotes=tuple(live_quotes),
            benchmark_close=100.5,
            benchmark_date=intraday_day,
            index_bars={},
        )

    # Note: intraday_fetcher is called by _build_selection when benchmark_path exists;
    # create a minimal benchmark CSV so intraday_fetcher runs and populates shared_intraday_snapshot_box
    bench_csv = tmp_path / "bench.csv"
    bench_csv.write_text(
        "trade_date,close,available_at\n"
        + "\n".join(
            f"{d.isoformat()},100.0,{datetime(d.year, d.month, d.day, 15, 30, tzinfo=SHANGHAI).isoformat()}"
            for d in days[:-1]
        )
        + "\n",
        encoding="utf-8",
    )

    res_intra = rotation_runner.run(
        output,
        metadata,
        data_root,
        now=intraday_now,
        calendar=days,
        probe_fn=fake_probe_intraday,
        use_duckdb_sectors=False,
        db_path=db_path,
        benchmark_path=bench_csv,
        intraday_fetcher=fake_intraday_fetcher,
        auto_sync_close=False,
        force=True,
    )
    assert res_intra["action"] == "generated"
    meta_intra = json.loads(metadata.read_text(encoding="utf-8"))
    sel_intra = json.loads(Path(meta_intra["selection_path"]).read_text(encoding="utf-8"))
    vp_intra = sel_intra["volume_price_watch"]
    assert vp_intra["status"] == "ready"
    assert vp_intra["is_intraday_estimate"] is True
    assert vp_intra["elapsed_minutes"] == pytest.approx(120.0)
    assert vp_intra["projection_factor"] == pytest.approx(2.0)

    html_intra = output.read_text(encoding="utf-8")
    assert _extract_html_watch_rows(html_intra) == [
        (int(it["rank"]), str(it["stock_code"])) for it in vp_intra["items"]
    ]
    assert "盘中预估" in html_intra
    # Verify intraday fixed-time snapshot saved as standalone JSON and experimental HTML rows match JSON
    snap_path = vp_intra.get("intraday_snapshot_path")
    assert snap_path and Path(snap_path).is_file()
    snap_data = json.loads(Path(snap_path).read_text(encoding="utf-8"))
    assert snap_data["baseline_codes"] == [str(it["stock_code"]) for it in vp_intra["items"]]
    exp_html_codes = re.findall(r'<tr class="vp-exp-row" data-stock-code="([^"]+)"', html_intra)
    assert exp_html_codes == [str(r["stock_code"]) for r in vp_intra["experiment"]["comparison_rows"]]

    # Verify ZERO writes to stock_daily during intraday!
    repo_after = SectorRepository(db_path, read_only=True)
    db_rows_after = repo_after.db.execute("SELECT COUNT(*), MAX(trade_date) FROM stock_daily").fetchone()
    repo_after.close()
    assert db_rows_after == db_rows_before
    assert db_rows_after[1] == close_day


def test_stock_chart_drawer_opens_from_watch_table_without_sector_capital(tmp_path):
    days = _make_calendar(70)
    as_of = days[-1]
    stock_series = {
        "000501": _make_path_a_series("000501", days, bg_amp=0.06, today_pct=0.02, today_vol_ratio=2.2),
        "000502": _make_path_a_series("000502", days, bg_amp=0.07, today_pct=0.018, today_vol_ratio=2.0),
    }
    db_path = tmp_path / "chart.duckdb"
    _seed_runner_db(db_path, days, stock_series)

    repo = SectorRepository(db_path, read_only=True)
    try:
        charts = build_stock_chart_bundle(repo, ["000501", "000502"], trade_date=as_of)
    finally:
        repo.close()

    watch = build_volume_price_watch(stock_series, days, as_of=as_of)
    assert watch["status"] == "ready"

    rankings = {
        t: {d: [{"sector_id": f"{t}1", "sector_name": f"{t}板块", "pct_change": 1.0}] for d in days[-5:]}
        for t in ("GN", "HY")
    }
    coverage = {t: {d: (1, 1) for d in days[-5:]} for t in ("GN", "HY")}
    html = render_report(
        days[-5:],
        rankings,
        coverage,
        generated_at=datetime(as_of.year, as_of.month, as_of.day, 16, 0, tzinfo=SHANGHAI),
        source_note="unit-test",
        report_status="close",
        selection={
            "schema_version": 1,
            "report_status": "close",
            "trade_date": as_of.isoformat(),
            "candidate_stocks": [],
            "clusters": [],
            "summary": {},
            "volume_price_watch": watch,
        },
        sector_capital=None,
        stock_charts=charts,
    )
    assert 'id="volume-price-watch"' in html
    assert 'id="stock-chart-drawer"' in html
    assert 'data-stock-code="000501"' in html
    assert html.index('id="dual-sector-selection"') < html.index('id="volume-price-watch"') < html.index("<footer>")


# ---------------------------------------------------------------------------
# P0 / P1 / P2 Payoff Improvement Tests
# ---------------------------------------------------------------------------


def test_payoff_metrics_all_win_all_loss_flat_and_cost_sign_flip():
    def _tr(td: str, code: str, gross: float) -> dict:
        return {
            "trade_date": td,
            "stock_code": code,
            "entry_status": "filled",
            "is_open_at_end": False,
            "gross_return": gross,
            "net_returns": {
                "0bps": round(gross, 6),
                "20bps": round(gross - 0.002, 6),
                "40bps": round(gross - 0.004, 6),
            },
            "mfe": max(gross, 0.01),
            "mae": min(gross, -0.005),
        }

    # 1. All wins -> payoff_ratio & profit_factor MUST be None (NA)
    all_win = compute_payoff_metrics([_tr("2026-08-01", "000001", 0.05), _tr("2026-08-02", "000002", 0.03)], cost_bps=0)
    assert all_win["win_count"] == 2
    assert all_win["loss_count"] == 0
    assert all_win["payoff_ratio"] is None
    assert all_win["profit_factor"] is None
    assert all_win["net_expectancy"] == pytest.approx(0.04)

    # 2. All losses -> payoff_ratio & profit_factor MUST be None (NA)
    all_loss = compute_payoff_metrics([_tr("2026-08-01", "000001", -0.04), _tr("2026-08-02", "000002", -0.02)], cost_bps=0)
    assert all_loss["win_count"] == 0
    assert all_loss["loss_count"] == 2
    assert all_loss["payoff_ratio"] is None
    assert all_loss["profit_factor"] is None
    assert all_loss["net_expectancy"] == pytest.approx(-0.03)

    # 3. Flat / exact zero return -> enters sample_count & net_expectancy ONLY, NOT avg_win or avg_loss
    with_flat = compute_payoff_metrics(
        [
            _tr("2026-08-01", "000001", 0.06),
            _tr("2026-08-02", "000002", 0.0),
            _tr("2026-08-03", "000003", -0.03),
        ],
        cost_bps=0,
    )
    assert with_flat["sample_count"] == 3
    assert with_flat["win_count"] == 1
    assert with_flat["loss_count"] == 1
    assert with_flat["flat_count"] == 1
    assert with_flat["avg_win"] == pytest.approx(0.06)
    assert with_flat["avg_loss"] == pytest.approx(-0.03)
    assert with_flat["payoff_ratio"] == pytest.approx(2.0)
    assert with_flat["net_expectancy"] == pytest.approx(0.01)  # (0.06 + 0 - 0.03) / 3

    # 4. Transaction cost flips win to loss (+0.10% gross -> +0.10% win at 0 bps, -0.10% loss at 20 bps)
    trades_flip = [
        _tr("2026-08-01", "000001", 0.04),
        _tr("2026-08-02", "000002", 0.001),  # +10 bps gross
        _tr("2026-08-03", "000003", -0.02),
    ]
    m0 = compute_payoff_metrics(trades_flip, cost_bps=0)
    m20 = compute_payoff_metrics(trades_flip, cost_bps=20)
    assert m0["win_count"] == 2 and m0["loss_count"] == 1
    assert m20["win_count"] == 1 and m20["loss_count"] == 2
    assert m20["avg_win"] == pytest.approx(0.038)
    assert m20["avg_loss"] == pytest.approx((-0.001 + -0.022) / 2.0)


def test_execution_model_untradable_delayed_exit_open_at_end_stop_and_cross_boundary():
    days = _make_calendar(15, start=date(2026, 8, 3))
    day_to_idx = {d: i for i, d in enumerate(days)}
    t_day = days[1]  # idx 1; entry T+1 = idx 2; scheduled T+5 = idx 6

    def _mk(code: str, idx: int, o: float, h: float, l: float, c: float, pre: float, susp: bool = False) -> StockDailyBar:
        return _bar(code, days[idx], o=o, h=h, l=l, c=c, pre=pre, vol_shares=0.0 if susp else 1_000_000.0, is_suspended=susp)

    lookup: dict[tuple[str, date], StockDailyBar] = {}

    # Case A: Open locked at limit-up on T+1 (+10% on main board) -> conservatively skipped
    lookup[("000001", days[1])] = _mk("000001", 1, 10.0, 10.1, 9.9, 10.0, 10.0)
    lookup[("000001", days[2])] = _mk("000001", 2, 11.0, 11.0, 10.8, 11.0, 10.0)
    sim_lu = simulate_trade(code="000001", signal_date=t_day, all_days=days, day_to_idx=day_to_idx, bar_lookup=lookup)
    assert sim_lu["entry_status"] == "skipped_limit_up"

    # Case B: Suspended on T+1 -> conservatively skipped
    lookup[("000002", days[1])] = _mk("000002", 1, 10.0, 10.1, 9.9, 10.0, 10.0)
    lookup[("000002", days[2])] = _mk("000002", 2, 10.0, 10.0, 10.0, 10.0, 10.0, susp=True)
    sim_susp = simulate_trade(code="000002", signal_date=t_day, all_days=days, day_to_idx=day_to_idx, bar_lookup=lookup)
    assert sim_susp["entry_status"] == "skipped_suspended"

    # Case C: Limit-down at T+5 close -> defers to T+6 open; if T+6 open ALSO limit-down -> defers to T+7 open!
    lookup[("000003", days[1])] = _mk("000003", 1, 10.0, 10.1, 9.9, 10.0, 10.0)
    lookup[("000003", days[2])] = _mk("000003", 2, 10.0, 10.2, 9.9, 10.0, 10.0)  # T+1 entry=10.0
    lookup[("000003", days[3])] = _mk("000003", 3, 10.0, 10.1, 9.8, 10.0, 10.0)
    lookup[("000003", days[4])] = _mk("000003", 4, 10.0, 10.1, 9.8, 10.0, 10.0)
    lookup[("000003", days[5])] = _mk("000003", 5, 10.0, 10.1, 9.8, 10.0, 10.0)
    lookup[("000003", days[6])] = _mk("000003", 6, 9.5, 9.6, 9.0, 9.0, 10.0)  # T+5 close limit-down (9.0 = 10 * 0.9)
    lookup[("000003", days[7])] = _mk("000003", 7, 8.1, 8.2, 8.1, 8.1, 9.0)  # T+6 open limit-down (8.1 = 9 * 0.9)
    lookup[("000003", days[8])] = _mk("000003", 8, 7.8, 8.0, 7.7, 7.9, 8.1)  # T+7 open sellable (7.8 > 7.29)
    sim_delay = simulate_trade(code="000003", signal_date=t_day, all_days=days, day_to_idx=day_to_idx, bar_lookup=lookup)
    assert sim_delay["entry_status"] == "filled"
    assert sim_delay["exit_date"] == days[8].isoformat()
    assert sim_delay["exit_price_eff"] == pytest.approx(7.8)
    assert sim_delay["exit_reason"] == "delayed_limit_down"
    assert sim_delay["delayed_exit_days"] == 2
    assert sim_delay["gross_return"] == pytest.approx(7.8 / 10.0 - 1.0)

    # Case D: Delayed exit runs past max_window_end_date -> cross_boundary_excluded!
    sim_cross = simulate_trade(
        code="000003",
        signal_date=t_day,
        all_days=days,
        day_to_idx=day_to_idx,
        bar_lookup=lookup,
        max_window_end_date=days[7],
    )
    assert sim_cross["cross_boundary_excluded"] is True
    assert sim_cross["entry_status"] == "cross_boundary_excluded"

    # Case E: Delayed exit never becomes sellable before data ends -> open_at_end with unrealized_return
    short_days = days[:8]  # ends on days[7] where open is still limit-down
    sim_open = simulate_trade(
        code="000003",
        signal_date=t_day,
        all_days=short_days,
        day_to_idx={d: i for i, d in enumerate(short_days)},
        bar_lookup=lookup,
    )
    assert sim_open["entry_status"] == "filled"
    assert sim_open["is_open_at_end"] is True
    assert sim_open["exit_reason"] == "open_at_end"
    assert sim_open["unrealized_return"] == pytest.approx(8.1 / 10.0 - 1.0)

    # Case F: Invalidation stop triggered on T+1 close -> earliest exit is T+2 open (actual gap price)
    lookup[("000004", days[1])] = _mk("000004", 1, 10.0, 10.2, 9.8, 10.0, 10.0)
    lookup[("000004", days[2])] = _mk("000004", 2, 10.0, 10.1, 9.6, 9.7, 10.0)  # T+1 close 9.7 < inv 9.8
    lookup[("000004", days[3])] = _mk("000004", 3, 9.5, 9.9, 9.4, 9.8, 9.7)  # T+2 open 9.5 (gap down)
    for k in range(4, 8):
        lookup[("000004", days[k])] = _mk("000004", k, 9.8, 10.5, 9.8, 10.4, 9.8)
    sim_stop = simulate_trade(
        code="000004",
        signal_date=t_day,
        all_days=days,
        day_to_idx=day_to_idx,
        bar_lookup=lookup,
        exit_mode="invalidation_stop",
        invalidation=9.8,
    )
    assert sim_stop["entry_status"] == "filled"
    assert sim_stop["exit_date"] == days[3].isoformat()
    assert sim_stop["exit_price_eff"] == pytest.approx(9.5)
    assert sim_stop["exit_reason"] == "invalidation_stop"
    assert sim_stop["hold_days_actual"] == 2  # T+2 earliest exit!

    # Case G: Next-day gap filter skips open <= invalidation and records opportunity cost
    lookup[("000005", days[1])] = _mk("000005", 1, 10.0, 10.2, 9.8, 10.0, 10.0)
    lookup[("000005", days[2])] = _mk("000005", 2, 9.7, 10.2, 9.6, 10.1, 10.0)  # gap below inv 9.8
    for k in range(3, 8):
        lookup[("000005", days[k])] = _mk("000005", k, 10.1, 10.6, 10.0, 10.5, 10.1)
    sim_gap = simulate_trade(
        code="000005",
        signal_date=t_day,
        all_days=days,
        day_to_idx=day_to_idx,
        bar_lookup=lookup,
        resistance=10.8,
        invalidation=9.8,
        atr14=0.3,
        space_risk_status="valid",
        gap_filter=True,
        min_gap_rr=1.0,
    )
    assert sim_gap["entry_status"] == "skipped_gap_invalidation"
    assert sim_gap["gap_opportunity_cost_gross"] == pytest.approx(10.5 / 9.7 - 1.0, abs=1e-6)

    # Case H: Dual hit deduplication & primary_pattern attribution in build_experimental_watch_selection
    dual_hits = [
        {"stock_code": "000888", "stock_name": "双命中", "pattern_key": "A+B", "pattern_label": "放量小涨+缩量回调",
         "primary_pattern": "A", "hit_patterns": ["A", "B"], "score": 82.0, "rank": 1,
         "ref_close": 10.0, "resistance": 10.5, "invalidation": 9.8, "atr14": 0.3,
         "space_risk_ratio": 2.5, "space_risk_status": "valid"},
        {"stock_code": "600999", "stock_name": "低空间B", "pattern_key": "B", "pattern_label": "缩量回调",
         "primary_pattern": "B", "hit_patterns": ["B"], "score": 78.0, "rank": 2,
         "ref_close": 10.0, "resistance": 10.1, "invalidation": 9.6, "atr14": 0.3,
         "space_risk_ratio": 0.25, "space_risk_status": "valid"},
    ]
    exp_sel = build_experimental_watch_selection(dual_hits, dual_hits, mode="filter_b_rr_1x", min_space_risk_ratio=1.0)
    assert [it["stock_code"] for it in exp_sel["items"]] == ["000888"]
    assert exp_sel["summary"]["dropped_low_rr_count"] == 1
    assert exp_sel["orig_rank_map"] == {"000888": 1, "600999": 2}
    assert exp_sel["exp_rank_map"] == {"000888": 1}


def test_future_data_perturbation_cannot_change_day_t_board_or_space_risk():
    days = _make_calendar(80)
    as_of = days[-6]  # T has 5 future trading days after it

    universe_orig: dict[str, list[StockDailyBar]] = {}
    universe_perturbed: dict[str, list[StockDailyBar]] = {}
    for i in range(10):
        code = f"000{600 + i:03d}"
        # Build series up to T, then append 5 future days
        prefix = _make_path_a_series(
            code,
            days[:-5],
            bg_amp=0.06 + (i % 3) * 0.015,
            today_pct=0.02,
            today_vol_ratio=2.0 + (i % 3) * 0.2,
            today_close_pos=0.90,
            base_vol=1_200_000.0 + i * 30_000.0,
        )
        last_c = prefix[-1].close
        fut_normal = [
            _bar(code, d, o=last_c, h=last_c * 1.02, l=last_c * 0.99, c=last_c * 1.01, pre=last_c)
            for d in days[-5:]
        ]
        fut_wild = [
            _bar(code, d, o=last_c * 1.5, h=last_c * 1.8, l=last_c * 0.4, c=last_c * 0.5, pre=last_c, vol_shares=9_999_999.0)
            for d in days[-5:]
        ]
        universe_orig[code] = prefix + fut_normal
        universe_perturbed[code] = prefix + fut_wild

    watch_orig = build_volume_price_watch(
        universe_orig, days, as_of=as_of, include_experiment=True, experiment_mode="filter_b_rr_1x"
    )
    watch_pert = build_volume_price_watch(
        universe_perturbed, days, as_of=as_of, include_experiment=True, experiment_mode="filter_b_rr_1x"
    )
    assert watch_orig["items"] == watch_pert["items"]
    assert watch_orig["experiment"] == watch_pert["experiment"]
    assert watch_orig["summary"] == watch_pert["summary"]


def test_disabling_experiment_preserves_original_board_and_config_switch_rollback():
    days = _make_calendar(75)
    as_of = days[-1]
    universe: dict[str, list[StockDailyBar]] = {}
    for i in range(8):
        code = f"000{700 + i:03d}"
        universe[code] = _make_path_a_series(code, days, bg_amp=0.06, today_pct=0.02, today_vol_ratio=2.1)
    for i in range(6):
        code = f"600{700 + i:03d}"
        # Make shallow-space B stock (small retracement so space to peak_close is small)
        universe[code] = _make_path_b_series(
            code,
            days,
            surge_return=0.12,
            pullback_days=2,
            retracement=0.05 if i < 3 else 0.35,
            pullback_vol_ratio=0.50,
        )

    # Disabled experiment -> NO experiment key, exact baseline items
    off = build_volume_price_watch(universe, days, as_of=as_of, include_experiment=False)
    # Enabled shadow mode (default active_version="baseline_v1") -> items identical to off!
    shadow = build_volume_price_watch(
        universe,
        days,
        as_of=as_of,
        include_experiment=True,
        active_version=VP_WATCH_BASELINE_VERSION,
        experiment_mode="filter_b_rr_1x",
    )
    assert "experiment" not in off
    assert "experiment" in shadow
    assert shadow["items"] == off["items"]
    assert shadow["summary"] == off["summary"]

    # Active version switched to experimental -> serves experimental items, preserves baseline_items for rollback
    promoted = build_volume_price_watch(
        universe,
        days,
        as_of=as_of,
        include_experiment=True,
        active_version=VP_WATCH_EXPERIMENTAL_VERSION,
        experiment_mode="filter_b_rr_1x",
    )
    assert promoted["active_version"] == VP_WATCH_EXPERIMENTAL_VERSION
    assert promoted["items"] == promoted["experiment"]["items"]
    assert promoted["baseline_items"] == off["items"]

    # Space-risk special case: broken_resistance kept separate with original ordering
    sr_broken = compute_space_risk_metrics(ref_close=10.5, resistance=10.2, invalidation=9.9, atr14=0.3)
    assert sr_broken["space_risk_status"] == "broken_resistance"
    assert sr_broken["space_risk_ratio"] is None

    # Disabling experiment omits collapsible HTML section completely
    rankings = {t: {d: [{"sector_id": f"{t}1", "sector_name": f"{t}板块", "pct_change": 1.0}] for d in days[-5:]} for t in ("GN", "HY")}
    coverage = {t: {d: (1, 1) for d in days[-5:]} for t in ("GN", "HY")}
    html_off = render_report(
        days[-5:],
        rankings,
        coverage,
        generated_at=datetime(as_of.year, as_of.month, as_of.day, 16, 0, tzinfo=SHANGHAI),
        source_note="unit-test",
        report_status="close",
        selection={
            "schema_version": 1,
            "report_status": "close",
            "trade_date": as_of.isoformat(),
            "candidate_stocks": [],
            "clusters": [],
            "summary": {},
            "volume_price_watch": off,
        },
    )
    assert 'id="vp-exp-details"' not in html_off


def test_paired_bootstrap_portfolio_mdd_intraday_retention_and_replay_trade_details(tmp_path):
    days = _make_calendar(75, start=date(2026, 6, 1))
    # 1. Paired block bootstrap deterministic & detects clear positive lift
    ordered_dates = [d.isoformat() for d in days[:20]]
    base_trades = [
        {"trade_date": d, "stock_code": f"00000{i%3}", "entry_status": "filled", "is_open_at_end": False,
         "gross_return": 0.02 if i % 2 == 0 else -0.04, "net_returns": {"20bps": 0.018 if i % 2 == 0 else -0.042}}
        for i, d in enumerate(ordered_dates)
    ]
    exp_trades = [
        {"trade_date": d, "stock_code": f"00000{i%3}", "entry_status": "filled", "is_open_at_end": False,
         "gross_return": 0.06 if i % 2 == 0 else -0.02, "net_returns": {"20bps": 0.058 if i % 2 == 0 else -0.022}}
        for i, d in enumerate(ordered_dates)
    ]
    boot = paired_block_bootstrap(ordered_dates, base_trades, exp_trades, cost_bps=20.0, block_size=5, n_resamples=500, seed=7)
    assert boot["delta_payoff_ratio"] > 0
    assert boot["delta_net_expectancy"] > 0
    assert boot["both_lower_bounds_positive"] is True

    # 2. Equal-budget portfolio skips duplicate holding of same stock
    lookup = {
        ("000001", d): _bar("000001", d, o=10.0, h=10.5, l=9.8, c=10.2, pre=10.0)
        for d in days[:15]
    }
    dup_trades = [
        {"stock_code": "000001", "rank": 1, "entry_status": "filled", "entry_date": days[1].isoformat(),
         "exit_date": days[5].isoformat(), "entry_price_eff": 10.0, "exit_price_eff": 10.5, "exit_reason": "fixed_t5"},
        {"stock_code": "000001", "rank": 1, "entry_status": "filled", "entry_date": days[2].isoformat(),
         "exit_date": days[6].isoformat(), "entry_price_eff": 10.0, "exit_price_eff": 10.5, "exit_reason": "fixed_t5"},
    ]
    port = simulate_equal_budget_portfolio(days[:15], dup_trades, lookup, cost_bps=20.0, budget_tranches=5)
    assert port["executed_trades"] == 1
    assert port["skipped_duplicate_holding"] == 1
    assert port["max_drawdown"] <= 0.0

    # 3. Intraday-to-close retention tracker
    ret = evaluate_intraday_close_retention(
        [{"trade_date": "2026-12-25", "slot_label": "1400", "baseline_codes": ["000001", "000002", "000003"]}],
        {"2026-12-25": ["000001", "000003", "600000"]},
    )
    assert ret["overall_retention_ratio"] == pytest.approx(2.0 / 3.0, abs=1e-4)

    # 4. DuckDB replay preserves legacy gross output AND adds deduplicated trade details & metadata
    stock_series = {
        f"000{800 + i:03d}": _make_path_a_series(
            f"000{800 + i:03d}", days, bg_amp=0.06, today_pct=0.02, today_vol_ratio=2.1, base_vol=1_100_000.0 + i * 10_000.0
        )
        for i in range(60)
    }
    db_path = tmp_path / "replay_test.duckdb"
    _seed_runner_db(db_path, days, stock_series)
    rep = replay_volume_price_watch_duckdb(db_path, include_trade_details=True)
    assert rep["status"] == "completed"
    assert rep["data_cutoff_date"] == days[-1].isoformat()
    assert rep["config_version"]
    assert "outcomes" in rep
    assert "payoff_summary" in rep
    assert "trade_details" in rep
    keys = [(t["trade_date"], t["stock_code"]) for t in rep["trade_details"]]
    assert len(keys) == len(set(keys))

