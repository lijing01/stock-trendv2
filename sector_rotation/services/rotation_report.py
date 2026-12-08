"""Build a self-contained rotation report from isolated TDX probe artifacts."""

from __future__ import annotations

import argparse
from datetime import date, datetime
from html import escape
import json
import math
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo


SHANGHAI = ZoneInfo("Asia/Shanghai")
TYPE_LABELS = {"GN": "概念板块", "HY": "行业板块"}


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


def _fmt_pct(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value * 100:+.2f}%"


def _fmt_num(value: float | None, digits: int = 2) -> str:
    if value is None:
        return "—"
    return f"{value:.{digits}f}"


def _fmt_breadth(row: Mapping[str, Any]) -> str:
    score = row.get("breadth_score")
    rising = row.get("rising_member_ratio")
    cov = row.get("breadth_coverage")
    if score is None and rising is None:
        return "缺失"
    parts = []
    if score is not None:
        parts.append(f"{score:.1f}")
    if rising is not None:
        parts.append(f"涨{rising * 100:.0f}%")
    if cov is not None:
        parts.append(f"覆{cov * 100:.0f}%")
    return " / ".join(parts)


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

    start_text = "起点未知" if start_unknown or not start_date else str(start_date)
    dur_text = f"{duration}日" if duration is not None else "持续未知"
    parts = [f'<span class="badge {_stage_badge_class(stage)}">{escape(stage)}</span>']
    if raw != stage:
        parts.append(f'<small class="sub">原始:{escape(raw)}</small>')
    if is_unknown:
        if last_stage and last_date:
            parts.append(
                f'<small class="warn-text">当日状态未知 · 最近已确认:{escape(str(last_stage))}({escape(str(last_date))})</small>'
            )
        else:
            parts.append('<small class="warn-text">当日状态未知</small>')
    else:
        parts.append(f'<small class="sub">{escape(start_text)} · {escape(dur_text)}</small>')
    return '<div class="cell-stack">' + "".join(parts) + "</div>"


def _render_candidate_table(rows: list[dict[str, Any]], *, is_basic: bool = False) -> str:
    if not rows:
        return '<p class="empty-note">当前无满足条件的板块。</p>'
    body = []
    for idx, row in enumerate(rows, 1):
        evidence = "；".join(row.get("stage_evidence") or [])
        reason = str(row.get("change_reason") or "")
        missing = "、".join(row.get("missing_factors") or []) or "无"
        score_text = "—" if is_basic else _fmt_num(row.get("total_score"), 2)
        excess_text = (
            "— / —"
            if is_basic
            else f"{_fmt_pct(row.get('r5_excess'))} / {_fmt_pct(row.get('r10_excess'))}"
        )
        rs_trend = (
            f"— / {_fmt_num(row.get('trend_score'), 0)}"
            if is_basic
            else f"{_fmt_num(row.get('rs_score'), 1)} / {_fmt_num(row.get('trend_score'), 0)}"
        )
        pcount = row.get("persistence_count")
        pcount_text = f"{pcount}/5" if pcount is not None else "—"
        body.append(
            "<tr>"
            f"<td>{idx}</td>"
            f'<td class="left"><b>{escape(str(row["sector_name"]))}</b><small class="sub">{escape(str(row["sector_id"]))}</small></td>'
            f"<td><b>{score_text}</b></td>"
            f"<td>{_fmt_pct(row.get('r5'))} / {_fmt_pct(row.get('r10'))}</td>"
            f"<td>{excess_text}</td>"
            f"<td>{pcount_text}</td>"
            f"<td>{rs_trend}</td>"
            f"<td>{_fmt_num(row.get('amount_ratio'), 2)}</td>"
            f"<td>{escape(_fmt_breadth(row))}</td>"
            f"<td>{_render_stage_cell(row)}</td>"
            f'<td class="left"><div class="cell-stack"><span>{escape(evidence or "—")}</span>'
            f'<small class="sub">{escape(reason)}</small></div></td>'
            f'<td class="left"><div class="cell-stack"><span>{escape(str(row.get("model_version", "")))}</span>'
            f'<small class="sub">缺项:{escape(missing)}</small>'
            f'<small class="sub">{escape(str(row.get("data_status", "")))}</small></div></td>'
            "</tr>"
        )
    return (
        '<div class="table-wrap"><table class="hs-table"><thead><tr>'
        "<th>#</th><th>板块/代码</th><th>模型分</th><th>5/10日收益</th><th>5/10日超额</th>"
        "<th>5日Top20</th><th>RS/趋势</th><th>成交额比</th><th>成分广度</th>"
        "<th>阶段/起点/持续</th><th>证据与变化理由</th><th>模型/缺项/状态</th>"
        f"</tr></thead><tbody>{''.join(body)}</tbody></table></div>"
    )


def _render_launch_table(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return '<p class="empty-note">当前收盘日无触发“启动”信号的板块。</p>'
    body = []
    for idx, row in enumerate(rows, 1):
        evidence = "；".join(row.get("stage_evidence") or [])
        missing = "、".join(row.get("missing_factors") or []) or "无"
        body.append(
            "<tr>"
            f"<td>{idx}</td>"
            f'<td class="left"><b>{escape(str(row["sector_name"]))}</b><small class="sub">{escape(str(row["sector_id"]))}</small></td>'
            f"<td>{_fmt_num(row.get('current_rank'), 0)}</td>"
            f"<td>{_fmt_pct(row.get('r5'))} / {_fmt_pct(row.get('r10'))}</td>"
            f"<td>{_fmt_num(row.get('trend_score'), 0)}</td>"
            f"<td>{_fmt_num(row.get('amount_ratio'), 2)}</td>"
            f"<td>{_render_stage_cell(row)}</td>"
            f'<td class="left">{escape(evidence or "—")}</td>'
            f'<td class="left"><small class="sub">{escape(str(row.get("model_version", "")))} · 缺项:{escape(missing)}</small></td>'
            "</tr>"
        )
    return (
        '<div class="table-wrap"><table class="hs-table"><thead><tr>'
        "<th>#</th><th>板块/代码</th><th>当日排名</th><th>5/10日收益</th><th>趋势</th>"
        "<th>成交额比</th><th>观察状态</th><th>触发证据</th><th>模型/缺项</th>"
        f"</tr></thead><tbody>{''.join(body)}</tbody></table></div>"
    )


def _render_lifecycle_table(items: list[dict[str, Any]]) -> str:
    if not items:
        return '<p class="empty-note">暂无可展示的生命周期历史记录。</p>'
    body = []
    for item in items:
        latest = item.get("latest") or {}
        history = item.get("history") or []
        recent = history[-10:]
        trail = "".join(
            f'<span class="dot {_stage_badge_class(pt["confirmed_stage"])}" '
            f'title="{escape(pt["trade_date"])} 原始:{escape(pt["raw_signal"])} 确认:{escape(pt["confirmed_stage"])}">'
            f'{escape(pt["trade_date"][5:])}:{escape(pt["confirmed_stage"][:2])}</span>'
            for pt in recent
        )
        start_label = (
            "起点未知"
            if latest.get("stage_start_unknown") or not latest.get("stage_start_date")
            else str(latest.get("stage_start_date"))
        )
        dur = latest.get("duration_trading_days")
        dur_label = f"{dur}个交易日" if dur is not None else f"未知(观测{latest.get('observed_duration_days', 0)}日)"
        stage_html = _render_stage_cell(latest)
        body.append(
            "<tr>"
            f'<td class="left"><b>{escape(str(item["sector_name"]))}</b><small class="sub">{escape(str(item["sector_id"]))}</small></td>'
            f"<td>{escape(str(latest.get('raw_signal', '未知')))}</td>"
            f"<td>{stage_html}</td>"
            f"<td>{escape(start_label)}</td>"
            f"<td>{escape(dur_label)}</td>"
            f'<td class="left"><div class="cell-stack"><span>{escape(str(latest.get("change_reason") or "—"))}</span>'
            f'<small class="sub">{escape(str(latest.get("status_note") or ""))}</small></div></td>'
            f'<td class="left"><div class="trail">{trail}</div></td>'
            "</tr>"
        )
    return (
        '<div class="table-wrap"><table class="hs-table"><thead><tr>'
        "<th>板块/代码</th><th>当日原始信号</th><th>确认阶段</th><th>阶段起点</th>"
        "<th>持续交易日数</th><th>最近一次变化理由</th><th>近期阶段轨迹（最多10日）</th>"
        f"</tr></thead><tbody>{''.join(body)}</tbody></table></div>"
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

    rules_text = (
        f"近5日至少 {params.get('candidate_min_persistence_count', 2)} 次日涨幅Top20 · "
        f"RS ≥ {params.get('candidate_min_rs_score', 70)} · "
        f"{'5日及10日超额收益均为正 · ' if params.get('candidate_require_positive_excess', True) else ''}"
        f"每组最多展示 {params.get('candidate_top_n', 20)} 个 · "
        f"阶段确认：启动同日观察，其余连续 {params.get('lifecycle_confirmation_days', 2)} 个有效交易日确认（待验证默认值）"
    )

    gate_status = "通过" if gate.get("passed") else "数据不足"
    gate_issues = "；".join(gate.get("issues") or [])
    gate_html = (
        f'<div class="hs-meta">'
        f'<span><b>研究状态：</b>{escape(str(hotspots.get("research_status", "研究观察")))} · {escape(str(hotspots.get("replay_label", "当前目录回放")))}</span>'
        f'<span><b>收盘基准日：</b>{escape(str(group.get("trade_date") or "无"))}</span>'
        f'<span><b>覆盖门禁：</b>{gate_status}（{gate.get("valid_count", 0)}/{gate.get("expected_count", 0)}，最小覆盖 {((gate.get("min_coverage") or 0) * 100):.1f}%，阈值 {((gate.get("coverage_threshold") or 0.95) * 100):.0f}%）</span>'
        f'<span><b>基准：</b>{escape(str(bench.get("name") or "未配置（基础观察）"))}</span>'
        f'<span><b>确认条件：</b>{escape(rules_text)}</span>'
        + (f'<span class="warn-text"><b>异常原因：</b>{escape(gate_issues)}</span>' if gate_issues else "")
        + "</div>"
    )

    iso_html = ""
    if hotspots.get("report_status") == "intraday":
        iso_html = (
            f'<div class="iso-banner"><b>盘中隔离提示</b>'
            f'{escape(str(iso.get("note") or "盘中仅更新盘中榜，收盘候选榜与阶段历史保持最近收盘批次。"))}</div>'
        )

    same_source_html = ""
    if isinstance(same_source, Mapping):
        ss_group = (same_source.get("groups") or {}).get(type_name)
        if ss_group:
            bar_chk = ss_group.get("vs_next_historical_bar") or {}
            pre_chk = ss_group.get("vs_next_catalog_pre_close") or {}
            same_source_html = (
                f'<div class="ss-banner"><b>同源检查（{escape(str(same_source.get("trade_date", "")))}）</b>'
                f'对照下一批次历史日线：{bar_chk.get("matched", 0)}/{bar_chk.get("checked", 0)} 一致'
                f'（差异 {bar_chk.get("mismatched", 0)}，最大相对差 {bar_chk.get("max_rel_diff", 0):.6f}）；'
                f'对照下一批次目录 pre_close：{pre_chk.get("matched", 0)}/{pre_chk.get("checked", 0)} 一致'
                f'（差异 {pre_chk.get("mismatched", 0)}）。'
                f'{escape(str(same_source.get("disclosure", "")))}</div>'
            )

    parts = [f'<div class="hotspots-block"><h2>收盘候选榜与生命周期（{escape(str(group.get("label", type_name)))}）</h2>', iso_html, gate_html, same_source_html]

    mode = group.get("mode")
    if mode == "insufficient_data":
        parts.append(
            f'<div class="warn-box"><b>该组数据不足</b>分母：{gate.get("expected_count", 0)}，'
            f'有效数：{gate.get("valid_count", 0)}，采集完成：{escape(str(gate.get("collection_finished_at") or "未知"))}。'
            f'原因：{escape(gate_issues or "未通过覆盖率或收盘口径门禁")}。</div>'
        )
    elif mode == "basic_observation":
        basic = group.get("basic_observation") or {}
        parts.append(
            f'<h3>基础观察（缺基准 · 不计入确认候选数：0）</h3>'
            f'<p class="sub-note">{escape(str(basic.get("note") or ""))}</p>'
            f'{_render_candidate_table(basic.get("rows") or [], is_basic=True)}'
        )
    else:
        models = group.get("models") or {}
        light = models.get("light_v1") or {}
        full = models.get("full_v1") or {}
        parts.append(
            f'<h3>收盘持续候选榜 · light_v1（已确认 {light.get("confirmed_count", 0)} 个，展示 {light.get("displayed_count", 0)} 个）</h3>'
            f'{_render_candidate_table(light.get("confirmed_candidates") or [], is_basic=False)}'
        )
        if full.get("enabled"):
            parts.append(
                f'<h3>收盘持续候选榜 · full_v1（已确认 {full.get("confirmed_count", 0)} 个，展示 {full.get("displayed_count", 0)} 个）</h3>'
                f'{_render_candidate_table(full.get("confirmed_candidates") or [], is_basic=False)}'
            )
        else:
            parts.append(
                f'<div class="muted-box"><b>full_v1 模型状态：</b>未启用（{escape(str(full.get("reason") or "待校验成交额与成分广度"))}）。</div>'
            )

    if mode != "insufficient_data":
        launch = group.get("launch_signals") or []
        parts.append(
            f'<h3>启动信号（与持续候选分开展示 · 同日进入观察 · 共 {len(launch)} 个）</h3>'
            f'{_render_launch_table(launch)}'
        )
        summary_chips = " ".join(
            f'<span class="badge {_stage_badge_class(st)}">{escape(st)} {cnt}</span>'
            for st, cnt in (group.get("stage_summary") or {}).items()
        )
        lc_dates = group.get("lifecycle_dates") or []
        date_span = f"{lc_dates[0]} 至 {lc_dates[-1]}（共 {len(lc_dates)} 个交易日）" if lc_dates else "无"
        parts.append(
            f'<h3>生命周期阶段历史（{escape(date_span)}）</h3>'
            f'<div class="stage-chips">{summary_chips}</div>'
            f'{_render_lifecycle_table(group.get("lifecycle_history") or [])}'
        )

    parts.append("</div>")
    return "".join(parts)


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
) -> str:
    if report_status not in {"close", "intraday"}:
        raise ValueError("report_status 必须为 close 或 intraday")
    dates = list(reversed(target_dates))
    intraday_date = target_dates[-1] if report_status == "intraday" and target_dates else None
    status_label = "盘中" if report_status == "intraday" else "盘后"
    subtitle = (
        "最近五个交易日（最新为盘中） · 每日 Top 20 · 最新日期靠左"
        if report_status == "intraday"
        else "最近五个已收盘交易日 · 每日 Top 20 · 最新日期靠左"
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
        row_count = max((len(rankings[type_name][day]) for day in dates), default=0)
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
main{{max-width:1440px;margin:auto;padding:32px 24px 56px}} h1{{margin:0 0 6px;font-size:28px}} h2{{margin:28px 0 12px;font-size:20px}} h3{{margin:18px 0 8px;font-size:15px}} .subtitle{{color:var(--muted);margin:0 0 22px}}
.notice{{background:#fff8e8;border:1px solid #f0d99c;border-radius:12px;padding:14px 16px;margin:0 0 20px}} .notice b{{display:block;margin-bottom:4px}}
.tabs{{display:flex;gap:8px;margin-bottom:14px}} button{{border:1px solid var(--line);background:#fff;border-radius:9px;padding:9px 18px;cursor:pointer;color:var(--ink)}} button.active{{background:#172033;color:#fff}}
.panel{{display:none}} .panel.active{{display:block}} .metrics{{display:grid;grid-template-columns:repeat(5,minmax(120px,1fr));gap:10px;margin-bottom:14px}}
.metric{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 12px}} .metric span,.metric small{{display:block;color:var(--muted)}} .metric strong{{font-size:18px}}
.table-wrap{{overflow:auto;background:var(--card);border:1px solid var(--line);border-radius:12px;margin-bottom:14px}} table{{border-collapse:separate;border-spacing:0;width:100%;min-width:900px}} th,td{{border-bottom:1px solid var(--line);padding:9px 11px;text-align:center}}
thead th{{position:sticky;top:0;background:#f1f3f7;z-index:1}} th:first-child{{position:sticky;left:0;background:#f1f3f7;z-index:2;width:58px}} tbody tr:last-child th,tbody tr:last-child td{{border-bottom:0}}
thead em{{display:inline-block;margin-left:5px;padding:1px 5px;border-radius:4px;background:#fff0d0;color:#9a6500;font-size:11px;font-style:normal}}
.sector{{display:flex;flex-direction:column;min-width:125px}} .sector b{{font-weight:600}} .sector span{{font-variant-numeric:tabular-nums}} .sector small{{color:#9a9fab}} .up span{{color:var(--red)}} .down span{{color:var(--green)}} .flat span{{color:var(--muted)}} .empty{{color:#bbc0ca}}
.hotspots-block{{margin-top:24px;padding-top:10px;border-top:2px solid var(--line)}}
.hs-meta{{display:flex;flex-wrap:wrap;gap:10px 18px;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px;margin-bottom:12px;font-size:13px}}
.iso-banner,.ss-banner,.warn-box,.muted-box{{border-radius:10px;padding:10px 14px;margin-bottom:12px;font-size:13px}}
.iso-banner{{background:#eef6ff;border:1px solid #bfd9fa}} .ss-banner{{background:#f4f7fb;border:1px solid #d5dfec}}
.warn-box{{background:#fff1f0;border:1px solid #f5b9b4;color:#8f1d18}} .muted-box{{background:#f8f9fc;border:1px solid var(--line);color:var(--muted)}}
.iso-banner b,.ss-banner b,.warn-box b{{margin-right:6px}}
.hs-table td.left{{text-align:left}} .hs-table th:first-child{{position:static;width:auto}}
.cell-stack{{display:flex;flex-direction:column;gap:2px}} .sub{{color:var(--muted);font-size:12px}} .sub-note,.empty-note{{color:var(--muted);font-size:13px;margin:4px 0 10px}}
.warn-text{{color:#b45309}}
.badge{{display:inline-block;padding:2px 7px;border-radius:999px;font-size:12px;font-weight:600;width:fit-content}}
.st-launch{{background:#e0f2fe;color:#0369a1}} .st-ferment{{background:#fee2e2;color:#b91c1c}} .st-climax{{background:#fef3c7;color:#b45309}}
.st-diverge{{background:#f3e8ff;color:#7e22ce}} .st-fade{{background:#dcfce7;color:#15803d}} .st-normal{{background:#f1f5f9;color:#475569}} .st-unknown{{background:#e2e8f0;color:#64748b}}
.stage-chips{{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:10px}}
.trail{{display:flex;flex-wrap:wrap;gap:4px}} .dot{{display:inline-block;padding:1px 5px;border-radius:4px;font-size:11px;white-space:nowrap}}
footer{{color:var(--muted);margin-top:16px;font-size:12px}} @media(max-width:700px){{main{{padding:20px 12px}}.metrics{{grid-template-columns:repeat(2,1fr)}}}}
</style></head><body><main>
<h1>A股五日热点轮动（{status_label}）</h1><p class="subtitle">{subtitle}</p>
<div class="notice"><b>实验数据提示</b>本报告来自 easy_tdx 隔离探测数据，未写入正式数据库。目录是采集时的当前目录，并非历史点时目录；板块 ID 长期稳定性、日线收盘最终性及独立行情一致性尚未通过正式验收。{"最新日期为采集时的盘中值，不是收盘价。" if report_status == "intraday" else ""}报告仅用于观察轮动，不构成投资建议。</div>
<div class="tabs"><button class="active" data-target="GN">概念板块</button><button data-target="HY">行业板块</button></div>
{"".join(sections)}
<footer>报告状态：{status_label} · 生成时间：{format_time(generated_at)}{" · " + collection_note if collection_note else ""} · {escape(source_note)}{hotspot_footer}</footer>
</main><script>document.querySelectorAll('button[data-target]').forEach(b=>b.addEventListener('click',()=>{{document.querySelectorAll('button').forEach(x=>x.classList.remove('active'));document.querySelectorAll('.panel').forEach(x=>x.classList.remove('active'));b.classList.add('active');document.getElementById('panel-'+b.dataset.target).classList.add('active')}}));</script></body></html>"""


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
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(html, encoding="utf-8")
    if hotspots is not None and hotspots_output is not None:
        hotspots_output.parent.mkdir(parents=True, exist_ok=True)
        hotspots_output.write_text(
            json.dumps(hotspots, ensure_ascii=False, indent=2),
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
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)

    calendar = [date.fromisoformat(value) for value in _read_json(args.calendar)["trading_dates"]]
    all_days = sorted(set(calendar + args.extra_trading_date))

    from .hotspots import build_hotspot_report, compare_close_consistency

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
    hotspots_out = args.hotspots_output or args.output.with_name(f"{args.output.stem}-hotspots.json")
    generate_report(
        args.raw,
        args.output,
        all_days,
        as_of=args.as_of,
        include_as_of=args.include_as_of or args.report_status == "intraday",
        report_status=args.report_status,
        hotspots=hotspots,
        hotspots_output=hotspots_out,
    )
    print(args.output)


if __name__ == "__main__":
    main()
