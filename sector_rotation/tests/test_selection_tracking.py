from datetime import datetime
import hashlib
import json

import pytest

from sector_rotation.services import rotation_runner
from sector_rotation.services.calendar import SHANGHAI
from sector_rotation.services.selection_tracking import publication, stage_snapshot
from sector_rotation.storage.repository import SectorRepository


NOW = datetime(2026, 12, 15, 17, tzinfo=SHANGHAI)
DAY = NOW.date()


def inputs():
    common = dict(trade_date=DAY.isoformat(), source="tdx", report_status="close", pit_status="pit_exact")
    row = dict(stock_code="000001", tradable=True, passed=True, pattern="uptrend",
               quadrant="dual_resonance", pool_rank=1, displayed=True, cluster_id="C",
               composite_score=76.4, details={"screen": {"close": 10}})
    capture = dict(common, rows=[row], eligible=True)
    selection = dict(common, data_validation={"status": "pass"}, parameters={"n": 1},
                     candidate_stocks=[{"rank": 1, "stock_code": "000001"}])
    return capture, selection


def stage(path, cap, sel):
    repo = SectorRepository(path)
    try:
        return stage_snapshot(repo.db, cap, sel, day=DAY, known_at=NOW, batch="test")
    finally:
        repo.close()


def test_unpublished_rows_recovery_and_revision(tmp_path):
    path = tmp_path / "test.duckdb"
    cap, sel = inputs()
    first = stage(path, cap, sel)
    assert first == stage(path, cap, sel)
    output = tmp_path / "report.html"
    output.write_text("complete")
    metadata = tmp_path / "report.json"
    meta = dict(schema_version=rotation_runner.REPORT_CACHE_SCHEMA_VERSION, target_date=DAY.isoformat(), report_status="close",
                finished_at=NOW.isoformat(), selection_tracking=first,
                report_sha256=hashlib.sha256(output.read_bytes()).hexdigest())
    publication(path, meta, confirm=False)
    publication(path, dict(meta, report_sha256="wrong"), confirm=True)
    repo = SectorRepository(path, read_only=True)
    assert repo.db.execute("select status from selection_run").fetchall() == [("staged",)]
    repo.close()
    metadata.write_text(json.dumps(meta))
    result = rotation_runner.run(output, metadata, tmp_path, now=NOW, calendar=[DAY], db_path=path)
    assert result["action"] == "reuse"
    sel["parameters"]["n"] = 2
    revision = stage(path, cap, sel)
    assert revision["run_id"] != first["run_id"]
    for confirm in (False, True, True):
        publication(path, dict(meta, selection_tracking=revision), confirm=confirm)
    repo = SectorRepository(path, read_only=True)
    assert repo.db.execute("select run_id from selection_run where is_primary").fetchall() == [(first["run_id"],)]
    assert repo.db.execute("select count(*) from selection_run where status='published'").fetchone() == (2,)
    assert repo.db.execute("select distinct details->>'$.screen.close' from selection_snapshot").fetchall() == [("10",)]
    repo.close()


def test_reject_non_pit_and_rollback_partial_snapshot(tmp_path):
    path = tmp_path / "test.duckdb"
    cap, sel = inputs()
    for key, value in (("report_status", "intraday"), ("pit_status", "static_members_replay"),
                       ("trade_date", "2026-12-14"), ("eligible", False)):
        assert stage(path, dict(cap, **{key: value}), sel)["status"] == "skipped"
    cap["rows"].append(dict(cap["rows"][0], displayed=False, pool_rank=None))
    with pytest.raises(Exception, match="(?i)duplicate"):
        stage(path, cap, sel)
    repo = SectorRepository(path, read_only=True)
    assert repo.db.execute("select count(*) from selection_run").fetchone() == (0,)
    repo.close()


def test_runner_only_confirms_after_bundle_and_reuses_review(tmp_path, monkeypatch):
    from types import SimpleNamespace

    path = tmp_path / "test.duckdb"
    output, meta = tmp_path / "latest.html", tmp_path / "latest.json"
    catalogs = {key: {"A": "a", "B": "b"} for key in ("GN", "HY")}
    monkeypatch.setattr(rotation_runner, "_sync_close_sectors_to_db",
                        lambda *a, **kw: ({"GN": {}, "HY": {}}, catalogs, catalogs, catalogs))
    monkeypatch.setattr(rotation_runner, "_build_market_regime", lambda **kw: None)
    monkeypatch.setattr(rotation_runner, "_build_hotspots", lambda *a, **kw: None)

    def select(*args, snapshot_capture, **kwargs):
        capture, selection = inputs()
        snapshot_capture.update(capture)
        return selection

    monkeypatch.setattr(rotation_runner, "_build_selection", select)
    monkeypatch.setattr(rotation_runner, "_render", lambda *args, **kw: args[6]["selection_review"]["status"])
    args = dict(now=NOW, calendar=[DAY], sector_provider=SimpleNamespace(source="tdx"), db_path=path)
    with monkeypatch.context() as patch:
        def fail(files):
            raise OSError("test publish failure")
        patch.setattr(rotation_runner, "_publish_bundle", fail)
        failure = rotation_runner.run(output, meta, tmp_path, **args)
        assert "test publish failure" in failure["message"]
    repo = SectorRepository(path, read_only=True)
    assert repo.db.execute("select status from selection_run").fetchall() == [("staged",)]
    repo.close()
    result = rotation_runner.run(output, meta, tmp_path, **args)
    assert result["selection_tracking"]["status"] == "published"
    assert output.read_text() == "collecting"
    assert rotation_runner.run(output, meta, tmp_path, **args)["action"] == "reuse"
    review = tmp_path / "latest-selection-review.json"
    assert json.loads(review.read_text())["status"] == output.read_text()
    review.write_text("{}")
    assert rotation_runner.valid_cached_report(output, meta, report_status="close", target_date=DAY) is None
