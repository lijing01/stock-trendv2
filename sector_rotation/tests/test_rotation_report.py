import json
from datetime import date, datetime

from sector_rotation.services.rotation_report import load_rankings, render_report


def test_report_excludes_as_of_and_uses_stable_tie_break(tmp_path):
    raw = tmp_path / "raw"
    raw.mkdir()
    catalog = [{"code": "b", "name": "乙"}, {"code": "a", "name": "甲"}]
    (raw / "catalog_GN.json").write_text(json.dumps(catalog), encoding="utf-8")
    (raw / "catalog_HY.json").write_text(json.dumps(catalog), encoding="utf-8")
    bars = [
        {"datetime": "2026-11-27T00:00:00", "close": 100},
        {"datetime": "2026-11-30T00:00:00", "close": 101},
        {"datetime": "2026-12-01T00:00:00", "close": 102},
        {"datetime": "2026-12-02T00:00:00", "close": 103},
        {"datetime": "2026-12-03T00:00:00", "close": 104},
        {"datetime": "2026-12-04T00:00:00", "close": 105},
        {"datetime": "2026-12-07T00:00:00", "close": 200},
    ]
    for kind in ("GN", "HY"):
        for code in ("a", "b"):
            (raw / f"bars_{kind}_{code}.json").write_text(json.dumps(bars), encoding="utf-8")
    calendar = [date(2026, 11, 27), date(2026, 11, 30), date(2026, 12, 1),
                date(2026, 12, 2), date(2026, 12, 3), date(2026, 12, 4), date(2026, 12, 7)]

    dates, rankings, coverage = load_rankings(
        raw, calendar, as_of=date(2026, 12, 7), days=5, top=20,
    )

    assert dates == calendar[1:6]
    assert [row["sector_id"] for row in rankings["GN"][dates[-1]]] == ["a", "b"]
    assert coverage["HY"][dates[-1]] == (2, 2)
    html = render_report(
        dates, rankings, coverage,
        generated_at=datetime(2026, 12, 7, 10, 0), source_note="test",
    )
    assert "2026-12-04" in html
    assert "2026-12-07</th>" not in html
    assert "概念板块" in html and "行业板块" in html


def test_intraday_report_includes_as_of_and_labels_latest_column(tmp_path):
    raw = tmp_path / "raw"
    raw.mkdir()
    catalog = [{"code": "a", "name": "甲"}]
    for kind in ("GN", "HY"):
        (raw / f"catalog_{kind}.json").write_text(json.dumps(catalog), encoding="utf-8")
        (raw / f"bars_{kind}_a.json").write_text(json.dumps([
            {"datetime": f"2026-12-{day:02d}T00:00:00", "close": 100 + day}
            for day in range(1, 8)
        ]), encoding="utf-8")
    calendar = [date(2026, 12, day) for day in range(1, 8)]

    dates, rankings, coverage = load_rankings(
        raw, calendar, as_of=date(2026, 12, 7), include_as_of=True,
    )

    assert dates == calendar[-5:]
    html = render_report(
        dates, rankings, coverage,
        generated_at=datetime(2026, 12, 7, 10, 5),
        source_note="test",
        report_status="intraday",
        collection_started_at=datetime(2026, 12, 7, 10, 4),
        collection_finished_at=datetime(2026, 12, 7, 10, 5),
    )
    assert "A股五日热点轮动（盘中）" in html
    assert "2026-12-07 <em>盘中</em>" in html
    assert "最新日期为采集时的盘中值，不是收盘价" in html
    assert "采集开始：2026-12-07 10:04:00 CST" in html
    assert "采集完成：2026-12-07 10:05:00 CST" in html


def test_report_rejects_unknown_status():
    try:
        render_report([], {}, {}, generated_at=datetime.now(), source_note="test", report_status="draft")
    except ValueError as error:
        assert "report_status" in str(error)
    else:
        raise AssertionError("unknown report status must be rejected")
