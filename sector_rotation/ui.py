"""Pure presentation helpers for the sector-rotation dashboard."""

from __future__ import annotations

from html import escape
from io import BytesIO
from typing import Iterable

import pandas as pd


REQUIRED_RANK_COLUMNS = {
    "trade_date",
    "rank",
    "sector_id",
    "sector_name",
    "pct_change",
}


def normalize_rank_data(rows: pd.DataFrame) -> pd.DataFrame:
    """Return rank rows with stable types and ordering.

    Missing percentages remain missing. They are never converted to zero.
    """
    missing = REQUIRED_RANK_COLUMNS.difference(rows.columns)
    if missing:
        raise ValueError(f"排名数据缺少字段: {', '.join(sorted(missing))}")

    result = rows.copy()
    result["trade_date"] = pd.to_datetime(result["trade_date"], errors="coerce").dt.date
    result["rank"] = pd.to_numeric(result["rank"], errors="coerce").astype("Int64")
    result["pct_change"] = pd.to_numeric(result["pct_change"], errors="coerce")
    result = result.dropna(subset=["trade_date", "rank"])
    return result.sort_values(
        ["trade_date", "rank", "sector_id"],
        ascending=[False, True, True],
        kind="stable",
    ).reset_index(drop=True)


def prepare_rotation_grid(
    rows: pd.DataFrame,
    top_n: int,
    trade_dates: Iterable[object] | None = None,
) -> pd.DataFrame:
    """Create a rank-by-date grid, keeping empty cells when a day has < Top N rows."""
    if top_n <= 0:
        raise ValueError("top_n 必须大于 0")
    ranked = normalize_rank_data(rows)
    if trade_dates is None:
        dates = list(dict.fromkeys(ranked["trade_date"].tolist()))
    else:
        parsed = pd.to_datetime(list(trade_dates), errors="coerce")
        dates = sorted({value.date() for value in parsed if not pd.isna(value)}, reverse=True)

    grid = pd.DataFrame(index=pd.RangeIndex(1, top_n + 1, name="排名"))
    for trade_date in dates:
        day = ranked[ranked["trade_date"] == trade_date].set_index("rank")
        grid[trade_date.isoformat()] = [
            _format_cell(day.loc[rank]) if rank in day.index else ""
            for rank in grid.index
        ]
    return grid


def _format_cell(row: pd.Series | pd.DataFrame) -> str:
    if isinstance(row, pd.DataFrame):
        row = row.iloc[0]
    name = escape(str(row["sector_name"]))
    pct = row["pct_change"]
    if pd.isna(pct):
        return f'<div class="sector-cell flat"><span>{name}</span><small>—</small></div>'
    css_class = "up" if pct > 0 else "down" if pct < 0 else "flat"
    return (
        f'<div class="sector-cell {css_class}"><span>{name}</span>'
        f'<small>{pct:+.2f}%</small></div>'
    )


def render_grid_html(grid: pd.DataFrame) -> str:
    """Render the rotation grid with a sticky rank column and horizontal scrolling."""
    header = "".join(f"<th>{escape(str(column))}</th>" for column in grid.columns)
    body_rows = []
    for rank, row in grid.iterrows():
        cells = "".join(f"<td>{cell}</td>" for cell in row)
        body_rows.append(f"<tr><th>{int(rank)}</th>{cells}</tr>")
    return (
        '<div class="rotation-wrap"><table class="rotation-table">'
        f"<thead><tr><th>排名</th>{header}</tr></thead>"
        f"<tbody>{''.join(body_rows)}</tbody></table></div>"
    )


def export_rank_csv(rows: pd.DataFrame) -> bytes:
    """Export the documented long-table columns as an Excel-friendly UTF-8 CSV."""
    ranked = normalize_rank_data(rows)
    columns = [
        "trade_date",
        "rank",
        "sector_id",
        "sector_name",
        "pct_change",
        "source",
        "status",
    ]
    exported = ranked.reindex(columns=columns).copy()
    exported["trade_date"] = exported["trade_date"].astype(str)
    buffer = BytesIO()
    buffer.write(exported.to_csv(index=False).encode("utf-8-sig"))
    return buffer.getvalue()


def prepare_sector_detail(
    rows: pd.DataFrame,
    sector_id: str,
    expected_trade_dates: Iterable[object] | None = None,
) -> pd.DataFrame:
    """Build trailing returns on an explicit trading-day axis.

    When ``expected_trade_dates`` is provided, absent sector observations are kept
    as missing rows. A return window containing one of those gaps stays NULL.
    """
    ranked = normalize_rank_data(rows)
    detail = ranked[ranked["sector_id"].astype(str) == str(sector_id)].copy()
    detail = detail.sort_values("trade_date", kind="stable").reset_index(drop=True)
    if expected_trade_dates is not None:
        parsed = pd.to_datetime(list(expected_trade_dates), errors="coerce")
        dates = sorted({value.date() for value in parsed if not pd.isna(value)})
        if dates:
            sector_name = detail["sector_name"].iloc[-1] if not detail.empty else ""
            detail = (
                detail.drop_duplicates("trade_date", keep="last")
                .set_index("trade_date")
                .reindex(dates)
                .rename_axis("trade_date")
                .reset_index()
            )
            detail["sector_id"] = str(sector_id)
            detail["sector_name"] = detail["sector_name"].fillna(sector_name)
    daily_factor = 1 + detail["pct_change"] / 100
    for window in (5, 10, 20):
        detail[f"return_{window}d"] = (
            daily_factor.rolling(window, min_periods=window).apply(lambda x: x.prod(), raw=True) - 1
        ) * 100
    return detail.sort_values("trade_date", ascending=False).reset_index(drop=True)


DASHBOARD_CSS = """
<style>
.rotation-wrap { overflow-x: auto; max-width: 100%; }
.rotation-table { border-collapse: separate; border-spacing: 0; white-space: nowrap; }
.rotation-table th, .rotation-table td { border-bottom: 1px solid #eee; padding: .45rem .75rem; text-align: center; }
.rotation-table th:first-child { position: sticky; left: 0; z-index: 2; background: white; }
.sector-cell { display: flex; min-width: 7.5rem; flex-direction: column; gap: .1rem; }
.sector-cell small { font-variant-numeric: tabular-nums; }
.sector-cell.up small { color: #d62728; }
.sector-cell.down small { color: #169c52; }
.sector-cell.flat small { color: #777; }
</style>
"""
