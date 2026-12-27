"""DuckDB persistence, publication state machine, restart recovery & P2 forward review
for Volume-Price x Sector-Capital Resonance parallel tracking.

State machine per day_key = (source, trade_date, rule_version):
- Serial handling in independent DuckDB transactions (failure degrades without breaking report).
- At most one active 'staged' and at most one 'published' row per day_key.
- Lifecycle: staged -> published (only after _publish_bundle succeeds and all file/metadata/content
  digests match).
- Restart / pre-stage reconciliation for an existing 'staged' row:
  * All published metadata + run_id + content_digest + HTML/selection sha256 match -> confirm once
    to 'published'.
  * Provably unpublished (never bound, no files on disk, or intact older/different published bundle)
    -> mark 'failed', allowing a fresh run to stage and compete for first confirmation.
  * Unverifiable / incomplete evidence -> passively keep unconfirmed on startup; on new staging
    attempt permanently mark 'isolated' (never enters stats), allowing new run to compete.
- Once a 'published' row exists for day_key:
  * Same business content_digest -> idempotent reuse ('reused_published'), no new row.
  * Different business content_digest -> independent 'conflict' row; original 'published' unchanged.
- Only 'published' rows ever enter P2 forward outcomes and statistical review.
"""

from __future__ import annotations

import copy
from datetime import date, datetime
import copy
import hashlib
import json
from pathlib import Path
from typing import Any, Mapping, Sequence
import uuid

from .breadth import StockDailyBar
from .calendar import SHANGHAI
from .volume_price_payoff import simulate_trade
from .volume_price_resonance import (
    VP_RESONANCE_BOOTSTRAP_RESAMPLES,
    VP_RESONANCE_BOOTSTRAP_SEED,
    VP_RESONANCE_COST_BPS_GRID,
    VP_RESONANCE_HORIZONS,
    VP_RESONANCE_MIN_RESONANCE_LOSSES,
    VP_RESONANCE_MIN_RESONANCE_TRADES,
    VP_RESONANCE_MIN_RESONANCE_WINS,
    VP_RESONANCE_MIN_SIGNAL_DAYS,
    VP_RESONANCE_MIN_VALID_RESAMPLE_RATIO,
    VP_RESONANCE_RULE_VERSION,
    VP_RESONANCE_SIM_VERSION,
    canonical_json,
    classify_simulated_trade,
    evaluate_resonance_review_from_records,
)


_VP_RESONANCE_DDL = """
CREATE TABLE IF NOT EXISTS vp_resonance_run (
    source VARCHAR NOT NULL,
    trade_date DATE NOT NULL,
    rule_version VARCHAR NOT NULL,
    run_id VARCHAR NOT NULL,
    status VARCHAR NOT NULL,
    watch_fingerprint VARCHAR NOT NULL,
    content_digest VARCHAR NOT NULL,
    members_digest VARCHAR,
    capital_digest VARCHAR,
    role_digest VARCHAR,
    known_at TIMESTAMPTZ NOT NULL,
    members_available_at TIMESTAMPTZ,
    capital_available_at TIMESTAMPTZ,
    role_available_at TIMESTAMPTZ,
    runner_batch_path VARCHAR,
    orig_count INTEGER NOT NULL,
    selected_count INTEGER NOT NULL,
    rejected_count INTEGER NOT NULL,
    unknown_count INTEGER NOT NULL,
    is_empty_baseline BOOLEAN NOT NULL DEFAULT FALSE,
    report_sha256 VARCHAR,
    selection_sha256 VARCHAR,
    status_reason VARCHAR,
    payload_summary JSON,
    created_at TIMESTAMPTZ NOT NULL,
    published_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY(source, trade_date, rule_version, run_id)
);
CREATE INDEX IF NOT EXISTS vp_resonance_run_day_status_idx
    ON vp_resonance_run(source, rule_version, trade_date, status);

CREATE TABLE IF NOT EXISTS vp_resonance_item (
    source VARCHAR NOT NULL,
    trade_date DATE NOT NULL,
    rule_version VARCHAR NOT NULL,
    run_id VARCHAR NOT NULL,
    stock_code VARCHAR NOT NULL,
    stock_name VARCHAR,
    orig_rank INTEGER NOT NULL,
    new_rank INTEGER,
    selected BOOLEAN NOT NULL,
    decision VARCHAR NOT NULL,
    reason_code VARCHAR NOT NULL,
    reason VARCHAR,
    pattern_key VARCHAR,
    pattern_label VARCHAR,
    orig_score DOUBLE,
    sector_id VARCHAR,
    sector_name VARCHAR,
    main_net_amount_yuan DOUBLE,
    main_net_amount_wan DOUBLE,
    capital_coverage DOUBLE,
    role VARCHAR,
    role_label VARCHAR,
    raw_item JSON,
    raw_capital JSON,
    raw_role JSON,
    PRIMARY KEY(source, trade_date, rule_version, run_id, stock_code)
);
CREATE INDEX IF NOT EXISTS vp_resonance_item_run_idx
    ON vp_resonance_item(source, trade_date, rule_version, run_id);

CREATE TABLE IF NOT EXISTS vp_stock_capital_observation (
    source VARCHAR NOT NULL,
    trade_date DATE NOT NULL,
    rule_version VARCHAR NOT NULL,
    run_id VARCHAR NOT NULL,
    stock_code VARCHAR NOT NULL,
    observation_version VARCHAR NOT NULL,
    stock_name VARCHAR,
    observation_digest VARCHAR NOT NULL,
    batch_digest VARCHAR,
    resonance_status VARCHAR NOT NULL,
    reason VARCHAR,
    main_net_amount_yuan DOUBLE,
    amount_yuan DOUBLE,
    ratio_pct DOUBLE,
    market INTEGER,
    server_update_date VARCHAR,
    server_update_time VARCHAR,
    raw_observation JSON,
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY(source, trade_date, rule_version, run_id, stock_code, observation_version)
);
CREATE INDEX IF NOT EXISTS vp_stock_capital_observation_run_idx
    ON vp_stock_capital_observation(source, trade_date, rule_version, run_id);

CREATE TABLE IF NOT EXISTS vp_resonance_outcome (
    source VARCHAR NOT NULL,
    trade_date DATE NOT NULL,
    rule_version VARCHAR NOT NULL,
    run_id VARCHAR NOT NULL,
    stock_code VARCHAR NOT NULL,
    hold_days INTEGER NOT NULL,
    sim_version VARCHAR NOT NULL,
    selected BOOLEAN NOT NULL,
    orig_rank INTEGER NOT NULL,
    new_rank INTEGER,
    is_final BOOLEAN NOT NULL,
    outcome_state VARCHAR NOT NULL,
    entry_date DATE,
    entry_status VARCHAR NOT NULL,
    entry_price_eff DOUBLE,
    entry_price_raw DOUBLE,
    exit_date DATE,
    exit_price_eff DOUBLE,
    exit_price_raw DOUBLE,
    exit_reason VARCHAR,
    hold_days_actual INTEGER,
    delayed_exit_days INTEGER NOT NULL DEFAULT 0,
    is_open_at_end BOOLEAN NOT NULL DEFAULT FALSE,
    unrealized_return DOUBLE,
    data_missing_flag BOOLEAN NOT NULL DEFAULT FALSE,
    continuity_ok BOOLEAN NOT NULL DEFAULT TRUE,
    gross_return DOUBLE,
    net_return_0bps DOUBLE,
    net_return_20bps DOUBLE,
    net_return_40bps DOUBLE,
    mfe DOUBLE,
    mae DOUBLE,
    as_of_date DATE NOT NULL,
    computed_at TIMESTAMPTZ NOT NULL,
    frozen_at TIMESTAMPTZ,
    details JSON,
    PRIMARY KEY(source, trade_date, rule_version, run_id, stock_code, hold_days, sim_version)
);
CREATE INDEX IF NOT EXISTS vp_resonance_outcome_day_idx
    ON vp_resonance_outcome(source, rule_version, hold_days, sim_version, trade_date);

CREATE TABLE IF NOT EXISTS vp_resonance_exclusion_log (
    source VARCHAR NOT NULL,
    trade_date DATE NOT NULL,
    rule_version VARCHAR NOT NULL,
    exclusion_category VARCHAR NOT NULL,
    reasons JSON NOT NULL,
    known_at TIMESTAMPTZ NOT NULL,
    runner_batch_path VARCHAR,
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY(source, trade_date, rule_version)
);
"""


class StockCapitalObservationWriteError(RuntimeError):
    """Raised when the optional stock-capital snapshot cannot be frozen."""


def _now_shanghai(value: datetime | None = None) -> datetime:
    dt = value or datetime.now(SHANGHAI)
    return dt.replace(tzinfo=SHANGHAI) if dt.tzinfo is None else dt.astimezone(SHANGHAI)


def _parse_iso_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return _now_shanghai(value)
    if isinstance(value, str) and value.strip():
        try:
            return _now_shanghai(datetime.fromisoformat(value.strip()))
        except ValueError:
            return None
    return None


def _parse_date_val(value: Any) -> date:
    if isinstance(value, datetime):
        return value.astimezone(SHANGHAI).date() if value.tzinfo else value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _file_sha256(path: Path) -> str | None:
    try:
        if not path.is_file():
            return None
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _read_json_file(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None
    return data if isinstance(data, dict) else None


def ensure_vp_resonance_tables(db: Any) -> None:
    db.execute(_VP_RESONANCE_DDL)


def _verified_stock_capital(db, key, summary, selected_count):
    """Recompute the digest from persisted values, including the empty-board case."""
    from .vp_stock_flow import STOCK_CAPITAL_VERSION, set_stock_capital

    if summary.get("stock_capital_version") != STOCK_CAPITAL_VERSION:
        return None
    digest = summary.get("stock_capital_digest")
    if not digest:
        return None
    cursor = db.execute(
        """SELECT stock_code, resonance_status AS status, reason, main_net_amount_yuan,
                  amount_yuan, ratio_pct, market, server_update_date, server_update_time,
                  batch_digest, observation_digest
           FROM vp_stock_capital_observation
           WHERE source=? AND trade_date=? AND rule_version=? AND run_id=? AND observation_version=?
           ORDER BY stock_code""",
        [*key, STOCK_CAPITAL_VERSION],
    )
    fields = [col[0] for col in cursor.description[1:-1]]
    rows = cursor.fetchall()
    if len(rows) != selected_count or any(row[-1] != digest for row in rows):
        return None
    by_code = {row[0]: dict(zip(fields, row[1:-1])) for row in rows}
    snapshot = dict(source=key[0], trade_date=key[1].isoformat(),
                    items=[dict(stock_code=code, selected=True) for code in by_code])
    try:
        set_stock_capital(snapshot, by_code)
    except (KeyError, TypeError, ValueError):
        return None
    return by_code if snapshot["stock_capital_digest"] == digest else None


def restore_stock_capital(db: Any, payload: Mapping[str, Any]) -> bool:
    """Use only the verified, first published observation on reruns and intraday."""
    from .vp_stock_flow import set_stock_capital

    if not isinstance(payload, dict) or not _table_exists(db, "vp_stock_capital_observation"):
        return False
    key = [payload["source"], _parse_date_val(payload["trade_date"]), payload["rule_version"]]
    published = db.execute(
        """SELECT run_id, payload_summary, selected_count FROM vp_resonance_run
           WHERE source=? AND trade_date=? AND rule_version=? AND status='published'
           ORDER BY published_at ASC LIMIT 1""", key,
    ).fetchone()
    if not published:
        return False
    run_id, summary, count = published
    by_code = _verified_stock_capital(db, [*key, run_id], json.loads(summary or "{}"), count)
    if by_code is None or set(by_code) != {r["stock_code"] for r in payload["items"] if r["selected"]}:
        return False
    set_stock_capital(payload, by_code)
    payload["stock_capital_restored"] = True
    return True


def _table_exists(db: Any, table_name: str) -> bool:
    row = db.execute(
        "SELECT 1 FROM information_schema.tables WHERE table_schema='main' AND table_name=?",
        [table_name],
    ).fetchone()
    return row is not None


def _inspect_published_evidence(
    output: Path | None,
    metadata_path: Path | None,
    *,
    selection_path: Path | None = None,
    metadata_override: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify published HTML + metadata + selection.json files on disk."""
    out_exists = bool(output is not None and output.is_file())
    meta_exists = bool(metadata_path is not None and metadata_path.is_file())

    if metadata_override is None and not out_exists and not meta_exists:
        return {"state": "absent"}

    meta: dict[str, Any] | None
    if metadata_override is not None:
        meta = dict(metadata_override)
    elif metadata_path is not None:
        meta = _read_json_file(metadata_path)
    else:
        meta = None

    if not meta or not out_exists:
        return {"state": "incomplete", "reason": "missing_metadata_or_html"}

    expected_report_sha = meta.get("report_sha256")
    actual_report_sha = _file_sha256(output) if output is not None else None
    if not expected_report_sha or actual_report_sha != expected_report_sha:
        return {"state": "incomplete", "reason": "report_sha256_mismatch", "metadata": meta}

    resolved_sel_path = selection_path
    if resolved_sel_path is None and meta.get("selection_path"):
        resolved_sel_path = Path(str(meta["selection_path"]))
    expected_sel_sha = meta.get("selection_sha256")
    actual_sel_sha = _file_sha256(resolved_sel_path) if resolved_sel_path is not None else None
    if not expected_sel_sha or actual_sel_sha != expected_sel_sha:
        return {"state": "incomplete", "reason": "selection_sha256_mismatch", "metadata": meta}

    sel_payload = _read_json_file(resolved_sel_path) if resolved_sel_path is not None else None
    if not sel_payload:
        return {"state": "incomplete", "reason": "selection_json_unreadable", "metadata": meta}

    vpr = sel_payload.get("volume_price_resonance")
    sel_content_digest = (
        str(vpr.get("content_digest"))
        if isinstance(vpr, Mapping) and vpr.get("content_digest")
        else None
    )
    sel_stock_capital_digest = (
        str(vpr.get("stock_capital_digest"))
        if isinstance(vpr, Mapping) and vpr.get("stock_capital_digest")
        else None
    )
    if sel_stock_capital_digest is not None:
        try:
            from .vp_stock_flow import stock_capital_digest

            computed_stock_capital_digest = stock_capital_digest(vpr)
        except (KeyError, TypeError, ValueError):
            return {"state": "incomplete", "reason": "stock_capital_payload_invalid", "metadata": meta}
        if computed_stock_capital_digest != sel_stock_capital_digest:
            return {"state": "incomplete", "reason": "stock_capital_digest_mismatch", "metadata": meta}
    summary = meta.get("vp_resonance_summary")
    meta_stock_capital_digest = (
        str(summary.get("stock_capital_digest"))
        if isinstance(summary, Mapping) and summary.get("stock_capital_digest")
        else None
    )

    return {
        "state": "valid",
        "metadata": meta,
        "report_sha256": actual_report_sha,
        "selection_sha256": actual_sel_sha,
        "selection_content_digest": sel_content_digest,
        "selection_stock_capital_digest": sel_stock_capital_digest,
        "stock_capital_all_unknown": bool(sel_stock_capital_digest) and all(
            row["stock_capital"].get("status") == "unknown" for row in vpr["items"] if row["selected"]
        ),
        "metadata_stock_capital_digest": meta_stock_capital_digest,
    }


def _stock_capital_evidence_matches(
    db: Any,
    *,
    source: str,
    trade_date: date,
    rule_version: str,
    run_id: str,
    evidence: Mapping[str, Any],
    tracking: Mapping[str, Any],
) -> bool:
    key = [source, trade_date, rule_version, run_id]
    run = db.execute(
        """SELECT payload_summary, selected_count FROM vp_resonance_run
           WHERE source=? AND trade_date=? AND rule_version=? AND run_id=?""", key,
    ).fetchone()
    if not run:
        return False
    summary = json.loads(run[0] or "{}")
    digest = summary.get("stock_capital_digest")
    selection_digest = evidence.get("selection_stock_capital_digest")
    if selection_digest != evidence.get("metadata_stock_capital_digest"):
        return False
    if not digest:
        # Legacy runs have no digest. Observation write failures display only unknowns.
        return selection_digest is None or (
            tracking.get("stock_capital_status") == "unavailable"
            and evidence.get("stock_capital_all_unknown")
        )
    return (
        selection_digest == digest
        and tracking.get("stock_capital_digest") == digest
        and _verified_stock_capital(db, key, summary, run[1]) is not None
    )


def _reconcile_staged_row_in_tx(
    db: Any,
    staged_row: Mapping[str, Any],
    *,
    evidence: Mapping[str, Any],
    isolate_unprovable: bool,
    now_dt: datetime,
) -> str:
    """Reconcile a single 'staged' row inside an already-open transaction."""
    source = str(staged_row["source"])
    trade_date = _parse_date_val(staged_row["trade_date"])
    rule_version = str(staged_row["rule_version"])
    run_id = str(staged_row["run_id"])
    content_digest = str(staged_row["content_digest"])
    staged_report_sha = staged_row.get("report_sha256")
    staged_sel_sha = staged_row.get("selection_sha256")

    # Already has a published row for day_key? Then old staged can never be published.
    existing_pub = db.execute(
        """SELECT run_id FROM vp_resonance_run
           WHERE source=? AND trade_date=? AND rule_version=? AND status='published'
           LIMIT 1""",
        [source, trade_date, rule_version],
    ).fetchone()
    if existing_pub is not None:
        db.execute(
            """UPDATE vp_resonance_run
               SET status='isolated', status_reason='superseded_by_existing_published', updated_at=?
               WHERE source=? AND trade_date=? AND rule_version=? AND run_id=? AND status='staged'""",
            [now_dt, source, trade_date, rule_version, run_id],
        )
        return "isolated"

    ev_state = str(evidence.get("state") or "incomplete")

    # 1. Can we PROVE this staged row was actually published?
    if ev_state == "valid":
        meta = evidence["metadata"]
        track = meta.get("vp_resonance_tracking")
        if (
            isinstance(track, Mapping)
            and track.get("run_id") == run_id
            and track.get("source") == source
            and track.get("trade_date") == trade_date.isoformat()
            and track.get("rule_version") == rule_version
            and track.get("content_digest") == content_digest
            and meta.get("target_date") == trade_date.isoformat()
            and meta.get("report_status") == "close"
            and staged_report_sha is not None
            and staged_sel_sha is not None
            and evidence.get("report_sha256") == staged_report_sha
            and evidence.get("selection_sha256") == staged_sel_sha
            and evidence.get("selection_content_digest") == content_digest
            and _stock_capital_evidence_matches(
                db,
                source=source,
                trade_date=trade_date,
                rule_version=rule_version,
                run_id=run_id,
                evidence=evidence,
                tracking=track,
            )
        ):
            db.execute(
                """UPDATE vp_resonance_run
                   SET status='published', published_at=?, updated_at=?, status_reason='confirmed_on_restart'
                   WHERE source=? AND trade_date=? AND rule_version=? AND run_id=? AND status='staged'""",
                [now_dt, now_dt, source, trade_date, rule_version, run_id],
            )
            db.execute(
                """DELETE FROM vp_resonance_exclusion_log
                   WHERE source=? AND trade_date=? AND rule_version=?""",
                [source, trade_date, rule_version],
            )
            return "confirmed"

    # 2. Can we PROVE this staged row was DEFINITELY NOT published?
    provably_unpublished = False
    if staged_report_sha is None or staged_sel_sha is None:
        provably_unpublished = True
    elif ev_state == "absent":
        provably_unpublished = True
    elif ev_state == "valid":
        meta = evidence["metadata"]
        track = meta.get("vp_resonance_tracking") or {}
        if (
            meta.get("target_date") != trade_date.isoformat()
            or meta.get("report_status") != "close"
            or (
                evidence.get("report_sha256") != staged_report_sha
                and track.get("run_id") != run_id
            )
        ):
            provably_unpublished = True

    if provably_unpublished:
        db.execute(
            """UPDATE vp_resonance_run
               SET status='failed', status_reason='provably_unpublished', updated_at=?
               WHERE source=? AND trade_date=? AND rule_version=? AND run_id=? AND status='staged'""",
            [now_dt, source, trade_date, rule_version, run_id],
        )
        return "failed"

    # 3. Cannot prove either way: isolate permanently when requested (e.g., before new staging),
    # or leave unconfirmed on passive startup check (never enters formal statistics).
    if isolate_unprovable:
        db.execute(
            """UPDATE vp_resonance_run
               SET status='isolated', status_reason='unverifiable_evidence_isolated', updated_at=?
               WHERE source=? AND trade_date=? AND rule_version=? AND run_id=? AND status='staged'""",
            [now_dt, source, trade_date, rule_version, run_id],
        )
        return "isolated"
    return "kept_staged_unverified"


def reconcile_resonance_on_startup(
    db_path: Path | str | None,
    *,
    output: Path | None,
    metadata_path: Path | None,
    selection_path: Path | None = None,
    previous_metadata: Mapping[str, Any] | None = None,
    isolate_unprovable: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Check any leftover 'staged' runs against published files on disk at startup."""
    if not db_path:
        return {"checked": 0, "confirmed": 0, "failed": 0, "isolated": 0, "kept_staged_unverified": 0}
    p = Path(db_path)
    if not p.is_file():
        return {"checked": 0, "confirmed": 0, "failed": 0, "isolated": 0, "kept_staged_unverified": 0}

    import duckdb

    now_dt = _now_shanghai(now)
    evidence = _inspect_published_evidence(
        output,
        metadata_path,
        selection_path=selection_path,
        metadata_override=previous_metadata,
    )

    counts = {"checked": 0, "confirmed": 0, "failed": 0, "isolated": 0, "kept_staged_unverified": 0}
    with duckdb.connect(str(p)) as db:
        if not _table_exists(db, "vp_resonance_run"):
            return counts
        staged_rows = db.execute(
            """SELECT source, trade_date, rule_version, run_id, content_digest,
                      report_sha256, selection_sha256
               FROM vp_resonance_run
               WHERE status='staged'
               ORDER BY trade_date ASC, created_at ASC"""
        ).fetchall()
        if not staged_rows:
            return counts

        db.begin()
        try:
            for row in staged_rows:
                staged_dict = {
                    "source": row[0],
                    "trade_date": row[1],
                    "rule_version": row[2],
                    "run_id": row[3],
                    "content_digest": row[4],
                    "report_sha256": row[5],
                    "selection_sha256": row[6],
                }
                counts["checked"] += 1
                action = _reconcile_staged_row_in_tx(
                    db,
                    staged_dict,
                    evidence=evidence,
                    isolate_unprovable=isolate_unprovable,
                    now_dt=now_dt,
                )
                counts[action] = counts.get(action, 0) + 1
            db.commit()
        except Exception:
            db.rollback()
            raise
    return counts


def _insert_run_and_items_in_tx(
    db: Any,
    resonance_payload: Mapping[str, Any],
    *,
    run_id: str,
    status: str,
    status_reason: str | None,
    now_dt: datetime,
) -> None:
    source = str(resonance_payload["source"])
    trade_date = _parse_date_val(resonance_payload["trade_date"])
    rule_version = str(resonance_payload["rule_version"])
    batch = resonance_payload.get("batch") or {}
    counts = resonance_payload.get("counts") or {}

    known_dt = _parse_iso_dt(batch.get("known_at")) or now_dt
    mem_avail = _parse_iso_dt(batch.get("members_available_at"))
    cap_avail = _parse_iso_dt(batch.get("capital_available_at"))
    role_avail = _parse_iso_dt(batch.get("role_available_at"))

    summary_json = canonical_json(
        {
            "status": resonance_payload.get("status"),
            "status_reason": resonance_payload.get("status_reason"),
            "counts": counts,
            "min_capital_coverage": resonance_payload.get("min_capital_coverage"),
            "main_net_amount_unit": resonance_payload.get("main_net_amount_unit"),
            "role_batch_status": batch.get("role_batch_status"),
            "members_observed_at": batch.get("members_observed_at"),
            "stock_capital_version": resonance_payload.get("stock_capital_version"),
            "stock_capital_digest": resonance_payload.get("stock_capital_digest"),
        }
    )

    db.execute(
        """INSERT INTO vp_resonance_run (
            source, trade_date, rule_version, run_id, status,
            watch_fingerprint, content_digest,
            members_digest, capital_digest, role_digest,
            known_at, members_available_at, capital_available_at, role_available_at,
            runner_batch_path,
            orig_count, selected_count, rejected_count, unknown_count, is_empty_baseline,
            report_sha256, selection_sha256, status_reason, payload_summary,
            created_at, published_at, updated_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        [
            source,
            trade_date,
            rule_version,
            run_id,
            status,
            str(resonance_payload.get("watch_fingerprint") or ""),
            str(resonance_payload["content_digest"]),
            batch.get("members_digest"),
            batch.get("capital_digest"),
            batch.get("role_digest"),
            known_dt,
            mem_avail,
            cap_avail,
            role_avail,
            batch.get("runner_batch_path"),
            int(counts.get("orig_count") or 0),
            int(counts.get("selected_count") or 0),
            int(counts.get("rejected_count") or 0),
            int(counts.get("unknown_count") or 0),
            bool(counts.get("is_empty_baseline")),
            None,
            None,
            status_reason,
            summary_json,
            now_dt,
            None,
            now_dt,
        ],
    )

    items = resonance_payload.get("items") or ()
    if items:
        item_values = []
        for item in items:
            item_values.append(
                [
                    source,
                    trade_date,
                    rule_version,
                    run_id,
                    str(item["stock_code"]),
                    item.get("stock_name"),
                    int(item["orig_rank"]),
                    int(item["new_rank"]) if item.get("new_rank") is not None else None,
                    bool(item.get("selected")),
                    str(item.get("decision") or "undeterminable"),
                    str(item.get("reason_code") or ""),
                    item.get("reason"),
                    item.get("pattern_key"),
                    item.get("pattern_label"),
                    item.get("orig_score"),
                    item.get("sector_id"),
                    item.get("sector_name"),
                    item.get("main_net_amount_yuan"),
                    item.get("main_net_amount_wan"),
                    item.get("capital_coverage"),
                    item.get("role"),
                    item.get("role_label"),
                    canonical_json(item.get("raw_item")) if item.get("raw_item") is not None else None,
                    canonical_json(item.get("raw_capital")) if item.get("raw_capital") is not None else None,
                    canonical_json(item.get("raw_role")) if item.get("raw_role") is not None else None,
                ]
            )
        db.executemany(
            """INSERT INTO vp_resonance_item (
                source, trade_date, rule_version, run_id, stock_code,
                stock_name, orig_rank, new_rank, selected, decision,
                reason_code, reason, pattern_key, pattern_label, orig_score,
                sector_id, sector_name, main_net_amount_yuan, main_net_amount_wan,
                capital_coverage, role, role_label,
                raw_item, raw_capital, raw_role
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            item_values,
        )

    try:
        _insert_stock_capital_observations_in_tx(
            db,
            resonance_payload,
            run_id=run_id,
            now_dt=now_dt,
        )
    except Exception as exc:
        raise StockCapitalObservationWriteError(str(exc)) from exc


def _insert_stock_capital_observations_in_tx(
    db: Any,
    resonance_payload: Mapping[str, Any],
    *,
    run_id: str,
    now_dt: datetime,
) -> int:
    """Freeze selected-item stock capital in the same transaction as the run."""
    observation_digest = resonance_payload.get("stock_capital_digest")
    observation_version = resonance_payload.get("stock_capital_version")
    if not observation_digest or not observation_version:
        return 0

    source = str(resonance_payload["source"])
    trade_date = _parse_date_val(resonance_payload["trade_date"])
    rule_version = str(resonance_payload["rule_version"])
    values: list[list[Any]] = []
    batch_digests: set[str | None] = set()
    for item in resonance_payload.get("items") or ():
        if not isinstance(item, Mapping) or not item.get("selected"):
            continue
        observation = item.get("stock_capital")
        if not isinstance(observation, Mapping):
            continue
        batch_digests.add(
            str(observation["batch_digest"])
            if observation.get("batch_digest") is not None
            else None
        )
        values.append(
            [
                source,
                trade_date,
                rule_version,
                run_id,
                str(item["stock_code"]),
                str(observation_version),
                item.get("stock_name"),
                str(observation_digest),
                observation.get("batch_digest"),
                str(observation.get("status") or "unknown"),
                observation.get("reason"),
                observation.get("main_net_amount_yuan"),
                observation.get("amount_yuan"),
                observation.get("ratio_pct"),
                observation.get("market"),
                observation.get("server_update_date"),
                observation.get("server_update_time"),
                canonical_json(observation),
                now_dt,
            ]
        )
    expected = int((resonance_payload.get("counts") or {}).get("selected_count") or 0)
    if len(values) != expected:
        raise ValueError("selected stock-capital observations are missing")
    if not values:
        return 0
    if len(batch_digests) > 1:
        raise ValueError("selected stock-capital observations use multiple quote batches")
    db.executemany(
        """INSERT INTO vp_stock_capital_observation (
            source, trade_date, rule_version, run_id, stock_code,
            observation_version, stock_name, observation_digest, batch_digest,
            resonance_status, reason, main_net_amount_yuan, amount_yuan, ratio_pct,
            market, server_update_date, server_update_time, raw_observation, created_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        values,
    )
    return len(values)


def _stage_resonance_run_once(
    db_path: Path | str,
    resonance_payload: Mapping[str, Any],
    *,
    output: Path | None = None,
    metadata_path: Path | None = None,
    selection_path: Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Stage a formal-eligible close resonance run serially per (source, trade_date, rule_version)."""
    if not resonance_payload.get("formal_eligible"):
        return {
            "status": "preview_only",
            "reason": str(resonance_payload.get("status_reason") or "不满足正式对照条件"),
            "source": resonance_payload.get("source"),
            "trade_date": resonance_payload.get("trade_date"),
            "rule_version": resonance_payload.get("rule_version"),
            "content_digest": resonance_payload.get("content_digest"),
        }

    import duckdb

    p = Path(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    now_dt = _now_shanghai(now)
    source = str(resonance_payload["source"])
    trade_date = _parse_date_val(resonance_payload["trade_date"])
    rule_version = str(resonance_payload["rule_version"])
    content_digest = str(resonance_payload["content_digest"])
    watch_fp = str(resonance_payload.get("watch_fingerprint") or "")
    incoming_stock_capital_digest = resonance_payload.get("stock_capital_digest")

    evidence = _inspect_published_evidence(output, metadata_path, selection_path=selection_path)

    with duckdb.connect(str(p)) as db:
        ensure_vp_resonance_tables(db)
        db.begin()
        try:
            # 1. Reconcile any existing staged rows for this day_key first
            prior_staged = db.execute(
                """SELECT source, trade_date, rule_version, run_id, content_digest,
                          report_sha256, selection_sha256
                   FROM vp_resonance_run
                   WHERE source=? AND trade_date=? AND rule_version=? AND status='staged'
                   ORDER BY created_at ASC""",
                [source, trade_date, rule_version],
            ).fetchall()

            reconciled_actions: list[str] = []
            for row in prior_staged:
                action = _reconcile_staged_row_in_tx(
                    db,
                    {
                        "source": row[0],
                        "trade_date": row[1],
                        "rule_version": row[2],
                        "run_id": row[3],
                        "content_digest": row[4],
                        "report_sha256": row[5],
                        "selection_sha256": row[6],
                    },
                    evidence=evidence,
                    isolate_unprovable=True,
                    now_dt=now_dt,
                )
                reconciled_actions.append(action)

            # 2. Check if a published row already exists for this day_key
            pub_row = db.execute(
                """SELECT run_id, content_digest, watch_fingerprint
                   FROM vp_resonance_run
                   WHERE source=? AND trade_date=? AND rule_version=? AND status='published'
                   LIMIT 1""",
                [source, trade_date, rule_version],
            ).fetchone()

            if pub_row is not None:
                pub_run_id, pub_digest, pub_wfp = str(pub_row[0]), str(pub_row[1]), str(pub_row[2])
                if pub_digest == content_digest:
                    restored = restore_stock_capital(db, resonance_payload)
                    if not restored and isinstance(resonance_payload, dict):
                        from .vp_stock_flow import mark_unavailable

                        mark_unavailable(resonance_payload, "frozen_observation_unavailable")
                    frozen_stock_capital_digest = resonance_payload.get("stock_capital_digest")
                    db.commit()
                    return {
                        "status": "reused_published",
                        "run_id": pub_run_id,
                        "source": source,
                        "trade_date": trade_date.isoformat(),
                        "rule_version": rule_version,
                        "content_digest": pub_digest,
                        "watch_fingerprint": pub_wfp,
                        "stock_capital_restored": restored,
                        "stock_capital_digest": frozen_stock_capital_digest,
                        "stock_capital_digest_changed": bool(
                            restored
                            and incoming_stock_capital_digest
                            and incoming_stock_capital_digest != frozen_stock_capital_digest
                        ),
                        "reconciled_prior_staged": reconciled_actions,
                    }
                # Different business content for an already-published day_key -> record independent conflict
                conflict_run_id = f"vpr-conflict-{trade_date.strftime('%Y%m%d')}-{content_digest[:12]}-{uuid.uuid4().hex[:8]}"
                _insert_run_and_items_in_tx(
                    db,
                    resonance_payload,
                    run_id=conflict_run_id,
                    status="conflict",
                    status_reason=f"conflict_with_published:{pub_run_id}",
                    now_dt=now_dt,
                )
                db.commit()
                return {
                    "status": "conflict",
                    "run_id": conflict_run_id,
                    "published_run_id": pub_run_id,
                    "source": source,
                    "trade_date": trade_date.isoformat(),
                    "rule_version": rule_version,
                    "content_digest": content_digest,
                    "published_content_digest": pub_digest,
                    "watch_fingerprint": watch_fp,
                    "reconciled_prior_staged": reconciled_actions,
                }

            # 3. No published row yet; create fresh staged row
            new_run_id = f"vpr-{trade_date.strftime('%Y%m%d')}-{content_digest[:12]}-{uuid.uuid4().hex[:8]}"
            _insert_run_and_items_in_tx(
                db,
                resonance_payload,
                run_id=new_run_id,
                status="staged",
                status_reason="staged_pending_publish",
                now_dt=now_dt,
            )
            db.commit()
            return {
                "status": "staged",
                "run_id": new_run_id,
                "source": source,
                "trade_date": trade_date.isoformat(),
                "rule_version": rule_version,
                "content_digest": content_digest,
                "watch_fingerprint": watch_fp,
                "stock_capital_digest": resonance_payload.get("stock_capital_digest"),
                "reconciled_prior_staged": reconciled_actions,
            }
        except Exception:
            db.rollback()
            raise


def stage_resonance_run(
    db_path: Path | str,
    resonance_payload: Mapping[str, Any],
    *,
    output: Path | None = None,
    metadata_path: Path | None = None,
    selection_path: Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Stage a run, degrading to the original resonance payload if observation write fails."""
    try:
        return _stage_resonance_run_once(
            db_path,
            resonance_payload,
            output=output,
            metadata_path=metadata_path,
            selection_path=selection_path,
            now=now,
        )
    except StockCapitalObservationWriteError as exc:
        fallback = copy.deepcopy(dict(resonance_payload))
        for key in ("stock_capital_digest", "stock_capital_summary"):
            fallback.pop(key, None)
        for item in fallback.get("items") or ():
            if isinstance(item, dict):
                item.pop("stock_capital", None)
        tracking = _stage_resonance_run_once(
            db_path,
            fallback,
            output=output,
            metadata_path=metadata_path,
            selection_path=selection_path,
            now=now,
        )
        if isinstance(resonance_payload, dict):
            from .vp_stock_flow import mark_unavailable

            mark_unavailable(resonance_payload, "个股资金观察写入失败")
        tracking["stock_capital_status"] = "unavailable"
        tracking["stock_capital_error"] = str(exc)
        return tracking


def record_resonance_exclusion(
    db_path: Path | str,
    resonance_payload: Mapping[str, Any],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Record a non-formal close day into vp_resonance_exclusion_log if day_key is not already published."""
    if resonance_payload.get("formal_eligible") or resonance_payload.get("report_status") != "close":
        return {"recorded": False}
    p = Path(db_path)
    if not p.is_file():
        return {"recorded": False}

    import duckdb

    now_dt = _now_shanghai(now)
    source = str(resonance_payload["source"])
    trade_date = _parse_date_val(resonance_payload["trade_date"])
    rule_version = str(resonance_payload.get("rule_version") or VP_RESONANCE_RULE_VERSION)
    category = str(resonance_payload.get("exclusion_category") or "other")
    reasons = list(resonance_payload.get("formal_exclusion_reasons") or ())
    batch = resonance_payload.get("batch") or {}
    known_dt = _parse_iso_dt(batch.get("known_at")) or now_dt

    with duckdb.connect(str(p)) as db:
        ensure_vp_resonance_tables(db)
        db.begin()
        try:
            pub = db.execute(
                """SELECT 1 FROM vp_resonance_run
                   WHERE source=? AND trade_date=? AND rule_version=? AND status='published'
                   LIMIT 1""",
                [source, trade_date, rule_version],
            ).fetchone()
            if pub is not None:
                db.commit()
                return {"recorded": False, "reason": "already_published"}
            db.execute(
                """DELETE FROM vp_resonance_exclusion_log
                   WHERE source=? AND trade_date=? AND rule_version=?""",
                [source, trade_date, rule_version],
            )
            db.execute(
                """INSERT INTO vp_resonance_exclusion_log (
                    source, trade_date, rule_version, exclusion_category,
                    reasons, known_at, runner_batch_path, updated_at
                ) VALUES (?,?,?,?,?,?,?,?)""",
                [
                    source,
                    trade_date,
                    rule_version,
                    category,
                    canonical_json(reasons),
                    known_dt,
                    batch.get("runner_batch_path"),
                    now_dt,
                ],
            )
            db.commit()
            return {"recorded": True, "exclusion_category": category}
        except Exception:
            db.rollback()
            raise


def bind_resonance_publication(
    db_path: Path | str,
    tracking: Mapping[str, Any],
    *,
    report_sha256: str,
    selection_sha256: str,
    now: datetime | None = None,
) -> bool:
    """Bind rendered HTML & selection.json digests to the staged row right before _publish_bundle."""
    run_id = tracking.get("run_id")
    if not run_id or tracking.get("status") != "staged":
        return False
    p = Path(db_path)
    if not p.is_file():
        return False

    import duckdb

    now_dt = _now_shanghai(now)
    source = str(tracking["source"])
    trade_date = _parse_date_val(tracking["trade_date"])
    rule_version = str(tracking["rule_version"])

    with duckdb.connect(str(p)) as db:
        db.begin()
        try:
            exists = db.execute(
                """SELECT 1 FROM vp_resonance_run
                   WHERE source=? AND trade_date=? AND rule_version=? AND run_id=? AND status='staged'
                   LIMIT 1""",
                [source, trade_date, rule_version, str(run_id)],
            ).fetchone()
            if exists is None:
                db.commit()
                return False
            db.execute(
                """UPDATE vp_resonance_run
                   SET report_sha256=?, selection_sha256=?, updated_at=?
                   WHERE source=? AND trade_date=? AND rule_version=? AND run_id=? AND status='staged'""",
                [report_sha256, selection_sha256, now_dt, source, trade_date, rule_version, str(run_id)],
            )
            db.commit()
            return True
        except Exception:
            db.rollback()
            raise


def confirm_resonance_publication(
    db_path: Path | str,
    metadata: Mapping[str, Any],
    *,
    output: Path,
    selection_path: Path | None = None,
    now: datetime | None = None,
) -> bool:
    """Confirm staged -> published ONLY after _publish_bundle succeeds and all file/content hashes match."""
    track = metadata.get("vp_resonance_tracking")
    if not isinstance(track, Mapping) or not track.get("run_id"):
        return False
    p = Path(db_path)
    if not p.is_file():
        return False

    evidence = _inspect_published_evidence(
        output,
        None,
        selection_path=selection_path,
        metadata_override=metadata,
    )
    if evidence.get("state") != "valid":
        return False

    source = str(track["source"])
    trade_date = _parse_date_val(track["trade_date"])
    rule_version = str(track["rule_version"])
    run_id = str(track["run_id"])
    content_digest = str(track["content_digest"])

    if (
        metadata.get("target_date") != trade_date.isoformat()
        or metadata.get("report_status") != "close"
        or evidence.get("selection_content_digest") != content_digest
    ):
        return False

    import duckdb

    now_dt = _now_shanghai(now)
    with duckdb.connect(str(p)) as db:
        db.begin()
        try:
            # Ensure no other published row exists for day_key
            existing_pub = db.execute(
                """SELECT run_id FROM vp_resonance_run
                   WHERE source=? AND trade_date=? AND rule_version=? AND status='published'
                   LIMIT 1""",
                [source, trade_date, rule_version],
            ).fetchone()
            if existing_pub is not None:
                db.commit()
                return str(existing_pub[0]) == run_id

            matched = db.execute(
                """SELECT 1 FROM vp_resonance_run
                   WHERE source=? AND trade_date=? AND rule_version=? AND run_id=?
                     AND status='staged'
                     AND content_digest=?
                     AND report_sha256=?
                     AND selection_sha256=?""",
                [
                    source,
                    trade_date,
                    rule_version,
                    run_id,
                    content_digest,
                    evidence["report_sha256"],
                    evidence["selection_sha256"],
                ],
            ).fetchone()
            if matched is None:
                db.commit()
                return False

            if not _stock_capital_evidence_matches(
                db,
                source=source,
                trade_date=trade_date,
                rule_version=rule_version,
                run_id=run_id,
                evidence=evidence,
                tracking=track,
            ):
                db.commit()
                return False

            db.execute(
                """UPDATE vp_resonance_run
                   SET status='published', published_at=?, updated_at=?, status_reason='confirmed_after_publish'
                   WHERE source=? AND trade_date=? AND rule_version=? AND run_id=? AND status='staged'""",
                [now_dt, now_dt, source, trade_date, rule_version, run_id],
            )
            db.execute(
                """DELETE FROM vp_resonance_exclusion_log
                   WHERE source=? AND trade_date=? AND rule_version=?""",
                [source, trade_date, rule_version],
            )
            db.commit()
            return True
        except Exception:
            db.rollback()
            raise


# ---------------------------------------------------------------------------
# P2: Incremental Outcome Updates (Freezing Settled Outcomes) & Review Builder
# ---------------------------------------------------------------------------


def _load_stock_bars_pit(
    db: Any,
    *,
    source: str,
    stock_codes: Sequence[str],
    start_date: date,
    as_of: date,
    known_at: datetime | None,
) -> dict[tuple[str, date], StockDailyBar]:
    if not stock_codes:
        return {}
    codes = sorted({str(c).strip() for c in stock_codes if str(c).strip()})
    if not codes:
        return {}
    ph = ",".join("?" for _ in codes)
    cutoff = _now_shanghai(known_at) if known_at is not None else None
    params: list[Any] = [source, start_date, as_of]
    params.extend(codes)
    avail_clause = ""
    if cutoff is not None:
        avail_clause = " AND (available_at IS NULL OR available_at <= ?)"
        params.append(cutoff)

    rows = db.execute(
        f"""SELECT stock_code, trade_date, stock_name, market, open, high, low, close,
                   pre_close, pct_change, volume, amount, is_st, is_suspended,
                   is_limit_up, is_limit_down, list_date,
                   qfq_open, qfq_high, qfq_low, qfq_close, adj_factor
            FROM stock_daily
            WHERE source=? AND trade_date>=? AND trade_date<=?
              AND stock_code IN ({ph})
              {avail_clause}
            ORDER BY stock_code ASC, trade_date ASC""",
        params,
    ).fetchall()

    lookup: dict[tuple[str, date], StockDailyBar] = {}
    for row in rows:
        td = _parse_date_val(row[1])
        ld = _parse_date_val(row[16]) if row[16] is not None else None
        code = str(row[0])
        lookup[(code, td)] = StockDailyBar(
            stock_code=code,
            trade_date=td,
            stock_name=row[2],
            market=int(row[3]) if row[3] is not None else None,
            open=float(row[4]) if row[4] is not None else None,
            high=float(row[5]) if row[5] is not None else None,
            low=float(row[6]) if row[6] is not None else None,
            close=float(row[7]) if row[7] is not None else None,
            pre_close=float(row[8]) if row[8] is not None else None,
            pct_change=float(row[9]) if row[9] is not None else None,
            volume=float(row[10]) if row[10] is not None else None,
            amount=float(row[11]) if row[11] is not None else None,
            is_st=bool(row[12]) if row[12] is not None else None,
            is_suspended=bool(row[13]) if row[13] is not None else None,
            is_limit_up=bool(row[14]) if row[14] is not None else None,
            is_limit_down=bool(row[15]) if row[15] is not None else None,
            list_date=ld,
            qfq_open=float(row[17]) if row[17] is not None else None,
            qfq_high=float(row[18]) if row[18] is not None else None,
            qfq_low=float(row[19]) if row[19] is not None else None,
            qfq_close=float(row[20]) if row[20] is not None else None,
            adj_factor=float(row[21]) if row[21] is not None else None,
        )
    return lookup


def update_resonance_outcomes(
    db_path: Path | str,
    *,
    source: str = "tdx",
    rule_version: str = VP_RESONANCE_RULE_VERSION,
    sim_version: str = VP_RESONANCE_SIM_VERSION,
    as_of: date,
    known_at: datetime | None = None,
    calendar: Sequence[date] | None = None,
    horizons: Sequence[int] = VP_RESONANCE_HORIZONS,
) -> dict[str, Any]:
    """Incrementally simulate non-final outcomes for published runs only, freezing settled trades."""
    p = Path(db_path)
    if not p.is_file():
        return {"updated": 0, "frozen": 0, "skipped_already_final": 0}

    import duckdb

    now_dt = _now_shanghai(known_at)
    with duckdb.connect(str(p)) as db:
        ensure_vp_resonance_tables(db)
        pub_items = db.execute(
            """SELECT r.trade_date, r.run_id, i.stock_code, i.selected, i.orig_rank, i.new_rank
               FROM vp_resonance_run r
               JOIN vp_resonance_item i
                 ON i.source=r.source AND i.trade_date=r.trade_date
                AND i.rule_version=r.rule_version AND i.run_id=r.run_id
               WHERE r.source=? AND r.rule_version=? AND r.status='published'
                 AND r.trade_date<=?
               ORDER BY r.trade_date ASC, i.orig_rank ASC""",
            [source, rule_version, as_of],
        ).fetchall()
        if not pub_items:
            return {"updated": 0, "frozen": 0, "skipped_already_final": 0}

        final_rows = db.execute(
            """SELECT trade_date, run_id, stock_code, hold_days
               FROM vp_resonance_outcome
               WHERE source=? AND rule_version=? AND sim_version=? AND is_final=TRUE""",
            [source, rule_version, sim_version],
        ).fetchall()
        already_final = {
            (_parse_date_val(r[0]), str(r[1]), str(r[2]), int(r[3]))
            for r in final_rows
        }

        pending_tasks: list[tuple[date, str, str, bool, int, int | None, int]] = []
        skipped_final = 0
        for row in pub_items:
            td = _parse_date_val(row[0])
            run_id = str(row[1])
            code = str(row[2])
            selected = bool(row[3])
            orig_rank = int(row[4])
            new_rank = int(row[5]) if row[5] is not None else None
            for h in horizons:
                key = (td, run_id, code, int(h))
                if key in already_final:
                    skipped_final += 1
                    continue
                pending_tasks.append((td, run_id, code, selected, orig_rank, new_rank, int(h)))

        if not pending_tasks:
            return {"updated": 0, "frozen": 0, "skipped_already_final": skipped_final}

        # Determine PIT trading days strictly <= as_of
        if calendar is not None:
            all_days = sorted({d for d in calendar if d <= as_of})
        else:
            cutoff = _now_shanghai(known_at) if known_at is not None else None
            if cutoff is not None:
                d_rows = db.execute(
                    """SELECT DISTINCT trade_date FROM stock_daily
                       WHERE source=? AND trade_date<=?
                         AND (available_at IS NULL OR available_at<=?)
                       ORDER BY trade_date ASC""",
                    [source, as_of, cutoff],
                ).fetchall()
            else:
                d_rows = db.execute(
                    """SELECT DISTINCT trade_date FROM stock_daily
                       WHERE source=? AND trade_date<=?
                       ORDER BY trade_date ASC""",
                    [source, as_of],
                ).fetchall()
            all_days = [_parse_date_val(r[0]) for r in d_rows]

        day_to_idx = {d: i for i, d in enumerate(all_days)}
        min_td = min(t[0] for t in pending_tasks)
        needed_codes = sorted({t[2] for t in pending_tasks})
        bar_lookup = _load_stock_bars_pit(
            db,
            source=source,
            stock_codes=needed_codes,
            start_date=min_td,
            as_of=as_of,
            known_at=known_at,
        )

        # Simulate each (td, code, hold_days) once!
        sim_cache: dict[tuple[date, str, int], dict[str, Any]] = {}
        rows_to_upsert: list[list[Any]] = []
        frozen_count = 0

        for td, run_id, code, selected, orig_rank, new_rank, hold_days in pending_tasks:
            ck = (td, code, hold_days)
            if ck not in sim_cache:
                sim_cache[ck] = simulate_trade(
                    code=code,
                    signal_date=td,
                    all_days=all_days,
                    day_to_idx=day_to_idx,
                    bar_lookup=bar_lookup,
                    hold_days=hold_days,
                    exit_mode="fixed",
                    gap_filter=False,
                    cost_bps_grid=VP_RESONANCE_COST_BPS_GRID,
                )
            sim = sim_cache[ck]
            outcome_state, is_final = classify_simulated_trade(sim)
            if is_final:
                frozen_count += 1
            net_map = sim.get("net_returns") or {}
            entry_d = _parse_date_val(sim["entry_date"]) if sim.get("entry_date") else None
            exit_d = _parse_date_val(sim["exit_date"]) if sim.get("exit_date") else None
            rows_to_upsert.append(
                [
                    source,
                    td,
                    rule_version,
                    run_id,
                    code,
                    hold_days,
                    sim_version,
                    selected,
                    orig_rank,
                    new_rank,
                    is_final,
                    outcome_state,
                    entry_d,
                    str(sim.get("entry_status") or "immature"),
                    sim.get("entry_price_eff"),
                    sim.get("entry_price_raw"),
                    exit_d,
                    sim.get("exit_price_eff"),
                    sim.get("exit_price_raw"),
                    sim.get("exit_reason"),
                    sim.get("hold_days_actual"),
                    int(sim.get("delayed_exit_days") or 0),
                    bool(sim.get("is_open_at_end")),
                    sim.get("unrealized_return"),
                    bool(sim.get("data_missing_flag")),
                    bool(sim.get("continuity_ok", True)),
                    sim.get("gross_return"),
                    net_map.get("0bps"),
                    net_map.get("20bps"),
                    net_map.get("40bps"),
                    sim.get("mfe"),
                    sim.get("mae"),
                    as_of,
                    now_dt,
                    now_dt if is_final else None,
                    canonical_json(sim),
                ]
            )

        db.begin()
        try:
            for rec in rows_to_upsert:
                # Never overwrite an already-frozen outcome row
                db.execute(
                    """DELETE FROM vp_resonance_outcome
                       WHERE source=? AND trade_date=? AND rule_version=? AND run_id=?
                         AND stock_code=? AND hold_days=? AND sim_version=? AND is_final=FALSE""",
                    [rec[0], rec[1], rec[2], rec[3], rec[4], rec[5], rec[6]],
                )
                exists_final = db.execute(
                    """SELECT 1 FROM vp_resonance_outcome
                       WHERE source=? AND trade_date=? AND rule_version=? AND run_id=?
                         AND stock_code=? AND hold_days=? AND sim_version=? AND is_final=TRUE""",
                    [rec[0], rec[1], rec[2], rec[3], rec[4], rec[5], rec[6]],
                ).fetchone()
                if exists_final is not None:
                    continue
                db.execute(
                    """INSERT INTO vp_resonance_outcome (
                        source, trade_date, rule_version, run_id, stock_code,
                        hold_days, sim_version, selected, orig_rank, new_rank,
                        is_final, outcome_state,
                        entry_date, entry_status, entry_price_eff, entry_price_raw,
                        exit_date, exit_price_eff, exit_price_raw, exit_reason,
                        hold_days_actual, delayed_exit_days, is_open_at_end, unrealized_return,
                        data_missing_flag, continuity_ok,
                        gross_return, net_return_0bps, net_return_20bps, net_return_40bps,
                        mfe, mae, as_of_date, computed_at, frozen_at, details
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    rec,
                )
            db.commit()
        except Exception:
            db.rollback()
            raise

    return {
        "updated": len(rows_to_upsert),
        "frozen": frozen_count,
        "skipped_already_final": skipped_final,
    }


def build_confirmed_resonance_review(
    db_path: Path | str | None,
    *,
    source: str = "tdx",
    rule_version: str = VP_RESONANCE_RULE_VERSION,
    sim_version: str = VP_RESONANCE_SIM_VERSION,
    as_of: date,
    known_at: datetime | None = None,
    calendar: Sequence[date] | None = None,
    update_pending: bool = False,
    n_resamples: int = VP_RESONANCE_BOOTSTRAP_RESAMPLES,
    seed: int = VP_RESONANCE_BOOTSTRAP_SEED,
    min_valid_ratio: float = VP_RESONANCE_MIN_VALID_RESAMPLE_RATIO,
    min_signal_days: int = VP_RESONANCE_MIN_SIGNAL_DAYS,
    min_resonance_trades: int = VP_RESONANCE_MIN_RESONANCE_TRADES,
    min_resonance_wins: int = VP_RESONANCE_MIN_RESONANCE_WINS,
    min_resonance_losses: int = VP_RESONANCE_MIN_RESONANCE_LOSSES,
) -> dict[str, Any]:
    """Build P2 review strictly from confirmed (status='published') runs <= as_of."""
    if not db_path or not Path(db_path).is_file():
        return {
            "schema_version": 1,
            "rule_version": rule_version,
            "sim_version": sim_version,
            "source": source,
            "as_of": as_of.isoformat(),
            "status": "unavailable",
            "reason": "duckdb_missing",
            "published_run_count": 0,
            "exclusion_day_counts": {},
            "horizons": {},
        }

    if update_pending:
        update_resonance_outcomes(
            db_path,
            source=source,
            rule_version=rule_version,
            sim_version=sim_version,
            as_of=as_of,
            known_at=known_at,
            calendar=calendar,
        )

    import duckdb

    with duckdb.connect(str(db_path), read_only=True) as db:
        if not _table_exists(db, "vp_resonance_run"):
            return {
                "schema_version": 1,
                "rule_version": rule_version,
                "sim_version": sim_version,
                "source": source,
                "as_of": as_of.isoformat(),
                "status": "unavailable",
                "reason": "vp_resonance_tables_not_initialized",
                "published_run_count": 0,
                "exclusion_day_counts": {},
                "horizons": {},
            }

        pub_rows = db.execute(
            """SELECT trade_date, run_id, orig_count, selected_count, rejected_count,
                      unknown_count, is_empty_baseline, watch_fingerprint, content_digest
               FROM vp_resonance_run
               WHERE source=? AND rule_version=? AND status='published' AND trade_date<=?
               ORDER BY trade_date ASC""",
            [source, rule_version, as_of],
        ).fetchall()

        published_runs = [
            {
                "trade_date": _parse_date_val(r[0]),
                "run_id": str(r[1]),
                "orig_count": int(r[2]),
                "selected_count": int(r[3]),
                "rejected_count": int(r[4]),
                "unknown_count": int(r[5]),
                "is_empty_baseline": bool(r[6]),
                "watch_fingerprint": str(r[7]),
                "content_digest": str(r[8]),
            }
            for r in pub_rows
        ]
        pub_run_ids = {r["run_id"] for r in published_runs}
        pub_dates = {r["trade_date"] for r in published_runs}

        exclusion_counts: dict[str, int] = {}
        if _table_exists(db, "vp_resonance_exclusion_log"):
            excl_rows = db.execute(
                """SELECT trade_date, exclusion_category
                   FROM vp_resonance_exclusion_log
                   WHERE source=? AND rule_version=? AND trade_date<=?""",
                [source, rule_version, as_of],
            ).fetchall()
            for td_raw, cat in excl_rows:
                td = _parse_date_val(td_raw)
                if td in pub_dates:
                    continue
                cat_s = str(cat or "other")
                exclusion_counts[cat_s] = exclusion_counts.get(cat_s, 0) + 1

        outcomes_by_horizon: dict[int, list[dict[str, Any]]] = {h: [] for h in VP_RESONANCE_HORIZONS}
        if pub_run_ids and _table_exists(db, "vp_resonance_outcome"):
            out_rows = db.execute(
                """SELECT trade_date, run_id, stock_code, hold_days, selected, orig_rank, new_rank,
                          is_final, outcome_state, entry_date, entry_status,
                          exit_date, exit_reason, hold_days_actual, delayed_exit_days,
                          is_open_at_end, unrealized_return, data_missing_flag, continuity_ok,
                          gross_return, net_return_0bps, net_return_20bps, net_return_40bps,
                          mfe, mae
                   FROM vp_resonance_outcome
                   WHERE source=? AND rule_version=? AND sim_version=? AND trade_date<=?
                   ORDER BY trade_date ASC, orig_rank ASC""",
                [source, rule_version, sim_version, as_of],
            ).fetchall()
            for r in out_rows:
                rid = str(r[1])
                h = int(r[3])
                if rid not in pub_run_ids or h not in outcomes_by_horizon:
                    continue
                outcomes_by_horizon[h].append(
                    {
                        "trade_date": _parse_date_val(r[0]),
                        "run_id": rid,
                        "stock_code": str(r[2]),
                        "hold_days": h,
                        "selected": bool(r[4]),
                        "orig_rank": int(r[5]),
                        "new_rank": int(r[6]) if r[6] is not None else None,
                        "is_final": bool(r[7]),
                        "outcome_state": str(r[8]),
                        "entry_date": _parse_date_val(r[9]).isoformat() if r[9] is not None else None,
                        "entry_status": str(r[10]),
                        "exit_date": _parse_date_val(r[11]).isoformat() if r[11] is not None else None,
                        "exit_reason": r[12],
                        "hold_days_actual": int(r[13]) if r[13] is not None else None,
                        "delayed_exit_days": int(r[14] or 0),
                        "is_open_at_end": bool(r[15]),
                        "unrealized_return": float(r[16]) if r[16] is not None else None,
                        "data_missing_flag": bool(r[17]),
                        "continuity_ok": bool(r[18]),
                        "gross_return": float(r[19]) if r[19] is not None else None,
                        "net_return_0bps": float(r[20]) if r[20] is not None else None,
                        "net_return_20bps": float(r[21]) if r[21] is not None else None,
                        "net_return_40bps": float(r[22]) if r[22] is not None else None,
                        "mfe": float(r[23]) if r[23] is not None else None,
                        "mae": float(r[24]) if r[24] is not None else None,
                    }
                )

        if calendar is not None:
            eff_days = sorted({d for d in calendar if d <= as_of})
        elif _table_exists(db, "stock_daily"):
            d_rows = db.execute(
                "SELECT DISTINCT trade_date FROM stock_daily WHERE source=? AND trade_date<=? ORDER BY trade_date ASC",
                [source, as_of],
            ).fetchall()
            eff_days = [_parse_date_val(r[0]) for r in d_rows]
        else:
            eff_days = []

    return evaluate_resonance_review_from_records(
        source=source,
        rule_version=rule_version,
        as_of=as_of,
        published_runs=published_runs,
        outcomes_by_horizon=outcomes_by_horizon,
        trading_days=eff_days,
        exclusion_counts=exclusion_counts,
        n_resamples=n_resamples,
        seed=seed,
        min_valid_ratio=min_valid_ratio,
        min_signal_days=min_signal_days,
        min_resonance_trades=min_resonance_trades,
        min_resonance_wins=min_resonance_wins,
        min_resonance_losses=min_resonance_losses,
    )
