import json
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip('duckdb')

from sector_rotation.storage.repository import SectorRepository


def test_existing_heat_table_is_migrated(tmp_path):
    import duckdb

    path = tmp_path / 'old.duckdb'
    db = duckdb.connect(str(path))
    db.execute('''CREATE TABLE sector_heat_daily (
        source VARCHAR, sector_type VARCHAR, sector_id VARCHAR, trade_date DATE,
        model_version VARCHAR, score DOUBLE, rs_score DOUBLE,
        persistence_score DOUBLE, amount_score DOUBLE, trend_score DOUBLE,
        breadth_score DOUBLE, stage VARCHAR, available_at TIMESTAMPTZ,
        PRIMARY KEY(source, sector_type, sector_id, trade_date, model_version))''')
    db.close()

    repo = SectorRepository(path)
    columns = {row[1] for row in repo.db.execute("PRAGMA table_info('sector_heat_daily')").fetchall()}
    assert {'raw_factors', 'stage_evidence', 'data_status'} <= columns
    repo.close()


def test_heat_scores_round_trip_explanation_and_null_score(tmp_path):
    repo = SectorRepository(tmp_path / 'heat.duckdb')
    available = datetime(2026, 12, 4, 16, 5, tzinfo=ZoneInfo('Asia/Shanghai'))
    row = {
        'source': 'tdx', 'sector_type': 'industry', 'sector_id': 'HY001',
        'trade_date': date(2026, 12, 4), 'model_version': 'full_v1',
        'score': None, 'rs_score': 80.0, 'persistence_score': 60.0,
        'amount_score': 70.0, 'trend_score': 75.0, 'breadth_score': None,
        'stage': '未知', 'available_at': available,
        'raw_factors': {'breadth': None, 'breadth_coverage': 0.8},
        'stage_evidence': {'reason': 'breadth_missing'},
        'data_status': 'missing_required_factor',
    }
    assert repo.upsert_heat_scores([row]) == 1
    result = repo.heat_scores('tdx', 'industry', row['trade_date'], 'full_v1')
    assert len(result) == 1
    assert result.iloc[0]['score'] is None or result.iloc[0]['score'] != result.iloc[0]['score']
    assert json.loads(result.iloc[0]['raw_factors'])['breadth_coverage'] == 0.8
    assert result.iloc[0]['data_status'] == 'missing_required_factor'
    repo.close()


def test_recalculation_atomically_replaces_complete_group(tmp_path):
    repo = SectorRepository(tmp_path / 'replace.duckdb')
    available = datetime(2026, 12, 4, 17, tzinfo=ZoneInfo('Asia/Shanghai'))

    def row(sector_id, score):
        return {
            'source': 'tdx', 'sector_type': 'industry', 'sector_id': sector_id,
            'trade_date': date(2026, 12, 4), 'model_version': 'light_v1',
            'score': score, 'rs_score': score, 'persistence_score': score,
            'amount_score': None, 'trend_score': score, 'breadth_score': None,
            'stage': '普通', 'available_at': available, 'raw_factors': {},
            'stage_evidence': [], 'data_status': 'universe_unknown',
        }

    repo.upsert_heat_scores([row('a', 90), row('removed', 80)])
    repo.upsert_heat_scores([row('a', 70)])

    result = repo.heat_scores('tdx', 'industry', date(2026, 12, 4), 'light_v1')
    assert result.sector_id.tolist() == ['a']
    assert result.score.tolist() == [70]
    repo.close()


def test_scoring_history_honors_exact_dates_and_as_of(tmp_path):
    repo = SectorRepository(tmp_path / 'history.duckdb')
    tz = ZoneInfo('Asia/Shanghai')
    d1, missing, d3 = date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)
    rows = [
        ('tdx','industry','a',d1,'A',1,1,1,1,1,'reported',1,1,
         datetime(2026,12,1,16,5,tzinfo=tz),datetime(2026,12,1,16,0,tzinfo=tz),'final'),
        ('tdx','industry','a',d3,'A',1,1,1,1,1,'reported',1,1,
         datetime(2026,12,3,16,5,tzinfo=tz),datetime(2026,12,3,16,0,tzinfo=tz),'final'),
    ]
    repo.db.executemany('INSERT INTO sector_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', rows)
    before_d3 = datetime(2026,12,2,23,59,tzinfo=tz)
    result = repo.scoring_history('tdx','industry',[d1,missing,d3],as_of=before_d3)
    assert [value.date() for value in result.trade_date] == [d1]
    repo.close()
