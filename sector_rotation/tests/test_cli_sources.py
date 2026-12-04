import pytest

from sector_rotation import cli


@pytest.mark.parametrize("command", ["sync", "snapshot"])
def test_tdx_live_commands_fail_before_calendar_or_database(monkeypatch, command):
    monkeypatch.setattr(
        cli,
        "trading_dates",
        lambda: pytest.fail("P0 门槛前不应访问交易日历或行情网络"),
    )
    monkeypatch.setattr(
        cli.Config,
        "prepare",
        lambda self: pytest.fail("P0 门槛前不应初始化数据库"),
    )

    with pytest.raises(SystemExit, match="尚未通过 P0"):
        cli.main([command, "--source", "tdx"])


def test_cli_rejects_east_money_as_a_runtime_source():
    with pytest.raises(SystemExit) as error:
        cli.main(["rank", "--source", "em"])

    assert error.value.code == 2


def test_snapshot_keeps_watch_interval_options_behind_tdx_gate(monkeypatch):
    monkeypatch.setattr(
        cli.Config,
        "prepare",
        lambda self: pytest.fail("P0 门槛前不应初始化数据库"),
    )

    with pytest.raises(SystemExit, match="尚未通过 P0"):
        cli.main(
            [
                "snapshot",
                "--source",
                "tdx",
                "--type",
                "industry",
                "--watch",
                "--interval",
                "60",
            ]
        )
