from __future__ import annotations

import pandas as pd
import pytest

from sector_rotation.ui import (
    export_rank_csv,
    prepare_rotation_grid,
    prepare_sector_detail,
    render_grid_html,
)


@pytest.fixture
def ranking_rows() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {"trade_date": "2026-12-02", "rank": 1, "sector_id": "a", "sector_name": "华为昇腾", "pct_change": 6.56, "source": "ths", "status": "final"},
            {"trade_date": "2026-12-02", "rank": 2, "sector_id": "b", "sector_name": "MLOps", "pct_change": 6.04, "source": "ths", "status": "final"},
            {"trade_date": "2026-12-01", "rank": 1, "sector_id": "c", "sector_name": "稀土永磁", "pct_change": 5.03, "source": "ths", "status": "final"},
            {"trade_date": "2026-12-01", "rank": 2, "sector_id": "d", "sector_name": "绿色板块", "pct_change": -1.25, "source": "ths", "status": "final"},
        ]
    )


def test_grid_dates_descending_and_preserves_empty_cells(ranking_rows: pd.DataFrame) -> None:
    grid = prepare_rotation_grid(ranking_rows, top_n=3)

    assert list(grid.columns) == ["2026-12-02", "2026-12-01"]
    assert "华为昇腾" in grid.loc[1, "2026-12-02"]
    assert "+6.56%" in grid.loc[1, "2026-12-02"]
    assert grid.loc[3, "2026-12-02"] == ""


def test_html_escapes_names_and_uses_china_market_colors(ranking_rows: pd.DataFrame) -> None:
    rows = ranking_rows.copy()
    rows.loc[0, "sector_name"] = "<script>alert(1)</script>"
    html = render_grid_html(prepare_rotation_grid(rows, top_n=2))

    assert "<script>" not in html
    assert "&lt;script&gt;" in html
    assert 'class="sector-cell up"' in html
    assert 'class="sector-cell down"' in html


def test_csv_is_utf8_bom_and_long_form(ranking_rows: pd.DataFrame) -> None:
    exported = export_rank_csv(ranking_rows)

    assert exported.startswith(b"\xef\xbb\xbf")
    decoded = exported.decode("utf-8-sig")
    assert decoded.splitlines()[0] == "trade_date,rank,sector_id,sector_name,pct_change,source,status"
    assert "2026-12-02,1,a,华为昇腾,6.56,ths,final" in decoded


def test_sector_detail_compounds_returns_without_filling_missing() -> None:
    rows = pd.DataFrame(
        [
            {"trade_date": f"2026-11-{day:02d}", "rank": 1, "sector_id": "a", "sector_name": "A", "pct_change": 1.0}
            for day in range(1, 7)
        ]
    )
    detail = prepare_sector_detail(rows, "a")

    oldest_complete = detail[detail["trade_date"].astype(str) == "2026-11-05"].iloc[0]
    assert oldest_complete["return_5d"] == pytest.approx((1.01**5 - 1) * 100)
    assert pd.isna(detail.iloc[-1]["return_5d"])


def test_sector_detail_does_not_compound_across_missing_trading_day() -> None:
    expected_dates = pd.date_range("2026-11-02", periods=6, freq="B")
    rows = pd.DataFrame(
        [
            {
                "trade_date": trade_date,
                "rank": 1,
                "sector_id": "a",
                "sector_name": "A",
                "pct_change": 1.0,
            }
            for trade_date in expected_dates
            if trade_date != expected_dates[2]
        ]
    )

    detail = prepare_sector_detail(rows, "a", expected_dates)

    assert len(detail) == 6
    missing = detail[detail["trade_date"] == expected_dates[2].date()].iloc[0]
    assert pd.isna(missing["pct_change"])
    assert detail["return_5d"].isna().all()
