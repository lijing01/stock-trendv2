"""In-memory intraday quote synthesis & full-day amount projection for dual-sector selection.

Strictly non-mutating: never writes unconfirmed intraday bars into DuckDB or benchmark CSV.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime, time
import math
from typing import Any, Callable, Mapping, Sequence

from .benchmark_sync import CORE_INDICES
from .breadth import StockDailyBar, enrich_stock_bar
from .calendar import SHANGHAI
from .members_sync import (
    _adjust_none_arg,
    _capital_quote_fields,
    _default_tdx_client_factory,
    _infer_market,
    _period_daily_arg,
    _records_from_table,
    _shanghai,
    summarize_market_capital_quotes,
)
from .scoring import BenchmarkDaily, SectorDaily, SectorSeries


FULL_TRADING_MINUTES = 240.0
MIN_PROJECTION_MINUTES = 15.0
EARLY_OPEN_WARNING_MESSAGE = "开盘前15分钟量能折算波动较大，盘中放量比与权重失真判定仅供参考。"


@dataclass(frozen=True)
class IntradayProjection:
    quote_time: datetime
    elapsed_minutes: float
    effective_minutes: float
    projection_factor: float
    early_open_warning: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "quote_time": self.quote_time.isoformat(),
            "elapsed_minutes": round(self.elapsed_minutes, 2),
            "effective_minutes": round(self.effective_minutes, 2),
            "projection_factor": round(self.projection_factor, 4),
            "early_open_warning": self.early_open_warning,
            "early_open_note": EARLY_OPEN_WARNING_MESSAGE if self.early_open_warning else None,
        }


@dataclass(frozen=True)
class IntradayMarketSnapshot:
    quote_time: datetime
    stock_quotes: tuple[Mapping[str, Any], ...]
    benchmark_close: float | None
    benchmark_date: date | None = None
    index_bars: Mapping[str, tuple[Mapping[str, Any], ...]] = field(default_factory=dict)
    capital_summary: Mapping[str, Any] | None = None


def _finite(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _finite_pos(value: Any) -> float | None:
    parsed = _finite(value)
    return parsed if parsed is not None and parsed > 0 else None


def compute_intraday_projection(now: datetime | None = None) -> IntradayProjection:
    """Compute elapsed A-share trading minutes (09:30-11:30, 13:00-15:00) and amount factor."""
    current = _shanghai(now)
    t = current.time().replace(tzinfo=None)
    minutes_of_day = t.hour * 60.0 + t.minute + t.second / 60.0

    morning_start = 9 * 60.0 + 30.0   # 570
    morning_end = 11 * 60.0 + 30.0    # 690
    afternoon_start = 13 * 60.0       # 780
    afternoon_end = 15 * 60.0         # 900

    if minutes_of_day <= morning_start:
        elapsed = 0.0
    elif minutes_of_day <= morning_end:
        elapsed = minutes_of_day - morning_start
    elif minutes_of_day < afternoon_start:
        elapsed = 120.0
    elif minutes_of_day <= afternoon_end:
        elapsed = 120.0 + (minutes_of_day - afternoon_start)
    else:
        elapsed = FULL_TRADING_MINUTES

    effective = max(min(elapsed, FULL_TRADING_MINUTES), MIN_PROJECTION_MINUTES)
    factor = FULL_TRADING_MINUTES / effective
    early_open = time(9, 30) <= t < time(9, 45)
    return IntradayProjection(
        quote_time=current,
        elapsed_minutes=elapsed,
        effective_minutes=effective,
        projection_factor=factor,
        early_open_warning=early_open,
    )


def fetch_intraday_market_snapshot(
    *,
    trade_date: date,
    benchmark_code: str = "000300",
    benchmark_market: int = 1,
    now: datetime | None = None,
    client: Any = None,
    client_factory: Callable[[], Any] = _default_tdx_client_factory,
    index_bars_count: int = 26,
) -> IntradayMarketSnapshot:
    """Fetch full A-share live quotes (~1.6s), capital flow, and 5 core indices in one TDX session."""
    from easy_tdx.mac.enums import Category

    quote_time = _shanghai(now)
    owns_client = client is None
    active_client = client if client is not None else client_factory()
    index_bars_map: dict[str, tuple[Mapping[str, Any], ...]] = {}
    try:
        fields_arg = _capital_quote_fields()
        try:
            if fields_arg is not None:
                quotes_df = active_client.get_stock_quotes_list(
                    Category.A, count=6500, fields=fields_arg
                )
            else:
                quotes_df = active_client.get_stock_quotes_list(Category.A, count=6500)
        except TypeError:
            quotes_df = active_client.get_stock_quotes_list(Category.A, count=6500)
        quote_records = tuple(_records_from_table(quotes_df))

        period_arg = _period_daily_arg()
        none_arg = _adjust_none_arg()
        targets: list[tuple[int, str]] = [(m, c) for m, c, _ in CORE_INDICES]
        if not any(c == benchmark_code for _, c in targets):
            targets.append((benchmark_market, benchmark_code))

        for idx_market, idx_code in targets:
            try:
                bar_df = active_client.get_stock_kline(
                    idx_market,
                    idx_code,
                    period=period_arg,
                    count=max(3, int(index_bars_count)),
                    adjust=none_arg,
                )
                index_bars_map[idx_code] = tuple(_records_from_table(bar_df))
            except Exception:
                if idx_code == benchmark_code:
                    raise
        bench_records = list(index_bars_map.get(benchmark_code) or ())
    finally:
        if owns_client and hasattr(active_client, "disconnect"):
            try:
                active_client.disconnect()
            except Exception:
                pass

    bench_close: float | None = None
    bench_day: date | None = None
    for row in bench_records:
        raw_dt = row.get("datetime") or row.get("trade_date") or row.get("date")
        if raw_dt is None:
            continue
        day = raw_dt.date() if isinstance(raw_dt, datetime) else date.fromisoformat(str(raw_dt)[:10])
        val = _finite_pos(row.get("close"))
        if val is None:
            continue
        if day == trade_date:
            bench_close = val
            bench_day = day
            break
        if day < trade_date and (bench_day is None or day > bench_day):
            bench_close = val
            bench_day = day

    capital_summary = summarize_market_capital_quotes(quote_records)
    return IntradayMarketSnapshot(
        quote_time=quote_time,
        stock_quotes=quote_records,
        benchmark_close=bench_close,
        benchmark_date=bench_day,
        index_bars=index_bars_map,
        capital_summary=capital_summary,
    )


def project_intraday_sector_series(
    series_list: Sequence[SectorSeries],
    *,
    intraday_date: date,
    projection_factor: float,
) -> list[SectorSeries]:
    """Scale only intraday_date's sector bar amount by projection_factor in memory."""
    if projection_factor <= 1.0 + 1e-9:
        return list(series_list)
    projected: list[SectorSeries] = []
    for series in series_list:
        bars: list[SectorDaily] = []
        for bar in series.daily:
            if bar.trade_date == intraday_date and bar.amount is not None and bar.amount > 0:
                bars.append(
                    SectorDaily(
                        trade_date=bar.trade_date,
                        close=bar.close,
                        amount=bar.amount * projection_factor,
                        pct_change=bar.pct_change,
                    )
                )
            else:
                bars.append(bar)
        projected.append(
            SectorSeries(
                source=series.source,
                sector_type=series.sector_type,
                sector_id=series.sector_id,
                sector_name=series.sector_name,
                daily=tuple(bars),
            )
        )
    return projected


def append_intraday_benchmark(
    historical_benchmark: Sequence[BenchmarkDaily],
    *,
    intraday_date: date,
    live_close: float | None,
) -> list[BenchmarkDaily]:
    """Append or replace intraday_date benchmark close in memory."""
    by_day = {bar.trade_date: bar for bar in historical_benchmark if bar.trade_date <= intraday_date}
    if live_close is not None and math.isfinite(live_close) and live_close > 0:
        by_day[intraday_date] = BenchmarkDaily(intraday_date, float(live_close))
    return [by_day[d] for d in sorted(by_day)]


def merge_intraday_stock_bars(
    historical_bars_by_code: Mapping[str, Sequence[StockDailyBar]],
    stock_quotes: Sequence[Mapping[str, Any]],
    *,
    intraday_date: date,
    projection_factor: float,
) -> tuple[dict[str, list[StockDailyBar]], dict[str, float]]:
    """Append in-memory projected intraday StockDailyBar onto T-1 confirmed stock histories.

    Returns (merged_bars_by_code, raw_intraday_amount_by_code).
    """
    merged: dict[str, list[StockDailyBar]] = {}
    last_known_meta: dict[str, tuple[str | None, int | None, date | None, float | None]] = {}

    for code, bars in historical_bars_by_code.items():
        prior = sorted((b for b in bars if b.trade_date < intraday_date), key=lambda b: b.trade_date)
        if prior:
            merged[str(code)] = prior
            tail = prior[-1]
            last_known_meta[str(code)] = (tail.stock_name, tail.market, tail.list_date, tail.close)

    raw_amounts: dict[str, float] = {}
    seen_codes: set[str] = set()
    for row in stock_quotes:
        raw_code = row.get("code") or row.get("stock_code")
        if raw_code is None:
            continue
        code = str(raw_code).strip()
        if not code or code.lower() == "nan" or code in seen_codes:
            continue
        seen_codes.add(code)

        hist_name, hist_market, hist_list_date, hist_close = last_known_meta.get(
            code, (None, None, None, None)
        )
        raw_name = row.get("name") or row.get("stock_name")
        name = (
            str(raw_name).strip()
            if raw_name is not None and str(raw_name).strip() not in ("", "None", "nan")
            else hist_name
        )
        market = _infer_market(code, row.get("market") if row.get("market") is not None else hist_market)

        close_v = _finite_pos(row.get("close"))
        quote_pre_close = _finite_pos(row.get("pre_close"))
        hist_close_pos = _finite_pos(hist_close)
        pre_close_v = quote_pre_close or hist_close_pos
        open_v = _finite_pos(row.get("open"))
        high_v = _finite_pos(row.get("high"))
        low_v = _finite_pos(row.get("low"))
        vol_v = _finite(row.get("vol") if "vol" in row else row.get("volume"))
        raw_amt = _finite(row.get("amount"))

        # If today is an ex-rights day (exchange pre_close differs from T-1 raw close),
        # rescale historical QFQ OHLC in memory so MA20/RS/pullback remain continuous.
        if (
            code in merged
            and quote_pre_close is not None
            and hist_close_pos is not None
            and abs(quote_pre_close - hist_close_pos) >= 0.01
        ):
            scale = quote_pre_close / hist_close_pos
            if math.isfinite(scale) and scale > 0:
                scaled_prior: list[StockDailyBar] = []
                for prev_bar in merged[code]:
                    eo = _finite_pos(prev_bar.eff_open)
                    eh = _finite_pos(prev_bar.eff_high)
                    el = _finite_pos(prev_bar.eff_low)
                    ec = _finite_pos(prev_bar.eff_close)
                    prev_factor = _finite_pos(prev_bar.adj_factor) or 1.0
                    scaled_prior.append(
                        replace(
                            prev_bar,
                            qfq_open=eo * scale if eo is not None else prev_bar.qfq_open,
                            qfq_high=eh * scale if eh is not None else prev_bar.qfq_high,
                            qfq_low=el * scale if el is not None else prev_bar.qfq_low,
                            qfq_close=ec * scale if ec is not None else prev_bar.qfq_close,
                            adj_factor=prev_factor * scale,
                        )
                    )
                merged[code] = scaled_prior

        suspended = (
            close_v is None
            or (vol_v is not None and vol_v <= 0)
            or (raw_amt is not None and raw_amt <= 0)
        )
        projected_amt = (
            raw_amt * projection_factor
            if (raw_amt is not None and raw_amt > 0 and not suspended)
            else raw_amt
        )
        if raw_amt is not None and raw_amt >= 0:
            raw_amounts[code] = raw_amt

        eff_close_today = None if suspended else close_v
        live_bar = enrich_stock_bar(
            StockDailyBar(
                stock_code=code,
                trade_date=intraday_date,
                open=open_v,
                high=high_v,
                low=low_v,
                close=eff_close_today,
                pre_close=pre_close_v,
                volume=vol_v,
                amount=projected_amt,
                pct_change=_finite(row.get("pct_change")),
                stock_name=name,
                market=market,
                is_suspended=suspended,
                list_date=hist_list_date,
                qfq_open=open_v,
                qfq_high=high_v,
                qfq_low=low_v,
                qfq_close=eff_close_today,
                adj_factor=1.0,
            )
        )
        if hist_list_date is not None and live_bar.list_date is None:
            live_bar = replace(live_bar, list_date=hist_list_date)
        merged.setdefault(code, []).append(live_bar)

    return merged, raw_amounts


def annotate_vs_close_baseline(
    intraday_payload: dict[str, Any],
    close_baseline: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Tag intraday candidate stocks and clusters against yesterday's confirmed close baseline."""
    if not close_baseline or not isinstance(close_baseline, Mapping):
        return intraday_payload

    prev_candidates = {
        str(row["stock_code"]): int(row.get("rank", idx))
        for idx, row in enumerate(close_baseline.get("candidate_stocks") or [], 1)
        if row.get("stock_code")
    }
    prev_clusters = {
        str(cl.get("representative_id") or cl.get("representative_name")): idx
        for idx, cl in enumerate(close_baseline.get("concept_clusters") or [], 1)
    }

    new_count = 0
    kept_count = 0
    for row in intraday_payload.get("candidate_stocks") or []:
        code = str(row.get("stock_code", ""))
        prev_rank = prev_candidates.get(code)
        if prev_rank is None:
            row["vs_close_status"] = "new"
            row["vs_close_label"] = "盘中新晋"
            row["prev_close_rank"] = None
            new_count += 1
        else:
            curr_rank = int(row.get("rank", prev_rank))
            delta = prev_rank - curr_rank
            delta_txt = f"↑{delta}" if delta > 0 else (f"↓{abs(delta)}" if delta < 0 else "持平")
            row["vs_close_status"] = "kept"
            row["vs_close_label"] = f"维持({delta_txt})"
            row["prev_close_rank"] = prev_rank
            kept_count += 1

    for cl in intraday_payload.get("concept_clusters") or []:
        key = str(cl.get("representative_id") or cl.get("representative_name"))
        cl["vs_close_new"] = key not in prev_clusters

    meta = dict(intraday_payload.get("intraday_meta") or {})
    meta["close_baseline_date"] = close_baseline.get("trade_date")
    meta["new_candidate_count"] = new_count
    meta["kept_candidate_count"] = kept_count
    intraday_payload["intraday_meta"] = meta
    return intraday_payload
