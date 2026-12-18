"""Daily point-in-time sector members and stock daily bar collector (M1)."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
import json
import math
from pathlib import Path
import time
from typing import Any, Callable, Iterable, Mapping, Sequence

from ..config import Config
from .breadth import (
    SectorBreadth,
    StockDailyBar,
    compute_sector_breadth,
    enrich_stock_bar,
    infer_price_limit_ratio,
)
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


def _finite_positive(value: Any) -> float | None:
    parsed = _finite_float(value)
    return parsed if parsed is not None and parsed > 0 else None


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


def _parse_bar_date(row: Mapping[str, Any]) -> date | None:
    raw_dt = row.get("datetime") or row.get("trade_date") or row.get("date")
    if raw_dt is None:
        return None
    if isinstance(raw_dt, datetime):
        return raw_dt.date()
    if isinstance(raw_dt, date):
        return raw_dt
    return date.fromisoformat(str(raw_dt)[:10])


def _normalize_stock_kline(
    stock_code: str,
    stock_name: str | None,
    market: int,
    records: Sequence[Mapping[str, Any]],
    *,
    max_date: date,
    qfq_records: Sequence[Mapping[str, Any]] | None = None,
    trade_date_pre_close: float | None = None,
    trade_date: date | None = None,
) -> list[StockDailyBar]:
    by_date: dict[date, dict[str, Any]] = {}
    for row in records:
        day = _parse_bar_date(row)
        if day is None or day > max_date:
            continue
        by_date[day] = dict(row)

    qfq_by_date: dict[date, dict[str, Any]] = {}
    if qfq_records is not None:
        for row in qfq_records:
            day = _parse_bar_date(row)
            if day is None or day > max_date:
                continue
            qfq_by_date[day] = dict(row)

    ordered_days = sorted(by_date)
    raw_entries: list[dict[str, Any]] = []
    for day in ordered_days:
        row = by_date[day]
        open_v = _finite_float(row.get("open"))
        high_v = _finite_float(row.get("high"))
        low_v = _finite_float(row.get("low"))
        close_v = _finite_float(row.get("close"))
        explicit_pre = _finite_positive(row.get("pre_close"))
        if explicit_pre is None and trade_date is not None and day == trade_date:
            explicit_pre = _finite_positive(trade_date_pre_close)

        qfq_open_v: float | None = None
        qfq_high_v: float | None = None
        qfq_low_v: float | None = None
        qfq_close_v: float | None = None
        adj_factor: float | None = None
        qrow = qfq_by_date.get(day)
        if qrow is not None:
            qo = _finite_positive(qrow.get("open"))
            qh = _finite_positive(qrow.get("high"))
            ql = _finite_positive(qrow.get("low"))
            qc = _finite_positive(qrow.get("close"))
            if qc is not None:
                qfq_open_v = qo
                qfq_high_v = qh
                qfq_low_v = ql
                qfq_close_v = qc
                if close_v is not None and close_v > 0:
                    adj_factor = qc / close_v

        raw_entries.append({
            "day": day,
            "open": open_v,
            "high": high_v,
            "low": low_v,
            "close": close_v,
            "explicit_pre_close": explicit_pre,
            "vol": _finite_float(row.get("vol") if "vol" in row else row.get("volume")),
            "amount": _finite_float(row.get("amount")),
            "pct_change": _finite_float(row.get("pct_change")),
            "qfq_open": qfq_open_v,
            "qfq_high": qfq_high_v,
            "qfq_low": qfq_low_v,
            "qfq_close": qfq_close_v,
            "adj_factor": adj_factor,
        })

    bars: list[StockDailyBar] = []
    prev_close_val: float | None = None
    prev_adj_factor: float | None = None
    for entry in raw_entries:
        pre_close_v = entry["explicit_pre_close"]
        curr_factor = entry["adj_factor"]
        if pre_close_v is None and prev_close_val is not None:
            # Recover exact exchange ex-rights reference pre_close when QFQ adj_factor shifts
            if (
                curr_factor is not None
                and prev_adj_factor is not None
                and curr_factor > 0
                and prev_adj_factor > 0
                and abs(prev_adj_factor / curr_factor - 1.0) > 1e-4
            ):
                pre_close_v = round(prev_close_val * (prev_adj_factor / curr_factor), 2)
            else:
                pre_close_v = prev_close_val

        bar = enrich_stock_bar(
            StockDailyBar(
                stock_code=stock_code,
                trade_date=entry["day"],
                open=entry["open"],
                high=entry["high"],
                low=entry["low"],
                close=entry["close"],
                pre_close=pre_close_v,
                volume=entry["vol"],
                amount=entry["amount"],
                pct_change=entry["pct_change"],
                stock_name=stock_name,
                market=market,
                qfq_open=entry["qfq_open"],
                qfq_high=entry["qfq_high"],
                qfq_low=entry["qfq_low"],
                qfq_close=entry["qfq_close"],
                adj_factor=curr_factor,
            )
        )
        bars.append(bar)
        if entry["close"] is not None and entry["close"] > 0:
            prev_close_val = entry["close"]
            if curr_factor is not None and curr_factor > 0:
                prev_adj_factor = curr_factor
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


def _adjust_qfq_arg() -> Any:
    try:
        from easy_tdx import Adjust

        return Adjust.QFQ
    except ImportError:
        return "qfq"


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


def _close_client_quietly(client: Any) -> None:
    for method in ("close", "disconnect"):
        fn = getattr(client, method, None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass
            return


class _ClientHolder:
    def __init__(
        self,
        client: Any,
        *,
        owns_client: bool,
        client_factory: Callable[[], Any],
    ) -> None:
        self.client = client
        self.owns_client = owns_client
        self.client_factory = client_factory
        self.retries_triggered = 0
        self.reconnects_triggered = 0

    def reconnect(self) -> None:
        _close_client_quietly(self.client)
        self.client = self.client_factory()
        self.reconnects_triggered += 1


def _call_tdx_with_retry(
    holder: _ClientHolder,
    method_name: str,
    *args: Any,
    retries: int = 3,
    backoff_base: float = 0.25,
    sleep_fn: Callable[[float], None] = time.sleep,
    **kwargs: Any,
) -> Any:
    attempts = max(1, int(retries))
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            method = getattr(holder.client, method_name)
            return method(*args, **kwargs)
        except Exception as exc:
            last_exc = exc
            if attempt >= attempts:
                raise
            holder.retries_triggered += 1
            if holder.owns_client and _is_connection_error(exc):
                try:
                    holder.reconnect()
                except Exception:
                    pass
            if backoff_base > 0:
                sleep_fn(backoff_base * (2 ** (attempt - 1)))
    assert last_exc is not None
    raise last_exc


def _capital_quote_fields() -> Any:
    try:
        from easy_tdx.codec.bitmap import FieldBit, PresetField

        return (
            PresetField.BASIC
            + PresetField.VOLUME
            + FieldBit.MAIN_NET_AMOUNT
            + FieldBit.MAIN_BUY_NET_AMOUNT
            + FieldBit.SERVER_UPDATE_DATE
            + FieldBit.SERVER_UPDATE_TIME
        )
    except ImportError:
        return None


def _parse_server_update_date(value: Any) -> date | None:
    if value in (None, "", 0):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip().split(".")[0]
    if len(text) == 8 and text.isdigit():
        try:
            return date(int(text[:4]), int(text[4:6]), int(text[6:8]))
        except ValueError:
            return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _format_server_update_time(value: Any) -> str | None:
    if value in (None, "", 0):
        return None
    text = str(value).strip().split(".")[0]
    if ":" in text:
        return text
    if text.isdigit():
        padded = text.zfill(6)
        if len(padded) == 6:
            return f"{padded[:2]}:{padded[2:4]}:{padded[4:6]}"
    return text or None


def summarize_market_capital_quotes(records: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """Aggregate full-A main-force net inflow & server timestamps from TDX 0x122B quote records."""
    if not records:
        return None
    seen: set[str] = set()
    main_net_sum = 0.0
    main_buy_sum = 0.0
    amount_sum = 0.0
    has_main_net_col = False
    has_main_buy_col = False
    non_zero_stocks = 0
    date_counts: dict[date, int] = {}
    max_time_str: str | None = None

    for row in records:
        raw_code = row.get("code") or row.get("stock_code")
        if raw_code is None:
            continue
        code = str(raw_code).strip()
        if not code or code.lower() == "nan" or code in seen:
            continue
        seen.add(code)

        amt = _finite_float(row.get("amount"))
        if amt is not None and amt > 0:
            amount_sum += amt

        if "main_net_amount" in row:
            has_main_net_col = True
            mn = _finite_float(row.get("main_net_amount"))
            if mn is not None:
                main_net_sum += mn
                if abs(mn) > 0:
                    non_zero_stocks += 1
        if "main_buy_net_amount" in row:
            has_main_buy_col = True
            mb = _finite_float(row.get("main_buy_net_amount"))
            if mb is not None:
                main_buy_sum += mb

        upd_day = _parse_server_update_date(row.get("server_update_date"))
        if upd_day is not None:
            date_counts[upd_day] = date_counts.get(upd_day, 0) + 1
        upd_time = _format_server_update_time(row.get("server_update_time"))
        if upd_time is not None and (max_time_str is None or upd_time > max_time_str):
            max_time_str = upd_time

    if not seen or not has_main_net_col:
        return None
    dominant_date = (
        max(date_counts.items(), key=lambda item: (item[1], item[0]))[0]
        if date_counts
        else None
    )
    return {
        "main_net_amount": main_net_sum,
        "main_buy_net_amount": main_buy_sum if has_main_buy_col else None,
        "total_amount": amount_sum,
        "covered_stocks": len(seen),
        "non_zero_stocks": non_zero_stocks,
        "coverage_ratio": non_zero_stocks / len(seen) if seen else 0.0,
        "server_update_date": dominant_date,
        "server_update_time": max_time_str,
    }


def _fetch_market_quote_snapshot_with_records(
    holder: _ClientHolder,
    *,
    retries: int,
    backoff_base: float,
    sleep_fn: Callable[[float], None],
) -> tuple[dict[str, float], dict[str, Any] | None, list[dict[str, Any]]]:
    """Fetch full A-share quote pre_close, capital flow, and raw records in one ~1.6s batch."""
    if not callable(getattr(holder.client, "get_stock_quotes_list", None)):
        return {}, None, []
    try:
        try:
            from easy_tdx.mac.enums import Category

            category_arg: Any = Category.A
        except ImportError:
            category_arg = "A"
        fields_arg = _capital_quote_fields()
        try:
            if fields_arg is not None:
                table = _call_tdx_with_retry(
                    holder,
                    "get_stock_quotes_list",
                    category_arg,
                    count=6500,
                    fields=fields_arg,
                    retries=retries,
                    backoff_base=backoff_base,
                    sleep_fn=sleep_fn,
                )
            else:
                table = _call_tdx_with_retry(
                    holder,
                    "get_stock_quotes_list",
                    category_arg,
                    count=6500,
                    retries=retries,
                    backoff_base=backoff_base,
                    sleep_fn=sleep_fn,
                )
        except TypeError:
            # Fallback for fake/stub clients that do not accept fields=
            table = _call_tdx_with_retry(
                holder,
                "get_stock_quotes_list",
                category_arg,
                count=6500,
                retries=retries,
                backoff_base=backoff_base,
                sleep_fn=sleep_fn,
            )
        records = _records_from_table(table)
        result: dict[str, float] = {}
        for row in records:
            raw_code = row.get("code") or row.get("stock_code")
            if raw_code is None:
                continue
            code = str(raw_code).strip()
            pre_val = _finite_positive(row.get("pre_close"))
            if code and pre_val is not None:
                result[code] = pre_val
        capital_snap = summarize_market_capital_quotes(records)
        return result, capital_snap, records
    except Exception:
        return {}, None, []


def _fetch_market_quote_snapshot(
    holder: _ClientHolder,
    *,
    retries: int,
    backoff_base: float,
    sleep_fn: Callable[[float], None],
) -> tuple[dict[str, float], dict[str, Any] | None]:
    """Fetch full A-share quote pre_close & capital flow in one ~1.6s batch."""
    pre_map, capital_snap, _ = _fetch_market_quote_snapshot_with_records(
        holder,
        retries=retries,
        backoff_base=backoff_base,
        sleep_fn=sleep_fn,
    )
    return pre_map, capital_snap


def _fetch_market_pre_close(
    holder: _ClientHolder,
    *,
    retries: int,
    backoff_base: float,
    sleep_fn: Callable[[float], None],
) -> dict[str, float]:
    """Backward-compatible wrapper returning only pre_close map."""
    pre_map, _ = _fetch_market_quote_snapshot(
        holder,
        retries=retries,
        backoff_base=backoff_base,
        sleep_fn=sleep_fn,
    )
    return pre_map


def sync_market_capital_snapshot(
    repo: Any,
    *,
    trade_date: date,
    now: datetime | None = None,
    source: str = "tdx",
    client: Any = None,
    client_factory: Callable[[], Any] = _default_tdx_client_factory,
    config: Config | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    quote_records_out: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Lightweight (~1.6s) post-close capture of full-A main-force net inflow into DuckDB."""
    cfg = config or Config()
    current = _shanghai(now)
    if not is_final_date(trade_date, current):
        return {"written": False, "reason": "not_final_date"}
    owns_client = client is None
    holder = _ClientHolder(
        client if client is not None else client_factory(),
        client_factory=client_factory,
        owns_client=owns_client,
    )
    try:
        _, cap, records = _fetch_market_quote_snapshot_with_records(
            holder,
            retries=max(1, cfg.tdx_request_retries),
            backoff_base=cfg.tdx_retry_backoff,
            sleep_fn=sleep_fn,
        )
    finally:
        if owns_client:
            _close_client_quietly(holder.client)

    if quote_records_out is not None and records:
        quote_records_out.clear()
        quote_records_out.extend(records)

    if cap is None:
        return {"written": False, "reason": "capital_fields_unavailable"}

    upd_date = cap.get("server_update_date")
    cov_ratio = float(cap.get("coverage_ratio") or 0.0)
    if upd_date is not None and upd_date != trade_date:
        return {
            "written": False,
            "reason": "server_update_date_mismatch",
            "server_update_date": upd_date.isoformat(),
            "coverage_ratio": round(cov_ratio, 4),
        }
    if cov_ratio < cfg.regime_capital_min_coverage:
        return {
            "written": False,
            "reason": "coverage_below_threshold",
            "server_update_date": upd_date.isoformat() if upd_date else None,
            "coverage_ratio": round(cov_ratio, 4),
        }

    avail = datetime(trade_date.year, trade_date.month, trade_date.day, 16, 0, tzinfo=SHANGHAI)
    row = {
        "source": source,
        "trade_date": trade_date,
        "main_net_amount": cap["main_net_amount"],
        "main_buy_net_amount": cap.get("main_buy_net_amount"),
        "total_amount": cap.get("total_amount"),
        "covered_stocks": cap.get("covered_stocks"),
        "non_zero_stocks": cap.get("non_zero_stocks"),
        "server_update_date": upd_date,
        "server_update_time": cap.get("server_update_time"),
        "fetched_at": current,
        "available_at": avail,
        "status": "final",
    }
    if hasattr(repo, "upsert_market_capital_daily"):
        repo.upsert_market_capital_daily(row)

    sector_cap_res: dict[str, Any] | None = None
    if (
        records
        and hasattr(repo, "upsert_sector_capital_daily")
        and hasattr(repo, "sector_members_on_date")
    ):
        try:
            from .sector_capital import sync_sector_capital_close_snapshot

            _, sector_cap_res = sync_sector_capital_close_snapshot(
                repo,
                trade_date=trade_date,
                now=current,
                source=source,
                quote_records=records,
                config=cfg,
            )
        except Exception as exc:
            sector_cap_res = {"written": False, "reason": f"error:{type(exc).__name__}:{exc}"}

    out = {
        "written": True,
        "trade_date": trade_date.isoformat(),
        "main_net_amount_yi": round(float(cap["main_net_amount"]) / 1e8, 2),
        "covered_stocks": cap.get("covered_stocks"),
        "non_zero_stocks": cap.get("non_zero_stocks"),
        "coverage_ratio": round(cov_ratio, 4),
        "server_update_date": upd_date.isoformat() if upd_date else None,
        "server_update_time": cap.get("server_update_time"),
    }
    if sector_cap_res is not None:
        out["sector_capital"] = sector_cap_res
    return out


def _detect_incremental_ex_rights(
    inc_records: Sequence[Mapping[str, Any]],
    inc_bars: Sequence[StockDailyBar],
    *,
    watermark_date: date,
    watermark_raw_close: float,
    trade_date: date,
    quote_pre_close: float | None,
    stock_code: str,
    stock_name: str | None,
    market: int,
    price_diff_threshold: float,
) -> bool:
    """Detect whether an ex-rights/ex-dividend event occurred in (watermark_date, trade_date]."""
    explicit_pre_by_day: dict[date, float] = {}
    for row in inc_records:
        day = _parse_bar_date(row)
        if day is None:
            continue
        pre_val = _finite_positive(row.get("pre_close"))
        if pre_val is not None:
            explicit_pre_by_day[day] = pre_val
    if quote_pre_close is not None and trade_date not in explicit_pre_by_day:
        explicit_pre_by_day[trade_date] = quote_pre_close

    limit_ratio = infer_price_limit_ratio(stock_code, stock_name=stock_name, market=market)
    prev_raw_close = watermark_raw_close
    for bar in sorted(inc_bars, key=lambda b: b.trade_date):
        if bar.trade_date <= watermark_date:
            continue
        explicit_pre = explicit_pre_by_day.get(bar.trade_date)
        if explicit_pre is not None:
            if abs(explicit_pre - prev_raw_close) >= price_diff_threshold:
                return True
        elif not bar.is_suspended and bar.close is not None and bar.close > 0:
            # Safety net when pre_close is unavailable: drop exceeding limit-down + 2% buffer
            if bar.close < prev_raw_close * (1.0 - limit_ratio - 0.02):
                return True
        if bar.close is not None and bar.close > 0:
            prev_raw_close = bar.close
    return False


def _stock_bar_to_db_row(
    source: str,
    bar: StockDailyBar,
    fetched_at: datetime,
    *,
    available_at: datetime | None = None,
) -> dict[str, Any]:
    return {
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
        "available_at": available_at if available_at is not None else fetched_at,
        "status": "final",
        "qfq_open": bar.qfq_open,
        "qfq_high": bar.qfq_high,
        "qfq_low": bar.qfq_low,
        "qfq_close": bar.qfq_close,
        "adj_factor": bar.adj_factor,
    }


def _stamp_unit_qfq(bar: StockDailyBar) -> StockDailyBar:
    """For non-ex-rights incremental bars anchored at latest price, QFQ equals raw OHLC."""
    return replace(
        bar,
        qfq_open=bar.qfq_open if bar.qfq_open is not None else bar.open,
        qfq_high=bar.qfq_high if bar.qfq_high is not None else bar.high,
        qfq_low=bar.qfq_low if bar.qfq_low is not None else bar.low,
        qfq_close=bar.qfq_close if bar.qfq_close is not None else bar.close,
        adj_factor=bar.adj_factor if bar.adj_factor is not None else (1.0 if bar.close else None),
    )


def _load_prior_bars_for_breadth(
    repo: Any,
    source: str,
    calendar: Sequence[date],
    trade_date: date,
    stock_codes: Sequence[str],
) -> dict[str, list[StockDailyBar]]:
    if not stock_codes or not hasattr(repo, "stock_daily_history"):
        return {}
    end_idx = calendar.index(trade_date)
    prior_days = list(calendar[max(0, end_idx - 25):end_idx])
    if not prior_days:
        return {}
    frame = repo.stock_daily_history(source, prior_days, stock_codes=stock_codes)
    if frame is None or frame.empty:
        return {}
    from ..cli import _df_to_stock_bars

    return _df_to_stock_bars(frame)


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
    full_refresh: bool = False,
    retries: int | None = None,
    retry_backoff: float | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    quote_records_out: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Capture daily PIT sector members (GN/HY), constituent stock bars, and sector breadth.

    Enforces post-close confirmation (16:00 Asia/Shanghai) unless
    allow_intraday_probe=True is explicitly requested.
    Uses DuckDB watermarks for incremental stock sync with overlap & ex-rights guards,
    storing both raw (NONE) prices for exact price-limit detection and forward-adjusted
    (QFQ) prices for continuous MA20/RS/pullback calculations.
    """
    started_at = _shanghai(now)
    if not allow_intraday_probe and not is_final_date(trade_date, started_at):
        raise ValueError(
            f"{trade_date.isoformat()} 在 {started_at.isoformat()} 尚未过 16:00 收盘确认时点，拒绝写入正式点时快照"
        )
    calendar = sorted(set(trading_days))
    if trade_date not in calendar:
        raise ValueError(f"{trade_date.isoformat()} 不在给定交易日历中")

    cfg = config or Config()
    eff_retries = cfg.tdx_request_retries if retries is None else max(1, int(retries))
    eff_backoff = cfg.tdx_retry_backoff if retry_backoff is None else max(0.0, float(retry_backoff))

    owns_client = client is None
    active_client = client if client is not None else client_factory()
    holder = _ClientHolder(active_client, owns_client=owns_client, client_factory=client_factory)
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
        "stocks_incremental": 0,
        "stocks_full_refreshed": 0,
        "stocks_ex_rights_refreshed": 0,
        "stocks_overlap_fallback": 0,
        "retries_triggered": 0,
        "reconnects_triggered": 0,
        "stock_bars_written": 0,
        "breadth_rows_written": 0,
        "failures": [],
    }

    members_by_type_sector: dict[str, dict[str, list[str]]] = {}
    sector_names_by_type: dict[str, dict[str, str]] = {}
    pending_member_rows_by_type: dict[str, list[dict[str, Any]]] = {}
    unique_stocks: dict[str, tuple[str | None, int]] = {}

    try:
        for sector_type in sector_types:
            if sector_type not in SECTOR_TYPE_TO_BOARD:
                raise ValueError(f"unsupported sector_type: {sector_type}")
            board_label = SECTOR_TYPE_TO_BOARD[sector_type]
            catalog_df = _call_tdx_with_retry(
                holder,
                "get_board_list",
                _board_type_arg(board_label),
                count=catalog_count,
                retries=eff_retries,
                backoff_base=eff_backoff,
                sleep_fn=sleep_fn,
            )
            catalog_records = _records_from_table(catalog_df)
            if raw_snapshot_dir is not None:
                (raw_snapshot_dir / f"catalog_{board_label}.json").write_text(
                    json.dumps(catalog_records, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            selected_catalog = catalog_records[:max_sectors] if max_sectors is not None else catalog_records
            sector_members_map: dict[str, list[str]] = {}
            sector_names_map: dict[str, str] = {}
            member_rows_to_store: list[dict[str, Any]] = []
            sector_failures: list[dict[str, Any]] = []
            snapshot_payload: dict[str, list[dict[str, Any]]] = {}

            for item in selected_catalog:
                sector_id = str(item.get("code", "")).strip()
                if not sector_id:
                    continue
                raw_sector_name = item.get("name")
                sector_name = str(raw_sector_name).strip() if raw_sector_name is not None else ""
                if sector_name and sector_name.lower() not in {"none", "nan"}:
                    sector_names_map[sector_id] = sector_name
                try:
                    raw_members = _call_tdx_with_retry(
                        holder,
                        "get_board_members",
                        sector_id,
                        retries=eff_retries,
                        backoff_base=eff_backoff,
                        sleep_fn=sleep_fn,
                    )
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
            sector_names_by_type[sector_type] = sector_names_map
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

        # Query DuckDB sync watermarks once for incremental stock sync
        watermarks: dict[str, dict[str, Any]] = {}
        if not full_refresh and hasattr(repo, "stock_sync_watermarks"):
            watermarks = repo.stock_sync_watermarks(source, before_date=trade_date)

        # On current trading day's post-close sync, grab exact exchange pre_close & capital flow in ~1.6s
        market_pre_close: dict[str, float] = {}
        capital_snapshot: dict[str, Any] | None = None
        market_quote_records: list[dict[str, Any]] = []
        if trade_date == started_at.date():
            market_pre_close, capital_snapshot, market_quote_records = (
                _fetch_market_quote_snapshot_with_records(
                    holder,
                    retries=eff_retries,
                    backoff_base=eff_backoff,
                    sleep_fn=sleep_fn,
                )
            )
            if quote_records_out is not None and market_quote_records:
                quote_records_out.clear()
                quote_records_out.extend(market_quote_records)

        stock_bars_by_code: dict[str, list[StockDailyBar]] = {}
        stock_rows_to_store: list[dict[str, Any]] = []
        incremental_codes: list[str] = []
        summary["stocks_requested"] = len(unique_stocks)
        period_arg = _period_daily_arg()
        none_arg = _adjust_none_arg()
        qfq_arg = _adjust_qfq_arg()

        for stock_code in sorted(unique_stocks):
            stock_name, market = unique_stocks[stock_code]
            quote_pre = market_pre_close.get(stock_code)
            wm = watermarks.get(stock_code)
            can_incremental = False
            gap_days = 0
            if not full_refresh and wm is not None:
                wm_date = wm["max_trade_date"]
                wm_raw_close = wm.get("last_raw_close")
                gap_days = sum(1 for d in calendar if wm_date < d <= trade_date)
                min_inc_bars = max(cfg.stock_incremental_min_bars, bars - 15)
                wm_bar_cnt = int(wm.get("bar_count", 0) or 0)
                wm_qfq_cnt = int(wm.get("qfq_bar_count", 0) or 0)
                if (
                    wm_bar_cnt >= min_inc_bars
                    and wm_qfq_cnt >= wm_bar_cnt
                    and wm_raw_close is not None
                    and wm_raw_close > 0
                    and 1 <= gap_days
                    and (gap_days + 2) < bars
                ):
                    can_incremental = True

            try:
                if can_incremental:
                    assert wm is not None
                    wm_date = wm["max_trade_date"]
                    wm_raw_close = float(wm["last_raw_close"])
                    inc_count = gap_days + 2
                    inc_raw = _call_tdx_with_retry(
                        holder,
                        "get_stock_kline",
                        market,
                        stock_code,
                        period=period_arg,
                        count=inc_count,
                        adjust=none_arg,
                        retries=eff_retries,
                        backoff_base=eff_backoff,
                        sleep_fn=sleep_fn,
                    )
                    inc_records = _records_from_table(inc_raw)
                    inc_bars = _normalize_stock_kline(
                        stock_code,
                        stock_name,
                        market,
                        inc_records,
                        max_date=trade_date,
                        trade_date_pre_close=quote_pre,
                        trade_date=trade_date,
                    )
                    overlap_bar = next((b for b in inc_bars if b.trade_date == wm_date), None)
                    overlap_ok = (
                        overlap_bar is not None
                        and overlap_bar.close is not None
                        and overlap_bar.close > 0
                        and abs(overlap_bar.close - wm_raw_close) / wm_raw_close <= cfg.stock_overlap_tolerance
                    )
                    ref_prev_close = (
                        float(overlap_bar.close)
                        if (overlap_bar is not None and overlap_bar.close is not None and overlap_bar.close > 0)
                        else wm_raw_close
                    )
                    ex_rights = _detect_incremental_ex_rights(
                        inc_records,
                        inc_bars,
                        watermark_date=wm_date,
                        watermark_raw_close=ref_prev_close,
                        trade_date=trade_date,
                        quote_pre_close=quote_pre,
                        stock_code=stock_code,
                        stock_name=stock_name,
                        market=market,
                        price_diff_threshold=cfg.stock_ex_rights_price_diff,
                    )
                    if overlap_ok and not ex_rights:
                        fetched_at = _shanghai(now)
                        new_bars = [
                            _stamp_unit_qfq(b) for b in inc_bars if b.trade_date > wm_date
                        ]
                        stock_bars_by_code[stock_code] = new_bars
                        incremental_codes.append(stock_code)
                        summary["stocks_succeeded"] += 1
                        summary["stocks_incremental"] += 1
                        for bar in new_bars:
                            stock_rows_to_store.append(_stock_bar_to_db_row(source, bar, fetched_at))
                        continue
                    if not overlap_ok:
                        summary["stocks_overlap_fallback"] += 1
                    if ex_rights:
                        summary["stocks_ex_rights_refreshed"] += 1

                # Cold start, full refresh, or incremental fallback (overlap drift / ex-rights)
                raw_kline = _call_tdx_with_retry(
                    holder,
                    "get_stock_kline",
                    market,
                    stock_code,
                    period=period_arg,
                    count=bars,
                    adjust=none_arg,
                    retries=eff_retries,
                    backoff_base=eff_backoff,
                    sleep_fn=sleep_fn,
                )
                qfq_kline = _call_tdx_with_retry(
                    holder,
                    "get_stock_kline",
                    market,
                    stock_code,
                    period=period_arg,
                    count=bars,
                    adjust=qfq_arg,
                    retries=eff_retries,
                    backoff_base=eff_backoff,
                    sleep_fn=sleep_fn,
                )
                normalized_bars = _normalize_stock_kline(
                    stock_code,
                    stock_name,
                    market,
                    _records_from_table(raw_kline),
                    max_date=trade_date,
                    qfq_records=_records_from_table(qfq_kline),
                    trade_date_pre_close=quote_pre,
                    trade_date=trade_date,
                )
                fetched_at = _shanghai(now)
                stock_bars_by_code[stock_code] = normalized_bars
                summary["stocks_succeeded"] += 1
                summary["stocks_full_refreshed"] += 1
                for bar in normalized_bars:
                    stock_rows_to_store.append(_stock_bar_to_db_row(source, bar, fetched_at))
            except Exception as exc:
                summary["stocks_failed"] += 1
                summary["failures"].append({
                    "stock_code": stock_code,
                    "error": f"{type(exc).__name__}: {exc}",
                })

        # Merge prior DB bars in memory for incremental stocks so breadth MA20/avg5 has full window
        if incremental_codes:
            prior_bars_map = _load_prior_bars_for_breadth(
                repo, source, calendar, trade_date, incremental_codes
            )
            for code in incremental_codes:
                by_day: dict[date, StockDailyBar] = {
                    b.trade_date: b for b in prior_bars_map.get(code, ())
                }
                for b in stock_bars_by_code.get(code, ()):
                    by_day[b.trade_date] = b
                stock_bars_by_code[code] = [by_day[d] for d in sorted(by_day)]

        summary["retries_triggered"] = holder.retries_triggered
        summary["reconnects_triggered"] = holder.reconnects_triggered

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

        if (
            capital_snapshot is not None
            and is_final_date(trade_date, started_at)
            and hasattr(repo, "upsert_market_capital_daily")
        ):
            upd_date = capital_snapshot.get("server_update_date")
            cov_ratio = float(capital_snapshot.get("coverage_ratio") or 0.0)
            date_ok = upd_date is None or upd_date == trade_date
            if date_ok and cov_ratio >= cfg.regime_capital_min_coverage:
                cap_avail = datetime(
                    trade_date.year, trade_date.month, trade_date.day, 16, 0, tzinfo=SHANGHAI
                )
                repo.upsert_market_capital_daily({
                    "source": source,
                    "trade_date": trade_date,
                    "main_net_amount": capital_snapshot["main_net_amount"],
                    "main_buy_net_amount": capital_snapshot.get("main_buy_net_amount"),
                    "total_amount": capital_snapshot.get("total_amount"),
                    "covered_stocks": capital_snapshot.get("covered_stocks"),
                    "non_zero_stocks": capital_snapshot.get("non_zero_stocks"),
                    "server_update_date": upd_date,
                    "server_update_time": capital_snapshot.get("server_update_time"),
                    "fetched_at": _shanghai(now),
                    "available_at": cap_avail,
                    "status": "final",
                })
                summary["market_capital"] = {
                    "written": True,
                    "main_net_amount_yi": round(float(capital_snapshot["main_net_amount"]) / 1e8, 2),
                    "covered_stocks": capital_snapshot.get("covered_stocks"),
                    "non_zero_stocks": capital_snapshot.get("non_zero_stocks"),
                    "coverage_ratio": round(cov_ratio, 4),
                    "server_update_date": upd_date.isoformat() if upd_date else None,
                    "server_update_time": capital_snapshot.get("server_update_time"),
                }
            else:
                summary["market_capital"] = {
                    "written": False,
                    "reason": "server_update_date_mismatch" if not date_ok else "coverage_below_threshold",
                    "server_update_date": upd_date.isoformat() if upd_date else None,
                    "coverage_ratio": round(cov_ratio, 4),
                }

        if (
            market_quote_records
            and is_final_date(trade_date, started_at)
            and hasattr(repo, "upsert_sector_capital_daily")
        ):
            try:
                from .sector_capital import sync_sector_capital_close_snapshot

                _, sc_res = sync_sector_capital_close_snapshot(
                    repo,
                    trade_date=trade_date,
                    now=_shanghai(now),
                    source=source,
                    quote_records=market_quote_records,
                    members_by_type=members_by_type_sector,
                    sector_names_by_type=sector_names_by_type,
                    config=cfg,
                )
                summary["sector_capital"] = sc_res
            except Exception as exc:
                summary["sector_capital"] = {
                    "written": False,
                    "reason": f"error:{type(exc).__name__}:{exc}",
                }
    finally:
        if owns_client:
            _close_client_quietly(holder.client)
        summary["finished_at"] = _shanghai(now).isoformat()

    return summary


def backfill_stock_chart_history(
    repo: Any,
    *,
    trade_date: date,
    bars: int = 180,
    min_bars: int | None = None,
    stock_codes: Sequence[str] | None = None,
    limit: int | None = None,
    force: bool = False,
    chunk_size: int = 100,
    client: Any = None,
    client_factory: Callable[[], Any] | None = None,
    source: str = "tdx",
    now: datetime | None = None,
    config: Config | None = None,
    retries: int | None = None,
    retry_backoff: float | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Resumably backfill 180-bar NONE + QFQ stock_daily history and verify QFQ consistency.

    Skips stocks that already have >= min_bars (default max(1, bars - 15)) AND full QFQ
    coverage (`qfq_bar_count >= bar_count`), unless `force=True`. Commits every
    `chunk_size` stocks so interrupted runs resume cleanly.
    """
    from .stock_chart import QFQ_STATUS_ANOMALY, verify_stock_qfq_series

    started_at = _shanghai(now)
    cfg = config or Config()
    target_bars = max(60, int(bars))
    eff_min_bars = min_bars if min_bars is not None else max(60, target_bars - 15)
    eff_retries = cfg.tdx_request_retries if retries is None else max(1, int(retries))
    eff_backoff = cfg.tdx_retry_backoff if retry_backoff is None else max(0.0, float(retry_backoff))

    coverage_map = (
        repo.stock_history_coverage(source, end_date=trade_date, stock_codes=stock_codes)
        if hasattr(repo, "stock_history_coverage")
        else {}
    )
    if stock_codes is not None:
        candidate_codes = sorted({str(c).strip() for c in stock_codes if str(c).strip()})
    else:
        candidate_codes = sorted(coverage_map.keys())
        if not candidate_codes and hasattr(repo, "db"):
            rows = repo.db.execute(
                "SELECT DISTINCT stock_code FROM sector_members WHERE source=? ORDER BY stock_code",
                [source],
            ).fetchall()
            candidate_codes = [str(r[0]) for r in rows if r and r[0]]

    # Collect known market/name metadata
    meta_by_code: dict[str, tuple[str | None, int]] = {}
    for code in candidate_codes:
        info = coverage_map.get(code)
        if info is not None and info.get("market") is not None:
            meta_by_code[code] = (info.get("stock_name"), int(info["market"]))
        else:
            meta_by_code[code] = (
                info.get("stock_name") if info else None,
                _infer_market_from_code(code),
            )

    to_fetch: list[str] = []
    skipped_complete = 0
    for code in candidate_codes:
        info = coverage_map.get(code)
        if (
            not force
            and info is not None
            and info["bar_count"] >= eff_min_bars
            and info["qfq_bar_count"] >= info["bar_count"]
        ):
            skipped_complete += 1
            continue
        to_fetch.append(code)

    if limit is not None and limit >= 0:
        to_fetch = to_fetch[: int(limit)]

    summary: dict[str, Any] = {
        "source": source,
        "trade_date": trade_date.isoformat(),
        "target_bars": target_bars,
        "min_bars": eff_min_bars,
        "started_at": started_at.isoformat(),
        "finished_at": None,
        "candidates": len(candidate_codes),
        "skipped_complete": skipped_complete,
        "requested": len(to_fetch),
        "updated": 0,
        "failed": 0,
        "bars_written": 0,
        "qfq_audit": {
            "verified": 0,
            "verified_with_ex_rights": 0,
            "partial_qfq_fallback_raw": 0,
            "missing_qfq_raw_only": 0,
            "anomaly": 0,
            "ge_120_bars": 0,
            "ge_180_bars": 0,
            "ex_rights_samples": [],
            "anomaly_samples": [],
        },
        "failures": [],
    }
    if not to_fetch:
        summary["finished_at"] = _shanghai(now).isoformat()
        return summary

    eff_factory = client_factory or _default_tdx_client_factory
    owns_client = client is None
    active_client = client if client is not None else eff_factory()
    holder = _ClientHolder(active_client, owns_client=owns_client, client_factory=eff_factory)
    period_arg = _period_daily_arg()
    none_arg = _adjust_none_arg()
    qfq_arg = _adjust_qfq_arg()

    pending_rows: list[dict[str, Any]] = []
    try:
        for idx, code in enumerate(to_fetch, 1):
            stock_name, market = meta_by_code[code]
            try:
                raw_kline = _call_tdx_with_retry(
                    holder,
                    "get_stock_kline",
                    market,
                    code,
                    period=period_arg,
                    count=target_bars,
                    adjust=none_arg,
                    retries=eff_retries,
                    backoff_base=eff_backoff,
                    sleep_fn=sleep_fn,
                )
                qfq_kline = _call_tdx_with_retry(
                    holder,
                    "get_stock_kline",
                    market,
                    code,
                    period=period_arg,
                    count=target_bars,
                    adjust=qfq_arg,
                    retries=eff_retries,
                    backoff_base=eff_backoff,
                    sleep_fn=sleep_fn,
                )
                normalized = _normalize_stock_kline(
                    code,
                    stock_name,
                    market,
                    _records_from_table(raw_kline),
                    max_date=trade_date,
                    qfq_records=_records_from_table(qfq_kline),
                    trade_date=trade_date,
                )
                fetched_at = _shanghai(now)
                for bar in normalized:
                    bar_close_at = datetime(
                        bar.trade_date.year,
                        bar.trade_date.month,
                        bar.trade_date.day,
                        16,
                        0,
                        tzinfo=SHANGHAI,
                    )
                    avail_at = bar_close_at if fetched_at >= bar_close_at else fetched_at
                    pending_rows.append(
                        _stock_bar_to_db_row(source, bar, fetched_at, available_at=avail_at)
                    )

                audit = verify_stock_qfq_series(normalized)
                qa = summary["qfq_audit"]
                qa[audit.status] = int(qa.get(audit.status, 0)) + 1
                if audit.active_bars >= 120:
                    qa["ge_120_bars"] += 1
                if audit.active_bars >= 180:
                    qa["ge_180_bars"] += 1
                if audit.ex_rights_dates and len(qa["ex_rights_samples"]) < 10:
                    qa["ex_rights_samples"].append({
                        "stock_code": code,
                        "bars": audit.active_bars,
                        "ex_rights_dates": list(audit.ex_rights_dates),
                    })
                if audit.status == QFQ_STATUS_ANOMALY and len(qa["anomaly_samples"]) < 10:
                    qa["anomaly_samples"].append({
                        "stock_code": code,
                        "issues": list(audit.issues),
                    })
                summary["updated"] += 1
            except Exception as exc:
                summary["failed"] += 1
                summary["failures"].append({
                    "stock_code": code,
                    "error": f"{type(exc).__name__}: {exc}",
                })

            if pending_rows and (idx % max(1, int(chunk_size)) == 0 or idx == len(to_fetch)):
                summary["bars_written"] += repo.upsert_stock_daily(pending_rows)
                pending_rows.clear()
    finally:
        if pending_rows:
            summary["bars_written"] += repo.upsert_stock_daily(pending_rows)
            pending_rows.clear()
        if owns_client:
            _close_client_quietly(holder.client)
        summary["finished_at"] = _shanghai(now).isoformat()

    return summary

