"""Display-only stock flows from the same close quotes as industry capital."""
from __future__ import annotations

from datetime import date, time, timedelta
import json
import math
from typing import Any, Mapping, Sequence

from .members_sync import _infer_market
from .sector_capital import normalize_full_a_quotes
from .volume_price_resonance import _parse_dt, sha256_json

STOCK_CAPITAL_VERSION = "vp_stock_flow_v1"
_FIELDS = ("market", "close", "vol", "volume", "amount", "main_net_amount",
           "server_update_date", "server_update_time")


def _code(row):
    return str(row.get("code") or row.get("stock_code") or "").strip()


def _signature(row):
    return tuple(str(row.get(key)) for key in _FIELDS)


def quote_batch_digest(records: Sequence[Mapping[str, Any]]) -> str | None:
    # Preserve order: sector normalization takes the first quote per code.
    return sha256_json([(_code(row), *_signature(row)) for row in records]) if records else None


def stock_capital_digest(payload: Mapping[str, Any]) -> str:
    selected = [(r["stock_code"], r["stock_capital"]) for r in payload["items"] if r["selected"]]
    if "selected_items" in payload and selected != [
        (r["stock_code"], r["stock_capital"]) for r in payload["selected_items"]
    ]:
        raise ValueError("stock capital mismatch between audit and selected rows")
    return sha256_json({
        "version": payload["stock_capital_version"],
        "source": payload.get("source"),
        "trade_date": payload["trade_date"],
        "summary": payload["stock_capital_summary"],
        "items": sorted(selected, key=lambda pair: pair[0]),
    })


def set_stock_capital(payload, by_code):
    counts = dict.fromkeys(("positive", "negative", "flat", "unknown"), 0)
    for item in payload["items"]:
        if item["selected"]:
            flow = by_code[item["stock_code"]]
            item["stock_capital"] = flow
            counts[flow["status"]] += 1
    for item in payload.get("selected_items", ()):
        item["stock_capital"] = by_code[item["stock_code"]]
    total = sum(counts.values())
    payload["stock_capital_version"] = STOCK_CAPITAL_VERSION
    payload["stock_capital_summary"] = {
        **counts, "total": total,
        "triple_rate_pct": 100 * counts["positive"] / total if total else None,
    }
    payload["stock_capital_digest"] = stock_capital_digest(payload)


def _unknown(reason, batch_digest=None):
    return dict(status="unknown", reason=reason, main_net_amount_yuan=None,
                amount_yuan=None, ratio_pct=None, market=None, server_update_date=None,
                server_update_time=None, batch_digest=batch_digest)


def mark_unavailable(payload, reason):
    set_stock_capital(payload, {r["stock_code"]: _unknown(reason)
                                for r in payload["items"] if r["selected"]})


def _observe(row, target, digest, known_at):
    code = _code(row)
    # A bad denominator alone must not erase a signed flow. Keep suspension
    # checks based on price and volume, without changing sector aggregation.
    try:
        amount = float(row.get("amount"))
    except (ValueError, TypeError, OverflowError):
        amount = None
    if not amount or amount <= 0 or not math.isfinite(amount) or isinstance(row.get("amount"), bool):
        amount = None
    quotes, _, _ = normalize_full_a_quotes([dict(row, amount=amount)], trade_date=target)
    quote = quotes[code]
    flow = _unknown(None, digest)
    flow.update(market=quote.market,
                server_update_date=quote.server_update_date.isoformat() if quote.server_update_date else None,
                server_update_time=quote.server_update_time)
    try:
        tick = time.fromisoformat(quote.server_update_time or "")
    except ValueError:
        tick = None
    expected_market = _infer_market(code)
    if str(row.get("market")) not in (str(expected_market), f"{expected_market}.0"):
        flow["reason"] = "market_mismatch"
    elif quote.server_update_date != target:
        flow["reason"] = "date_mismatch"
    elif (not tick or tick.tzinfo or tick < time(15)
          or (known_at and (target, tick) > (known_at.date(), known_at.time()))):
        flow["reason"] = "invalid_close_time"
    elif not quote.capital_available or isinstance(row.get("main_net_amount"), bool):
        flow["reason"] = quote.capital_unavailable_reason or "missing_field"
    else:
        net = quote.main_net_amount
        ratio = net / amount * 100 if amount else None
        flow.update(status="positive" if net > 0 else "negative" if net < 0 else "flat",
                    main_net_amount_yuan=net, amount_yuan=amount,
                    ratio_pct=ratio if ratio is not None and math.isfinite(ratio) else None)
    return flow


def attach_stock_capital(payload, records, batch_digest):
    if not records or not batch_digest:
        return mark_unavailable(payload, "missing_batch")
    if quote_batch_digest(records) != batch_digest:
        return mark_unavailable(payload, "batch_mismatch")
    target = date.fromisoformat(payload["trade_date"])
    known_at = _parse_dt((payload.get("batch") or {}).get("known_at"))
    selected = {r["stock_code"] for r in payload["items"] if r["selected"]}
    by_code = {code: _unknown("missing_quote", batch_digest) for code in selected}
    seen = {}
    for row in records:
        code = _code(row)
        if code not in selected:
            continue
        if code in seen:
            if seen[code] != _signature(row):
                by_code[code] = _unknown("duplicate_conflict", batch_digest)
            continue
        seen[code] = _signature(row)
        try:
            by_code[code] = _observe(row, target, batch_digest, known_at)
        except (ValueError, TypeError, OverflowError, KeyError):
            by_code[code] = _unknown("invalid_quote", batch_digest)
    set_stock_capital(payload, by_code)


def attach_close_observations(payload, context, industry_rows):
    """Check the actual DB rows used by the ranker against the successful write."""
    try:
        captured = _parse_dt(context.get("quote_captured_at"))
        known_at = _parse_dt((payload.get("batch") or {}).get("known_at"))
        if not captured or (known_at and captured > known_at) or not industry_rows or any(
            _parse_dt(row.get("fetched_at")) != captured for row in industry_rows
        ):
            return mark_unavailable(payload, "unverified_batch")
        attach_stock_capital(payload, context.get("close_quotes"), context.get("quote_batch_digest"))
    except Exception as exc:
        mark_unavailable(payload, f"observation_error:{type(exc).__name__}")


def _confirmed_snapshot(db_path, source, rule_version, as_of):
    """Read the most recent published close only. Never join by stock code alone."""
    import duckdb
    from .volume_price_resonance_tracking import restore_stock_capital, _table_exists

    with duckdb.connect(str(db_path), read_only=True) as db:
        if not _table_exists(db, "vp_stock_capital_observation"):
            return None
        run = db.execute(
            """SELECT trade_date, run_id, selected_count, payload_summary,
                      known_at, members_available_at, capital_available_at, role_available_at
               FROM vp_resonance_run
               WHERE source=? AND rule_version=? AND status='published' AND trade_date < ?
               ORDER BY trade_date DESC LIMIT 1""", [source, rule_version, as_of],
        ).fetchone()
        if not run:
            return None
        day, run_id, count, summary_json, *times = run
        summary = json.loads(summary_json or "{}")
        cursor = db.execute(
            """SELECT stock_code, stock_name, new_rank, orig_rank, pattern_key, pattern_label,
                      orig_score, sector_id, sector_name, main_net_amount_wan, capital_coverage,
                      role_label, reason, selected FROM vp_resonance_item
               WHERE source=? AND rule_version=? AND trade_date=? AND run_id=? AND selected
               ORDER BY orig_rank""", [source, rule_version, day, run_id],
        )
        keys = [col[0] for col in cursor.description]
        items = [dict(zip(keys, row)) for row in cursor.fetchall()]
        if len(items) != count:
            return None
        fields = ("known_at", "members_available_at", "capital_available_at", "role_available_at")
        batch = {key: _parse_dt(ts).isoformat() if ts else None for key, ts in zip(fields, times)}
        snapshot = dict(source=source, rule_version=rule_version, trade_date=day.isoformat(),
                        counts=summary.get("counts"), batch=batch, items=items, selected_items=items)
        if not restore_stock_capital(db, snapshot):
            return None
        snapshot.pop("items")
        return snapshot


def attach_stock_flow_review(payload, db_path, calendar):
    """Keep optional research failures isolated from the original selection and review."""
    if not db_path or not db_path.is_file():
        return
    as_of = date.fromisoformat(payload["trade_date"])
    source, rule = payload["source"], payload["rule_version"]
    if payload["report_status"] != "close":
        try:
            payload["confirmed_stock_capital"] = _confirmed_snapshot(db_path, source, rule, as_of)
        except Exception as exc:
            payload["stock_capital_review_error"] = type(exc).__name__
        # A replay during market hours must not see that day's close outcomes.
        as_of = max((d for d in (calendar or ()) if d < as_of), default=as_of - timedelta(days=1))
    try:
        from .vp_stock_flow_stats import build_stock_flow_stats

        payload["stock_flow_stats"] = build_stock_flow_stats(
            db_path, source=source, rule_version=rule, as_of=as_of, calendar=calendar,
        )
    except Exception as exc:
        payload["stock_flow_stats"] = dict(status="unavailable", as_of=as_of.isoformat(),
                                           reason=f"个股资金统计暂不可用（{type(exc).__name__}）")
