"""Build a self-contained rotation report from isolated TDX probe artifacts."""

from __future__ import annotations

import argparse
from datetime import date, datetime
from html import escape
import json
import math
from pathlib import Path
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo


SHANGHAI = ZoneInfo("Asia/Shanghai")
TYPE_LABELS = {"GN": "概念板块", "HY": "行业板块"}
RANKING_DISPLAY_TOP = 15
CONCEPT_HOTSPOT_DISPLAY_LIMIT = 20
ROLE_META = {
    "candidate": ("持续候选", "role-cand"),
    "basic": ("基础观察", "role-basic"),
    "launch": ("启动信号", "role-launch"),
    "lifecycle": ("阶段跟踪", "role-life"),
}


def _read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _finite_positive(value) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) and result > 0 else None


def load_rankings(
    raw_dir: Path,
    trading_days: list[date],
    *,
    as_of: date,
    days: int = 5,
    top: int = 20,
    include_as_of: bool = False,
) -> tuple[list[date], dict[str, dict[date, list[dict]]], dict[str, dict[date, tuple[int, int]]]]:
    """Load probe JSON and rank close-to-close observations.

    ``include_as_of`` admits the current trading day's in-progress bar.  Callers
    must label that result as intraday; the bar is not a verified closing price.
    """
    if days < 1 or top < 1:
        raise ValueError("days and top must be positive")
    calendar = sorted({
        day for day in trading_days
        if day < as_of or (include_as_of and day == as_of)
    })
    if len(calendar) < days + 1:
        raise ValueError("交易日历不足以计算五日及其前收盘")
    target_dates = calendar[-days:]
    previous = {calendar[index]: calendar[index - 1] for index in range(1, len(calendar))}
    rankings: dict[str, dict[date, list[dict]]] = {}
    coverage: dict[str, dict[date, tuple[int, int]]] = {}

    for type_name in TYPE_LABELS:
        catalog = _read_json(raw_dir / f"catalog_{type_name}.json")
        sectors: dict[str, str] = {}
        for item in catalog:
            code, name = str(item.get("code", "")), str(item.get("name", ""))
            if not code or not name or code in sectors:
                raise ValueError(f"{type_name} 目录存在空值或重复代码: {code}")
            sectors[code] = name
        daily: dict[date, list[dict]] = {day: [] for day in target_dates}
        for code, name in sectors.items():
            path = raw_dir / f"bars_{type_name}_{code}.json"
            if not path.exists():
                continue
            closes = {}
            for bar in _read_json(path):
                day = date.fromisoformat(str(bar.get("datetime", ""))[:10])
                if day in closes:
                    raise ValueError(f"{type_name}/{code} 日线日期重复: {day}")
                closes[day] = _finite_positive(bar.get("close"))
            for day in target_dates:
                current, prior = closes.get(day), closes.get(previous[day])
                if current is None or prior is None:
                    continue
                daily[day].append({
                    "sector_id": code,
                    "sector_name": name,
                    "pct_change": (current / prior - 1) * 100,
                })
        rankings[type_name] = {}
        coverage[type_name] = {}
        for day in target_dates:
            rows = sorted(daily[day], key=lambda row: (-row["pct_change"], row["sector_id"]))
            rankings[type_name][day] = rows[:top]
            coverage[type_name][day] = (len(rows), len(sectors))
    return target_dates, rankings, coverage


def rankings_from_series(
    series_by_type: Mapping[str, list[Any]],
    trading_days: list[date],
    *,
    as_of: date,
    days: int = 5,
    top: int = 20,
    include_as_of: bool = False,
) -> tuple[list[date], dict[str, dict[date, list[dict]]], dict[str, dict[date, tuple[int, int]]]]:
    """Rank close-to-close observations directly from in-memory SectorSeries."""
    if days < 1 or top < 1:
        raise ValueError("days and top must be positive")
    calendar = sorted({
        day for day in trading_days
        if day < as_of or (include_as_of and day == as_of)
    })
    if len(calendar) < days + 1:
        raise ValueError("交易日历不足以计算五日及其前收盘")
    target_dates = calendar[-days:]
    previous = {calendar[index]: calendar[index - 1] for index in range(1, len(calendar))}
    rankings: dict[str, dict[date, list[dict]]] = {}
    coverage: dict[str, dict[date, tuple[int, int]]] = {}

    for type_name in TYPE_LABELS:
        sectors = list(series_by_type.get(type_name) or [])
        daily: dict[date, list[dict]] = {day: [] for day in target_dates}
        for sector in sectors:
            by_day = {bar.trade_date: bar for bar in sector.daily}
            for day in target_dates:
                bar = by_day.get(day)
                if bar is None:
                    continue
                pct = bar.pct_change
                if pct is None or not math.isfinite(float(pct)):
                    prev_bar = by_day.get(previous[day])
                    curr_c = _finite_positive(bar.close)
                    prev_c = _finite_positive(prev_bar.close) if prev_bar is not None else None
                    if curr_c is None or prev_c is None:
                        continue
                    pct = (curr_c / prev_c - 1.0) * 100.0
                daily[day].append({
                    "sector_id": sector.sector_id,
                    "sector_name": sector.sector_name,
                    "pct_change": float(pct),
                })
        rankings[type_name] = {}
        coverage[type_name] = {}
        for day in target_dates:
            rows = sorted(daily[day], key=lambda row: (-row["pct_change"], row["sector_id"]))
            rankings[type_name][day] = rows[:top]
            coverage[type_name][day] = (len(rows), len(sectors))
    return target_dates, rankings, coverage


def _fmt_pct_span(value: float | None) -> str:
    if value is None:
        return '<span class="flat">—</span>'
    css = "up-txt" if value > 0 else "down-txt" if value < 0 else "flat-txt"
    return f'<span class="{css}">{value * 100:+.2f}%</span>'


def _fmt_pct_plain(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value * 100:+.2f}%"


def _fmt_num(value: float | None, digits: int = 2) -> str:
    if value is None:
        return "—"
    return f"{value:.{digits}f}"


def _stage_badge_class(stage: str) -> str:
    mapping = {
        "启动": "st-launch",
        "发酵": "st-ferment",
        "高潮": "st-climax",
        "分歧": "st-diverge",
        "退潮": "st-fade",
        "未知": "st-unknown",
        "未确认": "st-unknown",
    }
    return mapping.get(stage, "st-normal")


def _render_stage_cell(row: Mapping[str, Any]) -> str:
    stage = str(row.get("confirmed_stage", "未知"))
    raw = str(row.get("raw_signal", "未知"))
    start_unknown = bool(row.get("stage_start_unknown"))
    start_date = row.get("stage_start_date")
    duration = row.get("duration_trading_days")
    is_unknown = bool(row.get("is_today_unknown"))
    last_stage = row.get("last_confirmed_stage")
    last_date = row.get("last_confirmed_date")

    start_text = "起点未知" if start_unknown or not start_date else f"{str(start_date)[5:]}起"
    dur_text = f"{duration}日" if duration is not None else "持续未知"
    parts = [f'<span class="badge {_stage_badge_class(stage)}">{escape(stage)}</span>']
    if raw != stage:
        parts.append(f'<small class="sub">原始:{escape(raw)}</small>')
    if is_unknown:
        if last_stage and last_date:
            parts.append(
                f'<small class="warn-text">当日未知 · 最近:{escape(str(last_stage))}({escape(str(last_date)[5:])})</small>'
            )
        else:
            parts.append('<small class="warn-text">当日状态未知</small>')
    else:
        parts.append(f'<small class="sub">{escape(start_text)} · {escape(dur_text)}</small>')
    return '<div class="cell-stack">' + "".join(parts) + "</div>"


def _merge_unified_rows_fallback(
    group: Mapping[str, Any],
    *,
    model_key: str | None,
) -> list[dict[str, Any]]:
    """Fallback row merger for callers passing legacy hotspot payloads without unified_rows."""
    mode = group.get("mode")
    if mode == "basic_observation":
        primary_rows = (group.get("basic_observation") or {}).get("rows") or []
        primary_role = "basic"
        launch_rows = group.get("launch_signals") or []
    else:
        model_block = (group.get("models") or {}).get(model_key or "light_v1") or {}
        primary_rows = model_block.get("confirmed_candidates") or []
        primary_role = "candidate"
        launch_rows = model_block.get("launch_signals") or group.get("launch_signals") or []

    lifecycle_map: dict[str, dict[str, Any]] = {}
    for item in group.get("lifecycle_history") or []:
        sid = str(item.get("sector_id", ""))
        if sid:
            lifecycle_map[sid] = item

    launch_ids = {str(r["sector_id"]) for r in launch_rows}
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()

    def push(base: Mapping[str, Any], roles: list[str]) -> None:
        sid = str(base["sector_id"])
        row = dict(base)
        row["roles"] = roles
        lc = lifecycle_map.get(sid)
        row["history"] = (lc.get("history") or [])[-10:] if lc else []
        merged.append(row)
        seen.add(sid)

    for r in primary_rows:
        sid = str(r["sector_id"])
        if sid in seen:
            continue
        roles = [primary_role]
        if sid in launch_ids:
            roles.append("launch")
        push(r, roles)

    for r in launch_rows:
        sid = str(r["sector_id"])
        if sid in seen:
            continue
        push(r, ["launch"])

    for sid, lc in lifecycle_map.items():
        if sid in seen:
            continue
        latest = lc.get("latest") or {}
        row = {
            "sector_id": sid,
            "sector_name": lc.get("sector_name", sid),
            **latest,
        }
        push(row, ["lifecycle"])

    return merged


def _render_unified_table(
    rows: list[dict[str, Any]],
    *,
    table_id: str,
    is_basic: bool,
    primary_role: str,
    primary_label: str,
    active: bool = True,
) -> str:
    counts = {
        "all": len(rows),
        primary_role: sum(primary_role in (r.get("roles") or []) for r in rows),
        "launch": sum("launch" in (r.get("roles") or []) for r in rows),
        "lifecycle": sum("lifecycle" in (r.get("roles") or []) for r in rows),
    }

    filter_buttons = [
        f'<button type="button" class="pill active" data-filter="all" data-table="{table_id}">全部 ({counts["all"]})</button>',
        f'<button type="button" class="pill" data-filter="{primary_role}" data-table="{table_id}">{escape(primary_label)} ({counts[primary_role]})</button>',
        f'<button type="button" class="pill" data-filter="launch" data-table="{table_id}">启动信号 ({counts["launch"]})</button>',
    ]
    if counts["lifecycle"] > 0:
        filter_buttons.append(
            f'<button type="button" class="pill" data-filter="lifecycle" data-table="{table_id}">阶段跟踪 ({counts["lifecycle"]})</button>'
        )

    if not rows:
        body_html = '<tr><td colspan="8" class="empty-note">当前无满足展示条件的板块。</td></tr>'
    else:
        body_rows = []
        for idx, row in enumerate(rows, 1):
            roles = list(row.get("roles") or [])
            role_attr = " ".join(roles)
            role_badges = "".join(
                f'<span class="role {ROLE_META.get(role, (role, "role-life"))[1]}">'
                f'{escape(ROLE_META.get(role, (role, "role-life"))[0])}</span>'
                for role in roles
            )

            rank_val = row.get("current_rank")
            rank_text = f"今日#{int(rank_val)}" if rank_val is not None else "今日#—"
            pcount = row.get("persistence_count")
            pcount_text = f"{pcount}/5上榜" if pcount is not None else "—/5上榜"
            if is_basic:
                score_rank_html = (
                    f'<div class="cell-stack"><b>{escape(pcount_text)}</b>'
                    f'<small class="sub">{escape(rank_text)}</small></div>'
                )
            else:
                score_rank_html = (
                    f'<div class="cell-stack"><b>{_fmt_num(row.get("total_score"), 1)}</b>'
                    f'<small class="sub">{escape(rank_text)} · {escape(pcount_text)}</small></div>'
                )

            perf_html = f'<div class="cell-stack"><span>{_fmt_pct_span(row.get("r5"))} / {_fmt_pct_span(row.get("r10"))}</span>'
            if not is_basic:
                perf_html += (
                    f'<small class="sub">超额 {_fmt_pct_plain(row.get("r5_excess"))} / '
                    f'{_fmt_pct_plain(row.get("r10_excess"))}</small>'
                )
            perf_html += "</div>"

            trend_text = f'趋势 {_fmt_num(row.get("trend_score"), 0)}'
            top_metric = (
                trend_text
                if is_basic
                else f'RS {_fmt_num(row.get("rs_score"), 1)} · {trend_text}'
            )
            sub_metrics = [f'量比 {_fmt_num(row.get("amount_ratio"), 2)}']
            if row.get("breadth_score") is not None:
                sub_metrics.append(f'广度 {_fmt_num(row.get("breadth_score"), 1)}')
            factor_html = (
                f'<div class="cell-stack"><span>{escape(top_metric)}</span>'
                f'<small class="sub">{escape(" · ".join(sub_metrics))}</small></div>'
            )

            history = (row.get("history") or [])[-10:]
            trail = "".join(
                f'<span class="dot {_stage_badge_class(pt["confirmed_stage"])}" '
                f'title="{escape(str(pt["trade_date"]))} 原始:{escape(str(pt["raw_signal"]))} 确认:{escape(str(pt["confirmed_stage"]))}">'
                f'{escape(str(pt["trade_date"])[5:])} {escape(str(pt["confirmed_stage"])[:2])}</span>'
                for pt in history
            )
            evidence = "；".join(row.get("stage_evidence") or [])
            reason = str(row.get("change_reason") or "")
            note_line = reason if (reason and reason != evidence) else evidence
            if reason and evidence and evidence not in reason:
                note_line = f"{reason} · {evidence}"
            trail_html = (
                f'<div class="cell-stack">'
                + (f'<div class="trail">{trail}</div>' if trail else "")
                + f'<small class="sub">{escape(note_line or "—")}</small></div>'
            )

            body_rows.append(
                f'<tr data-roles="{escape(role_attr)}">'
                f"<td>{idx}</td>"
                f'<td class="left"><b>{escape(str(row["sector_name"]))}</b><small class="sub">{escape(str(row["sector_id"]))}</small></td>'
                f'<td><div class="role-list">{role_badges}</div></td>'
                f"<td>{score_rank_html}</td>"
                f"<td>{perf_html}</td>"
                f"<td>{factor_html}</td>"
                f"<td>{_render_stage_cell(row)}</td>"
                f'<td class="left">{trail_html}</td>'
                "</tr>"
            )
        body_html = "".join(body_rows)

    col4_head = "上榜 / 排名" if is_basic else "模型分 / 排名"
    return (
        f'<div class="model-view {"active" if active else ""}" data-model-view="{table_id}">'
        f'<div class="filter-bar">{"".join(filter_buttons)}</div>'
        f'<div class="table-wrap"><table class="hs-table" id="{table_id}"><thead><tr>'
        f"<th>#</th><th>板块</th><th>类别</th><th>{col4_head}</th>"
        "<th>5 / 10日表现</th><th>趋势 / 量广</th><th>当前阶段</th><th>近期阶段轨迹与依据</th>"
        f"</tr></thead><tbody>{body_html}</tbody></table></div></div>"
    )


def _render_hotspot_group_section(hotspots: Mapping[str, Any], type_name: str) -> str:
    group = (hotspots.get("groups") or {}).get(type_name)
    if not group:
        return ""
    params = hotspots.get("parameters") or {}
    gate = group.get("quality_gate") or {}
    iso = hotspots.get("intraday_isolation") or {}
    bench = hotspots.get("benchmark") or {}
    same_source = hotspots.get("same_source_check")
    mode = group.get("mode")
    trade_date = str(group.get("trade_date") or "无")

    # Compact single-line summary bar
    summary_items = [
        f'<span><b>收盘基准</b> {escape(trade_date)}{"（盘中已隔离）" if hotspots.get("report_status") == "intraday" else ""}</span>',
        f'<span><b>覆盖</b> {gate.get("valid_count", 0)}/{gate.get("expected_count", 0)} ({"通过" if gate.get("passed") else "不足"})</span>',
    ]
    if mode == "basic_observation":
        summary_items.append('<span><b>模式</b> 基础观察（缺基准 · 确认候选 0）</span>')
    elif mode == "scored":
        light_cnt = ((group.get("models") or {}).get("light_v1") or {}).get("confirmed_count", 0)
        summary_items.append(
            f'<span><b>基准</b> {escape(str(bench.get("name") or "已配置"))} · light_v1 候选 {light_cnt}</span>'
        )
    if isinstance(same_source, Mapping):
        ss_group = (same_source.get("groups") or {}).get(type_name)
        if ss_group:
            bar_chk = ss_group.get("vs_next_historical_bar") or {}
            pre_chk = ss_group.get("vs_next_catalog_pre_close") or {}
            ok = bar_chk.get("mismatched", 0) == 0 and pre_chk.get("mismatched", 0) == 0
            summary_items.append(
                f'<span><b>同源校验</b> {"一致" if ok else "存在差异"} ({bar_chk.get("matched", 0)}/{bar_chk.get("checked", 0)})</span>'
            )
    summary_items.append(
        f'<span>{escape(str(hotspots.get("research_status", "研究观察")))} · {escape(str(hotspots.get("replay_label", "当前目录回放")))}</span>'
    )

    # Collapsible detail panel for full auditability without clutter
    detail_lines = [
        f"<li><b>筛选与确认条件（待验证默认值）：</b>近5日至少 {params.get('candidate_min_persistence_count', 2)} 次日涨幅Top20，"
        f"RS ≥ {params.get('candidate_min_rs_score', 70)}，"
        f"{'5日及10日超额收益均为正，' if params.get('candidate_require_positive_excess', True) else ''}"
        f"每组最多 {params.get('candidate_top_n', 20)} 个；阶段确认：启动同日观察，其余连续 {params.get('lifecycle_confirmation_days', 2)} 个有效交易日确认。</li>",
        f"<li><b>覆盖率门禁：</b>有效 {gate.get('valid_count', 0)}/{gate.get('expected_count', 0)}，"
        f"窗口最小覆盖 {((gate.get('min_coverage') or 0) * 100):.1f}%（阈值 {((gate.get('coverage_threshold') or 0.95) * 100):.0f}%）。</li>",
    ]
    if hotspots.get("report_status") == "intraday":
        detail_lines.append(
            f"<li><b>盘中隔离：</b>{escape(str(iso.get('note') or '盘中仅更新盘中榜，收盘候选与阶段历史保持最近收盘批次。'))}</li>"
        )
    if mode == "basic_observation":
        detail_lines.append(
            "<li><b>基础观察说明：</b>未配置基准 CSV，仅展示绝对收益、5日上榜持续性与趋势，不产出 light_v1/full_v1 分数，不计入确认候选数；缺成分广度与成交额校验，不启用 full_v1。</li>"
        )
    elif mode == "scored":
        full_block = (group.get("models") or {}).get("full_v1") or {}
        if not full_block.get("enabled"):
            detail_lines.append(
                f"<li><b>full_v1 状态：</b>未启用（{escape(str(full_block.get('reason') or '待校验成交额与成分广度'))}）。</li>"
            )
    if isinstance(same_source, Mapping):
        ss_group = (same_source.get("groups") or {}).get(type_name)
        if ss_group:
            bar_chk = ss_group.get("vs_next_historical_bar") or {}
            pre_chk = ss_group.get("vs_next_catalog_pre_close") or {}
            detail_lines.append(
                f"<li><b>同源检查（{escape(str(same_source.get('trade_date', '')))}）：</b>"
                f"历史日线 {bar_chk.get('matched', 0)}/{bar_chk.get('checked', 0)} 一致（最大相对差 {bar_chk.get('max_rel_diff', 0):.6f}），"
                f"目录 pre_close {pre_chk.get('matched', 0)}/{pre_chk.get('checked', 0)} 一致。"
                f"{escape(str(same_source.get('disclosure', '')))}</li>"
            )
    if hotspots.get("research_note"):
        detail_lines.append(f"<li><b>研究标签：</b>{escape(str(hotspots['research_note']))}</li>")

    stage_chips = "".join(
        f'<span class="badge {_stage_badge_class(st)}">{escape(st)} {cnt}</span>'
        for st, cnt in (group.get("stage_summary") or {}).items()
    )
    lc_dates = group.get("lifecycle_dates") or []
    span_note = f"{lc_dates[0]}–{lc_dates[-1]}" if lc_dates else ""

    header_html = (
        f'<div class="hotspots-block">'
        f'<div class="hs-head"><h2>收盘热点与生命周期（{escape(str(group.get("label", type_name)))}）</h2>'
        f'<div class="stage-chips">{stage_chips}</div></div>'
        f'<div class="hs-summary">{"".join(summary_items)}'
        f'<details class="hs-details"><summary>口径与校验明细{(" · " + escape(span_note)) if span_note else ""}</summary>'
        f'<ul>{"".join(detail_lines)}</ul></details></div>'
    )

    if mode == "insufficient_data":
        issues = "；".join(gate.get("issues") or []) or "未通过覆盖率或收盘口径门禁"
        return (
            header_html
            + f'<div class="warn-box"><b>该组数据不足</b>分母：{gate.get("expected_count", 0)}，'
            f'有效数：{gate.get("valid_count", 0)}，采集完成：{escape(str(gate.get("collection_finished_at") or "未知"))}。'
            f'原因：{escape(issues)}。</div></div>'
        )

    display_limit = CONCEPT_HOTSPOT_DISPLAY_LIMIT if type_name == "GN" else None

    def _cap_rows(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return list(items[:display_limit]) if display_limit is not None else list(items)

    if mode == "basic_observation":
        rows = group.get("unified_rows")
        if rows is None:
            rows = _merge_unified_rows_fallback(group, model_key=None)
        table_html = _render_unified_table(
            _cap_rows(rows),
            table_id=f"hs-{type_name}-basic",
            is_basic=True,
            primary_role="basic",
            primary_label="基础观察",
            active=True,
        )
        return header_html + table_html + "</div>"

    models = group.get("models") or {}
    light = models.get("light_v1") or {}
    full = models.get("full_v1") or {}
    light_rows = light.get("unified_rows")
    if light_rows is None:
        light_rows = _merge_unified_rows_fallback(group, model_key="light_v1")

    model_switch_html = ""
    tables_html = _render_unified_table(
        _cap_rows(light_rows),
        table_id=f"hs-{type_name}-light_v1",
        is_basic=False,
        primary_role="candidate",
        primary_label="持续候选",
        active=True,
    )
    if full.get("enabled"):
        full_rows = full.get("unified_rows")
        if full_rows is None:
            full_rows = _merge_unified_rows_fallback(group, model_key="full_v1")
        model_switch_html = (
            f'<div class="model-switch" data-group="{type_name}">'
            f'<button type="button" class="pill active" data-model-target="hs-{type_name}-light_v1">light_v1 ({light.get("confirmed_count", 0)})</button>'
            f'<button type="button" class="pill" data-model-target="hs-{type_name}-full_v1">full_v1 ({full.get("confirmed_count", 0)})</button>'
            "</div>"
        )
        tables_html += _render_unified_table(
            _cap_rows(full_rows),
            table_id=f"hs-{type_name}-full_v1",
            is_basic=False,
            primary_role="candidate",
            primary_label="持续候选",
            active=False,
        )

    return header_html + model_switch_html + tables_html + "</div>"


def _render_single_selection_view(
    selection: Mapping[str, Any],
    *,
    view_mode: str,
    outer_report_status: str,
) -> str:
    """Render one selection pane (either 'intraday' live or 'close' confirmed)."""
    summary = selection.get("summary") or {}
    models = selection.get("models") or {}
    res_summary = selection.get("resonance_summary") or {}
    q_counts = res_summary.get("quadrant_counts") or {}
    pit_status = str(selection.get("pit_status") or "unknown")
    trade_date = str(selection.get("trade_date") or "无")
    candidates = list(selection.get("candidate_stocks") or [])
    independent_candidates = list(selection.get("independent_candidate_stocks") or [])
    resonance_empty_reason = str(selection.get("resonance_empty_reason") or "")
    distorted = list(selection.get("weight_distorted_sectors") or [])
    clusters = list(selection.get("concept_clusters") or [])
    concept_leaders = list(selection.get("concept_leaders") or [])
    industry_leaders = list(selection.get("industry_leaders") or [])
    readiness_note = selection.get("readiness_note")
    intraday_meta = selection.get("intraday_meta") or {}

    warnings: list[str] = []
    if view_mode == "intraday":
        raw_qt = str(intraday_meta.get("quote_time") or selection.get("known_at") or "")
        qt_short = raw_qt[11:19] if len(raw_qt) >= 19 else (raw_qt or "实时")
        elapsed = intraday_meta.get("elapsed_minutes")
        factor = intraday_meta.get("projection_factor")
        members_base = str(intraday_meta.get("members_base_date") or "最近收盘日")
        new_cnt = intraday_meta.get("new_candidate_count")
        kept_cnt = intraday_meta.get("kept_candidate_count")
        elapsed_txt = (
            f"已开盘 {float(elapsed):.0f}/240 分钟（成交额按 {float(factor):.2f}x 折算全天口径）"
            if elapsed is not None and factor is not None
            else "成交额按盘中进度折算全天口径"
        )
        vs_txt = (
            f" · 较昨收：新晋 {new_cnt} / 维持 {kept_cnt}"
            if new_cnt is not None and kept_cnt is not None
            else ""
        )
        warnings.append(
            f'<div class="notice"><b>盘中实时生成说明</b>'
            f"快照时间：{escape(qt_short)} · {escape(elapsed_txt)} · 成分股底座：{escape(members_base)}{escape(vs_txt)}。"
            "盘中未收盘结果仅作实时观察且绝不写入正式库，不构成买卖建议。</div>"
        )
        if intraday_meta.get("early_open_warning"):
            early_msg = str(
                intraday_meta.get("early_open_note")
                or "开盘前15分钟量能折算波动较大，盘中放量比与权重失真判定仅供参考。"
            )
            warnings.append(
                f'<div class="warn-box"><b>开盘前15分钟量能折算波动较大</b>{escape(early_msg)}</div>'
            )
    elif outer_report_status == "intraday":
        warnings.append(
            f'<div class="notice"><b>盘中隔离提示（昨收确认快照）</b>'
            f"以下结果严格保持最近已确认收盘基准日（{escape(trade_date)}），不受今日盘中波动影响。</div>"
        )

    if pit_status in ("static_members_replay", "intraday_static_members_replay") or selection.get("replay_warning"):
        warnings.append(
            f'<div class="warn-box"><b>静态成分股回放警告（static_members_replay）</b>'
            f'{escape(str(selection.get("replay_warning") or "历史日期缺失当日成分股快照，存在前视偏差，仅作研究观察。"))}</div>'
        )
    if readiness_note:
        warnings.append(
            f'<div class="notice"><b>M1/M2 数据就绪提示</b>{escape(str(readiness_note))}</div>'
        )

    validation = selection.get("data_validation")
    validation_summary_span = ""
    validation_detail_li = ""
    if isinstance(validation, Mapping):
        val_status = str(validation.get("status") or "pass")
        val_summary = validation.get("summary") or {}
        val_warnings = [str(w) for w in (validation.get("warnings") or [])]
        val_checks = validation.get("checks") or {}
        metric_parts: list[str] = []
        cat_total = val_summary.get("catalog_total")
        if cat_total is not None and int(cat_total) > 0:
            metric_parts.append(f"目录{int(cat_total)}")
        quote_cov = val_summary.get("quote_coverage")
        stock_rate = val_summary.get("stock_sync_rate")
        if quote_cov is not None:
            metric_parts.append(f"成分{float(quote_cov) * 100:.1f}%")
        elif stock_rate is not None:
            metric_parts.append(f"个股{float(stock_rate) * 100:.1f}%")
        corr_val = val_summary.get("pearson_corr")
        if corr_val is not None:
            metric_parts.append(f"指股相关{float(corr_val):.2f}")
        metrics_suffix = f" ({' · '.join(metric_parts)})" if metric_parts else ""

        if val_status == "warn":
            validation_summary_span = (
                f'<span><b>数据体检</b> <span class="warn-text">告警 ({len(val_warnings)})'
                f"{escape(metrics_suffix)}</span></span>"
            )
            banner_txt = "；".join(val_warnings[:4])
            if len(val_warnings) > 4:
                banner_txt += f" 等共 {len(val_warnings)} 项"
            warnings.append(
                f'<div class="notice"><b>数据体检告警</b>{escape(banner_txt)}</div>'
            )
            val_detail_parts: list[str] = []
            cat_per_type = ((val_checks.get("catalog_drift") or {}).get("metrics") or {}).get("per_type") or {}
            for type_key, type_lbl in TYPE_LABELS.items():
                info = cat_per_type.get(type_key) or {}
                added = info.get("added") or []
                removed = info.get("removed") or []
                renamed = info.get("renamed") or []
                if added:
                    val_detail_parts.append(
                        f"{type_lbl}新增：{'、'.join(str(x.get('sector_name', '')) for x in added[:5])}"
                    )
                if removed:
                    val_detail_parts.append(
                        f"{type_lbl}移除：{'、'.join(str(x.get('sector_name', '')) for x in removed[:5])}"
                    )
                if renamed:
                    renamed_txt = "、".join(
                        f"{x.get('old_name', '')}→{x.get('new_name', '')}"
                        for x in renamed[:5]
                    )
                    val_detail_parts.append(f"{type_lbl}改名：{renamed_txt}")
            top_div = ((val_checks.get("index_constituent_consistency") or {}).get("metrics") or {}).get("top_divergent") or []
            if top_div:
                div_txt = "、".join(
                    f"{d.get('sector_name', '')}(指{float(d.get('index_pct', 0)) * 100:+.2f}%/股{float(d.get('member_mean_pct', 0)) * 100:+.2f}%)"
                    for d in top_div[:5]
                )
                val_detail_parts.append(f"指股偏离Top5：{div_txt}")
            if not val_detail_parts and val_warnings:
                val_detail_parts.extend(val_warnings[:5])
            if val_detail_parts:
                validation_detail_li = (
                    f'<li><b>数据体检明细：</b>{escape("；".join(val_detail_parts))}。</li>'
                )
        else:
            validation_summary_span = (
                f'<span><b>数据体检</b> 通过{escape(metrics_suffix)}</span>'
            )

    date_label = "盘中日期" if view_mode == "intraday" else "收盘基准"
    regime_gate = selection.get("market_regime_gate")
    regime_summary_span = ""
    if isinstance(regime_gate, Mapping) and regime_gate.get("total_score") is not None:
        g_score = float(regime_gate["total_score"])
        g_label = str(regime_gate.get("regime_label") or "中性")
        g_cls = "st-ferment" if g_label == "强势" else "st-fade" if g_label == "弱势" else "st-climax"
        regime_summary_span = (
            f'<span><b>市场环境</b> <span class="badge {g_cls}">{escape(g_label)} {g_score:.1f}</span></span>'
        )
        if g_label == "弱势":
            warnings.append(
                f'<div class="warn-box"><b>市场环境弱势提示（{g_score:.1f}分 · {escape(str(regime_gate.get("model_version") or ""))}）</b>'
                f'{escape(str(regime_gate.get("advice") or "当前市场环境偏弱，建议严控仓位与追高接力。"))}</div>'
            )

    summary_items = [
        f'<span><b>{date_label}</b> {escape(trade_date)}</span>',
        f'<span><b>PIT口径</b> {escape(pit_status)}</span>',
        f'<span><b>模型</b> {escape(str(models.get("concept_model", "—")))} / {escape(str(models.get("industry_model", "—")))}</span>',
        f'<span><b>去重概念簇</b> {summary.get("dedup_cluster_count", 0)}</span>',
        f'<span><b>行业Top30%</b> {summary.get("industry_leader_count", 0)}</span>',
        f'<span><b>双板块共振股</b> {q_counts.get("dual_resonance", 0)}</span>',
        f'<span><b>共振观察池</b> {len(candidates)}</span>',
        f'<span><b>独立强势观察池</b> {len(independent_candidates)}</span>',
        f'<span>{escape(str(selection.get("research_status", "研究观察")))}</span>',
    ]
    if regime_summary_span:
        summary_items.insert(1, regime_summary_span)
    if validation_summary_span:
        summary_items.append(validation_summary_span)

    top_concepts_text = (
        "；".join(
            f"{escape(str(cl['representative_name']))}"
            f"{'[新]' if cl.get('vs_close_new') else ''}"
            f"({cl.get('member_concept_count', 1)}概念/{escape(str(cl.get('confirmed_stage', '未知')))})"
            for cl in clusters[:5]
        )
        if clusters
        else (
            "；".join(
                f"{escape(str(sc['sector_name']))}({sc['total_score']:.1f})"
                for sc in concept_leaders[:5]
                if sc.get("total_score") is not None
            )
            if concept_leaders
            else "无"
        )
    )
    top_industries_text = (
        "；".join(
            f"{escape(str(ind['sector_name']))}({ind['total_score']:.1f})"
            for ind in industry_leaders[:5]
            if ind.get("total_score") is not None
        )
        if industry_leaders
        else "无"
    )

    pat_uptrend = sum(1 for row in candidates if row.get("pattern_type") == "uptrend")
    pat_pullback = sum(1 for row in candidates if row.get("pattern_type") == "surge_pullback")
    pat_both = sum(1 for row in candidates if row.get("pattern_type") == "uptrend_pullback")
    detail_lines = [
        f'<li><b>四象限分布：</b>双板块共振 {q_counts.get("dual_resonance", 0)} · '
        f'纯题材驱动 {q_counts.get("concept_only", 0)} · '
        f'行业独立走强 {q_counts.get("industry_only", 0)} · '
        f'双弱无主线 {q_counts.get("both_weak", 0)}。</li>',
        f'<li><b>观察池形态分布：</b>趋势+回踩 {pat_both} · 延续上涨 {pat_uptrend} · 缩量回踩 {pat_pullback}。</li>',
        f'<li><b>权重失真剔除：</b>共 {len(distorted)} 个板块'
        + (
            "（" + "；".join(
                f"{escape(str(d['sector_name']))}:{'、'.join(d.get('distortion_reasons') or [])}"
                for d in distorted[:6]
            ) + "）"
            if distorted
            else "（无）"
        )
        + "。</li>",
        f"<li><b>概念领先 Top5：</b>{top_concepts_text}。</li>",
        f"<li><b>行业强度 Top5：</b>{top_industries_text}。</li>",
        f'<li><b>研究声明：</b>{escape(str(selection.get("research_note") or "研究观察，不构成投资建议。"))}</li>',
    ]
    if resonance_empty_reason:
        detail_lines.insert(1, f'<li><b>共振为空原因：</b>{escape(resonance_empty_reason)}</li>')
    if validation_detail_li:
        detail_lines.append(validation_detail_li)

    if not candidates:
        empty_text = resonance_empty_reason or "当前无同时满足双板块共振、非规避阶段与个股量价强度的候选股。"
        body_html = f'<tr><td colspan="8" class="empty-note">{escape(empty_text)}</td></tr>'
    else:
        rows_html = []
        for idx, row in enumerate(candidates, 1):
            linked = row.get("linked_concept_names") or []
            linked_txt = f"关联：{'、'.join(linked[:3])}" if linked else "独立热点簇"
            c_stage = str(row.get("concept_stage", "未知"))
            i_stage = str(row.get("industry_stage", "未知"))
            win_label = str(row.get("lifecycle_window_label", "—"))
            ratio = row.get("up_down_amount_ratio")
            ratio_txt = f"涨跌额比 {ratio:.2f}x" if ratio is not None else "纯上涨放量"
            pattern_type = str(row.get("pattern_type") or "")
            pattern_label = str(row.get("pattern_label") or "")
            pattern_badge = ""
            if pattern_label and pattern_type != "none":
                pat_cls = (
                    "role-cand"
                    if pattern_type == "uptrend_pullback"
                    else "role-launch"
                    if pattern_type == "surge_pullback"
                    else "role-basic"
                )
                pattern_badge = f' <span class="role {pat_cls}">{escape(pattern_label)}</span>'
            pb_days = row.get("pullback_days")
            pb_retr = row.get("pullback_retracement")
            pb_vol = row.get("pullback_vol_ratio")
            if pb_days is not None and pb_retr is not None and pb_vol is not None:
                pb_txt = f" · 回踩{int(pb_days)}日 撤{float(pb_retr) * 100:.0f}% 缩{float(pb_vol):.2f}x"
            else:
                pb_txt = ""
            vs_label = row.get("vs_close_label")
            vs_status = row.get("vs_close_status")
            vs_badge = ""
            if vs_label:
                role_cls = "role-cand" if vs_status == "new" else "role-life"
                vs_badge = f' <span class="role {role_cls}">{escape(str(vs_label))}</span>'
            rows_html.append(
                "<tr>"
                f"<td>{idx}</td>"
                f'<td class="left"><b>{escape(str(row.get("stock_name", row["stock_code"])))}</b>{vs_badge}'
                f'<small class="sub">{escape(str(row["stock_code"]))}</small></td>'
                f'<td><div class="cell-stack"><b>{_fmt_num(row.get("composite_score"), 1)}</b>'
                f'<small class="sub">概{_fmt_num(row.get("concept_score"), 1)} / 行{_fmt_num(row.get("industry_score"), 1)}</small></div></td>'
                f'<td class="left"><div class="cell-stack"><b>{escape(str(row.get("cluster_name") or "—"))}</b>'
                f'<small class="sub">{escape(linked_txt)}</small></div></td>'
                f'<td><div class="cell-stack"><span>{escape(str(row.get("industry_name") or "—"))}</span>'
                f'<small class="sub">行业#{row.get("industry_rank") or "—"}</small></div></td>'
                f'<td><div class="cell-stack"><span class="badge {_stage_badge_class(c_stage)}">{escape(win_label)}</span>'
                f'<small class="sub">概:{escape(c_stage)} · 行:{escape(i_stage)}</small></div></td>'
                f'<td><div class="cell-stack"><b>RS {_fmt_num(row.get("stock_rs"), 1)}</b>'
                f'<small class="sub">{_fmt_pct_span(row.get("r5"))} / {_fmt_pct_span(row.get("r10"))}</small></div></td>'
                f'<td><div class="cell-stack"><span>{_fmt_pct_span(row.get("pct_change"))}{pattern_badge}</span>'
                f'<small class="sub">{escape(ratio_txt + pb_txt)}</small></div></td>'
                "</tr>"
            )
        body_html = "".join(rows_html)

    if independent_candidates:
        independent_rows = []
        for idx, row in enumerate(independent_candidates, 1):
            pattern_label = str(row.get("pattern_label") or "—")
            independent_rows.append(
                "<tr>"
                f"<td>{idx}</td>"
                f'<td class="left"><b>{escape(str(row.get("stock_name", row["stock_code"])))}</b>'
                f'<small class="sub">{escape(str(row["stock_code"]))}</small></td>'
                f'<td><span class="badge st-climax">{escape(str(row.get("quadrant_label") or "非共振"))}</span></td>'
                f'<td class="left"><div class="cell-stack"><b>{escape(str(row.get("cluster_name") or "—"))}</b>'
                f'<small class="sub">{escape(str(row.get("lifecycle_window_label") or "仅观察"))}</small></div></td>'
                f'<td><div class="cell-stack"><span>{escape(str(row.get("industry_name") or "—"))}</span>'
                f'<small class="sub">行业#{row.get("industry_rank") or "—"}</small></div></td>'
                f'<td><div class="cell-stack"><b>RS {_fmt_num(row.get("stock_rs"), 1)}</b>'
                f'<small class="sub">{_fmt_pct_span(row.get("r5"))} / {_fmt_pct_span(row.get("r10"))}</small></div></td>'
                f'<td><div class="cell-stack"><span>{_fmt_pct_span(row.get("pct_change"))}</span>'
                f'<small class="sub">{escape(pattern_label)}</small></div></td>'
                "</tr>"
            )
        independent_body = "".join(independent_rows)
    else:
        independent_body = (
            '<tr><td colspan="7" class="empty-note">当前没有通过个股量价强度筛选的非共振股票。</td></tr>'
        )

    independent_html = (
        f'<details class="hs-details"><summary>独立强势股观察池（非双板块共振，共 {len(independent_candidates)} 只）</summary>'
        '<div class="notice">本池仅展示通过个股量价强度筛选、但未形成双板块共振的股票。'
        '按个股 RS、5 日收益依次排序，并受报告候选数量上限约束。</div>'
        '<div class="table-wrap"><table class="hs-table"><thead><tr>'
        '<th>#</th><th>个股</th><th>板块分类</th><th>所属热点簇</th><th>所属行业</th>'
        f'<th>个股RS / 5·10日</th><th>{"盘中" if view_mode == "intraday" else "当日"} / 形态</th>'
        f'</tr></thead><tbody>{independent_body}</tbody></table></div></details>'
    )

    day_header = "盘中 / 形态与量价" if view_mode == "intraday" else "当日 / 形态与量价"
    return (
        f'{"".join(warnings)}'
        f'<div class="hs-summary">{"".join(summary_items)}'
        f'<details class="hs-details"><summary>四象限、权重失真与去重簇明细</summary>'
        f'<ul>{"".join(detail_lines)}</ul></details></div>'
        '<div class="table-wrap"><table class="hs-table"><thead><tr>'
        f"<th>#</th><th>个股</th><th>综合板块分</th><th>所属热点簇 / 关联概念</th>"
        f"<th>共振行业</th><th>共振窗口与阶段</th><th>个股RS / 5·10日</th><th>{day_header}</th>"
        f"</tr></thead><tbody>{body_html}</tbody></table></div>"
        f"{independent_html}"
    )


def _fmt_review_pct(value: Any, digits: int = 2) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value):+.{digits}f}%"
    except (TypeError, ValueError):
        return "—"


def _render_selection_review(selection: Mapping[str, Any]) -> str:
    tracking = selection.get("selection_tracking")
    review = selection.get("selection_review")
    status_html = ""
    if isinstance(tracking, Mapping):
        status = str(tracking.get("status") or "unknown")
        labels = {
            "staged": "本次完整候选快照已登记",
            "published": "本次完整候选快照已发布",
            "skipped": "本次完整候选快照未登记",
            "error": "本次完整候选快照登记失败",
            "read_only": "本页仅读取既有验证结果",
        }
        label = labels.get(status, "候选快照状态未知")
        row_count = tracking.get("row_count")
        run_id = str(tracking.get("run_id") or "")
        details = []
        if row_count is not None:
            details.append(f"{int(row_count)} 只")
        if run_id:
            details.append(f"批次 {run_id[:12]}")
        if tracking.get("reason"):
            details.append(str(tracking["reason"]))
        css = "notice" if status in ("staged", "published", "read_only") else "warn-box"
        suffix = f" · {' · '.join(details)}" if details else ""
        status_html = (
            f'<div class="{css}"><b>M3-A 每日候选快照</b>'
            f"{escape(label + suffix)}</div>"
        )

    if not isinstance(review, Mapping):
        return status_html

    review_status = str(review.get("status") or "unavailable")
    horizons = list(review.get("horizons") or [])
    if not horizons:
        reason = str(review.get("reason") or "尚无成熟的未来收益样本")
        return status_html + (
            '<section class="selection-review" id="selection-effectiveness">'
            '<div class="hs-head"><h2>选股有效性回顾（M3-A）</h2></div>'
            f'<div class="notice"><b>数据积累中</b>{escape(reason)}。'
            "待 T+1、T+3、T+5、T+10 样本成熟后自动展示，仅作研究观察。</div>"
            "</section>"
        )

    comparison = []
    for key, metrics in horizons[0].get("groups", {}).items():
        cells = []
        for item in horizons:
            group = item["groups"][key]
            missing = group["expected_count"] - group["valid_count"] - group["suspended_count"] - group["delisted_count"]
            cells.append(
                f"<td>{_fmt_review_pct(group['mean_return_pct'])}"
                f"<small class='sub'>有效 {group['valid_count']} · 待到期 {group['pending_count']}"
                f" · 停牌 {group['suspended_count']} · 退市 {group['delisted_count']} · 缺失 {missing}</small></td>"
            )
        comparison.append(f"<tr><td>{escape(metrics['label'])}</td>{''.join(cells)}</tr>")
    headers = "".join(f"<th>T+{int(item['horizon'])}</th>" for item in horizons)
    benchmark = "".join(f"<td>{_fmt_review_pct(item.get('benchmark_mean_pct'))}</td>" for item in horizons)
    rows_html = []
    for item in horizons:
        horizon = int(item.get("horizon") or 0)
        groups = item.get("groups") or {}
        dual = groups.get("dual_resonance") or {}
        top10 = groups.get("top10") or {}
        paired = item.get("paired_effect") or {}
        ranking = item.get("ranking_effect") or {}
        concentration = item.get("concentration") or {}
        expected = int(dual.get("expected_count") or 0)
        valid = int(dual.get("valid_count") or 0)
        coverage = dual.get("coverage")
        coverage_text = f"{float(coverage) * 100:.1f}%" if coverage is not None else "—"
        win_rate = dual.get("benchmark_win_rate")
        win_text = f"{float(win_rate) * 100:.1f}%" if win_rate is not None else "—"
        cluster_share = concentration.get("mean_max_cluster_share")
        cluster_text = f"{float(cluster_share) * 100:.1f}%" if cluster_share is not None else "—"
        rows_html.append(
            "<tr>"
            f"<td><b>T+{horizon}</b></td>"
            f"<td>{valid}/{expected}<small class=\"sub\">覆盖 {coverage_text} · 空池 {int(dual.get('empty_pool_days') or 0)}日</small></td>"
            f"<td>{_fmt_review_pct(dual.get('mean_return_pct'))}"
            f"<small class=\"sub\">中位 {_fmt_review_pct(dual.get('median_return_pct'))}</small></td>"
            f"<td>{_fmt_review_pct(dual.get('mean_excess_pct'))}"
            f"<small class=\"sub\">跑赢 {win_text}</small></td>"
            f"<td>{_fmt_review_pct(dual.get('mean_mfe_pct'))} / {_fmt_review_pct(dual.get('mean_mae_pct'))}</td>"
            f"<td>{_fmt_review_pct(paired.get('mean_difference_pct'))}"
            f"<small class=\"sub\">{int(paired.get('valid_days') or 0)} 日 · 未配对 {int(paired.get('unpaired_day_patterns') or 0)}</small></td>"
            f"<td>{_fmt_review_pct(top10.get('mean_return_pct'))}"
            f"<small class=\"sub\">首尾10差 {_fmt_review_pct(ranking.get('mean_top_bottom_difference_pct'))} · {int(ranking.get('valid_days') or 0)}日</small></td>"
            f"<td>{cluster_text}</td>"
            "</tr>"
        )

    sample_start = str(review.get("sample_start") or "—")
    sample_end = str(review.get("sample_end") or "—")
    run_count = int(review.get("run_count") or 0)
    window_days = int(review.get("window_trading_days") or 60)
    collecting = (
        '<div class="notice"><b>样本仍在积累</b>当前结果只用于流程核对。'
        "重叠收益窗口及同热点股票具有相关性，不能视为独立样本。</div>"
        if review_status == "collecting"
        else ""
    )
    return status_html + (
        '<section class="selection-review" id="selection-effectiveness">'
        '<div class="hs-head"><h2>选股有效性回顾（M3-A）</h2></div>'
        f'<div class="hs-summary"><span><b>样本区间</b> {escape(sample_start)} 至 {escape(sample_end)}</span>'
        f'<span><b>正式收盘批次</b> {run_count}</span>'
        f'<span><b>统计窗口</b> 最近 {window_days} 个有快照交易日</span>'
        '<span><b>主指标</b> 同日同形态双强相对未共振的 5 日收益差</span></div>'
        f"{collecting}"
        '<div class="table-wrap"><table class="hs-table selection-review-table"><thead><tr>'
        "<th>期限</th><th>双强有效/应有</th><th>双强收益</th><th>相对基准</th>"
        "<th>MFE / MAE</th><th>配对主指标</th><th>Top10收益</th><th>最大热点占比</th>"
        f'</tr></thead><tbody>{"".join(rows_html)}</tbody></table></div>'
        '<details><summary>各组平均收益与样本覆盖</summary><div class="table-wrap"><table class="hs-table">'
        f'<thead><tr><th>组别</th>{headers}</tr></thead><tbody><tr><td>宽基基准（日等权）</td>{benchmark}</tr>'
        f'{"".join(comparison)}</tbody></table></div></details>'
        f'<p class="research-note">{escape(str(review.get("research_note") or "研究观察，不构成买卖建议。"))}</p>'
        "</section>"
    )


def _volume_price_pattern_class(pattern_key: Any) -> str:
    """Return the shared badge class for A/B/C and multi-pattern hits."""
    parts = {part.strip() for part in str(pattern_key or "").split("+") if part.strip()}
    if len(parts) > 1:
        return "role-cand"
    if parts == {"A"}:
        return "role-launch"
    if parts == {"C"}:
        return "role-life"
    return "role-basic"


def _volume_price_c_summary(
    payload: Mapping[str, Any],
    items: Sequence[Mapping[str, Any]],
    *,
    enabled_label: str,
) -> str:
    """Render the C status without conflating zero hits, disabled, and legacy data."""
    c_enabled = payload.get("c_enabled")
    if c_enabled is False:
        return '<span><b>C类</b> 未启用</span>'
    if c_enabled is not True:
        return '<span><b>C类</b> 未评估</span>'
    c_count = sum(
        1
        for item in items
        if "C" in {part.strip() for part in str(item.get("pattern_key") or "").split("+")}
    )
    return f'<span><b>{escape(enabled_label)}</b> {c_count}</span>'


def _render_volume_price_watch_section(
    watch: Mapping[str, Any] | None,
    *,
    has_stock_charts: bool = False,
) -> str:
    """Render independent Volume-Price Pattern Watchlist Top 20 section after selection_section and before footer."""
    if not isinstance(watch, Mapping):
        return ""

    status = str(watch.get("status") or "unavailable")
    display_date = str(watch.get("display_date") or watch.get("trade_date") or "—")
    is_intraday_est = bool(watch.get("is_intraday_estimate"))
    summary = watch.get("summary") or {}
    items = list(watch.get("items") or [])
    c_summary_html = _volume_price_c_summary(watch, items, enabled_label="含C展示")
    if watch.get("c_enabled") and "hit_c_count" in summary:
        c_summary_html = f'<span><b>C类命中</b> {int(summary["hit_c_count"])}</span>' + c_summary_html
    min_score = float(watch.get("min_display_score") or 70.0)
    raw_qt = str(watch.get("quote_time") or "")
    qt_short = raw_qt[11:19] if len(raw_qt) >= 19 else raw_qt

    if status == "unavailable":
        status_badge = '<span class="badge st-unknown">暂不可用</span>'
    elif status == "close_fallback_early_intraday":
        status_badge = f'<span class="badge st-climax">昨收榜 · {escape(display_date)}</span>'
    elif is_intraday_est:
        status_badge = f'<span class="badge st-ferment">盘中预估 · {escape(qt_short or "实时")}</span>'
    else:
        status_badge = f'<span class="badge st-launch">盘后确认 · {escape(display_date)}</span>'

    banners: list[str] = []
    if status == "unavailable":
        reason = str(watch.get("unavailable_reason") or "当前缺少有效行情或成交量单位无法核验，量价形态观察榜暂不可用。")
        banners.append(f'<div class="warn-box"><b>量价形态观察榜暂不可用</b>{escape(reason)}</div>')
    elif status == "close_fallback_early_intraday":
        fb_reason = str(
            watch.get("fallback_reason")
            or f"开盘交易不足 30 分钟，仅展示 {display_date} 昨收确认量价形态观察榜。"
        )
        banners.append(f'<div class="notice"><b>开盘初期保护</b>{escape(fb_reason)}</div>')
    elif is_intraday_est:
        elapsed = watch.get("elapsed_minutes")
        factor = watch.get("projection_factor")
        banners.append(
            f'<div class="notice"><b>盘中预估说明</b>'
            f"采集时间 {escape(qt_short or '实时')} · 已交易 {float(elapsed or 0):.0f}/240 分钟"
            f"（累计成交量按 {float(factor or 1):.2f}x 线性估算全天量，仅内存计算不写回日线；"
            f"线性估量受早尾盘成交分布影响，请与盘后确认分开观察）。</div>"
        )

    summary_html = (
        '<div class="hs-summary">'
        f'<span><b>日期</b> {escape(display_date)}</span>'
        f'<span><b>A类命中</b> {int(summary.get("hit_a_count") or 0)}</span>'
        f'<span><b>B类命中</b> {int(summary.get("hit_b_count") or 0)}</span>'
        f'<span><b>A+B命中</b> {int(summary.get("both_hit_count") or 0)}</span>'
        f'{c_summary_html}'
        f'<span><b>去重命中</b> {int(summary.get("dedup_hit_count") or 0)}</span>'
        f'<span><b>过线(≥{min_score:.0f}分)</b> {int(summary.get("passed_threshold_count") or 0)}</span>'
        f'<span><b>实际展示</b> {int(summary.get("displayed_count") or len(items))} / {int(watch.get("top_n") or 20)}</span>'
        '<span><b>候选池</b> '
        f'{int(summary.get("eligible_stocks") or 0)} / {int(summary.get("total_stocks") or 0)}</span>'
        "</div>"
    )

    body_html = ""
    if status == "unavailable":
        body_html = ""
    elif not items:
        shape_scope = (
            "A/B/C 三类形态"
            if watch.get("c_enabled") is True
            else "A/B 两类形态（C类未启用）"
            if watch.get("c_enabled") is False
            else "A/B 两类形态（C类未评估）"
        )
        body_html = (
            '<div class="table-wrap"><p class="empty-note">'
            f"今日暂无达到 {min_score:.0f} 分展示线的量价形态标的（{shape_scope}共享 Top 20，允许空榜，不足不补）。"
            "</p></div>"
        )
    else:
        rows_html: list[str] = []
        for idx, item in enumerate(items, 1):
            rank = int(item.get("rank") or idx)
            code = str(item.get("stock_code") or "")
            name = str(item.get("stock_name") or code)
            pat_key = str(item.get("pattern_key") or "")
            pat_label = str(item.get("pattern_label") or pat_key)
            pat_cls = _volume_price_pattern_class(pat_key)
            score = float(item.get("score") or 0.0)
            pct = item.get("pct_change")
            if pct is not None:
                pct_val = float(pct) * 100.0
                pct_cls = "up-txt" if pct_val > 0 else ("down-txt" if pct_val < 0 else "flat-txt")
                pct_html = f'<span class="{pct_cls}">{pct_val:+.2f}%</span>'
            else:
                pct_html = "—"

            vol_ratio = item.get("vol_ratio")
            vol_ratio_txt = f"{float(vol_ratio):.2f}x" if vol_ratio is not None else "—"
            days_txt = str(item.get("days_label") or "—")
            pb_vr = item.get("pullback_vol_ratio")
            pb_vr_txt = f"{float(pb_vr):.2f}" if pb_vr is not None else "—"
            retr = item.get("retracement")
            retr_txt = f"{float(retr) * 100:.1f}%" if retr is not None else "—"
            industry_txt = str(item.get("industry_name") or "未知")
            reason_txt = str(item.get("reason") or "—")

            if has_stock_charts:
                stock_cell = (
                    f'<button type="button" class="vp-stock-btn" '
                    f'data-stock-code="{escape(code)}" data-stock-name="{escape(name)}" '
                    f'title="点击查看 {escape(name)}({escape(code)}) K线图">'
                    f'<b>{escape(name)}</b><small>{escape(code)}</small></button>'
                )
            else:
                stock_cell = (
                    f'<div class="cell-stack"><b>{escape(name)}</b>'
                    f'<small class="sub">{escape(code)}</small></div>'
                )

            rows_html.append(
                f'<tr class="vp-watch-row" data-rank="{rank}" '
                f'data-stock-code="{escape(code)}" data-stock-name="{escape(name)}" '
                f'data-pattern="{escape(pat_key)}">'
                f"<th>{rank}</th>"
                f'<td class="left">{stock_cell}</td>'
                f'<td>{escape(pat_key) + " " if "C" in pat_key else ""}<span class="role {pat_cls}">{escape(pat_label)}</span></td>'
                f"<td><b>{score:.1f}</b></td>"
                f"<td>{pct_html}</td>"
                f"<td>{escape(vol_ratio_txt)}</td>"
                f"<td>{escape(days_txt)}</td>"
                f"<td>{escape(pb_vr_txt)}</td>"
                f"<td>{escape(retr_txt)}</td>"
                f"<td>{escape(industry_txt)}</td>"
                f'<td class="left">{escape(reason_txt)}</td>'
                "</tr>"
            )

        body_html = (
            '<div class="table-wrap"><table class="hs-table vp-watch-table" id="vp-watch-table">'
            "<thead><tr>"
            "<th>排名</th><th>股票</th><th>形态</th><th>分数</th><th>涨跌幅</th>"
            "<th>放量倍数</th><th>背景/回调天数</th><th>缩量比</th><th>回撤比例</th>"
            "<th>行业</th><th>入选理由</th>"
            f'</tr></thead><tbody>{"".join(rows_html)}</tbody></table></div>'
        )

    exp_details_html = ""
    exp_payload = watch.get("experiment")
    if status != "unavailable" and isinstance(exp_payload, Mapping):
        exp_ver = str(exp_payload.get("version") or "payoff_exp_v1")
        exp_rule = str(exp_payload.get("rule_summary") or "")
        exp_sum = exp_payload.get("summary") or {}
        exp_cnt = int(exp_sum.get("experimental_count") or len(exp_payload.get("items") or []))
        active_ver = str(watch.get("active_version") or "baseline_v1")
        comp_rows = list(exp_payload.get("comparison_rows") or [])
        status_labels = {
            "valid": "正常",
            "broken_resistance": "已破压力位(原序)",
            "invalid_price": "价格异常(原序)",
            "insufficient_window": "窗口不足(原序)",
        }
        exp_trs: list[str] = []
        for crow in comp_rows:
            c_code = str(crow.get("stock_code") or "")
            c_name = str(crow.get("stock_name") or c_code)
            c_pat = str(crow.get("pattern_label") or crow.get("pattern_key") or "—")
            c_score = crow.get("score")
            c_score_txt = f"{float(c_score):.1f}" if c_score is not None else "—"
            o_rank = crow.get("orig_rank")
            e_rank = crow.get("exp_rank")
            o_rank_txt = str(int(o_rank)) if o_rank is not None else "—"
            e_rank_txt = str(int(e_rank)) if e_rank is not None else "剔除"
            ref_c = crow.get("ref_close")
            res_p = crow.get("resistance")
            inv_p = crow.get("invalidation")
            srr = crow.get("space_risk_ratio")
            sr_st = str(crow.get("space_risk_status") or "")
            ref_txt = f"{float(ref_c):.2f}" if ref_c is not None else "—"
            res_txt = f"{float(res_p):.2f}" if res_p is not None else "—"
            inv_txt = f"{float(inv_p):.2f}" if inv_p is not None else "—"
            srr_txt = f"{float(srr):.2f}x" if srr is not None else "—"
            st_txt = status_labels.get(sr_st, sr_st or "—")
            exp_trs.append(
                f'<tr class="vp-exp-row" data-stock-code="{escape(c_code)}" '
                f'data-orig-rank="{escape("" if o_rank is None else str(int(o_rank)))}" '
                f'data-exp-rank="{escape("" if e_rank is None else str(int(e_rank)))}">'
                f'<td class="left"><b>{escape(c_name)}</b> <small class="sub">{escape(c_code)}</small></td>'
                f"<td>{escape(c_pat)}</td>"
                f"<td>{escape(c_score_txt)}</td>"
                f"<td>{escape(o_rank_txt)}</td>"
                f"<td><b>{escape(e_rank_txt)}</b></td>"
                f"<td>{escape(ref_txt)}</td>"
                f"<td>{escape(res_txt)}</td>"
                f"<td>{escape(inv_txt)}</td>"
                f"<td><b>{escape(srr_txt)}</b></td>"
                f"<td>{escape(st_txt)}</td>"
                "</tr>"
            )
        exp_table = (
            '<div class="table-wrap"><table class="hs-table vp-exp-table" id="vp-exp-table">'
            "<thead><tr>"
            "<th>股票</th><th>形态</th><th>原分</th><th>原排名</th><th>实验排名</th>"
            "<th>参考价(T收)</th><th>压力位</th><th>失效位</th><th>空间风险比</th><th>状态</th>"
            f'</tr></thead><tbody>{"".join(exp_trs)}</tbody></table></div>'
            if exp_trs
            else '<p class="empty-note">当前无原榜或实验榜对照标的。</p>'
        )
        active_note = (
            "当前主表默认展示原榜（baseline_v1）"
            if active_ver == "baseline_v1"
            else f"当前主表已切换为 {active_ver}（可随时通过配置回退 baseline_v1）"
        )
        exp_details_html = (
            f'<details class="hs-details vp-exp-details" id="vp-exp-details">'
            f'<summary>盈亏比改进实验对照（{escape(exp_ver)} · {escape(exp_rule)} · 实验入榜 {exp_cnt} 只 · {escape(active_note)}）</summary>'
            '<p class="research-note">'
            "口径区分：下表“空间风险比”=(压力位−T收盘)/max(T收盘−失效位, 0.5×ATR14)，属仅用 T 日及以前数据的单笔几何空间指标，"
            "与回放评估中的“历史统计盈亏比”（历史正收益均值/负收益均值绝对值）严格区分。"
            "</p>"
            f"{exp_table}"
            "</details>"
        )

    note_txt = str(watch.get("note") or "以下参数为首轮回放假设，优先分仅用于排序，未经收益验证。")
    return (
        '<section class="hotspots-block" id="volume-price-watch">'
        '<div class="hs-head"><h2>量价形态观察榜 Top 20（研究观察）</h2>'
        f"{status_badge}</div>"
        f'{"".join(banners)}'
        f"{summary_html}"
        f"{body_html}"
        f"{exp_details_html}"
        f'<p class="research-note">{escape(note_txt)}'
        + (" · 点击表格中任意股票可展开日K线与均线图。" if has_stock_charts and items else "")
        + "</p></section>"
    )


def _fmt_res_pct(value: Any, *, signed: bool = True, digits: int = 2) -> str:
    if value is None:
        return "—"
    try:
        v = float(value) * 100.0
    except (TypeError, ValueError):
        return "—"
    fmt = f"{v:+.{digits}f}%" if signed else f"{v:.{digits}f}%"
    return fmt


def _fmt_res_ratio(value: Any) -> str:
    if value is None:
        return "不可估"
    try:
        return f"{float(value):.2f}"
    except (TypeError, ValueError):
        return "不可估"


def _fmt_res_ci(ci: Any, *, as_pct: bool = False, digits: int = 2) -> str:
    if not isinstance(ci, (list, tuple)) or len(ci) < 2 or ci[0] is None or ci[1] is None:
        return "不可估"
    try:
        lo = float(ci[0])
        hi = float(ci[1])
    except (TypeError, ValueError):
        return "不可估"
    if as_pct:
        return f"[{lo * 100:+.{digits}f}%, {hi * 100:+.{digits}f}%]"
    return f"[{lo:+.{digits}f}, {hi:+.{digits}f}]"


def _fmt_res_ts(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return "—"
    if len(raw) >= 19 and "T" in raw:
        return raw[:19].replace("T", " ")
    return raw


_STOCK_CAPITAL_STATUS_META = {
    "positive": ("三重共振", "role-launch"),
    "negative": ("资金背离", "role-basic"),
    "flat": ("资金持平", "role-life"),
    "unknown": ("无法判定", "role-cand"),
}

_STOCK_CAPITAL_REASON_LABELS = {
    "frozen_observation_unavailable": "首次发布时未保存可核验的个股资金",
    "missing_batch": "缺少个股资金批次",
    "unverified_batch": "个股资金批次尚未核验",
    "batch_mismatch": "个股资金与行业资金批次不一致",
    "missing_quote": "缺少个股行情",
    "duplicate_conflict": "个股行情存在重复冲突",
    "invalid_quote": "个股行情无效",
    "market_mismatch": "证券市场标识不一致",
    "date_mismatch": "行情交易日不一致",
    "invalid_close_time": "行情时间不是有效收盘时点",
    "suspended": "股票停牌或当日无有效成交",
    "bse_unsupported": "北交所个股资金暂不支持",
    "missing_field": "个股资金字段缺失",
}


def _stock_capital_reason_text(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    return _STOCK_CAPITAL_REASON_LABELS.get(raw, raw)


def _fmt_stock_ratio_pct(value: Any) -> str:
    try:
        ratio = float(value)
    except (TypeError, ValueError):
        return "—"
    return f"{ratio:+.2f}%" if math.isfinite(ratio) else "—"


def _stock_capital_view(item: Mapping[str, Any]) -> tuple[str, str, str, str, str]:
    capital = item.get("stock_capital")
    if not isinstance(capital, Mapping):
        return "—", "—", "unknown", "无法判定", "未提供个股资金快照"

    status = str(capital.get("status") or "unknown")
    if status not in _STOCK_CAPITAL_STATUS_META:
        status = "unknown"
    label, _ = _STOCK_CAPITAL_STATUS_META[status]
    reason = _stock_capital_reason_text(capital.get("reason"))

    amount_html = "—"
    try:
        amount_yuan = float(capital.get("main_net_amount_yuan"))
        if math.isfinite(amount_yuan):
            amount_wan = amount_yuan / 10_000.0
            css = "up-txt" if amount_wan > 0 else "down-txt" if amount_wan < 0 else "flat-txt"
            if 0 < abs(amount_wan) < 0.01:
                amount_txt = "+<0.01" if amount_wan > 0 else "-<0.01"
            else:
                amount_txt = f"{amount_wan:+,.2f}"
            amount_html = f'<span class="{css}">{escape(amount_txt)}</span>'
    except (TypeError, ValueError):
        pass

    ratio_txt = "—"
    try:
        ratio_pct = capital.get("ratio_pct")
        ratio_txt = _fmt_stock_ratio_pct(ratio_pct)
    except (TypeError, ValueError):
        pass
    return amount_html, ratio_txt, status, label, reason


def _render_stock_flow_stats(stats: Mapping[str, Any] | None) -> str:
    if not isinstance(stats, Mapping):
        return ""

    as_of = str(stats.get("as_of") or "—")
    if stats.get("status") == "unavailable":
        reason = str(stats.get("reason") or "统计暂不可用")
        return f'<p class="notice">个股资金前向对照 · {escape(reason)}</p>'
    sample_start = str(stats.get("sample_start") or "—")
    sample_end = str(stats.get("sample_end") or "—")
    horizons = stats.get("horizons") or {}
    primary_horizon = str(stats.get("primary_horizon") or "T+5")
    primary_data = horizons.get(primary_horizon) or {}
    complete_days = int(
        primary_data.get("complete_observation_days") or 0
    )
    excluded_days = int(
        primary_data.get("excluded_incomplete_observation_days") or 0
    )
    gates = stats.get("gates") or {}
    verdict_label = str(gates.get("verdict_label") or "样本积累中（继续观察）")
    sample_checks = gates.get("sample_checks") or {}
    rows: list[str] = []
    sensitivity_lines: list[str] = []
    observation_lines: list[str] = []

    for horizon_key, horizon_label in (("T+5", "T+5（主）"), ("T+3", "T+3（辅）")):
        horizon = horizons.get(horizon_key)
        if not isinstance(horizon, Mapping):
            continue
        analysis = horizon.get("complete_days_analysis") or {}
        cost = analysis.get("20bps") or {}
        groups = cost.get("groups") or {}
        equal_budget = cost.get("equal_budget_mean_return") or {}
        delta = cost.get("B_minus_A") or {}
        for group_key, group_label in (("A", "A 全部双重共振"), ("B", "B 个股资金正流入"), ("C", "C 个股资金负流入")):
            group = groups.get(group_key)
            if not isinstance(group, Mapping):
                continue
            metrics = group.get("metrics") or {}
            sample_count = metrics.get("sample_count")
            rows.append(
                "<tr>"
                f"<td><b>{escape(horizon_label)}</b></td><td>{escape(group_label)}</td>"
                f'<td>{int(group.get("traded_signal_days") or 0)}</td>'
                f'<td>{int(sample_count) if sample_count is not None else 0}</td>'
                f'<td>{escape(_fmt_res_pct(group.get("retention_rate"), signed=False, digits=1))}</td>'
                f'<td>{escape(_fmt_res_pct(metrics.get("win_rate"), signed=False, digits=1))}</td>'
                f'<td>{escape(_fmt_res_ratio(metrics.get("payoff_ratio")))}</td>'
                f'<td>{escape(_fmt_res_pct(metrics.get("net_expectancy")))}</td>'
                f'<td>{escape(_fmt_res_pct(metrics.get("worst_5pct_mean")))}</td>'
                f'<td>{escape(_fmt_res_pct(equal_budget.get(group_key)))}</td>'
                "</tr>"
            )
        if isinstance(delta, Mapping) and delta:
            rows.append(
                '<tr class="vp-stock-flow-delta">'
                f"<td><b>{escape(horizon_label)}</b></td><td><b>B−A</b></td>"
                '<td>—</td><td>—</td><td>—</td>'
                '<td>—</td>'
                f'<td>{escape(_fmt_res_ratio(delta.get("delta_payoff_ratio")))}'
                f'<br><small class="sub">95%区间 {escape(_fmt_res_ci(delta.get("delta_payoff_ratio_ci95")))}</small></td>'
                '<td>—</td><td>—</td>'
                f'<td>{escape(_fmt_res_pct(delta.get("delta_equal_budget_return")))}'
                f'<br><small class="sub">95%区间 {escape(_fmt_res_ci(delta.get("delta_equal_budget_return_ci95"), as_pct=True))}</small></td>'
                "</tr>"
            )

        sensitivity_parts: list[str] = []
        for cost_key in ("0bps", "20bps", "40bps"):
            cost_data = analysis.get(cost_key) or {}
            b_group = ((cost_data.get("groups") or {}).get("B") or {})
            b_metrics = b_group.get("metrics") or {}
            budget = (cost_data.get("equal_budget_mean_return") or {}).get("B")
            sensitivity_parts.append(
                f"{cost_key}: B净盈亏比 {_fmt_res_ratio(b_metrics.get('payoff_ratio'))} / "
                f"每笔期望 {_fmt_res_pct(b_metrics.get('net_expectancy'))} / 同预算 {_fmt_res_pct(budget)}"
            )
        sensitivity_lines.append(
            f"<li><b>{escape(horizon_label)} 成本敏感性</b> {escape('；'.join(sensitivity_parts))}</li>"
        )

        all_days = horizon.get("all_days_unknown_as_cash") or {}
        all_primary = all_days.get("20bps") or {}
        all_b = ((all_primary.get("groups") or {}).get("B") or {})
        all_b_metrics = all_b.get("metrics") or {}
        all_budget = all_primary.get("equal_budget_mean_return") or {}
        all_budget_b = all_budget.get("B")
        all_delta = (all_primary.get("B_minus_A") or {}).get("delta_equal_budget_return")
        state_counts = horizon.get("observation_state_counts") or {}
        missing_count = int(horizon.get("missing_observation_count") or 0)
        missing_rate = horizon.get("observation_missing_rate")
        ratio_dist = horizon.get("ratio_pct_distribution") or {}
        observation_lines.append(
            f"<li><b>{escape(horizon_label)} 全成熟日（未知视为现金）</b> "
            f"成熟 {int(horizon.get('mature_signal_days') or 0)} 天 / 完整个股资金 {int(horizon.get('complete_observation_days') or 0)} 天 / "
            f"排除 {int(horizon.get('excluded_incomplete_observation_days') or 0)} 天 / 缺失 {missing_count} 条"
            f"（{escape(_fmt_res_pct(missing_rate, signed=False, digits=1))}）；"
            f"B 成交 {int(all_b_metrics.get('sample_count') or 0)} 笔 / 同预算 A {escape(_fmt_res_pct(all_budget.get('A')))} / "
            f"B {escape(_fmt_res_pct(all_budget_b))} / B−A {escape(_fmt_res_pct(all_delta))}。</li>"
            f"<li><b>{escape(horizon_label)} 个股资金方向分布</b> "
            f"正流入 {int(state_counts.get('positive') or 0)} / 负流入 {int(state_counts.get('negative') or 0)} / "
            f"持平 {int(state_counts.get('flat') or 0)} / 未知 {int(state_counts.get('unknown') or 0)}。</li>"
            f"<li><b>{escape(horizon_label)} 个股净流入占比分布</b> "
            f"有效 {int(ratio_dist.get('count') or 0)} 条，P25 {escape(_fmt_stock_ratio_pct(ratio_dist.get('p25')))} / "
            f"中位数 {escape(_fmt_stock_ratio_pct(ratio_dist.get('median')))} / "
            f"P75 {escape(_fmt_stock_ratio_pct(ratio_dist.get('p75')))}，"
            f"范围 {escape(_fmt_stock_ratio_pct(ratio_dist.get('min')))} ~ {escape(_fmt_stock_ratio_pct(ratio_dist.get('max')))}。</li>"
        )

    table = (
        '<div class="table-wrap"><table class="hs-table vp-stock-flow-table" id="vp-stock-flow-table">'
        '<thead><tr><th>周期</th><th>分组</th><th>成交日</th><th>成交笔数</th><th>保留率</th>'
        '<th>胜率</th><th>净盈亏比</th><th>每笔净期望</th><th>最差5%均值</th><th>同预算日收益</th>'
        f'</tr></thead><tbody>{"".join(rows)}</tbody></table></div>'
        if rows
        else '<p class="empty-note">个股资金前向样本尚未成熟。</p>'
    )
    threshold_parts = []
    for key, label in (
        ("B_traded_signal_days", "成交日"),
        ("B_trade_count", "笔数"),
        ("B_win_count", "盈利"),
        ("B_loss_count", "亏损"),
    ):
        check = sample_checks.get(key) or {}
        threshold_parts.append(f"{label} {int(check.get('actual') or 0)}/{int(check.get('required') or 0)}")
    review_action = "可提交人工复核" if gates.get("ready_for_manual_review") else "继续观察"
    threshold_txt = " · ".join(threshold_parts)
    sensitivity_html = f"<ul>{''.join(sensitivity_lines)}</ul>" if sensitivity_lines else ""
    observation_html = f"<ul>{''.join(observation_lines)}</ul>" if observation_lines else ""
    return (
        '<details class="hs-details vp-stock-flow-details" id="vp-stock-flow-details">'
        f'<summary>个股资金前向对照（截至 {escape(as_of)} · 完整成熟日 {complete_days} · {review_action}，不自动启用硬筛选）</summary>'
        '<div class="hs-summary">'
        f'<span><b>样本区间</b> {escape(sample_start)} ~ {escape(sample_end)}</span>'
        f'<span><b>完整成熟日</b> {complete_days}</span><span><b>排除日</b> {excluded_days}</span>'
        '<span><b>分组</b> A 全部双重共振 / B 正流入 / C 负流入（诊断）</span>'
        f'<span><b>门槛进度</b> {escape(threshold_txt)}</span>'
        f'<span><b>结论</b> {escape(verdict_label)}</span>'
        '</div>'
        f'{table}{observation_html}{sensitivity_html}'
        '<p class="research-note">T+1 开盘入，T+5 收盘为主，T+3 为辅，往返成本 20bp。主分析仅用资金完整日，全成熟日对照中 B 组未知名额留现金。'
        '个股资金净流入当前不是硬性筛选条件，满足门槛后仍需人工复核。</p>'
        '</details>'
    )


def _render_volume_price_resonance_review(
    review: Mapping[str, Any] | None,
    *,
    is_intraday_readonly: bool = False,
) -> str:
    if not isinstance(review, Mapping):
        return (
            '<details class="hs-details vp-res-review-details" id="vp-res-review-details">'
            "<summary>独立前向复盘（暂无已确认收盘样本 · 任何结果均不自动替换原榜）</summary>"
            '<p class="empty-note">当前尚无已确认（published）收盘共振记录，将在盘后确认后按 T+1 开盘入、T+5/T+3 规则独立累积。</p>'
            "</details>"
        )

    as_of = str(review.get("as_of") or "—")
    pub_cnt = int(review.get("published_run_count") or 0)
    sample_start = str(review.get("sample_start") or "—")
    sample_end = str(review.get("sample_end") or "—")
    gates = review.get("gates") or {}
    verdict_label = str(gates.get("verdict_label") or "样本积累中（继续观察）")
    exclusions = review.get("exclusion_day_counts") or {}
    horizons = review.get("horizons") or {}

    mode_tag = (
        f"盘中只读 · 截至 {as_of} 最近已确认收盘"
        if is_intraday_readonly
        else f"截至 {as_of}"
    )
    excl_parts = [f"{escape(str(k))}:{int(v)}天" for k, v in exclusions.items() if int(v or 0) > 0]
    excl_txt = "、".join(excl_parts) if excl_parts else "0 天"

    sample_checks = gates.get("sample_checks") or {}
    day_chk = sample_checks.get("resonance_traded_signal_days") or {}
    trd_chk = sample_checks.get("resonance_trade_count") or {}
    win_chk = sample_checks.get("resonance_win_count") or {}
    loss_chk = sample_checks.get("resonance_loss_count") or {}

    meta_bar = (
        '<div class="hs-summary">'
        f'<span><b>回顾口径</b> {escape(mode_tag)}</span>'
        f'<span><b>已确认日数</b> {pub_cnt}（{escape(sample_start)} ~ {escape(sample_end)}）</span>'
        f'<span><b>未计入正式天数</b> {excl_txt}</span>'
        f'<span><b>门槛进度(T+5·20bp)</b> 成交日 {int(day_chk.get("actual") or 0)}/{int(day_chk.get("required") or 60)}'
        f' · 笔数 {int(trd_chk.get("actual") or 0)}/{int(trd_chk.get("required") or 200)}'
        f' · 盈 {int(win_chk.get("actual") or 0)}/{int(win_chk.get("required") or 30)}'
        f' · 亏 {int(loss_chk.get("actual") or 0)}/{int(loss_chk.get("required") or 30)}</span>'
        f'<span><b>结论</b> <strong>{escape(verdict_label)}</strong></span>'
        "</div>"
    )

    trs: list[str] = []
    sens_lines: list[str] = []
    for h_key, h_label in (("T+5", "T+5（主）"), ("T+3", "T+3（辅）")):
        h_data = horizons.get(h_key)
        if not isinstance(h_data, Mapping):
            continue
        by_cost = h_data.get("by_cost") or {}
        c20 = by_cost.get("20bps") or {}
        base_m = c20.get("baseline") or {}
        res_m = c20.get("resonance") or {}
        eb = c20.get("equal_budget") or {}
        boot = c20.get("bootstrap") or {}
        states_res = (h_data.get("outcome_state_counts") or {}).get("resonance") or {}
        states_base = (h_data.get("outcome_state_counts") or {}).get("baseline") or {}
        ret_rate = h_data.get("retention_rate")
        ret_txt = _fmt_res_pct(ret_rate, signed=False, digits=1) if ret_rate is not None else "—"

        trs.append(
            "<tr>"
            f"<td><b>{escape(h_label)}</b></td>"
            f'<td>{int(h_data.get("mature_signal_days") or 0)} / {int(eb.get("resonance_traded_days") or 0)}</td>'
            f'<td>{int(base_m.get("sample_count") or 0)} / {int(res_m.get("sample_count") or 0)} ({escape(ret_txt)})</td>'
            f'<td>{escape(_fmt_res_pct(base_m.get("win_rate"), signed=False, digits=1))} / {escape(_fmt_res_pct(res_m.get("win_rate"), signed=False, digits=1))}</td>'
            f'<td>{escape(_fmt_res_ratio(base_m.get("payoff_ratio")))} / <b>{escape(_fmt_res_ratio(res_m.get("payoff_ratio")))}</b></td>'
            f'<td>{escape(_fmt_res_pct(base_m.get("net_expectancy")))} / <b>{escape(_fmt_res_pct(res_m.get("net_expectancy")))}</b></td>'
            f'<td>{escape(_fmt_res_pct(base_m.get("worst_5pct_mean")))} / {escape(_fmt_res_pct(res_m.get("worst_5pct_mean")))}</td>'
            f'<td>{escape(_fmt_res_pct(eb.get("baseline_mean_daily_return")))} / {escape(_fmt_res_pct(eb.get("resonance_mean_daily_return")))} ({escape(_fmt_res_pct(eb.get("mean_daily_diff")))})</td>'
            f'<td>Δ盈亏比 {escape(_fmt_res_ci(boot.get("delta_payoff_ratio_ci95"), as_pct=False))}<br>'
            f'<small class="sub">Δ组合 {escape(_fmt_res_ci(boot.get("delta_equal_budget_return_ci95"), as_pct=True))}</small></td>'
            f'<td class="left"><small class="sub">'
            f'未到期 {int(states_base.get("immature") or 0)}({int(states_res.get("immature") or 0)}) · '
            f'无法入场 {int(states_base.get("unenterable") or 0)}({int(states_res.get("unenterable") or 0)}) · '
            f'延期未平 {int(states_base.get("delayed_open") or 0)}({int(states_res.get("delayed_open") or 0)}) · '
            f'异常 {int(states_base.get("data_anomaly") or 0)}({int(states_res.get("data_anomaly") or 0)})'
            "</small></td>"
            "</tr>"
        )

        # Cost sensitivity summary (0/20/40bp)
        parts = []
        for ck in ("0bps", "20bps", "40bps"):
            cd = by_cost.get(ck) or {}
            rm = cd.get("resonance") or {}
            ce = cd.get("equal_budget") or {}
            parts.append(
                f"{ck}: 净盈亏比 {_fmt_res_ratio(rm.get('payoff_ratio'))} / "
                f"每笔期望 {_fmt_res_pct(rm.get('net_expectancy'))} / "
                f"Δ同预算日收益 {_fmt_res_pct(ce.get('mean_daily_diff'))}"
            )
        sens_lines.append(f"<li><b>{escape(h_label)} 成本敏感性</b>：{' ； '.join(escape(p) for p in parts)}</li>")

    table_html = (
        '<div class="table-wrap"><table class="hs-table vp-res-review-table" id="vp-res-review-table">'
        "<thead><tr>"
        "<th>周期</th><th>成熟日/共振成交日</th><th>原榜/共振笔数(保留率)</th>"
        "<th>胜率(原/共)</th><th>净盈亏比(原/共)</th><th>每笔净期望(原/共)</th>"
        "<th>最差5%均值(原/共)</th><th>同预算日收益(原/共/差)</th>"
        "<th>配对分块95%区间</th><th>未结算与异常(原/共)</th>"
        f'</tr></thead><tbody>{"".join(trs)}</tbody></table></div>'
        if trs
        else '<p class="empty-note">当前尚无成熟对照周期数据。</p>'
    )
    sens_html = f"<ul>{''.join(sens_lines)}</ul>" if sens_lines else ""
    note = str(
        review.get("research_note")
        or "独立前向复盘仅统计已确认（published）收盘记录，任何结果均不自动替换原榜。"
    )

    return (
        '<details class="hs-details vp-res-review-details" id="vp-res-review-details">'
        f"<summary>独立前向复盘（{escape(mode_tag)} · 已确认 {pub_cnt} 天 · {escape(verdict_label)} · 不自动替换原榜）</summary>"
        f"{meta_bar}"
        f"{table_html}"
        f"{sens_html}"
        f'<p class="research-note">{escape(note)}</p>'
        "</details>"
    )


def _render_volume_price_resonance_section(
    resonance: Mapping[str, Any] | None,
    *,
    has_stock_charts: bool = False,
) -> str:
    """Render independent Volume-Price x Sector-Capital Resonance section right after watchlist."""
    if not isinstance(resonance, Mapping):
        return ""

    status = str(resonance.get("status") or "insufficient_data")
    trade_date = str(resonance.get("trade_date") or "—")
    status_reason = str(resonance.get("status_reason") or "")
    formal_eligible = bool(resonance.get("formal_eligible"))
    counts = resonance.get("counts") or {}
    batch = resonance.get("batch") or {}
    selected_items = list(resonance.get("selected_items") or [])
    all_items = list(resonance.get("items") or [])
    stock_capital_summary = resonance.get("stock_capital_summary") or {}
    confirmed_stock_capital = resonance.get("confirmed_stock_capital")
    confirmed_stock_date = ""
    c_state_payload: Mapping[str, Any] = resonance
    if status == "waiting_close" and isinstance(confirmed_stock_capital, Mapping):
        selected_items = list(confirmed_stock_capital.get("selected_items") or [])
        stock_capital_summary = confirmed_stock_capital.get("stock_capital_summary") or {}
        confirmed_stock_date = str(confirmed_stock_capital.get("trade_date") or "")
        counts = confirmed_stock_capital.get("counts") or counts
        batch = confirmed_stock_capital.get("batch") or batch
        if "c_enabled" in confirmed_stock_capital:
            c_state_payload = confirmed_stock_capital
    if not stock_capital_summary and selected_items:
        derived_counts = {"positive": 0, "negative": 0, "flat": 0, "unknown": 0}
        for item in selected_items:
            if isinstance(item, Mapping):
                derived_counts[_stock_capital_view(item)[2]] += 1
        derived_total = len(selected_items)
        stock_capital_summary = {
            **derived_counts,
            "total": derived_total,
            "triple_rate_pct": (derived_counts["positive"] / derived_total * 100.0) if derived_total else None,
        }
    min_cov_pct = float(resonance.get("min_capital_coverage") or 0.80) * 100.0

    badge_map = {
        "ready": ("st-launch", f"盘后确认 · {trade_date}"),
        "no_hit": ("st-normal", f"今日无命中 · {trade_date}"),
        "empty_baseline": ("st-normal", f"原榜为空 · {trade_date}"),
        "preview_warn": ("st-climax", f"告警预览 · 不计正式 · {trade_date}"),
        "preview_only": ("st-climax", f"仅预览 · 不计正式 · {trade_date}"),
        "insufficient_data": ("st-unknown", f"数据不足 · {trade_date}"),
        "waiting_close": ("st-diverge", f"盘中等待收盘确认 · {trade_date}"),
    }
    badge_cls, badge_txt = badge_map.get(status, ("st-unknown", f"{status} · {trade_date}"))
    status_badge = f'<span class="badge {badge_cls}" data-vp-res-status="{escape(status)}">{escape(badge_txt)}</span>'

    banners: list[str] = []
    if status == "waiting_close":
        banners.append(
            f'<div class="notice"><b>盘中保护（不对盘中估算生效）</b>'
            f'{escape(status_reason or "盘中仅保留原榜观察，共振榜等待当日收盘确认；下方仅展示最近已确认收盘回顾。")}</div>'
        )
        if confirmed_stock_date:
            banners.append(
                '<div class="notice"><b>最近确认个股资金</b>'
                f'以下个股资金与三重共振标记来自 {escape(confirmed_stock_date)} 已确认收盘快照，仅作盘中只读回显。</div>'
            )
    elif status in ("preview_warn", "preview_only"):
        banners.append(
            f'<div class="notice"><b>仅预览（不计入正式前向对照）</b>{escape(status_reason)}</div>'
        )
    elif status == "insufficient_data":
        banners.append(
            f'<div class="warn-box"><b>共振榜数据不足</b>{escape(status_reason or "缺少当日同批 pit_exact 行业映射或行业资金数据。")}</div>'
        )
    elif status in ("no_hit", "empty_baseline"):
        banners.append(
            f'<div class="notice"><b>空榜说明</b>{escape(status_reason)}</div>'
        )

    if resonance.get("stock_capital_digest_changed"):
        banners.append('<div class="notice">本次个股资金与首次发布不同或缺失，已回显首次发布快照。</div>')

    if str(batch.get("role_batch_status") or "") == "cross_batch_mismatch":
        banners.append(
            '<div class="warn-box"><b>角色串批拦截</b>'
            "检测到行业资金已重算而角色未同批重算，已禁止拼接旧角色（角色显示未知）并降级为仅预览。</div>"
        )

    orig_cnt = int(counts.get("orig_count") or 0)
    sel_cnt = int(counts.get("selected_count") or len(selected_items))
    pos_before = int(counts.get("positive_before_coverage_count") or 0)
    pos_cov_flt = int(counts.get("positive_filtered_by_coverage_count") or 0)
    unk_cnt = int(counts.get("unknown_count") or 0)
    ret_rate = counts.get("retention_rate")
    ret_txt = f"{float(ret_rate) * 100:.1f}%" if ret_rate is not None else "—"
    formal_txt = "计入正式对照" if formal_eligible else "不计入正式对照（仅预览/等待）"
    stock_pos = int(stock_capital_summary.get("positive") or 0)
    stock_neg = int(stock_capital_summary.get("negative") or 0)
    stock_flat = int(stock_capital_summary.get("flat") or 0)
    stock_unknown = int(stock_capital_summary.get("unknown", len(selected_items)) or 0)
    stock_total = int(stock_capital_summary.get("total") or len(selected_items))
    triple_rate = stock_capital_summary.get("triple_rate_pct")
    triple_rate_txt = f"{float(triple_rate):.1f}%" if triple_rate is not None else "—"
    triple_count_txt = f"{stock_pos}/{stock_total}" if stock_total else "—"
    c_summary_html = _volume_price_c_summary(
        c_state_payload,
        selected_items,
        enabled_label="C类共振",
    )
    if status == "insufficient_data" and resonance.get("c_enabled"):
        c_summary_html = '<span><b>C类共振</b> 数据不足</span>'
    confirmed_summary_html = (
        f'<span><b>个股资金快照</b> {escape(confirmed_stock_date)} 已确认收盘</span>'
        if confirmed_stock_date
        else ""
    )

    summary_html = (
        '<div class="hs-summary">'
        f'<span><b>日期</b> {escape(trade_date)}</span>'
        f'<span><b>原榜</b> {orig_cnt}</span>'
        f'<span><b>共振命中</b> <strong>{sel_cnt}</strong></span>'
        f'<span><b>保留率</b> {escape(ret_txt)}</span>'
        f'<span><b>仅资金&gt;0</b> {pos_before}</span>'
        f'<span><b>覆盖率&lt;{min_cov_pct:.0f}%过滤</b> {pos_cov_flt}</span>'
        f'<span><b>无法判定</b> {unk_cnt}</span>'
        f'{c_summary_html}'
        f'<span><b>个股资金</b> 三重共振 {stock_pos} / 背离 {stock_neg} / 持平 {stock_flat} / 未知 {stock_unknown}</span>'
        f'<span><b>三重共振率</b> {escape(triple_rate_txt)}（{escape(triple_count_txt)}）</span>'
        f'{confirmed_summary_html}'
        f'<span><b>入库口径</b> {escape(formal_txt)}</span>'
        f'<span><b>单位</b> 行业净流入：万元（原始元/1e4）</span>'
        f'<span><b>数据时点</b> known_at {escape(_fmt_res_ts(batch.get("known_at")))}'
        f' · 成分 {escape(_fmt_res_ts(batch.get("members_available_at")))}'
        f' · 资金 {escape(_fmt_res_ts(batch.get("capital_available_at")))}'
        f' · 角色 {escape(_fmt_res_ts(batch.get("role_available_at")))}</span>'
        "</div>"
    )

    if selected_items:
        rows_html: list[str] = []
        for idx, item in enumerate(selected_items, 1):
            new_rank = int(item.get("new_rank") or idx)
            orig_rank = int(item.get("orig_rank") or idx)
            code = str(item.get("stock_code") or "")
            name = str(item.get("stock_name") or code)
            pat_key = str(item.get("pattern_key") or "")
            pat_label = str(item.get("pattern_label") or pat_key or "—")
            pat_cls = _volume_price_pattern_class(pat_key)
            orig_score = item.get("orig_score")
            score_txt = f"{float(orig_score):.1f}" if orig_score is not None else "—"
            sector_name = str(item.get("sector_name") or "未知")
            sector_id = str(item.get("sector_id") or "")
            sector_cell = (
                f'{escape(sector_name)} <small class="sub">{escape(sector_id)}</small>'
                if sector_id
                else escape(sector_name)
            )
            mna_wan = item.get("main_net_amount_wan")
            if mna_wan is not None:
                v = float(mna_wan)
                cls = "up-txt" if v > 0 else ("down-txt" if v < 0 else "flat-txt")
                mna_html = f'<span class="{cls}">{v:+,.2f}</span>'
            else:
                mna_html = "—"
            cov = item.get("capital_coverage")
            cov_txt = f"{float(cov) * 100:.1f}%" if cov is not None else "—"
            role_label = str(item.get("role_label") or "未知")
            reason_txt = str(item.get("reason") or "—")
            stock_mna_html, stock_ratio_txt, stock_status, stock_status_label, stock_cap_reason = _stock_capital_view(item)
            _, stock_status_cls = _STOCK_CAPITAL_STATUS_META[stock_status]

            if has_stock_charts:
                stock_cell = (
                    f'<button type="button" class="vp-stock-btn" '
                    f'data-stock-code="{escape(code)}" data-stock-name="{escape(name)}" '
                    f'title="点击查看 {escape(name)}({escape(code)}) K线图">'
                    f'<b>{escape(name)}</b><small>{escape(code)}</small></button>'
                )
            else:
                stock_cell = (
                    f'<div class="cell-stack"><b>{escape(name)}</b>'
                    f'<small class="sub">{escape(code)}</small></div>'
                )

            rows_html.append(
                f'<tr class="vp-res-row" data-new-rank="{new_rank}" data-orig-rank="{orig_rank}" '
                f'data-stock-code="{escape(code)}" data-sector-id="{escape(sector_id)}" '
                f'data-pattern="{escape(pat_key)}">'
                f"<th>{new_rank}</th>"
                f"<td>{orig_rank}</td>"
                f'<td class="left">{stock_cell}</td>'
                f'<td>{escape(pat_key) + " " if "C" in pat_key else ""}<span class="role {pat_cls}">{escape(pat_label)}</span></td>'
                f"<td><b>{escape(score_txt)}</b></td>"
                f'<td class="left">{sector_cell}</td>'
                f"<td>{mna_html}</td>"
                f"<td>{escape(cov_txt)}</td>"
                f'<td><span class="role role-life">{escape(role_label)}</span></td>'
                f"<td>{stock_mna_html}</td>"
                f"<td>{escape(stock_ratio_txt)}</td>"
                f'<td><span class="role {stock_status_cls}" title="{escape(stock_cap_reason)}" '
                f'data-stock-capital-status="{escape(stock_status)}">{escape(stock_status_label)}</span></td>'
                f'<td class="left">{escape(reason_txt)}</td>'
                "</tr>"
            )

        table_content = (
            '<div class="table-wrap"><table class="hs-table vp-res-table" id="vp-res-table">'
            "<thead><tr>"
            "<th>新名次</th><th>原名次</th><th>股票</th><th>形态</th><th>原分</th>"
            "<th>行业</th><th>行业净流入(万元)</th><th>覆盖率</th><th>角色</th>"
            "<th>个股主力净流入(万元)</th><th>个股净流入占比</th><th>共振状态</th><th>入选原因</th>"
            f'</tr></thead><tbody>{"".join(rows_html)}</tbody></table></div>'
        )
    else:
        empty_msg = {
            "waiting_close": "盘中不生成共振榜明细，等待当日收盘确认。",
            "empty_baseline": "当日原量价形态观察榜为空，共振榜同步为空。",
            "no_hit": f"原榜 {orig_cnt} 只均无满足「行业主力净流入 > 0 且覆盖率 ≥ {min_cov_pct:.0f}%」的标的（允许空榜，不补位）。",
            "insufficient_data": "当日缺少有效行业映射或同批行业资金数据，无法生成共振榜明细。",
        }.get(status, "当前无入选共振标的（不补位）。")
        table_content = f'<div class="table-wrap"><p class="empty-note">{escape(empty_msg)}</p></div>'

    main_details_html = (
        f'<details class="hs-details vp-res-details" id="vp-res-details" open>'
        f"<summary>{'最近确认共振榜明细' if confirmed_stock_date else '共振榜明细'}（共 {len(selected_items) if confirmed_stock_date else sel_cnt} 只 · 行业主力净流入 &gt; 0 且覆盖率 ≥ {min_cov_pct:.0f}% · 保留原名次顺序、不补位 · 点击可折叠/展开）</summary>"
        f"{table_content}"
        "</details>"
    )

    audit_details_html = ""
    if all_items:
        audit_trs: list[str] = []
        decision_labels = {"selected": "入选", "rejected": "淘汰", "undeterminable": "无法判定"}
        for item in all_items:
            o_rank = int(item.get("orig_rank") or 0)
            n_rank = item.get("new_rank")
            n_txt = str(int(n_rank)) if n_rank is not None else "—"
            code = str(item.get("stock_code") or "")
            name = str(item.get("stock_name") or code)
            sector_name = str(item.get("sector_name") or "未知")
            mna_wan = item.get("main_net_amount_wan")
            mna_txt = f"{float(mna_wan):+,.2f}" if mna_wan is not None else "—"
            cov = item.get("capital_coverage")
            cov_txt = f"{float(cov) * 100:.1f}%" if cov is not None else "—"
            role_label = str(item.get("role_label") or "未知")
            dec = str(item.get("decision") or "undeterminable")
            dec_txt = decision_labels.get(dec, dec)
            reason = str(item.get("reason") or "—")
            stock_mna_html, stock_ratio_txt, stock_status, stock_status_label, stock_cap_reason = _stock_capital_view(item)
            _, stock_status_cls = _STOCK_CAPITAL_STATUS_META[stock_status]
            audit_trs.append(
                f'<tr class="vp-res-audit-row" data-stock-code="{escape(code)}" data-decision="{escape(dec)}">'
                f"<td>{o_rank}</td><td>{escape(n_txt)}</td>"
                f'<td class="left"><b>{escape(name)}</b> <small class="sub">{escape(code)}</small></td>'
                f'<td class="left">{escape(sector_name)}</td>'
                f"<td>{escape(mna_txt)}</td><td>{escape(cov_txt)}</td>"
                f"<td>{escape(role_label)}</td><td><b>{escape(dec_txt)}</b></td>"
                f"<td>{stock_mna_html}</td><td>{escape(stock_ratio_txt)}</td>"
                f'<td><span class="role {stock_status_cls}" title="{escape(stock_cap_reason)}" '
                f'data-stock-capital-status="{escape(stock_status)}">{escape(stock_status_label)}</span></td>'
                f'<td class="left">{escape(reason)}</td>'
                "</tr>"
            )
        audit_details_html = (
            '<details class="hs-details vp-res-audit-details" id="vp-res-audit-details">'
            f"<summary>原榜全量判定明细（原榜 {len(all_items)} 只：入选 {sel_cnt} / 淘汰 {int(counts.get('rejected_count') or 0)} / 无法判定 {unk_cnt}）</summary>"
            '<div class="table-wrap"><table class="hs-table vp-res-audit-table" id="vp-res-audit-table">'
            "<thead><tr>"
            "<th>原名次</th><th>新名次</th><th>股票</th><th>行业</th>"
            "<th>行业净流入(万元)</th><th>覆盖率</th><th>角色</th><th>判定</th>"
            "<th>个股主力净流入(万元)</th><th>个股净流入占比</th><th>共振状态</th><th>原因</th>"
            f'</tr></thead><tbody>{"".join(audit_trs)}</tbody></table></div>'
            "</details>"
        )

    review_html = _render_volume_price_resonance_review(
        resonance.get("review"),
        is_intraday_readonly=(status == "waiting_close"),
    )
    stock_flow_stats_html = _render_stock_flow_stats(resonance.get("stock_flow_stats"))
    research_note = str(
        resonance.get("research_note")
        or "研究观察指标：仅对原榜 baseline_v1 子集过滤，不修改原榜，任何结果均不自动替换原榜。"
    )

    return (
        '<section class="hotspots-block" id="volume-price-resonance">'
        '<div class="hs-head"><h2>量价 × 板块资金共振榜（研究观察）</h2>'
        f"{status_badge}</div>"
        f'{"".join(banners)}'
        f"{summary_html}"
        f"{main_details_html}"
        f"{audit_details_html}"
        f"{review_html}"
        f"{stock_flow_stats_html}"
        f'<p class="research-note">{escape(research_note)}</p>'
        "</section>"
    )


def _render_selection_section(
    selection: Mapping[str, Any],
    *,
    report_status: str,
) -> str:
    """Render dual-sector resonance & strong stock observation pool (with intraday/close pill tabs)."""
    sel_status = str(selection.get("report_status") or "")
    if sel_status not in ("close", "intraday"):
        return (
            '<section class="hotspots-block" id="dual-sector-selection">'
            '<div class="warn-box"><b>选股观察池状态未知</b>仅支持 close 或 intraday 选股结果渲染。</div>'
            "</section>"
        )

    close_baseline = selection.get("close_baseline")
    has_dual_tabs = (
        sel_status == "intraday"
        and isinstance(close_baseline, Mapping)
        and close_baseline.get("report_status") == "close"
    )

    if sel_status == "intraday":
        live_candidates = list(selection.get("candidate_stocks") or [])
        close_candidates = list((close_baseline or {}).get("candidate_stocks") or []) if has_dual_tabs else []
        close_date = str((close_baseline or {}).get("trade_date") or "昨收")
        # Default to live tab when live candidates or live sector scores exist; otherwise default to close tab if live fell back
        live_scored = int((selection.get("summary") or {}).get("concept_scored_count") or 0) > 0
        live_default = live_scored or not has_dual_tabs

        pills_html = ""
        views_html = (
            f'<div class="model-view{" active" if live_default else ""}" data-model-view="sel-intraday">'
            + _render_single_selection_view(
                selection, view_mode="intraday", outer_report_status=report_status
            )
            + "</div>"
        )
        if has_dual_tabs:
            assert isinstance(close_baseline, Mapping)
            pills_html = (
                '<div class="model-switch">'
                f'<button type="button" class="pill{" active" if live_default else ""}" data-model-target="sel-intraday">'
                f"盘中实时 ({len(live_candidates)})</button>"
                f'<button type="button" class="pill{"" if live_default else " active"}" data-model-target="sel-close">'
                f"昨收确认 · {escape(close_date)} ({len(close_candidates)})</button>"
                "</div>"
            )
            views_html += (
                f'<div class="model-view{"" if live_default else " active"}" data-model-view="sel-close">'
                + _render_single_selection_view(
                    close_baseline, view_mode="close", outer_report_status="intraday"
                )
                + "</div>"
            )
        return (
            '<section class="hotspots-block" id="dual-sector-selection">'
            '<div class="hs-head"><h2>双板块共振簇 &amp; 强势候选股观察池（研究观察）</h2>'
            f"{pills_html}</div>"
            f"{views_html}"
            "</section>"
            + _render_selection_review(selection)
        )

    # Pure close payload (post-close report, or legacy close payload passed directly into intraday render_report)
    pane = _render_single_selection_view(
        selection, view_mode="close", outer_report_status=report_status
    )
    return (
        '<section class="hotspots-block" id="dual-sector-selection">'
        '<div class="hs-head"><h2>双板块共振簇 &amp; 强势候选股观察池（研究观察）</h2></div>'
        f"{pane}"
        "</section>"
        + _render_selection_review(selection)
    )


def _regime_pill_class(label: str) -> str:
    if label == "强势":
        return "rg-strong"
    if label == "弱势":
        return "rg-weak"
    return "rg-neutral"


def _render_market_regime_single_view(
    regime: Mapping[str, Any],
    *,
    view_mode: str,
    outer_report_status: str,
) -> str:
    total = float(regime.get("total_score") or 0.0)
    label = str(regime.get("regime_label") or "中性")
    advice = str(regime.get("advice") or "")
    model_ver = str(regime.get("model_version") or "market_regime_light_v1")
    model_tag = "五因子 full_v1" if model_ver == "market_regime_full_v1" else "四因子 light_v1(不含资金)"
    trade_date = str(regime.get("trade_date") or "—")
    scores = regime.get("scores") or {}
    comps = regime.get("components") or {}
    eff_w = regime.get("effective_weights") or {}
    fb = regime.get("zt_feedback") or {}
    prev_delta = regime.get("prev_close_delta")
    intraday_meta = regime.get("intraday_meta") or {}

    banners: list[str] = []
    if view_mode == "intraday":
        raw_qt = str(intraday_meta.get("quote_time") or "")
        qt_short = raw_qt[11:19] if len(raw_qt) >= 19 else (raw_qt or "实时")
        elapsed = intraday_meta.get("elapsed_minutes")
        factor = intraday_meta.get("projection_factor")
        raw_s = intraday_meta.get("raw_intraday_score")
        anc_s = intraday_meta.get("close_anchor_score")
        anc_d = intraday_meta.get("close_anchor_date")
        bw = intraday_meta.get("blend_weight")
        blend_part = (
            f" · 昨收锚({anc_d or 'T-1'}) {float(anc_s):.1f} 与盘中原始 {float(raw_s):.1f} 按权重 {float(bw) * 100:.0f}% 混合"
            if anc_s is not None and raw_s is not None and bw is not None
            else ""
        )
        banners.append(
            f'<div class="notice"><b>盘中市场评分说明（禁外推离散家数）</b>'
            f"快照 {escape(qt_short)} · 已开盘 {float(elapsed or 0):.0f}/240 分钟"
            f"（仅成交额与主力资金按 {float(factor or 1):.2f}x 折算，涨跌家数与涨停家数保持实测值不外推）"
            f"{escape(blend_part)}；盘中评分不落盘。</div>"
        )
        if intraday_meta.get("early_open_warning"):
            banners.append(
                f'<div class="warn-box"><b>开盘前15分钟提示</b>'
                f'{escape(str(intraday_meta.get("early_open_note") or "开盘前15分钟量能与资金折算波动较大，仅供参考。"))}</div>'
            )
    elif outer_report_status == "intraday":
        banners.append(
            f'<div class="notice"><b>盘中隔离提示（昨收确认锚分）</b>'
            f"以下为 {escape(trade_date)} 确认收盘市场环境评分，不受今日盘中波动影响。</div>"
        )

    delta_html = ""
    if view_mode == "close" and isinstance(prev_delta, Mapping) and prev_delta.get("total_delta") is not None:
        dv = float(prev_delta["total_delta"])
        d_cls = "up-txt" if dv > 0 else "down-txt" if dv < 0 else "flat-txt"
        delta_html = (
            f'<span class="rg-delta {d_cls}">较{escape(str(prev_delta.get("prev_trade_date", ""))[5:])} '
            f"{dv:+.1f}</span>"
        )

    # 5 component cards
    idx_c = comps.get("index_trend") or {}
    vol_c = comps.get("volume") or {}
    brd_c = comps.get("breadth") or {}
    zt_c = comps.get("zt_emotion") or {}
    cap_c = comps.get("capital") or {}

    idx_details = idx_c.get("details") or []
    above_cnt = sum(1 for d in idx_details if d.get("above_ma20"))
    rising_cnt = sum(1 for d in idx_details if d.get("ma20_rising"))
    idx_sub = f"{above_cnt}/{len(idx_details) or 3} 站上MA20 · {rising_cnt}/{len(idx_details) or 3} 均线向上"

    vol_today = vol_c.get("today_yi")
    vol_delta = vol_c.get("delta_pct")
    vol_raw = vol_c.get("raw_today_yi")
    if view_mode == "intraday" and vol_raw is not None and vol_today is not None:
        vol_sub = f"实测 {float(vol_raw):.0f}亿 → 折算 {float(vol_today):.0f}亿"
        if vol_delta is not None:
            vol_sub += f" ({float(vol_delta):+.1f}%)"
    elif vol_today is not None:
        vol_sub = f"全A {float(vol_today):.0f}亿"
        if vol_delta is not None:
            vol_sub += f" (较20日均 {float(vol_delta):+.1f}%)"
    else:
        vol_sub = "历史成交额不足"

    brd_sub = (
        f"{int(brd_c.get('up_count') or 0)}涨 / {int(brd_c.get('down_count') or 0)}跌 / "
        f"{int(brd_c.get('flat_count') or 0)}平 · 行业{int(brd_c.get('hy_up_count') or 0)}/{int(brd_c.get('hy_total_count') or 0)}涨"
    )
    zt_sub = (
        f"非ST {int(zt_c.get('today_zt_nonst') or 0)}涨停 / {int(zt_c.get('today_dt_nonst') or 0)}跌停"
        f" · 连板{int(zt_c.get('streak_count') or 0)} · 最高{int(zt_c.get('max_streak') or 0)}板"
    )

    cap_score = scores.get("capital")
    cap_net = cap_c.get("main_net_yi")
    cap_raw = cap_c.get("raw_main_net_yi")
    if cap_score is not None and cap_net is not None:
        if view_mode == "intraday" and cap_raw is not None:
            cap_sub = f"实测 {float(cap_raw):+.1f}亿 → 折算 {float(cap_net):+.1f}亿"
        else:
            cap_sub = f"净额 {float(cap_net):+.1f}亿 · 覆盖{int(cap_c.get('non_zero_stocks') or 0)}股"
    else:
        cap_sub = "当日资金快照缺失（按四因子归一化）"

    cards_spec = [
        ("大盘趋势", scores.get("index_trend"), eff_w.get("index_trend", 0.25), idx_sub),
        ("全A成交额", scores.get("volume"), eff_w.get("volume", 0.20), vol_sub),
        ("赚钱效应", scores.get("breadth"), eff_w.get("breadth", 0.25), brd_sub),
        ("涨停情绪", scores.get("zt_emotion"), eff_w.get("zt_emotion", 0.20), zt_sub),
        ("主力资金", cap_score, eff_w.get("capital", 0.0), cap_sub),
    ]
    cards_html = []
    for title, sc_val, w_val, sub_txt in cards_spec:
        w_pct = f"{float(w_val) * 100:.0f}%" if float(w_val or 0) > 0 else "未计入"
        if sc_val is None:
            val_html = '<strong class="flat-txt">—</strong>'
            bar_w = 0.0
            bar_cls = "rg-bar-muted"
        else:
            sv = float(sc_val)
            val_html = f"<strong>{sv:.1f}</strong>"
            bar_w = max(0.0, min(100.0, sv))
            bar_cls = "rg-bar-strong" if sv >= 75 else "rg-bar-weak" if sv < 45 else "rg-bar-mid"
        cards_html.append(
            '<div class="rg-card">'
            f'<div class="rg-card-top"><span>{escape(title)} <em>{escape(w_pct)}</em></span>{val_html}</div>'
            f'<div class="rg-bar"><i class="{bar_cls}" style="width:{bar_w:.1f}%"></i></div>'
            f'<small class="sub">{escape(sub_txt)}</small>'
            "</div>"
        )

    # Yesterday ZT feedback one-liner
    fb_prev_cnt = int(fb.get("prev_zt_count") or 0)
    fb_valid = int(fb.get("valid_count") or 0)
    fb_prev_dt = str(fb.get("prev_trade_date") or "T-1")
    if fb_prev_cnt > 0 and fb_valid > 0:
        med = float(fb.get("median_pct") or 0.0)
        mean_v = float(fb.get("mean_pct") or 0.0)
        pos_r = float(fb.get("positive_ratio") or 0.0) * 100.0
        prom = int(fb.get("promoted_count") or 0)
        ld = int(fb.get("limit_down_count") or 0)
        susp_m = int(fb.get("suspended_count") or 0) + int(fb.get("missing_count") or 0)
        med_cls = "up-txt" if med > 0 else "down-txt" if med < 0 else "flat-txt"
        fb_html = (
            f'<div class="rg-fb"><b>昨日涨停股今日反馈</b>'
            f'<span>{escape(fb_prev_dt[5:])} 非ST {fb_prev_cnt}股(有效{fb_valid})</span>'
            f'<span>中位数 <b class="{med_cls}">{med:+.2f}%</b></span>'
            f"<span>均值 {mean_v:+.2f}%</span>"
            f"<span>正收益 <b>{pos_r:.1f}%</b></span>"
            f"<span>晋级连板 <b>{prom}</b> 家</span>"
            f"<span>跌停 <b>{ld}</b> 家</span>"
            + (f"<span>停牌/缺价 {susp_m} 家</span>" if susp_m > 0 else "")
            + "</div>"
        )
    else:
        fb_html = '<div class="rg-fb"><b>昨日涨停股今日反馈</b><span class="sub">暂无昨日非ST涨停样本数据。</span></div>'

    # Collapsible raw observations
    idx_obs = "；".join(
        f"{d.get('index_name', d.get('index_code'))} {d.get('close') if d.get('close') is not None else '—'}"
        f"(MA20 {d.get('ma20') if d.get('ma20') is not None else '—'}"
        f"{'↑' if d.get('ma20_rising') else '↓' if d.get('ma20_rising') is False else ''}, {d.get('score')}分)"
        for d in idx_details
    ) or "无"
    hs_part = (
        f"；沪深对照(000001+399106) {float(vol_c['hs_today_yi']):.1f}亿 / 20日均 {float(vol_c['hs_avg20_yi']):.1f}亿"
        f" (分 {vol_c.get('hs_score')})"
        if vol_c.get("hs_today_yi") is not None and vol_c.get("hs_avg20_yi") is not None
        else ""
    )
    top_streaks = zt_c.get("top_streaks") or []
    streak_txt = (
        "、".join(f"{s.get('stock_name')}({s.get('streak')}板)" for s in top_streaks[:6])
        if top_streaks
        else "无"
    )
    val_chk = regime.get("validation_check") or {}
    val_warns = val_chk.get("warnings") or []
    detail_items = [
        f"<li><b>核心指数趋势：</b>{escape(idx_obs)}。</li>",
        f"<li><b>成交额基线（{escape(str(vol_c.get('basis') or '880003'))}）：</b>"
        f"今日 {vol_c.get('today_yi') or '—'}亿 / 前20日均 {vol_c.get('avg20_yi') or '—'}亿"
        f"（样本 {vol_c.get('history_days') or 0}日）{escape(hs_part)}。</li>",
        f"<li><b>全A广度与行业：</b>全A共 {int(brd_c.get('total_stocks') or 0)} 股"
        f"（有效 {int(brd_c.get('active_stocks') or 0)} / 停牌 {int(brd_c.get('suspended_stocks') or 0)}）："
        f"{int(brd_c.get('up_count') or 0)}涨 / {int(brd_c.get('down_count') or 0)}跌 / {int(brd_c.get('flat_count') or 0)}平；"
        f"不含平盘旧口径分 {brd_c.get('legacy_score_ex_flat')}；"
        f"HY行业 {int(brd_c.get('hy_up_count') or 0)}/{int(brd_c.get('hy_total_count') or 0)} 上涨。</li>",
        f"<li><b>涨停情绪双口径：</b>当前模式 {escape(str(zt_c.get('mode') or 'tdx_v1'))} "
        f"(tdx_v1={zt_c.get('tdx_v1_score')} / 原公式对照={zt_c.get('legacy_score')})；"
        f"前20日非ST涨停均值 {zt_c.get('avg20_zt_nonst') or '—'}；"
        f"含ST全口径 {zt_c.get('today_zt_all')}涨停/{zt_c.get('today_dt_all')}跌停；"
        f"连板前列：{escape(streak_txt)}。</li>",
        f"<li><b>主力资金（TDX 0x122B）：</b>"
        + (
            f"净额 {float(cap_net):+.2f}亿，非零覆盖 {cap_c.get('non_zero_stocks')}/{cap_c.get('covered_stocks')} 股，"
            f"服务器更新 {escape(str(cap_c.get('server_update_date') or '—'))} {escape(str(cap_c.get('server_update_time') or ''))}。"
            if cap_net is not None
            else f"无有效资金快照（{escape(str(cap_c.get('missing_reason') or 'missing'))}），模型已严格切换至 {escape(model_ver)}。"
        )
        + "</li>",
        f'<li><b>研究声明：</b>{escape(str(regime.get("research_note") or "研究观察，不构成投资建议。"))}</li>',
    ]
    if val_warns:
        detail_items.append(
            f'<li><b>核验提示：</b>{escape("；".join(str(w) for w in val_warns))}。</li>'
        )

    status_tag = "盘中实时" if view_mode == "intraday" else "收盘确认"
    return (
        f'{"".join(banners)}'
        '<div class="rg-hero">'
        f'<div class="rg-score-box"><span class="rg-score">{total:.1f}</span>'
        f'<span class="rg-pill {_regime_pill_class(label)}">{escape(label)}</span>{delta_html}</div>'
        '<div class="rg-meta">'
        f'<div class="rg-tags"><span>{escape(trade_date)} · {status_tag}</span>'
        f'<span>{escape(model_tag)}</span><span>100% TDX 同源</span></div>'
        f'<p class="rg-advice">{escape(advice)}</p>'
        "</div></div>"
        f'<div class="rg-grid">{"".join(cards_html)}</div>'
        f"{fb_html}"
        '<details class="hs-details rg-details"><summary>原始观测、双口径对照与数据核验明细</summary>'
        f'<ul>{"".join(detail_items)}</ul></details>'
    )


def _render_market_regime_section(
    market_regime: Mapping[str, Any],
    *,
    report_status: str,
) -> str:
    reg_status = str(market_regime.get("report_status") or report_status)
    close_baseline = market_regime.get("close_baseline")
    has_dual = (
        reg_status == "intraday"
        and isinstance(close_baseline, Mapping)
        and close_baseline.get("report_status") == "close"
    )
    if reg_status == "intraday":
        live_score = float(market_regime.get("total_score") or 0.0)
        pills_html = ""
        views_html = (
            '<div class="model-view active" data-model-view="rg-intraday">'
            + _render_market_regime_single_view(
                market_regime, view_mode="intraday", outer_report_status=report_status
            )
            + "</div>"
        )
        if has_dual:
            assert isinstance(close_baseline, Mapping)
            close_score = float(close_baseline.get("total_score") or 0.0)
            close_dt = str(close_baseline.get("trade_date") or "昨收")
            pills_html = (
                '<div class="model-switch">'
                f'<button type="button" class="pill active" data-model-target="rg-intraday">'
                f"盘中实时 ({live_score:.1f})</button>"
                f'<button type="button" class="pill" data-model-target="rg-close">'
                f"昨收确认 · {escape(close_dt)} ({close_score:.1f})</button>"
                "</div>"
            )
            views_html += (
                '<div class="model-view" data-model-view="rg-close">'
                + _render_market_regime_single_view(
                    close_baseline, view_mode="close", outer_report_status="intraday"
                )
                + "</div>"
            )
        return (
            '<section class="hotspots-block regime-block" id="market-regime">'
            '<div class="hs-head"><h2>市场环境评分（研究观察）</h2>'
            f"{pills_html}</div>"
            f"{views_html}"
            "</section>"
        )

    pane = _render_market_regime_single_view(
        market_regime, view_mode="close", outer_report_status=report_status
    )
    return (
        '<section class="hotspots-block regime-block" id="market-regime">'
        '<div class="hs-head"><h2>市场环境评分（研究观察）</h2></div>'
        f"{pane}"
        "</section>"
    )


def render_report(
    target_dates: list[date],
    rankings: dict[str, dict[date, list[dict]]],
    coverage: dict[str, dict[date, tuple[int, int]]],
    *,
    generated_at: datetime,
    source_note: str,
    report_status: str = "close",
    collection_started_at: datetime | None = None,
    collection_finished_at: datetime | None = None,
    hotspots: dict[str, Any] | None = None,
    selection: dict[str, Any] | None = None,
    market_regime: dict[str, Any] | None = None,
    sector_capital: dict[str, Any] | None = None,
    stock_charts: dict[str, Any] | None = None,
) -> str:
    if report_status not in {"close", "intraday"}:
        raise ValueError("report_status 必须为 close 或 intraday")
    dates = list(reversed(target_dates))
    intraday_date = target_dates[-1] if report_status == "intraday" and target_dates else None
    status_label = "盘中" if report_status == "intraday" else "盘后"
    subtitle = (
        f"最近五个交易日（最新为盘中） · 每日 Top {RANKING_DISPLAY_TOP} · 最新日期靠左"
        if report_status == "intraday"
        else f"最近五个已收盘交易日 · 每日 Top {RANKING_DISPLAY_TOP} · 最新日期靠左"
    )

    def format_time(value: datetime) -> str:
        if value.tzinfo is None:
            value = value.replace(tzinfo=SHANGHAI)
        return value.astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S %Z")

    collection_parts = []
    if collection_started_at is not None:
        collection_parts.append(f"采集开始：{format_time(collection_started_at)}")
    if collection_finished_at is not None:
        collection_parts.append(f"采集完成：{format_time(collection_finished_at)}")
    collection_note = " · ".join(collection_parts)
    sections = []
    for type_name, label in TYPE_LABELS.items():
        coverage_cards = "".join(
            f'<div class="metric"><span>{day:%m-%d}</span><strong>{coverage[type_name][day][0]}/{coverage[type_name][day][1]}</strong><small>有效/目录</small></div>'
            for day in dates
        )
        row_count = min(
            max((len(rankings[type_name][day]) for day in dates), default=0),
            RANKING_DISPLAY_TOP,
        )
        body = []
        for index in range(row_count):
            cells = []
            for day in dates:
                rows = rankings[type_name][day]
                if index >= len(rows):
                    cells.append('<td class="empty">—</td>')
                    continue
                row = rows[index]
                change = row["pct_change"]
                css = "up" if change > 0 else "down" if change < 0 else "flat"
                cells.append(
                    f'<td><div class="sector {css}"><b>{escape(row["sector_name"])}</b>'
                    f'<span>{change:+.2f}%</span><small>{escape(row["sector_id"])}</small></div></td>'
                )
            body.append(f'<tr><th>{index + 1}</th>{"".join(cells)}</tr>')
        headers = "".join(
            f'<th>{day:%Y-%m-%d}{" <em>盘中</em>" if day == intraday_date else ""}</th>'
            for day in dates
        )
        hotspot_section = _render_hotspot_group_section(hotspots, type_name) if hotspots else ""
        sections.append(
            f'<section id="panel-{type_name}" class="panel {"active" if type_name == "GN" else ""}">'
            f'<div class="metrics">{coverage_cards}</div><div class="table-wrap"><table>'
            f'<thead><tr><th>排名</th>{headers}</tr></thead><tbody>{"".join(body)}</tbody>'
            f'</table></div>{hotspot_section}</section>'
        )

    regime_section = (
        _render_market_regime_section(market_regime, report_status=report_status)
        if market_regime is not None
        else ""
    )
    sector_capital_section = ""
    sector_capital_css = ""
    sector_capital_js = ""
    effective_charts: Mapping[str, Any] | None = (
        stock_charts
        if isinstance(stock_charts, Mapping)
        else (
            sector_capital.get("stock_charts")
            if isinstance(sector_capital, Mapping) and isinstance(sector_capital.get("stock_charts"), Mapping)
            else None
        )
    )
    standalone_chart_drawer = ""
    if sector_capital is not None:
        from .sector_capital_report import (
            SECTOR_CAPITAL_CSS,
            SECTOR_CAPITAL_JS,
            render_sector_capital_section,
        )

        sector_capital_section = render_sector_capital_section(
            sector_capital,
            report_status=report_status,
            stock_charts=effective_charts,
        )
        sector_capital_css = SECTOR_CAPITAL_CSS
        sector_capital_js = SECTOR_CAPITAL_JS
        if isinstance(effective_charts, Mapping):
            from .stock_chart import STOCK_CHART_CSS, STOCK_CHART_JS

            sector_capital_css += STOCK_CHART_CSS
            sector_capital_js += STOCK_CHART_JS
    elif isinstance(effective_charts, Mapping):
        from .stock_chart import (
            STOCK_CHART_CSS,
            STOCK_CHART_JS,
            render_stock_chart_drawer,
        )

        standalone_chart_drawer = render_stock_chart_drawer(effective_charts)
        sector_capital_css = STOCK_CHART_CSS
        sector_capital_js = STOCK_CHART_JS
    selection_section = (
        _render_selection_section(selection, report_status=report_status)
        if selection is not None
        else ""
    )
    vp_watch_payload = (
        selection.get("volume_price_watch")
        if isinstance(selection, Mapping)
        else None
    )
    volume_price_watch_section = _render_volume_price_watch_section(
        vp_watch_payload,
        has_stock_charts=isinstance(effective_charts, Mapping),
    )
    vp_resonance_payload = (
        selection.get("volume_price_resonance")
        if isinstance(selection, Mapping)
        else None
    )
    volume_price_resonance_section = _render_volume_price_resonance_section(
        vp_resonance_payload,
        has_stock_charts=isinstance(effective_charts, Mapping),
    )

    hotspot_footer = ""
    if hotspots:
        fp = str(hotspots.get("catalog_fingerprint") or "")[:12]
        hotspot_footer = (
            f" · 收盘候选基准日：{escape(str(hotspots.get('trade_date') or '无'))}"
            f" · 目录指纹：{escape(fp)}"
            f" · {escape(str(hotspots.get('replay_label') or ''))}"
        )

    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>A股五日热点轮动报告</title>
<style>
:root{{--ink:#172033;--muted:#6c7485;--line:#e8eaf0;--bg:#f6f7fb;--card:#fff;--red:#d43d3d;--green:#16865a;}}
*{{box-sizing:border-box}} body{{margin:0;background:var(--bg);color:var(--ink);font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif}}
main{{max-width:1440px;margin:auto;padding:32px 24px 56px}} h1{{margin:0 0 6px;font-size:28px}} h2{{margin:0;font-size:19px}} .subtitle{{color:var(--muted);margin:0 0 22px}}
.notice{{background:#fff8e8;border:1px solid #f0d99c;border-radius:12px;padding:14px 16px;margin:0 0 20px}} .notice b{{display:block;margin-bottom:4px}}
.tabs{{display:flex;gap:8px;margin-bottom:14px}} .tabs button{{border:1px solid var(--line);background:#fff;border-radius:9px;padding:9px 18px;cursor:pointer;color:var(--ink)}} .tabs button.active{{background:#172033;color:#fff}}
.panel{{display:none}} .panel.active{{display:block}} .metrics{{display:grid;grid-template-columns:repeat(5,minmax(120px,1fr));gap:10px;margin-bottom:14px}}
.metric{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 12px}} .metric span,.metric small{{display:block;color:var(--muted)}} .metric strong{{font-size:18px}}
.table-wrap{{overflow:auto;background:var(--card);border:1px solid var(--line);border-radius:12px;margin-bottom:14px}} table{{border-collapse:separate;border-spacing:0;width:100%;min-width:900px}} th,td{{border-bottom:1px solid var(--line);padding:9px 11px;text-align:center}}
thead th{{position:sticky;top:0;background:#f1f3f7;z-index:1}} th:first-child{{position:sticky;left:0;background:#f1f3f7;z-index:2;width:58px}} tbody tr:last-child th,tbody tr:last-child td{{border-bottom:0}}
thead em{{display:inline-block;margin-left:5px;padding:1px 5px;border-radius:4px;background:#fff0d0;color:#9a6500;font-size:11px;font-style:normal}}
.sector{{display:flex;flex-direction:column;min-width:125px}} .sector b{{font-weight:600}} .sector span{{font-variant-numeric:tabular-nums}} .sector small{{color:#9a9fab}} .up span,.up-txt{{color:var(--red)}} .down span,.down-txt{{color:var(--green)}} .flat span,.flat-txt{{color:var(--muted)}} .empty{{color:#bbc0ca}}
.hotspots-block{{margin-top:26px;padding-top:18px;border-top:2px solid var(--line)}}
.hs-head{{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;margin-bottom:10px}}
.hs-summary{{display:flex;flex-wrap:wrap;align-items:center;gap:8px 16px;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 14px;margin-bottom:12px;font-size:13px}}
.hs-summary b{{color:var(--muted);font-weight:500;margin-right:3px}}
.hs-details{{width:100%;margin-top:2px;font-size:12px;color:var(--muted)}} .hs-details summary{{cursor:pointer;color:#334155;font-weight:500}} .hs-details ul{{margin:6px 0 0;padding-left:18px}} .hs-details li{{margin:3px 0}}
.filter-bar,.model-switch{{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:10px}}
.pill{{border:1px solid var(--line);background:#fff;border-radius:999px;padding:5px 12px;font-size:12px;cursor:pointer;color:var(--ink)}} .pill.active{{background:#172033;border-color:#172033;color:#fff}}
.model-view{{display:none}} .model-view.active{{display:block}}
.warn-box{{background:#fff1f0;border:1px solid #f5b9b4;color:#8f1d18;border-radius:10px;padding:10px 14px;margin-bottom:12px;font-size:13px}} .warn-box b{{margin-right:6px}}
.hs-table{{min-width:1040px}} .hs-table td.left{{text-align:left}} .hs-table th:first-child{{position:static;width:42px}} .hs-table td{{vertical-align:middle;font-variant-numeric:tabular-nums}}
.cell-stack{{display:flex;flex-direction:column;gap:2px}} .sub{{color:var(--muted);font-size:12px}} .empty-note{{color:var(--muted);font-size:13px;padding:18px}}
.warn-text{{color:#b45309}}
.role-list{{display:flex;flex-wrap:wrap;justify-content:center;gap:4px}}
.role{{display:inline-block;padding:2px 7px;border-radius:6px;font-size:11px;font-weight:600;white-space:nowrap}}
.role-cand{{background:#fee2e2;color:#b91c1c}} .role-basic{{background:#eef2ff;color:#3730a3}} .role-launch{{background:#e0f2fe;color:#0369a1}} .role-life{{background:#f1f5f9;color:#475569}}
.badge{{display:inline-block;padding:2px 7px;border-radius:999px;font-size:12px;font-weight:600;width:fit-content}}
.st-launch{{background:#e0f2fe;color:#0369a1}} .st-ferment{{background:#fee2e2;color:#b91c1c}} .st-climax{{background:#fef3c7;color:#b45309}}
.st-diverge{{background:#f3e8ff;color:#7e22ce}} .st-fade{{background:#dcfce7;color:#15803d}} .st-normal{{background:#f1f5f9;color:#475569}} .st-unknown{{background:#e2e8f0;color:#64748b}}
.stage-chips{{display:flex;flex-wrap:wrap;gap:6px}}
.trail{{display:flex;flex-wrap:wrap;gap:3px;margin-bottom:2px}} .dot{{display:inline-block;padding:1px 5px;border-radius:4px;font-size:11px;white-space:nowrap}}
.regime-block{{margin-top:0;margin-bottom:20px;padding:16px 18px;border:1px solid var(--line);border-radius:14px;background:var(--card)}}
.rg-hero{{display:flex;flex-wrap:wrap;align-items:center;gap:14px 20px;margin-bottom:12px}}
.rg-score-box{{display:flex;align-items:baseline;gap:8px}} .rg-score{{font-size:34px;font-weight:700;line-height:1;font-variant-numeric:tabular-nums}}
.rg-pill{{display:inline-block;padding:3px 10px;border-radius:999px;font-size:12px;font-weight:700}}
.rg-strong{{background:#fee2e2;color:#b91c1c}} .rg-neutral{{background:#fef3c7;color:#b45309}} .rg-weak{{background:#dcfce7;color:#15803d}}
.rg-delta{{font-size:12px;font-weight:600;font-variant-numeric:tabular-nums}}
.rg-meta{{flex:1;min-width:240px}} .rg-tags{{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:4px}}
.rg-tags span{{background:#f1f5f9;color:#475569;padding:2px 8px;border-radius:6px;font-size:11px}}
.rg-advice{{margin:0;font-size:13px;color:#334155}}
.rg-grid{{display:grid;grid-template-columns:repeat(5,minmax(140px,1fr));gap:10px;margin-bottom:10px}}
.rg-card{{background:#f8fafc;border:1px solid var(--line);border-radius:10px;padding:10px 12px;display:flex;flex-direction:column;gap:5px}}
.rg-card-top{{display:flex;align-items:baseline;justify-content:space-between;gap:6px;font-size:13px}}
.rg-card-top em{{font-style:normal;color:var(--muted);font-size:11px}} .rg-card-top strong{{font-size:17px;font-variant-numeric:tabular-nums}}
.rg-bar{{height:5px;background:#e2e8f0;border-radius:999px;overflow:hidden}} .rg-bar i{{display:block;height:100%;border-radius:999px}}
.rg-bar-strong{{background:#d43d3d}} .rg-bar-mid{{background:#d97706}} .rg-bar-weak{{background:#16865a}} .rg-bar-muted{{background:#cbd5e1}}
.rg-fb{{display:flex;flex-wrap:wrap;align-items:center;gap:6px 14px;background:#f8fafc;border:1px solid var(--line);border-radius:9px;padding:8px 12px;font-size:12px;margin-bottom:6px}}
.rg-details{{margin-top:4px}}
.selection-review{{margin-top:26px;padding-top:18px;border-top:2px solid var(--line)}}
.selection-review-table{{min-width:1120px}} .selection-review-table td .sub{{display:block}}
.research-note{{margin:4px 2px 0;color:var(--muted);font-size:12px}}
tr.hidden{{display:none}}
footer{{color:var(--muted);margin-top:16px;font-size:12px}} @media(max-width:900px){{.rg-grid{{grid-template-columns:repeat(2,1fr)}}}} @media(max-width:700px){{main{{padding:20px 12px}}.metrics{{grid-template-columns:repeat(2,1fr)}}}}
{sector_capital_css}
</style></head><body><main>
<h1>A股五日热点轮动（{status_label}）</h1><p class="subtitle">{subtitle}</p>
<div class="notice"><b>实验数据提示</b>本报告来自 easy_tdx 隔离探测数据，未写入正式数据库。目录是采集时的当前目录，并非历史点时目录；板块 ID 长期稳定性、日线收盘最终性及独立行情一致性尚未通过正式验收。{"最新日期为采集时的盘中值，不是收盘价。" if report_status == "intraday" else ""}报告仅用于观察轮动，不构成投资建议。</div>
{regime_section}
<div class="tabs"><button class="active" data-target="GN">概念板块</button><button data-target="HY">行业板块</button></div>
{"".join(sections)}
{sector_capital_section}
{selection_section}
{volume_price_watch_section}
{volume_price_resonance_section}
{standalone_chart_drawer}
<footer>报告状态：{status_label} · 生成时间：{format_time(generated_at)}{" · " + collection_note if collection_note else ""} · {escape(source_note)}{hotspot_footer}</footer>
</main><script>
document.querySelectorAll('.tabs button[data-target]').forEach(b=>b.addEventListener('click',()=>{{
  document.querySelectorAll('.tabs button').forEach(x=>x.classList.remove('active'));
  document.querySelectorAll('.panel').forEach(x=>x.classList.remove('active'));
  b.classList.add('active');
  document.getElementById('panel-'+b.dataset.target).classList.add('active');
}}));
document.querySelectorAll('.filter-bar button[data-filter]').forEach(b=>b.addEventListener('click',()=>{{
  const bar=b.closest('.filter-bar');
  bar.querySelectorAll('button').forEach(x=>x.classList.remove('active'));
  b.classList.add('active');
  const filter=b.dataset.filter;
  const rows=document.querySelectorAll('#'+b.dataset.table+' tbody tr[data-roles]');
  let idx=1;
  rows.forEach(tr=>{{
    const roles=(tr.dataset.roles||'').split(' ');
    const show=filter==='all'||roles.includes(filter);
    tr.classList.toggle('hidden',!show);
    if(show){{tr.firstElementChild.textContent=idx++;}}
  }});
}}));
document.querySelectorAll('.model-switch button[data-model-target]').forEach(b=>b.addEventListener('click',()=>{{
  const wrap=b.closest('.hotspots-block');
  b.closest('.model-switch').querySelectorAll('button').forEach(x=>x.classList.remove('active'));
  b.classList.add('active');
  wrap.querySelectorAll('.model-view').forEach(v=>v.classList.toggle('active',v.dataset.modelView===b.dataset.modelTarget));
}}));
{sector_capital_js}
</script></body></html>"""


def generate_report(
    raw_dir: Path,
    output: Path,
    trading_days: list[date],
    *,
    as_of: date,
    include_as_of: bool = False,
    report_status: str = "close",
    collection_started_at: datetime | None = None,
    collection_finished_at: datetime | None = None,
    hotspots: dict[str, Any] | None = None,
    hotspots_output: Path | None = None,
    selection: dict[str, Any] | None = None,
    selection_output: Path | None = None,
    market_regime: dict[str, Any] | None = None,
    regime_output: Path | None = None,
    sector_capital: dict[str, Any] | None = None,
    sector_capital_output: Path | None = None,
    stock_charts: dict[str, Any] | None = None,
) -> Path:
    dates, rankings, coverage = load_rankings(
        raw_dir, trading_days, as_of=as_of, include_as_of=include_as_of,
    )
    html = render_report(
        dates, rankings, coverage, generated_at=datetime.now(SHANGHAI),
        source_note=f"数据目录：{raw_dir}",
        report_status=report_status,
        collection_started_at=collection_started_at,
        collection_finished_at=collection_finished_at,
        hotspots=hotspots,
        selection=selection,
        market_regime=market_regime,
        sector_capital=sector_capital,
        stock_charts=stock_charts,
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(html, encoding="utf-8")
    if hotspots is not None and hotspots_output is not None:
        hotspots_output.parent.mkdir(parents=True, exist_ok=True)
        hotspots_output.write_text(
            json.dumps(hotspots, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    if selection is not None and selection_output is not None:
        selection_output.parent.mkdir(parents=True, exist_ok=True)
        selection_output.write_text(
            json.dumps(selection, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    if market_regime is not None and regime_output is not None:
        regime_output.parent.mkdir(parents=True, exist_ok=True)
        regime_output.write_text(
            json.dumps(market_regime, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    if sector_capital is not None and sector_capital_output is not None:
        sector_capital_output.parent.mkdir(parents=True, exist_ok=True)
        sector_capital_output.write_text(
            json.dumps(sector_capital, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    return output


def main(argv=None):
    parser = argparse.ArgumentParser(description="从 TDX 探测 JSON 生成静态五日轮动与热点生命周期报告")
    parser.add_argument("--raw", type=Path, required=True)
    parser.add_argument("--calendar", type=Path, required=True, help="含 trading_dates 数组的 JSON")
    parser.add_argument("--extra-trading-date", type=date.fromisoformat, action="append", default=[])
    parser.add_argument("--as-of", type=date.fromisoformat, default=datetime.now(SHANGHAI).date())
    parser.add_argument("--report-status", choices=["close", "intraday"], default="close")
    parser.add_argument("--include-as-of", action="store_true")
    parser.add_argument("--benchmark", type=Path, help="可选；含 trade_date,close,available_at 的宽基基准 CSV")
    parser.add_argument("--benchmark-name", help="基准名称")
    parser.add_argument("--breadth", type=Path, help="可选；成分广度 CSV")
    parser.add_argument("--compare-raw", type=Path, help="可选；下一批次 raw 目录，用于同源收盘一致性检查")
    parser.add_argument("--hotspots-output", type=Path, help="可选；同批次机读热点 JSON 输出路径")
    parser.add_argument("--selection", type=Path, help="可选；已生成的收盘双板块选股 JSON 路径（cli.py select 输出）")
    parser.add_argument("--sector-capital", type=Path, help="可选；已生成的 M4-3 板块资金报告 JSON 路径")
    parser.add_argument("--db", type=Path, help="可选；含点时成分股与个股日线的 DuckDB 数据库路径")
    parser.add_argument("--allow-static-members-replay", action="store_true", help="显式允许静态成分股回放并强制标注 static_members_replay")
    parser.add_argument("--selection-output", type=Path, help="可选；同批次双板块选股 JSON 输出路径")
    parser.add_argument("--sector-capital-output", type=Path, help="可选；同批次板块资金报告 JSON 输出路径")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)

    calendar = [date.fromisoformat(value) for value in _read_json(args.calendar)["trading_dates"]]
    all_days = sorted(set(calendar + args.extra_trading_date))

    from .hotspots import build_hotspot_report, compare_close_consistency
    from .stock_selector import resolve_selection_for_report

    same_source = None
    if args.compare_raw is not None:
        close_day = args.as_of if args.report_status == "close" else max(d for d in all_days if d < args.as_of)
        same_source = compare_close_consistency(args.raw, args.compare_raw, close_day)

    hotspots = build_hotspot_report(
        args.raw,
        all_days,
        as_of=args.as_of,
        report_status=args.report_status,
        benchmark_path=args.benchmark,
        benchmark_name=args.benchmark_name,
        breadth_path=args.breadth,
        same_source_check=same_source,
    )
    selection = resolve_selection_for_report(
        args.raw,
        all_days,
        as_of=args.as_of,
        report_status=args.report_status,
        selection_path=args.selection,
        db_path=args.db,
        benchmark_path=args.benchmark,
        allow_static_members_replay=args.allow_static_members_replay,
    )
    sector_capital = _read_json(args.sector_capital) if args.sector_capital is not None else None
    hotspots_out = args.hotspots_output or args.output.with_name(f"{args.output.stem}-hotspots.json")
    selection_out = args.selection_output or args.output.with_name(f"{args.output.stem}-selection.json")
    capital_out = args.sector_capital_output or (
        args.output.with_name(f"{args.output.stem}-capital.json") if sector_capital is not None else None
    )
    generate_report(
        args.raw,
        args.output,
        all_days,
        as_of=args.as_of,
        include_as_of=args.include_as_of or args.report_status == "intraday",
        report_status=args.report_status,
        hotspots=hotspots,
        hotspots_output=hotspots_out,
        selection=selection,
        selection_output=selection_out,
        sector_capital=sector_capital,
        sector_capital_output=capital_out,
    )
    print(args.output)


if __name__ == "__main__":
    main()
