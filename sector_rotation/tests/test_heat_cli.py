import csv
import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip('duckdb')

from sector_rotation import cli
from sector_rotation.storage.repository import SectorRepository


def _write_csv(path, fields, rows):
    with path.open('w', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def test_heat_cli_scores_offline_and_records_unknown_universe(tmp_path, monkeypatch, capsys):
    db_path = tmp_path / 'heat.duckdb'
    repo = SectorRepository(db_path)
    tz = ZoneInfo('Asia/Shanghai')
    start = date(2026, 10, 30)
    days = [start + timedelta(days=index) for index in range(23)]
    daily = []
    coverage = []
    for index, day in enumerate(days):
        available = datetime.combine(day, datetime.min.time(), tzinfo=tz).replace(hour=16)
        for sector_id, offset in [('a', 0.0), ('b', 0.2)]:
            close = 10 + index * (0.1 + offset / 10)
            daily.append(('tdx','industry',sector_id,day,sector_id.upper(),close,close,close,
                          close,1 + offset,'reported',100,1000 + index,available,available,'final'))
        coverage.append(('tdx','industry',day,2,2,'universe_unknown',f'b{index}',available))
    repo.db.executemany('INSERT INTO sector_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', daily)
    repo.db.executemany('INSERT INTO sector_coverage VALUES (?,?,?,?,?,?,?,?)', coverage)
    repo.close()

    calendar_path = tmp_path / 'calendar.csv'
    benchmark_path = tmp_path / 'benchmark.csv'
    _write_csv(calendar_path, ['trade_date'], [{'trade_date': day.isoformat()} for day in days])
    _write_csv(benchmark_path, ['trade_date','close','available_at'], [
        {'trade_date': day.isoformat(), 'close': 100 + index,
         'available_at': datetime.combine(day, datetime.min.time(), tzinfo=tz).replace(hour=16).isoformat()}
        for index, day in enumerate(days)
    ])
    config = SimpleNamespace(db_path=str(db_path), coverage_threshold=0.95, prepare=lambda: None)
    monkeypatch.setattr(cli, 'Config', lambda: config)
    known_at = datetime.combine(days[-1], datetime.min.time(), tzinfo=tz).replace(hour=17)

    cli.main([
        'heat', '--source', 'tdx', '--type', 'industry', '--end', days[-1].isoformat(),
        '--calendar', str(calendar_path), '--benchmark', str(benchmark_path),
        '--benchmark-name', 'test-wide-index', '--known-at', known_at.isoformat(),
        '--model', 'light_v1', '--top', '2',
    ])

    assert 'light_v1' in capsys.readouterr().out
    repo = SectorRepository(db_path, read_only=True)
    result = repo.heat_scores('tdx','industry',days[-1],'light_v1')
    assert len(result) == 2
    assert result.score.notna().all()
    assert set(result.data_status) == {'universe_unknown'}
    assert {json.loads(value)['benchmark_name'] for value in result.raw_factors} == {'test-wide-index'}
    repo.close()


def test_heat_cli_rejects_missing_calendar_day(tmp_path, monkeypatch):
    db_path = tmp_path / 'empty.duckdb'
    SectorRepository(db_path).close()
    start = date(2026, 10, 30)
    days = [start + timedelta(days=index) for index in range(23)]
    calendar_path = tmp_path / 'calendar.csv'
    benchmark_path = tmp_path / 'benchmark.csv'
    _write_csv(calendar_path, ['trade_date'], [{'trade_date': day.isoformat()} for day in days])
    _write_csv(benchmark_path, ['trade_date','close','available_at'], [])
    config = SimpleNamespace(db_path=str(db_path), coverage_threshold=0.95, prepare=lambda: None)
    monkeypatch.setattr(cli, 'Config', lambda: config)

    with pytest.raises(SystemExit, match='拒绝压缩窗口'):
        cli.main([
            'heat', '--end', days[-1].isoformat(), '--calendar', str(calendar_path),
            '--benchmark', str(benchmark_path), '--benchmark-name', 'test',
        ])


def test_heat_cli_cutoff_ignores_future_bars_and_future_breadth(tmp_path, monkeypatch):
    db_path = tmp_path / 'cutoff.duckdb'
    repo = SectorRepository(db_path)
    tz = ZoneInfo('Asia/Shanghai')
    start = date(2026, 10, 30)
    days = [start + timedelta(days=index) for index in range(26)]
    cutoff = days[22]
    daily = []
    coverage = []
    for index, day in enumerate(days):
        available = datetime.combine(day, datetime.min.time(), tzinfo=tz).replace(hour=16)
        for sector_id, offset in [('a', 0.0), ('b', 0.2)]:
            close = 10 + index * (0.1 + offset / 10)
            if day > cutoff and sector_id == 'a':
                close *= 5.0
            daily.append(('tdx', 'industry', sector_id, day, sector_id.upper(), close, close, close,
                          close, 1 + offset, 'reported', 100, 1000 + index, available, available, 'final'))
        coverage.append(('tdx', 'industry', day, 2, 2, 'universe_unknown', f'b{index}', available))
    repo.db.executemany('INSERT INTO sector_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', daily)
    repo.db.executemany('INSERT INTO sector_coverage VALUES (?,?,?,?,?,?,?,?)', coverage)
    repo.close()

    calendar_path = tmp_path / 'calendar.csv'
    benchmark_path = tmp_path / 'benchmark.csv'
    breadth_path = tmp_path / 'breadth.csv'
    _write_csv(calendar_path, ['trade_date'], [{'trade_date': day.isoformat()} for day in days])
    _write_csv(benchmark_path, ['trade_date', 'close', 'available_at'], [
        {'trade_date': day.isoformat(), 'close': 100 + index,
         'available_at': datetime.combine(day, datetime.min.time(), tzinfo=tz).replace(hour=16).isoformat()}
        for index, day in enumerate(days)
    ])
    known_at = datetime.combine(cutoff, datetime.min.time(), tzinfo=tz).replace(hour=17)
    _write_csv(breadth_path, [
        'trade_date', 'sector_id', 'rising_member_ratio',
        'above_ma10_member_ratio', 'breadth_coverage', 'available_at',
    ], [
        {'trade_date': cutoff.isoformat(), 'sector_id': 'a',
         'rising_member_ratio': 0.9, 'above_ma10_member_ratio': 0.9,
         'breadth_coverage': 0.95, 'available_at': (known_at + timedelta(hours=1)).isoformat()},
    ])
    config = SimpleNamespace(db_path=str(db_path), coverage_threshold=0.95, prepare=lambda: None)
    monkeypatch.setattr(cli, 'Config', lambda: config)

    cli.main([
        'heat', '--source', 'tdx', '--type', 'industry', '--end', cutoff.isoformat(),
        '--calendar', str(calendar_path), '--benchmark', str(benchmark_path),
        '--benchmark-name', 'test-wide-index', '--breadth', str(breadth_path),
        '--known-at', known_at.isoformat(), '--model', 'light_v1', '--top', '2',
    ])

    repo = SectorRepository(db_path, read_only=True)
    result = repo.heat_scores('tdx', 'industry', cutoff, 'light_v1')
    repo.close()
    assert len(result) == 2
    assert result.breadth_score.isna().all()
    assert set(result.data_status) == {'universe_unknown'}
