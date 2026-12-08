"""Build a self-contained rotation report from isolated TDX probe artifacts."""

from __future__ import annotations

import argparse
from datetime import date, datetime
from html import escape
import json
import math
from pathlib import Path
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
        sections.append(
            f'<section id="panel-{type_name}" class="panel {"active" if type_name == "GN" else ""}">'
            f'<div class="metrics">{coverage_cards}</div><div class="table-wrap"><table>'
            f'<thead><tr><th>排名</th>{headers}</tr></thead><tbody>{"".join(body)}</tbody>'
            f'</table></div></section>'
        )
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>A股五日热点轮动报告</title>
<style>
:root{{--ink:#172033;--muted:#6c7485;--line:#e8eaf0;--bg:#f6f7fb;--card:#fff;--red:#d43d3d;--green:#16865a;}}
*{{box-sizing:border-box}} body{{margin:0;background:var(--bg);color:var(--ink);font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif}}
main{{max-width:1440px;margin:auto;padding:32px 24px 56px}} h1{{margin:0 0 6px;font-size:28px}} .subtitle{{color:var(--muted);margin:0 0 22px}}
.notice{{background:#fff8e8;border:1px solid #f0d99c;border-radius:12px;padding:14px 16px;margin:0 0 20px}} .notice b{{display:block;margin-bottom:4px}}
.tabs{{display:flex;gap:8px;margin-bottom:14px}} button{{border:1px solid var(--line);background:#fff;border-radius:9px;padding:9px 18px;cursor:pointer;color:var(--ink)}} button.active{{background:#172033;color:#fff}}
.panel{{display:none}} .panel.active{{display:block}} .metrics{{display:grid;grid-template-columns:repeat(5,minmax(120px,1fr));gap:10px;margin-bottom:14px}}
.metric{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 12px}} .metric span,.metric small{{display:block;color:var(--muted)}} .metric strong{{font-size:18px}}
.table-wrap{{overflow:auto;background:var(--card);border:1px solid var(--line);border-radius:12px}} table{{border-collapse:separate;border-spacing:0;width:100%;min-width:900px}} th,td{{border-bottom:1px solid var(--line);padding:9px 11px;text-align:center}}
thead th{{position:sticky;top:0;background:#f1f3f7;z-index:1}} th:first-child{{position:sticky;left:0;background:#f1f3f7;z-index:2;width:58px}} tbody tr:last-child th,tbody tr:last-child td{{border-bottom:0}}
thead em{{display:inline-block;margin-left:5px;padding:1px 5px;border-radius:4px;background:#fff0d0;color:#9a6500;font-size:11px;font-style:normal}}
.sector{{display:flex;flex-direction:column;min-width:125px}} .sector b{{font-weight:600}} .sector span{{font-variant-numeric:tabular-nums}} .sector small{{color:#9a9fab}} .up span{{color:var(--red)}} .down span{{color:var(--green)}} .flat span{{color:var(--muted)}} .empty{{color:#bbc0ca}}
footer{{color:var(--muted);margin-top:16px;font-size:12px}} @media(max-width:700px){{main{{padding:20px 12px}}.metrics{{grid-template-columns:repeat(2,1fr)}}}}
</style></head><body><main>
<h1>A股五日热点轮动（{status_label}）</h1><p class="subtitle">{subtitle}</p>
<div class="notice"><b>实验数据提示</b>本报告来自 easy_tdx 隔离探测数据，未写入正式数据库。目录是采集时的当前目录，并非历史点时目录；板块 ID 长期稳定性、日线收盘最终性及独立行情一致性尚未通过正式验收。{"最新日期为采集时的盘中值，不是收盘价。" if report_status == "intraday" else ""}报告仅用于观察轮动，不构成投资建议。</div>
<div class="tabs"><button class="active" data-target="GN">概念板块</button><button data-target="HY">行业板块</button></div>
{"".join(sections)}
<footer>报告状态：{status_label} · 生成时间：{format_time(generated_at)}{" · " + collection_note if collection_note else ""} · {escape(source_note)}</footer>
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
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(html, encoding="utf-8")
    return output


def main(argv=None):
    parser = argparse.ArgumentParser(description="从 TDX 探测 JSON 生成静态五日轮动报告")
    parser.add_argument("--raw", type=Path, required=True)
    parser.add_argument("--calendar", type=Path, required=True, help="含 trading_dates 数组的 JSON")
    parser.add_argument("--extra-trading-date", type=date.fromisoformat, action="append", default=[])
    parser.add_argument("--as-of", type=date.fromisoformat, default=datetime.now(SHANGHAI).date())
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    calendar = [date.fromisoformat(value) for value in _read_json(args.calendar)["trading_dates"]]
    generate_report(args.raw, args.output, calendar + args.extra_trading_date, as_of=args.as_of)
    print(args.output)


if __name__ == "__main__":
    main()
