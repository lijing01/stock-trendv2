"""Benchmark index daily bar exporter (e.g. CSI300 000300) into PIT-compliant CSV."""

from __future__ import annotations

import csv
from datetime import date, datetime
import math
import os
from pathlib import Path
import tempfile
from typing import Any, Callable, Mapping, Sequence

from .calendar import SHANGHAI, is_final_date
from .members_sync import (
    _adjust_none_arg,
    _default_tdx_client_factory,
    _period_daily_arg,
    _records_from_table,
    _shanghai,
)


def _finite_positive(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) and parsed > 0 else None


def normalize_benchmark_records(
    records: Sequence[Mapping[str, Any]],
    *,
    now: datetime | None = None,
    allow_intraday: bool = False,
) -> list[dict[str, str]]:
    """Normalize raw K-line rows into sorted PIT-safe (trade_date, close, available_at) rows."""
    current = _shanghai(now)
    by_date: dict[date, float] = {}
    for row in records:
        raw_dt = row.get("datetime") or row.get("trade_date") or row.get("date")
        if raw_dt is None:
            continue
        day = raw_dt.date() if isinstance(raw_dt, datetime) else date.fromisoformat(str(raw_dt)[:10])
        if day > current.date():
            continue
        if not allow_intraday and not is_final_date(day, current):
            continue
        close_val = _finite_positive(row.get("close"))
        if close_val is None:
            continue
        by_date[day] = close_val

    rows: list[dict[str, str]] = []
    for day in sorted(by_date):
        if is_final_date(day, current):
            avail = datetime(day.year, day.month, day.day, 16, 0, tzinfo=SHANGHAI)
        else:
            avail = current
        rows.append({
            "trade_date": day.isoformat(),
            "close": f"{by_date[day]:.6f}",
            "available_at": avail.isoformat(),
        })
    return rows


def _atomic_write_csv(output_path: Path, rows: Sequence[Mapping[str, str]]) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{output_path.name}.", dir=output_path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=["trade_date", "close", "available_at"])
            writer.writeheader()
            writer.writerows(rows)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, output_path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


def sync_benchmark_csv(
    output_path: Path,
    *,
    code: str = "000300",
    market: int = 1,
    bars: int = 120,
    now: datetime | None = None,
    allow_intraday: bool = False,
    client: Any = None,
    client_factory: Callable[[], Any] = _default_tdx_client_factory,
) -> dict[str, Any]:
    """Fetch benchmark daily bars via easy_tdx MacClient and atomically export CSV."""
    if bars < 1:
        raise ValueError("bars 必须为正整数")
    current = _shanghai(now)
    owns_client = client is None
    active_client = client if client is not None else client_factory()
    try:
        raw = active_client.get_stock_kline(
            market,
            code,
            period=_period_daily_arg(),
            count=bars,
            adjust=_adjust_none_arg(),
        )
        records = _records_from_table(raw)
    finally:
        if owns_client and hasattr(active_client, "disconnect"):
            try:
                active_client.disconnect()
            except Exception:
                pass

    rows = normalize_benchmark_records(records, now=current, allow_intraday=allow_intraday)
    if not rows:
        raise ValueError(f"未获取到基准指数 {code}（market={market}）的有效已收盘日线数据")

    resolved_output = Path(output_path)
    _atomic_write_csv(resolved_output, rows)
    return {
        "code": code,
        "market": market,
        "output": str(resolved_output),
        "rows_written": len(rows),
        "first_date": rows[0]["trade_date"],
        "last_date": rows[-1]["trade_date"],
        "last_close": float(rows[-1]["close"]),
    }
