from datetime import date

import pandas as pd
import pytest

from sector_rotation.providers.base import UnsupportedCapability
from sector_rotation.providers.tdx import TdxFixtureProvider
from sector_rotation.services.sync import sync
from sector_rotation.storage.repository import SectorRepository


def provider():
    catalog = {'industry': pd.DataFrame([{'code': '881116', 'name': '渔业'}])}
    history = {('industry', '881116'): pd.DataFrame([
        {'datetime': '2026-12-02 00:00:00', 'open': 10, 'high': 11, 'low': 9, 'close': 10, 'vol': 500, 'amount': 1000},
        {'datetime': '2026-12-03 00:00:00', 'open': 10, 'high': 11, 'low': 9, 'close': 9.5, 'vol': 500, 'amount': 1000},
    ])}
    return TdxFixtureProvider(catalog, history, request_interval=0)


def test_fixture_is_explicitly_unverified_and_omits_unknown_units():
    p = provider()
    assert p.list_sectors('industry')[0].mapping_quality == 'unverified'
    bars = p.fetch_daily('industry', '881116', date(2026, 12, 2), date(2026, 12, 3))
    assert [b.trade_date for b in bars] == [date(2026, 12, 2), date(2026, 12, 3)]
    assert all(b.status == 'incomplete' and b.pct_change is None and b.volume is None and b.amount is None and b.available_at is None for b in bars)
    with pytest.raises(UnsupportedCapability):
        p.fetch_snapshot('industry')
    with pytest.raises(UnsupportedCapability):
        p.fetch_members('industry', '881116')


def test_fixture_cannot_enter_formal_history():
    repo = SectorRepository(':memory:')
    try:
        days = [date(2026, 12, 2), date(2026, 12, 3)]
        result = sync(repo, provider(), 'industry', days, days)
        assert result['bars'] == 0
        assert result['failures'] and '映射未验证' in result['failures'][0]
        assert repo.rank('tdx', 'industry', days[0], days[-1], 20).empty
    finally:
        repo.close()


def test_fixture_rejects_duplicate_catalog_codes():
    p = provider()
    p.catalog['industry'] = pd.concat([p.catalog['industry'], p.catalog['industry']])
    with pytest.raises(ValueError, match='duplicate'):
        p.list_sectors('industry')


def test_experimental_snapshot_maps_and_checks_catalog():
    from easy_tdx import BoardType
    from sector_rotation.providers.tdx import TdxExperimentalSnapshotProvider

    class Client:
        def get_board_list(self, board_type, count):
            assert board_type == BoardType.HY
            return pd.DataFrame([{'code': '881116', 'name': '渔业'}])

        def get_board_ranking(self, board_type, top_n, sort_by):
            assert board_type == BoardType.HY and top_n == 1
            return pd.DataFrame([{'code': '881116', 'change_pct': 1.5, 'amount': 123}])

    p = TdxExperimentalSnapshotProvider(Client(), request_interval=0)
    assert p.list_sectors('industry')[0].mapping_quality == 'unverified'
    snapshot = p.fetch_snapshot('industry')[0]
    assert snapshot.pct_change == 1.5 and snapshot.amount is None
    assert snapshot.quote_at is None and snapshot.fetched_at.tzinfo is not None
    assert snapshot.status == 'incomplete'
    p.client.get_board_ranking = lambda **kwargs: pd.DataFrame([{'code': 'other', 'change_pct': 1}])
    with pytest.raises(ValueError, match='unknown or duplicate'):
        p.fetch_snapshot('industry')
