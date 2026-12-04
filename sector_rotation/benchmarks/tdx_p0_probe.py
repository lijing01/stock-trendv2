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
from typing import Any, Iterable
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
    return [
        {str(key): _json_value(value) for key, value in row.items()}
        for row in frame.to_dict(orient="records")
    ]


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


def probe(
    output_dir: Path,
    board_types: Iterable[str],
    *,
    bars: int = 65,
    catalog_count: int = 2000,
    limit: int | None = None,
    retries: int = 2,
) -> dict[str, Any]:
    started = datetime.now(SHANGHAI)
    output_dir.mkdir(parents=True, exist_ok=True)
    raw_dir = output_dir / "raw"
    raw_dir.mkdir(exist_ok=True)
    client = MacClient.from_best_host()
    client.connect()
    summary: dict[str, Any] = {
        "started_at": started.isoformat(),
        "finished_at": None,
        "easy_tdx_version": importlib.metadata.version("easy-tdx"),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "server": {"host": client._host, "port": client._port},
        "parameters": {
            "board_types": list(board_types),
            "bars": bars,
            "catalog_count": catalog_count,
            "limit": limit,
            "retries": retries,
        },
        "claims_not_verified": [
            "daily bar closing finality",
            "historical point-in-time universe completeness",
            "volume and amount units",
            "independent-market-data agreement",
        ],
        "types": {},
    }
    try:
        for type_name in summary["parameters"]["board_types"]:
            catalog_started = time.perf_counter()
            catalog = client.get_board_list(BOARD_TYPES[type_name], count=catalog_count)
            catalog_elapsed = time.perf_counter() - catalog_started
            catalog_records = frame_records(catalog)
            write_json(raw_dir / f"catalog_{type_name}.json", catalog_records)
            codes = [str(row.get("code")) for row in catalog_records if row.get("code") is not None]
            duplicate_codes = sorted({code for code in codes if codes.count(code) > 1})
            selected = catalog_records[:limit] if limit is not None else catalog_records
            results: list[dict[str, Any]] = []
            for row in selected:
                code = str(row.get("code", ""))
                market = int(row.get("market", 1))
                item: dict[str, Any] = {
                    "code": code,
                    "name": str(row.get("name", "")),
                    "market": market,
                    "success": False,
                    "attempts": 0,
                }
                request_started = time.perf_counter()
                for attempt in range(1, retries + 1):
                    item["attempts"] = attempt
                    try:
                        frame = client.get_stock_kline(
                            market, code, period=Period.DAILY, count=bars, adjust=Adjust.NONE
                        )
                        records = frame_records(frame)
                        write_json(raw_dir / f"bars_{type_name}_{code}.json", records)
                        item.update(inspect_bars(records))
                        item["success"] = bool(records)
                        if not records:
                            item["error"] = "empty response"
                        break
                    except Exception as exc:  # Every failed board must remain attributable.
                        item["error"] = f"{type(exc).__name__}: {exc}"
                        if attempt < retries:
                            time.sleep(min(attempt, 2))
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
        client.close()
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
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
