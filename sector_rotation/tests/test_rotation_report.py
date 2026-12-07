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
