from __future__ import annotations

from datetime import date, datetime
import hashlib
import json
from pathlib import Path

import duckdb

from sector_rotation.services.calendar import SHANGHAI
from sector_rotation.services import volume_price_resonance_tracking as tracking


TRADE_DATE = date(2026, 12, 25)
KNOWN_AT = datetime(2026, 12, 25, 16, 30, tzinfo=SHANGHAI)


def _payload(*, positive_amount: float = 24_808_400.0) -> dict:
    observations = {
        "002736": {
            "status": "positive",
            "reason": None,
            "main_net_amount_yuan": positive_amount,
            "amount_yuan": 302_173_000.0,
            "ratio_pct": positive_amount / 302_173_000.0 * 100.0,
            "market": 0,
            "server_update_date": "2026-12-25",
            "server_update_time": "15:00:03",
            "batch_digest": "batch-a",
        },
        "300378": {
            "status": "negative",
            "reason": None,
            "main_net_amount_yuan": -30_557_600.0,
            "amount_yuan": 664_296_000.0,
            "ratio_pct": -4.6,
            "market": 0,
            "server_update_date": "2026-12-25",
            "server_update_time": "15:00:03",
            "batch_digest": "batch-a",
        },
    }
    items = []
    for rank, (code, observation) in enumerate(observations.items(), 1):
        items.append(
            {
                "stock_code": code,
                "stock_name": code,
                "orig_rank": rank,
                "new_rank": rank,
                "selected": True,
                "decision": "selected",
                "reason_code": "selected",
                "stock_capital": observation,
            }
        )
    payload = {
        "source": "tdx",
        "trade_date": TRADE_DATE.isoformat(),
        "rule_version": "vp-resonance-v1",
        "formal_eligible": True,
        "status": "ready",
        "content_digest": "dual-resonance-business-digest",
        "watch_fingerprint": "watch-fingerprint",
        "stock_capital_version": "vp_stock_flow_v1",
        "batch": {"known_at": KNOWN_AT.isoformat()},
        "counts": {
            "orig_count": 2,
            "selected_count": 2,
            "rejected_count": 0,
            "unknown_count": 0,
        },
        "items": items,
    }
    from sector_rotation.services.vp_stock_flow import set_stock_capital
    set_stock_capital(payload, observations)
    return payload


def test_observation_is_atomic_and_only_published_join_is_visible(tmp_path: Path) -> None:
    db_path = tmp_path / "tracking.duckdb"
    payload = _payload()
    staged = tracking.stage_resonance_run(db_path, payload, now=KNOWN_AT)

    assert staged["status"] == "staged"
    assert staged["stock_capital_digest"] == payload["stock_capital_digest"]
    with duckdb.connect(str(db_path)) as db:
        rows = db.execute(
            """SELECT stock_code, resonance_status, main_net_amount_yuan
               FROM vp_stock_capital_observation ORDER BY stock_code"""
        ).fetchall()
        assert rows == [
            ("002736", "positive", 24_808_400.0),
            ("300378", "negative", -30_557_600.0),
        ]
        visible = db.execute(
            """SELECT COUNT(*) FROM vp_stock_capital_observation AS o
               JOIN vp_resonance_run AS r USING(source, trade_date, rule_version, run_id)
               WHERE r.status='published'"""
        ).fetchone()[0]
        assert visible == 0
        db.execute(
            """UPDATE vp_resonance_run SET status='published', published_at=?
               WHERE run_id=?""",
            [KNOWN_AT, staged["run_id"]],
        )
        visible = db.execute(
            """SELECT COUNT(*) FROM vp_stock_capital_observation AS o
               JOIN vp_resonance_run AS r USING(source, trade_date, rule_version, run_id)
               WHERE r.status='published'"""
        ).fetchone()[0]
        assert visible == 2


def test_same_day_rerun_restores_first_published_observation(tmp_path: Path) -> None:
    db_path = tmp_path / "freeze.duckdb"
    original = _payload()
    staged = tracking.stage_resonance_run(db_path, original, now=KNOWN_AT)
    with duckdb.connect(str(db_path)) as db:
        db.execute(
            """UPDATE vp_resonance_run SET status='published', published_at=?
               WHERE run_id=?""",
            [KNOWN_AT, staged["run_id"]],
        )

    rerun = _payload(positive_amount=99_000_000.0)
    result = tracking.stage_resonance_run(db_path, rerun, now=KNOWN_AT)

    assert result["status"] == "reused_published"
    assert result["stock_capital_restored"] is True
    assert result["stock_capital_digest_changed"] is True
    restored = {item["stock_code"]: item["stock_capital"] for item in rerun["items"]}
    assert restored["002736"]["main_net_amount_yuan"] == 24_808_400.0
    with duckdb.connect(str(db_path), read_only=True) as db:
        assert db.execute("SELECT COUNT(*) FROM vp_resonance_run").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM vp_stock_capital_observation").fetchone()[0] == 2


def test_observation_write_failure_rolls_back_then_stages_original_report(
    tmp_path: Path, monkeypatch
) -> None:
    db_path = tmp_path / "degrade.duckdb"
    payload = _payload()
    original_insert = tracking._insert_stock_capital_observations_in_tx
    calls = 0

    def fail_once(db, resonance_payload, *, run_id, now_dt):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("injected observation failure")
        return original_insert(
            db,
            resonance_payload,
            run_id=run_id,
            now_dt=now_dt,
        )

    monkeypatch.setattr(tracking, "_insert_stock_capital_observations_in_tx", fail_once)
    result = tracking.stage_resonance_run(db_path, payload, now=KNOWN_AT)

    assert result["status"] == "staged"
    assert result["stock_capital_status"] == "unavailable"
    assert "injected observation failure" in result["stock_capital_error"]
    with duckdb.connect(str(db_path), read_only=True) as db:
        assert db.execute("SELECT COUNT(*) FROM vp_resonance_run").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM vp_resonance_item").fetchone()[0] == 2
        assert db.execute("SELECT COUNT(*) FROM vp_stock_capital_observation").fetchone()[0] == 0


def test_empty_selected_snapshot_can_confirm_and_digest_mismatch_is_rejected(tmp_path: Path) -> None:
    from sector_rotation.services.vp_stock_flow import set_stock_capital

    db_path = tmp_path / "empty.duckdb"
    output = tmp_path / "latest.html"
    selection = tmp_path / "latest-selection.json"
    payload = _payload()
    for item in payload["items"]:
        item["selected"] = False
        item.pop("stock_capital", None)
    payload["counts"]["selected_count"] = 0
    set_stock_capital(payload, {})
    staged = tracking.stage_resonance_run(db_path, payload, now=KNOWN_AT)

    output.write_text("<html>empty</html>", encoding="utf-8")
    selection.write_text(
        json.dumps({"volume_price_resonance": payload}, ensure_ascii=False),
        encoding="utf-8",
    )
    report_sha = hashlib.sha256(output.read_bytes()).hexdigest()
    selection_sha = hashlib.sha256(selection.read_bytes()).hexdigest()
    assert tracking.bind_resonance_publication(
        db_path,
        staged,
        report_sha256=report_sha,
        selection_sha256=selection_sha,
        now=KNOWN_AT,
    )
    metadata = {
        "report_status": "close",
        "target_date": TRADE_DATE.isoformat(),
        "report_sha256": report_sha,
        "selection_path": str(selection),
        "selection_sha256": selection_sha,
        "vp_resonance_tracking": staged,
        "vp_resonance_summary": {"stock_capital_digest": payload["stock_capital_digest"]},
    }
    assert tracking.confirm_resonance_publication(
        db_path,
        metadata,
        output=output,
        selection_path=selection,
        now=KNOWN_AT,
    )
    with duckdb.connect(str(db_path), read_only=True) as db:
        assert db.execute("SELECT COUNT(*) FROM vp_stock_capital_observation").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM vp_resonance_run WHERE status='published'").fetchone()[0] == 1

    rerun = json.loads(json.dumps(payload))
    rerun_result = tracking.stage_resonance_run(db_path, rerun, now=KNOWN_AT)
    assert rerun_result["status"] == "reused_published"
    assert rerun_result["stock_capital_restored"] is True
    assert rerun["stock_capital_summary"]["total"] == 0

    bad_payload = dict(payload)
    bad_payload["stock_capital_digest"] = "tampered"
    selection.write_text(
        json.dumps({"volume_price_resonance": bad_payload}, ensure_ascii=False),
        encoding="utf-8",
    )
    bad_metadata = dict(metadata, selection_sha256=hashlib.sha256(selection.read_bytes()).hexdigest())
    evidence = tracking._inspect_published_evidence(
        output,
        None,
        selection_path=selection,
        metadata_override=bad_metadata,
    )
    assert evidence["state"] == "incomplete"
    assert evidence["reason"] == "stock_capital_digest_mismatch"
