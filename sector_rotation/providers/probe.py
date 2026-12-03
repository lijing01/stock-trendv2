"""Bounded, auditable probes for the installed AkShare provider APIs."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import importlib.metadata
import inspect
import json
from pathlib import Path
import random
import time
from typing import Any, Callable
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")


def _json_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _sample_frame(frame: Any, limit: int = 2) -> dict[str, Any]:
    return {
        "rows": int(len(frame)),
        "columns": [str(column) for column in frame.columns],
        "sample": [
            {str(key): _json_value(value) for key, value in row.items()}
            for row in frame.head(limit).to_dict(orient="records")
        ],
    }


def _failure(exc: Exception) -> dict[str, Any]:
    message = " ".join(str(exc).split())
    return {"status": "failed", "error_type": type(exc).__name__, "error": message[:500]}


def _call(
    function: Callable[..., Any],
    kwargs: dict[str, Any],
    *,
    interval: float,
    retries: int,
) -> tuple[Any | None, dict[str, Any]]:
    started = time.monotonic()
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            if interval:
                time.sleep(interval)
            frame = function(**kwargs)
            result = {"status": "success", "attempts": attempt, **_sample_frame(frame)}
            result["elapsed_seconds"] = round(time.monotonic() - started, 3)
            return frame, result
        except Exception as exc:  # concrete upstream exception is probe evidence
            last_error = exc
            text = str(exc).lower()
            if any(marker in text for marker in ("429", "too many requests", "访问过于频繁", "封禁")):
                last_error = exc
                break
            if attempt < retries:
                time.sleep(2 ** (attempt - 1) + random.uniform(0, 0.25))
    assert last_error is not None
    result = _failure(last_error)
    if any(marker in str(last_error).lower() for marker in ("429", "too many requests", "访问过于频繁", "封禁")):
        result["status"] = "rate_limited"
        result["stop_batch"] = True
    result.update(attempts=attempt, elapsed_seconds=round(time.monotonic() - started, 3))
    return None, result


def _catalog_identity(source: str, row: Any) -> tuple[str, str]:
    if source == "ths":
        return str(row["code"]), str(row["name"])
    return str(row["板块代码"]), str(row["板块名称"])


def run_probe(source: str, *, interval: float = 1.0, retries: int = 3) -> dict[str, Any]:
    """Probe a small real sample. Failures remain failures in the result."""
    if source not in ("ths", "em"):
        raise ValueError("source must be 'ths' or 'em'")
    if interval < 0 or retries < 1:
        raise ValueError("invalid probe retry policy")

    import akshare as ak

    today = date.today()
    start = today - timedelta(days=14)
    report: dict[str, Any] = {
        "source": source,
        "akshare_version": importlib.metadata.version("akshare"),
        "probed_at": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
        "policy": {"serial": True, "interval_seconds": interval, "max_retries": retries},
        "operations": {},
    }
    operations: dict[str, Any] = report["operations"]

    suffixes = ("name", "index") if source == "ths" else ("name", "hist", "cons")
    for kind in ("concept", "industry"):
        functions: dict[str, Any] = {}
        for suffix in suffixes:
            name = f"stock_board_{kind}_{suffix}_{source}"
            function = getattr(ak, name, None)
            functions[name] = "unavailable" if function is None else str(inspect.signature(function))
        operations[f"{kind}.signatures"] = {"status": "local", "functions": functions}

        catalog_name = f"stock_board_{kind}_name_{source}"
        catalog_function = getattr(ak, catalog_name, None)
        if catalog_function is None:
            operations[f"{kind}.catalog"] = {"status": "unavailable"}
            continue
        catalog, result = _call(catalog_function, {}, interval=interval, retries=retries)
        operations[f"{kind}.catalog"] = result
        if result.get("stop_batch"):
            report["batch_status"] = "stopped_rate_limited"
            return report
        if catalog is None or catalog.empty:
            continue

        try:
            sector_id, sector_name = _catalog_identity(source, catalog.iloc[0])
        except Exception as exc:
            operations[f"{kind}.identity"] = _failure(exc)
            continue
        operations[f"{kind}.identity"] = {
            "status": "observed",
            "sector_id": sector_id,
            "sector_name": sector_name,
            "mapping_quality": "name_only" if source == "ths" else "stable_id_candidate",
        }

        history_name = f"stock_board_{kind}_{'index_ths' if source == 'ths' else 'hist_em'}"
        history_function = getattr(ak, history_name, None)
        if history_function is not None:
            if source == "ths":
                kwargs = {"symbol": sector_name, "start_date": start.strftime("%Y%m%d"), "end_date": today.strftime("%Y%m%d")}
            else:
                kwargs = {"symbol": sector_id, "start_date": start.strftime("%Y%m%d"), "end_date": today.strftime("%Y%m%d"), "adjust": ""}
                if "period" in inspect.signature(history_function).parameters:
                    kwargs["period"] = "daily" if kind == "concept" else "日k"
            _, result = _call(history_function, kwargs, interval=interval, retries=retries)
            result["request"] = kwargs
            operations[f"{kind}.history"] = result
            if result.get("stop_batch"):
                report["batch_status"] = "stopped_rate_limited"
                return report

        if source == "em":
            members_function = getattr(ak, f"stock_board_{kind}_cons_em", None)
            if members_function is not None:
                _, result = _call(members_function, {"symbol": sector_id}, interval=interval, retries=retries)
                result["request"] = {"symbol": sector_id}
                operations[f"{kind}.members"] = result
                if result.get("stop_batch"):
                    report["batch_status"] = "stopped_rate_limited"
                    return report
            operations[f"{kind}.snapshot"] = {
                "status": "observed_in_catalog",
                "basis": catalog_name,
                "columns": operations[f"{kind}.catalog"].get("columns", []),
            }
        else:
            operations[f"{kind}.snapshot"] = {
                "status": "unsupported",
                "reason": "no verified same-basis all-sector THS snapshot API",
            }
    return report


def render_markdown(report: dict[str, Any]) -> str:
    successes = sum(
        item.get("status") in ("success", "observed", "observed_in_catalog")
        for item in report["operations"].values()
    )
    failures = sum(item.get("status") == "failed" for item in report["operations"].values())
    lines = [
        "# 数据源探测报告",
        "",
        f"探测时间：`{report['probed_at']}`；来源：`{report['source']}`；AkShare：`{report['akshare_version']}`。",
        f"串行请求，间隔 {report['policy']['interval_seconds']} 秒，每项最多 {report['policy']['max_retries']} 次。成功/已观察 {successes} 项，失败 {failures} 项。",
        "",
        "真实请求失败会原样记为失败；本报告不以 fixture 或本地签名代替网络成功。样本最多保留两行，仅用于核对字段与单位。",
        "",
        "## 结果",
        "",
    ]
    for name, item in report["operations"].items():
        lines.extend((f"### {name}", "", f"状态：`{item.get('status', 'unknown')}`。", "", "```json"))
        lines.append(json.dumps(item, ensure_ascii=False, indent=2))
        lines.extend(("```", ""))
    lines.extend((
        "## 判定边界",
        "",
        "THS 历史接口以板块名称查询。一次目录和历史样本成功只能证明该名称在本次探测时可查询，不能证明代码与名称的历史稳定映射；在另有证据前维持 `name_only` 并禁止不可靠历史合并。EM 代码仅标为稳定 ID 候选，需结合多次探测及来源文档确认。",
        "",
        "只有目录、历史字段、涨跌幅单位、收盘状态和 ID 映射均获得证据后，才可认定对应真实数据链路通过 P0。",
        "",
    ))
    return "\n".join(lines)


def probe(source: str, *, report_path: str | Path | None = None) -> dict[str, Any]:
    report = run_probe(source)
    markdown = render_markdown(report)
    reports_dir = Path("reports")
    path = Path(report_path) if report_path is not None else reports_dir / f"provider_probe_{source}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(markdown, encoding="utf-8")
    if report_path is None:
        sections = [
            candidate.read_text(encoding="utf-8")
            for candidate in (reports_dir / "provider_probe_ths.md", reports_dir / "provider_probe_em.md")
            if candidate.exists()
        ]
        (reports_dir / "provider_probe.md").write_text("\n\n---\n\n".join(sections), encoding="utf-8")
    print(markdown)
    return report
