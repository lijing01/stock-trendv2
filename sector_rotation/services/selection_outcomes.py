"""M3-A future-return labels for frozen close selection snapshots."""

from __future__ import annotations

from datetime import date, datetime
import json
import math
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .hotspots import load_benchmark_csv


DEFAULT_HORIZONS = (1, 3, 5, 10)


def _positive(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _same_float(left: Any, right: Any) -> bool:
    if left is None or right is None:
        return left is None and right is None
    return math.isclose(float(left), float(right), rel_tol=1e-12, abs_tol=1e-12)


def _changed(previous: Mapping[str, Any] | None, current: Mapping[str, Any]) -> bool:
    if previous is None:
        return True
    if any(previous.get(key) != current.get(key) for key in (
        "target_date", "status", "reason", "price_summary"
    )):
        return True
    return any(not _same_float(previous.get(key), current.get(key)) for key in (
        "return_pct", "mfe_pct", "mae_pct", "benchmark_pct"
    ))


def _target(signal_date: date, horizon: int, calendar: Sequence[date]) -> date | None:
    try:
        index = calendar.index(signal_date) + horizon
    except ValueError:
        return None
    return calendar[index] if index < len(calendar) else None


def _empty_label(target_date: date | None, status: str, reason: str | None = None) -> dict[str, Any]:
    return {
        "target_date": target_date,
        "status": status,
        "return_pct": None,
        "mfe_pct": None,
        "mae_pct": None,
        "benchmark_pct": None,
        "reason": reason,
        "price_summary": None,
    }


def _compute_label(
    *,
    signal_date: date,
    target_date: date | None,
    as_of: date,
    window_days: Sequence[date],
    bars: Mapping[date, Mapping[str, Any]],
    benchmark: Mapping[date, float],
) -> dict[str, Any]:
    if target_date is None or target_date > as_of:
        return _empty_label(target_date, "pending")
    start, end = bars.get(signal_date), bars.get(target_date)
    if start is None:
        return _empty_label(target_date, "missing_start", "信号日缺少最终行情")
    if end is None:
        return _empty_label(target_date, "missing_end", "到期日缺少最终行情")
    if end.get("status") == "delisted":
        return _empty_label(target_date, "delisted", "到期日数据源明确标记退市")
    if bool(end.get("is_suspended")):
        return _empty_label(target_date, "suspended_end", "到期日停牌")
    start_close, end_close = _positive(start.get("qfq_close")), _positive(end.get("qfq_close"))
    if start_close is None:
        return _empty_label(target_date, "missing_adjustment", "信号日缺少前复权收盘价")
    if end_close is None:
        return _empty_label(target_date, "missing_adjustment", "到期日缺少前复权收盘价")

    window = [bars.get(day) for day in window_days]
    highs = [_positive(bar.get("qfq_high")) if bar else None for bar in window]
    lows = [_positive(bar.get("qfq_low")) if bar else None for bar in window]
    complete = bool(window) and all(value is not None for value in highs + lows)
    benchmark_start, benchmark_end = _positive(benchmark.get(signal_date)), _positive(benchmark.get(target_date))
    scale = 100.0
    return {
        "target_date": target_date,
        "status": "valid",
        "return_pct": (end_close / start_close - 1.0) * scale,
        "mfe_pct": (max(highs) / start_close - 1.0) * scale if complete else None,
        "mae_pct": (min(lows) / start_close - 1.0) * scale if complete else None,
        "benchmark_pct": (
            (benchmark_end / benchmark_start - 1.0) * scale
            if benchmark_start is not None and benchmark_end is not None else None
        ),
        "reason": None if complete else "窗口前复权高低价不完整，MFE/MAE 留空",
        "price_summary": json.dumps({
            "signal_qfq_close": start_close,
            "target_qfq_close": end_close,
            "window_days": len(window_days),
            "range_complete": complete,
        }, ensure_ascii=False, sort_keys=True),
    }


def update_outcomes(
    db: Any,
    *,
    source: str,
    as_of: date,
    known_at: datetime,
    benchmark_path: Path,
    trading_days: list[date],
    horizons: Iterable[int] = DEFAULT_HORIZONS,
) -> dict[str, Any]:
    """Refresh labels for primary published snapshots, appending changed versions.

    Percentage fields use percentage points, so ``5.0`` represents five percent.
    """
    if known_at.tzinfo is None:
        raise ValueError("known_at 必须包含时区")
    calendar = sorted(set(trading_days))
    horizon_values = tuple(sorted(set(int(value) for value in horizons)))
    if not horizon_values or any(value < 1 for value in horizon_values):
        raise ValueError("horizons 必须包含正整数")

    horizon_rows = ",".join("(?)" for _ in horizon_values)
    candidates = db.execute(
        f"""WITH requested(horizon) AS (VALUES {horizon_rows})
            SELECT r.run_id, r.trade_date, s.stock_code, h.horizon,
                   o.target_date, o.status, o.return_pct, o.mfe_pct, o.mae_pct,
                   o.benchmark_pct, o.reason, CAST(o.price_summary AS VARCHAR),
                   o.label_version
            FROM selection_run r
            JOIN selection_snapshot s USING (run_id)
            CROSS JOIN requested h
            LEFT JOIN selection_outcome_latest o
              ON o.run_id=r.run_id AND o.stock_code=s.stock_code
             AND o.horizon=h.horizon
            WHERE r.source=? AND r.status='published' AND r.is_primary IS TRUE
              AND r.trade_date<=? AND s.tradable IS TRUE
              AND (o.run_id IS NULL OR o.status<>'valid'
                   OR o.mfe_pct IS NULL OR o.mae_pct IS NULL OR o.benchmark_pct IS NULL)
            ORDER BY r.trade_date, r.run_id, s.stock_code, h.horizon""",
        [*horizon_values, source, as_of],
    ).fetchall()
    run_dates = {str(row[0]): row[1] for row in candidates}
    latest: dict[tuple[str, str, int], dict[str, Any]] = {}
    for row in candidates:
        if row[12] is None:
            continue
        latest[(str(row[0]), str(row[2]), int(row[3]))] = {
            "target_date": row[4], "status": row[5], "return_pct": row[6],
            "mfe_pct": row[7], "mae_pct": row[8], "benchmark_pct": row[9],
            "reason": row[10], "price_summary": row[11], "label_version": int(row[12]),
        }

    benchmark: dict[date, float] = {}
    if candidates and benchmark_path.is_file():
        for bar in load_benchmark_csv(benchmark_path, known_at=known_at):
            close = _positive(bar.close)
            if close is not None:
                benchmark[bar.trade_date] = close

    targets: dict[tuple[str, int], date | None] = {}
    windows: dict[tuple[str, int], list[date]] = {}
    required_dates = set(run_dates.values())
    active_run_horizons = {(str(row[0]), int(row[3])) for row in candidates}
    for run_id, horizon in active_run_horizons:
        signal_date = run_dates[run_id]
        target_date = _target(signal_date, horizon, calendar)
        targets[(run_id, horizon)] = target_date
        if target_date is not None:
            signal_index = calendar.index(signal_date)
            window = calendar[signal_index + 1:signal_index + horizon + 1]
            windows[(run_id, horizon)] = window
            required_dates.update(day for day in window if day <= as_of)

    codes = sorted({str(row[2]) for row in candidates})
    bars_by_code: dict[str, dict[date, dict[str, Any]]] = {}
    dates = sorted(required_dates)
    if codes and dates:
        code_marks, date_marks = ",".join("?" for _ in codes), ",".join("?" for _ in dates)
        rows = db.execute(
            f"""SELECT stock_code, trade_date, qfq_close, qfq_high, qfq_low, is_suspended, status
                FROM stock_daily WHERE source=? AND stock_code IN ({code_marks})
                  AND trade_date IN ({date_marks}) AND status IN ('final', 'delisted')
                  AND available_at IS NOT NULL AND available_at<=?""",
            [source, *codes, *dates, known_at],
        ).fetchall()
        for code, day, close, high, low, suspended, status in rows:
            bars_by_code.setdefault(str(code), {})[day] = {
                "qfq_close": close, "qfq_high": high, "qfq_low": low,
                "is_suspended": suspended, "status": status,
            }

    inserts: list[list[Any]] = []
    status_counts: dict[str, int] = {}
    for candidate in candidates:
        run_id, signal_date, stock_code, horizon = (
            str(candidate[0]), candidate[1], str(candidate[2]), int(candidate[3])
        )
        label = _compute_label(
            signal_date=signal_date, target_date=targets[(run_id, horizon)],
            as_of=as_of, window_days=windows.get((run_id, horizon), []),
            bars=bars_by_code.get(stock_code, {}), benchmark=benchmark,
        )
        key = (run_id, stock_code, horizon)
        old = latest.get(key)
        if old is not None and old["status"] == "valid":
            # A mature return is immutable. A later complete range may fill the
            # optional MFE/MAE fields without changing its return or benchmark.
            if label["status"] != "valid":
                continue
            filled = dict(old)
            for field in ("mfe_pct", "mae_pct", "benchmark_pct"):
                if filled[field] is None and label[field] is not None:
                    filled[field] = label[field]
                    if field == "mfe_pct":
                        filled["reason"] = label["reason"]
                        filled["price_summary"] = label["price_summary"]
            label = filled
        status_counts[label["status"]] = status_counts.get(label["status"], 0) + 1
        if not _changed(old, label):
            continue
        version = 1 if old is None else old["label_version"] + 1
        inserts.append([
            run_id, stock_code, horizon, label["target_date"], label["status"],
            label["return_pct"], label["mfe_pct"], label["mae_pct"],
            label["benchmark_pct"], label["reason"], label["price_summary"],
            version, known_at,
        ])
    if inserts:
        import pandas as pd

        columns = (
            "run_id", "stock_code", "horizon", "target_date", "status",
            "return_pct", "mfe_pct", "mae_pct", "benchmark_pct", "reason",
            "price_summary", "label_version", "computed_at",
        )
        frame = pd.DataFrame(inserts, columns=columns)
        db.register("_selection_outcome_batch", frame)
        try:
            db.execute("BEGIN")
            db.execute(
                """INSERT INTO selection_outcome
                   SELECT run_id, stock_code, horizon, target_date, status,
                          return_pct, mfe_pct, mae_pct, benchmark_pct, reason,
                          price_summary::JSON, label_version, computed_at
                   FROM _selection_outcome_batch"""
            )
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise
        finally:
            db.unregister("_selection_outcome_batch")
    active_stocks = {(str(row[0]), str(row[2])) for row in candidates}
    return {
        "run_count": len(run_dates), "stock_count": len(active_stocks),
        "label_count": sum(status_counts.values()), "inserted_count": len(inserts),
        "status_counts": status_counts,
    }
