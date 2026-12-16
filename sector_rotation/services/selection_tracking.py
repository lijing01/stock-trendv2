"""Freeze close selections independently of the rolling public Top-N export."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from ..storage.repository import SectorRepository


def _encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def stage_snapshot(db, capture, selection, *, day, known_at, batch):
    if not capture.get("eligible") or not capture.get("rows"):
        return {"status": "skipped", "reason": capture.get("reason") or "缺少完整快照"}
    if (selection.get("data_validation", {}).get("status") != "pass"
            or known_at.date() != day or capture.get("source") != "tdx"
            or any(item.get("pit_status") != "pit_exact" or item.get("report_status") != "close"
                   or item.get("trade_date") != day.isoformat() for item in (capture, selection))):
        return {"status": "skipped", "reason": "未通过当日收盘点时数据校验"}

    rows = capture["rows"]
    ranked = sorted((r["pool_rank"], r["stock_code"]) for r in rows if r["displayed"])
    if ranked != [(r["rank"], r["stock_code"]) for r in selection["candidate_stocks"]]:
        raise ValueError("快照与展示名单不一致")
    encoded = _encode(rows)
    inputs = _digest(encoded)
    code = hashlib.sha256()
    for name in ("stock_selector", "dual_scoring", "resonance", "clustering", "breadth", "lifecycle"):
        code.update(Path(__file__).with_name(name + ".py").read_bytes())
    params = _encode(selection["parameters"])
    run_id = _digest(_encode(["tdx", day.isoformat(), inputs, params, code.hexdigest()]))
    tracking = {"status": "staged", "run_id": run_id, "row_count": len(rows)}
    if db.execute("SELECT 1 FROM selection_run WHERE run_id=?", [run_id]).fetchone():
        return tracking

    provenance = {key: selection.get(key) for key in (
        "pit_status", "models", "data_validation", "market_regime_gate", "stock_screen_diagnostics"
    )}
    provenance["batch"] = str(batch)
    db.begin()
    try:
        db.execute("""INSERT INTO selection_run
            (run_id, source, trade_date, known_at, input_digest, code_digest, parameters, provenance)
            VALUES (?, 'tdx', ?, ?, ?, ?, ?, ?)""",
            [run_id, day, known_at, inputs, code.hexdigest(), params, _encode(provenance)])
        db.execute("""INSERT INTO selection_snapshot
            SELECT ?, r.* FROM (SELECT unnest(from_json(?, '[{"stock_code":"VARCHAR",
             "tradable":"BOOLEAN","passed":"BOOLEAN","pattern":"VARCHAR","quadrant":"VARCHAR",
             "pool_rank":"INTEGER","displayed":"BOOLEAN","cluster_id":"VARCHAR",
             "composite_score":"DOUBLE","details":"JSON"}]')) AS r)""", [run_id, encoded])
        db.commit()
    except Exception:
        db.rollback()
        raise
    return tracking


def prepare_tracking(path, capture, selection, *, day, known_at, batch, benchmark, calendar):
    """A review failure must not discard a valid frozen selection."""
    from .selection_outcomes import update_outcomes
    from .selection_review import build_selection_review

    repo = SectorRepository(path)
    try:
        db = repo.db
        try:
            tracking = stage_snapshot(db, capture, selection, day=day, known_at=known_at, batch=batch)
        except Exception as exc:
            tracking = {"status": "error", "reason": f"快照未写入：{exc}"}
        try:
            update_outcomes(db, source="tdx", as_of=day, known_at=known_at,
                            benchmark_path=benchmark, trading_days=calendar)
            review = build_selection_review(db, source="tdx", as_of=day)
        except Exception as exc:
            tracking["review_error"] = str(exc)
            review = {"status": "unavailable", "reason": "收益回顾更新失败，请查看快照元数据"}
        return tracking, review
    finally:
        repo.close()


def publication(path, metadata, *, confirm):
    """Bind a staged batch to the rendered HTML, then confirm only after bundle publication."""
    run_id = metadata.get("selection_tracking", {}).get("run_id")
    if not run_id or not path or not path.is_file():
        return
    import duckdb
    digest = metadata["report_sha256"]
    with duckdb.connect(str(path)) as db:
        if not confirm:
            db.execute("""UPDATE selection_run SET report_sha256=?
                WHERE run_id=? AND status='staged'""", [digest, run_id])
            return
        db.execute("""UPDATE selection_run AS r SET status='published', published_at=now(),
            is_primary=NOT EXISTS (SELECT 1 FROM selection_run p WHERE p.is_primary
                AND p.trade_date=r.trade_date AND p.source=r.source)
            WHERE r.run_id=? AND r.trade_date=? AND r.report_sha256=? AND r.status='staged'""",
            [run_id, metadata["target_date"], digest])
