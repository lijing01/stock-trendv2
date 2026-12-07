import argparse
import csv
import json
import math
import time
from datetime import date, datetime
from pathlib import Path
from .config import Config
from .services.calendar import SHANGHAI, trading_dates, selected_dates, is_final_date
from .services.sync import sync
from .storage.repository import SectorRepository


def main(argv=None):
    parser = argparse.ArgumentParser(description='A 股热点轮动')
    sub = parser.add_subparsers(dest='command', required=True)
    for command in ('probe', 'sync', 'rank', 'snapshot', 'heat'):
        p = sub.add_parser(command)
        p.add_argument('--source', choices=['tdx'], default='tdx')
        if command in ('sync', 'rank', 'heat'):
            p.add_argument('--type', choices=['concept','industry'], default='concept')
            if command != 'heat':
                p.add_argument('--days', type=int, default=60 if command == 'sync' else 20)
                p.add_argument('--start', type=date.fromisoformat)
            p.add_argument('--end', type=date.fromisoformat, default=datetime.now(SHANGHAI).date())
        if command == 'snapshot':
            p.add_argument('--type', choices=['concept','industry'], default='concept')
            p.add_argument('--watch', action='store_true', help='交易时段内按固定周期持续采集')
            p.add_argument('--interval', type=int, default=300, help='持续采集间隔（秒，默认 300）')
        if command == 'sync': p.add_argument('--sector', action='append')
        if command == 'rank': p.add_argument('--top', type=int, default=20)
        if command == 'heat':
            p.add_argument('--calendar', type=Path, required=True, help='含 trade_date 列的交易日 CSV')
            p.add_argument('--benchmark', type=Path, required=True, help='含 trade_date,close,available_at 列的基准 CSV')
            p.add_argument('--benchmark-name', required=True)
            p.add_argument('--breadth', type=Path, help='可选；含成分股广度及 available_at 的 CSV')
            p.add_argument('--model', choices=['full_v1','light_v1'], default='full_v1')
            p.add_argument('--known-at', type=datetime.fromisoformat, default=datetime.now(SHANGHAI))
            p.add_argument('--top', type=int, default=20)
    args = parser.parse_args(argv)
    if args.command == 'probe':
        from .providers.probe import probe
        probe(args.source)
        return
    if args.command in ('sync', 'rank') and (args.days < 1 or (args.start and args.start > args.end)):
        parser.error('日期范围或 days 无效')
    if args.command == 'snapshot' and args.interval < 1:
        parser.error('interval 必须为正数')
    provider = None
    if args.command in ('sync', 'snapshot'):
        from .providers import UnsupportedCapability, get_provider
        try:
            provider = get_provider(
                args.source, interval=Config().interval, retries=Config().retries
            )
        except UnsupportedCapability as exc:
            raise SystemExit(str(exc)) from exc
    cfg = Config(); cfg.prepare()
    if args.command in ('rank', 'heat') and not Path(cfg.db_path).exists():
        raise SystemExit('数据库不存在，请先同步数据')
    repo = SectorRepository(cfg.db_path, read_only=args.command == 'rank')
    try:
        if args.command == 'rank':
            if args.top < 1: parser.error('top 必须为正数')
            dates = repo.available_dates(args.source,args.type,args.end,args.days,args.start)
            if not dates: raise SystemExit('指定范围内没有已同步交易日')
            print(repo.rank(args.source,args.type,dates[0],dates[-1],args.top).to_string(index=False))
        elif args.command == 'heat':
            _run_heat(repo, args, cfg, parser)
        elif args.command == 'sync':
            calendar = trading_dates()
            dates = selected_dates(calendar, args.end, args.days, args.start)
            if not dates: raise SystemExit('指定范围内没有交易日')
            result = sync(repo, provider, args.type, dates, calendar, args.sector, coverage_threshold=cfg.coverage_threshold)
            print(json.dumps(result, ensure_ascii=False))
            if result['failures'] or result['quarantined'] or result['incomplete_dates']: raise SystemExit(1)
        else:
            from .services.intraday import capture_snapshot, is_trading_time

            calendar = trading_dates()
            captured = False
            while True:
                now = datetime.now(SHANGHAI)
                if not is_trading_time(now, calendar):
                    lunch_break = (
                        (now.hour == 11 and now.minute >= 30) or now.hour == 12
                    )
                    if args.watch and now.date() in set(calendar) and lunch_break:
                        time.sleep(max(1, int((now.replace(hour=13, minute=0, second=0, microsecond=0) - now).total_seconds())))
                        continue
                    if args.watch and captured:
                        break
                    raise SystemExit('当前不在交易日交易时段，未采集盘中快照')
                result = capture_snapshot(
                    repo, provider, args.type, calendar,
                    coverage_threshold=cfg.coverage_threshold,
                )
                print(json.dumps(result, ensure_ascii=False))
                if result.get('stop_batch'):
                    raise SystemExit('数据源限流，已记录失败批次并停止采集')
                captured = True
                if not args.watch:
                    if result['status'] != 'complete':
                        raise SystemExit(1)
                    break
                time.sleep(args.interval)
    finally: repo.close()


def _csv_rows(path):
    with path.open(encoding='utf-8-sig', newline='') as stream:
        return list(csv.DictReader(stream))


def _aware_datetime(value, field):
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise SystemExit(f'{field} 必须包含时区')
    return parsed.astimezone(SHANGHAI)


def _optional_float(value):
    if value in (None, ''):
        return None
    parsed = float(value)
    return parsed if math.isfinite(parsed) else None


def _run_heat(repo, args, cfg, parser):
    from .services.scoring import BenchmarkDaily, SectorDaily, SectorSeries, score_hotspots

    if args.top < 1:
        parser.error('top 必须为正数')
    known_at = _aware_datetime(args.known_at, 'known-at')
    if known_at > datetime.now(SHANGHAI):
        raise SystemExit('known-at 不能晚于当前时间')
    if not is_final_date(args.end, known_at):
        raise SystemExit('end 在 known-at 时尚未收盘')
    calendar_rows = _csv_rows(args.calendar)
    if not calendar_rows or 'trade_date' not in calendar_rows[0]:
        raise SystemExit('交易日历 CSV 必须包含 trade_date 列')
    calendar_values = [date.fromisoformat(row['trade_date']) for row in calendar_rows]
    if len(calendar_values) != len(set(calendar_values)):
        raise SystemExit('交易日历存在重复日期')
    calendar = sorted(calendar_values)
    if args.end not in calendar:
        raise SystemExit('end 不在给定交易日历中')
    end_index = calendar.index(args.end)
    if end_index < 22:
        raise SystemExit('V3 至少需要截至 end 的 23 个交易日')
    window = calendar[end_index - 22:end_index + 1]

    history = repo.scoring_history(args.source, args.type, window, as_of=known_at)
    present_dates = {value.date() if hasattr(value, 'date') else value for value in history.trade_date}
    missing_dates = [day for day in window if day not in present_dates]
    if missing_dates:
        raise SystemExit('收盘数据缺少交易日，拒绝压缩窗口: ' + ','.join(map(str, missing_dates)))
    date_meta = history.groupby('trade_date', dropna=False).first()
    incomplete = []
    for day, row in date_meta.iterrows():
        expected = row['expected_count']
        actual = int((history.trade_date == day).sum())
        coverage = None if expected is None or expected != expected or expected <= 0 else actual / expected
        if coverage is None or coverage < cfg.coverage_threshold:
            incomplete.append(str(day.date() if hasattr(day, 'date') else day))
    if incomplete:
        raise SystemExit('以下交易日覆盖率不足，拒绝评分: ' + ','.join(incomplete))

    benchmark_rows = _csv_rows(args.benchmark)
    required = {'trade_date', 'close', 'available_at'}
    if not benchmark_rows or not required.issubset(benchmark_rows[0]):
        raise SystemExit('基准 CSV 必须包含 trade_date,close,available_at 列')
    benchmark_by_date = {}
    benchmark_seen = set()
    for row in benchmark_rows:
        day = date.fromisoformat(row['trade_date'])
        if day in benchmark_seen:
            raise SystemExit(f'基准 CSV 存在重复日期: {day}')
        benchmark_seen.add(day)
        available_at = _aware_datetime(row['available_at'], 'benchmark.available_at')
        if day in window and available_at <= known_at:
            benchmark_by_date[day] = BenchmarkDaily(day, _optional_float(row['close']))
    benchmark_required = {window[-1], window[-6], window[-11]}
    if not benchmark_required.issubset(benchmark_by_date):
        raise SystemExit('基准缺少 R5/R10 所需且在 known-at 前可见的收盘数据')

    breadth = {}
    breadth_seen = set()
    if args.breadth:
        breadth_rows = _csv_rows(args.breadth)
        required = {'trade_date', 'sector_id', 'rising_member_ratio',
                    'above_ma10_member_ratio', 'breadth_coverage', 'available_at'}
        if not breadth_rows or not required.issubset(breadth_rows[0]):
            raise SystemExit('广度 CSV 字段不完整')
        for row in breadth_rows:
            if date.fromisoformat(row['trade_date']) != args.end:
                continue
            if row['sector_id'] in breadth_seen:
                raise SystemExit(f"广度 CSV 存在重复板块: {row['sector_id']}")
            breadth_seen.add(row['sector_id'])
            if _aware_datetime(row['available_at'], 'breadth.available_at') <= known_at:
                breadth[row['sector_id']] = (
                    _optional_float(row['rising_member_ratio']),
                    _optional_float(row['above_ma10_member_ratio']),
                    _optional_float(row['breadth_coverage']),
                )

    sectors = []
    for sector_id, frame in history.groupby('sector_id', sort=True):
        frame = frame.sort_values('trade_date')
        name = str(frame.iloc[-1]['sector_name'])
        ratios = breadth.get(sector_id, (None, None, None))
        sectors.append(SectorSeries(
            args.source, args.type, sector_id, name,
            [SectorDaily(
                value.trade_date.date() if hasattr(value.trade_date, 'date') else value.trade_date,
                _optional_float(value.close), _optional_float(value.amount),
                _optional_float(value.pct_change),
            ) for value in frame.itertuples()],
            *ratios,
        ))
    scores = score_hotspots(
        sectors, list(benchmark_by_date.values()), window, as_of=args.end,
        model_version=args.model,
    )
    universe_statuses = sorted({str(value) for value in history.universe_status.dropna().unique()})
    universe_known = universe_statuses and universe_statuses == ['complete']
    rows = []
    for score in scores:
        missing = list(score.missing_factors)
        status = []
        if missing:
            status.append('missing_required_factor')
        if not universe_known:
            status.append('universe_unknown')
        if score.sector_id in breadth:
            status.append('external_breadth_pit_unverified')
        rows.append({
            'source': score.source, 'sector_type': score.sector_type,
            'sector_id': score.sector_id, 'trade_date': score.trade_date,
            'model_version': score.model_version, 'score': score.total_score,
            'rs_score': score.rs_score, 'persistence_score': score.persistence_score,
            'amount_score': score.amount_score, 'trend_score': score.trend_score,
            'breadth_score': score.breadth_score, 'stage': score.stage,
            'available_at': known_at,
            'raw_factors': {
                'benchmark_name': args.benchmark_name,
                'known_at': known_at.isoformat(), 'current_rank': score.current_rank,
                'r3': score.r3, 'r5_excess': score.r5_excess,
                'r10_excess': score.r10_excess,
                'persistence_count': score.persistence_count,
                'amount_ratio': score.amount_ratio,
                'rising_member_ratio': breadth.get(score.sector_id, (None, None, None))[0],
                'above_ma10_member_ratio': breadth.get(score.sector_id, (None, None, None))[1],
                'breadth_coverage': breadth.get(score.sector_id, (None, None, None))[2],
                'missing_factors': missing,
                'universe_statuses': universe_statuses,
            },
            'stage_evidence': list(score.stage_reasons),
            'data_status': '|'.join(status) if status else 'complete',
        })
    repo.upsert_heat_scores(rows)
    print(repo.heat_scores(args.source, args.type, args.end, args.model, args.top).to_string(index=False))

if __name__ == '__main__': main()
