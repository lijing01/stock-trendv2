import hashlib
import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from sector_rotation.services import rotation_runner


TZ = ZoneInfo("Asia/Shanghai")
CALENDAR = [date(2026, 12, 7), date(2026, 12, 8)]


@pytest.mark.parametrize("name,refresh", [("880567", True), ("海南自贸", False)])
def test_reused_members_refresh_capital_with_placeholder_names(tmp_path, monkeypatch, name, refresh):
    from sector_rotation.services import members_sync
    from sector_rotation.storage.repository import SectorRepository

    now = datetime(2026, 12, 8, 17, tzinfo=TZ)
    monkeypatch.setattr(SectorRepository, "market_capital_on_date",
                        lambda *a, **kw: {"main_net_amount": 0})
    def rows(self, source, sector_type, trade_date, **kwargs):
        if sector_type == "industry":
            return [{"sector_id": "881432", "sector_name": "旅游"}]
        return [{"sector_id": "880567", "sector_name": name}]

    monkeypatch.setattr(SectorRepository, "sector_capital_on_date", rows)
    monkeypatch.setattr(members_sync, "sync_market_capital_snapshot",
                        lambda *a, **kw: {"written": True})
    result = rotation_runner._ensure_market_capital_snapshot(
        tmp_path / "test.duckdb", trade_date=now.date(), now=now, config=rotation_runner.Config()
    )
    assert result == ({"written": True} if refresh else {"written": False, "reason": "already_present"})


def _write_cache(output, metadata, *, status, target, finished):
    content = b"cached report"
    output.write_bytes(content)
    metadata.write_text(
        json.dumps(
            {
                "schema_version": rotation_runner.REPORT_CACHE_SCHEMA_VERSION,
                "report_status": status,
                "target_date": target.isoformat(),
                "finished_at": finished.isoformat(),
                "report_sha256": hashlib.sha256(content).hexdigest(),
            }
        ),
        encoding="utf-8",
    )


def test_intraday_cache_refreshes_only_after_five_minutes(tmp_path):
    output = tmp_path / "latest.html"
    metadata = tmp_path / "latest.json"
    now = datetime(2026, 12, 8, 10, 0, tzinfo=TZ)
    _write_cache(
        output, metadata, status="intraday", target=now.date(),
        finished=now - timedelta(minutes=5),
    )

    assert rotation_runner.decide(now, CALENDAR, output, metadata).action == "reuse"
    assert rotation_runner.decide(
        now + timedelta(microseconds=1), CALENDAR, output, metadata
    ).action == "generate"


def test_future_intraday_timestamp_is_not_fresh(tmp_path):
    output = tmp_path / "latest.html"
    metadata = tmp_path / "latest.json"
    now = datetime(2026, 12, 8, 10, 0, tzinfo=TZ)
    _write_cache(
        output, metadata, status="intraday", target=now.date(),
        finished=now + timedelta(minutes=1),
    )
    assert rotation_runner.decide(now, CALENDAR, output, metadata).action == "generate"


@pytest.mark.parametrize(
    ("hour", "minute", "action", "status"),
    [
        (9, 29, "reuse", "close"),
        (9, 30, "generate", "intraday"),
        (12, 0, "generate", "intraday"),
        (15, 0, "generate", "intraday"),
        (15, 30, "unavailable", "close"),
        (16, 0, "generate", "close"),
    ],
)
def test_trading_day_boundaries(tmp_path, hour, minute, action, status):
    output = tmp_path / "latest.html"
    metadata = tmp_path / "latest.json"
    now = datetime(2026, 12, 8, hour, minute, tzinfo=TZ)
    if action == "reuse":
        _write_cache(
            output, metadata, status="close", target=date(2026, 12, 7),
            finished=datetime(2026, 12, 7, 16, 1, tzinfo=TZ),
        )

    decision = rotation_runner.decide(now, CALENDAR, output, metadata)

    assert decision.action == action
    assert decision.report_status == status


def test_close_confirmation_window_reuses_intraday_with_visible_message(tmp_path):
    output = tmp_path / "latest.html"
    metadata = tmp_path / "latest.json"
    now = datetime(2026, 12, 8, 15, 30, tzinfo=TZ)
    _write_cache(
        output, metadata, status="intraday", target=now.date(),
        finished=datetime(2026, 12, 8, 14, 59, tzinfo=TZ),
    )
    decision = rotation_runner.decide(now, CALENDAR, output, metadata)
    assert decision.action == "reuse"
    assert "待确认" in decision.message


def test_after_close_reuses_valid_close_report(tmp_path):
    output = tmp_path / "latest.html"
    metadata = tmp_path / "latest.json"
    now = datetime(2026, 12, 8, 16, 30, tzinfo=TZ)
    _write_cache(output, metadata, status="close", target=now.date(), finished=now)

    decision = rotation_runner.decide(now, CALENDAR, output, metadata)

    assert decision.action == "reuse"
    assert "有效盘后" in decision.message


def _complete_summary(now):
    item = {
        "catalog_count": 2,
        "duplicate_codes": [],
        "requested": 2,
        "successful": 2,
        "failed": 0,
        "coverage": 1.0,
        "bars_with_duplicate_dates": 0,
        "bars_with_invalid_ohlc": 0,
        "bars_with_missing_prices": 0,
    }
    return {
        "started_at": (now - timedelta(seconds=3)).isoformat(),
        "finished_at": now.isoformat(),
        "types": {"GN": dict(item), "HY": dict(item)},
    }


def test_probe_validation_rejects_duplicate_catalog():
    summary = _complete_summary(datetime(2026, 12, 8, 10, 0, tzinfo=TZ))
    summary["types"]["GN"]["duplicate_codes"] = ["880001"]

    with pytest.raises(ValueError, match="GN"):
        rotation_runner.validate_probe_summary(summary)


def test_run_generates_report_and_metadata(tmp_path, monkeypatch):
    output = tmp_path / "latest.html"
    metadata = tmp_path / "latest.json"
    now = datetime(2026, 12, 8, 10, 0, tzinfo=TZ)
    summary = _complete_summary(now)

    def probe(output_dir, board_types, **kwargs):
        assert tuple(board_types) == ("HY", "GN")
        (output_dir / "raw").mkdir(parents=True)
        return summary

    monkeypatch.setattr(rotation_runner, "_render", lambda *args: "<html>盘中</html>")
    result = rotation_runner.run(
        output, metadata, tmp_path / "data", now=now,
        calendar=CALENDAR, probe_fn=probe,
    )

    assert result["action"] == "generated"
    assert output.read_text(encoding="utf-8") == "<html>盘中</html>"
    saved = json.loads(metadata.read_text(encoding="utf-8"))
    assert saved["report_status"] == "intraday"
    assert saved["coverage"]["GN"] == {"valid": 2, "expected": 2}
    assert rotation_runner.valid_cached_report(
        output, metadata, report_status="intraday", target_date=now.date()
    )


def test_failed_refresh_preserves_valid_existing_report(tmp_path):
    output = tmp_path / "latest.html"
    metadata = tmp_path / "latest.json"
    now = datetime(2026, 12, 8, 10, 0, tzinfo=TZ)
    old_finished = now - timedelta(minutes=6)
    _write_cache(
        output, metadata, status="intraday", target=now.date(), finished=old_finished
    )
    old_metadata = metadata.read_bytes()

    def fail(*args, **kwargs):
        raise ConnectionError("offline")

    result = rotation_runner.run(
        output, metadata, tmp_path / "data", now=now,
        calendar=CALENDAR, probe_fn=fail,
    )

    assert result["action"] == "failed"
    assert "已保留" in result["message"]
    assert output.read_bytes() == b"cached report"
    assert metadata.read_bytes() == old_metadata


def test_failed_refresh_without_valid_cache_is_explicit(tmp_path):
    now = datetime(2026, 12, 8, 10, 0, tzinfo=TZ)
    result = rotation_runner.run(
        tmp_path / "latest.html", tmp_path / "latest.json", tmp_path / "data",
        now=now, calendar=CALENDAR,
        probe_fn=lambda *args, **kwargs: (_ for _ in ()).throw(ConnectionError()),
    )
    assert result["action"] == "failed"
    assert "没有可用" in result["message"]


def test_pair_publish_rolls_back_when_metadata_replace_fails(tmp_path, monkeypatch):
    output = tmp_path / "latest.html"
    metadata = tmp_path / "latest.json"
    output.write_bytes(b"old html")
    metadata.write_bytes(b"old metadata")
    real_write = rotation_runner._atomic_write
    calls = 0

    def fail_second(path, content):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("metadata write failed")
        real_write(path, content)

    monkeypatch.setattr(rotation_runner, "_atomic_write", fail_second)
    with pytest.raises(OSError, match="metadata"):
        rotation_runner._publish_pair(
            output, b"new html", metadata, b"new metadata"
        )

    assert output.read_bytes() == b"old html"
    assert metadata.read_bytes() == b"old metadata"


def test_runner_publishes_close_hotspots_and_preserves_them_during_intraday(tmp_path):
    from sector_rotation.tests.test_hotspots_lifecycle import (
        _create_probe_batch,
        _make_calendar,
        _write_benchmark,
    )

    calendar = _make_calendar(32)
    close_day = calendar[-2]
    intraday_day = calendar[-1]
    bench_csv = tmp_path / "bench.csv"
    _write_benchmark(bench_csv, calendar)

    output = tmp_path / "latest.html"
    metadata = tmp_path / "latest.json"
    hotspots_out = tmp_path / "latest-hotspots.json"
    close_hotspots = tmp_path / "latest-hotspots-close.json"

    def make_summary(now_dt, gn_n, hy_n):
        def item(n):
            return {
                "catalog_count": n,
                "duplicate_codes": [],
                "requested": n,
                "successful": n,
                "failed": 0,
                "coverage": 1.0,
                "bars_with_duplicate_dates": 0,
                "bars_with_invalid_ohlc": 0,
                "bars_with_missing_prices": 0,
            }
        return {
            "started_at": (now_dt - timedelta(seconds=3)).isoformat(),
            "finished_at": now_dt.isoformat(),
            "types": {"GN": item(gn_n), "HY": item(hy_n)},
        }

    close_now = datetime.combine(close_day, datetime.min.time(), tzinfo=TZ).replace(hour=16, minute=10)

    def probe_close(output_dir, board_types, **kwargs):
        _create_probe_batch(output_dir / "raw", calendar[:-1], gn_count=22, hy_count=22)
        summary = make_summary(close_now, 22, 22)
        (output_dir / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
        return summary

    res_close = rotation_runner.run(
        output,
        metadata,
        tmp_path / "data",
        now=close_now,
        calendar=calendar,
        probe_fn=probe_close,
        benchmark_path=bench_csv,
        benchmark_name="CSI-TEST",
        hotspots_output=hotspots_out,
        close_hotspots_path=close_hotspots,
    )
    assert res_close["action"] == "generated"
    assert res_close["report_status"] == "close"
    assert hotspots_out.is_file() and close_hotspots.is_file()
    close_json = json.loads(hotspots_out.read_text(encoding="utf-8"))
    assert close_json["trade_date"] == close_day.isoformat()
    assert close_json["groups"]["GN"]["models"]["light_v1"]["confirmed_count"] > 0

    intraday_now = datetime.combine(intraday_day, datetime.min.time(), tzinfo=TZ).replace(hour=10, minute=30)

    def probe_intraday(output_dir, board_types, **kwargs):
        _create_probe_batch(
            output_dir / "raw",
            calendar,
            gn_count=22,
            hy_count=22,
            price_overrides={("GN", "GN021", intraday_day): 9999.0},
            pre_close_date=close_day,
        )
        summary = make_summary(intraday_now, 22, 22)
        (output_dir / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
        return summary

    res_intraday = rotation_runner.run(
        output,
        metadata,
        tmp_path / "data",
        now=intraday_now,
        calendar=calendar,
        probe_fn=probe_intraday,
        benchmark_path=bench_csv,
        benchmark_name="CSI-TEST",
        hotspots_output=hotspots_out,
        close_hotspots_path=close_hotspots,
    )
    assert res_intraday["action"] == "generated"
    assert res_intraday["report_status"] == "intraday"
    intraday_json = json.loads(hotspots_out.read_text(encoding="utf-8"))
    assert intraday_json["report_status"] == "intraday"
    assert intraday_json["trade_date"] == close_day.isoformat()
    assert intraday_json["intraday_date"] == intraday_day.isoformat()
    assert intraday_json["intraday_isolation"]["preserved_from_close_cache"] is True
    assert intraday_json["groups"] == close_json["groups"]
    assert intraday_json["same_source_check"]["check_type"] == "same_source_check"
    assert json.loads(close_hotspots.read_text(encoding="utf-8")) == close_json
    html = output.read_text(encoding="utf-8")
    assert "盘中已隔离" in html
    assert "GN021" in html
    assert "同源检查" in html
    assert rotation_runner.valid_cached_report(
        output, metadata, report_status="intraday", target_date=intraday_day
    )


def test_auto_sync_close_runs_benchmark_and_members_only_on_close(tmp_path, monkeypatch):
    output = tmp_path / "latest.html"
    metadata = tmp_path / "latest.json"
    bench_csv = tmp_path / "benchmark_csi300.csv"
    db_file = tmp_path / "sector_rotation.duckdb"
    events = []

    def fake_bench(path, *, code, market, bars, now):
        events.append(("bench", path, code, market, bars))
        return {"code": code, "output": str(path), "rows_written": bars}

    def fake_members(db_path, *, trade_date, trading_days, bars, raw_snapshot_dir, now):
        events.append(("members", db_path, trade_date, bars, raw_snapshot_dir.name))
        return {
            "pit_status": "pit_exact",
            "stocks_succeeded": 100,
            "stocks_failed": 0,
            "breadth_rows_written": 20,
        }

    def make_probe(now_dt):
        def _probe(output_dir, board_types, **kwargs):
            events.append(("probe", now_dt.hour))
            (output_dir / "raw").mkdir(parents=True, exist_ok=True)
            return _complete_summary(now_dt)
        return _probe

    monkeypatch.setattr(rotation_runner, "_render", lambda *args: "<html>ok</html>")

    # 1. Intraday: auto_sync_close must NOT run benchmark-sync or members-sync
    intraday_now = datetime(2026, 12, 8, 10, 0, tzinfo=TZ)
    res_intra = rotation_runner.run(
        output,
        metadata,
        tmp_path / "data",
        now=intraday_now,
        calendar=CALENDAR,
        probe_fn=make_probe(intraday_now),
        benchmark_path=bench_csv,
        benchmark_name="CSI300",
        db_path=db_file,
        auto_sync_close=True,
        benchmark_sync_fn=fake_bench,
        members_sync_fn=fake_members,
    )
    assert res_intra["action"] == "generated"
    assert events == [("probe", 10)]
    assert "benchmark_sync" not in res_intra
    assert "members_sync" not in res_intra

    # 2. Close: runs bench -> members -> probe in order
    events.clear()
    close_now = datetime(2026, 12, 8, 16, 10, tzinfo=TZ)
    res_close = rotation_runner.run(
        output,
        metadata,
        tmp_path / "data",
        now=close_now,
        calendar=CALENDAR,
        probe_fn=make_probe(close_now),
        benchmark_path=bench_csv,
        benchmark_name="CSI300",
        db_path=db_file,
        auto_sync_close=True,
        benchmark_sync_fn=fake_bench,
        members_sync_fn=fake_members,
    )
    assert res_close["action"] == "generated"
    assert [e[0] for e in events] == ["bench", "members", "probe"]
    assert events[0][1:] == (bench_csv, "000300", 1, 120)
    assert events[1][2:] == (date(2026, 12, 8), rotation_runner.DEFAULT_MEMBERS_BARS, "members-20261208")
    assert rotation_runner.DEFAULT_MEMBERS_BARS == 180
    assert res_close["benchmark_sync"]["code"] == "000300"
    assert res_close["members_sync"]["action"] == "synced"

    # 3. Close again when PIT already present in DB + force=True: reuses DB without re-running members_sync
    events.clear()
    monkeypatch.setattr(rotation_runner, "_has_pit_members_and_stocks", lambda *a, **kw: True)
    res_force = rotation_runner.run(
        output,
        metadata,
        tmp_path / "data",
        now=close_now,
        calendar=CALENDAR,
        probe_fn=make_probe(close_now),
        benchmark_path=bench_csv,
        benchmark_name="CSI300",
        db_path=db_file,
        auto_sync_close=True,
        force=True,
        benchmark_sync_fn=fake_bench,
        members_sync_fn=fake_members,
    )
    assert res_force["action"] == "generated"
    assert [e[0] for e in events] == ["bench", "probe"]
    assert res_force["members_sync"]["action"] == "reused"


def test_auto_sync_close_upgrades_cached_missing_pit_report(tmp_path, monkeypatch):
    output = tmp_path / "latest.html"
    metadata = tmp_path / "latest.json"
    close_now = datetime(2026, 12, 8, 16, 10, tzinfo=TZ)
    html = b"<html>old close without pit</html>"
    output.write_bytes(html)
    metadata.write_text(
        json.dumps({
            "schema_version": rotation_runner.REPORT_CACHE_SCHEMA_VERSION,
            "report_status": "close",
            "target_date": "2026-12-08",
            "finished_at": close_now.isoformat(),
            "report_sha256": hashlib.sha256(html).hexdigest(),
            "selection_pit_status": "missing_pit_members",
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(rotation_runner, "_render", lambda *args: "<html>upgraded</html>")
    monkeypatch.setattr(rotation_runner, "_has_pit_members_and_stocks", lambda *a, **kw: True)

    def fake_probe(output_dir, board_types, **kwargs):
        (output_dir / "raw").mkdir(parents=True)
        return _complete_summary(close_now)

    res = rotation_runner.run(
        output,
        metadata,
        tmp_path / "data",
        now=close_now,
        calendar=CALENDAR,
        probe_fn=fake_probe,
        benchmark_path=tmp_path / "b.csv",
        db_path=tmp_path / "d.duckdb",
        auto_sync_close=True,
        benchmark_sync_fn=lambda *a, **kw: {"code": "000300", "rows_written": 120},
    )
    assert res["action"] == "generated"
    assert output.read_text(encoding="utf-8") == "<html>upgraded</html>"
