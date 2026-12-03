from datetime import date, datetime
from zoneinfo import ZoneInfo
import pytest
pytest.importorskip('duckdb')
from sector_rotation.storage.repository import SectorRepository
from sector_rotation.providers.base import Sector, DailyBar
from sector_rotation.services.sync import sync

class FakeProvider:
    source = 'ths'
    def __init__(self): self.fail = True
    def list_sectors(self, kind):
        return [Sector('ths', kind, x, x) for x in ('a','b','c')]
    def fetch_daily(self, kind, sector_id, start, end):
        if sector_id == 'c' and self.fail: raise RuntimeError('failure')
        now = datetime.now(ZoneInfo('Asia/Shanghai'))
        pct = {'a': -1, 'b': -1, 'c': -2}[sector_id]
        return [DailyBar('ths',kind,sector_id,sector_id,end,10,10,10,10,pct,'reported',1,1,now,now,'final')]

def test_sync_retry_and_ranking(tmp_path):
    repo = SectorRepository(tmp_path/'test.duckdb')
    provider = FakeProvider()
    day = date(2025, 1, 3)
    calendar = [date(2025,1,2),day]
    first = sync(repo,provider,'concept',[day],calendar,quarantine=tmp_path/'bad.jsonl')
    assert first['failures'] and first['incomplete_dates']
    provider.fail = False
    sync(repo,provider,'concept',[day],calendar,quarantine=tmp_path/'bad.jsonl')
    sync(repo,provider,'concept',[day],calendar,quarantine=tmp_path/'bad.jsonl')
    ranked = repo.rank('ths','concept',day,day,20)
    assert ranked.sector_id.tolist() == ['a','b','c']
    assert len(repo.rank('ths','industry',day,day,20)) == 0
    assert repo.db.execute('select count(*) from sector_daily').fetchone()[0] == 3
    repo.close()
