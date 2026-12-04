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
