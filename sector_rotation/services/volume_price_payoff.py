"""P0/P1/P2 Payoff Ratio Evaluation, Execution Simulation, Rolling Validation & Intraday Retention.

Implements comparable trade-level execution simulation (raw-price limit-up/down & suspension
handling, QFQ continuity verification, 0/20/40 bps round-trip friction sensitivity), stratified
group comparisons, P1 single-variable controls (space-risk rerank/filter, next-day gap filter
with opportunity cost, invalidation-stop exit), P2 rolling time-series validation, paired
contiguous block bootstrap 95% CIs, equal-budget portfolio max drawdown verification, and
intraday-to-close snapshot retention tracking.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
import json
import math
from pathlib import Path
import random
from statistics import median
from typing import Any, Mapping, Sequence

from .breadth import StockDailyBar, detect_limit_flags, infer_price_limit_ratio


ZERO_RETURN_EPS = 1e-12
DEFAULT_COST_BPS_GRID: tuple[float, ...] = (0.0, 20.0, 40.0)
SCORE_BUCKETS: tuple[tuple[str, float | None, float | None], ...] = (
    ("<70", None, 70.0),
    ("[70,75)", 70.0, 75.0),
    ("[75,80)", 75.0, 80.0),
    (">=80", 80.0, None),
)


def _finite(value: Any) -> float | None:
    if value is None or isinstance(value, bool) or value == "":
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _finite_pos(value: Any) -> float | None:
    parsed = _finite(value)
    return parsed if parsed is not None and parsed > 0 else None


def compute_atr14(
    by_day: Mapping[date, StockDailyBar],
    days: Sequence[date],
    *,
    period: int = 14,
) -> float | None:
    """Compute simple average True Range over `period` trading days ending at `days[-1]` (strictly <= T)."""
    t_idx = len(days) - 1
    if t_idx < period:
        return None
    trs: list[float] = []
    for idx in range(t_idx - period + 1, t_idx + 1):
        bar = by_day.get(days[idx])
        prev = by_day.get(days[idx - 1])
        if bar is None or prev is None or bar.is_suspended:
            return None
        h = _finite_pos(bar.eff_high)
        l = _finite_pos(bar.eff_low)
        pc = _finite_pos(prev.eff_close)
        if h is None or l is None or pc is None or h < l:
            return None
        tr = max(h - l, abs(h - pc), abs(l - pc))
        if not math.isfinite(tr) or tr < 0:
            return None
        trs.append(tr)
    if len(trs) != period:
        return None
    atr = sum(trs) / period
    return atr if atr > 0 else None


def compute_space_risk_metrics(
    *,
    ref_close: float | None,
    resistance: float | None,
    invalidation: float | None,
    atr14: float | None,
) -> dict[str, Any]:
    """Compute Space-to-Risk Ratio strictly from day <= T geometry.

    Formula:
        (resistance - ref_close) / max(ref_close - invalidation, 0.5 * atr14)

    Edge cases (`broken_resistance`, `invalid_price`, `insufficient_window`) are explicitly
    tagged so callers can list them separately while preserving original ordering.
    """
    rc = _finite(ref_close)
    res = _finite(resistance)
    inv = _finite(invalidation)
    atr = _finite(atr14)

    if rc is None or res is None or inv is None or atr is None:
        return {
            "ref_close": round(rc, 4) if rc is not None else None,
            "resistance": round(res, 4) if res is not None else None,
            "invalidation": round(inv, 4) if inv is not None else None,
            "atr14": round(atr, 4) if atr is not None else None,
            "space_distance": None,
            "risk_distance": None,
            "space_risk_ratio": None,
            "space_risk_status": "insufficient_window",
        }

    if rc <= 0 or res <= 0 or inv <= 0 or atr <= 0 or inv > rc + 1e-6:
        return {
            "ref_close": round(rc, 4),
            "resistance": round(res, 4),
            "invalidation": round(inv, 4),
            "atr14": round(atr, 4),
            "space_distance": None,
            "risk_distance": None,
            "space_risk_ratio": None,
            "space_risk_status": "invalid_price",
        }

    risk_dist = max(rc - inv, 0.5 * atr)
    space_dist = res - rc
    if space_dist <= 1e-12:
        return {
            "ref_close": round(rc, 4),
            "resistance": round(res, 4),
            "invalidation": round(inv, 4),
            "atr14": round(atr, 4),
            "space_distance": round(space_dist, 4),
            "risk_distance": round(risk_dist, 4),
            "space_risk_ratio": None,
            "space_risk_status": "broken_resistance",
        }

    ratio = space_dist / risk_dist
    return {
        "ref_close": round(rc, 4),
        "resistance": round(res, 4),
        "invalidation": round(inv, 4),
        "atr14": round(atr, 4),
        "space_distance": round(space_dist, 4),
        "risk_distance": round(risk_dist, 4),
        "space_risk_ratio": round(ratio, 4),
        "space_risk_status": "valid",
    }


def _check_step_continuity(
    code: str,
    prev_bar: StockDailyBar,
    curr_bar: StockDailyBar,
) -> bool:
    """Verify QFQ/raw price caliber consistency & ex-rights continuity between adjacent valid bars."""
    prev_qfq = prev_bar.qfq_close is not None
    curr_qfq = curr_bar.qfq_close is not None
    if prev_qfq != curr_qfq:
        return False
    prev_raw = _finite_pos(prev_bar.close)
    curr_raw = _finite_pos(curr_bar.close)
    prev_eff = _finite_pos(prev_bar.eff_close)
    curr_eff = _finite_pos(curr_bar.eff_close)
    if prev_raw is None or curr_raw is None or prev_eff is None or curr_eff is None:
        return False

    curr_pre = _finite_pos(curr_bar.pre_close)
    ex_event = curr_pre is not None and abs(curr_pre - prev_raw) >= 0.01
    if ex_event:
        if not (prev_qfq and curr_qfq):
            return False
        eff_ret = curr_eff / prev_eff - 1.0
        true_ret = curr_raw / curr_pre - 1.0
        eff_chg = curr_eff - prev_eff
        true_chg = curr_raw - curr_pre
        ratio_ok = abs(eff_ret - true_ret) <= 0.04
        linear_ok = abs(eff_chg - true_chg) <= max(0.08, 0.03 * curr_pre)
        return ratio_ok or linear_ok

    limit_ratio = infer_price_limit_ratio(
        code, stock_name=curr_bar.stock_name, market=curr_bar.market
    )
    eff_ret = curr_eff / prev_eff - 1.0
    if eff_ret < -(limit_ratio + 0.04):
        prev_unshifted = (not prev_qfq) or abs(prev_raw - float(prev_bar.qfq_close)) < 0.005  # type: ignore[arg-type]
        curr_unshifted = (not curr_qfq) or abs(curr_raw - float(curr_bar.qfq_close)) < 0.005  # type: ignore[arg-type]
        if prev_unshifted and curr_unshifted:
            return False
    return True


def _is_raw_open_limit_up(
    code: str,
    bar: StockDailyBar,
    prev_raw_close: float | None,
) -> bool:
    pre_raw = _finite_pos(bar.pre_close) or prev_raw_close
    open_raw = _finite_pos(bar.open)
    if open_raw is None or pre_raw is None:
        return False
    lim_up, _ = detect_limit_flags(
        code,
        open_raw,
        pre_raw,
        stock_name=bar.stock_name,
        market=bar.market,
        is_suspended=bool(bar.is_suspended),
    )
    return bool(lim_up)


def _is_raw_open_limit_down(
    code: str,
    bar: StockDailyBar,
    prev_raw_close: float | None,
) -> bool:
    pre_raw = _finite_pos(bar.pre_close) or prev_raw_close
    open_raw = _finite_pos(bar.open)
    if open_raw is None or pre_raw is None:
        return False
    _, lim_dn = detect_limit_flags(
        code,
        open_raw,
        pre_raw,
        stock_name=bar.stock_name,
        market=bar.market,
        is_suspended=bool(bar.is_suspended),
    )
    return bool(lim_dn)


def _is_raw_close_limit_down(
    code: str,
    bar: StockDailyBar,
    prev_raw_close: float | None,
) -> bool:
    pre_raw = _finite_pos(bar.pre_close) or prev_raw_close
    close_raw = _finite_pos(bar.close)
    if close_raw is None or pre_raw is None:
        return False
    _, lim_dn = detect_limit_flags(
        code,
        close_raw,
        pre_raw,
        stock_name=bar.stock_name,
        market=bar.market,
        is_suspended=bool(bar.is_suspended),
    )
    return bool(lim_dn)


def _bar_is_tradable_open(bar: StockDailyBar | None) -> bool:
    return (
        bar is not None
        and not bar.is_suspended
        and _finite_pos(bar.open) is not None
        and _finite_pos(bar.eff_open) is not None
        and _finite_pos(bar.volume) is not None
    )


def _bar_is_tradable_close(bar: StockDailyBar | None) -> bool:
    return (
        bar is not None
        and not bar.is_suspended
        and _finite_pos(bar.close) is not None
        and _finite_pos(bar.eff_close) is not None
        and _finite_pos(bar.volume) is not None
    )


def _net_returns_by_bps(
    gross_return: float | None,
    cost_bps_grid: Sequence[float] = DEFAULT_COST_BPS_GRID,
) -> dict[str, float | None]:
    out: dict[str, float | None] = {}
    for bps in cost_bps_grid:
        key = f"{int(round(bps))}bps"
        if gross_return is None:
            out[key] = None
        else:
            out[key] = round(gross_return - (float(bps) / 10000.0), 6)
    return out


def simulate_trade(
    *,
    code: str,
    signal_date: date,
    all_days: Sequence[date],
    day_to_idx: Mapping[date, int],
    bar_lookup: Mapping[tuple[str, date], StockDailyBar],
    hold_days: int = 5,
    exit_mode: str = "fixed",
    resistance: float | None = None,
    invalidation: float | None = None,
    atr14: float | None = None,
    space_risk_status: str | None = None,
    gap_filter: bool = False,
    min_gap_rr: float = 1.0,
    cost_bps_grid: Sequence[float] = DEFAULT_COST_BPS_GRID,
    max_window_end_date: date | None = None,
) -> dict[str, Any]:
    """Simulate a single equal-notional trade from T+1 open under strict A-share execution rules.

    Execution rules:
    - Entry on T+1 open: skip conservatively if missing bar, suspended, or raw open is at limit-up.
      Never backfills from lower-ranked candidates.
    - Adjustment continuity checked across T -> T+1 -> exit; limit checks use raw prices.
    - Exit:
      * `fixed`: scheduled T+`hold_days` close. If suspended/missing/raw close limit-down, defer to
        first subsequent sellable open (not suspended, not raw open limit-down).
      * `invalidation_stop`: if close on day k in [T+1 .. T+hold_days-1] < invalidation, sell at
        next sellable open (earliest T+2 open); otherwise scheduled T+`hold_days` close.
    - If data ends before a sellable exit occurs -> `is_open_at_end = True`, reports unrealized_return.
    - If `max_window_end_date` is set and the scheduled/actual exit exceeds it -> `cross_boundary_excluded`.
    """
    t_idx = day_to_idx.get(signal_date)
    base_result: dict[str, Any] = {
        "trade_date": signal_date.isoformat(),
        "stock_code": code,
        "hold_days_target": hold_days,
        "exit_mode": exit_mode,
        "gap_filter": gap_filter,
        "entry_date": None,
        "entry_price_eff": None,
        "entry_price_raw": None,
        "entry_status": "immature",
        "exit_date": None,
        "exit_price_eff": None,
        "exit_price_raw": None,
        "exit_reason": None,
        "hold_days_actual": None,
        "delayed_exit_days": 0,
        "is_open_at_end": False,
        "unrealized_return": None,
        "data_missing_flag": False,
        "continuity_ok": True,
        "cross_boundary_excluded": False,
        "gross_return": None,
        "net_returns": _net_returns_by_bps(None, cost_bps_grid),
        "mfe": None,
        "mae": None,
        "gap_recomputed_rr": None,
        "gap_opportunity_cost_gross": None,
        "gap_opportunity_cost_net": _net_returns_by_bps(None, cost_bps_grid),
    }

    if t_idx is None:
        base_result["entry_status"] = "skipped_missing_bar"
        base_result["data_missing_flag"] = True
        return base_result

    sched_idx = t_idx + hold_days
    if sched_idx >= len(all_days):
        base_result["entry_status"] = "immature"
        return base_result

    if max_window_end_date is not None and all_days[sched_idx] > max_window_end_date:
        base_result["entry_status"] = "cross_boundary_excluded"
        base_result["cross_boundary_excluded"] = True
        return base_result

    d1 = all_days[t_idx + 1]
    b0 = bar_lookup.get((code, signal_date))
    b1 = bar_lookup.get((code, d1))
    base_result["entry_date"] = d1.isoformat()

    if b1 is None:
        base_result["entry_status"] = "skipped_missing_bar"
        base_result["data_missing_flag"] = True
        return base_result
    if not _bar_is_tradable_open(b1):
        base_result["entry_status"] = "skipped_suspended"
        return base_result

    prev_raw_close = _finite_pos(b0.close) if b0 is not None else None
    if _is_raw_open_limit_up(code, b1, prev_raw_close):
        base_result["entry_status"] = "skipped_limit_up"
        return base_result

    if b0 is not None and not _check_step_continuity(code, b0, b1):
        base_result["entry_status"] = "skipped_continuity_error"
        base_result["continuity_ok"] = False
        base_result["data_missing_flag"] = True
        return base_result

    entry_eff = float(b1.eff_open)  # type: ignore[arg-type]
    entry_raw = float(b1.open)  # type: ignore[arg-type]
    base_result["entry_price_eff"] = round(entry_eff, 4)
    base_result["entry_price_raw"] = round(entry_raw, 4)

    # Next-day gap check (execution simulation ONLY; never written to day-T ranking)
    gap_skip_reason: str | None = None
    if gap_filter:
        if invalidation is not None and entry_eff <= invalidation + 1e-12:
            gap_skip_reason = "skipped_gap_invalidation"
        elif (
            space_risk_status == "valid"
            and resistance is not None
            and invalidation is not None
            and atr14 is not None
            and atr14 > 0
        ):
            denom = max(entry_eff - invalidation, 0.5 * atr14)
            gap_rr = (resistance - entry_eff) / denom
            base_result["gap_recomputed_rr"] = round(gap_rr, 4)
            if gap_rr < min_gap_rr - 1e-12:
                gap_skip_reason = "skipped_gap_low_rr"

    # Simulate holding path (also used to compute opportunity cost if gap_skip_reason is set)
    max_high = entry_eff
    min_low = entry_eff
    last_valid_bar: StockDailyBar = b1
    last_valid_close_eff = _finite_pos(b1.eff_close) or entry_eff
    last_raw_close = _finite_pos(b1.close) or entry_raw

    stop_triggered = False
    deferred_start_idx: int | None = None
    deferred_expected_idx: int | None = None
    deferred_base_reason: str = f"fixed_t{hold_days}"
    continuity_ok = True
    data_missing = False

    # Inspect T+1 .. T+(hold_days-1) for invalidation stop & MFE/MAE
    for k_idx in range(t_idx + 1, sched_idx):
        dk = all_days[k_idx]
        bk = bar_lookup.get((code, dk))
        if bk is None:
            data_missing = True
            continue
        if not bk.is_suspended:
            if k_idx > t_idx + 1 and not _check_step_continuity(code, last_valid_bar, bk):
                continuity_ok = False
            hi = _finite_pos(bk.eff_high)
            lo = _finite_pos(bk.eff_low)
            cl = _finite_pos(bk.eff_close)
            if hi is not None:
                max_high = max(max_high, hi)
            if lo is not None:
                min_low = min(min_low, lo)
            if cl is not None:
                last_valid_close_eff = cl
            if _finite_pos(bk.close) is not None:
                last_raw_close = float(bk.close)  # type: ignore[arg-type]
            last_valid_bar = bk

            if (
                exit_mode == "invalidation_stop"
                and invalidation is not None
                and cl is not None
                and cl < invalidation - 1e-12
            ):
                stop_triggered = True
                deferred_start_idx = k_idx + 1
                deferred_expected_idx = k_idx + 1
                deferred_base_reason = "invalidation_stop"
                break

    exit_idx: int | None = None
    exit_eff: float | None = None
    exit_raw: float | None = None
    exit_reason: str | None = None
    delayed_days = 0
    is_open_at_end = False

    if not stop_triggered:
        # Attempt scheduled close exit at sched_idx
        ds = all_days[sched_idx]
        bs = bar_lookup.get((code, ds))
        if bs is None:
            data_missing = True
            deferred_start_idx = sched_idx + 1
            deferred_expected_idx = sched_idx
            deferred_base_reason = "delayed_missing_data"
        elif not _bar_is_tradable_close(bs):
            deferred_start_idx = sched_idx + 1
            deferred_expected_idx = sched_idx
            deferred_base_reason = "delayed_suspended"
        else:
            if sched_idx > t_idx + 1 and not _check_step_continuity(code, last_valid_bar, bs):
                continuity_ok = False
            hi = _finite_pos(bs.eff_high)
            lo = _finite_pos(bs.eff_low)
            cl = float(bs.eff_close)  # type: ignore[arg-type]
            if hi is not None:
                max_high = max(max_high, hi)
            if lo is not None:
                min_low = min(min_low, lo)
            last_valid_close_eff = cl
            if _is_raw_close_limit_down(code, bs, last_raw_close):
                last_raw_close = float(bs.close)  # type: ignore[arg-type]
                last_valid_bar = bs
                deferred_start_idx = sched_idx + 1
                deferred_expected_idx = sched_idx
                deferred_base_reason = "delayed_limit_down"
            else:
                exit_idx = sched_idx
                exit_eff = cl
                exit_raw = float(bs.close)  # type: ignore[arg-type]
                exit_reason = f"fixed_t{hold_days}"
                delayed_days = 0

    if exit_idx is None and deferred_start_idx is not None:
        # Search for first sellable open from deferred_start_idx onwards
        for j_idx in range(deferred_start_idx, len(all_days)):
            dj = all_days[j_idx]
            bj = bar_lookup.get((code, dj))
            if bj is None:
                data_missing = True
                continue
            if not _bar_is_tradable_open(bj):
                continue
            if not _check_step_continuity(code, last_valid_bar, bj):
                continuity_ok = False
            open_eff = float(bj.eff_open)  # type: ignore[arg-type]
            open_raw = float(bj.open)  # type: ignore[arg-type]
            if _is_raw_open_limit_down(code, bj, last_raw_close):
                # Locked limit-down at open -> cannot sell, hold through day and retry next open
                hi = _finite_pos(bj.eff_high)
                lo = _finite_pos(bj.eff_low)
                cl = _finite_pos(bj.eff_close)
                if hi is not None:
                    max_high = max(max_high, hi)
                if lo is not None:
                    min_low = min(min_low, lo)
                if cl is not None:
                    last_valid_close_eff = cl
                if _finite_pos(bj.close) is not None:
                    last_raw_close = float(bj.close)  # type: ignore[arg-type]
                last_valid_bar = bj
                continue

            # Sellable at open!
            max_high = max(max_high, open_eff)
            min_low = min(min_low, open_eff)
            exit_idx = j_idx
            exit_eff = open_eff
            exit_raw = open_raw
            assert deferred_expected_idx is not None
            delayed_days = max(0, j_idx - deferred_expected_idx)
            if stop_triggered:
                exit_reason = "invalidation_stop" if delayed_days == 0 else "invalidation_stop_delayed"
            else:
                exit_reason = deferred_base_reason
            break

        if exit_idx is None:
            is_open_at_end = True
            exit_reason = "open_at_end"

    if (
        max_window_end_date is not None
        and (
            is_open_at_end
            or (exit_idx is not None and all_days[exit_idx] > max_window_end_date)
        )
    ):
        base_result["entry_status"] = "cross_boundary_excluded"
        base_result["cross_boundary_excluded"] = True
        return base_result

    mfe = max_high / entry_eff - 1.0
    mae = min_low / entry_eff - 1.0

    if gap_skip_reason is not None:
        opp_gross = (exit_eff / entry_eff - 1.0) if (exit_eff is not None and not is_open_at_end) else None
        base_result.update(
            {
                "entry_status": gap_skip_reason,
                "exit_reason": "skipped_by_gap_filter",
                "continuity_ok": continuity_ok,
                "data_missing_flag": data_missing,
                "gap_opportunity_cost_gross": round(opp_gross, 6) if opp_gross is not None else None,
                "gap_opportunity_cost_net": _net_returns_by_bps(opp_gross, cost_bps_grid),
            }
        )
        return base_result

    if is_open_at_end:
        unrealized = last_valid_close_eff / entry_eff - 1.0
        base_result.update(
            {
                "entry_status": "filled",
                "exit_date": all_days[-1].isoformat(),
                "exit_price_eff": round(last_valid_close_eff, 4),
                "exit_reason": "open_at_end",
                "hold_days_actual": (len(all_days) - 1) - t_idx,
                "delayed_exit_days": max(0, (len(all_days) - 1) - (deferred_expected_idx or sched_idx)),
                "is_open_at_end": True,
                "unrealized_return": round(unrealized, 6),
                "data_missing_flag": data_missing,
                "continuity_ok": continuity_ok,
                "mfe": round(mfe, 6),
                "mae": round(mae, 6),
            }
        )
        return base_result

    assert exit_idx is not None and exit_eff is not None and exit_raw is not None
    gross_ret = exit_eff / entry_eff - 1.0
    base_result.update(
        {
            "entry_status": "filled",
            "exit_date": all_days[exit_idx].isoformat(),
            "exit_price_eff": round(exit_eff, 4),
            "exit_price_raw": round(exit_raw, 4),
            "exit_reason": exit_reason,
            "hold_days_actual": exit_idx - t_idx,
            "delayed_exit_days": delayed_days,
            "is_open_at_end": False,
            "unrealized_return": None,
            "data_missing_flag": data_missing,
            "continuity_ok": continuity_ok,
            "gross_return": round(gross_ret, 6),
            "net_returns": _net_returns_by_bps(gross_ret, cost_bps_grid),
            "mfe": round(mfe, 6),
            "mae": round(mae, 6),
        }
    )
    return base_result


def _extract_trade_net_return(trade: Mapping[str, Any], cost_bps: float) -> float | None:
    key = f"{int(round(cost_bps))}bps"
    net_map = trade.get("net_returns")
    if isinstance(net_map, Mapping) and key in net_map and net_map[key] is not None:
        return float(net_map[key])
    gross = trade.get("gross_return")
    if gross is None:
        return None
    return float(gross) - float(cost_bps) / 10000.0


def compute_payoff_metrics(
    trades: Sequence[Mapping[str, Any]],
    *,
    cost_bps: float = 0.0,
    total_eval_days: int | None = None,
    empty_board_days: int | None = None,
) -> dict[str, Any]:
    """Compute P0 standard payoff ratio & risk metrics on equal-notional per-trade net returns.

    Rules:
    - payoff_ratio = mean(r > 0) / abs(mean(r < 0)); missing either side -> None (NA).
    - Zero-return trades (|r| <= 1e-12) enter total count and net_expectancy ONLY, not win/loss means.
    - Separately reports skipped entries, open-at-end positions (with avg unrealized return), and
      missing-data flags.
    """
    closed: list[tuple[Mapping[str, Any], float]] = []
    skipped_counts: dict[str, int] = {}
    open_at_end_rets: list[float] = []
    missing_data_count = 0
    delayed_exit_count = 0
    gap_opp_rets: list[float] = []

    for tr in trades:
        if tr.get("data_missing_flag"):
            missing_data_count += 1
        status = str(tr.get("entry_status") or "")
        if status != "filled":
            skipped_counts[status] = skipped_counts.get(status, 0) + 1
            if status in ("skipped_gap_invalidation", "skipped_gap_low_rr"):
                opp_map = tr.get("gap_opportunity_cost_net")
                key = f"{int(round(cost_bps))}bps"
                if isinstance(opp_map, Mapping) and opp_map.get(key) is not None:
                    gap_opp_rets.append(float(opp_map[key]))
                elif tr.get("gap_opportunity_cost_gross") is not None:
                    gap_opp_rets.append(float(tr["gap_opportunity_cost_gross"]) - cost_bps / 10000.0)
            continue
        if tr.get("is_open_at_end"):
            ur = _finite(tr.get("unrealized_return"))
            if ur is not None:
                open_at_end_rets.append(ur)
            continue
        ret = _extract_trade_net_return(tr, cost_bps)
        if ret is None:
            continue
        if int(tr.get("delayed_exit_days") or 0) > 0:
            delayed_exit_count += 1
        closed.append((tr, ret))

    n = len(closed)
    rets = [r for _, r in closed]
    wins = [r for r in rets if r > ZERO_RETURN_EPS]
    losses = [r for r in rets if r < -ZERO_RETURN_EPS]
    flats = n - len(wins) - len(losses)

    avg_win = (sum(wins) / len(wins)) if wins else None
    avg_loss = (sum(losses) / len(losses)) if losses else None
    payoff_ratio = (avg_win / abs(avg_loss)) if (avg_win is not None and avg_loss is not None) else None
    profit_factor = (sum(wins) / abs(sum(losses))) if (wins and losses) else None
    net_expectancy = (sum(rets) / n) if n > 0 else None
    win_rate = (len(wins) / n) if n > 0 else None

    worst_5pct_mean: float | None = None
    if n > 0:
        sorted_rets = sorted(rets)
        k = max(1, math.ceil(n * 0.05))
        worst_5pct_mean = sum(sorted_rets[:k]) / k

    mfes = [float(tr["mfe"]) for tr, _ in closed if tr.get("mfe") is not None]
    maes = [float(tr["mae"]) for tr, _ in closed if tr.get("mae") is not None]
    unique_days = len({str(tr.get("trade_date")) for tr, _ in closed if tr.get("trade_date")})

    top10_profit_contrib: float | None = None
    if wins:
        total_pos = sum(wins)
        if total_pos > ZERO_RETURN_EPS:
            top10_profit_contrib = sum(sorted(wins, reverse=True)[:10]) / total_pos

    empty_ratio = (
        round(empty_board_days / total_eval_days, 4)
        if (total_eval_days is not None and total_eval_days > 0 and empty_board_days is not None)
        else None
    )

    return {
        "cost_bps": float(cost_bps),
        "sample_count": n,
        "win_count": len(wins),
        "loss_count": len(losses),
        "flat_count": flats,
        "win_rate": round(win_rate, 4) if win_rate is not None else None,
        "avg_win": round(avg_win, 5) if avg_win is not None else None,
        "avg_loss": round(avg_loss, 5) if avg_loss is not None else None,
        "payoff_ratio": round(payoff_ratio, 4) if payoff_ratio is not None else None,
        "net_expectancy": round(net_expectancy, 5) if net_expectancy is not None else None,
        "profit_factor": round(profit_factor, 4) if profit_factor is not None else None,
        "worst_5pct_mean": round(worst_5pct_mean, 5) if worst_5pct_mean is not None else None,
        "mfe_mean": round(sum(mfes) / len(mfes), 5) if mfes else None,
        "mfe_median": round(median(mfes), 5) if mfes else None,
        "mae_mean": round(sum(maes) / len(maes), 5) if maes else None,
        "mae_median": round(median(maes), 5) if maes else None,
        "unique_signal_days": unique_days,
        "total_eval_days": total_eval_days,
        "empty_board_days": empty_board_days,
        "empty_board_ratio": empty_ratio,
        "top10_profit_contribution": round(top10_profit_contrib, 4) if top10_profit_contrib is not None else None,
        "delayed_exit_count": delayed_exit_count,
        "open_at_end_count": len(open_at_end_rets),
        "open_at_end_avg_return": round(sum(open_at_end_rets) / len(open_at_end_rets), 5) if open_at_end_rets else None,
        "missing_data_count": missing_data_count,
        "skipped_entry_counts": skipped_counts,
        "gap_skipped_opp_count": len(gap_opp_rets),
        "gap_skipped_opp_mean": round(sum(gap_opp_rets) / len(gap_opp_rets), 5) if gap_opp_rets else None,
    }


def _score_bucket_label(score: float) -> str:
    for label, lo, hi in SCORE_BUCKETS:
        if lo is None and hi is not None and score < hi:
            return label
        if lo is not None and hi is not None and lo <= score < hi:
            return label
        if lo is not None and hi is None and score >= lo:
            return label
    return ">=80"


def _subpattern_label(trade: Mapping[str, Any]) -> str:
    primary = str(trade.get("primary_pattern") or "")
    if primary == "A":
        bg = str(trade.get("background_type") or "")
        return "A_sideways" if bg == "sideways" else "A_downtrend"
    pb = trade.get("pullback_days")
    if pb is not None and int(pb) == 1:
        return "B_pb1"
    return "B_pb2_5"


def stratify_payoff_metrics(
    trades: Sequence[Mapping[str, Any]],
    *,
    cost_bps: float = 0.0,
) -> dict[str, Any]:
    """Produce P0 stratified breakdowns: sub-patterns, score buckets [left-closed, right-open), and industry availability."""
    by_subpattern: dict[str, list[Mapping[str, Any]]] = {
        "A_sideways": [],
        "A_downtrend": [],
        "B_pb1": [],
        "B_pb2_5": [],
    }
    by_score_bucket: dict[str, list[Mapping[str, Any]]] = {lbl: [] for lbl, _, _ in SCORE_BUCKETS}
    by_sub_and_score: dict[str, dict[str, list[Mapping[str, Any]]]] = {
        sp: {lbl: [] for lbl, _, _ in SCORE_BUCKETS}
        for sp in by_subpattern
    }
    by_industry: dict[str, list[Mapping[str, Any]]] = {"industry_known": [], "industry_unknown": []}

    for tr in trades:
        sp = _subpattern_label(tr)
        sc = float(tr.get("score") or 0.0)
        sb = _score_bucket_label(sc)
        by_subpattern[sp].append(tr)
        by_score_bucket[sb].append(tr)
        by_sub_and_score[sp][sb].append(tr)
        ind_key = "industry_known" if tr.get("industry_breadth_known") else "industry_unknown"
        by_industry[ind_key].append(tr)

    return {
        "by_subpattern": {
            sp: compute_payoff_metrics(items, cost_bps=cost_bps)
            for sp, items in by_subpattern.items()
        },
        "by_score_bucket": {
            sb: compute_payoff_metrics(items, cost_bps=cost_bps)
            for sb, items in by_score_bucket.items()
        },
        "by_subpattern_x_score_bucket": {
            sp: {
                sb: compute_payoff_metrics(items, cost_bps=cost_bps)
                for sb, items in sb_map.items()
            }
            for sp, sb_map in by_sub_and_score.items()
        },
        "by_industry_availability": {
            k: compute_payoff_metrics(items, cost_bps=cost_bps)
            for k, items in by_industry.items()
        },
    }


def _rerank_pattern_pool_preserving_specials(
    pool: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Within a single primary pattern pool, rerank `valid` space-risk items by ratio desc (ties: score desc, code asc),
    while keeping special-status items (`broken_resistance`, `invalid_price`, `insufficient_window`)
    at their original relative positions and returning them separately for auditability.
    """
    ordered = [dict(it) for it in pool]
    valid_indices: list[int] = []
    valid_items: list[dict[str, Any]] = []
    special_items: list[dict[str, Any]] = []
    for idx, it in enumerate(ordered):
        if it.get("space_risk_status") == "valid" and it.get("space_risk_ratio") is not None:
            valid_indices.append(idx)
            valid_items.append(it)
        else:
            special_items.append(it)

    valid_items.sort(
        key=lambda x: (
            -round(float(x["space_risk_ratio"]), 6),
            -round(float(x.get("score") or 0.0), 6),
            str(x.get("stock_code") or ""),
        )
    )
    out = list(ordered)
    for pos, item in zip(valid_indices, valid_items):
        out[pos] = item
    return out, special_items


def build_experimental_watch_selection(
    all_hits: Sequence[Mapping[str, Any]],
    baseline_items: Sequence[Mapping[str, Any]],
    *,
    mode: str = "filter_b_rr_1x",
    min_display_score: float = 70.0,
    top_n: int = 20,
    min_space_risk_ratio: float = 1.0,
    version: str = "payoff_exp_v1",
) -> dict[str, Any]:
    """Construct experimental Top N selection strictly from day <= T hit data.

    Supported modes:
    - `only_a_displayed`: keep only primary A from original displayed_top20 (empty slots stay cash).
    - `only_a_top20_no_floor`: take Top N from ALL A hits by original score (no 70-point floor).
    - `rerank_in_pattern`: within each primary pattern in >=min_display_score pool, rerank valid
      space-risk items by space_risk_ratio desc (ties: score desc, code asc), preserving special
      items' original order, and filling slots following original Top N's primary_pattern sequence.
    - `filter_rr_1x`: from >=min_display_score pool, drop valid items with space_risk_ratio < threshold
      (special items kept with original order), rerank remaining within pattern / or keep original order.
    - `filter_rr_1x_orig_order`: from >=min_display_score pool, drop valid items with space_risk_ratio < threshold,
      preserving original score order.
    - `filter_b_rr_1x`: keep A completely fixed as in baseline; for B in >=min_display_score pool, drop valid
      items with space_risk_ratio < threshold (special items preserved), keeping original score order.
    - `filter_b_rr_1x_rerank`: keep A fixed; for B drop valid items < threshold and rerank B by space_risk_ratio desc.
    """
    eps = 1e-12
    passed_pool = [
        dict(it)
        for it in all_hits
        if float(it.get("score") or 0.0) >= min_display_score - eps
    ]
    passed_pool.sort(key=lambda x: (-float(x.get("score") or 0.0), str(x.get("stock_code") or "")))
    orig_rank_map = {str(it["stock_code"]): int(it["rank"]) for it in baseline_items if it.get("rank") is not None}

    selected: list[dict[str, Any]] = []
    special_items: list[dict[str, Any]] = []
    dropped_low_rr_count = 0
    rule_summary = ""

    if mode == "only_a_displayed":
        selected = [dict(it) for it in baseline_items if it.get("primary_pattern") == "A"]
        rule_summary = "仅保留原入榜 A 类（空位留现金，诊断对照）"
    elif mode == "only_a_top20_no_floor":
        a_all = [dict(it) for it in all_hits if it.get("primary_pattern") == "A"]
        a_all.sort(key=lambda x: (-float(x.get("score") or 0.0), str(x.get("stock_code") or "")))
        selected = a_all[:top_n]
        rule_summary = f"全部主形态 A 按原分取前 {top_n}（取消 {min_display_score:.0f} 分线，诊断对照）"
    elif mode == "rerank_in_pattern":
        a_pool = [it for it in passed_pool if it.get("primary_pattern") == "A"]
        b_pool = [it for it in passed_pool if it.get("primary_pattern") == "B"]
        a_ranked, a_spec = _rerank_pattern_pool_preserving_specials(a_pool)
        b_ranked, b_spec = _rerank_pattern_pool_preserving_specials(b_pool)
        special_items = a_spec + b_spec
        slot_seq = [str(it.get("primary_pattern") or "A") for it in baseline_items[:top_n]]
        ai, bi = 0, 0
        for pat in slot_seq:
            if pat == "A" and ai < len(a_ranked):
                selected.append(a_ranked[ai])
                ai += 1
            elif pat == "B" and bi < len(b_ranked):
                selected.append(b_ranked[bi])
                bi += 1
        rule_summary = "原过线池各主形态内按空间风险比重排，沿用原榜形态席位顺序"
    elif mode in ("filter_rr_1x", "filter_rr_1x_orig_order"):
        kept: list[dict[str, Any]] = []
        for it in passed_pool:
            st = it.get("space_risk_status")
            rr = _finite(it.get("space_risk_ratio"))
            if st == "valid" and rr is not None:
                if rr < min_space_risk_ratio - eps:
                    dropped_low_rr_count += 1
                    continue
                kept.append(it)
            else:
                special_items.append(it)
                kept.append(it)
        if mode == "filter_rr_1x":
            a_kept, _ = _rerank_pattern_pool_preserving_specials(
                [x for x in kept if x.get("primary_pattern") == "A"]
            )
            b_kept, _ = _rerank_pattern_pool_preserving_specials(
                [x for x in kept if x.get("primary_pattern") == "B"]
            )
            # Re-interleave following original pattern slot order up to available items, then append leftovers
            slot_seq = [str(it.get("primary_pattern") or "A") for it in baseline_items[:top_n]]
            ai, bi = 0, 0
            for pat in slot_seq:
                if pat == "A" and ai < len(a_kept):
                    selected.append(a_kept[ai])
                    ai += 1
                elif pat == "B" and bi < len(b_kept):
                    selected.append(b_kept[bi])
                    bi += 1
            # Do not cross-fill A slots with B or vice versa if slot exhausted? Wait: if fewer than top_n,
            # preserve remaining valid kept items by score desc up to top_n
            chosen_codes = {x["stock_code"] for x in selected}
            for x in kept:
                if len(selected) >= top_n:
                    break
                if x["stock_code"] not in chosen_codes:
                    selected.append(x)
                    chosen_codes.add(x["stock_code"])
            rule_summary = f"剔除空间风险比 < {min_space_risk_ratio:.1f}x 后形态内按空间风险比重排"
        else:
            selected = kept[:top_n]
            rule_summary = f"剔除空间风险比 < {min_space_risk_ratio:.1f}x（保留原分排序）"
    elif mode in ("filter_b_rr_1x", "filter_b_rr_1x_rerank"):
        kept = []
        for it in passed_pool:
            if it.get("primary_pattern") == "A":
                kept.append(it)
                if it.get("space_risk_status") != "valid":
                    special_items.append(it)
            else:
                st = it.get("space_risk_status")
                rr = _finite(it.get("space_risk_ratio"))
                if st == "valid" and rr is not None:
                    if rr < min_space_risk_ratio - eps:
                        dropped_low_rr_count += 1
                        continue
                    kept.append(it)
                else:
                    special_items.append(it)
                    kept.append(it)
        if mode == "filter_b_rr_1x_rerank":
            b_kept, _ = _rerank_pattern_pool_preserving_specials(
                [x for x in kept if x.get("primary_pattern") == "B"]
            )
            b_iter = iter(b_kept)
            merged: list[dict[str, Any]] = []
            for it in kept:
                if it.get("primary_pattern") == "A":
                    merged.append(it)
                else:
                    merged.append(next(b_iter))
            selected = merged[:top_n]
            rule_summary = f"固定 A 类；B 类剔除空间风险比 < {min_space_risk_ratio:.1f}x 并按空间风险比重排"
        else:
            selected = kept[:top_n]
            rule_summary = f"固定 A 类；B 类剔除空间风险比 < {min_space_risk_ratio:.1f}x（保留原分排序）"
    else:
        raise ValueError(f"Unsupported experimental watch mode: {mode}")

    final_items: list[dict[str, Any]] = []
    exp_rank_map: dict[str, int] = {}
    for rank, item in enumerate(selected[:top_n], 1):
        code = str(item["stock_code"])
        exp_rank_map[code] = rank
        enriched = dict(item)
        enriched["rank"] = rank
        enriched["exp_rank"] = rank
        enriched["orig_rank"] = orig_rank_map.get(code)
        enriched.pop("score_raw", None)
        final_items.append(enriched)

    base_codes = [str(it["stock_code"]) for it in baseline_items]
    exp_codes = [str(it["stock_code"]) for it in final_items]

    # Build unified comparison rows for HTML collapsible table (union of baseline & experimental items)
    by_code: dict[str, dict[str, Any]] = {}
    for it in baseline_items:
        by_code[str(it["stock_code"])] = dict(it)
    for it in final_items:
        by_code.setdefault(str(it["stock_code"]), dict(it))
    comparison_rows: list[dict[str, Any]] = []
    for code, it in by_code.items():
        comparison_rows.append(
            {
                "stock_code": code,
                "stock_name": it.get("stock_name") or code,
                "pattern_key": it.get("pattern_key"),
                "pattern_label": it.get("pattern_label"),
                "primary_pattern": it.get("primary_pattern"),
                "score": it.get("score"),
                "orig_rank": orig_rank_map.get(code),
                "exp_rank": exp_rank_map.get(code),
                "ref_close": it.get("ref_close"),
                "resistance": it.get("resistance"),
                "invalidation": it.get("invalidation"),
                "atr14": it.get("atr14"),
                "space_risk_ratio": it.get("space_risk_ratio"),
                "space_risk_status": it.get("space_risk_status"),
            }
        )
    comparison_rows.sort(
        key=lambda r: (
            r["orig_rank"] if r["orig_rank"] is not None else 999,
            r["exp_rank"] if r["exp_rank"] is not None else 999,
            str(r["stock_code"]),
        )
    )

    return {
        "version": version,
        "mode": mode,
        "min_space_risk_ratio": min_space_risk_ratio,
        "rule_summary": rule_summary,
        "set_changed_vs_baseline": set(base_codes) != set(exp_codes),
        "order_changed_vs_baseline": base_codes != exp_codes,
        "summary": {
            "baseline_count": len(baseline_items),
            "experimental_count": len(final_items),
            "dropped_low_rr_count": dropped_low_rr_count,
            "special_status_count": len(special_items),
            "special_status_breakdown": {
                st: sum(1 for x in special_items if x.get("space_risk_status") == st)
                for st in ("broken_resistance", "invalid_price", "insufficient_window")
            },
        },
        "orig_rank_map": orig_rank_map,
        "exp_rank_map": exp_rank_map,
        "items": final_items,
        "comparison_rows": comparison_rows,
        "note": "空间风险比=(压力位-收盘)/max(收盘-失效位,0.5×ATR14)，属单笔几何空间指标，非历史统计盈亏比。",
    }


def _percentile(sorted_vals: Sequence[float], q: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = (len(sorted_vals) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_vals[lo])
    frac = pos - lo
    return float(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac)


def paired_block_bootstrap(
    ordered_dates: Sequence[str],
    baseline_trades: Sequence[Mapping[str, Any]],
    experimental_trades: Sequence[Mapping[str, Any]],
    *,
    cost_bps: float = 20.0,
    block_size: int = 5,
    n_resamples: int = 2000,
    seed: int = 42,
) -> dict[str, Any]:
    """Paired contiguous moving-block bootstrap over trading dates for baseline vs experimental boards.

    Block length is forced >= max(1, block_size) (recommended >= max holding period) to preserve
    overlapping-return autocorrelation. Returns paired point deltas and 95% percentile CIs.
    """
    dates = list(ordered_dates)
    n_days = len(dates)
    if n_days == 0:
        return {
            "n_dates": 0,
            "block_size": block_size,
            "n_resamples": n_resamples,
            "delta_payoff_ratio": None,
            "delta_payoff_ratio_ci95": [None, None],
            "delta_net_expectancy": None,
            "delta_net_expectancy_ci95": [None, None],
            "both_lower_bounds_positive": False,
        }

    eff_block = max(1, min(int(block_size), n_days))
    base_by_day: dict[str, list[float]] = {d: [] for d in dates}
    exp_by_day: dict[str, list[float]] = {d: [] for d in dates}

    for tr in baseline_trades:
        if tr.get("entry_status") == "filled" and not tr.get("is_open_at_end"):
            r = _extract_trade_net_return(tr, cost_bps)
            td = str(tr.get("trade_date") or "")
            if r is not None and td in base_by_day:
                base_by_day[td].append(r)

    for tr in experimental_trades:
        if tr.get("entry_status") == "filled" and not tr.get("is_open_at_end"):
            r = _extract_trade_net_return(tr, cost_bps)
            td = str(tr.get("trade_date") or "")
            if r is not None and td in exp_by_day:
                exp_by_day[td].append(r)

    def _stats(rets: Sequence[float]) -> tuple[float | None, float | None]:
        if not rets:
            return None, None
        mean_r = sum(rets) / len(rets)
        wins = [r for r in rets if r > ZERO_RETURN_EPS]
        losses = [r for r in rets if r < -ZERO_RETURN_EPS]
        if not wins or not losses:
            return None, mean_r
        pr = (sum(wins) / len(wins)) / abs(sum(losses) / len(losses))
        return pr, mean_r

    base_all = [r for d in dates for r in base_by_day[d]]
    exp_all = [r for d in dates for r in exp_by_day[d]]
    base_pr, base_exp = _stats(base_all)
    exp_pr, exp_exp = _stats(exp_all)
    point_dpr = (exp_pr - base_pr) if (exp_pr is not None and base_pr is not None) else None
    point_dexp = (exp_exp - base_exp) if (exp_exp is not None and base_exp is not None) else None

    max_start = max(0, n_days - eff_block)
    n_blocks = max(1, math.ceil(n_days / eff_block))
    rng = random.Random(seed)

    dpr_draws: list[float] = []
    dexp_draws: list[float] = []

    for _ in range(n_resamples):
        sampled_dates: list[str] = []
        for _b in range(n_blocks):
            start = rng.randint(0, max_start) if max_start > 0 else 0
            sampled_dates.extend(dates[start : start + eff_block])
        sampled_dates = sampled_dates[:n_days]

        b_rets = [r for d in sampled_dates for r in base_by_day[d]]
        e_rets = [r for d in sampled_dates for r in exp_by_day[d]]
        b_pr, b_m = _stats(b_rets)
        e_pr, e_m = _stats(e_rets)
        if b_pr is not None and e_pr is not None:
            dpr_draws.append(e_pr - b_pr)
        if b_m is not None and e_m is not None:
            dexp_draws.append(e_m - b_m)

    dpr_draws.sort()
    dexp_draws.sort()
    dpr_lo = _percentile(dpr_draws, 0.025)
    dpr_hi = _percentile(dpr_draws, 0.975)
    dexp_lo = _percentile(dexp_draws, 0.025)
    dexp_hi = _percentile(dexp_draws, 0.975)

    return {
        "cost_bps": float(cost_bps),
        "n_dates": n_days,
        "block_size": eff_block,
        "n_resamples": n_resamples,
        "valid_pr_draws": len(dpr_draws),
        "valid_exp_draws": len(dexp_draws),
        "delta_payoff_ratio": round(point_dpr, 4) if point_dpr is not None else None,
        "delta_payoff_ratio_ci95": [
            round(dpr_lo, 4) if dpr_lo is not None else None,
            round(dpr_hi, 4) if dpr_hi is not None else None,
        ],
        "delta_net_expectancy": round(point_dexp, 5) if point_dexp is not None else None,
        "delta_net_expectancy_ci95": [
            round(dexp_lo, 5) if dexp_lo is not None else None,
            round(dexp_hi, 5) if dexp_hi is not None else None,
        ],
        "both_lower_bounds_positive": bool(
            dpr_lo is not None and dpr_lo > 0 and dexp_lo is not None and dexp_lo > 0
        ),
    }


def simulate_equal_budget_portfolio(
    all_days: Sequence[date],
    trades: Sequence[Mapping[str, Any]],
    bar_lookup: Mapping[tuple[str, date], StockDailyBar],
    *,
    cost_bps: float = 20.0,
    budget_tranches: int = 5,
    initial_capital: float = 1_000_000.0,
) -> dict[str, Any]:
    """Simulate a daily equal-budget staggered portfolio to audit real Max Drawdown.

    Rules:
    - Each trading day allocates up to `equity / budget_tranches` (capped by available cash) split
      equally across that day's new entries; idle cash stays in cash (0% return).
    - No duplicate position in the same stock while already held (`skipped_duplicate_holding`).
    - Round-trip transaction cost `cost_bps` is split half at entry, half at exit (no double-counting).
    - Daily mark-to-market uses each held stock's `eff_close` (or last known price if suspended).
    """
    filled = [
        tr for tr in trades
        if tr.get("entry_status") == "filled" and tr.get("entry_date") and tr.get("exit_date")
    ]
    if not filled:
        return {
            "cost_bps": float(cost_bps),
            "budget_tranches": budget_tranches,
            "executed_trades": 0,
            "skipped_duplicate_holding": 0,
            "total_return": 0.0,
            "max_drawdown": 0.0,
            "avg_invested_ratio": 0.0,
            "active_days": 0,
        }

    entries_by_day: dict[date, list[Mapping[str, Any]]] = {}
    min_d: date | None = None
    max_d: date | None = None
    for tr in filled:
        ed = date.fromisoformat(str(tr["entry_date"]))
        xd = date.fromisoformat(str(tr["exit_date"]))
        entries_by_day.setdefault(ed, []).append(tr)
        min_d = ed if min_d is None else min(min_d, ed)
        max_d = xd if max_d is None else max(max_d, xd)

    assert min_d is not None and max_d is not None
    sim_days = [d for d in all_days if min_d <= d <= max_d]
    half_cost = (float(cost_bps) / 10000.0) / 2.0

    cash = float(initial_capital)
    # Active positions: code -> {shares, exit_date, exit_price_eff, exit_at_open, last_price}
    positions: dict[str, dict[str, Any]] = {}
    executed_trades = 0
    skipped_dup = 0
    peak_equity = cash
    max_dd = 0.0
    invested_ratios: list[float] = []

    for d in sim_days:
        # 1. Process open exits first (stop-loss or deferred open exits)
        for code in list(positions.keys()):
            pos = positions[code]
            if pos["exit_date"] == d and pos["exit_at_open"]:
                proceeds = pos["shares"] * pos["exit_price_eff"] * (1.0 - half_cost)
                cash += proceeds
                del positions[code]

        # 2. Process new entries at open (skip duplicates currently held!)
        day_candidates = entries_by_day.get(d, [])
        if day_candidates:
            # Estimate open equity for equal-budget tranche sizing
            cur_eq = cash + sum(p["shares"] * p["last_price"] for p in positions.values())
            tranche_budget = min(cash, cur_eq / max(1, budget_tranches))
            new_entries: list[Mapping[str, Any]] = []
            seen_today: set[str] = set()
            for tr in sorted(day_candidates, key=lambda x: (int(x.get("rank") or 999), str(x.get("stock_code") or ""))):
                c = str(tr["stock_code"])
                if c in positions or c in seen_today:
                    skipped_dup += 1
                    continue
                seen_today.add(c)
                new_entries.append(tr)
            if new_entries and tranche_budget > 1e-6:
                per_stock = tranche_budget / len(new_entries)
                for tr in new_entries:
                    c = str(tr["stock_code"])
                    entry_px = _finite_pos(tr.get("entry_price_eff"))
                    exit_px = _finite_pos(tr.get("exit_price_eff"))
                    if entry_px is None or exit_px is None:
                        continue
                    eff_buy_px = entry_px * (1.0 + half_cost)
                    shares = per_stock / eff_buy_px
                    cash -= per_stock
                    xr = str(tr.get("exit_reason") or "")
                    exit_at_open = (
                        xr.startswith("invalidation_stop")
                        or xr.startswith("delayed_")
                    )
                    positions[c] = {
                        "shares": shares,
                        "exit_date": date.fromisoformat(str(tr["exit_date"])),
                        "exit_price_eff": exit_px,
                        "exit_at_open": exit_at_open,
                        "last_price": entry_px,
                    }
                    executed_trades += 1

        # 3. Process close exits (scheduled T+5 / T+3 close or open_at_end mark-out)
        for code in list(positions.keys()):
            pos = positions[code]
            if pos["exit_date"] == d and not pos["exit_at_open"]:
                proceeds = pos["shares"] * pos["exit_price_eff"] * (1.0 - half_cost)
                cash += proceeds
                del positions[code]

        # 4. End-of-day mark-to-market
        pos_val = 0.0
        for code, pos in positions.items():
            b = bar_lookup.get((code, d))
            if b is not None and not b.is_suspended and _finite_pos(b.eff_close) is not None:
                pos["last_price"] = float(b.eff_close)  # type: ignore[arg-type]
            pos_val += pos["shares"] * pos["last_price"]

        equity = cash + pos_val
        if equity > peak_equity:
            peak_equity = equity
        dd = (equity / peak_equity - 1.0) if peak_equity > 0 else 0.0
        if dd < max_dd:
            max_dd = dd
        invested_ratios.append(pos_val / equity if equity > 0 else 0.0)

    final_equity = cash + sum(p["shares"] * p["last_price"] for p in positions.values())
    return {
        "cost_bps": float(cost_bps),
        "budget_tranches": budget_tranches,
        "executed_trades": executed_trades,
        "skipped_duplicate_holding": skipped_dup,
        "total_return": round(final_equity / initial_capital - 1.0, 5),
        "max_drawdown": round(max_dd, 5),
        "avg_invested_ratio": round(sum(invested_ratios) / len(invested_ratios), 4) if invested_ratios else 0.0,
        "active_days": len(sim_days),
    }


def evaluate_launch_gates(
    *,
    baseline_metrics: Mapping[str, Any],
    experimental_metrics: Mapping[str, Any],
    experimental_metrics_40bps: Mapping[str, Any],
    bootstrap_result: Mapping[str, Any],
    baseline_portfolio: Mapping[str, Any],
    experimental_portfolio: Mapping[str, Any],
    is_diagnostic_only: bool = True,
) -> dict[str, Any]:
    """Evaluate P2 launch readiness gates for an experimental board against the baseline."""
    b_pr = _finite(baseline_metrics.get("payoff_ratio"))
    e_pr = _finite(experimental_metrics.get("payoff_ratio"))
    b_exp = _finite(baseline_metrics.get("net_expectancy"))
    e_exp = _finite(experimental_metrics.get("net_expectancy"))
    e_exp_40 = _finite(experimental_metrics_40bps.get("net_expectancy"))
    b_w5 = _finite(baseline_metrics.get("worst_5pct_mean"))
    e_w5 = _finite(experimental_metrics.get("worst_5pct_mean"))
    b_n = int(baseline_metrics.get("sample_count") or 0)
    e_n = int(experimental_metrics.get("sample_count") or 0)
    e_days = int(experimental_metrics.get("unique_signal_days") or 0)
    e_wins = int(experimental_metrics.get("win_count") or 0)
    e_losses = int(experimental_metrics.get("loss_count") or 0)
    b_mdd = _finite(baseline_portfolio.get("max_drawdown"))
    e_mdd = _finite(experimental_portfolio.get("max_drawdown"))

    pr_lift = ((e_pr / b_pr) - 1.0) if (b_pr is not None and b_pr > 0 and e_pr is not None) else None
    coverage_ratio = (e_n / b_n) if b_n > 0 else None

    checks = {
        "payoff_ratio_lift_ge_10pct": bool(pr_lift is not None and pr_lift >= 0.10),
        "net_expectancy_positive_and_beats_baseline": bool(
            e_exp is not None and e_exp > 0 and b_exp is not None and e_exp > b_exp
        ),
        "bootstrap_ci95_lower_bounds_positive": bool(bootstrap_result.get("both_lower_bounds_positive")),
        "worst_5pct_not_worse": bool(
            e_w5 is not None and b_w5 is not None and e_w5 >= b_w5 - 1e-6
        ),
        "sample_retention_ge_70pct": bool(coverage_ratio is not None and coverage_ratio >= 0.70),
        "stress_40bps_expectancy_positive": bool(e_exp_40 is not None and e_exp_40 > 0),
        "portfolio_mdd_not_worse": bool(
            e_mdd is not None and b_mdd is not None and e_mdd >= b_mdd - 1e-6
        ),
        "forward_sample_adequacy": bool(
            e_days >= 60 and e_n >= 200 and e_wins >= 30 and e_losses >= 30
        ),
    }

    all_passed = all(checks.values()) and not is_diagnostic_only
    return {
        "is_diagnostic_only": is_diagnostic_only,
        "ready_for_promotion": all_passed,
        "payoff_ratio_relative_lift": round(pr_lift, 4) if pr_lift is not None else None,
        "sample_retention_ratio": round(coverage_ratio, 4) if coverage_ratio is not None else None,
        "checks": checks,
        "note": (
            "历史已查看留出段仅作诊断，不可直接作为上线验收结论；冻结方案后需积累 >=60 成熟日 / >=200 笔样本 / 盈亏各 >=30 笔新数据复核。"
            if is_diagnostic_only
            else "基于冻结方案新样本评估上线门槛。"
        ),
    }


def save_intraday_watch_snapshot(
    watch_payload: Mapping[str, Any],
    snapshot_dir: Path,
    *,
    slot_label: str | None = None,
) -> Path | None:
    """Persist an intraday fixed-time watchlist snapshot as standalone JSON (strictly no DuckDB write)."""
    if not isinstance(watch_payload, Mapping):
        return None
    if not watch_payload.get("is_intraday_estimate"):
        return None
    trade_date = str(watch_payload.get("trade_date") or "").strip()
    if not trade_date:
        return None

    qt = str(watch_payload.get("quote_time") or "")
    if slot_label:
        bucket = slot_label
    elif len(qt) >= 16:
        bucket = qt[11:16].replace(":", "")
    else:
        bucket = "intraday"

    snapshot_dir.mkdir(parents=True, exist_ok=True)
    out_path = snapshot_dir / f"vp_watch_{trade_date}_{bucket}.json"
    record = {
        "schema_version": 1,
        "trade_date": trade_date,
        "slot_label": bucket,
        "quote_time": watch_payload.get("quote_time"),
        "elapsed_minutes": watch_payload.get("elapsed_minutes"),
        "projection_factor": watch_payload.get("projection_factor"),
        "status": watch_payload.get("status"),
        "active_version": watch_payload.get("active_version", "baseline_v1"),
        "baseline_codes": [str(it["stock_code"]) for it in (watch_payload.get("items") or [])],
        "items": list(watch_payload.get("items") or []),
        "experiment": watch_payload.get("experiment"),
    }
    out_path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    return out_path


def evaluate_intraday_close_retention(
    intraday_snapshots: Sequence[Mapping[str, Any]],
    close_boards_by_date: Mapping[str, Sequence[str]],
) -> dict[str, Any]:
    """Measure the proportion of intraday-selected stocks that remain in the same-day close board."""
    total_intraday = 0
    total_retained = 0
    per_snapshot: list[dict[str, Any]] = []
    for snap in intraday_snapshots:
        td = str(snap.get("trade_date") or "")
        if td not in close_boards_by_date:
            continue
        intra_codes = [str(c) for c in (snap.get("baseline_codes") or [it["stock_code"] for it in (snap.get("items") or [])])]
        close_set = set(str(c) for c in close_boards_by_date[td])
        retained = [c for c in intra_codes if c in close_set]
        total_intraday += len(intra_codes)
        total_retained += len(retained)
        per_snapshot.append(
            {
                "trade_date": td,
                "slot_label": snap.get("slot_label"),
                "intraday_count": len(intra_codes),
                "close_count": len(close_set),
                "retained_count": len(retained),
                "retention_ratio": round(len(retained) / len(intra_codes), 4) if intra_codes else None,
            }
        )
    return {
        "snapshot_count": len(per_snapshot),
        "total_intraday_items": total_intraday,
        "total_retained_items": total_retained,
        "overall_retention_ratio": round(total_retained / total_intraday, 4) if total_intraday > 0 else None,
        "snapshots": per_snapshot,
    }
