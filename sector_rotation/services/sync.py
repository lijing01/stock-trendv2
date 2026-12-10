import json
import math
import uuid
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from .calendar import SHANGHAI, is_final_date

COLUMNS = ['source','sector_type','sector_id','trade_date','sector_name','open','high','low','close','pct_change','pct_method','volume','amount','fetched_at','available_at','status']

def invalid_reason(row):
    for key in ('open','high','low','close','pct_change','volume','amount'):
        value = row.get(key)
        if value is not None and not math.isfinite(float(value)):
            return f'{key} non-finite'
    o,h,l,c = (row.get(k) for k in ('open','high','low','close'))
    if any(x is not None and x <= 0 for x in (o,h,l,c)):
        return 'non-positive price'
    if h is not None and l is not None and (h < l or any(x is not None and not l <= x <= h for x in (o,c))):
        return 'invalid OHLC'
    if any(row.get(k) is not None and row[k] < 0 for k in ('volume','amount')):
        return 'negative volume or amount'
    return None

def sync(repo, provider, sector_type, dates, calendar, sector_ids=None, quarantine='reports/quarantine.jsonl', coverage_threshold=0.95, *, now=None):
    if not dates:
        raise ValueError('没有可同步的交易日')
    if not 0 < coverage_threshold <= 1:
        raise ValueError('coverage_threshold 必须在 (0, 1] 范围内')
    calendar = sorted(set(calendar))
    dates = sorted(set(dates))
    calendar_set = set(calendar)
    if any(day not in calendar_set for day in dates):
        raise ValueError('同步日期必须来自交易日历')
    if now is None:
        started = datetime.now(SHANGHAI)
    elif now.tzinfo is None:
        started = now.replace(tzinfo=SHANGHAI)
    else:
        started = now.astimezone(SHANGHAI)
    batch = uuid.uuid4().hex
    sectors = provider.list_sectors(sector_type)
    if not sectors:
        raise RuntimeError('板块目录为空，未写入批次')
    chosen = [s for s in sectors if not sector_ids or s.sector_id in sector_ids]
    if not chosen:
        raise ValueError('未找到指定板块')
    failures, invalid = [], []
    bars = []
    fetched_sectors = 0
    skipped_sectors = 0
    successful_sectors = 0
    # Enforce post-close 16:00 Asia/Shanghai finality consistently across all sync pipelines.
    final_dates = [day for day in dates if is_final_date(day, started)]
    current_sector_ids = {sector.sector_id for sector in sectors}
    for sector in chosen:
        try:
            if sector.mapping_quality != 'stable_id':
                raise ValueError('板块 ID 映射未验证')
            existing = {
                row[0]
                for row in repo.db.execute(
                    """SELECT trade_date FROM sector_daily
                       WHERE source=? AND sector_type=? AND sector_id=?
                         AND trade_date BETWEEN ? AND ? AND status='final'
                         AND pct_change IS NOT NULL""",
                    [provider.source, sector_type, sector.sector_id, dates[0], dates[-1]],
                ).fetchall()
            }
            # An explicit sector selection is a repair operation and therefore
            # refreshes the requested range. Normal runs fetch only gaps.
            missing = final_dates if sector_ids else [day for day in final_dates if day not in existing]
            if not missing:
                if final_dates:
                    skipped_sectors += 1
                continue
            first_index = calendar.index(missing[0])
            fetch_start = calendar[first_index - 1] if first_index else missing[0]
            rows = provider.fetch_daily(sector_type, sector.sector_id, fetch_start, missing[-1])
            fetched_sectors += 1
            by_date = {}
            for b in rows:
                if (b.source, b.sector_type, b.sector_id) != (provider.source, sector_type, sector.sector_id):
                    raise ValueError('来源或板块 ID 不匹配')
                if b.trade_date in by_date:
                    raise ValueError('重复交易日')
                by_date[b.trade_date] = b
            for day in missing:
                bar = by_date.get(day)
                if bar is None:
                    continue
                row = asdict(bar)
                if row.get('pct_change') is None and row.get('close') is not None:
                    idx = calendar.index(day)
                    prev = by_date.get(calendar[idx-1]) if idx else None
                    if prev and prev.close and prev.close > 0:
                        row['pct_change'] = 100 * (row['close']/prev.close-1)
                        row['pct_method'] = 'calculated'
                reason = invalid_reason(row)
                if reason:
                    invalid.append({'batch_id':batch, 'reason':reason, 'row':row})
                    continue
                if row.get('status') != 'final':
                    continue
                bars.append(row)
            successful_sectors += 1
        except Exception as exc:
            failures.append(f'{sector.sector_id}: {type(exc).__name__}: {exc}')
            if getattr(exc, 'stop_batch', False):
                break
    if invalid:
        p = Path(quarantine); p.parent.mkdir(parents=True, exist_ok=True)
        with p.open('a', encoding='utf-8') as f:
            for item in invalid: f.write(json.dumps(item, ensure_ascii=False, default=str)+'\n')
    db = repo.db
    db.execute('BEGIN TRANSACTION')
    try:
        for s in chosen:
            db.execute('''INSERT INTO sector_info VALUES (?,?,?,?,?,?) ON CONFLICT(source,sector_type,sector_id) DO UPDATE SET sector_name=excluded.sector_name,last_seen=excluded.last_seen''',[s.source,s.sector_type,s.sector_id,s.sector_name,started.date(),started.date()])
        for row in bars:
            db.execute('''INSERT INTO sector_daily VALUES ('''+','.join('?' for _ in COLUMNS)+''') ON CONFLICT(source,sector_type,sector_id,trade_date) DO UPDATE SET sector_name=excluded.sector_name, open=excluded.open, high=excluded.high, low=excluded.low, close=excluded.close, pct_change=excluded.pct_change, pct_method=excluded.pct_method, volume=excluded.volume, amount=excluded.amount, fetched_at=excluded.fetched_at, available_at=excluded.available_at, status=excluded.status WHERE excluded.pct_change IS NOT NULL OR sector_daily.pct_change IS NULL''',[row.get(c) for c in COLUMNS])
        incomplete_days = []
        for day in dates:
            valid_ids = {
                row[0]
                for row in db.execute(
                    """SELECT DISTINCT sector_id FROM sector_daily
                       WHERE source=? AND sector_type=? AND trade_date=?
                         AND status='final' AND pct_change IS NOT NULL""",
                    [provider.source, sector_type, day],
                ).fetchall()
            }
            valid = len(valid_ids & current_sector_ids)
            if valid < len(sectors) * coverage_threshold or not is_final_date(day, started):
                incomplete_days.append(str(day))
            # A current directory is not a point-in-time historical universe.
            db.execute('''INSERT INTO sector_coverage VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(source,sector_type,trade_date) DO UPDATE SET expected_count=excluded.expected_count, valid_count=excluded.valid_count, universe_status=excluded.universe_status, batch_id=excluded.batch_id, as_of=excluded.as_of''',[provider.source,sector_type,day,len(sectors),valid,'universe_unknown',batch,started])
        db.execute('INSERT INTO sync_batch VALUES (?,?,?,?,?,?,?,?,?,?,?)',[batch,provider.source,sector_type,dates[-1],started,datetime.now(SHANGHAI),len(chosen),successful_sectors + skipped_sectors,len(failures),'incomplete' if failures or invalid or incomplete_days else 'complete',('; '.join(failures) + ('; incomplete dates: ' + ', '.join(incomplete_days) if incomplete_days else ''))[:4000]])
        db.execute('COMMIT')
    except Exception:
        db.execute('ROLLBACK')
        raise
    return {'batch_id':batch,'bars':len(bars),'fetched_sectors':fetched_sectors,'skipped_sectors':skipped_sectors,'failures':failures,'quarantined':len(invalid),'incomplete_dates':incomplete_days}
