import pytest

from sector_rotation import cli
from sector_rotation import providers
from sector_rotation.providers import TdxLiveProvider, get_provider


def test_tdx_live_provider_builds_lazily_without_network_on_cli_lookup():
    provider = get_provider("tdx", interval=0, retries=2)
    assert isinstance(provider, TdxLiveProvider)
    assert provider._client is None


def test_cli_rejects_east_money_as_a_runtime_source():
    with pytest.raises(SystemExit) as error:
        cli.main(["rank", "--source", "em"])

    assert error.value.code == 2


def test_cli_sync_uses_tdx_live_provider_and_closes_it(monkeypatch, tmp_path):
    closed = []

    class DummyProvider:
        source = "tdx"

        def close(self):
            closed.append(True)

    synced = []
    real_config = cli.Config

    monkeypatch.setattr(providers, "get_provider", lambda source, interval, retries: DummyProvider())
    monkeypatch.setattr(cli, "trading_dates", lambda: [cli.date(2026, 12, 8)])
    monkeypatch.setattr(
        cli,
        "sync",
        lambda repo, provider, sector_type, dates, cal, sectors=None, **kw: (
            synced.append(sector_type)
            or {"bars": 0, "failures": [], "quarantined": 0, "incomplete_dates": []}
        ),
    )
    monkeypatch.setattr(
        cli,
        "Config",
        lambda: real_config(db_path=str(tmp_path / "test.duckdb")),
    )

    cli.main(["sync", "--source", "tdx", "--type", "concept", "--days", "1"])

    assert synced == ["concept"]
    assert closed == [True]
