"""Bounded, evidence-producing P0 probe for easy-tdx sector daily bars.

The probe deliberately does not infer closing finality, historical-universe
completeness, or volume/amount units.  It records enough raw evidence to verify
those claims separately.
"""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import math
import platform
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

from easy_tdx import Adjust, BoardType, MacClient, Period


SHANGHAI = ZoneInfo("Asia/Shanghai")
BOARD_TYPES = {"HY": BoardType.HY, "GN": BoardType.GN}
PRICE_COLUMNS = ("open", "high", "low", "close")


def _json_value(value: Any) -> Any:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    try:
        if value != value or value in (float("inf"), float("-inf")):
            return None
    except (TypeError, ValueError):
        pass
    if hasattr(value, "item"):
        return value.item()
    return value


def frame_records(frame: Any) -> list[dict[str, Any]]:
    if frame is None:
        return []
    if hasattr(frame, "to_dict"):
        return [
            {str(key): _json_value(value) for key, value in row.items()}
            for row in frame.to_dict(orient="records")
        ]
    return [
        {str(key): _json_value(value) for key, value in dict(row).items()}
        for row in frame
    ]


def _finite_pos(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) and parsed > 0 else None


def _is_connection_error(exc: Exception) -> bool:
    if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
        return True
    cls_names = {cls.__name__.lower() for cls in type(exc).__mro__}
    if any("connection" in name or "timeout" in name for name in cls_names):
        return True
    msg = str(exc).lower()
    return any(
        marker in msg
        for marker in ("disconnect", "connection", "broken pipe", "reset by peer", "timed out", "closed")
    )


def _close_quietly(client: Any) -> None:
    for method in ("close", "disconnect"):
        fn = getattr(client, method, None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass
            return


def _try_merge_incremental_bars(
    base_path: Path,
    inc_records: list[dict[str, Any]],
    *,
    bars: int,
    overlap_tolerance: float = 1e-4,
) -> list[dict[str, Any]] | None:
    """Merge incremental bars onto a confirmed close base file after overlap validation."""
    if not inc_records or not base_path.is_file():
        return None
    try:
        base_records = json.loads(base_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(base_records, list) or len(base_records) < 2:
        return None

    base_by_date: dict[str, dict[str, Any]] = {}
    for row in base_records:
        day = str(row.get("datetime", ""))[:10]
        if day:
            base_by_date[day] = row
    inc_by_date: dict[str, dict[str, Any]] = {}
    for row in inc_records:
        day = str(row.get("datetime", ""))[:10]
        if day:
            inc_by_date[day] = row

    if not base_by_date or not inc_by_date:
        return None

    overlap_dates = sorted(set(base_by_date) & set(inc_by_date))
    if not overlap_dates:
        return None

    max_inc_date = max(inc_by_date)
    prior_overlaps = [day for day in overlap_dates if day < max_inc_date]
    check_dates = prior_overlaps if prior_overlaps else [overlap_dates[-1]]

    for day in check_dates:
        base_close = _finite_pos(base_by_date[day].get("close"))
        inc_close = _finite_pos(inc_by_date[day].get("close"))
        if base_close is None or inc_close is None:
            return None
        if abs(inc_close - base_close) / base_close > overlap_tolerance:
            return None

    merged = dict(base_by_date)
    merged.update(inc_by_date)
    ordered = [merged[day] for day in sorted(merged)[-bars:]]
    return ordered


def inspect_bars(records: list[dict[str, Any]]) -> dict[str, Any]:
    dates = [str(row.get("datetime", ""))[:10] for row in records]
    duplicate_dates = sorted({day for day in dates if day and dates.count(day) > 1})
    missing_price_rows = 0
    invalid_ohlc_rows = 0
    nonfinite_fields: list[dict[str, Any]] = []
    for index, row in enumerate(records):
        prices = {key: row.get(key) for key in PRICE_COLUMNS}
        if any(value is None for value in prices.values()):
            missing_price_rows += 1
            continue
        try:
            numeric = {key: float(value) for key, value in prices.items()}
        except (TypeError, ValueError):
            invalid_ohlc_rows += 1
            continue
        for key in (*PRICE_COLUMNS, "vol", "amount", "float_shares"):
            value = row.get(key)
            try:
                if value is not None and not math.isfinite(float(value)):
                    nonfinite_fields.append({"row": index, "field": key})
            except (TypeError, ValueError):
                nonfinite_fields.append({"row": index, "field": key})
        if (
            any(value <= 0 for value in numeric.values())
            or numeric["high"] < numeric["low"]
            or not numeric["low"] <= numeric["open"] <= numeric["high"]
            or not numeric["low"] <= numeric["close"] <= numeric["high"]
        ):
            invalid_ohlc_rows += 1
    return {
        "row_count": len(records),
        "first_date": min(dates) if dates else None,
        "last_date": max(dates) if dates else None,
        "duplicate_dates": duplicate_dates,
        "missing_price_rows": missing_price_rows,
        "invalid_ohlc_rows": invalid_ohlc_rows,
        "nonfinite_fields": nonfinite_fields,
        "columns": sorted({key for row in records for key in row}),
    }


def write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def _default_client_factory() -> Any:
    client = MacClient.from_best_host()
    client.connect()
    return client


def probe(
    output_dir: Path,
    board_types: Iterable[str],
    *,
    bars: int = 65,
    catalog_count: int = 2000,
    limit: int | None = None,
    retries: int = 2,
    base_raw_dir: Path | None = None,
    incremental_bars: int = 2,
    overlap_tolerance: float = 1e-4,
    client: Any = None,
    client_factory: Callable[[], Any] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    started = datetime.now(SHANGHAI)
    output_dir.mkdir(parents=True, exist_ok=True)
    raw_dir = output_dir / "raw"
    raw_dir.mkdir(exist_ok=True)
    owns_client = client is None
    factory = client_factory or _default_client_factory
    active_client = client if client is not None else factory()
    use_incremental_base = (
        base_raw_dir is not None
        and Path(base_raw_dir).is_dir()
        and 1 <= incremental_bars < bars
    )
    resolved_base_dir = Path(base_raw_dir) if use_incremental_base else None

    summary: dict[str, Any] = {
        "started_at": started.isoformat(),
        "finished_at": None,
        "easy_tdx_version": importlib.metadata.version("easy-tdx"),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "server": {
            "host": getattr(active_client, "_host", None),
            "port": getattr(active_client, "_port", None),
        },
        "parameters": {
            "board_types": list(board_types),
            "bars": bars,
            "catalog_count": catalog_count,
            "limit": limit,
            "retries": retries,
            "base_raw_dir": str(resolved_base_dir) if resolved_base_dir is not None else None,
            "incremental_bars": incremental_bars if resolved_base_dir is not None else None,
        },
        "claims_not_verified": [
            "daily bar closing finality",
            "historical point-in-time universe completeness",
            "volume and amount units",
            "independent-market-data agreement",
        ],
        "types": {},
    }

    def _fetch_kline(market: int, code: str, count: int) -> list[dict[str, Any]]:
        nonlocal active_client
        last_exc: Exception | None = None
        for attempt in range(1, max(1, retries) + 1):
            try:
                frame = active_client.get_stock_kline(
                    market, code, period=Period.DAILY, count=count, adjust=Adjust.NONE
                )
                return frame_records(frame)
            except Exception as exc:
                last_exc = exc
                if attempt < max(1, retries):
                    if owns_client and _is_connection_error(exc):
                        try:
                            _close_quietly(active_client)
                            active_client = factory()
                        except Exception:
                            pass
                    sleep_fn(min(attempt, 2))
        assert last_exc is not None
        raise last_exc

    try:
        for type_name in summary["parameters"]["board_types"]:
            catalog_started = time.perf_counter()
            catalog = None
            last_cat_exc: Exception | None = None
            for attempt in range(1, max(1, retries) + 1):
                try:
                    catalog = active_client.get_board_list(
                        BOARD_TYPES[type_name], count=catalog_count
                    )
                    break
                except Exception as exc:
                    last_cat_exc = exc
                    if attempt < max(1, retries):
                        if owns_client and _is_connection_error(exc):
                            try:
                                _close_quietly(active_client)
                                active_client = factory()
                            except Exception:
                                pass
                        sleep_fn(min(attempt, 2))
            if catalog is None:
                assert last_cat_exc is not None
                raise last_cat_exc

            catalog_elapsed = time.perf_counter() - catalog_started
            catalog_records = frame_records(catalog)
            write_json(raw_dir / f"catalog_{type_name}.json", catalog_records)
            codes = [str(row.get("code")) for row in catalog_records if row.get("code") is not None]
            duplicate_codes = sorted({code for code in codes if codes.count(code) > 1})
            selected = catalog_records[:limit] if limit is not None else catalog_records
            results: list[dict[str, Any]] = []
            incremental_reused = 0
            full_fetched = 0

            for row in selected:
                code = str(row.get("code", ""))
                market = int(row.get("market", 1))
                item: dict[str, Any] = {
                    "code": code,
                    "name": str(row.get("name", "")),
                    "market": market,
                    "success": False,
                    "attempts": 0,
                    "incremental": False,
                }
                request_started = time.perf_counter()
                base_bar_path = (
                    resolved_base_dir / f"bars_{type_name}_{code}.json"
                    if resolved_base_dir is not None
                    else None
                )
                try:
                    records: list[dict[str, Any]] | None = None
                    if base_bar_path is not None and base_bar_path.is_file():
                        inc_records = _fetch_kline(market, code, incremental_bars)
                        merged = _try_merge_incremental_bars(
                            base_bar_path,
                            inc_records,
                            bars=bars,
                            overlap_tolerance=overlap_tolerance,
                        )
                        if merged is not None:
                            records = merged
                            item["incremental"] = True
                            incremental_reused += 1
                    if records is None:
                        records = _fetch_kline(market, code, bars)
                        full_fetched += 1

                    item["attempts"] = 1
                    write_json(raw_dir / f"bars_{type_name}_{code}.json", records)
                    item.update(inspect_bars(records))
                    item["success"] = bool(records)
                    if not records:
                        item["error"] = "empty response"
                except Exception as exc:  # Every failed board must remain attributable.
                    item["attempts"] = max(1, retries)
                    item["error"] = f"{type(exc).__name__}: {exc}"

                item["elapsed_seconds"] = round(time.perf_counter() - request_started, 6)
                results.append(item)

            write_json(raw_dir / f"results_{type_name}.json", results)
            successful = [item for item in results if item["success"]]
            summary["types"][type_name] = {
                "catalog_count": len(catalog_records),
                "catalog_elapsed_seconds": round(catalog_elapsed, 6),
                "catalog_columns": sorted({key for row in catalog_records for key in row}),
                "duplicate_codes": duplicate_codes,
                "requested": len(results),
                "successful": len(successful),
                "failed": len(results) - len(successful),
                "coverage": len(successful) / len(results) if results else None,
                "incremental_reused": incremental_reused,
                "full_fetched": full_fetched,
                "failures": [
                    {key: item.get(key) for key in ("code", "name", "attempts", "error")}
                    for item in results
                    if not item["success"]
                ],
                "bars_with_duplicate_dates": sum(bool(item.get("duplicate_dates")) for item in successful),
                "bars_with_invalid_ohlc": sum(bool(item.get("invalid_ohlc_rows")) for item in successful),
                "bars_with_missing_prices": sum(bool(item.get("missing_price_rows")) for item in successful),
            }
    finally:
        if owns_client:
            _close_quietly(active_client)
        summary["finished_at"] = datetime.now(SHANGHAI).isoformat()
        write_json(output_dir / "summary.json", summary)
    return summary


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="easy-tdx P0 sector data validity probe")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--type", choices=["HY", "GN", "ALL"], default="ALL")
    parser.add_argument("--bars", type=int, default=65)
    parser.add_argument("--catalog-count", type=int, default=2000)
    parser.add_argument("--limit", type=int, help="bounded smoke test; omitted means full catalog")
    parser.add_argument("--retries", type=int, default=2)
    parser.add_argument("--base-raw-dir", type=Path, help="optional confirmed close raw dir for incremental splice")
    parser.add_argument("--incremental-bars", type=int, default=2)
    args = parser.parse_args(argv)
    if args.bars < 2 or args.catalog_count < 1 or args.retries < 1:
        parser.error("bars >= 2, catalog-count >= 1 and retries >= 1 are required")
    if args.limit is not None and args.limit < 1:
        parser.error("limit must be positive")
    types = ("HY", "GN") if args.type == "ALL" else (args.type,)
    result = probe(
        args.output,
        types,
        bars=args.bars,
        catalog_count=args.catalog_count,
        limit=args.limit,
        retries=args.retries,
        base_raw_dir=args.base_raw_dir,
        incremental_bars=args.incremental_bars,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
