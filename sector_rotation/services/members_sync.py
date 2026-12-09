"""Daily point-in-time sector members and stock daily bar collector (M1)."""

from __future__ import annotations

from datetime import date, datetime
import json
import math
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from ..config import Config
from .breadth import SectorBreadth, StockDailyBar, compute_sector_breadth, enrich_stock_bar
from .calendar import SHANGHAI, is_final_date
from .data_validation import validate_members_sync_result


SECTOR_TYPE_TO_BOARD = {"concept": "GN", "industry": "HY"}
BOARD_TO_SECTOR_TYPE = {"GN": "concept", "HY": "industry"}


def _shanghai(value: datetime | None) -> datetime:
    current = value or datetime.now(SHANGHAI)
    if current.tzinfo is None:
        return current.replace(tzinfo=SHANGHAI)
    return current.astimezone(SHANGHAI)


def _finite_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _records_from_table(data: Any) -> list[dict[str, Any]]:
    if data is None:
        return []
    if hasattr(data, "to_dict"):
        return data.to_dict(orient="records")
    if isinstance(data, list):
        return [dict(item) for item in data]
    return list(data)


def _infer_market(code: str, raw_market: Any = None) -> int:
    if raw_market is not None and str(raw_market) != "":
        try:
            market_int = int(raw_market)
            if market_int in (0, 1, 2):
                return market_int
        except (TypeError, ValueError):
            pass
    code_str = str(code).strip()
    if code_str.startswith(("6", "5", "9")):
        return 2 if code_str.startswith("920") else 1
    if code_str.startswith(("8", "4")):
        return 2
    return 0


def _normalize_member_records(
    records: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    dedup: dict[str, dict[str, Any]] = {}
    for row in records:
        raw_code = row.get("code") or row.get("stock_code") or row.get("symbol")
        if raw_code is None:
            continue
        code = str(raw_code).strip()
        if not code or code.lower() == "nan":
            continue
        if code in dedup:
            continue
        raw_name = row.get("name") or row.get("stock_name")
        name = None if raw_name is None or str(raw_name).lower() == "nan" else str(raw_name).strip()
        dedup[code] = {
            "stock_code": code,
            "stock_name": name,
            "market": _infer_market(code, row.get("market")),
        }
    return [dedup[key] for key in sorted(dedup)]


def _normalize_stock_kline(
    stock_code: str,
    stock_name: str | None,
    market: int,
    records: Sequence[Mapping[str, Any]],
    *,
    max_date: date,
) -> list[StockDailyBar]:
    by_date: dict[date, dict[str, Any]] = {}
    for row in records:
        raw_dt = row.get("datetime") or row.get("trade_date") or row.get("date")
        if raw_dt is None:
            continue
        day = raw_dt.date() if isinstance(raw_dt, datetime) else date.fromisoformat(str(raw_dt)[:10])
        if day > max_date:
            continue
        by_date[day] = dict(row)

    ordered_days = sorted(by_date)
    bars: list[StockDailyBar] = []
    prev_close_val: float | None = None
    for day in ordered_days:
        row = by_date[day]
        open_v = _finite_float(row.get("open"))
        high_v = _finite_float(row.get("high"))
        low_v = _finite_float(row.get("low"))
        close_v = _finite_float(row.get("close"))
        pre_close_v = _finite_float(row.get("pre_close"))
        if pre_close_v is None or pre_close_v <= 0:
            pre_close_v = prev_close_val
        vol_v = _finite_float(row.get("vol") if "vol" in row else row.get("volume"))
        amt_v = _finite_float(row.get("amount"))
        raw_pct = _finite_float(row.get("pct_change"))
        bar = enrich_stock_bar(
            StockDailyBar(
                stock_code=stock_code,
                trade_date=day,
                open=open_v,
                high=high_v,
                low=low_v,
                close=close_v,
                pre_close=pre_close_v,
                volume=vol_v,
                amount=amt_v,
                pct_change=raw_pct,
                stock_name=stock_name,
                market=market,
            )
        )
        bars.append(bar)
        if close_v is not None and close_v > 0:
            prev_close_val = close_v
    return bars


def _default_tdx_client_factory() -> Any:
    from easy_tdx import MacClient

    client = MacClient.from_best_host()
    client.connect()
    return client


def _board_type_arg(board_code: str) -> Any:
    try:
        from easy_tdx import BoardType

        return BoardType.GN if board_code == "GN" else BoardType.HY
    except ImportError:
        return board_code


def _period_daily_arg() -> Any:
    try:
        from easy_tdx import Period

        return Period.DAILY
    except ImportError:
        return "daily"


def _adjust_none_arg() -> Any:
    try:
        from easy_tdx import Adjust

        return Adjust.NONE
    except ImportError:
        return "none"


def sync_members_and_stocks(
    repo: Any,
    *,
    trade_date: date,
    trading_days: Sequence[date],
    client: Any = None,
    client_factory: Callable[[], Any] = _default_tdx_client_factory,
    source: str = "tdx",
    sector_types: Iterable[str] = ("concept", "industry"),
    bars: int = 80,
    now: datetime | None = None,
    raw_snapshot_dir: Path | None = None,
    allow_intraday_probe: bool = False,
    catalog_count: int = 2000,
    max_sectors: int | None = None,
    config: Config | None = None,
    skip_validation: bool = False,
) -> dict[str, Any]:
    """Capture daily PIT sector members (GN/HY), constituent stock bars, and sector breadth.

    Enforces post-close confirmation (16:00 Asia/Shanghai) unless
    allow_intraday_probe=True is explicitly requested.
    """
    started_at = _shanghai(now)
    if not allow_intraday_probe and not is_final_date(trade_date, started_at):
        raise ValueError(
            f"{trade_date.isoformat()} 在 {started_at.isoformat()} 尚未过 16:00 收盘确认时点，拒绝写入正式点时快照"
        )
    calendar = sorted(set(trading_days))
    if trade_date not in calendar:
        raise ValueError(f"{trade_date.isoformat()} 不在给定交易日历中")

    owns_client = client is None
    active_client = client if client is not None else client_factory()
    if raw_snapshot_dir is not None:
        raw_snapshot_dir.mkdir(parents=True, exist_ok=True)

    summary: dict[str, Any] = {
        "source": source,
        "trade_date": trade_date.isoformat(),
        "started_at": started_at.isoformat(),
        "finished_at": None,
        "pit_status": "pit_exact",
        "types": {},
        "stocks_requested": 0,
        "stocks_succeeded": 0,
        "stocks_failed": 0,
        "stock_bars_written": 0,
        "breadth_rows_written": 0,
        "failures": [],
    }

    cfg = config or Config()
    members_by_type_sector: dict[str, dict[str, list[str]]] = {}
    pending_member_rows_by_type: dict[str, list[dict[str, Any]]] = {}
    unique_stocks: dict[str, tuple[str | None, int]] = {}

    try:
        for sector_type in sector_types:
            if sector_type not in SECTOR_TYPE_TO_BOARD:
                raise ValueError(f"unsupported sector_type: {sector_type}")
            board_label = SECTOR_TYPE_TO_BOARD[sector_type]
            catalog_df = active_client.get_board_list(_board_type_arg(board_label), count=catalog_count)
            catalog_records = _records_from_table(catalog_df)
            if raw_snapshot_dir is not None:
                (raw_snapshot_dir / f"catalog_{board_label}.json").write_text(
                    json.dumps(catalog_records, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            selected_catalog = catalog_records[:max_sectors] if max_sectors is not None else catalog_records
            sector_members_map: dict[str, list[str]] = {}
            member_rows_to_store: list[dict[str, Any]] = []
            sector_failures: list[dict[str, Any]] = []
            snapshot_payload: dict[str, list[dict[str, Any]]] = {}

            for item in selected_catalog:
                sector_id = str(item.get("code", "")).strip()
                if not sector_id:
                    continue
                try:
                    raw_members = active_client.get_board_members(sector_id)
                    normalized = _normalize_member_records(_records_from_table(raw_members))
                    observed_at = _shanghai(now)
                    sector_members_map[sector_id] = [m["stock_code"] for m in normalized]
                    snapshot_payload[sector_id] = normalized
                    for member in normalized:
                        code = member["stock_code"]
                        if code not in unique_stocks:
                            unique_stocks[code] = (member["stock_name"], member["market"])
                        member_rows_to_store.append({
                            "source": source,
                            "sector_type": sector_type,
                            "sector_id": sector_id,
                            "stock_code": code,
                            "stock_name": member["stock_name"],
                            "market": member["market"],
                            "trade_date": trade_date,
                            "observed_at": observed_at,
                            "available_at": observed_at,
                            "pit_status": "pit_exact",
                        })
                except Exception as exc:
                    sector_failures.append({
                        "sector_type": sector_type,
                        "sector_id": sector_id,
                        "error": f"{type(exc).__name__}: {exc}",
                    })

            if raw_snapshot_dir is not None:
                (raw_snapshot_dir / f"members_{board_label}_{trade_date.isoformat()}.json").write_text(
                    json.dumps(snapshot_payload, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )

            pending_member_rows_by_type[sector_type] = member_rows_to_store
            members_by_type_sector[sector_type] = sector_members_map
            sectors_non_empty = sum(1 for codes in sector_members_map.values() if codes)
            summary["types"][sector_type] = {
                "board_label": board_label,
                "catalog_count": len(selected_catalog),
                "sectors_succeeded": len(sector_members_map),
                "sectors_non_empty": sectors_non_empty,
                "sectors_failed": len(sector_failures),
                "member_rows_written": 0,
            }
            summary["failures"].extend(sector_failures)

        stock_bars_by_code: dict[str, list[StockDailyBar]] = {}
        stock_rows_to_store: list[dict[str, Any]] = []
        summary["stocks_requested"] = len(unique_stocks)
        period_arg = _period_daily_arg()
        adjust_arg = _adjust_none_arg()

        for stock_code in sorted(unique_stocks):
            stock_name, market = unique_stocks[stock_code]
            try:
                kline = active_client.get_stock_kline(
                    market,
                    stock_code,
                    period=period_arg,
                    count=bars,
                    adjust=adjust_arg,
                )
                normalized_bars = _normalize_stock_kline(
                    stock_code,
                    stock_name,
                    market,
                    _records_from_table(kline),
                    max_date=trade_date,
                )
                fetched_at = _shanghai(now)
                stock_bars_by_code[stock_code] = normalized_bars
                summary["stocks_succeeded"] += 1
                for bar in normalized_bars:
                    stock_rows_to_store.append({
                        "source": source,
                        "stock_code": bar.stock_code,
                        "trade_date": bar.trade_date,
                        "stock_name": bar.stock_name,
                        "market": bar.market,
                        "open": bar.open,
                        "high": bar.high,
                        "low": bar.low,
                        "close": bar.close,
                        "pre_close": bar.pre_close,
                        "pct_change": bar.pct_change,
                        "volume": bar.volume,
                        "amount": bar.amount,
                        "is_st": bar.is_st,
                        "is_suspended": bar.is_suspended,
                        "is_limit_up": bar.is_limit_up,
                        "is_limit_down": bar.is_limit_down,
                        "list_date": bar.list_date,
                        "fetched_at": fetched_at,
                        "available_at": fetched_at,
                        "status": "final",
                    })
            except Exception as exc:
                summary["stocks_failed"] += 1
                summary["failures"].append({
                    "stock_code": stock_code,
                    "error": f"{type(exc).__name__}: {exc}",
                })

        breadth_available = _shanghai(now)
        breadth_by_type: dict[str, list[SectorBreadth]] = {}
        pending_breadth_rows_by_type: dict[str, list[dict[str, Any]]] = {}
        for sector_type, sector_members_map in members_by_type_sector.items():
            breadth_list = compute_sector_breadth(
                source,
                sector_type,
                sector_members_map,
                stock_bars_by_code,
                calendar,
                as_of=trade_date,
                pit_status="pit_exact",
            )
            breadth_by_type[sector_type] = breadth_list
            pending_breadth_rows_by_type[sector_type] = [
                {
                    "source": item.source,
                    "sector_type": item.sector_type,
                    "sector_id": item.sector_id,
                    "trade_date": item.trade_date,
                    "member_count": item.member_count,
                    "valid_member_count": item.valid_member_count,
                    "breadth_coverage": item.breadth_coverage,
                    "up_ratio": item.up_ratio,
                    "limit_up_ratio": item.limit_up_ratio,
                    "median_pct_change": item.median_pct_change,
                    "vol_up_ratio": item.vol_up_ratio,
                    "above_ma20_up_ratio": item.above_ma20_up_ratio,
                    "available_at": breadth_available,
                    "pit_status": item.pit_status,
                }
                for item in breadth_list
            ]

        validation_res = validate_members_sync_result(
            summary,
            breadth_by_type,
            config=cfg,
        )
        summary["validation"] = validation_res
        if not skip_validation and validation_res["status"] == "block":
            raise ValueError(
                "members-sync 数据体检阻断，已拒绝写入 DuckDB："
                + "；".join(validation_res["errors"])
            )

        for sector_type, rows in pending_member_rows_by_type.items():
            summary["types"][sector_type]["member_rows_written"] = (
                repo.upsert_sector_members_snapshot(rows)
            )
        summary["stock_bars_written"] = repo.upsert_stock_daily(stock_rows_to_store)
        breadth_total = 0
        for rows in pending_breadth_rows_by_type.values():
            breadth_total += repo.upsert_sector_breadth(rows)
        summary["breadth_rows_written"] = breadth_total
    finally:
        if owns_client and hasattr(active_client, "close"):
            active_client.close()
        summary["finished_at"] = _shanghai(now).isoformat()

    return summary
