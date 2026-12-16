from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

duckdb = pytest.importorskip("duckdb")

from sector_rotation.services.selection_outcomes import update_outcomes


TZ = ZoneInfo("Asia/Shanghai")
CALENDAR = [date(2026, 1, day) for day in (2, 5, 6, 7, 8, 9, 12, 13, 14, 15, 16)]


def _setup(tmp_path: Path):
    db = duckdb.connect(str(tmp_path / "outcomes.duckdb"))
    db.execute(Path("sector_rotation/storage/schema.sql").read_text())
    known = datetime(2026, 1, 16, 17, tzinfo=TZ)
    db.execute(
        "INSERT INTO selection_run (run_id, source, trade_date, status, published_at, is_primary) "
        "VALUES ('run-1', 'tdx', ?, 'published', ?, true)", [CALENDAR[0], known]
    )
    db.executemany(
        """INSERT INTO selection_snapshot
           (run_id, stock_code, tradable) VALUES ('run-1', ?, ?)""",
        [["000001", True], ["000002", True], ["000003", True], ["999999", False]],
    )
    for code, suspended, missing_adjustment in (
        ("000001", False, False), ("000002", True, False), ("000003", False, True)
    ):
        rows = []
        for index, day in enumerate(CALENDAR):
            qclose = None if missing_adjustment and day == CALENDAR[1] else 10.0 + index
            rows.append([
                "tdx", code, day, code, 0, 10.0, 12.0, 9.0, 10.0, 10.0,
                0.0, 1.0, 1.0, False, suspended and day == CALENDAR[1],
                False, False, date(2020, 1, 1), known, known, "final",
                qclose, 12.0 + index, 9.0 + index, qclose, 1.0,
            ])
        db.executemany(
            "INSERT INTO stock_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
    benchmark = tmp_path / "benchmark.csv"
    benchmark.write_text(
        "trade_date,close,available_at\n" + "".join(
            f"{day.isoformat()},{100 + index},{known.isoformat()}\n"
            for index, day in enumerate(CALENDAR)
        ), encoding="utf-8"
    )
    return db, benchmark, known


def test_tracks_horizons_exceptions_and_is_idempotent(tmp_path):
    db, benchmark, known = _setup(tmp_path)
    arguments = dict(
        source="tdx", as_of=CALENDAR[1], known_at=known,
        benchmark_path=benchmark, trading_days=CALENDAR,
    )
    first = update_outcomes(db, **arguments)

    assert first == {
        "run_count": 1, "stock_count": 3, "label_count": 12,
        "inserted_count": 12,
        "status_counts": {
            "valid": 1, "pending": 9, "suspended_end": 1,
            "missing_adjustment": 1,
        },
    }
    valid = db.execute(
        """SELECT target_date, return_pct, mfe_pct, mae_pct, benchmark_pct
           FROM selection_outcome_latest
           WHERE stock_code='000001' AND horizon=1"""
    ).fetchone()
    assert valid[0] == CALENDAR[1]
    assert valid[1:] == pytest.approx((10.0, 30.0, 0.0, 1.0))

    assert update_outcomes(db, **arguments)["inserted_count"] == 0
    assert db.execute("SELECT count(*) FROM selection_outcome").fetchone()[0] == 12
    db.close()


def test_appends_revision_when_pending_label_matures(tmp_path):
    db, benchmark, known = _setup(tmp_path)
    common = dict(
        source="tdx", known_at=known, benchmark_path=benchmark,
        trading_days=CALENDAR, horizons=[3],
    )
    update_outcomes(db, as_of=CALENDAR[1], **common)
    result = update_outcomes(db, as_of=CALENDAR[3], **common)

    assert result["inserted_count"] == 3
    assert db.execute(
        """SELECT label_version, status FROM selection_outcome_latest
           WHERE stock_code='000001' AND horizon=3"""
    ).fetchone() == (2, "valid")
    assert db.execute(
        """SELECT count(*) FROM selection_outcome
           WHERE stock_code='000001' AND horizon=3"""
    ).fetchone()[0] == 2
    db.close()


def test_valid_label_is_frozen_after_it_matures(tmp_path):
    db, benchmark, known = _setup(tmp_path)
    arguments = dict(
        source="tdx", as_of=CALENDAR[1], known_at=known,
        benchmark_path=benchmark, trading_days=CALENDAR, horizons=[1],
    )
    update_outcomes(db, **arguments)
    db.execute(
        """UPDATE stock_daily SET qfq_close=99
           WHERE stock_code='000001' AND trade_date=?""", [CALENDAR[1]]
    )

    result = update_outcomes(db, **arguments)

    assert result["inserted_count"] == 0
    assert db.execute(
        """SELECT return_pct, label_version FROM selection_outcome_latest
           WHERE stock_code='000001' AND horizon=1"""
    ).fetchone() == (pytest.approx(10.0), 1)
    db.close()


def test_missing_range_keeps_valid_return_and_blank_mfe_mae(tmp_path):
    db, benchmark, known = _setup(tmp_path)
    db.execute(
        """UPDATE stock_daily SET qfq_high=NULL
           WHERE stock_code='000001' AND trade_date=?""", [CALENDAR[2]]
    )
    update_outcomes(
        db, source="tdx", as_of=CALENDAR[3], known_at=known,
        benchmark_path=benchmark, trading_days=CALENDAR, horizons=[3],
    )
    row = db.execute(
        """SELECT status, return_pct, mfe_pct, mae_pct, reason
           FROM selection_outcome_latest
           WHERE stock_code='000001' AND horizon=3"""
    ).fetchone()
    assert row[:4] == ("valid", pytest.approx(30.0), None, None)
    assert "MFE/MAE" in row[4]

    db.execute(
        """UPDATE stock_daily SET qfq_high=14, qfq_close=99
           WHERE stock_code='000001' AND trade_date=?""", [CALENDAR[2]]
    )
    update_outcomes(
        db, source="tdx", as_of=CALENDAR[3], known_at=known,
        benchmark_path=benchmark, trading_days=CALENDAR, horizons=[3],
    )
    revised = db.execute(
        """SELECT return_pct, mfe_pct, mae_pct, label_version
           FROM selection_outcome_latest
           WHERE stock_code='000001' AND horizon=3"""
    ).fetchone()
    assert revised == pytest.approx((30.0, 50.0, 0.0, 2))
    db.close()


def test_missing_benchmark_is_repaired_without_repricing_and_delisting_is_explicit(tmp_path):
    db, benchmark, known = _setup(tmp_path)
    args = dict(source="tdx", as_of=CALENDAR[-1], known_at=known,
                trading_days=CALENDAR, horizons=[5, 10])
    db.execute("UPDATE stock_daily SET status='delisted' WHERE trade_date=? AND stock_code='000002'",
               [CALENDAR[-1]])
    update_outcomes(db, benchmark_path=tmp_path / "missing.csv", **args)
    db.execute("UPDATE stock_daily SET qfq_close=100 WHERE trade_date=? AND stock_code='000001'",
               [CALENDAR[-1]])
    update_outcomes(db, benchmark_path=benchmark, **args)
    assert db.execute("""SELECT status FROM selection_outcome_latest
        WHERE stock_code='000002' AND horizon=10""").fetchone() == ("delisted",)
    assert db.execute("""SELECT return_pct, benchmark_pct, label_version FROM selection_outcome_latest
        WHERE stock_code='000001' AND horizon=10""").fetchone() == pytest.approx((100, 10, 2))
    db.close()
