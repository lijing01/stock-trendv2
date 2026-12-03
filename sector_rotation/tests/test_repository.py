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


def test_ranking_excludes_invalid_rows_and_reports_coverage(tmp_path):
    repo = SectorRepository(tmp_path/'rank.duckdb')
    day = date(2025, 1, 3)
    fetched = datetime(2025, 1, 3, 17, tzinfo=ZoneInfo('Asia/Shanghai'))
    rows = [
        ('ths','concept','b',day,'B',10,10,10,10,2.0,'reported',1,1,fetched,fetched,'final'),
        ('ths','concept','a',day,'A',10,10,10,10,2.0,'reported',1,1,fetched,fetched,'final'),
        ('ths','concept','c',day,'C',10,10,10,10,-1.0,'reported',1,1,fetched,fetched,'final'),
        ('ths','concept','null',day,'Null',10,10,10,10,None,None,1,1,fetched,fetched,'final'),
        ('ths','concept','draft',day,'Draft',10,10,10,10,9.0,'reported',1,1,fetched,fetched,'incomplete'),
    ]
    repo.db.executemany('INSERT INTO sector_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', rows)
    repo.db.execute(
        'INSERT INTO sector_coverage VALUES (?,?,?,?,?,?,?,?)',
        ['ths','concept',day,5,3,'universe_unknown','batch',fetched],
    )

    ranked = repo.rank('ths','concept',day,day,20)

    assert ranked.sector_id.tolist() == ['a','b','c']
    assert ranked['rank'].tolist() == [1,2,3]
    assert ranked.coverage.tolist() == pytest.approx([0.6,0.6,0.6])
    assert ranked.universe_status.unique().tolist() == ['universe_unknown']
    repo.close()


def test_targeted_sync_keeps_full_catalog_as_coverage_denominator(tmp_path):
    repo = SectorRepository(tmp_path/'targeted.duckdb')
    provider = FakeProvider()
    provider.fail = False
    day = date(2025, 1, 3)

    result = sync(
        repo,
        provider,
        'concept',
        [day],
        [date(2025,1,2),day],
        sector_ids=['a'],
        quarantine=tmp_path/'bad.jsonl',
    )
    coverage = repo.coverage('ths','concept',day,day).iloc[0]

    assert result['bars'] == 1
    assert coverage['expected_count'] == 3
    assert coverage['valid_count'] == 1
    assert result['incomplete_dates'] == [str(day)]
    repo.close()
