"""M4-1 sector capital, breadth, concentration, leader, overlap & snapshot foundation.

Design invariants verified in M4-0 (`sector_rotation/reports/m4_0_capital_probe.md`):
- Reuses a single shared full-A quote snapshot (~1.5s) + point-in-time `sector_members`.
- Never zero-fills missing `main_net_amount` or missing quotes.
- Isolates BSE (`market == 2` / `8`/`4`/`920`) `main_net_amount == 0.0` as `capital_unavailable_bse`
  so BSE stocks never dilute `net_inflow_ratio` or `capital_inflow_breadth`.
- Computes `net_inflow_ratio` strictly over the exact same valid-capital stock scope.
- Aggregates `industry` (HY) and `concept` (GN) strictly separately; never sums overlapping
  concepts as a market-wide capital total, and annotates concept overlap via shared leaders
  and Jaccard / `clustering.py` clusters.
- Stores confirmed close history (`sector_capital_daily`) strictly separately from intraday
  snapshots (`sector_capital_intraday`).
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime, time
import math
from typing import Any, Callable, Mapping, Sequence

from ..config import Config
from .breadth import StockDailyBar, enrich_stock_bar, is_st_stock
from .calendar import SHANGHAI, is_final_date
from .clustering import ClusteringResult, jaccard_similarity
from .members_sync import (
    _close_client_quietly,
    _default_tdx_client_factory,
    _format_server_update_time,
    _infer_market,
    _parse_server_update_date,
    _records_from_table,
    _shanghai,
    _capital_quote_fields,
)


SECTOR_TYPES: tuple[str, str] = ("industry", "concept")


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


def classify_board(code: str, market: int | None = None) -> str:
    """Classify A-share board (including ChiNext 302xxx such as 302132)."""
    code_s = str(code).strip()
    if market == 2 or code_s.startswith(("8", "4", "920")):
        return "BSE"
    if code_s.startswith(("688", "689")):
        return "STAR"
    if code_s.startswith("30"):
        return "CHINEXT"
    if code_s.startswith("60"):
        return "SH_MAIN"
    if code_s.startswith("00"):
        return "SZ_MAIN"
    return "OTHER"


def detect_session_phase(now: datetime) -> str:
    """Classify Shanghai local time into explicit A-share session phases."""
    cur = _shanghai(now)
    if cur.weekday() >= 5:
        return "weekend"
    t = cur.time().replace(tzinfo=None)
    if t < time(9, 15):
        return "pre_market"
    if time(9, 15) <= t < time(9, 30):
        return "call_auction"
    if time(9, 30) <= t <= time(11, 30):
        return "intraday_morning"
    if time(11, 30) < t < time(13, 0):
        return "lunch_break"
    if time(13, 0) <= t <= time(15, 0):
        return "intraday_afternoon"
    if time(15, 0) < t < time(16, 0):
        return "post_close_settling"
    return "post_close"


@dataclass(frozen=True)
class StockQuoteNormalized:
    stock_code: str
    stock_name: str
    market: int
    board: str
    close: float | None
    pre_close: float | None
    pre_close_source: str  # "quote" | "db_fallback" | "missing"
    pct_change: float | None  # decimal ratio e.g. 0.05 for +5%
    volume: float | None  # hands (100 shares)
    amount: float | None  # RMB yuan
    turnover: float | None  # percent 0..100
    main_net_amount: float | None  # RMB yuan; None when unavailable (never zero-filled)
    capital_available: bool
    capital_unavailable_reason: str | None  # "bse_unsupported" | "missing_field" | "suspended" | None
    is_st: bool
    is_suspended: bool
    is_limit_up: bool
    is_limit_down: bool
    server_update_date: date | None
    server_update_time: str | None

    @property
    def pct_change_pct(self) -> float | None:
        return self.pct_change * 100.0 if self.pct_change is not None else None

    @property
    def net_inflow_ratio(self) -> float | None:
        if not self.capital_available or self.main_net_amount is None:
            return None
        if self.amount is None or self.amount <= 0:
            return None
        return self.main_net_amount / self.amount

    def to_member_dict(self, *, resonance_score: float | None = None) -> dict[str, Any]:
        return {
            "stock_code": self.stock_code,
            "stock_name": self.stock_name,
            "market": self.market,
            "board": self.board,
            "close": round(self.close, 4) if self.close is not None else None,
            "pre_close": round(self.pre_close, 4) if self.pre_close is not None else None,
            "pre_close_source": self.pre_close_source,
            "pct_change": round(self.pct_change * 100.0, 2) if self.pct_change is not None else None,
            "amount": round(self.amount, 2) if self.amount is not None else None,
            "amount_yi": round(self.amount / 1e8, 3) if self.amount is not None else None,
            "volume": round(self.volume, 2) if self.volume is not None else None,
            "turnover": round(self.turnover, 3) if self.turnover is not None else None,
            "main_net_amount": round(self.main_net_amount, 2) if self.main_net_amount is not None else None,
            "main_net_amount_yi": round(self.main_net_amount / 1e8, 3) if self.main_net_amount is not None else None,
            "net_inflow_ratio": round(self.net_inflow_ratio, 5) if self.net_inflow_ratio is not None else None,
            "capital_available": self.capital_available,
            "capital_unavailable_reason": self.capital_unavailable_reason,
            "is_st": self.is_st,
            "is_suspended": self.is_suspended,
            "is_limit_up": self.is_limit_up,
            "is_limit_down": self.is_limit_down,
            "resonance_score": round(resonance_score, 2) if resonance_score is not None else None,
        }


@dataclass(frozen=True)
class MarketCapitalBenchmark:
    total_stocks: int
    active_stocks: int
    suspended_stocks: int
    capital_valid_stocks: int
    capital_non_zero_stocks: int
    bse_unavailable_stocks: int
    full_a_main_net_amount: float | None
    full_a_amount: float
    same_scope_amount: float
    active_equal_weight_pct: float | None
    up_count: int
    down_count: int
    flat_count: int
    up_ratio: float | None
    limit_up_count: int
    limit_down_count: int
    dominant_update_date: date | None
    dominant_update_time: str | None
    max_update_time: str | None

    @property
    def non_bse_active_capital_coverage(self) -> float:
        denom = max(0, self.active_stocks - self.bse_unavailable_stocks)
        return (self.capital_valid_stocks / denom) if denom > 0 else 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_stocks": self.total_stocks,
            "active_stocks": self.active_stocks,
            "suspended_stocks": self.suspended_stocks,
            "capital_valid_stocks": self.capital_valid_stocks,
            "capital_non_zero_stocks": self.capital_non_zero_stocks,
            "bse_unavailable_stocks": self.bse_unavailable_stocks,
            "non_bse_active_capital_coverage": round(self.non_bse_active_capital_coverage, 4),
            "full_a_main_net_amount": (
                round(self.full_a_main_net_amount, 2)
                if self.full_a_main_net_amount is not None
                else None
            ),
            "full_a_main_net_yi": (
                round(self.full_a_main_net_amount / 1e8, 2)
                if self.full_a_main_net_amount is not None
                else None
            ),
            "full_a_amount": round(self.full_a_amount, 2),
            "full_a_amount_yi": round(self.full_a_amount / 1e8, 2),
            "same_scope_amount_yi": round(self.same_scope_amount / 1e8, 2),
            "active_equal_weight_pct": (
                round(self.active_equal_weight_pct, 3)
                if self.active_equal_weight_pct is not None
                else None
            ),
            "up_count": self.up_count,
            "down_count": self.down_count,
            "flat_count": self.flat_count,
            "up_ratio": round(self.up_ratio, 4) if self.up_ratio is not None else None,
            "limit_up_count": self.limit_up_count,
            "limit_down_count": self.limit_down_count,
            "dominant_update_date": (
                self.dominant_update_date.isoformat() if self.dominant_update_date else None
            ),
            "dominant_update_time": self.dominant_update_time,
            "max_update_time": self.max_update_time,
        }


@dataclass(frozen=True)
class SectorLeaderRef:
    stock_code: str
    stock_name: str
    board: str
    pct_change: float | None  # percent points e.g. +10.02
    amount: float | None  # RMB yuan
    main_net_amount: float | None  # RMB yuan; None when unavailable (e.g. BSE)
    turnover: float | None  # percent 0..100
    is_limit_up: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "stock_code": self.stock_code,
            "stock_name": self.stock_name,
            "board": self.board,
            "pct_change": round(self.pct_change, 2) if self.pct_change is not None else None,
            "amount": round(self.amount, 2) if self.amount is not None else None,
            "amount_yi": round(self.amount / 1e8, 2) if self.amount is not None else None,
            "main_net_amount": (
                round(self.main_net_amount, 2) if self.main_net_amount is not None else None
            ),
            "main_net_yi": (
                round(self.main_net_amount / 1e8, 2) if self.main_net_amount is not None else None
            ),
            "turnover": round(self.turnover, 2) if self.turnover is not None else None,
            "is_limit_up": self.is_limit_up,
        }


@dataclass(frozen=True)
class SectorCapitalSnapshot:
    source: str
    sector_type: str
    sector_id: str
    sector_name: str
    trade_date: date
    member_count: int
    quoted_count: int
    active_count: int
    suspended_count: int
    quote_coverage: float
    capital_valid_count: int
    capital_non_zero_count: int
    capital_unavailable_bse_count: int
    capital_coverage: float | None
    main_net_amount: float | None
    same_scope_amount: float
    total_active_amount: float
    net_inflow_ratio: float | None
    equal_weight_pct: float | None
    relative_strength_pct: float | None
    up_count: int
    down_count: int
    flat_count: int
    up_ratio: float | None
    limit_up_count: int
    limit_up_density: float | None
    capital_inflow_breadth: float | None
    top3_positive_concentration: float | None
    gain_leader: SectorLeaderRef | None
    capital_leader: SectorLeaderRef | None
    turnover_core: SectorLeaderRef | None
    overlap_info: dict[str, Any] = field(default_factory=dict)
    delta_main_net_amount: float | None = None
    delta_net_inflow_ratio: float | None = None
    delta_relative_strength_pct: float | None = None
    delta_snapshot_id: str | None = None
    delta_seconds: float | None = None
    delta_status: str = "insufficient_history"
    server_update_date: date | None = None
    server_update_time: str | None = None
    pit_members_date: date | None = None
    pit_status: str = "pit_exact"
    data_status: str = "ok"

    def leaders_dict(self) -> dict[str, Any]:
        return {
            "gain_leader": self.gain_leader.to_dict() if self.gain_leader else None,
            "capital_leader": self.capital_leader.to_dict() if self.capital_leader else None,
            "turnover_core": self.turnover_core.to_dict() if self.turnover_core else None,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "sector_type": self.sector_type,
            "sector_id": self.sector_id,
            "sector_name": self.sector_name,
            "trade_date": self.trade_date.isoformat(),
            "member_count": self.member_count,
            "quoted_count": self.quoted_count,
            "active_count": self.active_count,
            "suspended_count": self.suspended_count,
            "quote_coverage": round(self.quote_coverage, 4),
            "capital_valid_count": self.capital_valid_count,
            "capital_non_zero_count": self.capital_non_zero_count,
            "capital_unavailable_bse_count": self.capital_unavailable_bse_count,
            "capital_coverage": (
                round(self.capital_coverage, 4) if self.capital_coverage is not None else None
            ),
            "main_net_amount": (
                round(self.main_net_amount, 2) if self.main_net_amount is not None else None
            ),
            "main_net_amount_yi": (
                round(self.main_net_amount / 1e8, 2) if self.main_net_amount is not None else None
            ),
            "same_scope_amount": round(self.same_scope_amount, 2),
            "same_scope_amount_yi": round(self.same_scope_amount / 1e8, 2),
            "total_active_amount": round(self.total_active_amount, 2),
            "total_active_amount_yi": round(self.total_active_amount / 1e8, 2),
            "net_inflow_ratio": (
                round(self.net_inflow_ratio, 5) if self.net_inflow_ratio is not None else None
            ),
            "equal_weight_pct": (
                round(self.equal_weight_pct, 2) if self.equal_weight_pct is not None else None
            ),
            "relative_strength_pct": (
                round(self.relative_strength_pct, 2)
                if self.relative_strength_pct is not None
                else None
            ),
            "up_count": self.up_count,
            "down_count": self.down_count,
            "flat_count": self.flat_count,
            "up_ratio": round(self.up_ratio, 4) if self.up_ratio is not None else None,
            "limit_up_count": self.limit_up_count,
            "limit_up_density": (
                round(self.limit_up_density, 4) if self.limit_up_density is not None else None
            ),
            "capital_inflow_breadth": (
                round(self.capital_inflow_breadth, 4)
                if self.capital_inflow_breadth is not None
                else None
            ),
            "top3_positive_concentration": (
                round(self.top3_positive_concentration, 4)
                if self.top3_positive_concentration is not None
                else None
            ),
            "leaders": self.leaders_dict(),
            "overlap_info": dict(self.overlap_info),
            "delta_main_net_amount": (
                round(self.delta_main_net_amount, 2)
                if self.delta_main_net_amount is not None
                else None
            ),
            "delta_main_net_yi": (
                round(self.delta_main_net_amount / 1e8, 3)
                if self.delta_main_net_amount is not None
                else None
            ),
            "delta_net_inflow_ratio": (
                round(self.delta_net_inflow_ratio, 5)
                if self.delta_net_inflow_ratio is not None
                else None
            ),
            "delta_relative_strength_pct": (
                round(self.delta_relative_strength_pct, 3)
                if self.delta_relative_strength_pct is not None
                else None
            ),
            "delta_snapshot_id": self.delta_snapshot_id,
            "delta_seconds": round(self.delta_seconds, 1) if self.delta_seconds is not None else None,
            "delta_status": self.delta_status,
            "server_update_date": (
                self.server_update_date.isoformat() if self.server_update_date else None
            ),
            "server_update_time": self.server_update_time,
            "pit_members_date": (
                self.pit_members_date.isoformat() if self.pit_members_date else None
            ),
            "pit_status": self.pit_status,
            "data_status": self.data_status,
        }

    def to_daily_db_row(self, *, fetched_at: datetime, available_at: datetime) -> dict[str, Any]:
        return {
            "source": self.source,
            "sector_type": self.sector_type,
            "sector_id": self.sector_id,
            "trade_date": self.trade_date,
            "sector_name": self.sector_name,
            "member_count": self.member_count,
            "quoted_count": self.quoted_count,
            "active_count": self.active_count,
            "suspended_count": self.suspended_count,
            "quote_coverage": self.quote_coverage,
            "capital_valid_count": self.capital_valid_count,
            "capital_non_zero_count": self.capital_non_zero_count,
            "capital_unavailable_bse_count": self.capital_unavailable_bse_count,
            "capital_coverage": self.capital_coverage,
            "main_net_amount": self.main_net_amount,
            "same_scope_amount": self.same_scope_amount,
            "total_active_amount": self.total_active_amount,
            "net_inflow_ratio": self.net_inflow_ratio,
            "equal_weight_pct": self.equal_weight_pct,
            "relative_strength_pct": self.relative_strength_pct,
            "up_count": self.up_count,
            "down_count": self.down_count,
            "flat_count": self.flat_count,
            "up_ratio": self.up_ratio,
            "limit_up_count": self.limit_up_count,
            "limit_up_density": self.limit_up_density,
            "capital_inflow_breadth": self.capital_inflow_breadth,
            "top3_positive_concentration": self.top3_positive_concentration,
            "leaders": self.leaders_dict(),
            "overlap_info": dict(self.overlap_info) if self.overlap_info else None,
            "server_update_date": self.server_update_date,
            "server_update_time": self.server_update_time,
            "fetched_at": fetched_at,
            "available_at": available_at,
            "pit_status": self.pit_status,
            "status": "final",
        }

    def to_intraday_db_row(
        self,
        *,
        snapshot_id: str,
        captured_at: datetime,
        session_phase: str,
    ) -> dict[str, Any]:
        return {
            "source": self.source,
            "sector_type": self.sector_type,
            "sector_id": self.sector_id,
            "trade_date": self.trade_date,
            "snapshot_id": snapshot_id,
            "sector_name": self.sector_name,
            "captured_at": captured_at,
            "session_phase": session_phase,
            "member_count": self.member_count,
            "quoted_count": self.quoted_count,
            "active_count": self.active_count,
            "suspended_count": self.suspended_count,
            "quote_coverage": self.quote_coverage,
            "capital_valid_count": self.capital_valid_count,
            "capital_non_zero_count": self.capital_non_zero_count,
            "capital_unavailable_bse_count": self.capital_unavailable_bse_count,
            "capital_coverage": self.capital_coverage,
            "main_net_amount": self.main_net_amount,
            "same_scope_amount": self.same_scope_amount,
            "total_active_amount": self.total_active_amount,
            "net_inflow_ratio": self.net_inflow_ratio,
            "equal_weight_pct": self.equal_weight_pct,
            "relative_strength_pct": self.relative_strength_pct,
            "up_count": self.up_count,
            "down_count": self.down_count,
            "flat_count": self.flat_count,
            "up_ratio": self.up_ratio,
            "limit_up_count": self.limit_up_count,
            "limit_up_density": self.limit_up_density,
            "capital_inflow_breadth": self.capital_inflow_breadth,
            "top3_positive_concentration": self.top3_positive_concentration,
            "delta_main_net_amount": self.delta_main_net_amount,
            "delta_net_inflow_ratio": self.delta_net_inflow_ratio,
            "delta_relative_strength_pct": self.delta_relative_strength_pct,
            "delta_snapshot_id": self.delta_snapshot_id,
            "delta_seconds": self.delta_seconds,
            "delta_status": self.delta_status,
            "leaders": self.leaders_dict(),
            "overlap_info": dict(self.overlap_info) if self.overlap_info else None,
            "server_update_date": self.server_update_date,
            "server_update_time": self.server_update_time,
            "pit_members_date": self.pit_members_date,
            "pit_status": self.pit_status,
        }


@dataclass(frozen=True)
class SectorCapitalBatch:
    source: str
    trade_date: date
    mode: str  # "close" | "intraday"
    snapshot_id: str
    captured_at: datetime
    session_phase: str
    pit_members_date: date | None
    pit_status: str
    market_benchmark: MarketCapitalBenchmark
    by_type: Mapping[str, tuple[SectorCapitalSnapshot, ...]]
    overlap_summary: Mapping[str, Any]
    duplicate_quote_rows: int = 0
    treat_bse_zero_capital_as_missing: bool = True

    def to_dict(self, *, top_n: int | None = None) -> dict[str, Any]:
        types_payload: dict[str, Any] = {}
        for stype in SECTOR_TYPES:
            items = self.by_type.get(stype) or ()
            ordered = sorted(
                items,
                key=lambda s: (
                    0 if s.main_net_amount is not None else 1,
                    -(s.main_net_amount or 0.0),
                    s.sector_id,
                ),
            )
            selected = ordered[:top_n] if top_n is not None else ordered
            types_payload[stype] = {
                "sector_count": len(items),
                "valid_capital_sectors": sum(1 for s in items if s.main_net_amount is not None),
                "low_quote_coverage_sectors": sum(1 for s in items if s.quote_coverage < 0.90),
                "low_capital_coverage_sectors": sum(
                    1 for s in items if s.capital_coverage is not None and s.capital_coverage < 0.80
                ),
                "sectors": [s.to_dict() for s in selected],
            }
        return {
            "source": self.source,
            "trade_date": self.trade_date.isoformat(),
            "mode": self.mode,
            "snapshot_id": self.snapshot_id,
            "captured_at": self.captured_at.isoformat(),
            "session_phase": self.session_phase,
            "pit_members_date": (
                self.pit_members_date.isoformat() if self.pit_members_date else None
            ),
            "pit_status": self.pit_status,
            "duplicate_quote_rows": self.duplicate_quote_rows,
            "treat_bse_zero_capital_as_missing": self.treat_bse_zero_capital_as_missing,
            "market_benchmark": self.market_benchmark.to_dict(),
            "overlap_summary": dict(self.overlap_summary),
            "types": types_payload,
        }


def normalize_full_a_quotes(
    records: Sequence[Mapping[str, Any]],
    *,
    trade_date: date,
    prev_close_fallback: Mapping[str, float] | None = None,
    treat_bse_zero_capital_as_missing: bool = True,
) -> tuple[dict[str, StockQuoteNormalized], MarketCapitalBenchmark, int]:
    """Normalize a full-A quote batch into deduplicated stock quotes and a market benchmark.

    Enforces M4-0 rules:
    - Live exchange `pre_close` takes precedence over `prev_close_fallback`.
    - Missing `main_net_amount` is NEVER zero-filled.
    - BSE (`market == 2` / `8`/`4`/`920`) `main_net_amount == 0.0` is isolated as unavailable.
    """
    by_code: dict[str, StockQuoteNormalized] = {}
    dup_count = 0

    date_counts: dict[date, int] = {}
    time_counts: dict[str, int] = {}
    max_time_str: str | None = None

    for row in records:
        raw_code = row.get("code") or row.get("stock_code")
        if raw_code is None:
            continue
        code = str(raw_code).strip()
        if not code or code.lower() == "nan":
            continue
        if code in by_code:
            dup_count += 1
            continue

        raw_name = row.get("name") or row.get("stock_name")
        name = (
            str(raw_name).strip()
            if raw_name is not None and str(raw_name).strip() not in ("", "None", "nan")
            else code
        )
        market = _infer_market(code, row.get("market"))
        board = classify_board(code, market)

        close_v = _finite(row.get("close"))
        quote_pre = _finite_pos(row.get("pre_close"))
        if quote_pre is not None:
            pre_v: float | None = quote_pre
            pre_src = "quote"
        elif prev_close_fallback and _finite_pos(prev_close_fallback.get(code)) is not None:
            pre_v = _finite_pos(prev_close_fallback.get(code))
            pre_src = "db_fallback"
        else:
            pre_v = None
            pre_src = "missing"

        open_v = _finite(row.get("open"))
        high_v = _finite(row.get("high"))
        low_v = _finite(row.get("low"))
        vol_v = _finite(row.get("vol") if "vol" in row else row.get("volume"))
        amt_v = _finite(row.get("amount"))
        to_v = _finite(row.get("turnover"))

        suspended = (
            close_v is None
            or close_v <= 0
            or (vol_v is not None and vol_v <= 0)
            or (amt_v is not None and amt_v <= 0)
        )

        bar = enrich_stock_bar(
            StockDailyBar(
                stock_code=code,
                trade_date=trade_date,
                open=open_v,
                high=high_v,
                low=low_v,
                close=None if suspended else close_v,
                pre_close=pre_v,
                volume=vol_v,
                amount=amt_v,
                stock_name=name,
                market=market,
                is_suspended=suspended,
            )
        )

        raw_mn = _finite(row.get("main_net_amount")) if "main_net_amount" in row else None
        if suspended:
            cap_val: float | None = None
            cap_ok = False
            cap_reason: str | None = "suspended"
        elif raw_mn is None:
            cap_val = None
            cap_ok = False
            cap_reason = "missing_field"
        elif treat_bse_zero_capital_as_missing and board == "BSE" and raw_mn == 0.0:
            cap_val = None
            cap_ok = False
            cap_reason = "bse_unsupported"
        else:
            cap_val = raw_mn
            cap_ok = True
            cap_reason = None

        upd_d = _parse_server_update_date(row.get("server_update_date"))
        upd_t = _format_server_update_time(row.get("server_update_time"))
        if upd_d is not None:
            date_counts[upd_d] = date_counts.get(upd_d, 0) + 1
        if upd_t is not None:
            time_counts[upd_t] = time_counts.get(upd_t, 0) + 1
            if max_time_str is None or upd_t > max_time_str:
                max_time_str = upd_t

        by_code[code] = StockQuoteNormalized(
            stock_code=code,
            stock_name=name,
            market=market,
            board=board,
            close=None if suspended else close_v,
            pre_close=pre_v,
            pre_close_source=pre_src,
            pct_change=bar.pct_change,
            volume=vol_v,
            amount=amt_v,
            turnover=to_v,
            main_net_amount=cap_val,
            capital_available=cap_ok,
            capital_unavailable_reason=cap_reason,
            is_st=bool(bar.is_st) if bar.is_st is not None else is_st_stock(name),
            is_suspended=bool(bar.is_suspended),
            is_limit_up=bool(bar.is_limit_up),
            is_limit_down=bool(bar.is_limit_down),
            server_update_date=upd_d,
            server_update_time=upd_t,
        )

    all_stocks = list(by_code.values())
    active = [s for s in all_stocks if not s.is_suspended]
    valid_cap = [s for s in active if s.capital_available and s.main_net_amount is not None]
    bse_unavail = sum(1 for s in active if s.capital_unavailable_reason == "bse_unsupported")

    active_pcts = [s.pct_change_pct for s in active if s.pct_change_pct is not None]
    mkt_eq_pct = (sum(active_pcts) / len(active_pcts)) if active_pcts else None
    up_cnt = sum(1 for s in active if s.pct_change is not None and s.pct_change > 0)
    down_cnt = sum(1 for s in active if s.pct_change is not None and s.pct_change < 0)
    flat_cnt = sum(1 for s in active if s.pct_change is not None and s.pct_change == 0)
    zt_cnt = sum(1 for s in active if s.is_limit_up)
    dt_cnt = sum(1 for s in active if s.is_limit_down)

    full_a_mn = sum(s.main_net_amount for s in valid_cap if s.main_net_amount is not None) if valid_cap else None
    full_a_amt = sum(s.amount for s in active if s.amount is not None and s.amount > 0)
    same_scope_amt = sum(s.amount for s in valid_cap if s.amount is not None and s.amount > 0)

    dom_date = max(date_counts.items(), key=lambda kv: (kv[1], kv[0]))[0] if date_counts else None
    dom_time = max(time_counts.items(), key=lambda kv: (kv[1], kv[0]))[0] if time_counts else None

    benchmark = MarketCapitalBenchmark(
        total_stocks=len(all_stocks),
        active_stocks=len(active),
        suspended_stocks=len(all_stocks) - len(active),
        capital_valid_stocks=len(valid_cap),
        capital_non_zero_stocks=sum(1 for s in valid_cap if s.main_net_amount and abs(s.main_net_amount) > 0),
        bse_unavailable_stocks=bse_unavail,
        full_a_main_net_amount=full_a_mn,
        full_a_amount=full_a_amt,
        same_scope_amount=same_scope_amt,
        active_equal_weight_pct=mkt_eq_pct,
        up_count=up_cnt,
        down_count=down_cnt,
        flat_count=flat_cnt,
        up_ratio=(up_cnt / len(active)) if active else None,
        limit_up_count=zt_cnt,
        limit_down_count=dt_cnt,
        dominant_update_date=dom_date,
        dominant_update_time=dom_time,
        max_update_time=max_time_str,
    )
    return by_code, benchmark, dup_count


def _to_leader_ref(stock: StockQuoteNormalized) -> SectorLeaderRef:
    return SectorLeaderRef(
        stock_code=stock.stock_code,
        stock_name=stock.stock_name,
        board=stock.board,
        pct_change=stock.pct_change_pct,
        amount=stock.amount,
        main_net_amount=stock.main_net_amount if stock.capital_available else None,
        turnover=stock.turnover,
        is_limit_up=stock.is_limit_up,
    )


def _compute_jaccard_overlap_peers(
    members_map: Mapping[str, Sequence[str]],
    names_map: Mapping[str, str],
    *,
    threshold: float,
    max_peers: int = 5,
) -> dict[str, list[dict[str, Any]]]:
    """Find top overlapping concept peers with Jaccard >= threshold using an inverted index."""
    sets_by_id: dict[str, set[str]] = {
        sid: {str(c).strip() for c in codes if str(c).strip()}
        for sid, codes in members_map.items()
    }
    stock_to_sectors: dict[str, list[str]] = {}
    for sid, cset in sets_by_id.items():
        for code in cset:
            stock_to_sectors.setdefault(code, []).append(sid)

    candidate_pairs: set[tuple[str, str]] = set()
    for sids in stock_to_sectors.values():
        if len(sids) < 2:
            continue
        sids_sorted = sorted(sids)
        for i in range(len(sids_sorted)):
            a = sids_sorted[i]
            for j in range(i + 1, len(sids_sorted)):
                candidate_pairs.add((a, sids_sorted[j]))

    peers: dict[str, list[dict[str, Any]]] = {sid: [] for sid in sets_by_id}
    for a, b in candidate_pairs:
        sim = jaccard_similarity(sets_by_id[a], sets_by_id[b])
        if sim is not None and sim >= threshold:
            shared = len(sets_by_id[a] & sets_by_id[b])
            peers[a].append({
                "sector_id": b,
                "sector_name": names_map.get(b, b),
                "jaccard": round(sim, 4),
                "shared_stocks": shared,
            })
            peers[b].append({
                "sector_id": a,
                "sector_name": names_map.get(a, a),
                "jaccard": round(sim, 4),
                "shared_stocks": shared,
            })

    for sid in peers:
        peers[sid].sort(key=lambda x: (-x["jaccard"], -x["shared_stocks"], x["sector_id"]))
        peers[sid] = peers[sid][:max_peers]
    return peers


def compute_sector_capital_batch(
    quote_records: Sequence[Mapping[str, Any]],
    members_by_type: Mapping[str, Mapping[str, Sequence[str]]],
    sector_names_by_type: Mapping[str, Mapping[str, str]],
    *,
    trade_date: date,
    mode: str = "intraday",
    captured_at: datetime | None = None,
    snapshot_id: str | None = None,
    pit_members_date: date | None = None,
    pit_status: str = "pit_exact",
    prev_close_fallback: Mapping[str, float] | None = None,
    previous_batch: SectorCapitalBatch | None = None,
    previous_rows_by_type: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    previous_captured_at: datetime | None = None,
    previous_snapshot_id: str | None = None,
    clustering_result: ClusteringResult | None = None,
    jaccard_overlap_threshold: float = 0.30,
    treat_bse_zero_capital_as_missing: bool = True,
    source: str = "tdx",
) -> SectorCapitalBatch:
    """Aggregate HY and GN sector capital, breadth, concentration, leaders, overlap, and deltas.

    Strictly separates `industry` and `concept`; never zero-fills missing capital;
    computes `net_inflow_ratio` strictly on the same stock scope.
    """
    now_sh = _shanghai(captured_at)
    snap_id = snapshot_id or now_sh.strftime("%Y%m%dT%H%M%S")
    session_phase = detect_session_phase(now_sh)

    norm_quotes, benchmark, dup_count = normalize_full_a_quotes(
        quote_records,
        trade_date=trade_date,
        prev_close_fallback=prev_close_fallback,
        treat_bse_zero_capital_as_missing=treat_bse_zero_capital_as_missing,
    )

    # Index optional clustering_result for concepts
    cluster_by_concept: dict[str, dict[str, Any]] = {}
    if clustering_result is not None:
        cl_map = {cl.cluster_id: cl for cl in clustering_result.clusters}
        for cid, cl_id in clustering_result.concept_to_cluster.items():
            cl = cl_map.get(cl_id)
            if cl is not None:
                cluster_by_concept[str(cid)] = {
                    "cluster_id": cl.cluster_id,
                    "cluster_representative_id": cl.representative_id,
                    "cluster_representative_name": cl.representative_name,
                    "cluster_member_count": len(cl.member_concept_ids),
                }

    # Build previous snapshot lookup (either from in-memory SectorCapitalBatch or DB rows)
    prev_lookup: dict[tuple[str, str], Mapping[str, Any]] = {}
    prev_cap_at: datetime | None = None
    prev_snap_id: str | None = None
    prev_dom_time: str | None = None
    if previous_batch is not None and previous_batch.trade_date == trade_date:
        prev_cap_at = previous_batch.captured_at
        prev_snap_id = previous_batch.snapshot_id
        prev_dom_time = previous_batch.market_benchmark.dominant_update_time
        for stype in SECTOR_TYPES:
            for s in previous_batch.by_type.get(stype) or ():
                prev_lookup[(stype, s.sector_id)] = {
                    "main_net_amount": s.main_net_amount,
                    "net_inflow_ratio": s.net_inflow_ratio,
                    "relative_strength_pct": s.relative_strength_pct,
                    "total_active_amount": s.total_active_amount,
                    "server_update_time": s.server_update_time,
                }
    elif previous_rows_by_type:
        prev_cap_at = _shanghai(previous_captured_at) if previous_captured_at is not None else None
        prev_snap_id = previous_snapshot_id
        for stype in SECTOR_TYPES:
            for row in previous_rows_by_type.get(stype) or ():
                sid = str(row.get("sector_id") or "")
                if not sid:
                    continue
                if prev_cap_at is None and row.get("captured_at") is not None:
                    prev_cap_at = _shanghai(row["captured_at"])
                if prev_snap_id is None and row.get("snapshot_id"):
                    prev_snap_id = str(row["snapshot_id"])
                if prev_dom_time is None and row.get("server_update_time"):
                    prev_dom_time = str(row["server_update_time"])
                prev_lookup[(stype, sid)] = row

    by_type_raw: dict[str, list[SectorCapitalSnapshot]] = {}
    overlap_summary: dict[str, Any] = {
        "concept_capital_additive": False,
        "industry_amount_overlap_multiplier": None,
        "concept_amount_overlap_multiplier": None,
        "shared_concept_capital_leaders_top5": [],
        "shared_concept_gain_leaders_top5": [],
    }

    for sector_type in SECTOR_TYPES:
        members_map = members_by_type.get(sector_type) or {}
        names_map = sector_names_by_type.get(sector_type) or {}
        snapshots: list[SectorCapitalSnapshot] = []

        # Precompute Jaccard overlap peers for concepts only
        jaccard_peers = (
            _compute_jaccard_overlap_peers(
                members_map,
                names_map,
                threshold=jaccard_overlap_threshold,
            )
            if sector_type == "concept"
            else {}
        )

        for sector_id in sorted(members_map):
            codes = list(dict.fromkeys(str(c).strip() for c in members_map[sector_id] if str(c).strip()))
            if not codes:
                continue
            member_count = len(codes)
            quoted = [norm_quotes[c] for c in codes if c in norm_quotes]
            quoted_count = len(quoted)
            active = [q for q in quoted if not q.is_suspended]
            active_count = len(active)
            suspended_count = quoted_count - active_count
            quote_coverage = quoted_count / member_count

            # Price & breadth over active stocks
            up_cnt = sum(1 for q in active if q.pct_change is not None and q.pct_change > 0)
            down_cnt = sum(1 for q in active if q.pct_change is not None and q.pct_change < 0)
            flat_cnt = sum(1 for q in active if q.pct_change is not None and q.pct_change == 0)
            zt_cnt = sum(1 for q in active if q.is_limit_up)
            pcts = [q.pct_change_pct for q in active if q.pct_change_pct is not None]
            eq_pct = (sum(pcts) / len(pcts)) if pcts else None
            rs_pct = (
                eq_pct - benchmark.active_equal_weight_pct
                if (eq_pct is not None and benchmark.active_equal_weight_pct is not None)
                else None
            )

            # Capital over valid-capital active stocks (never zero-fill; BSE isolated)
            valid_cap = [q for q in active if q.capital_available and q.main_net_amount is not None]
            bse_unavail_cnt = sum(
                1 for q in active if q.capital_unavailable_reason == "bse_unsupported"
            )
            cap_valid_cnt = len(valid_cap)
            cap_non_zero_cnt = sum(
                1 for q in valid_cap if q.main_net_amount is not None and abs(q.main_net_amount) > 0
            )
            cap_coverage = (cap_valid_cnt / active_count) if active_count > 0 else None

            if cap_valid_cnt > 0:
                sec_mn: float | None = sum(
                    q.main_net_amount for q in valid_cap if q.main_net_amount is not None
                )
                same_scope_amt = sum(
                    q.amount for q in valid_cap if q.amount is not None and q.amount > 0
                )
                net_ratio = (sec_mn / same_scope_amt) if same_scope_amt > 0 else None
                pos_caps = sorted(
                    (q.main_net_amount for q in valid_cap if q.main_net_amount is not None and q.main_net_amount > 0),
                    reverse=True,
                )
                cap_breadth = len(pos_caps) / cap_valid_cnt
                pos_sum = sum(pos_caps)
                top3_conc = (sum(pos_caps[:3]) / pos_sum) if pos_sum > 0 else None
            else:
                sec_mn = None
                same_scope_amt = 0.0
                net_ratio = None
                cap_breadth = None
                top3_conc = None

            total_active_amt = sum(q.amount for q in active if q.amount is not None and q.amount > 0)

            # Leaders
            gain_cands = [q for q in active if q.pct_change is not None]
            gain_leader = (
                _to_leader_ref(max(gain_cands, key=lambda q: (q.pct_change or -9e9, q.amount or 0.0)))
                if gain_cands
                else None
            )
            cap_leader = (
                _to_leader_ref(
                    max(valid_cap, key=lambda q: (q.main_net_amount or -9e18, q.amount or 0.0))
                )
                if valid_cap
                else None
            )
            amt_cands = [q for q in active if q.amount is not None and q.amount > 0]
            turnover_core = (
                _to_leader_ref(max(amt_cands, key=lambda q: q.amount or 0.0))
                if amt_cands
                else None
            )

            # Data quality status
            if cap_valid_cnt == 0:
                data_status = "capital_missing"
            elif quote_coverage < 0.90:
                data_status = "low_quote_coverage"
            elif cap_coverage is not None and cap_coverage < 0.80:
                data_status = "low_capital_coverage"
            else:
                data_status = "ok"

            overlap_info: dict[str, Any] = {}
            if sector_type == "concept":
                if sector_id in cluster_by_concept:
                    overlap_info.update(cluster_by_concept[sector_id])
                if jaccard_peers.get(sector_id):
                    overlap_info["overlap_peers"] = jaccard_peers[sector_id]

            snapshots.append(
                SectorCapitalSnapshot(
                    source=source,
                    sector_type=sector_type,
                    sector_id=sector_id,
                    sector_name=names_map.get(sector_id, sector_id),
                    trade_date=trade_date,
                    member_count=member_count,
                    quoted_count=quoted_count,
                    active_count=active_count,
                    suspended_count=suspended_count,
                    quote_coverage=quote_coverage,
                    capital_valid_count=cap_valid_cnt,
                    capital_non_zero_count=cap_non_zero_cnt,
                    capital_unavailable_bse_count=bse_unavail_cnt,
                    capital_coverage=cap_coverage,
                    main_net_amount=sec_mn,
                    same_scope_amount=same_scope_amt,
                    total_active_amount=total_active_amt,
                    net_inflow_ratio=net_ratio,
                    equal_weight_pct=eq_pct,
                    relative_strength_pct=rs_pct,
                    up_count=up_cnt,
                    down_count=down_cnt,
                    flat_count=flat_cnt,
                    up_ratio=(up_cnt / active_count) if active_count > 0 else None,
                    limit_up_count=zt_cnt,
                    limit_up_density=(zt_cnt / active_count) if active_count > 0 else None,
                    capital_inflow_breadth=cap_breadth,
                    top3_positive_concentration=top3_conc,
                    gain_leader=gain_leader,
                    capital_leader=cap_leader,
                    turnover_core=turnover_core,
                    overlap_info=overlap_info,
                    server_update_date=benchmark.dominant_update_date,
                    server_update_time=benchmark.dominant_update_time,
                    pit_members_date=pit_members_date or trade_date,
                    pit_status=pit_status,
                    data_status=data_status,
                )
            )

        # Annotate shared leaders for concepts (proves/flags concept overlap in UI)
        if sector_type == "concept" and snapshots:
            cap_leader_sectors: dict[str, list[str]] = {}
            gain_leader_sectors: dict[str, list[str]] = {}
            for s in snapshots:
                if s.capital_leader:
                    key = f"{s.capital_leader.stock_code} {s.capital_leader.stock_name}"
                    cap_leader_sectors.setdefault(key, []).append(s.sector_name)
                if s.gain_leader:
                    key = f"{s.gain_leader.stock_code} {s.gain_leader.stock_name}"
                    gain_leader_sectors.setdefault(key, []).append(s.sector_name)

            updated: list[SectorCapitalSnapshot] = []
            for s in snapshots:
                ov = dict(s.overlap_info)
                if s.capital_leader:
                    key = f"{s.capital_leader.stock_code} {s.capital_leader.stock_name}"
                    others = [n for n in cap_leader_sectors.get(key, []) if n != s.sector_name]
                    if others:
                        ov["shared_capital_leader_count"] = len(others) + 1
                        ov["shared_capital_leader_peers"] = others[:6]
                if s.gain_leader:
                    key = f"{s.gain_leader.stock_code} {s.gain_leader.stock_name}"
                    others = [n for n in gain_leader_sectors.get(key, []) if n != s.sector_name]
                    if others:
                        ov["shared_gain_leader_count"] = len(others) + 1
                        ov["shared_gain_leader_peers"] = others[:6]
                updated.append(replace(s, overlap_info=ov))
            snapshots = updated

            overlap_summary["shared_concept_capital_leaders_top5"] = [
                {"stock": k, "sector_count": len(v)}
                for k, v in sorted(cap_leader_sectors.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:5]
                if len(v) > 1
            ]
            overlap_summary["shared_concept_gain_leaders_top5"] = [
                {"stock": k, "sector_count": len(v)}
                for k, v in sorted(gain_leader_sectors.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:5]
                if len(v) > 1
            ]

        sum_amt = sum(s.total_active_amount for s in snapshots)
        mult = round(sum_amt / benchmark.full_a_amount, 3) if benchmark.full_a_amount > 0 else None
        overlap_summary[f"{sector_type}_amount_overlap_multiplier"] = mult
        by_type_raw[sector_type] = snapshots

    # Compute consecutive-snapshot deltas if previous snapshot exists
    has_previous = bool(prev_lookup)
    any_market_changed = False
    if has_previous:
        if (
            benchmark.dominant_update_time is not None
            and prev_dom_time is not None
            and benchmark.dominant_update_time != prev_dom_time
        ):
            any_market_changed = True
        else:
            for stype in SECTOR_TYPES:
                for s in by_type_raw[stype]:
                    prev = prev_lookup.get((stype, s.sector_id))
                    if prev is None:
                        continue
                    prev_mn = _finite(prev.get("main_net_amount"))
                    prev_amt = _finite(prev.get("total_active_amount"))
                    if (
                        s.main_net_amount is not None
                        and prev_mn is not None
                        and abs(s.main_net_amount - prev_mn) > 1e-4
                    ) or (
                        prev_amt is not None and abs(s.total_active_amount - prev_amt) > 1e-4
                    ):
                        any_market_changed = True
                        break
                if any_market_changed:
                    break

    delta_secs = (
        max(0.0, (now_sh - prev_cap_at).total_seconds())
        if prev_cap_at is not None
        else None
    )

    by_type_final: dict[str, tuple[SectorCapitalSnapshot, ...]] = {}
    for stype in SECTOR_TYPES:
        out_list: list[SectorCapitalSnapshot] = []
        for s in by_type_raw[stype]:
            if not has_previous:
                out_list.append(replace(s, delta_status="insufficient_history"))
                continue
            prev = prev_lookup.get((stype, s.sector_id))
            if prev is None:
                out_list.append(replace(s, delta_status="insufficient_history"))
                continue
            if not any_market_changed:
                out_list.append(
                    replace(
                        s,
                        delta_snapshot_id=prev_snap_id,
                        delta_seconds=delta_secs,
                        delta_status="stale_unchanged",
                    )
                )
                continue
            prev_mn = _finite(prev.get("main_net_amount"))
            prev_nr = _finite(prev.get("net_inflow_ratio"))
            prev_rs = _finite(prev.get("relative_strength_pct"))
            if s.main_net_amount is None or prev_mn is None:
                out_list.append(
                    replace(
                        s,
                        delta_snapshot_id=prev_snap_id,
                        delta_seconds=delta_secs,
                        delta_status="missing_capital",
                    )
                )
                continue
            out_list.append(
                replace(
                    s,
                    delta_main_net_amount=s.main_net_amount - prev_mn,
                    delta_net_inflow_ratio=(
                        s.net_inflow_ratio - prev_nr
                        if (s.net_inflow_ratio is not None and prev_nr is not None)
                        else None
                    ),
                    delta_relative_strength_pct=(
                        s.relative_strength_pct - prev_rs
                        if (s.relative_strength_pct is not None and prev_rs is not None)
                        else None
                    ),
                    delta_snapshot_id=prev_snap_id,
                    delta_seconds=delta_secs,
                    delta_status="ok",
                )
            )
        by_type_final[stype] = tuple(out_list)

    return SectorCapitalBatch(
        source=source,
        trade_date=trade_date,
        mode=mode,
        snapshot_id=snap_id,
        captured_at=now_sh,
        session_phase=session_phase,
        pit_members_date=pit_members_date or trade_date,
        pit_status=pit_status,
        market_benchmark=benchmark,
        by_type=by_type_final,
        overlap_summary=overlap_summary,
        duplicate_quote_rows=dup_count,
        treat_bse_zero_capital_as_missing=treat_bse_zero_capital_as_missing,
    )


def build_sector_member_details(
    member_codes: Sequence[str],
    normalized_quotes: Mapping[str, StockQuoteNormalized],
    *,
    sort_by: str = "main_net_amount",
    descending: bool = True,
    resonance_scores: Mapping[str, float] | None = None,
) -> list[dict[str, Any]]:
    """Build sortable constituent details for a sector with missing values always placed last."""
    valid_sort_fields = {"pct_change", "amount", "main_net_amount", "turnover", "resonance_score"}
    key_field = sort_by if sort_by in valid_sort_fields else "main_net_amount"

    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_code in member_codes:
        code = str(raw_code).strip()
        if not code or code in seen:
            continue
        seen.add(code)
        q = normalized_quotes.get(code)
        res_score = _finite(resonance_scores.get(code)) if resonance_scores else None
        if q is not None:
            rows.append(q.to_member_dict(resonance_score=res_score))
        else:
            rows.append({
                "stock_code": code,
                "stock_name": code,
                "market": _infer_market(code, None),
                "board": classify_board(code, None),
                "close": None,
                "pre_close": None,
                "pre_close_source": "missing",
                "pct_change": None,
                "amount": None,
                "amount_yi": None,
                "volume": None,
                "turnover": None,
                "main_net_amount": None,
                "main_net_amount_yi": None,
                "net_inflow_ratio": None,
                "capital_available": False,
                "capital_unavailable_reason": "missing_quote",
                "is_st": False,
                "is_suspended": True,
                "is_limit_up": False,
                "is_limit_down": False,
                "resonance_score": round(res_score, 2) if res_score is not None else None,
            })

    def _sort_key(item: Mapping[str, Any]) -> tuple[int, float, str]:
        val = _finite(item.get(key_field))
        if val is None:
            return (1, 0.0, str(item["stock_code"]))
        return (0, -val if descending else val, str(item["stock_code"]))

    rows.sort(key=_sort_key)
    return rows


def load_pit_members_and_names(
    repo: Any,
    *,
    source: str = "tdx",
    trade_date: date,
    as_of: datetime | None = None,
    allow_latest_prior: bool = False,
) -> tuple[dict[str, dict[str, list[str]]], dict[str, dict[str, str]], date | None, str]:
    """Load PIT sector_members and sector names from DuckDB.

    - `allow_latest_prior=False` (close mode): strictly requires exact `trade_date` PIT members.
    - `allow_latest_prior=True` (intraday mode): uses exact `trade_date` if present, otherwise
      falls back to the latest confirmed PIT date strictly <= `trade_date` honoring `as_of`,
      tagged `prior_close_pit_members`.
    """
    members_by_type: dict[str, dict[str, list[str]]] = {"industry": {}, "concept": {}}
    names_by_type: dict[str, dict[str, str]] = {"industry": {}, "concept": {}}
    used_dates: list[date] = []
    pit_statuses: set[str] = set()

    for stype in SECTOR_TYPES:
        df, status = repo.sector_members_on_date(
            source, stype, trade_date, as_of=as_of, allow_static_members_replay=False
        )
        eff_date = trade_date
        if df.empty and allow_latest_prior and hasattr(repo, "latest_pit_members_date"):
            prior_day = repo.latest_pit_members_date(
                source, stype, on_or_before=trade_date, as_of=as_of
            )
            if prior_day is not None:
                df, _ = repo.sector_members_on_date(
                    source, stype, prior_day, as_of=as_of, allow_static_members_replay=False
                )
                eff_date = prior_day
                status = "prior_close_pit_members" if prior_day < trade_date else "pit_exact"

        pit_statuses.add(status)
        if not df.empty:
            used_dates.append(eff_date)
            for row in df.to_dict(orient="records"):
                sid = str(row["sector_id"])
                code = str(row["stock_code"])
                members_by_type[stype].setdefault(sid, []).append(code)

        # Load catalog names (prefer sector_daily on eff_date, fallback to sector_info)
        cat_map = repo.sector_catalog_map(source, stype, as_of_date=eff_date)
        info_map = repo.sector_catalog_map(source, stype, as_of_date=None)
        merged_names = dict(info_map)
        merged_names.update(cat_map)
        names_by_type[stype] = merged_names

    resolved_date = min(used_dates) if used_dates else None
    if not used_dates:
        overall_status = "missing_pit_members"
    elif "prior_close_pit_members" in pit_statuses:
        overall_status = "prior_close_pit_members"
    elif "missing_pit_members" in pit_statuses:
        overall_status = "partial_pit_members"
    else:
        overall_status = "pit_exact"
    return members_by_type, names_by_type, resolved_date, overall_status


def load_prev_close_fallback(
    repo: Any,
    *,
    source: str = "tdx",
    before_date: date,
    as_of: datetime | None = None,
) -> dict[str, float]:
    """Load latest confirmed stock_daily closes strictly before before_date for pre_close fallback."""
    if not hasattr(repo, "stock_sync_watermarks"):
        return {}
    watermarks = repo.stock_sync_watermarks(source, before_date=before_date, as_of=as_of)
    return {
        str(code): float(meta["last_raw_close"])
        for code, meta in watermarks.items()
        if meta.get("last_raw_close") is not None and float(meta["last_raw_close"]) > 0
    }


def persist_sector_capital_close(
    repo: Any,
    batch: SectorCapitalBatch,
    *,
    config: Config | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Persist confirmed post-close sector capital snapshot to `sector_capital_daily`."""
    cfg = config or Config()
    if not force and not is_final_date(batch.trade_date, batch.captured_at):
        return {"written": False, "reason": "not_final_date", "rows_written": 0}
    if batch.pit_status != "pit_exact" and not force:
        return {
            "written": False,
            "reason": f"pit_members_not_exact:{batch.pit_status}",
            "rows_written": 0,
        }

    upd_date = batch.market_benchmark.dominant_update_date
    if not force and upd_date is not None and upd_date != batch.trade_date:
        return {
            "written": False,
            "reason": "server_update_date_mismatch",
            "server_update_date": upd_date.isoformat(),
            "rows_written": 0,
        }
    cov = batch.market_benchmark.non_bse_active_capital_coverage
    if not force and cov < cfg.sector_capital_min_coverage:
        return {
            "written": False,
            "reason": "coverage_below_threshold",
            "coverage_ratio": round(cov, 4),
            "rows_written": 0,
        }

    avail = datetime(
        batch.trade_date.year,
        batch.trade_date.month,
        batch.trade_date.day,
        16,
        0,
        tzinfo=SHANGHAI,
    )
    rows: list[dict[str, Any]] = []
    counts_by_type: dict[str, int] = {}
    for stype in SECTOR_TYPES:
        items = batch.by_type.get(stype) or ()
        counts_by_type[stype] = len(items)
        for item in items:
            rows.append(item.to_daily_db_row(fetched_at=batch.captured_at, available_at=avail))

    if not rows:
        return {"written": False, "reason": "no_sector_rows", "rows_written": 0}
    written = repo.upsert_sector_capital_daily(rows)
    return {
        "written": True,
        "trade_date": batch.trade_date.isoformat(),
        "rows_written": written,
        "industry_rows": counts_by_type.get("industry", 0),
        "concept_rows": counts_by_type.get("concept", 0),
        "non_bse_capital_coverage": round(cov, 4),
        "server_update_date": upd_date.isoformat() if upd_date else None,
        "server_update_time": batch.market_benchmark.dominant_update_time,
    }


def persist_sector_capital_intraday(
    repo: Any,
    batch: SectorCapitalBatch,
    *,
    skip_if_stale_unchanged: bool = True,
) -> dict[str, Any]:
    """Persist one intraday sector capital snapshot to `sector_capital_intraday` ONLY."""
    all_items = [
        item
        for stype in SECTOR_TYPES
        for item in (batch.by_type.get(stype) or ())
    ]
    if not all_items:
        return {"written": False, "reason": "no_sector_rows", "rows_written": 0}

    if skip_if_stale_unchanged and all(item.delta_status == "stale_unchanged" for item in all_items):
        return {
            "written": False,
            "reason": "stale_unchanged_skipped",
            "snapshot_id": batch.snapshot_id,
            "rows_written": 0,
        }

    rows = [
        item.to_intraday_db_row(
            snapshot_id=batch.snapshot_id,
            captured_at=batch.captured_at,
            session_phase=batch.session_phase,
        )
        for item in all_items
    ]
    written = repo.upsert_sector_capital_intraday(rows)
    return {
        "written": True,
        "trade_date": batch.trade_date.isoformat(),
        "snapshot_id": batch.snapshot_id,
        "session_phase": batch.session_phase,
        "rows_written": written,
    }


def build_intraday_sector_capital_snapshot(
    repo: Any,
    intraday_snapshot: Any,
    *,
    trade_date: date,
    source: str = "tdx",
    as_of: datetime | None = None,
    previous_batch: SectorCapitalBatch | None = None,
    clustering_result: ClusteringResult | None = None,
    config: Config | None = None,
    persist_intraday: bool = False,
) -> SectorCapitalBatch:
    """Build in-memory intraday HY/GN sector capital batch from a shared IntradayMarketSnapshot."""
    cfg = config or Config()
    quote_time = _shanghai(getattr(intraday_snapshot, "quote_time", None) or as_of)
    quote_records = tuple(getattr(intraday_snapshot, "stock_quotes", ()) or ())
    members_by_type, names_by_type, pit_date, pit_status = load_pit_members_and_names(
        repo,
        source=source,
        trade_date=trade_date,
        as_of=as_of or quote_time,
        allow_latest_prior=True,
    )
    prev_close = load_prev_close_fallback(
        repo,
        source=source,
        before_date=trade_date,
        as_of=as_of or quote_time,
    )

    prev_rows_by_type: dict[str, list[dict[str, Any]]] | None = None
    prev_cap_at: datetime | None = None
    prev_snap_id: str | None = None
    if previous_batch is None and hasattr(repo, "latest_sector_capital_intraday"):
        loaded: dict[str, list[dict[str, Any]]] = {}
        for stype in SECTOR_TYPES:
            sid, cap_at, rows = repo.latest_sector_capital_intraday(
                source, stype, trade_date, before_captured_at=quote_time
            )
            if rows:
                loaded[stype] = rows
                if prev_snap_id is None:
                    prev_snap_id = sid
                if prev_cap_at is None:
                    prev_cap_at = cap_at
        if loaded:
            prev_rows_by_type = loaded

    batch = compute_sector_capital_batch(
        quote_records,
        members_by_type,
        names_by_type,
        trade_date=trade_date,
        mode="intraday",
        captured_at=quote_time,
        pit_members_date=pit_date,
        pit_status=pit_status,
        prev_close_fallback=prev_close,
        previous_batch=previous_batch,
        previous_rows_by_type=prev_rows_by_type,
        previous_captured_at=prev_cap_at,
        previous_snapshot_id=prev_snap_id,
        clustering_result=clustering_result,
        jaccard_overlap_threshold=cfg.sector_capital_overlap_jaccard,
        treat_bse_zero_capital_as_missing=cfg.sector_capital_bse_isolate_zero,
        source=source,
    )
    if persist_intraday:
        persist_sector_capital_intraday(repo, batch)
    return batch


def sync_sector_capital_close_snapshot(
    repo: Any,
    *,
    trade_date: date,
    now: datetime | None = None,
    source: str = "tdx",
    quote_records: Sequence[Mapping[str, Any]] | None = None,
    members_by_type: Mapping[str, Mapping[str, Sequence[str]]] | None = None,
    sector_names_by_type: Mapping[str, Mapping[str, str]] | None = None,
    client: Any = None,
    client_factory: Callable[[], Any] = _default_tdx_client_factory,
    config: Config | None = None,
    persist: bool = True,
    force: bool = False,
) -> tuple[SectorCapitalBatch | None, dict[str, Any]]:
    """Capture & optionally persist confirmed close HY/GN sector capital into `sector_capital_daily`.

    When `quote_records` is supplied (e.g. from `members_sync`), performs zero network calls.
    """
    cfg = config or Config()
    current = _shanghai(now)
    if persist and not force and not is_final_date(trade_date, current):
        return None, {"written": False, "reason": "not_final_date", "rows_written": 0}

    records_list: list[Mapping[str, Any]]
    if quote_records is not None:
        records_list = list(quote_records)
    else:
        from easy_tdx.mac.enums import Category

        owns_client = client is None
        active_client = client if client is not None else client_factory()
        try:
            fields_arg = _capital_quote_fields()
            try:
                if fields_arg is not None:
                    df = active_client.get_stock_quotes_list(
                        Category.A, count=6500, fields=fields_arg
                    )
                else:
                    df = active_client.get_stock_quotes_list(Category.A, count=6500)
            except TypeError:
                df = active_client.get_stock_quotes_list(Category.A, count=6500)
            records_list = _records_from_table(df)
        finally:
            if owns_client:
                _close_client_quietly(active_client)

    if not records_list:
        return None, {"written": False, "reason": "empty_quotes", "rows_written": 0}

    if members_by_type is None or sector_names_by_type is None:
        loaded_members, loaded_names, pit_date, pit_status = load_pit_members_and_names(
            repo,
            source=source,
            trade_date=trade_date,
            as_of=current,
            allow_latest_prior=False,
        )
        eff_members = members_by_type if members_by_type is not None else loaded_members
        eff_names = sector_names_by_type if sector_names_by_type is not None else loaded_names
    else:
        eff_members = members_by_type
        eff_names = sector_names_by_type
        pit_date = trade_date
        pit_status = "pit_exact"

    if not any(eff_members.get(st) for st in SECTOR_TYPES):
        return None, {
            "written": False,
            "reason": "missing_pit_members",
            "rows_written": 0,
        }

    prev_close = load_prev_close_fallback(
        repo,
        source=source,
        before_date=trade_date,
        as_of=current,
    )
    batch = compute_sector_capital_batch(
        records_list,
        eff_members,
        eff_names,
        trade_date=trade_date,
        mode="close",
        captured_at=current,
        pit_members_date=pit_date,
        pit_status=pit_status,
        prev_close_fallback=prev_close,
        jaccard_overlap_threshold=cfg.sector_capital_overlap_jaccard,
        treat_bse_zero_capital_as_missing=cfg.sector_capital_bse_isolate_zero,
        source=source,
    )
    from .volume_price_resonance import compute_members_digest

    hy_digest = compute_members_digest(eff_members.get("industry"))
    if not persist:
        return batch, {
            "written": False,
            "reason": "read_only_preview",
            "rows_written": 0,
            "industry_members_digest": hy_digest,
        }
    persist_res = persist_sector_capital_close(repo, batch, config=cfg, force=force)
    if isinstance(persist_res, dict) and hy_digest is not None:
        persist_res = dict(persist_res, industry_members_digest=hy_digest)
        if persist_res.get("written"):
            from .vp_stock_flow import quote_batch_digest

            persist_res["quote_batch_digest"] = quote_batch_digest(records_list)
            persist_res["quote_captured_at"] = batch.captured_at.isoformat()
    return batch, persist_res
