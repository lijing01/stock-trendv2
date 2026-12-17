"""Pure point-in-time A-share stock limit detection and sector internal breadth calculation."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
import math
from statistics import median
from typing import Any, Mapping, Sequence


@dataclass(frozen=True)
class StockDailyBar:
    stock_code: str
    trade_date: date
    open: float | None
    high: float | None
    low: float | None
    close: float | None
    pre_close: float | None
    volume: float | None
    amount: float | None
    pct_change: float | None = None
    stock_name: str | None = None
    market: int | None = None
    is_st: bool | None = None
    is_suspended: bool | None = None
    is_limit_up: bool | None = None
    is_limit_down: bool | None = None
    list_date: date | None = None
    qfq_open: float | None = None
    qfq_high: float | None = None
    qfq_low: float | None = None
    qfq_close: float | None = None
    adj_factor: float | None = None

    @property
    def eff_open(self) -> float | None:
        return self.qfq_open if self.qfq_open is not None else self.open

    @property
    def eff_high(self) -> float | None:
        return self.qfq_high if self.qfq_high is not None else self.high

    @property
    def eff_low(self) -> float | None:
        return self.qfq_low if self.qfq_low is not None else self.low

    @property
    def eff_close(self) -> float | None:
        return self.qfq_close if self.qfq_close is not None else self.close


@dataclass(frozen=True)
class SectorBreadth:
    source: str
    sector_type: str
    sector_id: str
    trade_date: date
    member_count: int
    valid_member_count: int
    breadth_coverage: float | None
    up_ratio: float | None
    limit_up_ratio: float | None
    median_pct_change: float | None
    vol_up_ratio: float | None
    above_ma20_up_ratio: float | None
    pit_status: str = "pit_exact"

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "sector_type": self.sector_type,
            "sector_id": self.sector_id,
            "trade_date": self.trade_date.isoformat(),
            "member_count": self.member_count,
            "valid_member_count": self.valid_member_count,
            "breadth_coverage": self.breadth_coverage,
            "up_ratio": self.up_ratio,
            "limit_up_ratio": self.limit_up_ratio,
            "median_pct_change": self.median_pct_change,
            "vol_up_ratio": self.vol_up_ratio,
            "above_ma20_up_ratio": self.above_ma20_up_ratio,
            "pit_status": self.pit_status,
        }


def _finite(value: float | None) -> float | None:
    if value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _finite_positive(value: float | None) -> float | None:
    parsed = _finite(value)
    return parsed if parsed is not None and parsed > 0 else None


def is_st_stock(stock_name: str | None) -> bool:
    if not stock_name:
        return False
    normalized = str(stock_name).strip().upper().replace(" ", "")
    return "ST" in normalized


def is_delisting_stock(stock_name: str | None) -> bool:
    if not stock_name:
        return False
    normalized = str(stock_name).strip()
    return "退市" in normalized or normalized.endswith("退")


def infer_price_limit_ratio(
    stock_code: str,
    stock_name: str | None = None,
    market: int | None = None,
) -> float:
    """Return A-share daily price limit ratio by board & ST status.

    Rules aligned with China A-share exchanges:
    - ChiNext (300/301/302, i.e. prefix 30) & STAR (688/689): 20%
    - BSE (market == 2 or prefix 8/4/920): 30%
    - Main board ST / *ST: 5%
    - Main board regular: 10%
    """
    code = str(stock_code).strip()
    if code.startswith(("30", "688", "689")):
        return 0.20
    if market == 2 or code.startswith(("8", "4", "920")):
        return 0.30
    if is_st_stock(stock_name):
        return 0.05
    return 0.10


def _round_price_cent(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def detect_limit_flags(
    stock_code: str,
    close: float | None,
    pre_close: float | None,
    *,
    stock_name: str | None = None,
    market: int | None = None,
    is_suspended: bool = False,
) -> tuple[bool | None, bool | None]:
    """Detect A-share limit-up and limit-down using exact 0.01 RMB exchange rounding."""
    if is_suspended:
        return False, False
    close_val = _finite_positive(close)
    pre_val = _finite_positive(pre_close)
    if close_val is None or pre_val is None:
        return None, None
    ratio = Decimal(str(infer_price_limit_ratio(stock_code, stock_name=stock_name, market=market)))
    pre_dec = Decimal(str(pre_val))
    close_dec = Decimal(str(close_val))
    limit_up_price = _round_price_cent(pre_dec * (Decimal("1") + ratio))
    limit_down_price = _round_price_cent(pre_dec * (Decimal("1") - ratio))
    eps = Decimal("0.0001")
    return close_dec >= limit_up_price - eps, close_dec <= limit_down_price + eps


def enrich_stock_bar(bar: StockDailyBar) -> StockDailyBar:
    """Fill derived fields (pct_change, is_st, is_suspended, limit flags) without mutating prices."""
    close_val = _finite_positive(bar.close)
    pre_val = _finite_positive(bar.pre_close)
    vol_val = _finite(bar.volume)
    st_flag = bar.is_st if bar.is_st is not None else is_st_stock(bar.stock_name)
    suspended = (
        bar.is_suspended
        if bar.is_suspended is not None
        else (close_val is None or vol_val is None or vol_val <= 0)
    )
    pct = _finite(bar.pct_change)
    if pct is None and not suspended and close_val is not None and pre_val is not None:
        pct = close_val / pre_val - 1.0
    limit_up = bar.is_limit_up
    limit_down = bar.is_limit_down
    if limit_up is None or limit_down is None:
        det_up, det_down = detect_limit_flags(
            bar.stock_code,
            close_val,
            pre_val,
            stock_name=bar.stock_name,
            market=bar.market,
            is_suspended=bool(suspended),
        )
        if limit_up is None:
            limit_up = det_up
        if limit_down is None:
            limit_down = det_down
    return replace(
        bar,
        pct_change=pct,
        is_st=st_flag,
        is_suspended=bool(suspended),
        is_limit_up=limit_up,
        is_limit_down=limit_down,
    )


def _moving_average_close(bars_by_date: Mapping[date, StockDailyBar], days: Sequence[date], window: int, *, end_offset: int = 0) -> float | None:
    stop = len(days) - end_offset
    start = stop - window
    if start < 0:
        return None
    closes: list[float] = []
    for day in days[start:stop]:
        bar = bars_by_date.get(day)
        if bar is None:
            return None
        close_val = _finite_positive(bar.eff_close)
        if close_val is None:
            return None
        closes.append(close_val)
    return sum(closes) / window


def _prior_avg_amount(bars_by_date: Mapping[date, StockDailyBar], days: Sequence[date], window: int = 5) -> float | None:
    if len(days) <= window:
        return None
    amounts: list[float] = []
    for day in days[-window - 1:-1]:
        bar = bars_by_date.get(day)
        if bar is None or bar.is_suspended:
            return None
        amt = _finite_positive(bar.amount)
        if amt is None:
            return None
        amounts.append(amt)
    return sum(amounts) / window


def compute_sector_breadth(
    source: str,
    sector_type: str,
    members_by_sector: Mapping[str, Sequence[str]],
    stock_bars_by_code: Mapping[str, Sequence[StockDailyBar]],
    trading_days: Sequence[date],
    *,
    as_of: date,
    pit_status: str = "pit_exact",
) -> list[SectorBreadth]:
    """Aggregate real point-in-time sector internal breadth strictly using bars <= as_of."""
    calendar = list(trading_days)
    if calendar != sorted(set(calendar)) or as_of not in calendar:
        raise ValueError("trading_days must be sorted, unique, and contain as_of")
    end_idx = calendar.index(as_of)
    days = calendar[: end_idx + 1]
    allowed_days = set(days)

    enriched_index: dict[str, dict[date, StockDailyBar]] = {}
    for code, series in stock_bars_by_code.items():
        by_day: dict[date, StockDailyBar] = {}
        for bar in series:
            if bar.trade_date not in allowed_days:
                continue
            if bar.trade_date in by_day:
                raise ValueError(f"duplicate stock bar for {code} on {bar.trade_date}")
            by_day[bar.trade_date] = enrich_stock_bar(bar)
        enriched_index[str(code)] = by_day

    results: list[SectorBreadth] = []
    for sector_id in sorted(members_by_sector):
        member_codes = sorted({str(code) for code in members_by_sector[sector_id] if str(code)})
        member_count = len(member_codes)
        if member_count == 0:
            results.append(
                SectorBreadth(
                    source=source,
                    sector_type=sector_type,
                    sector_id=sector_id,
                    trade_date=as_of,
                    member_count=0,
                    valid_member_count=0,
                    breadth_coverage=None,
                    up_ratio=None,
                    limit_up_ratio=None,
                    median_pct_change=None,
                    vol_up_ratio=None,
                    above_ma20_up_ratio=None,
                    pit_status=pit_status,
                )
            )
            continue

        valid_pcts: list[float] = []
        up_count = 0
        limit_up_known = 0
        limit_up_count = 0
        vol_up_known = 0
        vol_up_count = 0
        ma20_known = 0
        ma20_up_count = 0

        for code in member_codes:
            by_day = enriched_index.get(code)
            if not by_day:
                continue
            today_bar = by_day.get(as_of)
            if today_bar is None or today_bar.is_suspended:
                continue
            close_val = _finite_positive(today_bar.close)
            pct = _finite(today_bar.pct_change)
            if close_val is None or pct is None:
                continue

            valid_pcts.append(pct)
            if pct > 0:
                up_count += 1
            if today_bar.is_limit_up is not None:
                limit_up_known += 1
                if today_bar.is_limit_up:
                    limit_up_count += 1

            today_amount = _finite_positive(today_bar.amount)
            avg5_amount = _prior_avg_amount(by_day, days, window=5)
            if today_amount is not None and avg5_amount is not None:
                vol_up_known += 1
                if pct > 0 and today_amount > avg5_amount:
                    vol_up_count += 1

            ma20 = _moving_average_close(by_day, days, 20, end_offset=0)
            prev_ma20 = _moving_average_close(by_day, days, 20, end_offset=1)
            eff_close_val = _finite_positive(today_bar.eff_close)
            if ma20 is not None and prev_ma20 is not None and eff_close_val is not None:
                ma20_known += 1
                if eff_close_val > ma20 and ma20 > prev_ma20:
                    ma20_up_count += 1

        valid_count = len(valid_pcts)
        breadth_coverage = valid_count / member_count
        if valid_count == 0:
            up_ratio = None
            limit_up_ratio = None
            median_pct = None
            vol_up_ratio = None
            above_ma20_up_ratio = None
        else:
            up_ratio = up_count / valid_count
            limit_up_ratio = (limit_up_count / limit_up_known) if limit_up_known > 0 else None
            median_pct = float(median(valid_pcts))
            vol_up_ratio = (vol_up_count / vol_up_known) if vol_up_known > 0 else None
            above_ma20_up_ratio = (ma20_up_count / ma20_known) if ma20_known > 0 else None

        results.append(
            SectorBreadth(
                source=source,
                sector_type=sector_type,
                sector_id=sector_id,
                trade_date=as_of,
                member_count=member_count,
                valid_member_count=valid_count,
                breadth_coverage=breadth_coverage,
                up_ratio=up_ratio,
                limit_up_ratio=limit_up_ratio,
                median_pct_change=median_pct,
                vol_up_ratio=vol_up_ratio,
                above_ma20_up_ratio=above_ma20_up_ratio,
                pit_status=pit_status,
            )
        )
    return results
