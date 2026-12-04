import argparse
import json
import time
from datetime import date, datetime
from pathlib import Path
from .config import Config
from .services.calendar import SHANGHAI, trading_dates, selected_dates
from .services.sync import sync
from .storage.repository import SectorRepository


def main(argv=None):
    parser = argparse.ArgumentParser(description='A 股热点轮动')
    sub = parser.add_subparsers(dest='command', required=True)
    for command in ('probe', 'sync', 'rank', 'snapshot'):
        p = sub.add_parser(command)
        p.add_argument('--source', choices=['tdx'], default='tdx')
        if command in ('sync', 'rank'):
            p.add_argument('--type', choices=['concept','industry'], default='concept')
            p.add_argument('--days', type=int, default=60 if command == 'sync' else 20)
            p.add_argument('--start', type=date.fromisoformat)
            p.add_argument('--end', type=date.fromisoformat, default=datetime.now(SHANGHAI).date())
        if command == 'snapshot':
            p.add_argument('--type', choices=['concept','industry'], default='concept')
            p.add_argument('--watch', action='store_true', help='交易时段内按固定周期持续采集')
            p.add_argument('--interval', type=int, default=300, help='持续采集间隔（秒，默认 300）')
        if command == 'sync': p.add_argument('--sector', action='append')
        if command == 'rank': p.add_argument('--top', type=int, default=20)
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
    if args.command == 'rank' and not Path(cfg.db_path).exists():
        raise SystemExit('数据库不存在，请先同步数据')
    repo = SectorRepository(cfg.db_path, read_only=args.command == 'rank')
    try:
        if args.command == 'rank':
            if args.top < 1: parser.error('top 必须为正数')
            dates = repo.available_dates(args.source,args.type,args.end,args.days,args.start)
            if not dates: raise SystemExit('指定范围内没有已同步交易日')
            print(repo.rank(args.source,args.type,dates[0],dates[-1],args.top).to_string(index=False))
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

if __name__ == '__main__': main()
