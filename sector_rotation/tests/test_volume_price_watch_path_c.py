from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta

import pytest

from sector_rotation.services.volume_price_watch import (
    VolumePriceWatchConfig,
    build_volume_price_watch,
    evaluate_path_c,
)
from sector_rotation.tests.path_c_fixtures import make_path_c_series


def _calendar(size: int = 75) -> list[date]:
    result: list[date] = []
    current = date(2026, 7, 1)
    while len(result) < size:
        if current.weekday() < 5:
            result.append(current)
        current += timedelta(days=1)
    return result


def _indexed(bars):
    return {bar.trade_date: bar for bar in bars}


def test_path_c_positive_and_payload_contract():
    days = _calendar()
    bars = make_path_c_series("000888", days)

    evaluation = evaluate_path_c(_indexed(bars), days)
    assert evaluation.passed is True
    assert evaluation.surge_days == 16
    assert evaluation.pullback_days == 4
    assert evaluation.surge_return == pytest.approx(0.20)
    assert evaluation.retracement == pytest.approx(0.10)

    payload = build_volume_price_watch({"000888": bars}, days, as_of=days[-1])
    assert payload["c_enabled"] is True
    assert payload["summary"]["hit_c_count"] == 1
    assert payload["items"][0]["pattern_key"] == "C"
    assert payload["items"][0]["score_c"] >= 70
    assert payload["items"][0]["path_c"]["surge_days"] == 16
    assert payload["items"][0]["vol_ratio"] == round(evaluation.surge_up_vol_ratio, 2)
    assert payload["items"][0]["pullback_days"] == evaluation.pullback_days
    assert payload["items"][0]["retracement"] == round(evaluation.retracement, 4)
    assert payload["items"][0]["hit_count"] == 1
    assert payload["items"][0]["is_multi_hit"] is False


def test_path_c_disable_and_deterministic_recent_peak_rule():
    days = _calendar()
    bars = make_path_c_series("000889", days)
    assert evaluate_path_c(_indexed(bars), days, config=VolumePriceWatchConfig(enable_c=False)).passed is False

    # A newer maximum one day before T invalidates C. The evaluator must not fall back to an older peak.
    recent_peak = list(bars)
    prior = recent_peak[-3]
    replacement = recent_peak[-2]
    recent_peak[-2] = replace(
        replacement,
        open=prior.close,
        high=12.2,
        low=prior.close * 0.995,
        close=12.1,
        pre_close=prior.close,
        qfq_open=prior.close,
        qfq_high=12.2,
        qfq_low=prior.close * 0.995,
        qfq_close=12.1,
    )
    today = recent_peak[-1]
    recent_peak[-1] = replace(
        today,
        open=12.1,
        high=12.12,
        low=11.95,
        close=12.0,
        pre_close=12.1,
        qfq_open=12.1,
        qfq_high=12.12,
        qfq_low=11.95,
        qfq_close=12.0,
    )
    evaluation = evaluate_path_c(_indexed(recent_peak), days)
    assert evaluation.passed is False
    assert evaluation.pullback_days == 1


@pytest.mark.parametrize(
    ("surge_days", "pullback_days", "expected"),
    [(6, 4, True), (20, 4, True), (5, 4, False), (16, 2, True), (16, 10, True)],
)
def test_path_c_window_boundaries(surge_days: int, pullback_days: int, expected: bool):
    days = _calendar()
    if pullback_days == 2:
        closes = [11.7, 11.9]
    elif pullback_days == 10:
        closes = [11.30, 11.35, 11.40, 11.45, 11.50, 11.55, 11.60, 11.65, 11.70, 11.75]
    else:
        closes = None
    bars = make_path_c_series(
        "000890",
        days,
        surge_days=surge_days,
        pullback_days=pullback_days,
        pullback_closes=closes,
    )
    assert evaluate_path_c(_indexed(bars), days).passed is expected


def test_c_missing_suspended_and_future_data():
    days = _calendar(76)
    bars = make_path_c_series("000888", days[:-1])
    indexed = _indexed(bars)
    assert evaluate_path_c(indexed, days[:-1]).passed
    suspended = dict(indexed)
    suspended[days[-9]] = replace(bars[-8], is_suspended=True)
    assert not evaluate_path_c(suspended, days[:-1]).passed
    del suspended[days[-9]]
    assert not evaluate_path_c(suspended, days[:-1]).passed
    before = build_volume_price_watch({"000888": bars}, days[:-1], as_of=days[-2])
    future = replace(bars[-1], trade_date=days[-1], volume=100_000_000)
    after = build_volume_price_watch({"000888": bars + [future]}, days, as_of=days[-2])
    assert before["items"] == after["items"]


def test_c_display_cutoff_and_stable_ties():
    days = _calendar()
    stocks = {f"600{i:03}": make_path_c_series(f"600{i:03}", days) for i in reversed(range(21))}
    result = build_volume_price_watch(stocks, days, as_of=days[-1])
    assert result["summary"]["hit_c_count"] == 21
    assert [row["stock_code"] for row in result["items"]] == sorted(stocks)[:20]
