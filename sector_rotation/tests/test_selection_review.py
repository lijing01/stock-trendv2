from datetime import date

import duckdb

from sector_rotation.services.rotation_report import _render_selection_review
from sector_rotation.services.selection_review import build_selection_review


def _database():
    db = duckdb.connect(":memory:")
    db.execute("""
        CREATE TABLE selection_run (
            run_id VARCHAR, source VARCHAR, trade_date DATE, status VARCHAR,
            published_at TIMESTAMPTZ, is_primary BOOLEAN
        );
        CREATE TABLE selection_snapshot (
            run_id VARCHAR, stock_code VARCHAR, tradable BOOLEAN, passed BOOLEAN,
            pattern VARCHAR, quadrant VARCHAR, pool_rank INTEGER, displayed BOOLEAN,
            cluster_id VARCHAR, composite_score DOUBLE, details JSON
        );
        CREATE TABLE selection_outcome (
            run_id VARCHAR, stock_code VARCHAR, horizon INTEGER, status VARCHAR,
            return_pct DOUBLE, mfe_pct DOUBLE, mae_pct DOUBLE,
            benchmark_pct DOUBLE, target_date DATE, label_version INTEGER, computed_at TIMESTAMPTZ
        );
    """)
    return db


def _add_stock(db, run_id, code, pattern, quadrant, value, *, rank, cluster="c1"):
    db.execute(
        "INSERT INTO selection_snapshot VALUES (?, ?, true, true, ?, ?, ?, true, ?, 80, '{}')",
        [run_id, code, pattern, quadrant, rank, cluster],
    )
    db.execute(
        "INSERT INTO selection_outcome VALUES (?, ?, 5, 'valid', ?, ?, ?, 1, '2026-12-15', 1, '2026-12-15 17:00:00+08')",
        [run_id, code, value, max(value, 0), min(value, 0)],
    )


def test_review_pairs_by_day_and_pattern_before_averaging_days():
    db = _database()
    db.execute("INSERT INTO selection_run VALUES ('r1', 'tdx', '2026-12-08', 'published', now(), true)")
    db.execute("INSERT INTO selection_run VALUES ('r2', 'tdx', '2026-12-09', 'published', now(), true)")
    _add_stock(db, "r1", "a", "uptrend", "dual_resonance", 10, rank=1)
    _add_stock(db, "r1", "b", "uptrend", "dual_resonance", 6, rank=2)
    _add_stock(db, "r1", "c", "uptrend", "concept_only", 2, rank=3)
    _add_stock(db, "r1", "d", "surge_pullback", "dual_resonance", 4, rank=4)
    _add_stock(db, "r1", "e", "surge_pullback", "industry_only", 0, rank=5)
    _add_stock(db, "r2", "f", "uptrend", "dual_resonance", -1, rank=1, cluster="c2")
    _add_stock(db, "r2", "g", "uptrend", "both_weak", 1, rank=2, cluster="c2")

    db.execute("INSERT INTO selection_outcome VALUES ('r1', 'a', 5, 'valid', 99, 99, 0, 0, '2026-12-15', 2, '2026-12-18 17:00:00+08')")
    review = build_selection_review(db, source="tdx", as_of=date(2026, 12, 16))

    assert review["status"] == "ready"
    assert review["run_count"] == 2
    horizon = next(item for item in review["horizons"] if item["horizon"] == 5)
    assert horizon["horizon"] == 5
    assert round(horizon["paired_effect"]["mean_difference_pct"], 6) == round((16 / 3 - 2) / 2, 6)
    assert horizon["paired_effect"]["valid_days"] == 2
    assert horizon["paired_effect"]["positive_day_rate"] == 0.5
    assert horizon["groups"]["dual_resonance"]["valid_count"] == 4
    assert horizon["groups"]["dual_resonance"]["mean_return_pct"] == 4.75


def test_review_hides_outcomes_after_as_of_and_renderer_shows_tracking():
    db = _database()
    db.execute("INSERT INTO selection_run VALUES ('r1', 'tdx', '2026-12-08', 'published', now(), true)")
    db.execute("INSERT INTO selection_snapshot VALUES ('r1', 'a', true, true, 'uptrend', 'dual_resonance', 1, true, 'c1', 80, '{}')")
    db.execute("INSERT INTO selection_outcome VALUES ('r1', 'a', 5, 'valid', 99, 99, 0, 0, '2026-12-20', 1, '2026-12-16 17:00:00+08')")

    review = build_selection_review(db, source="tdx", as_of=date(2026, 12, 16))

    horizon = next(item for item in review["horizons"] if item["horizon"] == 5)
    assert review["status"] == "collecting"
    assert horizon["status_counts"] == {"pending": 1}
    assert horizon["groups"]["dual_resonance"]["valid_count"] == 0
    assert horizon["groups"]["dual_resonance"]["mean_return_pct"] is None

    html = _render_selection_review({
        "selection_tracking": {"status": "staged", "row_count": 5588, "run_id": "abcdef123456789"},
        "selection_review": review,
    })
    assert "M3-A 每日候选快照" in html
    assert "5,588" not in html  # renderer uses an unambiguous integer without locale formatting
    assert "5588 只" in html
    assert "选股有效性回顾（M3-A）" in html
    assert "T+5" in html
    assert "+99.00%" not in html


def test_review_gracefully_handles_database_without_tracking_schema():
    db = duckdb.connect(":memory:")
    review = build_selection_review(db, source="tdx", as_of=date(2026, 12, 16))
    assert review["status"] == "unavailable"
    assert review["run_count"] == 0
    assert review["reason"].startswith("selection_tracking_unavailable:")
