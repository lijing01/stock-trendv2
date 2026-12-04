"""Capture and validate independent intraday sector snapshot batches."""

from __future__ import annotations

import math
import uuid
from datetime import date, datetime, time, timedelta
from typing import Iterable

from .calendar import SHANGHAI


MORNING = (time(9, 30), time(11, 30))
AFTERNOON = (time(13, 0), time(15, 0))


def is_trading_time(value: datetime, trading_days: Iterable[date]) -> bool:
    """Return whether *value* is inside an A-share continuous trading session."""
    if value.tzinfo is None:
        raise ValueError("时间必须包含时区")
    local = value.astimezone(SHANGHAI)
    clock = local.time().replace(tzinfo=None)
    return local.date() in set(trading_days) and (
        MORNING[0] <= clock <= MORNING[1] or AFTERNOON[0] <= clock <= AFTERNOON[1]
    )


def capture_snapshot(
    repo,
    provider,
    sector_type: str,
    trading_days: Iterable[date],
    *,
    now: datetime | None = None,
    coverage_threshold: float = 0.95,
) -> dict:
    """Fetch one atomic snapshot batch and persist its evidence.

    The provider call is intentionally injectable.  This keeps P2 independently
    testable while live TDX semantics remain gated by P0.  A failed upstream call
    still produces a batch record, but never overwrites daily history.
    """
    if not 0 < coverage_threshold <= 1:
        raise ValueError("coverage_threshold 必须在 (0, 1] 范围内")
    if now is not None and now.tzinfo is None:
        raise ValueError("now 必须包含时区")
    started = (now or datetime.now(SHANGHAI)).astimezone(SHANGHAI)
    days = set(trading_days)
    if not is_trading_time(started, days):
        raise ValueError("盘中快照只能在交易日交易时段采集")

    batch_id = uuid.uuid4().hex
    failures: list[str] = []
    rows = []
    expected = 0
    stop_batch = False
    try:
        sectors = provider.list_sectors(sector_type)
        expected = len(sectors)
        if not sectors:
            raise RuntimeError("板块目录为空")
        catalog = {item.sector_id: item for item in sectors}
        if len(catalog) != expected:
            raise ValueError("板块目录包含重复 ID")
        snapshots = provider.fetch_snapshot(sector_type)
        seen = set()
        for item in snapshots:
            if (item.source, item.sector_type) != (provider.source, sector_type):
                failures.append(f"{item.sector_id}: 来源或板块类型不匹配")
                continue
            if item.sector_id not in catalog:
                failures.append(f"{item.sector_id}: 不在当前板块目录")
                continue
            if item.sector_id in seen:
                failures.append(f"{item.sector_id}: 重复快照")
                continue
            seen.add(item.sector_id)
            try:
                pct = float(item.pct_change)
            except (TypeError, ValueError):
                pct = None
            if pct is None or not math.isfinite(pct):
                failures.append(f"{item.sector_id}: 涨跌幅无效")
                continue
            amount = None
            if item.amount is not None:
                try:
                    amount = float(item.amount)
                except (TypeError, ValueError):
                    failures.append(f"{item.sector_id}: 成交额无效")
                    continue
                if not math.isfinite(amount) or amount < 0:
                    failures.append(f"{item.sector_id}: 成交额无效")
                    continue
            if item.trade_date != started.date():
                failures.append(f"{item.sector_id}: 交易日期与批次不一致")
                continue
            if item.fetched_at.tzinfo is None or (item.quote_at and item.quote_at.tzinfo is None):
                failures.append(f"{item.sector_id}: 时间缺少时区")
                continue
            fetched_at = item.fetched_at.astimezone(SHANGHAI)
            quote_at = item.quote_at.astimezone(SHANGHAI) if item.quote_at else None
            if fetched_at.date() != started.date() or (quote_at and quote_at.date() != started.date()):
                failures.append(f"{item.sector_id}: 快照日期与批次不一致")
                continue
            rows.append((
                provider.source, sector_type, batch_id, item.sector_id,
                item.sector_name, started.date(), quote_at, fetched_at,
                pct, amount,
                "realtime" if item.status == "realtime" else "incomplete",
            ))
    except Exception as exc:
        failures.append(f"{type(exc).__name__}: {exc}")
        stop_batch = bool(getattr(exc, "stop_batch", False))

    valid = sum(row[-1] == "realtime" for row in rows)
    missing = max(expected - valid, 0)
    failed_count = max(missing, len(failures))
    complete = valid >= expected * coverage_threshold if expected else False
    status = "complete" if complete and not failures else ("failed" if not valid else "incomplete")
    finished = datetime.now(SHANGHAI) if now is None else started

    db = repo.db
    db.execute("BEGIN TRANSACTION")
    try:
        if rows:
            db.executemany(
                "INSERT INTO sector_snapshot VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                rows,
            )
        db.execute(
            "INSERT INTO snapshot_batch VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [batch_id, provider.source, sector_type, started.date(), started,
             finished, expected, valid, failed_count, status,
             "; ".join(failures)[:4000]],
        )
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise

    return {
        "batch_id": batch_id,
        "trade_date": str(started.date()),
        "expected_count": expected,
        "valid_count": valid,
        "failed_count": failed_count,
        "status": status,
        "failures": failures,
        "stop_batch": stop_batch,
        "quote_time_available": any(row[6] is not None for row in rows),
    }


def snapshot_is_stale(fetched_at: datetime, as_of: datetime, stale_after: timedelta) -> bool:
    if stale_after.total_seconds() <= 0:
        raise ValueError("stale_after 必须为正数")
    if fetched_at.tzinfo is None or as_of.tzinfo is None:
        raise ValueError("时间必须包含时区")
    return as_of.astimezone(SHANGHAI) - fetched_at.astimezone(SHANGHAI) > stale_after
