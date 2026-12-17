"""M4-0 data probe for TDX full-A capital flow, turnover, pre_close, timestamps, and sector aggregation.

Strictly read-only with respect to DuckDB: never mutates production tables.
Produces reproducible JSON evidence samples and a structured Markdown report
documenting field units, signs, coverage by board, latency, 0x1218/board-ranking
cross-checks, sector aggregation samples, and missing-field handling rules.
"""

from __future__ import annotations

import argparse
from datetime import date, datetime, time
import importlib.metadata
import json
import math
from pathlib import Path
import platform
from statistics import median
import time as time_mod
from typing import Any, Callable, Mapping, Sequence

from ..services.breadth import StockDailyBar, enrich_stock_bar, is_st_stock
from ..services.calendar import SHANGHAI
from ..services.members_sync import (
    _close_client_quietly,
    _default_tdx_client_factory,
    _format_server_update_time,
    _infer_market,
    _parse_server_update_date,
    _records_from_table,
    _shanghai,
)


BOARD_ORDER = ("SH_MAIN", "SZ_MAIN", "CHINEXT", "STAR", "BSE", "OTHER")
PROBED_NUMERIC_FIELDS = (
    "pre_close",
    "open",
    "high",
    "low",
    "close",
    "vol",
    "vol_ratio",
    "amount",
    "float_shares",
    "turnover",
    "speed_pct",
    "main_net_amount",
    "main_net_ratio",
    "main_net_5m_amount",
    "main_buy_net_amount",
    "retail_net_amount",
)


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


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if hasattr(value, "item"):
        return _json_safe(value.item())
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return str(value)


def _percentile(sorted_vals: Sequence[float], q: float) -> float | None:
    if not sorted_vals:
        return None
    idx = (len(sorted_vals) - 1) * max(0.0, min(1.0, q))
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return float(sorted_vals[lo])
    frac = idx - lo
    return float(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac)


def _pearson(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    n = len(xs)
    if n < 2 or n != len(ys):
        return None
    mx = sum(xs) / n
    my = sum(ys) / n
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    vx = sum((x - mx) ** 2 for x in xs)
    vy = sum((y - my) ** 2 for y in ys)
    if vx <= 1e-18 or vy <= 1e-18:
        return None
    return cov / math.sqrt(vx * vy)


def classify_board(code: str, market: int | None = None) -> str:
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
    """Label session phase honestly so post-close probes are never mislabeled as intraday."""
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


def m4_core_fields() -> Any:
    """Minimal field bitmap required for M4-1 production shared full-A polling."""
    from easy_tdx.codec.bitmap import FieldBit, PresetField

    return (
        PresetField.BASIC
        + PresetField.VOLUME
        + FieldBit.MAIN_NET_AMOUNT
        + FieldBit.SERVER_UPDATE_DATE
        + FieldBit.SERVER_UPDATE_TIME
    )


def m4_extended_fields() -> Any:
    """Extended field bitmap for M4-0 unit/sign/semantic verification."""
    from easy_tdx.codec.bitmap import FieldBit

    return (
        m4_core_fields()
        + FieldBit.FLOAT_SHARES
        + FieldBit.SPEED_PCT
        + FieldBit.MAIN_NET_RATIO
        + FieldBit.MAIN_NET_5M_AMOUNT
        + FieldBit.MAIN_BUY_NET_AMOUNT
        + FieldBit.RETAIL_NET_AMOUNT
    )


def _normalize_quote_rows(
    records: Sequence[Mapping[str, Any]],
    *,
    trade_date: date,
) -> tuple[list[dict[str, Any]], int]:
    """Deduplicate quotes by stock code and enrich with board / limit / suspended flags."""
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    dup_count = 0

    for row in records:
        raw_code = row.get("code") or row.get("stock_code")
        if raw_code is None:
            continue
        code = str(raw_code).strip()
        if not code or code.lower() == "nan":
            continue
        if code in seen:
            dup_count += 1
            continue
        seen.add(code)

        raw_name = row.get("name") or row.get("stock_name")
        name = (
            str(raw_name).strip()
            if raw_name is not None and str(raw_name).strip() not in ("", "None", "nan")
            else code
        )
        market = _infer_market(code, row.get("market"))
        board = classify_board(code, market)
        close_v = _finite(row.get("close"))
        pre_v = _finite_pos(row.get("pre_close"))
        open_v = _finite(row.get("open"))
        high_v = _finite(row.get("high"))
        low_v = _finite(row.get("low"))
        vol_v = _finite(row.get("vol") if "vol" in row else row.get("volume"))
        amt_v = _finite(row.get("amount"))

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

        item: dict[str, Any] = {
            "code": code,
            "name": name,
            "market": market,
            "board": board,
            "is_st": bool(bar.is_st) if bar.is_st is not None else is_st_stock(name),
            "is_suspended": bool(bar.is_suspended),
            "is_limit_up": bool(bar.is_limit_up),
            "is_limit_down": bool(bar.is_limit_down),
            "pct_change": bar.pct_change,
            "server_update_date": _parse_server_update_date(row.get("server_update_date")),
            "server_update_time": _format_server_update_time(row.get("server_update_time")),
        }
        for col in PROBED_NUMERIC_FIELDS:
            src_col = "volume" if (col == "vol" and "vol" not in row and "volume" in row) else col
            item[col] = _finite(row.get(src_col)) if src_col in row else None
        normalized.append(item)

    return normalized, dup_count


def analyze_quote_fields(
    records: Sequence[Mapping[str, Any]],
    *,
    prev_close_map: Mapping[str, float] | None = None,
    target_date: date | None = None,
) -> dict[str, Any]:
    """Audit full-A quote fields: coverage, units, signs, board breakdown, pre_close, timestamps."""
    eff_date = target_date or datetime.now(SHANGHAI).date()
    rows, dup_count = _normalize_quote_rows(records, trade_date=eff_date)
    total = len(rows)
    active_rows = [r for r in rows if not r["is_suspended"]]
    susp_rows = [r for r in rows if r["is_suspended"]]

    # 1. Per-field distribution & coverage
    field_stats: dict[str, dict[str, Any]] = {}
    for col in PROBED_NUMERIC_FIELDS:
        vals = [r[col] for r in rows if r[col] is not None]
        non_zero = [v for v in vals if abs(v) > 0]
        pos = [v for v in vals if v > 0]
        neg = [v for v in vals if v < 0]
        zero = [v for v in vals if v == 0]
        sv = sorted(vals)
        field_stats[col] = {
            "non_null_count": len(vals),
            "non_null_ratio": round(len(vals) / total, 4) if total else 0.0,
            "non_zero_count": len(non_zero),
            "non_zero_ratio": round(len(non_zero) / total, 4) if total else 0.0,
            "positive_count": len(pos),
            "negative_count": len(neg),
            "zero_count": len(zero),
            "min": round(sv[0], 4) if sv else None,
            "p10": round(_percentile(sv, 0.10), 4) if sv else None,
            "median": round(_percentile(sv, 0.50), 4) if sv else None,
            "p90": round(_percentile(sv, 0.90), 4) if sv else None,
            "max": round(sv[-1], 4) if sv else None,
            "sum": round(sum(vals), 2) if vals else None,
        }

    # 2. Board & status stratification
    def _summarize_group(group: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        n = len(group)
        act = [r for r in group if not r["is_suspended"]]
        mn_non_null = [r["main_net_amount"] for r in group if r["main_net_amount"] is not None]
        mn_non_zero = [v for v in mn_non_null if abs(v) > 0]
        mn_act_non_zero = [
            r["main_net_amount"]
            for r in act
            if r["main_net_amount"] is not None and abs(r["main_net_amount"]) > 0
        ]
        to_non_zero = [r["turnover"] for r in act if r["turnover"] is not None and r["turnover"] > 0]
        amt_sum = sum(r["amount"] for r in group if r["amount"] is not None and r["amount"] > 0)
        time_counts: dict[str, int] = {}
        for r in group:
            t_str = r.get("server_update_time")
            if t_str:
                time_counts[t_str] = time_counts.get(t_str, 0) + 1
        dom_time = (
            max(time_counts.items(), key=lambda kv: (kv[1], kv[0]))[0]
            if time_counts
            else None
        )
        return {
            "count": n,
            "active_count": len(act),
            "suspended_count": n - len(act),
            "main_net_non_null": len(mn_non_null),
            "main_net_non_zero": len(mn_non_zero),
            "main_net_non_zero_ratio": round(len(mn_non_zero) / n, 4) if n else 0.0,
            "active_main_net_non_zero_ratio": round(len(mn_act_non_zero) / len(act), 4) if act else 0.0,
            "main_net_sum_yi": round(sum(mn_non_null) / 1e8, 2) if mn_non_null else None,
            "amount_sum_yi": round(amt_sum / 1e8, 2),
            "active_turnover_non_zero_ratio": round(len(to_non_zero) / len(act), 4) if act else 0.0,
            "dominant_update_time": dom_time,
        }

    by_board: dict[str, dict[str, Any]] = {}
    for b in BOARD_ORDER:
        grp = [r for r in rows if r["board"] == b]
        if grp:
            by_board[b] = _summarize_group(grp)
    by_board["ACTIVE_NON_BSE"] = _summarize_group(
        [r for r in active_rows if r["board"] != "BSE"]
    )
    by_board["ST"] = _summarize_group([r for r in rows if r["is_st"]])
    by_board["SUSPENDED"] = _summarize_group(susp_rows)

    # 3. Unit verification: turnover (%) vs vol (hands) / float_shares (10k shares)
    # (vol * 100 shares) / (float_shares * 10000 shares) * 100% == vol / float_shares
    turnover_abs_diffs: list[float] = []
    turnover_rel_diffs: list[float] = []
    turnover_outliers: list[dict[str, Any]] = []
    for r in active_rows:
        to_v = r["turnover"]
        vol_v = r["vol"]
        fs_v = r["float_shares"]
        if to_v is not None and to_v > 0 and vol_v is not None and vol_v > 0 and fs_v is not None and fs_v > 0:
            expected_pct = vol_v / fs_v
            abs_diff = abs(to_v - expected_pct)
            rel_diff = abs_diff / max(expected_pct, 1e-9)
            turnover_abs_diffs.append(abs_diff)
            turnover_rel_diffs.append(rel_diff)
            if rel_diff > 0.02:
                turnover_outliers.append({
                    "code": r["code"],
                    "name": r["name"],
                    "board": r["board"],
                    "turnover": round(to_v, 4),
                    "expected_pct": round(expected_pct, 4),
                    "rel_diff": round(rel_diff, 4),
                })

    turnover_check = {
        "inferred_unit": "percent_0_to_100",
        "formula": "turnover(%) == (vol_hands * 100) / (float_shares_wan * 10000) * 100 == vol / float_shares",
        "compared_stocks": len(turnover_rel_diffs),
        "within_1pct_ratio": round(
            sum(1 for d in turnover_rel_diffs if d <= 0.01) / len(turnover_rel_diffs), 4
        ) if turnover_rel_diffs else None,
        "median_abs_diff_pct_pts": round(float(median(turnover_abs_diffs)), 6) if turnover_abs_diffs else None,
        "median_rel_diff": round(float(median(turnover_rel_diffs)), 6) if turnover_rel_diffs else None,
        "outlier_count_gt_2pct": len(turnover_outliers),
        "outlier_samples": sorted(turnover_outliers, key=lambda x: -x["rel_diff"])[:5],
    }

    # 4. Unit verification: amount (RMB yuan) & vol (hands=100 shares) via VWAP in [low, high]
    vwap_checked = 0
    vwap_in_range = 0
    vwap_outliers: list[dict[str, Any]] = []
    for r in active_rows:
        amt_v, vol_v, lo_v, hi_v = r["amount"], r["vol"], r["low"], r["high"]
        if amt_v and amt_v > 0 and vol_v and vol_v > 0 and lo_v and lo_v > 0 and hi_v and hi_v > 0:
            vwap = amt_v / (vol_v * 100.0)
            vwap_checked += 1
            if lo_v * 0.995 <= vwap <= hi_v * 1.005:
                vwap_in_range += 1
            else:
                vwap_outliers.append({
                    "code": r["code"],
                    "name": r["name"],
                    "board": r["board"],
                    "low": round(lo_v, 4),
                    "high": round(hi_v, 4),
                    "vwap": round(vwap, 4),
                })

    amount_check = {
        "inferred_amount_unit": "rmb_yuan",
        "inferred_vol_unit": "hands_100_shares",
        "vwap_checked_stocks": vwap_checked,
        "vwap_in_low_high_ratio": round(vwap_in_range / vwap_checked, 4) if vwap_checked else None,
        "vwap_outlier_count": len(vwap_outliers),
        "vwap_outlier_samples": vwap_outliers[:5],
    }

    # 5. Semantic audit of main_net_ratio, main_buy_net_amount, retail_net_amount vs computed main_net_amount/amount
    raw_ratio_vals: list[float] = []
    comp_ratio_pcts: list[float] = []
    ratio_sign_match = 0
    ratio_close_match = 0
    buy_net_sign_match = 0
    buy_net_compared = 0
    retail_abs_max = 0.0
    for r in active_rows:
        mn = r["main_net_amount"]
        amt = r["amount"]
        raw_r = r["main_net_ratio"]
        mb = r["main_buy_net_amount"]
        ret = r["retail_net_amount"]
        if ret is not None and abs(ret) > retail_abs_max:
            retail_abs_max = abs(ret)
        if mn is not None and abs(mn) > 0 and amt is not None and amt > 0:
            comp_pct = (mn / amt) * 100.0
            if raw_r is not None:
                raw_ratio_vals.append(raw_r)
                comp_ratio_pcts.append(comp_pct)
                if (raw_r > 0 and comp_pct > 0) or (raw_r < 0 and comp_pct < 0):
                    ratio_sign_match += 1
                if abs(raw_r - comp_pct) <= 0.5:
                    ratio_close_match += 1
            if mb is not None and abs(mb) > 0:
                buy_net_compared += 1
                if (mb > 0 and mn > 0) or (mb < 0 and mn < 0):
                    buy_net_sign_match += 1

    capital_field_semantics = {
        "main_net_ratio_compared": len(raw_ratio_vals),
        "main_net_ratio_vs_computed_pct_corr": round(_pearson(raw_ratio_vals, comp_ratio_pcts), 4)
        if len(raw_ratio_vals) >= 2
        else None,
        "main_net_ratio_sign_match_ratio": round(ratio_sign_match / len(raw_ratio_vals), 4)
        if raw_ratio_vals
        else None,
        "main_net_ratio_within_0_5pct_ratio": round(ratio_close_match / len(raw_ratio_vals), 4)
        if raw_ratio_vals
        else None,
        "main_buy_net_vs_main_net_sign_match_ratio": round(buy_net_sign_match / buy_net_compared, 4)
        if buy_net_compared
        else None,
        "retail_net_amount_max_abs": round(retail_abs_max, 4),
        "recommendation": (
            "compute_from_main_net_amount_and_amount"
            if (not raw_ratio_vals or (ratio_close_match / len(raw_ratio_vals)) < 0.90)
            else "raw_main_net_ratio_matches_computed_pct"
        ),
    }

    # 6. pre_close comparison vs DB previous close (if provided)
    pre_close_check: dict[str, Any] = {
        "db_prev_close_provided": bool(prev_close_map),
        "compared_stocks": 0,
        "exact_match_le_0_01": 0,
        "exact_match_ratio": None,
        "diff_count": 0,
        "diff_samples": [],
    }
    if prev_close_map:
        diffs: list[dict[str, Any]] = []
        compared = 0
        exact = 0
        for r in rows:
            pc = r["pre_close"]
            db_c = prev_close_map.get(r["code"])
            if pc is not None and db_c is not None and db_c > 0:
                compared += 1
                abs_d = abs(pc - db_c)
                if abs_d <= 0.011:
                    exact += 1
                else:
                    diffs.append({
                        "code": r["code"],
                        "name": r["name"],
                        "board": r["board"],
                        "quote_pre_close": round(pc, 4),
                        "db_prev_close": round(db_c, 4),
                        "diff": round(pc - db_c, 4),
                        "rel_diff": round((pc / db_c - 1.0), 4),
                    })
        pre_close_check = {
            "db_prev_close_provided": True,
            "compared_stocks": compared,
            "exact_match_le_0_01": exact,
            "exact_match_ratio": round(exact / compared, 4) if compared else None,
            "diff_count": len(diffs),
            "diff_samples": sorted(diffs, key=lambda x: -abs(x["rel_diff"]))[:10],
        }

    # 7. Timestamp audit
    date_counts: dict[str, int] = {}
    time_list: list[str] = []
    stale_count = 0
    missing_date_count = 0
    missing_time_count = 0
    for r in rows:
        ud = r["server_update_date"]
        ut = r["server_update_time"]
        if ud is None:
            missing_date_count += 1
        else:
            key = ud.isoformat()
            date_counts[key] = date_counts.get(key, 0) + 1
            if ud != eff_date:
                stale_count += 1
        if ut is None:
            missing_time_count += 1
        else:
            time_list.append(ut)
    time_list_sorted = sorted(time_list)
    dominant_date = (
        max(date_counts.items(), key=lambda kv: (kv[1], kv[0]))[0]
        if date_counts
        else None
    )
    timestamp_check = {
        "target_date": eff_date.isoformat(),
        "dominant_server_update_date": dominant_date,
        "server_update_date_counts": dict(sorted(date_counts.items(), key=lambda kv: -kv[1])[:8]),
        "stale_date_count": stale_count,
        "missing_date_count": missing_date_count,
        "missing_time_count": missing_time_count,
        "min_update_time": time_list_sorted[0] if time_list_sorted else None,
        "median_update_time": time_list_sorted[len(time_list_sorted) // 2] if time_list_sorted else None,
        "max_update_time": time_list_sorted[-1] if time_list_sorted else None,
    }

    return {
        "total_unique_stocks": total,
        "duplicate_code_rows": dup_count,
        "active_stocks": len(active_rows),
        "suspended_stocks": len(susp_rows),
        "field_stats": field_stats,
        "by_board": by_board,
        "turnover_check": turnover_check,
        "amount_check": amount_check,
        "capital_field_semantics": capital_field_semantics,
        "pre_close_check": pre_close_check,
        "timestamp_check": timestamp_check,
    }


def cross_check_capital_flow(
    quote_by_code: Mapping[str, Mapping[str, Any]],
    flow_by_code: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Cross-check 0x122B quote `main_net_amount` against 0x1218 `get_capital_flow` `main_net`."""
    samples: list[dict[str, Any]] = []
    exact_or_close = 0
    sign_match = 0
    compared_non_zero = 0

    for code, flow in flow_by_code.items():
        q = quote_by_code.get(code)
        if q is None:
            continue
        q_mn = _finite(q.get("main_net_amount"))
        f_in = _finite(flow.get("main_in"))
        f_out = _finite(flow.get("main_out"))
        f_net = _finite(flow.get("main_net"))
        if f_net is None and f_in is not None and f_out is not None:
            f_net = f_in - f_out

        abs_diff = abs(q_mn - f_net) if (q_mn is not None and f_net is not None) else None
        denom = max(abs(q_mn or 0.0), abs(f_net or 0.0))
        rel_diff = (abs_diff / denom) if (abs_diff is not None and denom > 0) else (0.0 if abs_diff == 0.0 else None)

        if q_mn is not None and f_net is not None and (abs(q_mn) > 0 or abs(f_net) > 0):
            compared_non_zero += 1
            if (q_mn > 0 and f_net > 0) or (q_mn < 0 and f_net < 0):
                sign_match += 1
            if abs_diff is not None and (abs_diff <= 1.0 or (rel_diff is not None and rel_diff <= 1e-4)):
                exact_or_close += 1

        samples.append({
            "code": code,
            "name": q.get("name") or code,
            "board": q.get("board") or classify_board(code, q.get("market")),
            "quote_main_net_amount": round(q_mn, 2) if q_mn is not None else None,
            "flow_main_in": round(f_in, 2) if f_in is not None else None,
            "flow_main_out": round(f_out, 2) if f_out is not None else None,
            "flow_main_net": round(f_net, 2) if f_net is not None else None,
            "abs_diff_rmb": round(abs_diff, 2) if abs_diff is not None else None,
            "rel_diff": round(rel_diff, 6) if rel_diff is not None else None,
            "unit_and_sign_match": bool(
                abs_diff is not None and (abs_diff <= 1.0 or (rel_diff is not None and rel_diff <= 1e-4))
            ),
        })

    return {
        "sampled_stocks": len(samples),
        "compared_non_zero_stocks": compared_non_zero,
        "sign_match_count": sign_match,
        "exact_or_close_match_count": exact_or_close,
        "exact_match_ratio": round(exact_or_close / compared_non_zero, 4) if compared_non_zero else None,
        "samples": samples,
    }


def aggregate_sector_capital_sample(
    quote_records: Sequence[Mapping[str, Any]],
    members_by_type: Mapping[str, Mapping[str, Sequence[str]]],
    sector_names_by_type: Mapping[str, Mapping[str, str]],
    *,
    trade_date: date | None = None,
    board_rankings: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    treat_bse_zero_capital_as_missing: bool = True,
) -> dict[str, Any]:
    """Aggregate HY and GN sector capital, breadth, concentration, and leaders from full-A quotes.

    Strict missing-value rules:
    - Missing quotes or missing `main_net_amount` are NEVER zero-filled into capital sums or ratios.
    - When `treat_bse_zero_capital_as_missing` is True and a BSE stock has `main_net_amount == 0.0`,
      it is counted under `capital_unavailable_bse_count` rather than diluting capital breadth/ratios.
    - `net_inflow_ratio` uses the exact same stock scope for numerator and denominator.
    """
    eff_date = trade_date or datetime.now(SHANGHAI).date()
    rows, _ = _normalize_quote_rows(quote_records, trade_date=eff_date)
    quote_by_code = {r["code"]: r for r in rows}

    # Market-wide reference (valid non-null capital)
    market_main_net = sum(
        r["main_net_amount"]
        for r in rows
        if r["main_net_amount"] is not None
        and not (treat_bse_zero_capital_as_missing and r["board"] == "BSE" and r["main_net_amount"] == 0.0)
    )
    market_amount = sum(r["amount"] for r in rows if r["amount"] is not None and r["amount"] > 0)

    by_type_output: dict[str, Any] = {}
    t0 = time_mod.perf_counter()

    for sector_type in ("industry", "concept"):
        members_map = members_by_type.get(sector_type) or {}
        names_map = sector_names_by_type.get(sector_type) or {}
        sector_rows: list[dict[str, Any]] = []

        for sector_id in sorted(members_map):
            codes = list(dict.fromkeys(str(c).strip() for c in members_map[sector_id] if str(c).strip()))
            if not codes:
                continue
            member_count = len(codes)
            quoted = [quote_by_code[c] for c in codes if c in quote_by_code]
            quoted_count = len(quoted)
            active = [q for q in quoted if not q["is_suspended"]]
            active_count = len(active)
            suspended_count = quoted_count - active_count

            # Breadth & return over active stocks
            up_cnt = sum(1 for q in active if q["pct_change"] is not None and q["pct_change"] > 0)
            down_cnt = sum(1 for q in active if q["pct_change"] is not None and q["pct_change"] < 0)
            flat_cnt = sum(1 for q in active if q["pct_change"] is not None and q["pct_change"] == 0)
            zt_cnt = sum(1 for q in active if q["is_limit_up"])
            pcts = [q["pct_change"] * 100.0 for q in active if q["pct_change"] is not None]
            eq_pct = (sum(pcts) / len(pcts)) if pcts else None

            # Capital scope (keep missing as missing; optionally isolate unsupported BSE 0.0)
            bse_zero_cnt = 0
            valid_cap_stocks: list[dict[str, Any]] = []
            for q in active:
                mn = q["main_net_amount"]
                if mn is None:
                    continue
                if treat_bse_zero_capital_as_missing and q["board"] == "BSE" and mn == 0.0:
                    bse_zero_cnt += 1
                    continue
                valid_cap_stocks.append(q)

            cap_valid_cnt = len(valid_cap_stocks)
            cap_non_zero_cnt = sum(1 for q in valid_cap_stocks if abs(q["main_net_amount"]) > 0)
            if cap_valid_cnt > 0:
                sec_main_net: float | None = sum(q["main_net_amount"] for q in valid_cap_stocks)
                same_scope_amt = sum(
                    q["amount"]
                    for q in valid_cap_stocks
                    if q["amount"] is not None and q["amount"] > 0
                )
                net_ratio = (sec_main_net / same_scope_amt) if same_scope_amt > 0 else None
                pos_caps = sorted(
                    (q["main_net_amount"] for q in valid_cap_stocks if q["main_net_amount"] > 0),
                    reverse=True,
                )
                cap_inflow_breadth = len(pos_caps) / cap_valid_cnt
                pos_sum = sum(pos_caps)
                top3_conc = (sum(pos_caps[:3]) / pos_sum) if pos_sum > 0 else None
            else:
                sec_main_net = None
                same_scope_amt = 0.0
                net_ratio = None
                cap_inflow_breadth = None
                top3_conc = None

            total_active_amt = sum(q["amount"] for q in active if q["amount"] is not None and q["amount"] > 0)

            # Leaders: gain_leader, capital_leader, turnover_core
            gain_candidates = [q for q in active if q["pct_change"] is not None]
            gain_leader = (
                max(gain_candidates, key=lambda q: (q["pct_change"], q["amount"] or 0.0))
                if gain_candidates
                else None
            )
            cap_leader = (
                max(valid_cap_stocks, key=lambda q: (q["main_net_amount"], q["amount"] or 0.0))
                if valid_cap_stocks
                else None
            )
            amt_candidates = [q for q in active if q["amount"] is not None and q["amount"] > 0]
            turnover_core = (
                max(amt_candidates, key=lambda q: q["amount"])
                if amt_candidates
                else None
            )

            sector_rows.append({
                "sector_type": sector_type,
                "sector_id": sector_id,
                "sector_name": names_map.get(sector_id, sector_id),
                "member_count": member_count,
                "quoted_count": quoted_count,
                "quote_coverage": round(quoted_count / member_count, 4),
                "active_count": active_count,
                "suspended_count": suspended_count,
                "capital_valid_count": cap_valid_cnt,
                "capital_non_zero_count": cap_non_zero_cnt,
                "capital_unavailable_bse_count": bse_zero_cnt,
                "capital_coverage": round(cap_valid_cnt / active_count, 4) if active_count > 0 else None,
                "main_net_amount": round(sec_main_net, 2) if sec_main_net is not None else None,
                "main_net_amount_yi": round(sec_main_net / 1e8, 2) if sec_main_net is not None else None,
                "same_scope_amount_yi": round(same_scope_amt / 1e8, 2),
                "total_active_amount_yi": round(total_active_amt / 1e8, 2),
                "net_inflow_ratio": round(net_ratio, 5) if net_ratio is not None else None,
                "equal_weight_pct": round(eq_pct, 2) if eq_pct is not None else None,
                "up_count": up_cnt,
                "down_count": down_cnt,
                "flat_count": flat_cnt,
                "up_ratio": round(up_cnt / active_count, 4) if active_count > 0 else None,
                "limit_up_count": zt_cnt,
                "limit_up_density": round(zt_cnt / active_count, 4) if active_count > 0 else None,
                "capital_inflow_breadth": round(cap_inflow_breadth, 4) if cap_inflow_breadth is not None else None,
                "top3_positive_concentration": round(top3_conc, 4) if top3_conc is not None else None,
                "gain_leader": (
                    {
                        "code": gain_leader["code"],
                        "name": gain_leader["name"],
                        "pct_change": round(gain_leader["pct_change"] * 100.0, 2),
                        "main_net_yi": (
                            None
                            if (
                                gain_leader["main_net_amount"] is None
                                or (
                                    treat_bse_zero_capital_as_missing
                                    and gain_leader["board"] == "BSE"
                                    and gain_leader["main_net_amount"] == 0.0
                                )
                            )
                            else round(gain_leader["main_net_amount"] / 1e8, 2)
                        ),
                    }
                    if gain_leader
                    else None
                ),
                "capital_leader": (
                    {
                        "code": cap_leader["code"],
                        "name": cap_leader["name"],
                        "main_net_yi": round(cap_leader["main_net_amount"] / 1e8, 2),
                        "pct_change": round(cap_leader["pct_change"] * 100.0, 2)
                        if cap_leader["pct_change"] is not None
                        else None,
                    }
                    if cap_leader
                    else None
                ),
                "turnover_core": (
                    {
                        "code": turnover_core["code"],
                        "name": turnover_core["name"],
                        "amount_yi": round(turnover_core["amount"] / 1e8, 2),
                        "pct_change": round(turnover_core["pct_change"] * 100.0, 2)
                        if turnover_core["pct_change"] is not None
                        else None,
                    }
                    if turnover_core
                    else None
                ),
            })

        # Cross-check against TDX get_board_ranking if provided
        board_ranking_check: dict[str, Any] = {"provided": False, "paired_sectors": 0}
        if board_rankings and board_rankings.get(sector_type):
            rk_by_code = {
                str(r.get("code") or "").strip(): r
                for r in board_rankings[sector_type]
                if r.get("code")
            }
            agg_mn_xs: list[float] = []
            rk_mn_ys: list[float] = []
            agg_amt_xs: list[float] = []
            rk_amt_ys: list[float] = []
            mn_rel_diffs: list[float] = []
            amt_rel_diffs: list[float] = []
            paired_samples: list[dict[str, Any]] = []
            for s in sector_rows:
                rk = rk_by_code.get(s["sector_id"])
                if rk is None:
                    continue
                rk_mn = _finite(rk.get("main_net_amount"))
                rk_amt = _finite(rk.get("amount"))
                agg_mn = s["main_net_amount"]
                agg_amt = s["total_active_amount_yi"] * 1e8
                if agg_mn is not None and rk_mn is not None:
                    agg_mn_xs.append(agg_mn)
                    rk_mn_ys.append(rk_mn)
                    denom = max(abs(agg_mn), abs(rk_mn))
                    if denom > 0:
                        mn_rel_diffs.append(abs(agg_mn - rk_mn) / denom)
                if agg_amt > 0 and rk_amt is not None and rk_amt > 0:
                    agg_amt_xs.append(agg_amt)
                    rk_amt_ys.append(rk_amt)
                    amt_rel_diffs.append(abs(agg_amt - rk_amt) / max(agg_amt, rk_amt))
                paired_samples.append({
                    "sector_id": s["sector_id"],
                    "sector_name": s["sector_name"],
                    "agg_main_net_yi": s["main_net_amount_yi"],
                    "tdx_rank_main_net_yi": round(rk_mn / 1e8, 2) if rk_mn is not None else None,
                    "agg_amount_yi": s["total_active_amount_yi"],
                    "tdx_rank_amount_yi": round(rk_amt / 1e8, 2) if rk_amt is not None else None,
                    "agg_up_count": s["up_count"],
                    "tdx_rank_up_count": int(rk["up_count"]) if rk.get("up_count") is not None else None,
                    "agg_member_count": s["member_count"],
                    "tdx_rank_member_count": int(rk["member_count"]) if rk.get("member_count") is not None else None,
                })
            board_ranking_check = {
                "provided": True,
                "paired_sectors": len(paired_samples),
                "main_net_corr": round(_pearson(agg_mn_xs, rk_mn_ys), 4) if len(agg_mn_xs) >= 2 else None,
                "main_net_median_rel_diff": round(float(median(mn_rel_diffs)), 4) if mn_rel_diffs else None,
                "amount_corr": round(_pearson(agg_amt_xs, rk_amt_ys), 4) if len(agg_amt_xs) >= 2 else None,
                "amount_median_rel_diff": round(float(median(amt_rel_diffs)), 4) if amt_rel_diffs else None,
                "samples": paired_samples[:10],
            }

        # Overlap & leader sharing analysis
        valid_sectors = [s for s in sector_rows if s["main_net_amount"] is not None]
        sum_mn_yi = sum(s["main_net_amount"] for s in valid_sectors) / 1e8
        sum_amt_yi = sum(s["total_active_amount_yi"] for s in sector_rows)
        cap_leader_counts: dict[str, int] = {}
        gain_leader_counts: dict[str, int] = {}
        for s in sector_rows:
            if s["capital_leader"]:
                k = f"{s['capital_leader']['code']} {s['capital_leader']['name']}"
                cap_leader_counts[k] = cap_leader_counts.get(k, 0) + 1
            if s["gain_leader"]:
                k = f"{s['gain_leader']['code']} {s['gain_leader']['name']}"
                gain_leader_counts[k] = gain_leader_counts.get(k, 0) + 1

        top_inflow = sorted(valid_sectors, key=lambda s: -(s["main_net_amount"] or 0.0))[:15]
        top_outflow = sorted(valid_sectors, key=lambda s: (s["main_net_amount"] or 0.0))[:10]
        low_cov = [s for s in sector_rows if s["quote_coverage"] < 0.90]
        low_cap_cov = [
            s for s in sector_rows
            if s["capital_coverage"] is not None and s["capital_coverage"] < 0.85
        ]

        by_type_output[sector_type] = {
            "sector_count": len(sector_rows),
            "valid_capital_sectors": len(valid_sectors),
            "low_quote_coverage_lt_90pct": len(low_cov),
            "low_capital_coverage_lt_85pct": len(low_cap_cov),
            "sum_sector_main_net_yi": round(sum_mn_yi, 2),
            "sum_sector_amount_yi": round(sum_amt_yi, 2),
            "amount_overlap_multiplier_vs_market": round(sum_amt_yi / (market_amount / 1e8), 3)
            if market_amount > 0
            else None,
            "shared_capital_leaders_top5": [
                {"stock": k, "sector_count": v}
                for k, v in sorted(cap_leader_counts.items(), key=lambda kv: -kv[1])[:5]
                if v > 1
            ],
            "shared_gain_leaders_top5": [
                {"stock": k, "sector_count": v}
                for k, v in sorted(gain_leader_counts.items(), key=lambda kv: -kv[1])[:5]
                if v > 1
            ],
            "board_ranking_cross_check": board_ranking_check,
            "top_inflow": top_inflow,
            "top_outflow": top_outflow,
            "all_sectors": sector_rows,
        }

    agg_ms = (time_mod.perf_counter() - t0) * 1000.0
    return {
        "aggregation_elapsed_ms": round(agg_ms, 2),
        "treat_bse_zero_capital_as_missing": treat_bse_zero_capital_as_missing,
        "market_reference": {
            "full_a_main_net_yi": round(market_main_net / 1e8, 2),
            "full_a_amount_yi": round(market_amount / 1e8, 2),
        },
        "types": by_type_output,
    }


def compare_consecutive_snapshots(
    snap1_records: Sequence[Mapping[str, Any]],
    snap2_records: Sequence[Mapping[str, Any]],
    *,
    trade_date: date,
    snap1_at: datetime | None = None,
    snap2_at: datetime | None = None,
) -> dict[str, Any]:
    """Measure update freshness and delta behavior across two consecutive full-A quote polls."""
    rows1, _ = _normalize_quote_rows(snap1_records, trade_date=trade_date)
    rows2, _ = _normalize_quote_rows(snap2_records, trade_date=trade_date)
    m1 = {r["code"]: r for r in rows1}
    m2 = {r["code"]: r for r in rows2}
    common = sorted(set(m1) & set(m2))

    time_changed = 0
    price_changed = 0
    amount_changed = 0
    main_net_changed = 0
    sum_mn1 = 0.0
    sum_mn2 = 0.0
    sum_amt1 = 0.0
    sum_amt2 = 0.0
    top_mn_deltas: list[dict[str, Any]] = []

    for code in common:
        a, b = m1[code], m2[code]
        if a["server_update_time"] != b["server_update_time"]:
            time_changed += 1
        if a["close"] != b["close"]:
            price_changed += 1
        if a["amount"] != b["amount"]:
            amount_changed += 1
        if a["amount"] is not None:
            sum_amt1 += a["amount"]
        if b["amount"] is not None:
            sum_amt2 += b["amount"]
        if a["main_net_amount"] is not None and b["main_net_amount"] is not None:
            sum_mn1 += a["main_net_amount"]
            sum_mn2 += b["main_net_amount"]
            diff = b["main_net_amount"] - a["main_net_amount"]
            if abs(diff) > 1e-6:
                main_net_changed += 1
                top_mn_deltas.append({
                    "code": code,
                    "name": b["name"],
                    "delta_main_net_wan": round(diff / 1e4, 2),
                    "t1": a["server_update_time"],
                    "t2": b["server_update_time"],
                })

    return {
        "snap1_at": snap1_at.isoformat() if snap1_at else None,
        "snap2_at": snap2_at.isoformat() if snap2_at else None,
        "common_stocks": len(common),
        "update_time_changed_count": time_changed,
        "price_changed_count": price_changed,
        "amount_changed_count": amount_changed,
        "main_net_changed_count": main_net_changed,
        "market_amount_delta_yi": round((sum_amt2 - sum_amt1) / 1e8, 3),
        "market_main_net_delta_yi": round((sum_mn2 - sum_mn1) / 1e8, 3),
        "top_main_net_deltas": sorted(top_mn_deltas, key=lambda x: -abs(x["delta_main_net_wan"]))[:8],
    }


def derive_missing_field_rules(
    field_report: Mapping[str, Any],
    cross_check_report: Mapping[str, Any],
    sector_report: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Synthesize concrete M4-1 missing-field & anomaly handling rules backed by probe metrics."""
    by_board = field_report.get("by_board") or {}
    bse_info = by_board.get("BSE") or {}
    non_bse_info = by_board.get("ACTIVE_NON_BSE") or {}
    cap_sem = field_report.get("capital_field_semantics") or {}
    pre_chk = field_report.get("pre_close_check") or {}
    ts_chk = field_report.get("timestamp_check") or {}

    rules: list[dict[str, Any]] = [
        {
            "id": "bse_zero_capital_isolation",
            "field": "main_net_amount",
            "observed": (
                f"BSE(北交所) 共 {bse_info.get('count', 0)} 股，"
                f"main_net_amount 非零占比 {float(bse_info.get('main_net_non_zero_ratio') or 0):.1%}；"
                f"非北交所活跃股非零占比 {float(non_bse_info.get('active_main_net_non_zero_ratio') or 0):.1%}"
            ),
            "handling": (
                "若北交所标的 main_net_amount == 0.0，在板块资金汇总中视为资金字段不可用（capital_unavailable_bse），"
                "既不计入净占比分母 same_scope_amount，也不计入资金流入广度分母，避免系统性拉低含北交所概念板块的资金净占比与广度。"
            ),
        },
        {
            "id": "no_zero_fill_missing_capital",
            "field": "main_net_amount / net_inflow_ratio",
            "observed": (
                f"0x122B vs 0x1218 抽样核对一致率 {cross_check_report.get('exact_match_ratio')} "
                f"（非零样本 {cross_check_report.get('compared_non_zero_stocks')} 只）"
            ),
            "handling": (
                "个股缺失报价或 main_net_amount 为 None/NaN 时严格保持缺失，绝不按 0 填充；"
                "板块 net_inflow_ratio 必须严格使用同一有效资金个股集合的 SUM(main_net_amount) / SUM(amount)，"
                "同时单独暴露 capital_coverage 与 quote_coverage。"
            ),
        },
        {
            "id": "ignore_unverified_raw_ratio_fields",
            "field": "main_net_ratio / retail_net_amount / main_buy_net_amount",
            "observed": (
                f"raw main_net_ratio 与 main_net_amount/amount*100 在 0.5% 内一致率仅 "
                f"{cap_sem.get('main_net_ratio_within_0_5pct_ratio')}，"
                f"main_buy_net_amount 与 main_net_amount 同号率 {cap_sem.get('main_buy_net_vs_main_net_sign_match_ratio')}，"
                f"retail_net_amount 最大绝对值 {cap_sem.get('retail_net_amount_max_abs')}（非元口径）"
            ),
            "handling": (
                "M4-1/M4-2 生产轮询仅采集已验证字段（BASIC + VOLUME + MAIN_NET_AMOUNT + SERVER_UPDATE_DATE/TIME），"
                "不使用未对齐单位的 main_net_ratio、retail_net_amount、main_buy_net_amount；净占比由已核验的 main_net_amount 与 amount 自行计算。"
            ),
        },
        {
            "id": "suspended_stock_exclusion",
            "field": "close / vol / amount / turnover",
            "observed": (
                f"停牌股 {field_report.get('suspended_stocks', 0)} 只，"
                f"停牌股不参与当日涨跌家数、涨停密度、成交额与资金流入广度计算"
            ),
            "handling": (
                "将 close<=0 或 vol<=0 或 amount<=0 统一判定为 is_suspended=True，"
                "从上涨比例、涨停密度、等权涨幅和资金广度分母中剔除，并单独统计 suspended_count。"
            ),
        },
        {
            "id": "pre_close_ex_rights_priority",
            "field": "pre_close",
            "observed": (
                f"报价 pre_close 与本地库前收盘对比 {pre_chk.get('compared_stocks', 0)} 只，"
                f"偏差 >0.01 元共 {pre_chk.get('diff_count', 0)} 只"
            ),
            "handling": (
                "当日涨跌幅与涨跌停判定优先使用交易所实时报价 pre_close（含除权除息参考价）；"
                "仅在报价 pre_close 缺失或 <=0 时回退本地库最近确认收盘价并标记 fallback。"
            ),
        },
        {
            "id": "stale_timestamp_guard",
            "field": "server_update_date / server_update_time",
            "observed": (
                f"主导更新日期 {ts_chk.get('dominant_server_update_date')}，"
                f"非目标日条数 {ts_chk.get('stale_date_count', 0)}，时间范围 "
                f"{ts_chk.get('min_update_time')} ~ {ts_chk.get('max_update_time')}"
            ),
            "handling": (
                "按全市场众数 server_update_date 核对交易日一致性；盘中连续快照仅在 dominant_update_time 前进或 "
                "main_net_changed_count > 0 时记为新有效快照，避免午休/收盘后重复写入零变化快照污染短时 delta。"
            ),
        },
        {
            "id": "concept_overlap_non_additive",
            "field": "concept main_net_amount / amount",
            "observed": (
                f"概念板块汇总成交额为全市场成交额的 "
                f"{((sector_report.get('types') or {}).get('concept') or {}).get('amount_overlap_multiplier_vs_market')}x"
                f"（行业为 {((sector_report.get('types') or {}).get('industry') or {}).get('amount_overlap_multiplier_vs_market')}x）"
            ),
            "handling": (
                "行业(HY)与概念(GN)严格分开聚合与排序，禁止将多个概念板块主力净额相加作为全市场资金；"
                "展示时结合现有 clustering.py 概念簇与共享龙头标注重叠。"
            ),
        },
    ]
    return rules


def _load_db_context(db_path: Path) -> dict[str, Any]:
    """Read-only load of latest PIT sector_members, sector_names, and latest stock closes from DuckDB."""
    if not db_path.is_file():
        return {
            "available": False,
            "members_date": None,
            "stock_close_date": None,
            "members_by_type": {"industry": {}, "concept": {}},
            "sector_names_by_type": {"industry": {}, "concept": {}},
            "prev_close_map": {},
        }
    import duckdb

    con = duckdb.connect(str(db_path), read_only=True)
    try:
        m_row = con.execute("SELECT MAX(trade_date) FROM sector_members").fetchone()
        members_date = m_row[0] if m_row and m_row[0] is not None else None
        members_by_type: dict[str, dict[str, list[str]]] = {"industry": {}, "concept": {}}
        if members_date is not None:
            for stype, sid, scode in con.execute(
                """SELECT sector_type, sector_id, stock_code
                   FROM sector_members
                   WHERE source='tdx' AND trade_date=?
                   ORDER BY sector_type, sector_id, stock_code""",
                [members_date],
            ).fetchall():
                if stype in members_by_type:
                    members_by_type[stype].setdefault(str(sid), []).append(str(scode))

        names_by_type: dict[str, dict[str, str]] = {"industry": {}, "concept": {}}
        for stype, sid, sname in con.execute(
            """SELECT sector_type, sector_id, sector_name
               FROM sector_info
               WHERE source='tdx'"""
        ).fetchall():
            if stype in names_by_type:
                names_by_type[stype][str(sid)] = str(sname)
        # Fallback names from latest sector_daily
        for stype, sid, sname in con.execute(
            """SELECT DISTINCT sector_type, sector_id, sector_name
               FROM sector_daily
               WHERE source='tdx' AND trade_date=(SELECT MAX(trade_date) FROM sector_daily WHERE source='tdx')"""
        ).fetchall():
            if stype in names_by_type and str(sid) not in names_by_type[stype]:
                names_by_type[stype][str(sid)] = str(sname)

        s_row = con.execute(
            "SELECT MAX(trade_date) FROM stock_daily WHERE source='tdx' AND status='final'"
        ).fetchone()
        stock_close_date = s_row[0] if s_row and s_row[0] is not None else None
        prev_close_map: dict[str, float] = {}
        if stock_close_date is not None:
            for scode, close_v in con.execute(
                """SELECT stock_code, close
                   FROM stock_daily
                   WHERE source='tdx' AND status='final' AND trade_date=? AND close IS NOT NULL""",
                [stock_close_date],
            ).fetchall():
                prev_close_map[str(scode)] = float(close_v)

        return {
            "available": True,
            "members_date": members_date.isoformat() if hasattr(members_date, "isoformat") else str(members_date),
            "stock_close_date": stock_close_date.isoformat() if hasattr(stock_close_date, "isoformat") else str(stock_close_date),
            "members_by_type": members_by_type,
            "sector_names_by_type": names_by_type,
            "prev_close_map": prev_close_map,
        }
    finally:
        con.close()


def _select_stratified_sample(
    normalized_rows: Sequence[Mapping[str, Any]],
    *,
    per_board: int = 3,
) -> list[dict[str, Any]]:
    """Build a compact reproducible quote sample spanning all boards, ST, suspended, and extremes."""
    selected: dict[str, dict[str, Any]] = {}
    for board in BOARD_ORDER:
        grp = [r for r in normalized_rows if r["board"] == board and not r["is_suspended"]]
        grp_sorted = sorted(grp, key=lambda r: -(r["amount"] or 0.0))
        for r in grp_sorted[:per_board]:
            selected[r["code"]] = dict(r)
    for r in [x for x in normalized_rows if x["is_st"]][:2]:
        selected[r["code"]] = dict(r)
    for r in [x for x in normalized_rows if x["is_suspended"]][:2]:
        selected[r["code"]] = dict(r)
    active = [x for x in normalized_rows if not x["is_suspended"] and x["main_net_amount"] is not None]
    for r in sorted(active, key=lambda x: -(x["main_net_amount"] or 0.0))[:3]:
        selected[r["code"]] = dict(r)
    for r in sorted(active, key=lambda x: (x["main_net_amount"] or 0.0))[:3]:
        selected[r["code"]] = dict(r)
    return [_json_safe(selected[k]) for k in sorted(selected)]


def render_probe_markdown(summary: Mapping[str, Any]) -> str:
    """Render structured M4-0 probe summary into a concise, evidence-backed Markdown report."""
    env = summary.get("environment") or {}
    perf = summary.get("performance") or {}
    fr = summary.get("field_report") or {}
    cc = summary.get("capital_flow_cross_check") or {}
    sr = summary.get("sector_aggregation") or {}
    snap_cmp = summary.get("consecutive_snapshot_check")
    rules = summary.get("missing_field_rules") or []

    phase = str(env.get("session_phase") or "unknown")
    phase_note = (
        "本次探测在**盘后**执行，已完整验证字段单位、符号、板块分布、0x1218 逐股核对、板块聚合口径与接口耗时；"
        "盘中分钟级资金刷新频率与连续快照 delta 需在下一交易日 09:30–15:00 使用同一脚本 `--snapshots 2 --interval 60` 复测确认。"
        if phase not in ("intraday_morning", "intraday_afternoon")
        else "本次探测在**盘中交易时段**执行，已验证盘中实时刷新、单位、覆盖率与板块聚合。"
    )

    lines: list[str] = [
        "# M4-0 纯 TDX 板块资金与盘中行情数据探测报告",
        "",
        f"- 探测时间：`{env.get('started_at')}` ~ `{env.get('finished_at')}`（时段：`{phase}`）",
        f"- 环境：`easy-tdx {env.get('easy_tdx_version')}` · Python `{env.get('python_version')}` · 服务器 `{env.get('server') or 'auto'}`",
        f"- 本地 DuckDB 底座：成分股 PIT 日期 `{env.get('db_members_date')}` · 个股收盘参考日 `{env.get('db_stock_close_date')}`（全程只读，零写库）",
        f"- 时段说明：{phase_note}",
        "",
        "## 1. 接口性能实测",
        "",
        "| 请求项 | 行数 | 耗时 (ms) | 说明 |",
        "|---|---:|---:|---|",
        f"| 全A核心字段 (`m4_core_fields`) | {perf.get('core_quotes_rows')} | {perf.get('core_quotes_ms')} | M4-1 生产轮询推荐集合 |",
        f"| 全A扩展字段 (`m4_extended_fields`) | {perf.get('extended_quotes_rows')} | {perf.get('extended_quotes_ms')} | M4-0 语义核验全集（含换手/5m资金等） |",
        f"| 行业/概念官方排行 (`get_board_ranking`) | {perf.get('board_ranking_hy_rows')}/{perf.get('board_ranking_gn_rows')} | {perf.get('board_ranking_ms')} | HY+GN 交叉核验 |",
        f"| 抽样个股 0x1218 资金流 (`get_capital_flow`) | {cc.get('sampled_stocks')} | {perf.get('capital_flow_sample_ms')} | 逐股核对 `main_net_amount` 单位与符号 |",
        f"| 全量板块聚合 (128 HY + 269 GN 内存计算) | {((sr.get('types') or {}).get('industry') or {}).get('sector_count', 0)}+{((sr.get('types') or {}).get('concept') or {}).get('sector_count', 0)} | {sr.get('aggregation_elapsed_ms')} | 纯内存聚合，单次快照复用 |",
        "",
        "## 2. 关键字段单位、符号与覆盖率",
        "",
        f"全市场唯一标的 `{fr.get('total_unique_stocks')}` 只（活跃 `{fr.get('active_stocks')}` / 停牌 `{fr.get('suspended_stocks')}` / 重复代码 `{fr.get('duplicate_code_rows')}`）。",
        "",
        "| 字段 | 非空率 | 非零率 | 正/负/零 | 中位数 | 汇总 / 极值 |",
        "|---|---:|---:|---|---:|---|",
    ]

    fstats = fr.get("field_stats") or {}
    for col in (
        "pre_close", "close", "vol", "amount", "turnover",
        "main_net_amount", "main_net_ratio", "main_net_5m_amount",
        "main_buy_net_amount", "retail_net_amount",
    ):
        st = fstats.get(col)
        if not st:
            continue
        lines.append(
            f"| `{col}` | {st['non_null_ratio'] * 100:.2f}% | {st['non_zero_ratio'] * 100:.2f}% "
            f"| {st['positive_count']}/{st['negative_count']}/{st['zero_count']} "
            f"| {st['median']} | min={st['min']} / max={st['max']} |"
        )

    lines.extend([
        "",
        "### 分板块资金与换手覆盖率",
        "",
        "| 分组 | 总数 | 活跃 | `main_net_amount` 非零率 | 活跃非零率 | 主力净额(亿) | 成交额(亿) | 活跃换手非零率 | 主导时间戳 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ])
    for grp_name, info in (fr.get("by_board") or {}).items():
        lines.append(
            f"| `{grp_name}` | {info['count']} | {info['active_count']} "
            f"| {info['main_net_non_zero_ratio'] * 100:.1f}% "
            f"| {info['active_main_net_non_zero_ratio'] * 100:.1f}% "
            f"| {info['main_net_sum_yi']} | {info['amount_sum_yi']} "
            f"| {info['active_turnover_non_zero_ratio'] * 100:.1f}% "
            f"| `{info['dominant_update_time']}` |"
        )

    to_chk = fr.get("turnover_check") or {}
    amt_chk = fr.get("amount_check") or {}
    sem_chk = fr.get("capital_field_semantics") or {}
    pc_chk = fr.get("pre_close_check") or {}
    ts_chk = fr.get("timestamp_check") or {}

    lines.extend([
        "",
        "### 单位与一致性核验结论",
        "",
        f"- **换手率 (`turnover`)**：单位为 **百分比（0–100）**，公式 `turnover == vol(手) / float_shares(万股)` 对比 `{to_chk.get('compared_stocks')}` 只活跃股，误差 `<=1%` 占比 **`{(to_chk.get('within_1pct_ratio') or 0) * 100:.2f}%`**（中位绝对偏差 `{to_chk.get('median_abs_diff_pct_pts')}` 百分点）。",
        f"- **成交额 (`amount`) 与成交量 (`vol`)**：单位分别为 **人民币元** 与 **手（100股）**，`VWAP = amount / (vol * 100)` 落在 `[low, high]` 区间占比 **`{(amt_chk.get('vwap_in_low_high_ratio') or 0) * 100:.2f}%`**（检查 `{amt_chk.get('vwap_checked_stocks')}` 只）。",
        f"- **主力净额 (`main_net_amount`) vs 0x1218 `get_capital_flow`**：抽样 `{cc.get('sampled_stocks')}` 只（含沪深主板/双创/北交所/停牌），非零样本 `{cc.get('compared_non_zero_stocks')}` 只中单位与符号完全一致率 **`{(cc.get('exact_match_ratio') or 0) * 100:.1f}%`**（单位均为 **人民币元**，正为净流入、负为净流出）。",
        f"- **原始扩展资金字段核查**：`main_net_ratio` 与 `main_net_amount/amount*100` 在 `0.5%` 内一致率仅 `{(sem_chk.get('main_net_ratio_within_0_5pct_ratio') or 0) * 100:.1f}%`（相关系数 `{sem_chk.get('main_net_ratio_vs_computed_pct_corr')}`）；`main_buy_net_amount` 与 `main_net_amount` 同号率 `{(sem_chk.get('main_buy_net_vs_main_net_sign_match_ratio') or 0) * 100:.1f}%`；`retail_net_amount` 最大绝对值 `{sem_chk.get('retail_net_amount_max_abs')}`（非元口径）。结论：**仅采用已验证的 `main_net_amount` 与 `amount` 自算净占比**。",
        f"- **昨收 (`pre_close`) 核对**：与本地库 `{env.get('db_stock_close_date')}` 收盘价对比 `{pc_chk.get('compared_stocks')}` 只，`<=0.01` 元一致率 `{(pc_chk.get('exact_match_ratio') or 0) * 100:.2f}%`（偏差 `{pc_chk.get('diff_count')}` 只，通常对应除权除息或日间库滞后）。",
        f"- **时间戳 (`server_update_date` / `server_update_time`)**：主导日期 `{ts_chk.get('dominant_server_update_date')}`，非目标日 `{ts_chk.get('stale_date_count')}` 只，时间范围 `{ts_chk.get('min_update_time')}` ~ `{ts_chk.get('max_update_time')}`。",
    ])

    cc_samples = cc.get("samples") or []
    if cc_samples:
        lines.extend([
            "",
            "### 0x122B vs 0x1218 逐股资金流抽样核对",
            "",
            "| 代码 | 名称 | 板块 | 0x122B `main_net_amount` (元) | 0x1218 `main_net` (元) | 相对偏差 | 一致 |",
            "|---|---|---|---:|---:|---:|:---:|",
        ])
        for row in cc_samples:
            q_mn = row.get("quote_main_net_amount")
            f_mn = row.get("flow_main_net")
            rd = row.get("rel_diff")
            lines.append(
                f"| `{row.get('code')}` | {row.get('name')} | `{row.get('board')}` "
                f"| {f'{q_mn:,.0f}' if q_mn is not None else '—'} "
                f"| {f'{f_mn:,.0f}' if f_mn is not None else '—'} "
                f"| {f'{rd:.6f}' if rd is not None else '—'} "
                f"| {'✓' if row.get('unit_and_sign_match') else '✗'} |"
            )

    if snap_cmp:
        lines.extend([
            "",
            "### 连续快照变化核验",
            "",
            f"- 两次轮询时间：`{snap_cmp.get('snap1_at')}` → `{snap_cmp.get('snap2_at')}`（公共标的 `{snap_cmp.get('common_stocks')}` 只）",
            f"- 变化统计：时间戳变化 `{snap_cmp.get('update_time_changed_count')}` 只、价格变化 `{snap_cmp.get('price_changed_count')}` 只、成交额变化 `{snap_cmp.get('amount_changed_count')}` 只、主力净额变化 `{snap_cmp.get('main_net_changed_count')}` 只；全市场主力净额增量 `{snap_cmp.get('market_main_net_delta_yi'):+.3f} 亿`。",
        ])

    # Section 3: Sector aggregation sample
    mkt_ref = sr.get("market_reference") or {}
    lines.extend([
        "",
        "## 3. 板块聚合样本与重叠验证",
        "",
        f"- 全市场基准（剔除北交所无效 0 值后）：主力净额 `{mkt_ref.get('full_a_main_net_yi')} 亿`，全A成交额 `{mkt_ref.get('full_a_amount_yi')} 亿`。",
    ])
    for stype, slabel in (("industry", "行业板块 (HY)"), ("concept", "概念板块 (GN)")):
        tinfo = (sr.get("types") or {}).get(stype) or {}
        rk_chk = tinfo.get("board_ranking_cross_check") or {}
        shared_caps = tinfo.get("shared_capital_leaders_top5") or []
        lines.extend([
            "",
            f"### {slabel}",
            "",
            f"- 板块数：`{tinfo.get('sector_count')}`（有效资金板块 `{tinfo.get('valid_capital_sectors')}`，行情覆盖 `<90%`：`{tinfo.get('low_quote_coverage_lt_90pct')}`，资金覆盖 `<85%`：`{tinfo.get('low_capital_coverage_lt_85pct')}`）",
            f"- 汇总口径对照：各板块成交额之和 `{tinfo.get('sum_sector_amount_yi')} 亿`（为全A成交额的 **`{tinfo.get('amount_overlap_multiplier_vs_market')}x`**），各板块主力净额之和 `{tinfo.get('sum_sector_main_net_yi')} 亿`。",
            f"- 与 TDX 官方 `get_board_ranking` 交叉核验（配对 `{rk_chk.get('paired_sectors', 0)}` 个）：主力净额相关系数 **`{rk_chk.get('main_net_corr')}`**（中位相对偏差 `{rk_chk.get('main_net_median_rel_diff')}`），成交额相关系数 **`{rk_chk.get('amount_corr')}`**（中位相对偏差 `{rk_chk.get('amount_median_rel_diff')}`）。",
        ])
        if shared_caps:
            shared_str = "、".join(f"{x['stock']}({x['sector_count']}板块)" for x in shared_caps)
            lines.append(f"- 跨板块共享资金龙头（重叠示例）：{shared_str}。")
        lines.extend([
            "",
            "| # | 板块 | 均涨幅 | 主力净额(亿) | 净占比 | 上涨比 | 资金广度 | 前3集中度 | 资金覆盖 | 涨幅龙头 / 资金龙头 / 成交中军 |",
            "|---:|---|---:|---:|---:|---:|---:|---:|---:|---|",
        ])
        for idx, s in enumerate((tinfo.get("top_inflow") or [])[:8], 1):
            eq_str = f"{s['equal_weight_pct']:+.2f}%" if s.get("equal_weight_pct") is not None else "—"
            mn_str = f"{s['main_net_amount_yi']:+.2f}" if s.get("main_net_amount_yi") is not None else "—"
            nr = f"{s['net_inflow_ratio'] * 100:+.2f}%" if s.get("net_inflow_ratio") is not None else "—"
            ur = f"{s['up_ratio'] * 100:.1f}%" if s.get("up_ratio") is not None else "—"
            cb = f"{s['capital_inflow_breadth'] * 100:.1f}%" if s.get("capital_inflow_breadth") is not None else "—"
            tc = f"{s['top3_positive_concentration'] * 100:.1f}%" if s.get("top3_positive_concentration") is not None else "—"
            ccov = f"{s['capital_coverage'] * 100:.1f}%" if s.get("capital_coverage") is not None else "—"
            gl = s.get("gain_leader") or {}
            cl = s.get("capital_leader") or {}
            ml = s.get("turnover_core") or {}
            leaders_txt = (
                f"{gl.get('name', '—')}({gl.get('pct_change', 0):+.1f}%) / "
                f"{cl.get('name', '—')}({cl.get('main_net_yi', 0):+.2f}亿) / "
                f"{ml.get('name', '—')}({ml.get('amount_yi', 0):.1f}亿)"
            )
            lines.append(
                f"| {idx} | {s['sector_name']} (`{s['sector_id']}`) | {eq_str} "
                f"| {mn_str} | {nr} | {ur} | {cb} | {tc} | {ccov} | {leaders_txt} |"
            )

    lines.extend([
        "",
        "## 4. 缺失字段与异常处理方案（供 M4-1/M4-2 复用）",
        "",
    ])
    for i, rule in enumerate(rules, 1):
        lines.append(f"{i}. **`{rule['id']}`**（`{rule['field']}`）")
        lines.append(f"   - 实测现象：{rule['observed']}")
        lines.append(f"   - 处理方案：{rule['handling']}")

    lines.extend([
        "",
        "## 5. 可复现命令与产物",
        "",
        "```sh",
        f".venv/bin/python -m sector_rotation.benchmarks.tdx_m4_capital_probe --output {summary.get('output_dir')} --db {env.get('db_path')} --snapshots {env.get('snapshots_requested', 1)} --interval {env.get('snapshot_interval_sec', 0)}",
        "```",
        "",
        "- 盘中复测命令（建议交易时段 09:35–14:55 执行以验证连续分钟级资金刷新）：",
        "```sh",
        ".venv/bin/python -m sector_rotation.benchmarks.tdx_m4_capital_probe --output reports/m4-0-probe-intraday --snapshots 2 --interval 60",
        "```",
        "",
    ])
    return "\n".join(lines)


def run_m4_probe(
    output_dir: Path,
    *,
    db_path: Path = Path("data/sector_rotation.duckdb"),
    snapshots: int = 1,
    interval_sec: float = 0.0,
    capital_flow_sample_size: int = 12,
    now: datetime | None = None,
    client: Any = None,
    client_factory: Callable[[], Any] = _default_tdx_client_factory,
    sleep_fn: Callable[[float], None] = time_mod.sleep,
) -> dict[str, Any]:
    """Execute bounded M4-0 probe and persist reproducible JSON/Markdown artifacts."""
    from easy_tdx import BoardType
    from easy_tdx.mac.enums import Category

    started_at = _shanghai(now)
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    db_ctx = _load_db_context(Path(db_path))

    owns_client = client is None
    active_client = client if client is not None else client_factory()
    server_label: str | None = None
    try:
        host = getattr(active_client, "host", None)
        port = getattr(active_client, "port", None)
        if host:
            server_label = f"{host}:{port}" if port else str(host)

        # 1. Benchmark minimal core fields
        t0 = time_mod.perf_counter()
        core_df = active_client.get_stock_quotes_list(
            Category.A, count=6500, fields=m4_core_fields()
        )
        core_ms = (time_mod.perf_counter() - t0) * 1000.0
        core_records = _records_from_table(core_df)

        # 2. Fetch extended fields (snapshot 1)
        t1 = time_mod.perf_counter()
        snap1_at = _shanghai(now) if now is not None else datetime.now(SHANGHAI)
        ext_df = active_client.get_stock_quotes_list(
            Category.A, count=6500, fields=m4_extended_fields()
        )
        ext_ms = (time_mod.perf_counter() - t1) * 1000.0
        ext_records = _records_from_table(ext_df)

        # Optional snapshot 2 for freshness / delta verification
        snap2_records: list[dict[str, Any]] | None = None
        snap2_at: datetime | None = None
        if snapshots >= 2:
            if interval_sec > 0:
                sleep_fn(interval_sec)
            snap2_at = _shanghai(now) if now is not None else datetime.now(SHANGHAI)
            ext2_df = active_client.get_stock_quotes_list(
                Category.A, count=6500, fields=m4_extended_fields()
            )
            snap2_records = _records_from_table(ext2_df)

        # Normalize once for stratified sampling & 0x1218 selection
        norm_rows, _ = _normalize_quote_rows(ext_records, trade_date=started_at.date())
        quote_by_code = {r["code"]: r for r in norm_rows}

        # 3. Sample 0x1218 get_capital_flow across boards
        cf_targets: list[dict[str, Any]] = []
        seen_cf: set[str] = set()
        for board in ("SH_MAIN", "SZ_MAIN", "CHINEXT", "STAR", "BSE"):
            grp = sorted(
                (r for r in norm_rows if r["board"] == board and not r["is_suspended"]),
                key=lambda r: -(r["amount"] or 0.0),
            )
            for item in grp[:2]:
                if item["code"] not in seen_cf:
                    cf_targets.append(item)
                    seen_cf.add(item["code"])
        # Add 1 suspended and 1 negative main_net stock if room remains
        for item in norm_rows:
            if item["is_suspended"] and item["code"] not in seen_cf:
                cf_targets.append(item)
                seen_cf.add(item["code"])
                break
        neg_sorted = sorted(
            (r for r in norm_rows if not r["is_suspended"] and r["main_net_amount"] is not None and r["main_net_amount"] < 0),
            key=lambda r: r["main_net_amount"],
        )
        if neg_sorted and neg_sorted[0]["code"] not in seen_cf:
            cf_targets.append(neg_sorted[0])
            seen_cf.add(neg_sorted[0]["code"])
        cf_targets = cf_targets[: max(1, int(capital_flow_sample_size))]

        t_cf = time_mod.perf_counter()
        flow_by_code: dict[str, dict[str, Any]] = {}
        for item in cf_targets:
            try:
                cf_df = active_client.get_capital_flow(item["market"], item["code"])
                cf_recs = _records_from_table(cf_df)
                if cf_recs:
                    flow_by_code[item["code"]] = cf_recs[-1]
            except Exception:
                continue
        cf_ms = (time_mod.perf_counter() - t_cf) * 1000.0

        # 4. Fetch TDX official board_ranking for HY & GN cross-check
        t_rk = time_mod.perf_counter()
        board_rankings: dict[str, list[dict[str, Any]]] = {"industry": [], "concept": []}
        try:
            hy_rk = active_client.get_board_ranking(BoardType.HY, top_n=200)
            board_rankings["industry"] = _records_from_table(hy_rk)
        except Exception:
            pass
        try:
            gn_rk = active_client.get_board_ranking(BoardType.GN, top_n=400)
            board_rankings["concept"] = _records_from_table(gn_rk)
        except Exception:
            pass
        rk_ms = (time_mod.perf_counter() - t_rk) * 1000.0
    finally:
        if owns_client:
            _close_client_quietly(active_client)

    finished_at = _shanghai(now) if now is not None else datetime.now(SHANGHAI)
    field_report = analyze_quote_fields(
        ext_records,
        prev_close_map=db_ctx["prev_close_map"] if db_ctx["available"] else None,
        target_date=started_at.date(),
    )
    cc_report = cross_check_capital_flow(quote_by_code, flow_by_code)
    sector_report = aggregate_sector_capital_sample(
        ext_records,
        db_ctx["members_by_type"],
        db_ctx["sector_names_by_type"],
        trade_date=started_at.date(),
        board_rankings=board_rankings,
        treat_bse_zero_capital_as_missing=True,
    )
    snap_cmp = (
        compare_consecutive_snapshots(
            ext_records,
            snap2_records,
            trade_date=started_at.date(),
            snap1_at=snap1_at,
            snap2_at=snap2_at,
        )
        if snap2_records is not None
        else None
    )
    rules = derive_missing_field_rules(field_report, cc_report, sector_report)

    try:
        tdx_ver = importlib.metadata.version("easy-tdx")
    except importlib.metadata.PackageNotFoundError:
        tdx_ver = "unknown"

    # Build compact summary (strip full all_sectors into dedicated file)
    sector_summary = {
        "aggregation_elapsed_ms": sector_report["aggregation_elapsed_ms"],
        "treat_bse_zero_capital_as_missing": sector_report["treat_bse_zero_capital_as_missing"],
        "market_reference": sector_report["market_reference"],
        "types": {
            stype: {k: v for k, v in tinfo.items() if k != "all_sectors"}
            for stype, tinfo in sector_report["types"].items()
        },
    }

    summary: dict[str, Any] = _json_safe({
        "schema_version": 1,
        "output_dir": str(out_dir),
        "environment": {
            "started_at": started_at.isoformat(),
            "finished_at": finished_at.isoformat(),
            "session_phase": detect_session_phase(started_at),
            "easy_tdx_version": tdx_ver,
            "python_version": platform.python_version(),
            "server": server_label,
            "db_path": str(db_path),
            "db_available": db_ctx["available"],
            "db_members_date": db_ctx["members_date"],
            "db_stock_close_date": db_ctx["stock_close_date"],
            "snapshots_requested": snapshots,
            "snapshot_interval_sec": interval_sec,
        },
        "performance": {
            "core_quotes_rows": len(core_records),
            "core_quotes_ms": round(core_ms, 2),
            "extended_quotes_rows": len(ext_records),
            "extended_quotes_ms": round(ext_ms, 2),
            "capital_flow_sample_ms": round(cf_ms, 2),
            "board_ranking_ms": round(rk_ms, 2),
            "board_ranking_hy_rows": len(board_rankings["industry"]),
            "board_ranking_gn_rows": len(board_rankings["concept"]),
            "aggregation_elapsed_ms": sector_report["aggregation_elapsed_ms"],
        },
        "field_report": field_report,
        "capital_flow_cross_check": cc_report,
        "sector_aggregation": sector_summary,
        "consecutive_snapshot_check": snap_cmp,
        "missing_field_rules": rules,
    })

    sample_quotes = _select_stratified_sample(norm_rows, per_board=3)
    (out_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (out_dir / "sample_quotes.json").write_text(
        json.dumps(sample_quotes, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (out_dir / "sector_aggregation_sample.json").write_text(
        json.dumps(_json_safe(sector_report), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    report_md = render_probe_markdown(summary)
    (out_dir / "report.md").write_text(report_md, encoding="utf-8")
    return summary


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="M4-0 纯 TDX 板块资金与盘中行情数据探测")
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(f"reports/m4-0-probe-{datetime.now(SHANGHAI):%Y%m%d}"),
        help="探测产物输出目录（保存 summary.json / sample_quotes.json / sector_aggregation_sample.json / report.md）",
    )
    parser.add_argument("--db", type=Path, default=Path("data/sector_rotation.duckdb"), help="本地只读 DuckDB 路径")
    parser.add_argument("--snapshots", type=int, default=1, help="连续全A行情轮询次数（盘中验证建议 2）")
    parser.add_argument("--interval", type=float, default=0.0, help="连续快照间隔秒数（如 60）")
    parser.add_argument("--cf-sample", type=int, default=12, help="0x1218 逐股资金流抽样数量（默认 12）")
    args = parser.parse_args(argv)

    summary = run_m4_probe(
        args.output,
        db_path=args.db,
        snapshots=max(1, args.snapshots),
        interval_sec=max(0.0, args.interval),
        capital_flow_sample_size=max(1, args.cf_sample),
    )
    print(json.dumps({
        "output_dir": summary["output_dir"],
        "session_phase": summary["environment"]["session_phase"],
        "performance": summary["performance"],
        "total_unique_stocks": summary["field_report"]["total_unique_stocks"],
        "capital_flow_exact_match_ratio": summary["capital_flow_cross_check"]["exact_match_ratio"],
        "market_reference": summary["sector_aggregation"]["market_reference"],
        "report_md": str(Path(summary["output_dir"]) / "report.md"),
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
