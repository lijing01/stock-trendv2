"""Offline verification of same-batch close observation and the report bundle."""
from datetime import date, datetime, timedelta
import json
from pathlib import Path

import duckdb
import pytest

from sector_rotation.services import members_sync, volume_price_resonance_tracking as tracking
from sector_rotation.storage.repository import SectorRepository

from sector_rotation.services import rotation_runner
from sector_rotation.services.calendar import SHANGHAI
from sector_rotation.services.volume_price_resonance import compute_resonance_content_digest
from sector_rotation.services.vp_stock_flow import (
    attach_close_observations, attach_stock_capital, quote_batch_digest,
)
from sector_rotation.tests.test_volume_price_resonance import _build_runner_db_and_probe, _trading_days


def _quote(code="600548", net=1330900.0, **changes):
    return dict(dict(code=code, market=1, close=10.0, vol=50000, amount=53450000,
                     main_net_amount=net, server_update_date=20261225,
                     server_update_time=153005), **changes)


def _payload(*codes):
    items = [dict(stock_code=code, selected=True) for code in codes]
    return dict(trade_date="2026-12-25", items=items + [dict(stock_code="600000", selected=False)],
                selected_items=[dict(item) for item in items])


@pytest.mark.parametrize("changes,status,reason", [
    ({"net": -1}, "negative", None), ({"net": 0}, "flat", None),
    ({"net": 0.001}, "positive", None), ({"amount": 0}, "positive", None),
    ({"amount": float("nan")}, "positive", None),
    ({"net": None}, "unknown", "missing_field"),
    ({"net": float("inf")}, "unknown", "missing_field"),
    ({"market": 0}, "unknown", "market_mismatch"),
    ({"vol": 0}, "unknown", "suspended"),
    ({"server_update_date": 20261224}, "unknown", "date_mismatch"),
    ({"server_update_time": 145959}, "unknown", "invalid_close_time"),
    ({"server_update_time": None}, "unknown", "invalid_close_time"),
    ({"code": "920001", "market": 2, "net": 0}, "unknown", "bse_unsupported"),
])
def test_quote_validity(changes, status, reason):
    records = [_quote(**changes)]
    p = _payload(records[0]["code"])
    attach_stock_capital(p, records, quote_batch_digest(records))
    flow = p["items"][0]["stock_capital"]
    assert (flow["status"], flow["reason"]) == (status, reason)
    if "amount" in changes or reason:
        assert flow["ratio_pct"] is None
    assert "stock_capital" not in p["items"][-1]
    json.dumps(p, allow_nan=False)


def test_dec25_preview_and_batch_guards():
    records = [_quote("002736", 24808400, market=0), _quote("688615", 31995100),
               _quote("300378", -30557600, market=0), _quote("603039", -16069000), _quote()]
    p = _payload(*(r["code"] for r in records))
    p.update(status="preview_warn", formal_eligible=False)
    before = compute_resonance_content_digest(p)
    digest = quote_batch_digest(records)
    attach_stock_capital(p, records, digest)
    assert p["stock_capital_summary"] == dict(total=5, positive=3, negative=2, flat=0,
                                               unknown=0, triple_rate_pct=60)
    flow = p["selected_items"][-1]["stock_capital"]
    assert flow["main_net_amount_yuan"] / 10000 == 133.09
    assert round(flow["ratio_pct"], 2) == 2.49
    assert not p["formal_eligible"] and compute_resonance_content_digest(p) == before
    records.append(_quote(net=-100))
    attach_stock_capital(p, records, digest)
    assert p["stock_capital_summary"]["unknown"] == 5
    attach_stock_capital(p, records, quote_batch_digest(records))
    assert p["selected_items"][-1]["stock_capital"]["reason"] == "duplicate_conflict"
    attach_close_observations(p, dict(quote_captured_at="2026-12-25T16:10:00+08:00",
                                      close_quotes=records, quote_batch_digest=quote_batch_digest(records)),
                              [dict(fetched_at="2026-12-25T16:11:00+08:00")])
    assert p["stock_capital_summary"]["unknown"] == 5
    empty = _payload()
    attach_stock_capital(empty, [], None)
    assert empty["stock_capital_summary"]["triple_rate_pct"] is None


@pytest.mark.parametrize("failure", [False, True], ids=["published", "observation_write_failure"])
def test_report_bundle_and_rerun(tmp_path, monkeypatch, failure):
    days = _trading_days(date(2026, 2, 1), 65)
    target = days[-1]
    now = datetime.combine(target, datetime.min.time(), tzinfo=SHANGHAI).replace(hour=17)
    db, probe = _build_runner_db_and_probe(tmp_path / "db", target_date=target, calendar=days, now=now)
    output, meta = tmp_path / "latest.html", tmp_path / "latest.json"
    quotes = [_quote("600001", server_update_date=target, server_update_time=150001),
              _quote("600002", -550000, server_update_date=target, server_update_time=150001)]

    quotes.extend([_quote(code, -1000, server_update_date=target, server_update_time=150001)
                   for code in ("600003", "600004")])

    class Client:
        calls = 0

        def get_stock_quotes_list(self, *args, **kwargs):
            self.calls += 1
            return quotes

    client = Client()

    def snapshot(*args, quote_records_out, **kwargs):
        repo = SectorRepository(db)
        try:
            result = members_sync.sync_market_capital_snapshot(
                repo, client=client, trade_date=target, now=now, quote_records_out=quote_records_out,
            )
            assert result["sector_capital"]["written"], result
            return result
        finally:
            repo.close()

    monkeypatch.setattr(rotation_runner, "_ensure_market_capital_snapshot", snapshot)
    monkeypatch.setattr(rotation_runner, "_has_pit_members_and_stocks", lambda *a, **k: True)

    def publish():
        rotation_runner.run(output, meta, tmp_path / "data", now=now, calendar=days, probe_fn=probe,
                            db_path=db, use_duckdb_sectors=False, auto_sync_close=True, force=True,
                            benchmark_sync_fn=lambda *a, **k: {}, enforce_catalog_floor=False)
        metadata = json.loads(meta.read_text())
        return json.loads(Path(metadata["selection_path"]).read_text())["volume_price_resonance"]

    if failure:
        original = tracking._insert_stock_capital_observations_in_tx

        def fail_on_observations(conn, payload, **kwargs):
            if payload.get("stock_capital_digest"):
                raise RuntimeError("injected observation error")
            return original(conn, payload, **kwargs)

        monkeypatch.setattr(tracking, "_insert_stock_capital_observations_in_tx", fail_on_observations)
    if not failure:
        monkeypatch.setattr(tracking, "confirm_resonance_publication", lambda *a, **k: False)
    first = publish()
    assert client.calls == 1
    assert first["stock_flow_stats"]["status"] == "empty"
    if failure:
        assert first["stock_capital_summary"]["unknown"] == 2
        with duckdb.connect(str(db), read_only=True) as conn:
            assert conn.execute("SELECT status FROM vp_resonance_run").fetchall() == [("published",)]
            assert conn.execute("SELECT count(*) FROM vp_stock_capital_observation").fetchone() == (0,)
        again = publish()
        assert again["stock_capital_summary"]["unknown"] == 2
        assert again["stock_flow_stats"]["sample_start"] == target.isoformat()
        return
    # Interrupted confirmation. Tampering with an amount must keep the day isolated
    # even when the original digest still appears on every DB row.
    def recover():
        return tracking.reconcile_resonance_on_startup(
            db, output=output, metadata_path=meta,
            selection_path=Path(json.loads(meta.read_text())["selection_path"]),
            isolate_unprovable=False, now=now,
        )

    def change_amount(value):
        with duckdb.connect(str(db)) as conn:
            conn.execute("""UPDATE vp_stock_capital_observation SET main_net_amount_yuan=?
                            WHERE stock_code='600001'""", [value])

    change_amount(1)
    assert recover()["confirmed"] == 0
    change_amount(1330900)
    assert recover()["confirmed"] == 1
    assert recover()["confirmed"] == 0
    assert first["stock_capital_summary"]["positive"] == 1
    assert first["stock_capital_summary"]["negative"] == 1
    assert "+133.09" in output.read_text() and "资金背离" in output.read_text()
    with duckdb.connect(str(db), read_only=True) as conn:
        assert conn.execute("""SELECT stock_code,main_net_amount_yuan FROM vp_stock_capital_observation
            JOIN vp_resonance_run USING(source, trade_date, rule_version, run_id)
            WHERE status='published' ORDER BY stock_code""").fetchall() == [
                ("600001", 1330900), ("600002", -550000)]
    quotes[0]["main_net_amount"] += 1000
    quotes[1]["main_net_amount"] -= 1000
    again = publish()
    assert again["stock_flow_stats"]["sample_start"] == target.isoformat()
    assert again["stock_flow_stats"]["horizons"]["T+5"]["immature_days"] == 1
    assert first["stock_capital_digest"] == again["stock_capital_digest"]
    assert first["selected_items"] == again["selected_items"]
    assert json.loads(meta.read_text())["vp_resonance_tracking"]["stock_capital_digest_changed"]

    from sector_rotation.services.vp_stock_flow import _confirmed_snapshot
    assert _confirmed_snapshot(db, "tdx", first["rule_version"], target) is None
    previous = _confirmed_snapshot(db, "tdx", first["rule_version"], target + timedelta(days=1))
    assert previous["stock_capital_digest"] == first["stock_capital_digest"]
    assert previous["counts"] == first["counts"]
    assert previous["selected_items"][0]["orig_rank"] == first["selected_items"][0]["orig_rank"]
