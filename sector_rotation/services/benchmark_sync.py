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


CORE_INDICES: tuple[tuple[int, str, str], ...] = (
    (1, "000001", "上证指数"),
    (1, "000300", "沪深300"),
    (0, "399001", "深证成指"),
    (0, "399106", "深证综指"),
    (1, "880003", "通达信全A"),
)


def _finite_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def normalize_index_kline_rows(
    records: Sequence[Mapping[str, Any]],
    *,
    source: str,
    index_code: str,
    index_name: str,
    market: int,
    now: datetime | None = None,
    allow_intraday: bool = False,
) -> list[dict[str, Any]]:
    """Normalize raw index K-line records into PIT-compliant index_daily DB rows."""
    current = _shanghai(now)
    by_date: dict[date, Mapping[str, Any]] = {}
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
        by_date[day] = row

    rows: list[dict[str, Any]] = []
    prev_close: float | None = None
    for day in sorted(by_date):
        raw = by_date[day]
        close_val = _finite_positive(raw.get("close"))
        assert close_val is not None
        open_val = _finite_positive(raw.get("open"))
        high_val = _finite_positive(raw.get("high"))
        low_val = _finite_positive(raw.get("low"))
        vol_val = _finite_float(raw.get("vol") if "vol" in raw else raw.get("volume"))
        amt_val = _finite_float(raw.get("amount"))
        pct_val = (
            (close_val / prev_close - 1.0) * 100.0
            if prev_close is not None and prev_close > 0
            else None
        )
        final = is_final_date(day, current)
        avail = datetime(day.year, day.month, day.day, 16, 0, tzinfo=SHANGHAI) if final else current
        rows.append({
            "source": source,
            "index_code": str(index_code),
            "trade_date": day,
            "index_name": str(index_name),
            "market": int(market),
            "open": open_val,
            "high": high_val,
            "low": low_val,
            "close": close_val,
            "pct_change": pct_val,
            "volume": vol_val,
            "amount": amt_val if amt_val is not None and amt_val >= 0 else None,
            "fetched_at": current,
            "available_at": avail,
            "status": "final" if final else "incomplete",
        })
        prev_close = close_val
    return rows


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


def sync_core_indices(
    output_path: Path,
    *,
    db_path: Path | None = None,
    repo: Any = None,
    code: str = "000300",
    market: int = 1,
    bars: int = 120,
    now: datetime | None = None,
    allow_intraday: bool = False,
    client: Any = None,
    client_factory: Callable[[], Any] = _default_tdx_client_factory,
    source: str = "tdx",
) -> dict[str, Any]:
    """Fetch all 5 core TDX indices in one session, persist to DuckDB index_daily, and export benchmark CSV."""
    if bars < 1:
        raise ValueError("bars 必须为正整数")
    current = _shanghai(now)
    targets: list[tuple[int, str, str]] = list(CORE_INDICES)
    if not any(c == code for _, c, _ in targets):
        targets.append((market, code, f"指数{code}"))

    owns_client = client is None
    active_client = client if client is not None else client_factory()
    raw_by_code: dict[str, list[dict[str, Any]]] = {}
    try:
        period_arg = _period_daily_arg()
        none_arg = _adjust_none_arg()
        for idx_market, idx_code, _idx_name in targets:
            raw = active_client.get_stock_kline(
                idx_market,
                idx_code,
                period=period_arg,
                count=bars,
                adjust=none_arg,
            )
            raw_by_code[idx_code] = _records_from_table(raw)
    finally:
        if owns_client and hasattr(active_client, "disconnect"):
            try:
                active_client.disconnect()
            except Exception:
                pass

    bench_records = raw_by_code.get(code, [])
    bench_rows = normalize_benchmark_records(bench_records, now=current, allow_intraday=allow_intraday)
    if not bench_rows:
        raise ValueError(f"未获取到基准指数 {code}（market={market}）的有效已收盘日线数据")

    resolved_output = Path(output_path)
    _atomic_write_csv(resolved_output, bench_rows)

    db_rows: list[dict[str, Any]] = []
    indices_meta: dict[str, dict[str, Any]] = {}
    for idx_market, idx_code, idx_name in targets:
        norm = normalize_index_kline_rows(
            raw_by_code.get(idx_code, []),
            source=source,
            index_code=idx_code,
            index_name=idx_name,
            market=idx_market,
            now=current,
            allow_intraday=allow_intraday,
        )
        db_rows.extend(norm)
        if norm:
            last = norm[-1]
            indices_meta[idx_code] = {
                "name": idx_name,
                "market": idx_market,
                "rows": len(norm),
                "first_date": norm[0]["trade_date"].isoformat(),
                "last_date": last["trade_date"].isoformat(),
                "last_close": float(last["close"]),
                "last_amount": float(last["amount"]) if last["amount"] is not None else None,
            }

    index_rows_written = 0
    if db_rows and (repo is not None or db_path is not None):
        if repo is not None:
            index_rows_written = repo.upsert_index_daily(db_rows)
        else:
            from ..storage.repository import SectorRepository

            resolved_db = Path(db_path)  # type: ignore[arg-type]
            resolved_db.parent.mkdir(parents=True, exist_ok=True)
            local_repo = SectorRepository(resolved_db, read_only=False)
            try:
                index_rows_written = local_repo.upsert_index_daily(db_rows)
            finally:
                local_repo.close()

    return {
        "code": code,
        "market": market,
        "output": str(resolved_output),
        "rows_written": len(bench_rows),
        "first_date": bench_rows[0]["trade_date"],
        "last_date": bench_rows[-1]["trade_date"],
        "last_close": float(bench_rows[-1]["close"]),
        "index_rows_written": index_rows_written,
        "indices": indices_meta,
    }
