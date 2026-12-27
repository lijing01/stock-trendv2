"""Generate or reuse the latest TDX rotation report according to market state."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
from typing import Any, Callable, Iterable, Mapping

from ..config import Config
from .calendar import SHANGHAI, trading_dates
from .selection_tracking import prepare_tracking, publication
from .data_validation import (
    build_run_validation_report,
    validate_catalog_drift,
    validate_catalog_drift_from_maps,
    validate_members_sync_result,
)


REPORT_CACHE_SCHEMA_VERSION = 4
CACHE_TTL = timedelta(minutes=5)
OPEN_TIME = time(9, 30)
CLOSE_TIME = time(15)
FINAL_TIME = time(16)


@dataclass(frozen=True)
class Decision:
    action: str
    report_status: str | None
    target_date: date | None
    message: str


def _shanghai(value: datetime | None) -> datetime:
    value = value or datetime.now(SHANGHAI)
    if value.tzinfo is None:
        return value.replace(tzinfo=SHANGHAI)
    return value.astimezone(SHANGHAI)


def _read_metadata(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None
    return value if isinstance(value, dict) else None


def _parse_finished_at(metadata: dict) -> datetime | None:
    try:
        value = datetime.fromisoformat(str(metadata["finished_at"]))
    except (KeyError, TypeError, ValueError):
        return None
    if value.tzinfo is None:
        return None
    return value.astimezone(SHANGHAI)


def valid_cached_report(
    output: Path,
    metadata_path: Path,
    *,
    report_status: str,
    target_date: date,
) -> dict | None:
    metadata = _read_metadata(metadata_path)
    if not metadata or not output.is_file():
        return None
    if (
        metadata.get("schema_version") != REPORT_CACHE_SCHEMA_VERSION
        or metadata.get("report_status") != report_status
        or metadata.get("target_date") != target_date.isoformat()
        or _parse_finished_at(metadata) is None
    ):
        return None
    try:
        digest = hashlib.sha256(output.read_bytes()).hexdigest()
    except OSError:
        return None
    if metadata.get("report_sha256") != digest:
        return None
    hotspots_path = metadata.get("hotspots_path")
    hotspots_sha256 = metadata.get("hotspots_sha256")
    if hotspots_path and hotspots_sha256:
        try:
            hs_digest = hashlib.sha256(Path(hotspots_path).read_bytes()).hexdigest()
        except OSError:
            return None
        if hs_digest != hotspots_sha256:
            return None
    selection_path = metadata.get("selection_path")
    selection_sha256 = metadata.get("selection_sha256")
    if selection_path and selection_sha256:
        try:
            sel_digest = hashlib.sha256(Path(selection_path).read_bytes()).hexdigest()
        except OSError:
            return None
        if sel_digest != selection_sha256:
            return None
    review_path = metadata.get("review_path")
    if review_path:
        try:
            if hashlib.sha256(Path(review_path).read_bytes()).hexdigest() != metadata.get("review_sha256"):
                return None
        except OSError:
            return None
    regime_path = metadata.get("regime_path")
    regime_sha256 = metadata.get("regime_sha256")
    if regime_path and regime_sha256:
        try:
            reg_digest = hashlib.sha256(Path(regime_path).read_bytes()).hexdigest()
        except OSError:
            return None
        if reg_digest != regime_sha256:
            return None
    return metadata


def _valid_any_cached_report(output: Path, metadata_path: Path) -> dict | None:
    metadata = _read_metadata(metadata_path)
    if not metadata:
        return None
    try:
        status = str(metadata["report_status"])
        target = date.fromisoformat(str(metadata["target_date"]))
    except (KeyError, TypeError, ValueError):
        return None
    return valid_cached_report(
        output, metadata_path, report_status=status, target_date=target
    )


def _read_valid_close_hotspots(path: Path) -> dict[str, Any] | None:
    payload = _read_metadata(path)
    if not payload:
        return None
    if (
        payload.get("schema_version") != 1
        or payload.get("report_status") != "close"
        or not payload.get("trade_date")
        or not isinstance(payload.get("groups"), dict)
    ):
        return None
    return payload


def _read_valid_close_selection(path: Path) -> dict[str, Any] | None:
    payload = _read_metadata(path)
    if not payload:
        return None
    if (
        payload.get("schema_version") != 1
        or payload.get("report_status") != "close"
        or not payload.get("trade_date")
    ):
        return None
    return payload


def _read_valid_close_regime(path: Path) -> dict[str, Any] | None:
    payload = _read_metadata(path)
    if not payload:
        return None
    if (
        payload.get("schema_version") != 1
        or payload.get("report_status") != "close"
        or not payload.get("trade_date")
        or payload.get("total_score") is None
    ):
        return None
    return payload


def _read_valid_close_sector_capital(path: Path) -> dict[str, Any] | None:
    payload = _read_metadata(path)
    if not payload:
        return None
    if (
        payload.get("schema_version") != 1
        or payload.get("report_status") != "close"
        or not payload.get("trade_date")
        or not isinstance(payload.get("types"), dict)
    ):
        return None
    return payload


def decide(
    now: datetime,
    calendar: Iterable[date],
    output: Path,
    metadata_path: Path,
) -> Decision:
    now = _shanghai(now)
    days = sorted(set(calendar))
    today = now.date()
    is_trading_day = today in set(days)
    current = now.time().replace(tzinfo=None)

    if is_trading_day and OPEN_TIME <= current <= CLOSE_TIME:
        cached = valid_cached_report(
            output, metadata_path, report_status="intraday", target_date=today
        )
        if cached:
            finished = _parse_finished_at(cached)
            age = now - finished if finished is not None else None
            if age is not None and timedelta(0) <= age <= CACHE_TTL:
                return Decision("reuse", "intraday", today, "盘中报告仍在五分钟缓存期内")
        return Decision("generate", "intraday", today, "盘中报告缺失或已超过五分钟")

    if is_trading_day and CLOSE_TIME < current < FINAL_TIME:
        cached = valid_cached_report(
            output, metadata_path, report_status="intraday", target_date=today
        )
        if cached:
            return Decision("reuse", "intraday", today, "收盘数据待确认，保留最近盘中报告")
        previous = max((day for day in days if day < today), default=None)
        if previous is not None and valid_cached_report(
            output, metadata_path, report_status="close", target_date=previous
        ):
            return Decision("reuse", "close", previous, "收盘数据待确认，显示最近盘后报告")
        return Decision("unavailable", "close", previous, "收盘数据待确认，当前没有有效报告")

    if is_trading_day and current >= FINAL_TIME:
        cached = valid_cached_report(
            output, metadata_path, report_status="close", target_date=today
        )
        if cached:
            return Decision("reuse", "close", today, "已有当日有效盘后报告")
        return Decision("generate", "close", today, "当日盘后报告缺失")

    previous = max((day for day in days if day < today), default=None)
    if previous is not None:
        cached = valid_cached_report(
            output, metadata_path, report_status="close", target_date=previous
        )
        if cached:
            return Decision("reuse", "close", previous, "复用最近交易日盘后报告")
    return Decision("unavailable", "close", previous, "当前没有可复用的有效盘后报告")


def validate_probe_summary(summary: dict) -> None:
    types = summary.get("types")
    if not isinstance(types, dict) or set(types) != {"GN", "HY"}:
        raise ValueError("采集结果必须同时包含概念和行业板块")
    if _parse_finished_at(summary) is None:
        raise ValueError("采集结果缺少有效完成时间")
    for type_name in ("GN", "HY"):
        item = types[type_name]
        expected = item.get("catalog_count")
        if (
            not isinstance(expected, int)
            or expected < 1
            or item.get("duplicate_codes")
            or item.get("requested") != expected
            or item.get("successful") != expected
            or item.get("failed") != 0
            or item.get("coverage") != 1.0
            or item.get("bars_with_duplicate_dates") != 0
            or item.get("bars_with_invalid_ohlc") != 0
            or item.get("bars_with_missing_prices") != 0
        ):
            raise ValueError(f"{type_name} 采集不完整或数据校验失败")


def _atomic_write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def _publish_bundle(files: list[tuple[Path, bytes]]) -> None:
    backups: list[tuple[Path, bytes | None]] = [
        (path, path.read_bytes() if path.is_file() else None)
        for path, _ in files
    ]
    try:
        for path, content in files:
            _atomic_write(path, content)
    except BaseException:
        for path, old_content in backups:
            if old_content is None:
                path.unlink(missing_ok=True)
            else:
                _atomic_write(path, old_content)
        raise


def _publish_pair(output: Path, html: bytes, metadata_path: Path, metadata: bytes) -> None:
    _publish_bundle([(output, html), (metadata_path, metadata)])


_BATCH_STAMP_RE = re.compile(r"tdx-report-(\d{8})(?:-(\d{6}))?")


def _inspect_raw_batch_dir(batch_dir: Path) -> tuple[date, datetime, bool] | None:
    """Return (batch_date, sort_dt, is_close) for a tdx-report-* batch directory."""
    summary_path = batch_dir / "summary.json"
    if summary_path.is_file():
        summary = _read_metadata(summary_path)
        if summary:
            finished = _parse_finished_at(summary)
            if finished is not None:
                is_close = (
                    finished.time().replace(tzinfo=None) >= FINAL_TIME
                    or batch_dir.name.endswith("-close")
                )
                return finished.date(), finished, is_close

    match = _BATCH_STAMP_RE.match(batch_dir.name)
    if not match:
        return None
    day_str, time_str = match.group(1), match.group(2)
    try:
        batch_date = date(int(day_str[:4]), int(day_str[4:6]), int(day_str[6:8]))
    except ValueError:
        return None
    if time_str:
        dt = datetime(
            batch_date.year, batch_date.month, batch_date.day,
            int(time_str[:2]), int(time_str[2:4]), int(time_str[4:6]),
            tzinfo=SHANGHAI,
        )
        is_close = dt.time().replace(tzinfo=None) >= FINAL_TIME or batch_dir.name.endswith("-close")
    else:
        is_close = batch_dir.name.endswith("-close")
        dt = datetime(
            batch_date.year, batch_date.month, batch_date.day,
            16 if is_close else 15, 0, 0,
            tzinfo=SHANGHAI,
        )
    return batch_date, dt, is_close


def cleanup_old_raw_batches(
    data_root: Path,
    *,
    protected_dirs: Iterable[Path] = (),
    retain_intraday: int = 3,
    retain_close_days: int = 7,
) -> list[str]:
    """Remove expired tdx-report-* directories while strictly preserving active references."""
    if not data_root.is_dir():
        return []
    protected_resolved: set[Path] = set()
    for p in protected_dirs:
        if p is None:
            continue
        try:
            resolved = Path(p).resolve()
            protected_resolved.add(resolved)
            # Protect parent if a 'raw' subdirectory was passed
            if resolved.name == "raw":
                protected_resolved.add(resolved.parent)
        except OSError:
            continue

    intraday_items: list[tuple[datetime, Path]] = []
    close_by_date: dict[date, list[tuple[datetime, Path]]] = {}
    for candidate in data_root.glob("tdx-report-*"):
        if not candidate.is_dir():
            continue
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved in protected_resolved:
            continue
        meta = _inspect_raw_batch_dir(candidate)
        if meta is None:
            continue
        batch_date, sort_dt, is_close = meta
        if is_close:
            close_by_date.setdefault(batch_date, []).append((sort_dt, candidate))
        else:
            intraday_items.append((sort_dt, candidate))

    to_delete: list[Path] = []
    keep_intraday = max(0, int(retain_intraday))
    intraday_items.sort(key=lambda item: item[0], reverse=True)
    for _, path in intraday_items[keep_intraday:]:
        to_delete.append(path)

    keep_close_days = max(0, int(retain_close_days))
    ordered_close_dates = sorted(close_by_date, reverse=True)
    kept_dates = set(ordered_close_dates[:keep_close_days])
    for batch_date, entries in close_by_date.items():
        entries.sort(key=lambda item: item[0], reverse=True)
        if batch_date in kept_dates:
            for _, path in entries[1:]:
                to_delete.append(path)
        else:
            for _, path in entries:
                to_delete.append(path)

    removed: list[str] = []
    for path in to_delete:
        try:
            shutil.rmtree(path)
            removed.append(path.name)
        except OSError:
            continue
    return sorted(removed)


def _build_hotspots(
    raw_dir: Path | None,
    calendar: list[date],
    target_date: date,
    report_status: str,
    summary: Mapping[str, Any],
    *,
    config: Config,
    benchmark_path: Path | None,
    benchmark_name: str | None,
    breadth_path: Path | None,
    close_hotspots_path: Path,
    preloaded_series: tuple[list[date], dict[str, dict[str, str]], dict[str, list[Any]], str] | None = None,
    storage_note: str | None = None,
) -> dict[str, Any] | None:
    if preloaded_series is None:
        if raw_dir is None or not (raw_dir / "catalog_GN.json").is_file() or not (raw_dir / "catalog_HY.json").is_file():
            return None

    from .hotspots import (
        build_hotspot_report,
        compare_close_consistency,
        preserve_close_hotspots_for_intraday,
    )

    finished_at = datetime.fromisoformat(str(summary["finished_at"])).astimezone(SHANGHAI)
    if report_status == "intraday":
        preserved = _read_valid_close_hotspots(close_hotspots_path)
        if preserved is not None:
            close_trade_str = str(preserved.get("trade_date", ""))
            try:
                close_trade_date = date.fromisoformat(close_trade_str)
            except ValueError:
                close_trade_date = None
            if close_trade_date is not None and close_trade_date < target_date:
                same_source = None
                preserved_raw = (preserved.get("input_batch") or {}).get("raw_dir")
                if raw_dir is not None and preserved_raw and Path(preserved_raw).is_dir():
                    try:
                        same_source = compare_close_consistency(
                            Path(preserved_raw), raw_dir, close_trade_date
                        )
                    except (OSError, ValueError, KeyError):
                        same_source = None
                return preserve_close_hotspots_for_intraday(
                    preserved,
                    intraday_date=target_date,
                    intraday_raw_dir=raw_dir,
                    intraday_summary=summary,
                    same_source_check=same_source,
                    intraday_batch_label=storage_note,
                )

    return build_hotspot_report(
        raw_dir,
        calendar,
        as_of=target_date,
        report_status=report_status,
        config=config,
        benchmark_path=benchmark_path,
        benchmark_name=benchmark_name,
        breadth_path=breadth_path,
        known_at=finished_at,
        summary=summary,
        preloaded_series=preloaded_series,
        storage_note=storage_note,
    )


def _build_selection(
    raw_dir: Path | None,
    calendar: list[date],
    target_date: date,
    report_status: str,
    summary: Mapping[str, Any],
    *,
    config: Config,
    selection_path: Path | None,
    db_path: Path | None,
    benchmark_path: Path | None,
    close_selection_path: Path,
    allow_static_members_replay: bool,
    intraday_fetcher: Callable | None = None,
    benchmark_code: str = "000300",
    benchmark_market: int = 1,
    preloaded_close_series: Mapping[str, list[Any]] | None = None,
    preloaded_live_series: Mapping[str, list[Any]] | None = None,
    snapshot_capture: dict | None = None,
) -> dict[str, Any] | None:
    if preloaded_close_series is None:
        if raw_dir is None or not (raw_dir / "catalog_GN.json").is_file() or not (raw_dir / "catalog_HY.json").is_file():
            return None

    from .stock_selector import resolve_selection_for_report

    finished_at = datetime.fromisoformat(str(summary["finished_at"])).astimezone(SHANGHAI)
    return resolve_selection_for_report(
        raw_dir,
        calendar,
        as_of=target_date,
        report_status=report_status,
        selection_path=selection_path,
        close_selection_path=close_selection_path,
        db_path=db_path,
        benchmark_path=benchmark_path,
        allow_static_members_replay=allow_static_members_replay,
        known_at=finished_at,
        config=config,
        intraday_fetcher=intraday_fetcher,
        benchmark_code=benchmark_code,
        benchmark_market=benchmark_market,
        preloaded_close_series=preloaded_close_series,
        preloaded_live_series=preloaded_live_series,
        snapshot_capture=snapshot_capture,
    )


def _render(
    raw_dir: Path | None,
    calendar: list[date],
    target_date: date,
    report_status: str,
    summary: dict,
    hotspots: dict[str, Any] | None = None,
    selection: dict[str, Any] | None = None,
    *,
    market_regime: dict[str, Any] | None = None,
    sector_capital: dict[str, Any] | None = None,
    stock_charts: dict[str, Any] | None = None,
    preloaded_series_by_type: Mapping[str, list[Any]] | None = None,
    source_note: str | None = None,
) -> str:
    from .rotation_report import load_rankings, rankings_from_series, render_report

    if preloaded_series_by_type is not None:
        dates, rankings, coverage = rankings_from_series(
            preloaded_series_by_type,
            calendar,
            as_of=target_date,
            include_as_of=True,
        )
    else:
        assert raw_dir is not None
        dates, rankings, coverage = load_rankings(
            raw_dir,
            calendar,
            as_of=target_date,
            include_as_of=True,
        )
    for type_name in ("GN", "HY"):
        expected = summary["types"][type_name]["catalog_count"]
        incomplete = [
            str(day)
            for day in dates
            if coverage[type_name][day] != (expected, expected)
        ]
        if incomplete:
            raise ValueError(
                f"{type_name} 以下日期覆盖不完整：" + ",".join(incomplete)
            )
    started_at = datetime.fromisoformat(summary["started_at"]).astimezone(SHANGHAI)
    finished_at = datetime.fromisoformat(summary["finished_at"]).astimezone(SHANGHAI)
    return render_report(
        dates,
        rankings,
        coverage,
        generated_at=finished_at,
        source_note=source_note or f"数据目录：{raw_dir}",
        report_status=report_status,
        collection_started_at=started_at,
        collection_finished_at=finished_at,
        hotspots=hotspots,
        selection=selection,
        market_regime=market_regime,
        sector_capital=sector_capital,
        stock_charts=stock_charts,
    )


_TYPE_MAP = (("HY", "industry"), ("GN", "concept"))


def _sync_close_sectors_to_db(
    db_path: Path,
    provider: Any,
    calendar_values: list[date],
    close_date: date,
    *,
    now: datetime,
    bars_window: int = 65,
    config: Config,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, str]], dict[str, dict[str, str]], dict[str, list[Any]]]:
    """Incrementally sync confirmed <= close_date sector bars into DuckDB and load SectorSeries."""
    from ..storage.repository import SectorRepository
    from .sync import sync as sync_sector_daily

    close_calendar = [day for day in calendar_values if day <= close_date]
    if not close_calendar:
        raise ValueError(f"交易日历中不存在 <= {close_date.isoformat()} 的交易日")
    sync_dates = (
        close_calendar[-bars_window:]
        if len(close_calendar) > bars_window
        else close_calendar
    )
    prev_close_date = close_calendar[-2] if len(close_calendar) >= 2 else None
    load_dates = close_calendar[-max(bars_window + 1, 66):]

    db_path.parent.mkdir(parents=True, exist_ok=True)
    sync_results: dict[str, dict[str, Any]] = {}
    curr_catalogs: dict[str, dict[str, str]] = {}
    prev_catalogs: dict[str, dict[str, str]] = {}
    series_by_type: dict[str, list[Any]] = {}

    repo = SectorRepository(db_path, read_only=False)
    try:
        for type_name, sector_type in _TYPE_MAP:
            res = sync_sector_daily(
                repo,
                provider,
                sector_type,
                sync_dates,
                calendar_values,
                coverage_threshold=config.coverage_threshold,
                now=now,
            )
            sync_results[type_name] = res
            if res.get("failures"):
                raise ValueError(
                    f"{type_name} 同步存在失败板块（{len(res['failures'])} 个）："
                    + "; ".join(res["failures"][:5])
                )
            names, series_list = repo.load_sector_series_from_db(
                provider.source, sector_type, load_dates, as_of=now
            )
            as_of_map = repo.sector_catalog_map(provider.source, sector_type, as_of_date=close_date)
            curr_catalogs[type_name] = as_of_map or names
            prev_catalogs[type_name] = (
                repo.sector_catalog_map(provider.source, sector_type, as_of_date=prev_close_date)
                if prev_close_date is not None
                else {}
            )
            series_by_type[type_name] = series_list
    finally:
        repo.close()

    return sync_results, curr_catalogs, prev_catalogs, series_by_type


def _load_confirmed_close_from_db(
    db_path: Path,
    source: str,
    close_calendar: list[date],
    *,
    as_of: datetime,
    bars_window: int = 65,
) -> tuple[dict[str, dict[str, str]], dict[str, list[Any]], bool]:
    """Load confirmed T-1 sector series from DuckDB read-only. Returns (catalogs, series, ready)."""
    if not db_path.is_file() or not close_calendar:
        return {"GN": {}, "HY": {}}, {"GN": [], "HY": []}, False
    from ..storage.repository import SectorRepository

    close_date = close_calendar[-1]
    load_dates = close_calendar[-max(bars_window + 1, 66):]
    catalogs: dict[str, dict[str, str]] = {}
    series_by_type: dict[str, list[Any]] = {}
    ready = True

    repo = SectorRepository(db_path, read_only=True)
    try:
        for type_name, sector_type in _TYPE_MAP:
            names, series_list = repo.load_sector_series_from_db(
                source, sector_type, load_dates, as_of=as_of
            )
            as_of_map = repo.sector_catalog_map(source, sector_type, as_of_date=close_date)
            catalogs[type_name] = as_of_map or names
            series_by_type[type_name] = series_list
            if not as_of_map or not series_list:
                ready = False
    finally:
        repo.close()

    return catalogs, series_by_type, ready


def _overlay_intraday_sector_series(
    close_series_by_type: Mapping[str, list[Any]],
    live_catalogs: Mapping[str, dict[str, str]],
    live_bars_by_type: Mapping[str, dict[str, dict[date, dict[str, Any]]]],
    *,
    target_date: date,
    prev_close_date: date | None,
    source: str = "tdx",
) -> dict[str, list[Any]]:
    """Overlay today's live bars onto confirmed T-1 SectorSeries strictly in memory."""
    from .scoring import SectorDaily, SectorSeries

    overlaid: dict[str, list[Any]] = {}
    for type_name, sector_type in _TYPE_MAP:
        close_by_id = {
            item.sector_id: item for item in (close_series_by_type.get(type_name) or [])
        }
        catalog = live_catalogs.get(type_name) or {}
        live_bars = live_bars_by_type.get(type_name) or {}
        merged_list: list[SectorSeries] = []
        for code in sorted(catalog):
            name = catalog[code]
            hist_item = close_by_id.get(code)
            hist_bars = [
                bar for bar in (hist_item.daily if hist_item is not None else ())
                if bar.trade_date < target_date
            ]
            hist_by_day = {bar.trade_date: bar for bar in hist_bars}
            code_live = live_bars.get(code) or {}
            today_raw = code_live.get(target_date)
            if today_raw is not None:
                today_close = today_raw.get("close")
                today_amount = today_raw.get("amount")
                prior_close: float | None = None
                if prev_close_date is not None and prev_close_date in hist_by_day:
                    prior_close = hist_by_day[prev_close_date].close
                elif hist_bars:
                    prior_close = hist_bars[-1].close
                if (prior_close is None or prior_close <= 0) and prev_close_date is not None:
                    prev_raw = code_live.get(prev_close_date)
                    if prev_raw is not None:
                        prior_close = prev_raw.get("close")
                if prior_close is None or prior_close <= 0:
                    prior_close = today_raw.get("pre_close")
                pct = (
                    (today_close / prior_close - 1.0) * 100.0
                    if today_close is not None and today_close > 0 and prior_close is not None and prior_close > 0
                    else None
                )
                hist_bars.append(
                    SectorDaily(
                        trade_date=target_date,
                        close=today_close if (today_close is not None and today_close > 0) else None,
                        amount=today_amount,
                        pct_change=pct,
                    )
                )
            merged_list.append(
                SectorSeries(
                    source=source,
                    sector_type=sector_type,
                    sector_id=code,
                    sector_name=name,
                    daily=tuple(sorted(hist_bars, key=lambda b: b.trade_date)),
                )
            )
        overlaid[type_name] = merged_list
    return overlaid


def _dump_raw_snapshot(
    raw_dir: Path,
    catalogs: Mapping[str, dict[str, str]],
    series_by_type: Mapping[str, list[Any]],
) -> None:
    """Optional debug dump (--dump-raw) writing catalog_*.json and bars_*.json."""
    raw_dir.mkdir(parents=True, exist_ok=True)
    for type_name, _ in _TYPE_MAP:
        catalog = catalogs.get(type_name) or {}
        cat_rows = [{"code": code, "name": name} for code, name in sorted(catalog.items())]
        (raw_dir / f"catalog_{type_name}.json").write_text(
            json.dumps(cat_rows, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        for series in series_by_type.get(type_name) or []:
            bar_rows = [
                {
                    "datetime": bar.trade_date.isoformat(),
                    "close": bar.close,
                    "amount": bar.amount,
                }
                for bar in series.daily
            ]
            (raw_dir / f"bars_{type_name}_{series.sector_id}.json").write_text(
                json.dumps(bar_rows, ensure_ascii=False, indent=2), encoding="utf-8"
            )


DEFAULT_BENCHMARK_CSV = Path("data/benchmark_csi300.csv")
DEFAULT_BENCHMARK_NAME = "CSI300"
DEFAULT_BENCHMARK_CODE = "000300"
DEFAULT_BENCHMARK_MARKET = 1
DEFAULT_BENCHMARK_BARS = 120
DEFAULT_MEMBERS_BARS = 180


def _has_pit_members_and_stocks(
    db_path: Path,
    trade_date: date,
    *,
    source: str = "tdx",
    known_at: datetime | None = None,
) -> bool:
    """Check whether DuckDB already stores exact PIT members and stock daily bars for trade_date."""
    if not db_path.is_file():
        return False
    from ..storage.repository import SectorRepository

    repo = SectorRepository(db_path, read_only=True)
    try:
        c_df, c_pit = repo.sector_members_on_date(
            source, "concept", trade_date, as_of=known_at, allow_static_members_replay=False
        )
        i_df, i_pit = repo.sector_members_on_date(
            source, "industry", trade_date, as_of=known_at, allow_static_members_replay=False
        )
        if c_pit != "pit_exact" or i_pit != "pit_exact" or c_df.empty or i_df.empty:
            return False
        stock_df = repo.stock_daily_history(source, [trade_date], as_of=known_at)
        return not stock_df.empty
    except Exception:
        return False
    finally:
        repo.close()


def _default_benchmark_sync(
    output_path: Path,
    *,
    code: str,
    market: int,
    bars: int,
    now: datetime,
    db_path: Path | None = None,
) -> dict[str, Any]:
    from .benchmark_sync import sync_core_indices

    return sync_core_indices(
        output_path,
        db_path=db_path,
        code=code,
        market=market,
        bars=bars,
        now=now,
    )


def _ensure_market_capital_snapshot(
    db_path: Path,
    *,
    trade_date: date,
    now: datetime,
    config: Config,
    source: str = "tdx",
    quote_records_out: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Backfill today's post-close full-A market + sector capital (~1.6s) when members-sync was reused."""
    from ..storage.repository import SectorRepository
    from .members_sync import sync_market_capital_snapshot

    repo = SectorRepository(db_path, read_only=False)
    try:
        existing = repo.market_capital_on_date(source, trade_date, as_of=now)
        has_market_cap = existing is not None and existing.get("main_net_amount") is not None
        # Cold-start snapshots may have persisted IDs as names, including in overlap peers.
        def has_named_snapshot(sector_type: str) -> bool:
            rows = repo.sector_capital_on_date(source, sector_type, trade_date, as_of=now)
            return bool(rows) and all(
                row.get("sector_name") and row["sector_name"] != row["sector_id"]
                for row in rows
            )

        if has_market_cap and has_named_snapshot("industry") and has_named_snapshot("concept"):
            return {"written": False, "reason": "already_present"}
        return sync_market_capital_snapshot(
            repo,
            trade_date=trade_date,
            now=now,
            source=source,
            config=config,
            quote_records_out=quote_records_out,
        )
    except Exception as exc:
        return {"written": False, "reason": f"error:{type(exc).__name__}:{exc}"}
    finally:
        repo.close()


def _build_sector_capital_report(
    *,
    db_path: Path | None,
    calendar: list[date],
    target_date: date,
    report_status: str,
    finished_at: datetime,
    config: Config,
    close_capital_path: Path | None = None,
    intraday_snapshot: Any | None = None,
    close_quote_records: list[dict[str, Any]] | None = None,
    selection: Mapping[str, Any] | None = None,
    snapshot_capture: Mapping[str, Any] | None = None,
    source: str = "tdx",
    resonance_context_out: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Build M4-3 report payload + compact metadata summary for close (DB) or intraday (shared snapshot)."""
    if db_path is None or not db_path.is_file():
        return None, None
    from ..storage.repository import SectorRepository
    from .sector_capital import build_intraday_sector_capital_snapshot
    from .sector_capital_judge import (
        evaluate_close_sector_capital_judgment,
        evaluate_intraday_sector_capital_judgment,
    )
    from .sector_capital_report import (
        build_sector_capital_report_payload,
        extract_resonance_scores,
    )

    if report_status == "intraday":
        if intraday_snapshot is None:
            return None, None
        repo = SectorRepository(db_path, read_only=True)
        try:
            batch = build_intraday_sector_capital_snapshot(
                repo,
                intraday_snapshot,
                trade_date=target_date,
                source=source,
                as_of=finished_at,
                config=config,
                persist_intraday=False,
            )
            quote_records = getattr(intraday_snapshot, "stock_quotes", None)
            judged = evaluate_intraday_sector_capital_judgment(
                repo,
                batch,
                stock_quotes=quote_records,
                source=source,
                as_of=finished_at,
                config=config,
            )
            res_scores = extract_resonance_scores(
                selection=selection,
                snapshot_capture=snapshot_capture,
            )
            close_baseline = (
                _read_valid_close_sector_capital(close_capital_path)
                if close_capital_path is not None
                else None
            )
            if close_baseline is not None and close_baseline.get("trade_date") == target_date.isoformat():
                close_baseline = None
            if close_baseline is None:
                prior_days = [d for d in calendar if d < target_date]
                if prior_days:
                    prior_day = prior_days[-1]
                    try:
                        prior_judged, _ = evaluate_close_sector_capital_judgment(
                            repo,
                            trade_date=prior_day,
                            source=source,
                            as_of=finished_at,
                            config=config,
                            persist=False,
                        )
                        if prior_judged is not None:
                            prior_sel = (
                                selection.get("close_baseline")
                                if isinstance(selection, Mapping)
                                else None
                            )
                            prior_res = extract_resonance_scores(
                                selection=prior_sel if isinstance(prior_sel, Mapping) else None,
                                repo=repo,
                                trade_date=prior_day,
                                source=source,
                            )
                            close_baseline = build_sector_capital_report_payload(
                                prior_judged,
                                resonance_scores=prior_res,
                                repo=repo,
                                as_of=finished_at,
                            )
                    except Exception:
                        close_baseline = None

            report_payload = build_sector_capital_report_payload(
                judged,
                quote_records=quote_records,
                resonance_scores=res_scores,
                repo=repo,
                as_of=finished_at,
                close_baseline=close_baseline,
            )
            summary = {
                "mode": "intraday",
                "trade_date": target_date.isoformat(),
                "pit_members_date": batch.pit_members_date.isoformat() if batch.pit_members_date else None,
                "pit_status": batch.pit_status,
                "session_phase": batch.session_phase,
                "industry_sectors": len(batch.by_type.get("industry") or ()),
                "concept_sectors": len(batch.by_type.get("concept") or ()),
                "full_a_main_net_yi": batch.market_benchmark.to_dict().get("full_a_main_net_yi"),
                "judgment": judged.summary_dict(),
            }
            return report_payload, summary
        except Exception:
            return None, None
        finally:
            repo.close()

    # Close mode: read from DB and persist confirmed close roles when available
    repo = SectorRepository(db_path, read_only=False)
    try:
        hy_rows = repo.sector_capital_on_date(source, "industry", target_date, as_of=finished_at)
        gn_rows = repo.sector_capital_on_date(source, "concept", target_date, as_of=finished_at)
        if resonance_context_out is not None and hy_rows:
            resonance_context_out["hy_capital_rows"] = list(hy_rows)
        if not hy_rows and not gn_rows:
            return None, None
        judged, _ = evaluate_close_sector_capital_judgment(
            repo,
            trade_date=target_date,
            stock_quotes=close_quote_records or None,
            source=source,
            as_of=finished_at,
            config=config,
            persist=True,
        )
        if judged is None:
            return None, None
        if resonance_context_out is not None:
            role_avail = datetime(
                target_date.year, target_date.month, target_date.day, 16, 0, tzinfo=SHANGHAI
            )
            resonance_context_out["hy_role_rows"] = [
                j.to_daily_db_row(computed_at=judged.captured_at, available_at=role_avail)
                for j in (judged.by_type.get("industry") or ())
            ]
        res_scores = extract_resonance_scores(
            selection=selection,
            snapshot_capture=snapshot_capture,
            repo=repo,
            trade_date=target_date,
            source=source,
        )
        report_payload = build_sector_capital_report_payload(
            judged,
            quote_records=close_quote_records or None,
            resonance_scores=res_scores,
            repo=repo,
            as_of=finished_at,
        )
        summary = {
            "mode": "close",
            "trade_date": target_date.isoformat(),
            "industry_sectors": len(hy_rows),
            "concept_sectors": len(gn_rows),
            "judgment": judged.summary_dict(),
        }
        return report_payload, summary
    except Exception:
        return None, None
    finally:
        repo.close()


def _build_volume_price_watch(
    *,
    db_path: Path | None,
    calendar: list[date],
    target_date: date,
    report_status: str,
    finished_at: datetime,
    config: Config,
    close_selection_path: Path,
    intraday_snapshot: Any | None = None,
    source: str = "tdx",
    preloaded_industry_members: Mapping[str, Any] | None = None,
    preloaded_industry_names: Mapping[str, str] | None = None,
    members_digest_out: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build Top 20 volume-price watchlist strictly read-only from same-batch DB & shared intraday snapshot."""
    from .volume_price_resonance import compute_members_digest
    from .volume_price_watch import (
        make_unavailable_watch_payload,
        resolve_volume_price_watch,
        VolumePriceWatchConfig,
    )

    if db_path is None or not db_path.is_file():
        return make_unavailable_watch_payload(
            trade_date=target_date,
            report_status=report_status,
            reason="本地 DuckDB 不可用，量价形态观察榜暂不可用。",
            known_at=finished_at,
        )

    from ..cli import _df_to_members_map, _df_to_stock_bars
    from ..storage.repository import SectorRepository

    close_baseline_watch: dict[str, Any] | None = None
    if report_status == "intraday":
        close_sel_meta = _read_metadata(close_selection_path)
        if isinstance(close_sel_meta, dict):
            raw_vp = close_sel_meta.get("volume_price_watch")
            if isinstance(raw_vp, dict) and raw_vp.get("status") in ("ready", "empty"):
                close_baseline_watch = raw_vp

    repo = SectorRepository(db_path, read_only=True)
    try:
        if report_status == "close":
            hist_days = [d for d in calendar if d <= target_date][-95:]
            members_day: date | None = target_date
        else:
            hist_days = [d for d in calendar if d < target_date][-95:]
            members_day = repo.latest_pit_members_date(
                source,
                "industry",
                on_or_before=target_date,
                as_of=finished_at,
            )

        stock_df = repo.stock_daily_history(source, hist_days, as_of=finished_at)
        stock_bars = _df_to_stock_bars(stock_df) if not stock_df.empty else {}

        industry_members: dict[str, list[str]] | None = None
        industry_names: dict[str, str] | None = None
        if report_status == "close" and preloaded_industry_members is not None:
            industry_members = {str(k): list(v) for k, v in preloaded_industry_members.items()}
            if preloaded_industry_names is not None:
                industry_names = dict(preloaded_industry_names)
            elif members_day is not None:
                industry_names = repo.sector_catalog_map(
                    source, "industry", as_of_date=members_day
                ) or repo.sector_catalog_map(source, "industry")
        elif members_day is not None:
            i_df, i_pit = repo.sector_members_on_date(
                source,
                "industry",
                members_day,
                as_of=finished_at,
                allow_static_members_replay=False,
            )
            if i_pit != "missing_pit_members" and not i_df.empty:
                industry_members = _df_to_members_map(i_df)
                industry_names = repo.sector_catalog_map(
                    source, "industry", as_of_date=members_day
                ) or repo.sector_catalog_map(source, "industry")

        if members_digest_out is not None and industry_members is not None:
            members_digest_out["vp_watch_members_digest"] = compute_members_digest(industry_members)

        intraday_quotes = (
            getattr(intraday_snapshot, "stock_quotes", None)
            if (report_status == "intraday" and intraday_snapshot is not None)
            else None
        )
        quote_time = (
            getattr(intraday_snapshot, "quote_time", None)
            if (report_status == "intraday" and intraday_snapshot is not None)
            else None
        ) or finished_at

        return resolve_volume_price_watch(
            stock_bars,
            calendar,
            as_of=target_date,
            report_status=report_status,
            known_at=finished_at,
            industry_members=industry_members,
            industry_names=industry_names,
            intraday_quotes=intraday_quotes,
            quote_time=quote_time,
            close_baseline_watch=close_baseline_watch,
            config=VolumePriceWatchConfig(enable_c=getattr(config, "vp_watch_c_enabled", True)),
            include_experiment=bool(getattr(config, "vp_watch_experiment_enabled", True)),
            active_version=str(getattr(config, "vp_watch_active_version", "baseline_v1") or "baseline_v1"),
            experiment_mode=str(getattr(config, "vp_watch_experiment_mode", "filter_b_rr_1x") or "filter_b_rr_1x"),
            experiment_min_rr=float(getattr(config, "vp_watch_experiment_min_rr", 1.0)),
        )
    except Exception as exc:
        return make_unavailable_watch_payload(
            trade_date=target_date,
            report_status=report_status,
            reason=f"量价形态观察榜计算异常：{exc}",
            known_at=finished_at,
        )
    finally:
        repo.close()


def _load_frozen_pit_industry_snapshot(
    db_path: Path | None,
    *,
    source: str,
    target_date: date,
    known_at: datetime,
) -> dict[str, Any] | None:
    if db_path is None or not db_path.is_file():
        return None
    from ..storage.repository import SectorRepository

    repo = SectorRepository(db_path, read_only=True)
    try:
        return repo.pit_exact_industry_members_snapshot(source, target_date, known_at=known_at)
    except Exception:
        return None
    finally:
        repo.close()


def _build_volume_price_resonance_and_stage(
    *,
    db_path: Path | None,
    calendar: list[date],
    target_date: date,
    report_status: str,
    finished_at: datetime,
    config: Config,
    validation_status: str,
    watch_payload: Mapping[str, Any] | None,
    frozen_industry_snapshot: Mapping[str, Any] | None,
    resonance_context: Mapping[str, Any],
    vp_watch_members_digest: str | None,
    m4_members_digest: str | None,
    runner_batch_path: Path,
    close_selection_path: Path,
    output: Path,
    metadata_path: Path,
    selection_path: Path,
    source: str = "tdx",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build Volume-Price x Sector-Capital Resonance payload & stage formal close run (isolated)."""
    from ..storage.repository import SectorRepository
    from .volume_price_resonance import (
        VP_RESONANCE_ROLE_MODEL_VERSION,
        VP_RESONANCE_RULE_VERSION,
        build_volume_price_resonance,
    )
    from .vp_stock_flow import attach_close_observations, attach_stock_flow_review
    from .volume_price_resonance_tracking import (
        build_confirmed_resonance_review,
        record_resonance_exclusion,
        stage_resonance_run,
    )

    if report_status != "close":
        confirmed_review: dict[str, Any] | None = None
        if db_path is not None and db_path.is_file():
            try:
                confirmed_review = build_confirmed_resonance_review(
                    db_path,
                    source=source,
                    rule_version=VP_RESONANCE_RULE_VERSION,
                    as_of=target_date,
                    calendar=calendar,
                    update_pending=False,
                )
            except Exception:
                confirmed_review = None
        if confirmed_review is None or confirmed_review.get("status") == "unavailable":
            close_sel_meta = _read_metadata(close_selection_path)
            if isinstance(close_sel_meta, dict):
                raw_res = close_sel_meta.get("volume_price_resonance")
                if isinstance(raw_res, dict) and isinstance(raw_res.get("review"), dict):
                    confirmed_review = raw_res["review"]
        payload = build_volume_price_resonance(
            watch_payload=watch_payload,
            source=source,
            trade_date=target_date,
            report_status=report_status,
            known_at=finished_at,
            validation_status=validation_status,
            runner_batch_path=str(runner_batch_path),
            min_capital_coverage=float(getattr(config, "sector_capital_min_coverage", 0.80)),
            prior_confirmed_review=confirmed_review,
        )
        attach_stock_flow_review(payload, db_path, calendar)
        return payload, {"status": "read_only", "reason": "盘中仅展示最近已确认收盘回顾"}

    # Close mode: read prior confirmed review BEFORE staging today's run (never includes unconfirmed runs)
    prior_review: dict[str, Any] | None = None
    if db_path is not None and db_path.is_file():
        try:
            prior_review = build_confirmed_resonance_review(
                db_path,
                source=source,
                rule_version=VP_RESONANCE_RULE_VERSION,
                as_of=target_date,
                known_at=finished_at,
                calendar=calendar,
                update_pending=True,
            )
        except Exception as exc:
            prior_review = {
                "schema_version": 1,
                "rule_version": VP_RESONANCE_RULE_VERSION,
                "source": source,
                "as_of": target_date.isoformat(),
                "status": "unavailable",
                "reason": f"review_error:{type(exc).__name__}",
                "published_run_count": 0,
                "exclusion_day_counts": {},
                "horizons": {},
            }

    hy_capital_rows = resonance_context.get("hy_capital_rows")
    hy_role_rows = resonance_context.get("hy_role_rows")
    if (hy_capital_rows is None or hy_role_rows is None) and db_path is not None and db_path.is_file():
        repo = SectorRepository(db_path, read_only=True)
        try:
            if hy_capital_rows is None:
                hy_capital_rows = repo.sector_capital_on_date(
                    source, "industry", target_date, as_of=finished_at
                )
            if hy_role_rows is None:
                hy_role_rows = repo.sector_capital_roles_on_date(
                    source,
                    "industry",
                    target_date,
                    model_version=VP_RESONANCE_ROLE_MODEL_VERSION,
                    as_of=finished_at,
                )
        finally:
            repo.close()

    payload = build_volume_price_resonance(
        watch_payload=watch_payload,
        source=source,
        trade_date=target_date,
        report_status="close",
        known_at=finished_at,
        validation_status=validation_status,
        industry_members_snapshot=frozen_industry_snapshot,
        capital_rows=hy_capital_rows,
        role_rows=hy_role_rows,
        vp_watch_members_digest=vp_watch_members_digest,
        m4_members_digest=m4_members_digest,
        runner_batch_path=str(runner_batch_path),
        min_capital_coverage=float(getattr(config, "sector_capital_min_coverage", 0.80)),
        review=prior_review,
    )

    attach_stock_flow_review(payload, db_path, calendar)
    attach_close_observations(payload, resonance_context, hy_capital_rows)
    tracking_info: dict[str, Any] = {
        "status": "preview_only",
        "reason": payload.get("status_reason"),
        "source": source,
        "trade_date": target_date.isoformat(),
        "rule_version": payload.get("rule_version"),
        "content_digest": payload.get("content_digest"),
        "watch_fingerprint": payload.get("watch_fingerprint"),
    }
    if db_path is not None and db_path.is_file():
        try:
            if payload.get("formal_eligible"):
                tracking_info = stage_resonance_run(
                    db_path,
                    payload,
                    output=output,
                    metadata_path=metadata_path,
                    selection_path=selection_path,
                    now=finished_at,
                )
            else:
                record_resonance_exclusion(db_path, payload, now=finished_at)
        except Exception as exc:
            tracking_info = {
                "status": "error",
                "reason": f"共振榜暂存失败：{exc}",
                "source": source,
                "trade_date": target_date.isoformat(),
                "rule_version": payload.get("rule_version"),
                "content_digest": payload.get("content_digest"),
            }
    if tracking_info.get("stock_capital_digest_changed"):
        payload["stock_capital_digest_changed"] = True
    return payload, tracking_info


def _build_stock_charts(
    *,
    db_path: Path | None,
    target_date: date,
    report_status: str,
    finished_at: datetime,
    config: Config,
    sector_capital: dict[str, Any] | None = None,
    selection: dict[str, Any] | None = None,
    intraday_snapshot: Any | None = None,
    source: str = "tdx",
) -> dict[str, Any] | None:
    """Build compact M4-4 K-line + MA5/10/20/60 + QFQ chart bundle for linked report stocks."""
    if db_path is None or not db_path.is_file():
        return None
    codes: set[str] = set()
    if isinstance(sector_capital, dict):
        stocks_map = sector_capital.get("stocks")
        if isinstance(stocks_map, dict):
            codes.update(str(k).strip() for k in stocks_map.keys() if str(k).strip())
        close_base = sector_capital.get("close_baseline")
        if isinstance(close_base, dict) and isinstance(close_base.get("stocks"), dict):
            codes.update(str(k).strip() for k in close_base["stocks"].keys() if str(k).strip())
    if isinstance(selection, dict):
        for item in selection.get("candidate_stocks") or ():
            if isinstance(item, dict):
                c = str(item.get("stock_code") or item.get("code") or "").strip()
                if c:
                    codes.add(c)
        vp_watch = selection.get("volume_price_watch")
        if isinstance(vp_watch, dict):
            for item in vp_watch.get("items") or ():
                if isinstance(item, dict):
                    c = str(item.get("stock_code") or item.get("code") or "").strip()
                    if c:
                        codes.add(c)
            vp_exp = vp_watch.get("experiment")
            if isinstance(vp_exp, dict):
                for item in vp_exp.get("items") or ():
                    if isinstance(item, dict):
                        c = str(item.get("stock_code") or item.get("code") or "").strip()
                        if c:
                            codes.add(c)
    if not codes:
        return None

    from ..storage.repository import SectorRepository
    from .stock_chart import build_stock_chart_bundle

    intraday_quotes = None
    if report_status == "intraday" and intraday_snapshot is not None:
        raw_quotes = getattr(intraday_snapshot, "stock_quotes", None)
        if raw_quotes:
            intraday_quotes = raw_quotes

    repo = SectorRepository(db_path, read_only=True)
    try:
        bundle = build_stock_chart_bundle(
            repo,
            sorted(codes),
            trade_date=target_date,
            as_of=finished_at,
            source=source,
            max_bars=max(60, int(getattr(config, "stock_chart_history_bars", 180))),
            intraday_quotes=intraday_quotes,
            report_status=report_status,
        )
        if not (bundle.get("s") or {}):
            return None
        return bundle
    except Exception:
        return None
    finally:
        repo.close()


def _build_sector_capital_summary(
    *,
    db_path: Path | None,
    target_date: date,
    report_status: str,
    finished_at: datetime,
    config: Config,
    intraday_snapshot: Any | None = None,
    source: str = "tdx",
) -> dict[str, Any] | None:
    """Backward-compatible helper returning only the compact M4-2 summary dict."""
    _, summary = _build_sector_capital_report(
        db_path=db_path,
        calendar=[target_date],
        target_date=target_date,
        report_status=report_status,
        finished_at=finished_at,
        config=config,
        intraday_snapshot=intraday_snapshot,
        source=source,
    )
    return summary


def _build_market_regime(
    *,
    db_path: Path | None,
    calendar: list[date],
    target_date: date,
    report_status: str,
    finished_at: datetime,
    config: Config,
    close_regime_path: Path,
    intraday_snapshot: Any | None = None,
    intraday_hy_series: list[Any] | None = None,
    force_check: bool = False,
    source: str = "tdx",
) -> dict[str, Any] | None:
    """Build close (persisted) or intraday (strictly in-memory) TDX market regime score."""
    if db_path is None or not db_path.is_file():
        return None
    from ..storage.repository import SectorRepository
    from .intraday_selection import compute_intraday_projection
    from .market_regime import (
        ALL_CORE_CODES,
        build_close_market_regime,
        build_intraday_market_regime,
    )

    if report_status == "close":
        repo = SectorRepository(db_path, read_only=False)
        try:
            latest_idx = repo.latest_index_dates(source, ALL_CORE_CODES, as_of=finished_at)
            if not latest_idx and not force_check:
                return None
            return build_close_market_regime(
                repo,
                target_date,
                trading_days=calendar,
                known_at=finished_at,
                config=config,
                source=source,
                persist=True,
            )
        finally:
            repo.close()

    # Intraday: strictly read-only DB access + in-memory snapshot
    if intraday_snapshot is None:
        return None
    repo = SectorRepository(db_path, read_only=True)
    try:
        latest_idx = repo.latest_index_dates(source, ALL_CORE_CODES, as_of=finished_at)
        has_live_idx = bool(getattr(intraday_snapshot, "index_bars", None))
        if not latest_idx and not has_live_idx:
            return None
        close_anchor = _read_valid_close_regime(close_regime_path)
        if close_anchor is None:
            prior_days = [d for d in calendar if d < target_date]
            if prior_days:
                try:
                    close_anchor = build_close_market_regime(
                        repo,
                        prior_days[-1],
                        trading_days=calendar,
                        known_at=finished_at,
                        config=config,
                        source=source,
                        persist=False,
                    )
                except Exception:
                    close_anchor = None
        projection = compute_intraday_projection(getattr(intraday_snapshot, "quote_time", finished_at))
        return build_intraday_market_regime(
            repo,
            intraday_snapshot,
            intraday_hy_series or [],
            target_date=target_date,
            trading_days=calendar,
            projection=projection,
            close_anchor=close_anchor,
            known_at=finished_at,
            config=config,
            source=source,
        )
    finally:
        repo.close()


def _default_members_sync(
    db_path: Path,
    *,
    trade_date: date,
    trading_days: list[date],
    bars: int,
    raw_snapshot_dir: Path,
    now: datetime,
    source: str = "tdx",
    config: Config | None = None,
    quote_records_out: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    from ..storage.repository import SectorRepository
    from .members_sync import sync_members_and_stocks

    db_path.parent.mkdir(parents=True, exist_ok=True)
    repo = SectorRepository(db_path, read_only=False)
    try:
        return sync_members_and_stocks(
            repo,
            trade_date=trade_date,
            trading_days=trading_days,
            source=source,
            bars=bars,
            now=now,
            raw_snapshot_dir=raw_snapshot_dir,
            config=config,
            quote_records_out=quote_records_out,
        )
    finally:
        repo.close()


def run(
    output: Path,
    metadata_path: Path,
    data_root: Path,
    *,
    now: datetime | None = None,
    calendar: Iterable[date] | None = None,
    probe_fn: Callable | None = None,
    sector_provider: Any | None = None,
    use_duckdb_sectors: bool | None = None,
    dump_raw: bool = False,
    benchmark_path: Path | None = None,
    benchmark_name: str | None = None,
    breadth_path: Path | None = None,
    hotspots_output: Path | None = None,
    close_hotspots_path: Path | None = None,
    selection_path: Path | None = None,
    db_path: Path | None = None,
    selection_output: Path | None = None,
    close_selection_path: Path | None = None,
    allow_static_members_replay: bool = False,
    config: Config | None = None,
    auto_sync_close: bool = False,
    force: bool = False,
    force_members_sync: bool = False,
    benchmark_code: str = DEFAULT_BENCHMARK_CODE,
    benchmark_market: int = DEFAULT_BENCHMARK_MARKET,
    benchmark_bars: int = DEFAULT_BENCHMARK_BARS,
    members_bars: int = DEFAULT_MEMBERS_BARS,
    members_raw_dir: Path | None = None,
    benchmark_sync_fn: Callable | None = None,
    members_sync_fn: Callable | None = None,
    intraday_fetcher: Callable | None = None,
    enforce_catalog_floor: bool | None = None,
) -> dict:
    now = _shanghai(now)
    cfg = config or Config()
    calendar_values = sorted(set(calendar if calendar is not None else trading_dates()))
    decision = decide(now, calendar_values, output, metadata_path)

    previous = _valid_any_cached_report(output, metadata_path)
    if previous and previous.get("selection_tracking", {}).get("run_id"):
        try:
            publication(db_path or Path(cfg.db_path), previous, confirm=True)
        except Exception as exc:
            print(f"上次快照确认失败：{exc}", file=sys.stderr)
    if getattr(cfg, "vp_resonance_enabled", True):
        try:
            from .volume_price_resonance_tracking import reconcile_resonance_on_startup

            reconcile_resonance_on_startup(
                db_path or Path(cfg.db_path),
                output=output,
                metadata_path=metadata_path,
                previous_metadata=previous,
                isolate_unprovable=False,
                now=now,
            )
        except Exception as exc:
            print(f"上次共振榜快照核验失败：{exc}", file=sys.stderr)

    if decision.action == "reuse" and decision.report_status == "close" and auto_sync_close:
        cached_meta = _read_metadata(metadata_path) or {}
        if cached_meta.get("selection_pit_status") != "pit_exact" and decision.target_date == now.date():
            decision = Decision(
                "generate",
                "close",
                decision.target_date,
                "已有盘后报告缺少完整双板块点时数据，重新补齐并生成",
            )

    # Rebuild only today's report. Historical close snapshots remain immutable.
    if decision.action == "reuse" and decision.target_date == now.date() and previous:
        from .volume_price_watch import VP_WATCH_CONFIG_VERSION

        cached_watch = previous.get("volume_price_watch_summary")
        if cached_watch and (
            cached_watch.get("config_version") != VP_WATCH_CONFIG_VERSION
            or cached_watch.get("requested_c_enabled") != getattr(cfg, "vp_watch_c_enabled", True)
        ):
            decision = Decision("generate", decision.report_status, decision.target_date, "量价观察规则已更新")

    if force and decision.action == "reuse" and decision.target_date == now.date():
        decision = Decision(
            "generate",
            decision.report_status,
            decision.target_date,
            f"强制刷新当日{('盘后' if decision.report_status == 'close' else '盘中')}报告",
        )

    if decision.action != "generate":
        return {"action": decision.action, "message": decision.message, "output": str(output)}

    stamp = now.strftime("%Y%m%d-%H%M%S-%f")
    probe_dir = data_root / f"tdx-report-{stamp}"
    old_valid = previous is not None
    resolved_hotspots_output = hotspots_output or output.with_name(f"{output.stem}-hotspots.json")
    resolved_close_hotspots = close_hotspots_path or output.with_name(f"{output.stem}-hotspots-close.json")
    resolved_selection_output = selection_output or output.with_name(f"{output.stem}-selection.json")
    resolved_close_selection = close_selection_path or output.with_name(f"{output.stem}-selection-close.json")
    review_path = output.with_name(f"{output.stem}-selection-review.json")
    capture = {}
    resolved_regime_output = output.with_name(f"{output.stem}-regime.json")
    resolved_close_regime = output.with_name(f"{output.stem}-regime-close.json")
    resolved_capital_output = output.with_name(f"{output.stem}-capital.json")
    resolved_close_capital = output.with_name(f"{output.stem}-capital-close.json")
    close_quote_records_box: list[dict[str, Any]] = []

    use_duckdb = (probe_fn is None) if use_duckdb_sectors is None else (use_duckdb_sectors and probe_fn is None)
    effective_benchmark_path = benchmark_path
    effective_benchmark_name = benchmark_name
    effective_db_path = db_path or (Path(cfg.db_path) if use_duckdb else None)
    benchmark_sync_info: dict[str, Any] | None = None
    members_sync_info: dict[str, Any] | None = None
    members_sync_validation: dict[str, Any] | None = None
    sector_sync_info: dict[str, Any] | None = None
    validation_path: Path | None = None
    data_validation: dict[str, Any] | None = None
    is_default_source = probe_fn is None and sector_provider is None
    effective_enforce_floor = (
        is_default_source if enforce_catalog_floor is None else enforce_catalog_floor
    )

    # Share one in-memory intraday snapshot across selection and market_regime
    shared_intraday_snapshot_box: list[Any] = []
    effective_intraday_fetcher = intraday_fetcher
    if decision.report_status == "intraday":
        def _memoized_intraday_fetcher(*args: Any, **kwargs: Any) -> Any:
            if shared_intraday_snapshot_box:
                return shared_intraday_snapshot_box[0]
            if intraday_fetcher is not None:
                snap = intraday_fetcher(*args, **kwargs)
            else:
                from .intraday_selection import fetch_intraday_market_snapshot

                snap = fetch_intraday_market_snapshot(*args, **kwargs)
            shared_intraday_snapshot_box.append(snap)
            return snap

        effective_intraday_fetcher = _memoized_intraday_fetcher

    prev_close_raw_dir: Path | None = None
    prev_close_hotspots = _read_valid_close_hotspots(resolved_close_hotspots)
    if prev_close_hotspots is not None:
        prev_raw_str = (prev_close_hotspots.get("input_batch") or {}).get("raw_dir")
        if prev_raw_str:
            candidate_dir = Path(prev_raw_str)
            if candidate_dir.is_dir() and candidate_dir.resolve() != (probe_dir / "raw").resolve():
                prev_close_raw_dir = candidate_dir

    try:
        if auto_sync_close and decision.report_status == "close" and decision.target_date is not None:
            effective_benchmark_path = benchmark_path or (
                Path(cfg.benchmark_csv) if cfg.benchmark_csv else DEFAULT_BENCHMARK_CSV
            )
            effective_benchmark_name = benchmark_name or (
                cfg.benchmark_name if cfg.benchmark_name != "configured_benchmark" else DEFAULT_BENCHMARK_NAME
            )
            effective_db_path = db_path or Path(cfg.db_path)

            if benchmark_sync_fn is not None:
                benchmark_sync_info = benchmark_sync_fn(
                    effective_benchmark_path,
                    code=benchmark_code,
                    market=benchmark_market,
                    bars=benchmark_bars,
                    now=now,
                )
            else:
                benchmark_sync_info = _default_benchmark_sync(
                    effective_benchmark_path,
                    code=benchmark_code,
                    market=benchmark_market,
                    bars=benchmark_bars,
                    now=now,
                    db_path=effective_db_path,
                )

            resolved_members_dir = members_raw_dir or (
                data_root / f"members-{decision.target_date.strftime('%Y%m%d')}"
            )
            already_synced = (
                not force_members_sync
                and _has_pit_members_and_stocks(
                    effective_db_path, decision.target_date, source="tdx", known_at=now
                )
            )
            if already_synced:
                members_sync_info = {
                    "action": "reused",
                    "trade_date": decision.target_date.isoformat(),
                    "db_path": str(effective_db_path),
                    "pit_status": "pit_exact",
                }
                if members_sync_fn is None:
                    cap_res = _ensure_market_capital_snapshot(
                        effective_db_path,
                        trade_date=decision.target_date,
                        now=now,
                        config=cfg,
                        quote_records_out=close_quote_records_box,
                    )
                    if cap_res is not None:
                        members_sync_info["market_capital_sync"] = cap_res
            else:
                if members_sync_fn is not None:
                    sync_res = members_sync_fn(
                        effective_db_path,
                        trade_date=decision.target_date,
                        trading_days=calendar_values,
                        bars=members_bars,
                        raw_snapshot_dir=resolved_members_dir,
                        now=now,
                    )
                else:
                    sync_res = _default_members_sync(
                        effective_db_path,
                        trade_date=decision.target_date,
                        trading_days=calendar_values,
                        bars=members_bars,
                        raw_snapshot_dir=resolved_members_dir,
                        now=now,
                        config=cfg,
                        quote_records_out=close_quote_records_box,
                    )
                if isinstance(sync_res.get("validation"), dict):
                    members_sync_validation = sync_res["validation"]
                elif sync_res.get("types"):
                    members_sync_validation = validate_members_sync_result(sync_res, config=cfg)
                if (
                    members_sync_validation is not None
                    and members_sync_validation.get("status") == "block"
                ):
                    data_validation = build_run_validation_report(
                        [members_sync_validation],
                        target_date=decision.target_date,
                        report_status=decision.report_status,
                        checked_at=now,
                    )
                    validation_path = probe_dir / "validation.json"
                    _atomic_write(
                        validation_path,
                        json.dumps(data_validation, ensure_ascii=False, indent=2).encode("utf-8"),
                    )
                    raise ValueError(
                        "members-sync 数据体检阻断："
                        + "；".join(members_sync_validation.get("errors") or [])
                    )
                if (
                    sync_res.get("stocks_succeeded", 0) == 0
                    or sync_res.get("breadth_rows_written", 0) == 0
                ):
                    raise RuntimeError("members-sync 未写入有效的个股日线或板块广度数据")
                members_sync_info = {
                    "action": "synced",
                    "trade_date": decision.target_date.isoformat(),
                    "db_path": str(effective_db_path),
                    "pit_status": sync_res.get("pit_status", "pit_exact"),
                    "stocks_succeeded": sync_res.get("stocks_succeeded"),
                    "stocks_failed": sync_res.get("stocks_failed", 0),
                    "stocks_incremental": sync_res.get("stocks_incremental", 0),
                    "stocks_full_refreshed": sync_res.get("stocks_full_refreshed", 0),
                    "stocks_ex_rights_refreshed": sync_res.get("stocks_ex_rights_refreshed", 0),
                    "breadth_rows_written": sync_res.get("breadth_rows_written"),
                    "raw_dir": str(resolved_members_dir),
                }
                if isinstance(sync_res.get("sector_capital"), dict):
                    members_sync_info["sector_capital"] = sync_res["sector_capital"]

        if use_duckdb:
            assert effective_db_path is not None
            assert decision.target_date is not None
            from .hotspots import compute_catalog_fingerprint

            active_provider = sector_provider
            owns_provider = False
            if active_provider is None:
                from ..providers import get_provider

                active_provider = get_provider(
                    "tdx",
                    interval=cfg.tdx_request_interval,
                    retries=cfg.tdx_request_retries,
                )
                owns_provider = True

            collection_started = now
            try:
                if decision.report_status == "close":
                    sync_results, curr_catalogs, prev_catalogs, close_series_by_type = (
                        _sync_close_sectors_to_db(
                            effective_db_path,
                            active_provider,
                            calendar_values,
                            decision.target_date,
                            now=now,
                            bars_window=65,
                            config=cfg,
                        )
                    )
                    close_calendar = [d for d in calendar_values if d <= decision.target_date]
                    close_catalogs = curr_catalogs
                    render_series_by_type = close_series_by_type
                    live_series_by_type = None
                    collection_finished = _shanghai(datetime.now(SHANGHAI)) if sector_provider is None else now
                    summary = {
                        "started_at": collection_started.isoformat(),
                        "finished_at": collection_finished.isoformat(),
                        "storage_mode": "duckdb",
                        "db_path": str(effective_db_path),
                        "types": {
                            type_name: {
                                "catalog_count": len(curr_catalogs[type_name]),
                                "duplicate_codes": [],
                                "requested": len(curr_catalogs[type_name]),
                                "successful": len(curr_catalogs[type_name]),
                                "failed": len(sync_results[type_name].get("failures") or []),
                                "coverage": 1.0 if curr_catalogs[type_name] else 0.0,
                                "bars_with_duplicate_dates": 0,
                                "bars_with_invalid_ohlc": 0,
                                "bars_with_missing_prices": 0,
                                "fetched_sectors": sync_results[type_name].get("fetched_sectors", 0),
                                "skipped_sectors": sync_results[type_name].get("skipped_sectors", 0),
                                "bars_written": sync_results[type_name].get("bars", 0),
                            }
                            for type_name in ("GN", "HY")
                        },
                    }
                    sector_sync_info = {
                        "storage_mode": "duckdb",
                        "db_path": str(effective_db_path),
                        "GN": {
                            "bars": sync_results["GN"].get("bars", 0),
                            "fetched_sectors": sync_results["GN"].get("fetched_sectors", 0),
                            "skipped_sectors": sync_results["GN"].get("skipped_sectors", 0),
                        },
                        "HY": {
                            "bars": sync_results["HY"].get("bars", 0),
                            "fetched_sectors": sync_results["HY"].get("fetched_sectors", 0),
                            "skipped_sectors": sync_results["HY"].get("skipped_sectors", 0),
                        },
                    }
                else:
                    close_calendar = [d for d in calendar_values if d < decision.target_date]
                    close_day = close_calendar[-1] if close_calendar else None
                    if close_day is None:
                        raise ValueError("交易日历中缺少 T-1 收盘交易日，无法进行盘中叠加")
                    close_catalogs, close_series_by_type, db_ready = _load_confirmed_close_from_db(
                        effective_db_path,
                        active_provider.source,
                        close_calendar,
                        as_of=now,
                        bars_window=65,
                    )
                    if not db_ready:
                        _, close_catalogs, _, close_series_by_type = _sync_close_sectors_to_db(
                            effective_db_path,
                            active_provider,
                            calendar_values,
                            close_day,
                            now=now,
                            bars_window=65,
                            config=cfg,
                        )
                    live_catalogs: dict[str, dict[str, str]] = {}
                    live_bars_by_type: dict[str, dict[str, dict[date, dict[str, Any]]]] = {}
                    live_stats: dict[str, dict[str, Any]] = {}
                    for type_name, sector_type in _TYPE_MAP:
                        cat_map, bars_map, stats = active_provider.fetch_intraday_bars(
                            sector_type,
                            target_date=decision.target_date,
                            count=2,
                        )
                        live_catalogs[type_name] = cat_map
                        live_bars_by_type[type_name] = bars_map
                        live_stats[type_name] = stats
                    collection_finished = _shanghai(datetime.now(SHANGHAI)) if sector_provider is None else now
                    summary = {
                        "started_at": collection_started.isoformat(),
                        "finished_at": collection_finished.isoformat(),
                        "storage_mode": "duckdb+intraday_overlay",
                        "db_path": str(effective_db_path),
                        "types": {
                            type_name: {
                                k: live_stats[type_name][k]
                                for k in (
                                    "catalog_count",
                                    "duplicate_codes",
                                    "requested",
                                    "successful",
                                    "failed",
                                    "coverage",
                                    "bars_with_duplicate_dates",
                                    "bars_with_invalid_ohlc",
                                    "bars_with_missing_prices",
                                )
                            }
                            for type_name in ("GN", "HY")
                        },
                    }
                    curr_catalogs = live_catalogs
                    prev_catalogs = close_catalogs
                    live_series_by_type = _overlay_intraday_sector_series(
                        close_series_by_type,
                        live_catalogs,
                        live_bars_by_type,
                        target_date=decision.target_date,
                        prev_close_date=close_day,
                        source=active_provider.source,
                    )
                    render_series_by_type = live_series_by_type
            finally:
                if owns_provider and hasattr(active_provider, "close"):
                    active_provider.close()

            validate_probe_summary(summary)
            raw_dir_for_run: Path | None = None
            if dump_raw:
                raw_dir_for_run = probe_dir / "raw"
                _dump_raw_snapshot(raw_dir_for_run, curr_catalogs, render_series_by_type)

            close_fingerprint = compute_catalog_fingerprint(close_catalogs)
            preloaded_hotspots = (
                close_calendar,
                close_catalogs,
                close_series_by_type,
                close_fingerprint,
            )
            storage_note = (
                f"duckdb:{effective_db_path}"
                if decision.report_status == "close"
                else f"duckdb:{effective_db_path}+intraday_overlay"
            )
            hotspots = _build_hotspots(
                raw_dir_for_run,
                calendar_values,
                decision.target_date,
                decision.report_status,
                summary,
                config=cfg,
                benchmark_path=effective_benchmark_path,
                benchmark_name=effective_benchmark_name,
                breadth_path=breadth_path,
                close_hotspots_path=resolved_close_hotspots,
                preloaded_series=preloaded_hotspots,
                storage_note=storage_note,
            )
            selection = _build_selection(
                raw_dir_for_run,
                calendar_values,
                decision.target_date,
                decision.report_status,
                summary,
                config=cfg,
                selection_path=selection_path,
                db_path=effective_db_path,
                benchmark_path=effective_benchmark_path,
                close_selection_path=resolved_close_selection,
                allow_static_members_replay=allow_static_members_replay,
                intraday_fetcher=effective_intraday_fetcher,
                benchmark_code=benchmark_code,
                benchmark_market=benchmark_market,
                preloaded_close_series=close_series_by_type,
                preloaded_live_series=live_series_by_type,
                snapshot_capture=capture if decision.report_status == "close" else None,
            )
            catalog_drift_check = validate_catalog_drift_from_maps(
                curr_catalogs,
                prev_catalogs if any(prev_catalogs.values()) else None,
                config=cfg,
                enforce_min_floor=effective_enforce_floor,
            )
            render_source_note = (
                f"DuckDB：{effective_db_path}"
                if decision.report_status == "close"
                else f"DuckDB：{effective_db_path}（盘中实时叠加）"
            )
        else:
            if probe_fn is None:
                from sector_rotation.benchmarks.tdx_p0_probe import probe

                probe_fn = probe
            if decision.report_status == "intraday" and prev_close_raw_dir is not None:
                summary = probe_fn(
                    probe_dir,
                    ("HY", "GN"),
                    bars=65,
                    base_raw_dir=prev_close_raw_dir,
                    incremental_bars=2,
                )
            else:
                summary = probe_fn(probe_dir, ("HY", "GN"), bars=65)
            validate_probe_summary(summary)
            raw_dir_for_run = probe_dir / "raw"
            render_series_by_type = None
            render_source_note = None
            hotspots = _build_hotspots(
                raw_dir_for_run,
                calendar_values,
                decision.target_date,
                decision.report_status,
                summary,
                config=cfg,
                benchmark_path=effective_benchmark_path,
                benchmark_name=effective_benchmark_name,
                breadth_path=breadth_path,
                close_hotspots_path=resolved_close_hotspots,
            )
            selection = _build_selection(
                raw_dir_for_run,
                calendar_values,
                decision.target_date,
                decision.report_status,
                summary,
                config=cfg,
                selection_path=selection_path,
                db_path=effective_db_path,
                benchmark_path=effective_benchmark_path,
                close_selection_path=resolved_close_selection,
                allow_static_members_replay=allow_static_members_replay,
                intraday_fetcher=effective_intraday_fetcher,
                benchmark_code=benchmark_code,
                benchmark_market=benchmark_market,
            )
            catalog_drift_check = validate_catalog_drift(
                raw_dir_for_run,
                prev_close_raw_dir,
                config=cfg,
                enforce_min_floor=effective_enforce_floor,
            )

        finished_at = datetime.fromisoformat(summary["finished_at"]).astimezone(SHANGHAI)
        live_hy_for_regime: list[Any] | None = None
        if render_series_by_type is not None:
            live_hy_for_regime = list(render_series_by_type.get("HY") or [])
        elif raw_dir_for_run is not None and decision.report_status == "intraday":
            try:
                from .hotspots import load_probe_series

                _, _, loaded_series, _ = load_probe_series(
                    raw_dir_for_run, calendar_values, as_of=decision.target_date, include_as_of=True
                )
                live_hy_for_regime = list(loaded_series.get("HY") or [])
            except Exception:
                live_hy_for_regime = None

        intraday_snap_for_regime = (
            shared_intraday_snapshot_box[0] if shared_intraday_snapshot_box else None
        )
        market_regime = _build_market_regime(
            db_path=effective_db_path,
            calendar=calendar_values,
            target_date=decision.target_date,
            report_status=decision.report_status,
            finished_at=finished_at,
            config=cfg,
            close_regime_path=resolved_close_regime,
            intraday_snapshot=intraday_snap_for_regime,
            intraday_hy_series=live_hy_for_regime,
            force_check=bool(
                benchmark_sync_info is not None
                and benchmark_sync_info.get("index_rows_written") is not None
            ),
        )
        vp_resonance_enabled = bool(getattr(cfg, "vp_resonance_enabled", True))
        frozen_industry_snapshot: dict[str, Any] | None = None
        if vp_resonance_enabled and decision.report_status == "close":
            frozen_industry_snapshot = _load_frozen_pit_industry_snapshot(
                effective_db_path,
                source="tdx",
                target_date=decision.target_date,
                known_at=finished_at,
            )
        resonance_context_box: dict[str, Any] = {}
        if isinstance(members_sync_info, dict):
            sc_info = members_sync_info.get("sector_capital")
            if not isinstance(sc_info, dict):
                mc_info = members_sync_info.get("market_capital_sync")
                if isinstance(mc_info, dict):
                    sc_info = mc_info.get("sector_capital")
            if isinstance(sc_info, dict) and sc_info.get("industry_members_digest"):
                resonance_context_box["m4_members_digest"] = str(sc_info["industry_members_digest"])
                if sc_info.get("written") and sc_info.get("quote_batch_digest"):
                    resonance_context_box.update(
                        close_quotes=close_quote_records_box,
                        quote_batch_digest=sc_info["quote_batch_digest"],
                        quote_captured_at=sc_info.get("quote_captured_at"),
                    )
        vp_watch_members_digest_box: dict[str, Any] = {}

        sector_capital, sector_capital_summary = _build_sector_capital_report(
            db_path=effective_db_path,
            calendar=calendar_values,
            target_date=decision.target_date,
            report_status=decision.report_status,
            finished_at=finished_at,
            config=cfg,
            close_capital_path=resolved_close_capital,
            intraday_snapshot=intraday_snap_for_regime,
            close_quote_records=close_quote_records_box or None,
            selection=selection,
            snapshot_capture=capture,
            resonance_context_out=resonance_context_box if vp_resonance_enabled else None,
        )
        volume_price_watch: dict[str, Any] | None = None
        if selection is not None:
            try:
                preloaded_hy_members = (
                    frozen_industry_snapshot.get("members_by_sector")
                    if (
                        isinstance(frozen_industry_snapshot, dict)
                        and frozen_industry_snapshot.get("is_single_group")
                        and frozen_industry_snapshot.get("status") == "ok"
                    )
                    else None
                )
                preloaded_hy_names = (
                    frozen_industry_snapshot.get("sector_names")
                    if preloaded_hy_members is not None
                    else None
                )
                volume_price_watch = _build_volume_price_watch(
                    db_path=effective_db_path,
                    calendar=calendar_values,
                    target_date=decision.target_date,
                    report_status=decision.report_status,
                    finished_at=finished_at,
                    config=cfg,
                    close_selection_path=resolved_close_selection,
                    intraday_snapshot=intraday_snap_for_regime,
                    preloaded_industry_members=preloaded_hy_members,
                    preloaded_industry_names=preloaded_hy_names,
                    members_digest_out=vp_watch_members_digest_box if vp_resonance_enabled else None,
                )
            except Exception as exc:
                from .volume_price_watch import make_unavailable_watch_payload

                volume_price_watch = make_unavailable_watch_payload(
                    trade_date=decision.target_date,
                    report_status=decision.report_status,
                    reason=f"量价形态观察榜生成失败：{exc}",
                    known_at=finished_at,
                )
            selection["volume_price_watch"] = volume_price_watch
            if (
                decision.report_status == "intraday"
                and isinstance(volume_price_watch, dict)
                and volume_price_watch.get("is_intraday_estimate")
            ):
                try:
                    from .volume_price_payoff import save_intraday_watch_snapshot

                    snap_dir_cfg = str(getattr(cfg, "vp_watch_snapshot_dir", "") or "").strip()
                    snap_dir = Path(snap_dir_cfg) if snap_dir_cfg else (data_root / "vp_watch_snapshots")
                    saved_snap = save_intraday_watch_snapshot(volume_price_watch, snap_dir)
                    if saved_snap is not None:
                        volume_price_watch["intraday_snapshot_path"] = str(saved_snap)
                except Exception:
                    pass

        has_watch_items = bool(
            isinstance(volume_price_watch, dict) and (volume_price_watch.get("items") or [])
        )
        stock_charts = (
            _build_stock_charts(
                db_path=effective_db_path,
                target_date=decision.target_date,
                report_status=decision.report_status,
                finished_at=finished_at,
                config=cfg,
                sector_capital=sector_capital,
                selection=selection,
                intraday_snapshot=intraday_snap_for_regime,
            )
            if (sector_capital is not None or has_watch_items)
            else None
        )

        validation_checks: list[dict[str, Any]] = [catalog_drift_check]
        if members_sync_validation is not None:
            validation_checks.append(members_sync_validation)
        if selection is not None:
            sel_checks = selection.get("validation_checks") or {}
            for key in ("index_constituent_consistency", "date_alignment"):
                if isinstance(sel_checks.get(key), dict):
                    validation_checks.append(sel_checks[key])
        if market_regime is not None and isinstance(market_regime.get("validation_check"), dict):
            validation_checks.append(market_regime["validation_check"])

        data_validation = build_run_validation_report(
            validation_checks,
            target_date=decision.target_date,
            report_status=decision.report_status,
            checked_at=finished_at,
        )
        validation_path = probe_dir / "validation.json"
        _atomic_write(
            validation_path,
            json.dumps(data_validation, ensure_ascii=False, indent=2).encode("utf-8"),
        )
        if data_validation["status"] == "block":
            if (
                vp_resonance_enabled
                and decision.report_status == "close"
                and effective_db_path is not None
                and effective_db_path.is_file()
            ):
                try:
                    from .volume_price_resonance import VP_RESONANCE_RULE_VERSION
                    from .volume_price_resonance_tracking import record_resonance_exclusion

                    record_resonance_exclusion(
                        effective_db_path,
                        {
                            "source": "tdx",
                            "trade_date": decision.target_date.isoformat(),
                            "rule_version": VP_RESONANCE_RULE_VERSION,
                            "report_status": "close",
                            "formal_eligible": False,
                            "exclusion_category": "validation_block",
                            "formal_exclusion_reasons": ["validation_block"],
                            "batch": {
                                "known_at": finished_at.isoformat(),
                                "runner_batch_path": str(probe_dir),
                            },
                        },
                        now=finished_at,
                    )
                except Exception:
                    pass
            raise ValueError(
                "数据体检阻断发布：" + "；".join(data_validation["errors"])
            )
        if selection is not None:
            selection["data_validation"] = data_validation
            if market_regime is not None:
                selection["market_regime_gate"] = {
                    "trade_date": market_regime.get("trade_date"),
                    "report_status": market_regime.get("report_status"),
                    "model_version": market_regime.get("model_version"),
                    "total_score": market_regime.get("total_score"),
                    "regime_label": market_regime.get("regime_label"),
                    "advice": market_regime.get("advice"),
                }

        volume_price_resonance: dict[str, Any] | None = None
        vp_resonance_tracking: dict[str, Any] = {}
        if vp_resonance_enabled and selection is not None:
            try:
                volume_price_resonance, vp_resonance_tracking = _build_volume_price_resonance_and_stage(
                    db_path=effective_db_path,
                    calendar=calendar_values,
                    target_date=decision.target_date,
                    report_status=decision.report_status,
                    finished_at=finished_at,
                    config=cfg,
                    validation_status=str(data_validation["status"]),
                    watch_payload=volume_price_watch,
                    frozen_industry_snapshot=frozen_industry_snapshot,
                    resonance_context=resonance_context_box,
                    vp_watch_members_digest=vp_watch_members_digest_box.get("vp_watch_members_digest"),
                    m4_members_digest=resonance_context_box.get("m4_members_digest"),
                    runner_batch_path=probe_dir,
                    close_selection_path=resolved_close_selection,
                    output=output,
                    metadata_path=metadata_path,
                    selection_path=resolved_selection_output,
                )
            except Exception as exc:
                from .volume_price_resonance import (
                    VP_RESONANCE_RULE_VERSION,
                    VP_RESONANCE_SCHEMA_VERSION,
                )

                volume_price_resonance = {
                    "schema_version": VP_RESONANCE_SCHEMA_VERSION,
                    "rule_version": VP_RESONANCE_RULE_VERSION,
                    "source": "tdx",
                    "trade_date": decision.target_date.isoformat(),
                    "report_status": decision.report_status,
                    "status": "insufficient_data",
                    "status_reason": f"共振榜计算异常（已降级隔离，不影响原报告）：{exc}",
                    "formal_eligible": False,
                    "formal_exclusion_reasons": [f"runtime_error:{type(exc).__name__}"],
                    "exclusion_category": "other",
                    "counts": {
                        "orig_count": 0,
                        "selected_count": 0,
                        "rejected_count": 0,
                        "zero_inflow_count": 0,
                        "negative_inflow_count": 0,
                        "unknown_count": 0,
                        "low_coverage_count": 0,
                        "positive_before_coverage_count": 0,
                        "positive_filtered_by_coverage_count": 0,
                        "retention_rate": None,
                        "is_empty_baseline": False,
                    },
                    "items": [],
                    "selected_items": [],
                    "review": None,
                }
                vp_resonance_tracking = {"status": "error", "reason": str(exc)}
            selection["volume_price_resonance"] = volume_price_resonance

        tracking = {}
        review = {}
        render_selection = selection
        if use_duckdb and selection is not None:
            if decision.report_status == "close":
                try:
                    tracking, review = prepare_tracking(
                        effective_db_path, capture, selection, day=decision.target_date,
                        known_at=finished_at, batch=probe_dir,
                        benchmark=effective_benchmark_path or DEFAULT_BENCHMARK_CSV,
                        calendar=calendar_values,
                    )
                except Exception as exc:
                    tracking = {"status": "error", "reason": f"快照未写入：{exc}"}
            else:
                tracking = {"status": "read_only", "reason": "盘中仅展示已确认收盘回顾"}
                if previous and previous.get("review_path") == str(review_path):
                    review = _read_metadata(review_path) or {}
            render_selection = dict(selection, selection_tracking=tracking, selection_review=review)

        render_kwargs: dict[str, Any] = {}
        if render_series_by_type is not None:
            render_kwargs["preloaded_series_by_type"] = render_series_by_type
        if render_source_note is not None:
            render_kwargs["source_note"] = render_source_note
        if market_regime is not None:
            render_kwargs["market_regime"] = market_regime
        if sector_capital is not None:
            render_kwargs["sector_capital"] = sector_capital
        if stock_charts is not None:
            render_kwargs["stock_charts"] = stock_charts

        if hotspots is None and selection is None:
            html = _render(
                raw_dir_for_run,
                calendar_values,
                decision.target_date,
                decision.report_status,
                summary,
                **render_kwargs,
            )
        elif selection is None:
            html = _render(
                raw_dir_for_run,
                calendar_values,
                decision.target_date,
                decision.report_status,
                summary,
                hotspots,
                **render_kwargs,
            )
        else:
            html = _render(
                raw_dir_for_run,
                calendar_values,
                decision.target_date,
                decision.report_status,
                summary,
                hotspots,
                render_selection,
                **render_kwargs,
            )
        html_bytes = html.encode("utf-8")
        metadata: dict[str, Any] = {
            "schema_version": REPORT_CACHE_SCHEMA_VERSION,
            "report_status": decision.report_status,
            "target_date": decision.target_date.isoformat(),
            "started_at": summary["started_at"],
            "finished_at": finished_at.isoformat(),
            "storage_mode": "duckdb" if use_duckdb else "legacy_probe",
            "data_dir": str(probe_dir),
            "report_sha256": hashlib.sha256(html_bytes).hexdigest(),
            "validation_status": data_validation["status"],
            "validation_path": str(validation_path),
            "coverage": {
                name: {
                    "valid": summary["types"][name]["successful"],
                    "expected": summary["types"][name]["catalog_count"],
                }
                for name in ("GN", "HY")
            },
        }
        if effective_db_path is not None:
            metadata["db_path"] = str(effective_db_path)
        if sector_capital_summary is not None:
            metadata["sector_capital_summary"] = sector_capital_summary
        if volume_price_watch is not None:
            vp_sum = volume_price_watch.get("summary") or {}
            vp_exp = volume_price_watch.get("experiment") if isinstance(volume_price_watch.get("experiment"), dict) else None
            from .volume_price_watch import VP_WATCH_CONFIG_VERSION

            vp_meta: dict[str, Any] = {
                "config_version": VP_WATCH_CONFIG_VERSION,
                "requested_c_enabled": getattr(cfg, "vp_watch_c_enabled", True),
                "c_enabled": volume_price_watch.get("c_enabled"),
                "hit_c_count": vp_sum.get("hit_c_count"),
                "status": volume_price_watch.get("status"),
                "display_date": volume_price_watch.get("display_date"),
                "active_version": volume_price_watch.get("active_version", "baseline_v1"),
                "is_intraday_estimate": bool(volume_price_watch.get("is_intraday_estimate")),
                "hit_a_count": int(vp_sum.get("hit_a_count") or 0),
                "hit_b_count": int(vp_sum.get("hit_b_count") or 0),
                "both_hit_count": int(vp_sum.get("both_hit_count") or 0),
                "dedup_hit_count": int(vp_sum.get("dedup_hit_count") or 0),
                "passed_threshold_count": int(vp_sum.get("passed_threshold_count") or 0),
                "displayed_count": int(vp_sum.get("displayed_count") or 0),
            }
            if vp_exp is not None:
                vp_meta["experiment_version"] = vp_exp.get("version")
                vp_meta["experiment_mode"] = vp_exp.get("mode")
                vp_meta["experiment_count"] = int((vp_exp.get("summary") or {}).get("experimental_count") or 0)
            if volume_price_watch.get("intraday_snapshot_path"):
                vp_meta["intraday_snapshot_path"] = str(volume_price_watch["intraday_snapshot_path"])
            metadata["volume_price_watch_summary"] = vp_meta
        if volume_price_resonance is not None:
            vpr_counts = volume_price_resonance.get("counts") or {}
            metadata["vp_resonance_summary"] = {
                "rule_version": volume_price_resonance.get("rule_version"),
                "status": volume_price_resonance.get("status"),
                "formal_eligible": bool(volume_price_resonance.get("formal_eligible")),
                "orig_count": int(vpr_counts.get("orig_count") or 0),
                "selected_count": int(vpr_counts.get("selected_count") or 0),
                "rejected_count": int(vpr_counts.get("rejected_count") or 0),
                "unknown_count": int(vpr_counts.get("unknown_count") or 0),
                "content_digest": volume_price_resonance.get("content_digest"),
                "watch_fingerprint": volume_price_resonance.get("watch_fingerprint"),
                "stock_capital_digest": volume_price_resonance.get("stock_capital_digest"),
                "stock_capital_summary": volume_price_resonance.get("stock_capital_summary"),
            }
        if stock_charts is not None and isinstance(stock_charts.get("summary"), dict):
            metadata["stock_charts_summary"] = stock_charts["summary"]
        publish_files: list[tuple[Path, bytes]] = [(output, html_bytes)]
        if tracking:
            metadata["selection_tracking"] = tracking
            if decision.report_status == "close" and tracking.get("run_id"):
                try:
                    publication(effective_db_path, metadata, confirm=False)
                except Exception as exc:
                    tracking.update(status="error", reason=f"快照关联失败：{exc}")
                    tracking.pop("run_id")
            review_bytes = json.dumps(review, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
            metadata["review_path"] = str(review_path)
            metadata["review_sha256"] = hashlib.sha256(review_bytes).hexdigest()
            publish_files.append((review_path, review_bytes))
        if hotspots is not None:
            hotspots_bytes = json.dumps(hotspots, ensure_ascii=False, indent=2).encode("utf-8")
            metadata["hotspots_path"] = str(resolved_hotspots_output)
            metadata["hotspots_sha256"] = hashlib.sha256(hotspots_bytes).hexdigest()
            metadata["close_trade_date"] = hotspots.get("trade_date")
            metadata["catalog_fingerprint"] = hotspots.get("catalog_fingerprint")
            publish_files.append((resolved_hotspots_output, hotspots_bytes))
            if decision.report_status == "close":
                metadata["close_hotspots_path"] = str(resolved_close_hotspots)
                publish_files.append((resolved_close_hotspots, hotspots_bytes))
        if selection is not None:
            selection_bytes = json.dumps(selection, ensure_ascii=False, indent=2).encode("utf-8")
            metadata["selection_path"] = str(resolved_selection_output)
            metadata["selection_sha256"] = hashlib.sha256(selection_bytes).hexdigest()
            metadata["selection_pit_status"] = selection.get("pit_status")
            publish_files.append((resolved_selection_output, selection_bytes))
            if decision.report_status == "close":
                metadata["close_selection_path"] = str(resolved_close_selection)
                publish_files.append((resolved_close_selection, selection_bytes))
        if vp_resonance_tracking:
            metadata["vp_resonance_tracking"] = vp_resonance_tracking
            if (
                decision.report_status == "close"
                and vp_resonance_tracking.get("status") == "staged"
                and vp_resonance_tracking.get("run_id")
                and metadata.get("selection_sha256")
                and effective_db_path is not None
            ):
                try:
                    from .volume_price_resonance_tracking import bind_resonance_publication

                    bind_resonance_publication(
                        effective_db_path,
                        vp_resonance_tracking,
                        report_sha256=metadata["report_sha256"],
                        selection_sha256=metadata["selection_sha256"],
                        now=finished_at,
                    )
                except Exception as exc:
                    vp_resonance_tracking.update(status="error", reason=f"共振榜关联失败：{exc}")
                    vp_resonance_tracking.pop("run_id", None)
        if market_regime is not None:
            regime_bytes = json.dumps(market_regime, ensure_ascii=False, indent=2).encode("utf-8")
            metadata["regime_path"] = str(resolved_regime_output)
            metadata["regime_sha256"] = hashlib.sha256(regime_bytes).hexdigest()
            metadata["regime_model_version"] = market_regime.get("model_version")
            metadata["regime_total_score"] = market_regime.get("total_score")
            metadata["regime_label"] = market_regime.get("regime_label")
            publish_files.append((resolved_regime_output, regime_bytes))
            if decision.report_status == "close":
                metadata["close_regime_path"] = str(resolved_close_regime)
                publish_files.append((resolved_close_regime, regime_bytes))
        if sector_capital is not None:
            capital_bytes = json.dumps(sector_capital, ensure_ascii=False, indent=2).encode("utf-8")
            metadata["capital_path"] = str(resolved_capital_output)
            metadata["capital_sha256"] = hashlib.sha256(capital_bytes).hexdigest()
            publish_files.append((resolved_capital_output, capital_bytes))
            if decision.report_status == "close":
                metadata["close_capital_path"] = str(resolved_close_capital)
                publish_files.append((resolved_close_capital, capital_bytes))
        publish_files.append(
            (metadata_path, json.dumps(metadata, ensure_ascii=False, indent=2).encode("utf-8"))
        )
        _publish_bundle(publish_files)
        if tracking.get("run_id"):
            try:
                publication(effective_db_path, metadata, confirm=True)
                tracking["status"] = "published"
            except Exception as exc:
                tracking["reason"] = f"快照待确认：{exc}"
        if (
            decision.report_status == "close"
            and vp_resonance_tracking.get("status") == "staged"
            and vp_resonance_tracking.get("run_id")
            and effective_db_path is not None
        ):
            try:
                from .volume_price_resonance_tracking import confirm_resonance_publication

                confirmed = confirm_resonance_publication(
                    effective_db_path,
                    metadata,
                    output=output,
                    selection_path=resolved_selection_output,
                    now=finished_at,
                )
                if confirmed:
                    vp_resonance_tracking["status"] = "published"
                else:
                    vp_resonance_tracking["reason"] = "共振榜确认未匹配，保持 staged 隔离"
            except Exception as exc:
                vp_resonance_tracking["reason"] = f"共振榜待确认：{exc}"

        cleaned_dirs: list[str] = []
        try:
            protected: list[Path] = [probe_dir]
            if prev_close_raw_dir is not None:
                protected.append(prev_close_raw_dir)
            for ref_file in (resolved_close_hotspots, resolved_hotspots_output):
                ref_payload = _read_metadata(ref_file)
                if ref_payload:
                    raw_ref = (ref_payload.get("input_batch") or {}).get("raw_dir")
                    if raw_ref:
                        protected.append(Path(raw_ref))
            cleaned_dirs = cleanup_old_raw_batches(
                data_root,
                protected_dirs=protected,
                retain_intraday=cfg.raw_retain_intraday_batches,
                retain_close_days=cfg.raw_retain_close_days,
            )
        except Exception:
            cleaned_dirs = []

        result: dict[str, Any] = {
            "action": "generated",
            "message": decision.message,
            "output": str(output),
            "metadata": str(metadata_path),
            "report_status": decision.report_status,
            "storage_mode": "duckdb" if use_duckdb else "legacy_probe",
            "validation_path": str(validation_path),
            "data_validation": data_validation["summary"],
        }
        if tracking:
            result["selection_tracking"] = tracking
            result["review_path"] = str(review_path)
        if vp_resonance_tracking:
            result["vp_resonance_tracking"] = vp_resonance_tracking
        if cleaned_dirs:
            result["cleaned_raw_dirs"] = cleaned_dirs
        if sector_sync_info is not None:
            result["sector_sync"] = sector_sync_info
        if benchmark_sync_info is not None:
            result["benchmark_sync"] = benchmark_sync_info
        if members_sync_info is not None:
            result["members_sync"] = members_sync_info
        if hotspots is not None:
            result["hotspots"] = str(resolved_hotspots_output)
            result["close_trade_date"] = hotspots.get("trade_date")
        if selection is not None:
            result["selection"] = str(resolved_selection_output)
            result["selection_pit_status"] = selection.get("pit_status")
        if market_regime is not None:
            result["regime"] = str(resolved_regime_output)
            result["regime_score"] = market_regime.get("total_score")
            result["regime_label"] = market_regime.get("regime_label")
            result["regime_model_version"] = market_regime.get("model_version")
        if sector_capital is not None:
            result["sector_capital"] = str(resolved_capital_output)
        return result
    except Exception as exc:
        preservation = (
            "已保留上一份有效报告"
            if old_valid and _valid_any_cached_report(output, metadata_path)
            else "当前没有可用的旧报告"
        )
        failed_out: dict[str, Any] = {
            "action": "failed",
            "message": f"刷新失败，{preservation}：{type(exc).__name__}: {exc}",
            "output": str(output),
        }
        if validation_path is not None and validation_path.is_file():
            failed_out["validation_path"] = str(validation_path)
        if data_validation is not None:
            failed_out["data_validation"] = data_validation["summary"]
        return failed_out


def main(argv: list[str] | None = None) -> None:
    cfg = Config()
    default_bench = Path(cfg.benchmark_csv) if cfg.benchmark_csv else DEFAULT_BENCHMARK_CSV
    default_bench_name = (
        cfg.benchmark_name if cfg.benchmark_name != "configured_benchmark" else DEFAULT_BENCHMARK_NAME
    )
    parser = argparse.ArgumentParser(description="按交易状态生成或复用五日板块轮动报告（DuckDB 单轨主存储 + 盘后自动同步基准与点时成分股）")
    parser.add_argument("--output", type=Path, default=Path("reports/sector-rotation-latest.html"))
    parser.add_argument("--metadata", type=Path)
    parser.add_argument("--data-root", type=Path, default=Path("reports"))
    parser.add_argument("--benchmark", type=Path, default=default_bench, help="宽基基准 CSV（默认 data/benchmark_csi300.csv）")
    parser.add_argument("--benchmark-name", default=default_bench_name, help="基准名称（默认 CSI300）")
    parser.add_argument("--benchmark-code", default=DEFAULT_BENCHMARK_CODE, help="自动同步基准时的指数代码（默认 000300）")
    parser.add_argument("--benchmark-market", type=int, choices=[0, 1], default=DEFAULT_BENCHMARK_MARKET, help="自动同步基准时的市场代码（默认 1=上交所）")
    parser.add_argument("--benchmark-bars", type=int, default=DEFAULT_BENCHMARK_BARS, help="自动同步基准日线根数（默认 120）")
    parser.add_argument("--breadth", type=Path, help="可选；成分广度 CSV")
    parser.add_argument("--hotspots-output", type=Path, help="可选；同批次机读热点 JSON 输出路径")
    parser.add_argument("--selection", type=Path, help="可选；已生成的收盘双板块选股 JSON 路径")
    parser.add_argument("--db", type=Path, default=Path(cfg.db_path), help="DuckDB 主数据库路径（默认 data/sector_rotation.duckdb）")
    parser.add_argument("--members-bars", type=int, default=DEFAULT_MEMBERS_BARS, help="自动执行 members-sync 时的个股日线根数（默认 180，满足 120 日 K 线与 MA60 预热）")
    parser.add_argument("--members-raw-dir", type=Path, help="可选；自动执行 members-sync 时的原始快照目录（默认 <data-root>/members-YYYYMMDD）")
    parser.add_argument("--skip-close-sync", action="store_true", help="跳过盘后自动 benchmark-sync 与 members-sync")
    parser.add_argument("--force", action="store_true", help="忽略当日报告缓存，强制重新生成报告")
    parser.add_argument("--force-members-sync", action="store_true", help="即使当日 DuckDB 已有 pit_exact 快照也强制重跑 members-sync")
    parser.add_argument("--allow-static-members-replay", action="store_true", help="显式允许静态成分股回放并强制标注 static_members_replay")
    parser.add_argument("--selection-output", type=Path, help="可选；同批次双板块选股 JSON 输出路径")
    parser.add_argument("--dump-raw", action="store_true", help="调试用：额外导出原始 catalog_*.json 与 bars_*.json 到批次目录")
    parser.add_argument("--legacy-probe", action="store_true", help="回退至旧版 JSON 探针采集路径（非 DuckDB 单轨）")
    args = parser.parse_args(argv)
    metadata = args.metadata or args.output.with_suffix(".json")
    result = run(
        args.output,
        metadata,
        args.data_root,
        use_duckdb_sectors=not args.legacy_probe,
        dump_raw=args.dump_raw,
        benchmark_path=args.benchmark,
        benchmark_name=args.benchmark_name,
        breadth_path=args.breadth,
        hotspots_output=args.hotspots_output,
        selection_path=args.selection,
        db_path=args.db,
        selection_output=args.selection_output,
        allow_static_members_replay=args.allow_static_members_replay,
        config=cfg,
        auto_sync_close=not args.skip_close_sync,
        force=args.force,
        force_members_sync=args.force_members_sync,
        benchmark_code=args.benchmark_code,
        benchmark_market=args.benchmark_market,
        benchmark_bars=args.benchmark_bars,
        members_bars=args.members_bars,
        members_raw_dir=args.members_raw_dir,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result["action"] in {"failed", "unavailable"}:
        print(result["message"], file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
