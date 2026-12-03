from pathlib import Path

import pandas as pd


FIXTURE = Path(__file__).with_name("fixtures") / "screenshot_rotation.csv"


def test_screenshot_fixture_matches_manual_rank_samples() -> None:
    rows = pd.read_csv(FIXTURE, dtype={"sector_id": str, "trade_date": str})
    expected = {
        "2026-12-03": [("民爆", 5.50), ("氟化工", 4.35), ("环氧丙烷", 4.33), ("中船系", 4.23)],
        "2026-12-02": [("华为昇腾", 6.56), ("MLOps", 6.04), ("华为盘古", 5.78), ("华为欧拉", 5.75)],
        "2026-12-01": [("稀土永磁", 5.03), ("MLCC", 2.17), ("兵装重组", 1.97), ("金属钴", 1.89)],
    }
    for trade_date, expected_ranking in expected.items():
        actual = rows[rows["trade_date"] == trade_date].sort_values("rank")
        assert list(zip(actual["sector_name"], actual["pct_change"])) == expected_ranking
        assert actual["pct_change"].is_monotonic_decreasing


def test_intraday_screenshot_is_excluded_from_final_history() -> None:
    rows = pd.read_csv(FIXTURE, dtype={"trade_date": str})
    final_history = rows[rows["status"] == "final"]
    assert set(rows[rows["trade_date"] == "2026-12-03"]["status"]) == {"realtime"}
    assert "2026-12-03" not in set(final_history["trade_date"])
    assert set(final_history["trade_date"]) == {"2026-12-01", "2026-12-02"}
