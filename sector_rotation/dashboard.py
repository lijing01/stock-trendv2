"""Streamlit dashboard for intraday snapshots and confirmed daily rotation."""

from __future__ import annotations

import os
from datetime import date, timedelta
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st

from sector_rotation.storage.repository import SectorRepository
from sector_rotation.config import Config
from sector_rotation.services.calendar import trading_dates
from sector_rotation.ui import (
    DASHBOARD_CSS,
    export_rank_csv,
    prepare_rotation_grid,
    prepare_sector_detail,
    render_grid_html,
)


DB_PATH = Path(os.environ.get("SECTOR_DB_PATH", "data/sector_rotation.duckdb"))


@st.cache_data(ttl=3600)
def _load_trading_calendar() -> list[date]:
    return trading_dates()


def _load_rankings(
    repository: SectorRepository,
    source: str,
    sector_type: str,
    start: date,
    end: date,
    top_n: int,
) -> pd.DataFrame:
    return repository.rank(source, sector_type, start, end, top_n)


def main() -> None:
    st.set_page_config(page_title="热点轮动", layout="wide")
    st.title("热点轮动")
    st.markdown(DASHBOARD_CSS, unsafe_allow_html=True)

    with st.sidebar:
        st.header("筛选")
        source = "tdx"
        st.text_input("数据源", value="TDX", disabled=True)
        sector_type = st.radio("板块类型", ["concept", "industry"], horizontal=True)
        top_n = st.selectbox("Top N", [5, 10, 20, 50], index=2)
        period = st.selectbox("最近交易日", [5, 10, 20, 60, "自定义"], index=2)
        end = st.date_input("结束日期", value=datetime.now(ZoneInfo("Asia/Shanghai")).date())
        if period == "自定义":
            start = st.date_input("开始日期", value=end - timedelta(days=30))
        else:
            # The repository filters real trading dates; this only supplies a generous calendar window.
            start = end - timedelta(days=int(period) * 2 + 10)

    if start > end:
        st.error("开始日期不能晚于结束日期。")
        return

    if not DB_PATH.exists():
        st.info(
            f"尚无本地 TDX 数据（数据库：{DB_PATH}）。"
            "请先运行 `python -m sector_rotation.services.rotation_runner` 或 `python -m sector_rotation.cli sync`。"
        )
        return

    try:
        repository = SectorRepository(DB_PATH, read_only=True)
        now = datetime.now(ZoneInfo("Asia/Shanghai"))
        try:
            calendar = _load_trading_calendar()
            calendar_error = None
        except Exception as exc:
            calendar = None
            calendar_error = str(exc)
        try:
            snapshot_rows = repository.snapshot_rank(
                source, sector_type, int(top_n), as_of=now,
                stale_after=timedelta(minutes=10), trading_days=calendar,
            )
            snapshot_batches = repository.snapshot_batches(source, sector_type, now.date())
            snapshot_error = None
        except Exception as exc:
            snapshot_rows = pd.DataFrame()
            snapshot_batches = pd.DataFrame()
            snapshot_error = str(exc)
        rows = _load_rankings(repository, source, sector_type, start, end, int(top_n))
        coverage_rows = repository.coverage(source, sector_type, start, end)
    except Exception as exc:  # Streamlit must turn local DB/provider failures into an explicit UI state.
        if "repository" in locals():
            repository.close()
        st.error(f"读取排名失败：{exc}")
        return

    st.subheader("今日盘中")
    if snapshot_error:
        if "snapshot_batch" in snapshot_error or "sector_snapshot" in snapshot_error:
            st.info("当前数据库尚未初始化盘中快照表；已有历史收盘数据仍可读取。")
        else:
            st.warning(f"盘中快照读取失败：{snapshot_error}")
    elif snapshot_batches.empty:
        st.info("TDX 盘中采集尚未开放；P0 通过前不会产生新的正式快照。")
    else:
        latest_batch = snapshot_batches.iloc[0]
        showing_previous = (
            not snapshot_rows.empty
            and str(snapshot_rows.iloc[0]["batch_id"]) != str(latest_batch["batch_id"])
        )
        evidence = snapshot_rows.iloc[0] if not snapshot_rows.empty else latest_batch
        expected = int(evidence["expected_count"] or 0)
        valid = int(evidence["valid_count"] or 0)
        failed = int(evidence["failed_count"] or 0)
        batch_status = str(evidence.get("batch_status", evidence["status"]))
        intraday_coverage = valid / expected if expected else float("nan")
        fetched_at = snapshot_rows["fetched_at"].max() if not snapshot_rows.empty else latest_batch["finished_at"]
        quote_at = snapshot_rows["quote_at"].max() if not snapshot_rows.empty else None
        freshness = str(snapshot_rows.iloc[0]["freshness_status"]) if not snapshot_rows.empty else "unknown"
        status = "盘中"
        if batch_status != "complete" or intraday_coverage < Config().coverage_threshold:
            status = "不完整"
        elif freshness == "stale":
            status = "已过期"
        elif freshness == "closed":
            status = "已收盘/休市"
        elif freshness == "unknown":
            status = "时效未知"
        intraday_metrics = st.columns(5)
        intraday_metrics[0].metric("批次状态", status)
        intraday_metrics[1].metric("有效/总数", f"{valid}/{expected}")
        intraday_metrics[2].metric("失败数", str(failed))
        intraday_metrics[3].metric("覆盖率", "—" if pd.isna(intraday_coverage) else f"{intraday_coverage:.1%}")
        intraday_metrics[4].metric("数据时间", str(quote_at) if pd.notna(quote_at) else str(fetched_at))
        if pd.isna(quote_at):
            st.caption("来源未提供报价时间，上方显示抓取时间。")
        if showing_previous:
            st.warning("最新采集批次失败，当前显示上一有效批次。")
        if freshness == "stale":
            st.warning("最新盘中批次已超过 10 分钟。")
        if freshness == "unknown" and calendar_error:
            st.warning(f"交易日历不可用，无法判断盘中数据是否过期：{calendar_error}")
        if batch_status != "complete" or intraday_coverage < Config().coverage_threshold:
            st.warning("最新批次覆盖不足，排名仅代表本批次有效板块。")
        if latest_batch.get("error_summary"):
            st.warning(f"最新采集错误：{latest_batch['error_summary']}")
        if snapshot_rows.empty:
            st.warning("最新批次没有有效板块数据。")
        else:
            display = snapshot_rows[["rank", "sector_name", "pct_change", "amount"]].copy()
            display.columns = ["排名", "板块", "涨跌幅(%)", "成交额"]
            st.dataframe(display, hide_index=True, use_container_width=True)

    st.subheader("历史收盘")
    if rows.empty:
        repository.close()
        st.warning("所选日期范围没有已确认收盘的板块排名；可能是非交易日、同步失败或数据尚未收盘。")
        return

    rows = rows.copy()
    dates = sorted(set(pd.to_datetime(rows["trade_date"]).dt.date) |
                   set(pd.to_datetime(coverage_rows["trade_date"]).dt.date), reverse=True)
    if period != "自定义":
        dates = dates[: int(period)]
        rows = rows[pd.to_datetime(rows["trade_date"]).dt.date.isin(dates)]
        if "trade_date" in coverage_rows:
            coverage_dates = pd.to_datetime(
                coverage_rows["trade_date"], errors="coerce"
            ).dt.date
            coverage_rows = coverage_rows[coverage_dates.isin(dates)]

    last_update = rows.get("fetched_at", pd.Series(dtype="datetime64[ns]")).max()
    if "coverage" in coverage_rows:
        coverage_series = pd.to_numeric(coverage_rows["coverage"], errors="coerce")
    elif {"expected_count", "valid_count"}.issubset(coverage_rows.columns):
        expected = pd.to_numeric(coverage_rows["expected_count"], errors="coerce")
        valid = pd.to_numeric(coverage_rows["valid_count"], errors="coerce")
        coverage_series = valid / expected.where(expected > 0)
    else:
        coverage_series = pd.Series(dtype=float)
    coverage = coverage_series.min()
    state = "收盘"
    unknown_universe = (
        "universe_status" in coverage_rows
        and coverage_rows["universe_status"].ne("known").any()
    )
    covered_dates = set(pd.to_datetime(coverage_rows["trade_date"]).dt.date) if not coverage_rows.empty else set()
    missing_coverage = not set(dates).issubset(covered_dates) or coverage_series.isna().any()
    threshold = Config().coverage_threshold
    if missing_coverage or (not coverage_series.empty and coverage_series.lt(threshold).any()) or unknown_universe:
        state = "不完整"
    metrics = st.columns(4)
    metrics[0].metric("数据源", source.upper())
    metrics[1].metric("状态", state)
    metrics[2].metric("最低覆盖率", "—" if pd.isna(coverage) else f"{coverage:.1%}")
    metrics[3].metric("最后更新时间", "—" if pd.isna(last_update) else str(last_update))
    if unknown_universe:
        st.warning("历史板块总数未知：当前排名仅代表已观察到的板块范围，不能视为完整市场榜单。")
    if missing_coverage:
        st.warning("部分排名缺少覆盖率信息，无法确认完整性。")
    if not coverage_series.empty and coverage_series.lt(threshold).any():
        st.warning(f"部分交易日覆盖率低于 {threshold:.0%}，排名不完整；缺失板块不会以零值或假数据补齐。")

    grid = prepare_rotation_grid(rows, int(top_n), dates)
    st.markdown(render_grid_html(grid), unsafe_allow_html=True)
    st.download_button(
        "导出长表 CSV",
        data=export_rank_csv(rows),
        file_name=f"sector_rotation_{source}_{sector_type}_{start}_{end}.csv",
        mime="text/csv",
    )

    st.subheader("板块详情")
    choices = (
        rows[["sector_id", "sector_name"]]
        .drop_duplicates("sector_id")
        .sort_values("sector_name")
    )
    labels = dict(zip(choices["sector_id"].astype(str), choices["sector_name"]))
    selected = st.selectbox(
        "选择板块",
        list(labels),
        format_func=lambda sector_id: labels[sector_id],
    )
    try:
        history = repository.sector_history(
            source, sector_type, selected, start, end
        )
        # A provider may retain daily observations outside Top N. Add rank when the
        # repository history endpoint returns it; otherwise leave it explicitly blank.
        if "rank" not in history:
            rank_lookup = rows[["trade_date", "sector_id", "rank"]]
            history = history.merge(rank_lookup, on=["trade_date", "sector_id"], how="left")
        expected_dates = (
            coverage_rows["trade_date"].tolist()
            if "trade_date" in coverage_rows
            else None
        )
        detail = prepare_sector_detail(history, selected, expected_dates)
    except Exception as exc:
        st.warning(f"板块历史读取失败：{exc}")
        expected_dates = (
            coverage_rows["trade_date"].tolist()
            if "trade_date" in coverage_rows
            else None
        )
        detail = prepare_sector_detail(rows, selected, expected_dates)
    detail_columns = [
        "trade_date",
        "rank",
        "pct_change",
        "return_5d",
        "return_10d",
        "return_20d",
    ]
    st.dataframe(detail.reindex(columns=detail_columns), hide_index=True, use_container_width=True)
    repository.close()


if __name__ == "__main__":
    main()
