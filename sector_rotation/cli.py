import argparse
import json
from datetime import date, datetime
from pathlib import Path
from .config import Config
from .services.calendar import SHANGHAI, trading_dates, selected_dates
from .services.sync import sync
from .storage.repository import SectorRepository


def main(argv=None):
    parser = argparse.ArgumentParser(description='A 股热点轮动（P0）')
    sub = parser.add_subparsers(dest='command', required=True)
    for command in ('probe', 'sync', 'rank'):
        p = sub.add_parser(command)
        p.add_argument('--source', choices=['ths','em'], default='ths')
        if command != 'probe':
            p.add_argument('--type', choices=['concept','industry'], default='concept')
            p.add_argument('--days', type=int, default=60 if command == 'sync' else 20)
            p.add_argument('--start', type=date.fromisoformat)
            p.add_argument('--end', type=date.fromisoformat, default=datetime.now(SHANGHAI).date())
        if command == 'sync': p.add_argument('--sector', action='append')
        if command == 'rank': p.add_argument('--top', type=int, default=20)
    args = parser.parse_args(argv)
    if args.command == 'probe':
        from .providers.probe import probe
        probe(args.source)
        return
    if args.days < 1 or (args.start and args.start > args.end): parser.error('日期范围或 days 无效')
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
        else:
            from .providers import get_provider
            calendar = trading_dates()
            dates = selected_dates(calendar, args.end, args.days, args.start)
            if not dates: raise SystemExit('指定范围内没有交易日')
            provider = get_provider(args.source, interval=cfg.interval, retries=cfg.retries)
            result = sync(repo, provider, args.type, dates, calendar, args.sector, coverage_threshold=cfg.coverage_threshold)
            print(json.dumps(result, ensure_ascii=False))
            if result['failures'] or result['quarantined'] or result['incomplete_dates']: raise SystemExit(1)
    finally: repo.close()

if __name__ == '__main__': main()
