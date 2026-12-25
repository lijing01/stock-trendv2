"""M4-4 stock K-line chart data builder, QFQ verifier, and Canvas interactive drawer.

Provides:
- `verify_stock_qfq_series`: audits QFQ completeness, OHLC ordering invariants,
  latest-bar anchoring, ex-rights date detection (supporting both TDX linear
  cash-dividend shift and multiplicative splits), continuity across ex-rights,
  and unadjusted-cliff detection.
- `build_stock_chart_bundle`: loads up to 180 trading days per stock (120 display
  bars + 60 warm-up bars for MA60) from DuckDB, stitches intraday live OHLCV bars
  with in-memory ex-rights QFQ rescaling, and packs into a compact delta-encoded
  columnar structure supporting exact lossless QFQ <-> Raw toggling.
- `encode_chart_bundle_for_html`: gzip+base64 (with plain-JSON fallback for small
  bundles) safe-escaped for inline `<script type="application/json">`.
- `render_stock_chart_drawer`, `STOCK_CHART_CSS`, `STOCK_CHART_JS`: zero-CDN
  Retina HTML5 Canvas K-line + MA5/10/20/60 + Volume chart linked to M4-3
  constituent rows and sector leader chips.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import date
import gzip
from html import escape
import json
import math
from typing import Any, Mapping, Sequence


CHART_WINDOWS: tuple[int, ...] = (60, 120)
CHART_MA_PERIODS: tuple[int, ...] = (5, 10, 20, 60)
DEFAULT_CHART_MAX_BARS = 180
GZIP_THRESHOLD_BYTES = 24 * 1024

QFQ_STATUS_VERIFIED = "verified"
QFQ_STATUS_VERIFIED_EX_RIGHTS = "verified_with_ex_rights"
QFQ_STATUS_PARTIAL_FALLBACK = "partial_qfq_fallback_raw"
QFQ_STATUS_MISSING_RAW_ONLY = "missing_qfq_raw_only"
QFQ_STATUS_ANOMALY = "anomaly"

QFQ_SHORT_CODE: dict[str, str] = {
    QFQ_STATUS_VERIFIED: "v",
    QFQ_STATUS_VERIFIED_EX_RIGHTS: "vx",
    QFQ_STATUS_PARTIAL_FALLBACK: "p",
    QFQ_STATUS_MISSING_RAW_ONLY: "m",
    QFQ_STATUS_ANOMALY: "a",
}


def _finite(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _finite_pos(value: Any) -> float | None:
    v = _finite(value)
    return v if (v is not None and v > 0) else None


def _safe_json_for_script(obj: Any) -> str:
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return raw.replace("</", "<\\/").replace("<!--", "<\\!--")


def _bar_get(bar: Any, key: str, default: Any = None) -> Any:
    if isinstance(bar, Mapping):
        return bar.get(key, default)
    return getattr(bar, key, default)


@dataclass(frozen=True)
class QfqAuditResult:
    status: str
    active_bars: int
    qfq_bars: int
    qfq_coverage: float
    has_ex_rights: bool
    ex_rights_dates: tuple[str, ...]
    latest_adj_factor: float | None
    issues: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "active_bars": self.active_bars,
            "qfq_bars": self.qfq_bars,
            "qfq_coverage": round(self.qfq_coverage, 4),
            "has_ex_rights": self.has_ex_rights,
            "ex_rights_dates": list(self.ex_rights_dates),
            "latest_adj_factor": (
                round(self.latest_adj_factor, 6) if self.latest_adj_factor is not None else None
            ),
            "issues": list(self.issues),
        }


def verify_stock_qfq_series(bars: Sequence[Any]) -> QfqAuditResult:
    """Audit QFQ completeness, OHLC ordering, anchoring, and ex-rights continuity.

    Handles both TDX linear QFQ (cash-dividend subtractive shift) and multiplicative
    stock splits (e.g. 10-for-10) without false positives.
    """
    active: list[dict[str, Any]] = []
    for bar in bars:
        raw_c = _finite_pos(_bar_get(bar, "close"))
        susp = bool(_bar_get(bar, "is_suspended", False))
        if raw_c is None or susp:
            continue
        td = _bar_get(bar, "trade_date")
        day_str = td.isoformat() if hasattr(td, "isoformat") else str(td)
        active.append({
            "day": day_str,
            "o": _finite_pos(_bar_get(bar, "open")) or raw_c,
            "h": _finite_pos(_bar_get(bar, "high")) or raw_c,
            "l": _finite_pos(_bar_get(bar, "low")) or raw_c,
            "c": raw_c,
            "pre": _finite_pos(_bar_get(bar, "pre_close")),
            "qo": _finite_pos(_bar_get(bar, "qfq_open")),
            "qh": _finite_pos(_bar_get(bar, "qfq_high")),
            "ql": _finite_pos(_bar_get(bar, "qfq_low")),
            "qc": _finite_pos(_bar_get(bar, "qfq_close")),
            "af": _finite_pos(_bar_get(bar, "adj_factor")),
        })

    n = len(active)
    if n == 0:
        return QfqAuditResult(
            status=QFQ_STATUS_MISSING_RAW_ONLY,
            active_bars=0,
            qfq_bars=0,
            qfq_coverage=0.0,
            has_ex_rights=False,
            ex_rights_dates=(),
            latest_adj_factor=None,
            issues=(),
        )

    qfq_bars = sum(1 for r in active if r["qc"] is not None)
    qfq_cov = qfq_bars / n
    issues: list[str] = []
    ex_dates: list[str] = []
    any_shift = False

    # 1. Per-bar OHLC invariant & historical adjustment presence
    ohlc_bad = 0
    for r in active:
        qc = r["qc"]
        if qc is None:
            continue
        if abs(r["c"] - qc) >= 0.015:
            any_shift = True
        qo = r["qo"] or qc
        qh = r["qh"] or qc
        ql = r["ql"] or qc
        if ql > min(qo, qc) + 0.025 or qh + 0.025 < max(qo, qc):
            ohlc_bad += 1
    if ohlc_bad > 0:
        issues.append(f"qfq_ohlc_invariant_broken:{ohlc_bad}")

    # 2. Latest active bar anchor check (forward adjustment must anchor at latest raw price)
    last = active[-1]
    latest_af: float | None = None
    if last["qc"] is not None:
        latest_af = last["qc"] / last["c"]
        if abs(latest_af - 1.0) > 0.015:
            issues.append(f"latest_qfq_anchor_drift:{latest_af:.4f}")

    # 3. Consecutive ex-rights detection & continuity check
    for i in range(1, n):
        prev = active[i - 1]
        curr = active[i]
        if prev["qc"] is not None and curr["qc"] is not None:
            prev_diff = prev["c"] - prev["qc"]
            curr_diff = curr["c"] - curr["qc"]
            prev_ratio = prev["qc"] / prev["c"]
            curr_ratio = curr["qc"] / curr["c"]
            qfq_ret = (curr["qc"] - prev["qc"]) / prev["qc"]
            # Ex-rights occurs when BOTH additive diff and multiplicative ratio jump
            if abs(curr_diff - prev_diff) >= 0.02 and abs(curr_ratio / prev_ratio - 1.0) >= 0.003:
                ex_dates.append(curr["day"])
                any_shift = True
                # Only cross-check against curr['pre'] when it represents an exchange ex-rights
                # reference price (distinct from prior raw close), not a naive prev_bar.close copy.
                has_ex_ref_pre = (
                    curr["pre"] is not None and abs(curr["pre"] - prev["c"]) >= 0.01
                )
                if has_ex_ref_pre:
                    true_ret = (curr["c"] - curr["pre"]) / curr["pre"]
                    qfq_chg = curr["qc"] - prev["qc"]
                    true_chg = curr["c"] - curr["pre"]
                    ratio_ok = abs(qfq_ret - true_ret) <= 0.035
                    linear_ok = abs(qfq_chg - true_chg) <= max(0.06, 0.025 * curr["pre"])
                    if not (ratio_ok or linear_ok):
                        issues.append(
                            f"ex_rights_continuity_mismatch:{curr['day']}:qfq={qfq_ret:.3f},true={true_ret:.3f}"
                        )
                elif qfq_ret < -0.32 or qfq_ret > 0.35:
                    issues.append(
                        f"ex_rights_continuity_mismatch:{curr['day']}:qfq={qfq_ret:.3f}"
                    )
            elif qfq_ret < -0.25:
                # QFQ did NOT shift across a severe >25% overnight cliff (exceeds 20% limit-down)
                issues.append(f"unadjusted_cliff:{curr['day']}:{qfq_ret:.2%}")
        else:
            # Missing QFQ on either bar: flag severe overnight drop exceeding limit-down buffer
            raw_ret = (curr["c"] - prev["c"]) / prev["c"]
            if raw_ret < -0.25:
                issues.append(f"possible_unadjusted_cliff:{curr['day']}:{raw_ret:.2%}")

    if issues:
        status = QFQ_STATUS_ANOMALY
    elif qfq_bars == 0:
        status = QFQ_STATUS_MISSING_RAW_ONLY
    elif qfq_bars < n:
        status = QFQ_STATUS_PARTIAL_FALLBACK
    elif ex_dates or any_shift:
        status = QFQ_STATUS_VERIFIED_EX_RIGHTS
    else:
        status = QFQ_STATUS_VERIFIED

    return QfqAuditResult(
        status=status,
        active_bars=n,
        qfq_bars=qfq_bars,
        qfq_coverage=qfq_cov,
        has_ex_rights=bool(ex_dates or any_shift),
        ex_rights_dates=tuple(ex_dates),
        latest_adj_factor=latest_af,
        issues=tuple(issues),
    )


def _stitch_intraday_bar(
    bars: list[dict[str, Any]],
    quote: Mapping[str, Any],
    *,
    trade_date: date,
    max_bars: int,
) -> tuple[list[dict[str, Any]], bool]:
    """Append or replace today's intraday OHLCV bar with in-memory ex-rights QFQ rescaling."""
    close_v = _finite_pos(quote.get("close")) or _finite_pos(quote.get("price"))
    vol_v = _finite(quote.get("vol") if "vol" in quote else quote.get("volume"))
    amt_v = _finite(quote.get("amount"))
    suspended = (
        close_v is None
        or (vol_v is not None and vol_v <= 0)
        or (amt_v is not None and amt_v <= 0)
    )
    if suspended or close_v is None:
        return bars[-max_bars:], False

    open_v = _finite_pos(quote.get("open")) or close_v
    high_v = _finite_pos(quote.get("high")) or max(open_v, close_v)
    low_v = _finite_pos(quote.get("low")) or min(open_v, close_v)
    high_v = max(high_v, open_v, close_v)
    low_v = min(low_v, open_v, close_v)
    quote_pre = _finite_pos(quote.get("pre_close"))

    # Drop existing bar on trade_date if any so live quote replaces it cleanly
    prior = [dict(b) for b in bars if b.get("trade_date") != trade_date]

    # Rescale historical QFQ OHLC in memory when today is an ex-rights day
    last_active = next(
        (b for b in reversed(prior) if not b.get("is_suspended") and _finite_pos(b.get("close"))),
        None,
    )
    if (
        last_active is not None
        and quote_pre is not None
        and abs(quote_pre - float(last_active["close"])) >= 0.01
    ):
        scale = quote_pre / float(last_active["close"])
        if math.isfinite(scale) and scale > 0:
            for b in prior:
                for col_raw, col_qfq in (
                    ("open", "qfq_open"),
                    ("high", "qfq_high"),
                    ("low", "qfq_low"),
                    ("close", "qfq_close"),
                ):
                    base = _finite_pos(b.get(col_qfq)) or _finite_pos(b.get(col_raw))
                    if base is not None:
                        b[col_qfq] = base * scale
                prev_af = _finite_pos(b.get("adj_factor")) or 1.0
                b["adj_factor"] = prev_af * scale

    pre_ref = quote_pre or (float(last_active["close"]) if last_active is not None else None)
    pct = ((close_v - pre_ref) / pre_ref) if (pre_ref and pre_ref > 0) else _finite(quote.get("pct_change"))
    live_bar = {
        "stock_code": str(quote.get("code") or quote.get("stock_code") or "").strip(),
        "trade_date": trade_date,
        "stock_name": quote.get("name") or quote.get("stock_name"),
        "market": quote.get("market"),
        "open": open_v,
        "high": high_v,
        "low": low_v,
        "close": close_v,
        "pre_close": pre_ref,
        "pct_change": pct,
        "volume": vol_v or 0.0,
        "amount": amt_v or 0.0,
        "is_suspended": False,
        "qfq_open": open_v,
        "qfq_high": high_v,
        "qfq_low": low_v,
        "qfq_close": close_v,
        "adj_factor": 1.0,
        "is_intraday": True,
    }
    merged = prior + [live_bar]
    return merged[-max_bars:], True


def build_stock_chart_bundle(
    repo: Any,
    stock_codes: Sequence[str],
    *,
    trade_date: date,
    as_of: Any = None,
    source: str = "tdx",
    max_bars: int = DEFAULT_CHART_MAX_BARS,
    intraday_quotes: Sequence[Mapping[str, Any]] | None = None,
    report_status: str = "close",
) -> dict[str, Any]:
    """Build compact multi-stock OHLCV + QFQ chart bundle from DuckDB (+ optional intraday quotes).

    Stores up to `max_bars` (default 180) bars per stock so 60-day and 120-day views
    both have complete MA5/MA10/MA20/MA60 warm-up whenever sufficient history exists.
    """
    codes = sorted({str(c).strip() for c in stock_codes if str(c).strip()})
    if not codes or repo is None or not hasattr(repo, "stock_daily_recent"):
        return {
            "schema_version": 1,
            "trade_date": trade_date.isoformat(),
            "report_status": report_status,
            "max_bars": int(max_bars),
            "windows": list(CHART_WINDOWS),
            "ma_periods": list(CHART_MA_PERIODS),
            "summary": {
                "requested_stocks": len(codes),
                "available_stocks": 0,
                "ge_60_count": 0,
                "ge_120_count": 0,
                "ge_180_count": 0,
                "full_qfq_count": 0,
                "ex_rights_stock_count": 0,
                "anomaly_count": 0,
            },
            "d": [],
            "s": {},
        }

    bars_by_code: dict[str, list[dict[str, Any]]] = repo.stock_daily_recent(
        source,
        codes,
        end_date=trade_date,
        max_bars=int(max_bars),
        as_of=as_of,
    )

    quote_by_code: dict[str, Mapping[str, Any]] = {}
    if report_status == "intraday" and intraday_quotes:
        for row in intraday_quotes:
            rc = row.get("code") or row.get("stock_code")
            if rc is not None:
                c = str(rc).strip()
                if c and c not in quote_by_code:
                    quote_by_code[c] = row

    prepared: dict[str, tuple[list[dict[str, Any]], QfqAuditResult, bool]] = {}
    all_dates_set: set[str] = set()

    ge_60 = 0
    ge_120 = 0
    ge_180 = 0
    full_qfq = 0
    ex_rights_cnt = 0
    anomaly_cnt = 0

    for code in codes:
        raw_bars = list(bars_by_code.get(code) or [])
        is_live = False
        if report_status == "intraday" and code in quote_by_code:
            raw_bars, is_live = _stitch_intraday_bar(
                raw_bars,
                quote_by_code[code],
                trade_date=trade_date,
                max_bars=int(max_bars),
            )
        # Keep only bars with positive close (exclude suspended zero-price placeholders)
        valid_bars = [
            b for b in raw_bars
            if not b.get("is_suspended") and _finite_pos(b.get("close")) is not None
        ][-int(max_bars):]
        if not valid_bars:
            continue

        audit = verify_stock_qfq_series(valid_bars)
        n = len(valid_bars)
        if n >= 60:
            ge_60 += 1
        if n >= 120:
            ge_120 += 1
        if n >= 180:
            ge_180 += 1
        if audit.qfq_bars == audit.active_bars and audit.active_bars > 0:
            full_qfq += 1
        if audit.has_ex_rights:
            ex_rights_cnt += 1
        if audit.status == QFQ_STATUS_ANOMALY:
            anomaly_cnt += 1

        for b in valid_bars:
            td = b["trade_date"]
            all_dates_set.add(td.isoformat() if hasattr(td, "isoformat") else str(td))
        prepared[code] = (valid_bars, audit, is_live)

    all_dates = sorted(all_dates_set)
    date_to_idx = {d: idx for idx, d in enumerate(all_dates)}

    packed_stocks: dict[str, Any] = {}
    for code, (valid_bars, audit, is_live) in prepared.items():
        di: list[int] = []
        oc: list[int] = []
        hc: list[int] = []
        lc: list[int] = []
        cc: list[int] = []
        vo: list[int] = []
        am: list[int] = []
        # Exact cent diffs (raw - qfq) stored ONLY when any bar differs so QFQ <-> Raw is lossless
        do: list[int] = []
        dh: list[int] = []
        dl: list[int] = []
        dc: list[int] = []
        has_raw_diff = False

        prev_d = 0
        prev_c = 0
        for b in valid_bars:
            td = b["trade_date"]
            day_str = td.isoformat() if hasattr(td, "isoformat") else str(td)
            d_i = date_to_idx[day_str]

            raw_c = float(b["close"])
            raw_o = _finite_pos(b.get("open")) or raw_c
            raw_h = max(_finite_pos(b.get("high")) or raw_c, raw_o, raw_c)
            raw_l = min(_finite_pos(b.get("low")) or raw_c, raw_o, raw_c)

            qfq_c = _finite_pos(b.get("qfq_close"))
            if qfq_c is not None:
                qfq_o = _finite_pos(b.get("qfq_open")) or qfq_c
                qfq_h = max(_finite_pos(b.get("qfq_high")) or qfq_c, qfq_o, qfq_c)
                qfq_l = min(_finite_pos(b.get("qfq_low")) or qfq_c, qfq_o, qfq_c)
            else:
                qfq_o, qfq_h, qfq_l, qfq_c = raw_o, raw_h, raw_l, raw_c

            oi = int(round(qfq_o * 100))
            hi = int(round(qfq_h * 100))
            li = int(round(qfq_l * 100))
            ci = int(round(qfq_c * 100))

            r_oi = int(round(raw_o * 100)) - oi
            r_hi = int(round(raw_h * 100)) - hi
            r_li = int(round(raw_l * 100)) - li
            r_ci = int(round(raw_c * 100)) - ci
            if r_oi or r_hi or r_li or r_ci:
                has_raw_diff = True

            di.append(d_i - prev_d)
            prev_d = d_i
            oc.append(oi - prev_c)
            hc.append(hi - oi)
            lc.append(li - oi)
            cc.append(ci - oi)
            prev_c = ci
            vo.append(int(round(_finite(b.get("volume")) or 0.0)))
            am.append(int(round((_finite(b.get("amount")) or 0.0) / 1e4)))
            do.append(r_oi)
            dh.append(r_hi)
            dl.append(r_li)
            dc.append(r_ci)

        entry: dict[str, Any] = {
            "i": di,
            "o": oc,
            "h": hc,
            "l": lc,
            "c": cc,
            "v": vo,
            "a": am,
            "qs": QFQ_SHORT_CODE.get(audit.status, "m"),
            "qc": round(audit.qfq_coverage, 3),
        }
        if has_raw_diff:
            entry["r"] = [do, dh, dl, dc]
        if audit.ex_rights_dates:
            entry["ex"] = [date_to_idx[d] for d in audit.ex_rights_dates if d in date_to_idx]
        if audit.issues:
            entry["err"] = list(audit.issues[:3])
        if is_live:
            entry["live"] = 1
        packed_stocks[code] = entry

    return {
        "schema_version": 1,
        "trade_date": trade_date.isoformat(),
        "report_status": report_status,
        "max_bars": int(max_bars),
        "windows": list(CHART_WINDOWS),
        "ma_periods": list(CHART_MA_PERIODS),
        "summary": {
            "requested_stocks": len(codes),
            "available_stocks": len(packed_stocks),
            "ge_60_count": ge_60,
            "ge_120_count": ge_120,
            "ge_180_count": ge_180,
            "full_qfq_count": full_qfq,
            "ex_rights_stock_count": ex_rights_cnt,
            "anomaly_count": anomaly_cnt,
        },
        "d": all_dates,
        "s": packed_stocks,
    }


def encode_chart_bundle_for_html(
    bundle: Mapping[str, Any],
    *,
    force_gzip: bool | None = None,
) -> dict[str, Any]:
    """Encode chart bundle as inline JSON or gzip-base64 envelope for `<script type='application/json'>`."""
    inner = {"d": bundle.get("d") or [], "s": bundle.get("s") or {}}
    raw_bytes = json.dumps(inner, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    use_gzip = force_gzip if force_gzip is not None else (len(raw_bytes) >= GZIP_THRESHOLD_BYTES)
    envelope: dict[str, Any] = {
        "schema_version": int(bundle.get("schema_version") or 1),
        "trade_date": bundle.get("trade_date"),
        "report_status": bundle.get("report_status") or "close",
        "max_bars": int(bundle.get("max_bars") or DEFAULT_CHART_MAX_BARS),
        "windows": list(bundle.get("windows") or CHART_WINDOWS),
        "ma_periods": list(bundle.get("ma_periods") or CHART_MA_PERIODS),
        "summary": dict(bundle.get("summary") or {}),
    }
    if use_gzip:
        gz = gzip.compress(raw_bytes, compresslevel=6)
        envelope["encoding"] = "gzip-base64"
        envelope["data"] = base64.b64encode(gz).decode("ascii")
    else:
        envelope["encoding"] = "json"
        envelope["data"] = inner
    return envelope


def render_stock_chart_drawer(
    stock_charts: Mapping[str, Any],
    *,
    force_gzip: bool | None = None,
) -> str:
    """Render the collapsible M4-4 K-line chart drawer and embedded chart payload script."""
    envelope = encode_chart_bundle_for_html(stock_charts, force_gzip=force_gzip)
    summary = envelope.get("summary") or {}
    avail = int(summary.get("available_stocks") or 0)
    ge120 = int(summary.get("ge_120_count") or 0)
    full_qfq = int(summary.get("full_qfq_count") or 0)
    data_script = (
        '<script type="application/json" id="stock-chart-payload">'
        + _safe_json_for_script(envelope)
        + "</script>"
    )
    return (
        '<aside class="kchart-drawer" id="stock-chart-drawer" hidden '
        'data-stock-code="" data-window="60" data-adjust="qfq" '
        'data-actual-bars="0" data-total-bars="0" data-history-insufficient="false" '
        'data-qfq-status="" data-ma60-valid-count="0" data-last-close="">'
        '<div class="kchart-head">'
        '<div class="kchart-title-wrap">'
        '<strong id="kchart-stock-name">请选择个股</strong>'
        '<span class="cap-code" id="kchart-stock-code"></span>'
        '<span class="kchart-stock-stats" id="kchart-stock-stats"></span>'
        '<span class="kchart-badges" id="kchart-badges"></span>'
        "</div>"
        '<div class="kchart-nav">'
        '<button type="button" class="kchart-btn" id="kchart-prev" title="上一只成分股">← 上一只</button>'
        '<button type="button" class="kchart-btn" id="kchart-next" title="下一只成分股">下一只 →</button>'
        '<button type="button" class="kchart-btn kchart-close" id="kchart-close" aria-label="关闭图表">✕ 关闭</button>'
        "</div>"
        "</div>"
        '<div class="kchart-toolbar">'
        '<div class="kchart-group" role="group" aria-label="周期切换">'
        '<button type="button" class="pill active" data-chart-window="60">60日</button>'
        '<button type="button" class="pill" data-chart-window="120">120日</button>'
        "</div>"
        '<div class="kchart-group" role="group" aria-label="复权切换">'
        '<button type="button" class="pill active" data-chart-adjust="qfq">前复权 QFQ</button>'
        '<button type="button" class="pill" data-chart-adjust="raw">不复权</button>'
        "</div>"
        '<div class="kchart-group kchart-ma-group" role="group" aria-label="均线开关">'
        '<button type="button" class="kchart-ma-btn active" data-chart-ma="5"><i style="background:#f59e0b"></i>MA5</button>'
        '<button type="button" class="kchart-ma-btn active" data-chart-ma="10"><i style="background:#2563eb"></i>MA10</button>'
        '<button type="button" class="kchart-ma-btn active" data-chart-ma="20"><i style="background:#9333ea"></i>MA20</button>'
        '<button type="button" class="kchart-ma-btn active" data-chart-ma="60"><i style="background:#0d9488"></i>MA60</button>'
        "</div>"
        f'<span class="sub kchart-coverage-hint">内置 {avail} 股日线 · ≥120日 {ge120} 股 · 全前复权 {full_qfq} 股</span>'
        "</div>"
        '<div class="kchart-readout" id="kchart-readout"></div>'
        '<div class="kchart-canvas-wrap">'
        '<canvas id="stock-chart-canvas" width="960" height="340"></canvas>'
        '<div class="kchart-empty" id="kchart-empty" hidden></div>'
        "</div>"
        '<div class="kchart-foot" id="kchart-foot"></div>'
        "</aside>"
        f"{data_script}"
    )


STOCK_CHART_CSS = """
.cap-leader-btn,.vp-stock-btn{border:0;background:transparent;padding:1px 4px;border-radius:4px;font:inherit;color:inherit;cursor:pointer;display:inline-flex;align-items:center;gap:4px;text-align:left}
.cap-leader-btn:hover,.vp-stock-btn:hover{background:#e2e8f0}
.vp-stock-btn{flex-direction:column;align-items:flex-start;gap:1px}
.vp-stock-btn b{font-weight:600;color:var(--ink)}
.vp-stock-btn small{color:var(--muted);font-size:12px}
.kchart-drawer{position:fixed;left:50%;bottom:14px;transform:translateX(-50%);width:min(1080px,calc(100vw - 24px));max-height:84vh;overflow:auto;background:#fff;border:1px solid #cbd5e1;border-top:3px solid #172033;border-radius:14px;box-shadow:0 18px 46px rgba(15,23,42,.22);padding:12px 16px 12px;z-index:960}
.kchart-drawer[hidden]{display:none}
.kchart-head{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px}
.kchart-title-wrap{display:flex;flex-wrap:wrap;align-items:baseline;gap:8px}
.kchart-title-wrap strong{font-size:16px}
.kchart-stock-stats{font-size:12px;color:#334155;font-variant-numeric:tabular-nums}
.kchart-badges{display:flex;flex-wrap:wrap;gap:5px;align-items:center}
.kchart-nav{display:flex;gap:6px;align-items:center}
.kchart-btn{border:1px solid var(--line);background:#fff;border-radius:7px;padding:4px 10px;font-size:12px;cursor:pointer;color:var(--ink)}
.kchart-btn:hover:not(:disabled){background:#f1f5f9}
.kchart-btn:disabled{opacity:.45;cursor:not-allowed}
.kchart-close{background:#f8fafc;font-weight:600}
.kchart-toolbar{display:flex;flex-wrap:wrap;align-items:center;gap:8px 12px;margin-bottom:8px}
.kchart-group{display:flex;flex-wrap:wrap;gap:5px;align-items:center}
.kchart-ma-btn{border:1px solid var(--line);background:#fff;border-radius:999px;padding:3px 9px;font-size:11px;cursor:pointer;color:#64748b;display:inline-flex;align-items:center;gap:4px}
.kchart-ma-btn i{display:inline-block;width:8px;height:3px;border-radius:2px}
.kchart-ma-btn.active{border-color:#94a3b8;color:#172033;background:#f8fafc;font-weight:600}
.kchart-coverage-hint{margin-left:auto}
.kchart-readout{display:flex;flex-wrap:wrap;gap:4px 12px;padding:5px 10px;background:#f8fafc;border:1px solid #eef0f5;border-radius:8px;font-size:12px;font-variant-numeric:tabular-nums;margin-bottom:8px;min-height:28px;align-items:center}
.kchart-canvas-wrap{position:relative;width:100%;height:340px;border:1px solid var(--line);border-radius:10px;background:#fff;overflow:hidden}
#stock-chart-canvas{display:block;width:100%;height:100%;cursor:crosshair}
.kchart-empty{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;background:#f8fafc;color:var(--muted);font-size:13px;padding:16px;text-align:center}
.kchart-empty[hidden]{display:none}
.kchart-foot{margin-top:6px;font-size:11px;color:var(--muted);display:flex;flex-wrap:wrap;justify-content:space-between;gap:6px}
@media(max-width:700px){.kchart-canvas-wrap{height:280px}.kchart-coverage-hint{margin-left:0}}
"""


STOCK_CHART_JS = """
(function(){
  const payloadEl = document.getElementById('stock-chart-payload');
  const drawer = document.getElementById('stock-chart-drawer');
  const capRoot = document.getElementById('sector-capital-monitor');
  const canvas = document.getElementById('stock-chart-canvas');
  if (!payloadEl || !drawer || !canvas) return;

  let ENVELOPE = null;
  try { ENVELOPE = JSON.parse(payloadEl.textContent || '{}'); } catch (e) { return; }

  let CAP_VIEWS = {};
  const capPayloadEl = document.getElementById('sector-capital-payload');
  if (capPayloadEl) {
    try { CAP_VIEWS = (JSON.parse(capPayloadEl.textContent || '{}')).views || {}; } catch (e) {}
  }

  let DECODED_PROMISE = null;
  const SERIES_CACHE = new Map();

  const MA_SPECS = [
    { period: 5, color: '#f59e0b', label: 'MA5' },
    { period: 10, color: '#2563eb', label: 'MA10' },
    { period: 20, color: '#9333ea', label: 'MA20' },
    { period: 60, color: '#0d9488', label: 'MA60' },
  ];
  const QS_META = {
    v:  { label: '前复权 · 已验证', cls: 'cap-tag-ok' },
    vx: { label: '前复权 · 含除权调整', cls: 'cap-tag-lead' },
    p:  { label: '部分前复权 · 缺失段回退不复权', cls: 'cap-tag-conflict' },
    m:  { label: '仅不复权（待补齐前复权）', cls: 'cap-tag-muted' },
    a:  { label: '复权校验异常（请核对）', cls: 'cap-tag-conflict' },
  };

  const state = {
    code: null,
    name: '',
    sectorKey: null,
    viewKey: null,
    windowDays: 60,
    adjust: 'qfq',
    maEnabled: { 5: true, 10: true, 20: true, 60: true },
    hoverIdx: null,
    siblingCodes: [],
    siblingNames: {},
    renderedBars: [],
    renderedMas: {},
    renderGeo: null,
    currentSeries: null,
  };

  async function loadChartData() {
    if (DECODED_PROMISE) return DECODED_PROMISE;
    DECODED_PROMISE = (async () => {
      if (ENVELOPE.encoding === 'json' && ENVELOPE.data && typeof ENVELOPE.data === 'object') {
        return ENVELOPE.data;
      }
      if (ENVELOPE.encoding === 'gzip-base64' && typeof ENVELOPE.data === 'string') {
        const binStr = atob(ENVELOPE.data);
        const bytes = new Uint8Array(binStr.length);
        for (let i = 0; i < binStr.length; i++) bytes[i] = binStr.charCodeAt(i);
        if (typeof DecompressionStream !== 'function') {
          throw new Error('当前浏览器不支持 DecompressionStream(gzip)，无法解压图表数据');
        }
        const ds = new DecompressionStream('gzip');
        const stream = new Blob([bytes]).stream().pipeThrough(ds);
        const text = await new Response(stream).text();
        return JSON.parse(text);
      }
      return { d: [], s: {} };
    })();
    return DECODED_PROMISE;
  }

  function decodeStockSeries(rawData, code) {
    if (SERIES_CACHE.has(code)) return SERIES_CACHE.get(code);
    const entry = (rawData.s || {})[code];
    if (!entry || !Array.isArray(entry.i) || !entry.i.length) return null;
    const dates = rawData.d || [];
    const n = entry.i.length;
    const qfqBars = new Array(n);
    const rawBars = new Array(n);
    const hasDiff = Array.isArray(entry.r) && entry.r.length === 4;
    const exSet = new Set(Array.isArray(entry.ex) ? entry.ex : []);
    const exDates = [];
    let dAcc = 0, cAcc = 0;
    for (let k = 0; k < n; k++) {
      dAcc += entry.i[k];
      const oi = cAcc + entry.o[k];
      const hi = oi + entry.h[k];
      const li = oi + entry.l[k];
      const ci = oi + entry.c[k];
      cAcc = ci;
      const day = dates[dAcc] || '';
      const isEx = exSet.has(dAcc);
      if (isEx && day) exDates.push(day);
      const vol = entry.v[k] || 0;
      const amtWan = entry.a[k] || 0;
      qfqBars[k] = {
        date: day, open: oi / 100, high: hi / 100, low: li / 100, close: ci / 100,
        volume: vol, amountWan: amtWan, isEx,
      };
      if (hasDiff) {
        const ro = (oi + entry.r[0][k]) / 100;
        const rh = (hi + entry.r[1][k]) / 100;
        const rl = (li + entry.r[2][k]) / 100;
        const rc = (ci + entry.r[3][k]) / 100;
        rawBars[k] = {
          date: day, open: ro, high: rh, low: rl, close: rc,
          volume: vol, amountWan: amtWan, isEx,
        };
      } else {
        rawBars[k] = qfqBars[k];
      }
    }
    const decoded = {
      qfq: qfqBars,
      raw: rawBars,
      qs: entry.qs || 'm',
      qc: typeof entry.qc === 'number' ? entry.qc : 0,
      exDates,
      err: entry.err || [],
      live: !!entry.live,
    };
    SERIES_CACHE.set(code, decoded);
    return decoded;
  }

  function computeMa(bars, period) {
    const out = new Array(bars.length).fill(null);
    let sum = 0;
    for (let i = 0; i < bars.length; i++) {
      sum += bars[i].close;
      if (i >= period) sum -= bars[i - period].close;
      if (i >= period - 1) out[i] = sum / period;
    }
    return out;
  }

  function escHtml(v) {
    return String(v == null ? '' : v)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  function fmtPrice(v) { return typeof v === 'number' && Number.isFinite(v) ? v.toFixed(2) : '—'; }
  function fmtVol(v) {
    if (typeof v !== 'number' || !Number.isFinite(v)) return '—';
    if (v >= 1e6) return (v / 1e4).toFixed(1) + '万手';
    if (v >= 1e4) return (v / 1e4).toFixed(2) + '万手';
    return Math.round(v) + '手';
  }
  function fmtAmtWan(v) {
    if (typeof v !== 'number' || !Number.isFinite(v)) return '—';
    if (v >= 1e4) return (v / 1e4).toFixed(2) + '亿';
    return Math.round(v) + '万';
  }
  function fmtNet(v) {
    if (typeof v !== 'number' || !Number.isFinite(v)) return '—';
    const sign = v > 0 ? '+' : '';
    if (Math.abs(v) >= 1e8) return sign + (v / 1e8).toFixed(2) + '亿';
    if (Math.abs(v) >= 1e4) return sign + (v / 1e4).toFixed(0) + '万';
    return sign + v.toFixed(0) + '元';
  }

  function findStockMeta(code, viewKey) {
    if (viewKey && CAP_VIEWS[viewKey] && CAP_VIEWS[viewKey].stocks && CAP_VIEWS[viewKey].stocks[code]) {
      return CAP_VIEWS[viewKey].stocks[code];
    }
    for (const k of Object.keys(CAP_VIEWS)) {
      if (CAP_VIEWS[k].stocks && CAP_VIEWS[k].stocks[code]) return CAP_VIEWS[k].stocks[code];
    }
    return null;
  }

  function collectSiblings(code, sectorKey, viewKey, sourceRow) {
    const codes = [];
    const names = {};
    if (sourceRow) {
      const tbody = sourceRow.closest('tbody');
      if (tbody) {
        tbody.querySelectorAll('tr.cap-stock-row, tr.vp-watch-row').forEach(tr => {
          const c = tr.dataset.stockCode;
          if (c) { codes.push(c); names[c] = tr.dataset.stockName || c; }
        });
      }
    }
    if (!codes.length && sectorKey && viewKey && CAP_VIEWS[viewKey]) {
      const members = (CAP_VIEWS[viewKey].sector_members || {})[sectorKey] || [];
      const smap = CAP_VIEWS[viewKey].stocks || {};
      members.forEach(c => { codes.push(c); names[c] = (smap[c] && smap[c].n) || c; });
    }
    if (!codes.length && code) {
      codes.push(code);
      names[code] = state.name || code;
    }
    state.siblingCodes = codes;
    state.siblingNames = names;
  }

  function updateNavButtons() {
    const idx = state.siblingCodes.indexOf(state.code);
    const prevBtn = document.getElementById('kchart-prev');
    const nextBtn = document.getElementById('kchart-next');
    if (prevBtn) prevBtn.disabled = idx <= 0;
    if (nextBtn) nextBtn.disabled = idx < 0 || idx >= state.siblingCodes.length - 1;
  }

  function updateReadout(barIdx) {
    const el = document.getElementById('kchart-readout');
    if (!el) return;
    const bars = state.renderedBars;
    if (!bars.length) { el.innerHTML = ''; return; }
    const idx = (barIdx != null && barIdx >= 0 && barIdx < bars.length) ? barIdx : (bars.length - 1);
    const b = bars[idx];
    const prevClose = idx > 0 ? bars[idx - 1].close : (state.prevBeforeSliceClose || null);
    let pctHtml = '';
    if (prevClose && prevClose > 0) {
      const pct = ((b.close - prevClose) / prevClose) * 100;
      const cls = pct > 0 ? 'up-txt' : (pct < 0 ? 'down-txt' : 'flat-txt');
      pctHtml = ' <b class="' + cls + '">' + (pct > 0 ? '+' : '') + pct.toFixed(2) + '%</b>';
    }
    const maParts = MA_SPECS.filter(s => state.maEnabled[s.period]).map(s => {
      const v = (state.renderedMas[s.period] || [])[idx];
      return '<span style="color:' + s.color + '">' + s.label + ' ' + fmtPrice(v) + '</span>';
    }).join(' ');
    const exTag = b.isEx ? ' <span class="cap-tag cap-tag-lead">除权日</span>' : '';
    el.innerHTML =
      '<span><b>' + escHtml(b.date) + '</b>' + exTag + '</span>' +
      '<span>开 ' + fmtPrice(b.open) + '</span>' +
      '<span>高 ' + fmtPrice(b.high) + '</span>' +
      '<span>低 ' + fmtPrice(b.low) + '</span>' +
      '<span>收 <b>' + fmtPrice(b.close) + '</b>' + pctHtml + '</span>' +
      '<span>量 ' + fmtVol(b.volume) + '</span>' +
      '<span>额 ' + fmtAmtWan(b.amountWan) + '</span>' +
      maParts;
  }

  function drawCanvas() {
    const emptyEl = document.getElementById('kchart-empty');
    const series = state.currentSeries;
    if (!series) {
      if (emptyEl) { emptyEl.textContent = '当前个股暂无本地日线历史数据。'; emptyEl.hidden = false; }
      return;
    }
    const allBars = state.adjust === 'raw' ? series.raw : series.qfq;
    const totalBars = allBars.length;
    const reqWindow = state.windowDays;
    const startIdx = Math.max(0, totalBars - reqWindow);
    const bars = allBars.slice(startIdx);
    const prevBeforeSliceClose = startIdx > 0 ? allBars[startIdx - 1].close : null;

    // Compute MAs on full history before slicing so MA60 has full warm-up
    const mas = {};
    let ma60Valid = 0;
    for (const spec of MA_SPECS) {
      const fullMa = computeMa(allBars, spec.period);
      const sliced = fullMa.slice(startIdx);
      mas[spec.period] = sliced;
      if (spec.period === 60) ma60Valid = sliced.filter(v => v != null).length;
    }

    state.renderedBars = bars;
    state.renderedMas = mas;
    state.prevBeforeSliceClose = prevBeforeSliceClose;

    const insufficient = bars.length < reqWindow;
    drawer.dataset.stockCode = state.code || '';
    drawer.dataset.window = String(reqWindow);
    drawer.dataset.adjust = state.adjust;
    drawer.dataset.actualBars = String(bars.length);
    drawer.dataset.totalBars = String(totalBars);
    drawer.dataset.historyInsufficient = insufficient ? 'true' : 'false';
    drawer.dataset.qfqStatus = series.qs;
    drawer.dataset.ma60ValidCount = String(ma60Valid);
    drawer.dataset.lastClose = bars.length ? bars[bars.length - 1].close.toFixed(2) : '';

    // Badges
    const badgesEl = document.getElementById('kchart-badges');
    if (badgesEl) {
      const qsInfo = QS_META[series.qs] || QS_META.m;
      const adjBadge = state.adjust === 'raw'
        ? '<span class="cap-tag cap-tag-muted">不复权视图</span>'
        : '<span class="cap-tag ' + qsInfo.cls + '">' + escHtml(qsInfo.label) + '</span>';
      const histBadge = insufficient
        ? '<span class="cap-tag cap-tag-conflict">实际 ' + bars.length + ' 日（请求 ' + reqWindow + ' 日 · 历史不足）</span>'
        : '<span class="cap-tag cap-tag-ok">展示 ' + bars.length + ' 日 / 库含 ' + totalBars + ' 日</span>';
      const liveBadge = series.live ? '<span class="cap-tag cap-tag-ferment">含盘中实时</span>' : '';
      badgesEl.innerHTML = histBadge + adjBadge + liveBadge;
    }

    // Footer audit details
    const footEl = document.getElementById('kchart-foot');
    if (footEl) {
      const exTxt = series.exDates.length
        ? ('窗口内检测除权日：' + series.exDates.join('、'))
        : '当前历史窗口内未检测除权跳变';
      const maNote = ma60Valid < bars.length
        ? ('MA60 有效 ' + ma60Valid + '/' + bars.length + ' 根（需180日历史补齐完整均线）')
        : ('MA5/10/20/60 均线完整（' + bars.length + '/' + bars.length + '）');
      const errTxt = series.err.length ? (' · 校验提示: ' + series.err.join('; ')) : '';
      footEl.innerHTML =
        '<span>' + escHtml(exTxt + ' · ' + maNote + errTxt) + '</span>' +
        '<span>红涨绿跌 · 历史不足时展示实际天数 · 按 Esc 关闭</span>';
    }

    if (!bars.length) {
      if (emptyEl) { emptyEl.textContent = '当前个股无有效日线数据。'; emptyEl.hidden = false; }
      return;
    }
    if (emptyEl) emptyEl.hidden = true;

    const wrap = canvas.parentElement;
    const cssW = Math.max(320, wrap ? wrap.clientWidth : 960);
    const cssH = Math.max(240, wrap ? wrap.clientHeight : 340);
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    canvas.width = Math.round(cssW * dpr);
    canvas.height = Math.round(cssH * dpr);

    const ctx = canvas.getContext('2d');
    if (!ctx) return;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, cssW, cssH);

    const padL = 56, padR = 14, padT = 12, padB = 24, gapY = 18;
    const plotW = cssW - padL - padR;
    const availH = cssH - padT - padB - gapY;
    const priceH = Math.round(availH * 0.72);
    const volTop = padT + priceH + gapY;
    const volH = availH - priceH;

    // Price range across candles + enabled MAs
    let pMin = Infinity, pMax = -Infinity;
    for (let i = 0; i < bars.length; i++) {
      if (bars[i].low < pMin) pMin = bars[i].low;
      if (bars[i].high > pMax) pMax = bars[i].high;
    }
    for (const spec of MA_SPECS) {
      if (!state.maEnabled[spec.period]) continue;
      for (const v of mas[spec.period]) {
        if (v != null) {
          if (v < pMin) pMin = v;
          if (v > pMax) pMax = v;
        }
      }
    }
    if (!Number.isFinite(pMin) || !Number.isFinite(pMax)) { pMin = 0; pMax = 10; }
    if (Math.abs(pMax - pMin) < 1e-6) { pMin *= 0.95; pMax *= 1.05; }
    const pPad = (pMax - pMin) * 0.06;
    pMin = Math.max(0, pMin - pPad);
    pMax = pMax + pPad;

    let vMax = 0;
    for (const b of bars) if (b.volume > vMax) vMax = b.volume;
    if (vMax <= 0) vMax = 1;

    const n = bars.length;
    const stepX = plotW / Math.max(n, 1);
    const candleW = Math.max(1.5, Math.min(10, stepX * 0.68));
    const xAt = idx => padL + (idx + 0.5) * stepX;
    const yPrice = p => padT + (pMax - p) / (pMax - pMin) * priceH;
    const yVol = v => volTop + volH - (v / vMax) * volH;

    state.renderGeo = { padL, padR, padT, priceH, volTop, volH, plotW, stepX, n, xAt, yPrice };

    // Gridlines & price Y labels
    ctx.strokeStyle = '#eef0f5';
    ctx.lineWidth = 1;
    ctx.fillStyle = '#6c7485';
    ctx.font = '11px -apple-system,BlinkMacSystemFont,sans-serif';
    ctx.textAlign = 'right';
    ctx.textBaseline = 'middle';
    const gridSteps = 4;
    for (let g = 0; g <= gridSteps; g++) {
      const y = padT + (priceH * g / gridSteps);
      const pv = pMax - (pMax - pMin) * (g / gridSteps);
      ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(cssW - padR, y); ctx.stroke();
      ctx.fillText(pv.toFixed(2), padL - 6, y);
    }

    // Volume top divider & label
    ctx.beginPath(); ctx.moveTo(padL, volTop); ctx.lineTo(cssW - padR, volTop); ctx.stroke();
    ctx.fillText(fmtVol(vMax), padL - 6, volTop + 6);
    ctx.fillText('0', padL - 6, volTop + volH);

    // Ex-rights vertical markers
    for (let i = 0; i < n; i++) {
      if (!bars[i].isEx) continue;
      const cx = xAt(i);
      ctx.save();
      ctx.strokeStyle = 'rgba(37,99,235,0.45)';
      ctx.setLineDash([3, 3]);
      ctx.beginPath(); ctx.moveTo(cx, padT); ctx.lineTo(cx, volTop + volH); ctx.stroke();
      ctx.fillStyle = '#2563eb';
      ctx.textAlign = 'center';
      ctx.fillText('除权', cx, padT + 7);
      ctx.restore();
    }

    // Candles & Volume bars
    for (let i = 0; i < n; i++) {
      const b = bars[i];
      const cx = xAt(i);
      const isUp = b.close >= b.open;
      const col = isUp ? '#d43d3d' : '#16865a';
      ctx.strokeStyle = col;
      ctx.fillStyle = col;
      ctx.lineWidth = 1;

      // Wick
      ctx.beginPath();
      ctx.moveTo(cx, yPrice(b.high));
      ctx.lineTo(cx, yPrice(b.low));
      ctx.stroke();

      // Body
      const yo = yPrice(b.open), yc = yPrice(b.close);
      const top = Math.min(yo, yc);
      const h = Math.max(1.2, Math.abs(yc - yo));
      ctx.fillRect(cx - candleW / 2, top, candleW, h);

      // Volume bar
      const vy = yVol(b.volume);
      const vh = Math.max(1, volTop + volH - vy);
      ctx.globalAlpha = 0.72;
      ctx.fillRect(cx - candleW / 2, vy, candleW, vh);
      ctx.globalAlpha = 1.0;
    }

    // MA lines
    for (const spec of MA_SPECS) {
      if (!state.maEnabled[spec.period]) continue;
      const arr = mas[spec.period];
      ctx.strokeStyle = spec.color;
      ctx.lineWidth = 1.35;
      ctx.beginPath();
      let started = false;
      for (let i = 0; i < n; i++) {
        const v = arr[i];
        if (v == null) { started = false; continue; }
        const x = xAt(i), y = yPrice(v);
        if (!started) { ctx.moveTo(x, y); started = true; }
        else { ctx.lineTo(x, y); }
      }
      ctx.stroke();
    }

    // X-axis date ticks
    ctx.fillStyle = '#6c7485';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    const tickCount = Math.min(6, n);
    const tickIndices = new Set();
    if (tickCount === 1) {
      tickIndices.add(0);
    } else {
      for (let t = 0; t < tickCount; t++) {
        tickIndices.add(Math.round(t * (n - 1) / (tickCount - 1)));
      }
    }
    tickIndices.forEach(idx => {
      const label = (bars[idx].date || '').slice(2);
      ctx.fillText(label, xAt(idx), volTop + volH + 6);
    });

    // Crosshair if hovering
    if (state.hoverIdx != null && state.hoverIdx >= 0 && state.hoverIdx < n) {
      const i = state.hoverIdx;
      const cx = xAt(i);
      const cy = yPrice(bars[i].close);
      ctx.save();
      ctx.strokeStyle = 'rgba(23,32,51,0.45)';
      ctx.lineWidth = 1;
      ctx.setLineDash([4, 3]);
      ctx.beginPath(); ctx.moveTo(cx, padT); ctx.lineTo(cx, volTop + volH); ctx.stroke();
      ctx.beginPath(); ctx.moveTo(padL, cy); ctx.lineTo(cssW - padR, cy); ctx.stroke();
      ctx.restore();
    }

    updateReadout(state.hoverIdx);
  }

  async function openStockChart(code, name, sectorKey, viewKey, sourceRow) {
    if (!code) return;
    state.code = code;
    state.hoverIdx = null;
    const meta = findStockMeta(code, viewKey);
    state.name = name || (meta && meta.n) || code;
    state.sectorKey = sectorKey || state.sectorKey;
    state.viewKey = viewKey || state.viewKey;
    collectSiblings(code, sectorKey, viewKey, sourceRow);

    const nameEl = document.getElementById('kchart-stock-name');
    const codeEl = document.getElementById('kchart-stock-code');
    const statsEl = document.getElementById('kchart-stock-stats');
    if (nameEl) nameEl.textContent = state.name;
    if (codeEl) codeEl.textContent = code + (meta && meta.b ? (' · ' + meta.b) : '');
    if (statsEl) {
      if (meta) {
        const parts = [];
        if (typeof meta.p === 'number') parts.push('当日 ' + (meta.p > 0 ? '+' : '') + meta.p.toFixed(2) + '%');
        if (typeof meta.m === 'number') parts.push('主力 ' + fmtNet(meta.m));
        if (typeof meta.tr === 'number') parts.push('换手 ' + meta.tr.toFixed(2) + '%');
        if (typeof meta.rs === 'number') parts.push('共振 ' + meta.rs.toFixed(1));
        statsEl.textContent = parts.join(' · ');
      } else {
        statsEl.textContent = '';
      }
    }

    drawer.hidden = false;
    updateNavButtons();

    const emptyEl = document.getElementById('kchart-empty');
    if (emptyEl) { emptyEl.textContent = '加载 K 线历史数据…'; emptyEl.hidden = false; }
    try {
      const rawData = await loadChartData();
      state.currentSeries = decodeStockSeries(rawData, code);
      drawCanvas();
    } catch (err) {
      if (emptyEl) { emptyEl.textContent = '图表加载失败：' + (err && err.message ? err.message : String(err)); emptyEl.hidden = false; }
    }
  }

  // 1. Listen to M4-3 constituent stock row selection event
  if (capRoot) {
    capRoot.addEventListener('sector-capital:stock-select', ev => {
      const d = ev.detail || {};
      const activeRow = capRoot.querySelector('tr.cap-stock-row.selected[data-stock-code="' + CSS.escape(d.stockCode || '') + '"]');
      openStockChart(d.stockCode, d.stockName, d.sectorKey, d.viewKey, activeRow);
    });

    // 2. Listen to clickable leader chips on sector cards
    capRoot.addEventListener('click', ev => {
      const leaderBtn = ev.target.closest('.cap-leader-btn[data-stock-code]');
      if (!leaderBtn) return;
      const card = leaderBtn.closest('.cap-card');
      openStockChart(
        leaderBtn.dataset.stockCode,
        leaderBtn.dataset.stockName,
        card ? card.dataset.sectorKey : null,
        card ? card.dataset.viewKey : null,
        null,
      );
    });
  }

  // 2b. Listen to clickable stock buttons in Volume-Price Watchlist table
  document.addEventListener('click', ev => {
    const vpBtn = ev.target.closest('.vp-stock-btn[data-stock-code]');
    if (!vpBtn) return;
    const row = vpBtn.closest('tr.vp-watch-row');
    openStockChart(
      vpBtn.dataset.stockCode,
      vpBtn.dataset.stockName,
      null,
      null,
      row,
    );
  });

  // 3. Window toggle (60日 / 120日)
  drawer.querySelectorAll('button[data-chart-window]').forEach(btn => {
    btn.addEventListener('click', () => {
      drawer.querySelectorAll('button[data-chart-window]').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      state.windowDays = parseInt(btn.dataset.chartWindow, 10) || 60;
      state.hoverIdx = null;
      drawCanvas();
    });
  });

  // 4. Adjustment toggle (QFQ / Raw)
  drawer.querySelectorAll('button[data-chart-adjust]').forEach(btn => {
    btn.addEventListener('click', () => {
      drawer.querySelectorAll('button[data-chart-adjust]').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      state.adjust = btn.dataset.chartAdjust === 'raw' ? 'raw' : 'qfq';
      drawCanvas();
    });
  });

  // 5. MA toggles
  drawer.querySelectorAll('button[data-chart-ma]').forEach(btn => {
    btn.addEventListener('click', () => {
      const p = parseInt(btn.dataset.chartMa, 10);
      if (!p) return;
      state.maEnabled[p] = !state.maEnabled[p];
      btn.classList.toggle('active', !!state.maEnabled[p]);
      drawCanvas();
    });
  });

  // 6. Prev / Next / Close / Escape
  const prevBtn = document.getElementById('kchart-prev');
  const nextBtn = document.getElementById('kchart-next');
  const closeBtn = document.getElementById('kchart-close');
  if (prevBtn) prevBtn.addEventListener('click', () => {
    const idx = state.siblingCodes.indexOf(state.code);
    if (idx > 0) {
      const nextCode = state.siblingCodes[idx - 1];
      openStockChart(nextCode, state.siblingNames[nextCode], state.sectorKey, state.viewKey, null);
    }
  });
  if (nextBtn) nextBtn.addEventListener('click', () => {
    const idx = state.siblingCodes.indexOf(state.code);
    if (idx >= 0 && idx < state.siblingCodes.length - 1) {
      const nextCode = state.siblingCodes[idx + 1];
      openStockChart(nextCode, state.siblingNames[nextCode], state.sectorKey, state.viewKey, null);
    }
  });
  if (closeBtn) closeBtn.addEventListener('click', () => { drawer.hidden = true; });
  document.addEventListener('keydown', ev => {
    if (ev.key === 'Escape' && !drawer.hidden) drawer.hidden = true;
  });

  // 7. Canvas crosshair hover
  canvas.addEventListener('mousemove', ev => {
    const geo = state.renderGeo;
    if (!geo || !geo.n) return;
    const rect = canvas.getBoundingClientRect();
    const x = ev.clientX - rect.left;
    const idx = Math.floor((x - geo.padL) / geo.stepX);
    if (idx >= 0 && idx < geo.n && idx !== state.hoverIdx) {
      state.hoverIdx = idx;
      drawCanvas();
    }
  });
  canvas.addEventListener('mouseleave', () => {
    if (state.hoverIdx != null) {
      state.hoverIdx = null;
      drawCanvas();
    }
  });
  window.addEventListener('resize', () => { if (!drawer.hidden) drawCanvas(); });
})();
"""
