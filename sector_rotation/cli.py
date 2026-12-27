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
    for command in ('probe', 'sync', 'rank', 'snapshot', 'heat', 'members-sync', 'kline-backfill', 'benchmark-sync', 'select', 'regime', 'sector-capital', 'watch-replay'):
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
        if command == 'members-sync':
            p.add_argument('--date', type=date.fromisoformat, default=datetime.now(SHANGHAI).date(), help='收盘交易日（YYYY-MM-DD）')
            p.add_argument('--calendar', type=Path, help='可选；含 trade_date 列的交易日 CSV，省略则使用在线交易日历')
            p.add_argument('--bars', type=int, default=180, help='个股日线拉取根数（默认 180，满足 120 日 K 线与 MA60 预热）')
            p.add_argument('--raw-dir', type=Path, help='可选；保存当日点时成分股原始 JSON 快照目录')
            p.add_argument('--max-sectors', type=int, help='可选；仅调试用，限制每类采集板块数量')
            p.add_argument('--allow-intraday-probe', action='store_true', help='仅调试用，允许 16:00 前探测采集')
            p.add_argument('--full-refresh', action='store_true', help='跳过增量模式，强制全窗口重拉所有成分股日线与前复权序列')
        if command == 'kline-backfill':
            p.add_argument('--date', type=date.fromisoformat, default=datetime.now(SHANGHAI).date(), help='截止交易日（YYYY-MM-DD）')
            p.add_argument('--bars', type=int, default=180, help='目标日线根数（默认 180 = 120 日展示 + 60 日均线预热）')
            p.add_argument('--min-bars', type=int, help='可选；已达标判定阈值（默认 max(65, bars - 15)）')
            p.add_argument('--db', type=Path, help='可选；指定 DuckDB 数据库路径（默认使用 Config.db_path）')
            p.add_argument('--codes', help='可选；逗号分隔的个股代码白名单（如 000001,600519）')
            p.add_argument('--limit', type=int, help='可选；本次最多回补的股票数量（断点续补友好）')
            p.add_argument('--chunk-size', type=int, default=100, help='每批落库条数（默认 100）')
            p.add_argument('--force', action='store_true', help='忽略已有根数与 QFQ 覆盖，强制重拉目标股票')
            p.add_argument('--json', action='store_true', dest='as_json', help='以 JSON 格式输出')
            p.add_argument('--output', type=Path, help='可选；输出回补与复权校验 JSON 报告路径')
        if command == 'benchmark-sync':
            p.add_argument('--code', default='000300', help='宽基指数代码（默认 000300 沪深300）')
            p.add_argument('--market', type=int, choices=[0, 1], default=1, help='市场代码（1=上交所，0=深交所；000300 用 1）')
            p.add_argument('--bars', type=int, default=120, help='拉取日线根数（默认 120）')
            p.add_argument('--output', type=Path, default=Path('data/benchmark_csi300.csv'), help='输出 CSV 路径')
            p.add_argument('--allow-intraday', action='store_true', help='允许包含当日未过 16:00 的盘中条（仅调试用）')
        if command == 'select':
            p.add_argument('--end', type=date.fromisoformat, default=datetime.now(SHANGHAI).date())
            p.add_argument('--calendar', type=Path, required=True, help='含 trade_date 列的交易日 CSV')
            p.add_argument('--benchmark', type=Path, required=True, help='含 trade_date,close,available_at 列的基准 CSV')
            p.add_argument('--benchmark-name', default='configured_benchmark')
            p.add_argument('--known-at', type=datetime.fromisoformat, default=datetime.now(SHANGHAI))
            p.add_argument('--allow-static-members-replay', action='store_true', help='显式允许历史缺快照时使用静态成分股回放（强制标注 static_members_replay）')
            p.add_argument('--output', type=Path, help='可选；输出机读 JSON 路径')
            p.add_argument('--top', type=int, default=20)
        if command == 'regime':
            p.add_argument('--date', type=date.fromisoformat, default=datetime.now(SHANGHAI).date(), help='收盘交易日（YYYY-MM-DD）')
            p.add_argument('--db', type=Path, help='可选；指定 DuckDB 数据库路径（默认使用 Config.db_path）')
            p.add_argument('--calendar', type=Path, help='可选；含 trade_date 列的交易日 CSV，省略则使用在线交易日历')
            p.add_argument('--known-at', type=datetime.fromisoformat, default=datetime.now(SHANGHAI), help='PIT 信息截止时间（含时区）')
            p.add_argument('--zt-mode', choices=['tdx_v1', 'legacy'], help='涨停情绪公式口径（默认 tdx_v1）')
            p.add_argument('--persist', action='store_true', help='将已收盘确认评分持久化写入 market_regime_daily')
            p.add_argument('--json', action='store_true', dest='as_json', help='以 JSON 格式输出')
            p.add_argument('--output', type=Path, help='可选；输出机读 JSON 路径')
        if command == 'sector-capital':
            p.add_argument('--mode', choices=['close', 'intraday'], default='close', help='close=收盘历史，intraday=盘中实时聚合')
            p.add_argument('--date', type=date.fromisoformat, default=datetime.now(SHANGHAI).date(), help='交易日（YYYY-MM-DD）')
            p.add_argument('--type', choices=['industry', 'concept', 'all'], default='all', help='板块类型')
            p.add_argument('--db', type=Path, help='可选；指定 DuckDB 数据库路径（默认使用 Config.db_path）')
            p.add_argument('--known-at', type=datetime.fromisoformat, default=datetime.now(SHANGHAI), help='PIT 信息截止时间（含时区）')
            p.add_argument('--top', type=int, default=15, help='每类输出净流入前 N 板块（默认 15）')
            p.add_argument('--persist', action='store_true', help='close 写入 sector_capital_daily（配合 --judge 同步写入 sector_capital_role_daily）；intraday 写入 sector_capital_intraday')
            p.add_argument('--live', action='store_true', help='实时拉取全A行情聚合（intraday 默认实时）')
            p.add_argument('--judge', action='store_true', help='运行 M4-2 五类角色、实时发酵/升温/资金先行与演化标签判定并输出规则证据')
            p.add_argument('--html-output', type=Path, help='可选；配合 --judge 输出独立 M4-3 板块资金 HTML 报告路径')
            p.add_argument('--json', action='store_true', dest='as_json', help='以 JSON 格式输出')
            p.add_argument('--output', type=Path, help='可选；输出机读 JSON 路径')
        if command == 'watch-replay':
            p.add_argument('--db', type=Path, help='可选；指定 DuckDB 数据库路径（默认使用 Config.db_path）')
            p.add_argument('--study', action='store_true', help='运行完整 P0/P1/P2 盈亏比改进单变量对照与滚动验证研究')
            p.add_argument('--include-trades', action='store_true', help='回放输出包含逐笔交易明细与 P0 净收益统计')
            p.add_argument('--tuning-ratio', type=float, default=0.65, help='调参区间占比（默认 0.65）')
            p.add_argument('--min-rr', type=float, default=1.0, help='空间风险比过滤阈值（默认 1.0）')
            p.add_argument('--cost-bps', type=float, default=20.0, help='主统计往返总摩擦成本基点（默认 20，同时输出 0/20/40）')
            p.add_argument('--bootstrap', type=int, default=2000, help='配对分块重采样次数（默认 2000）')
            p.add_argument('--seed', type=int, default=42, help='重采样随机种子（默认 42）')
            p.add_argument('--json', action='store_true', dest='as_json', help='以 JSON 格式输出')
            p.add_argument('--output', type=Path, help='可选；输出机读 JSON 路径')
    args = parser.parse_args(argv)
    if args.command == 'probe':
        from .providers.probe import probe
        probe(args.source)
        return
    if args.command == 'benchmark-sync':
        from .services.benchmark_sync import sync_benchmark_csv
        try:
            result = sync_benchmark_csv(
                args.output,
                code=args.code,
                market=args.market,
                bars=args.bars,
                allow_intraday=args.allow_intraday,
            )
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if args.command in ('sync', 'rank') and (args.days < 1 or (args.start and args.start > args.end)):
        parser.error('日期范围或 days 无效')
    if args.command == 'snapshot' and args.interval < 1:
        parser.error('interval 必须为正数')
    cfg = Config()
    provider = None
    if args.command in ('sync', 'snapshot'):
        from .providers import UnsupportedCapability, get_provider
        try:
            req_interval = cfg.tdx_request_interval if args.source == 'tdx' else cfg.interval
            req_retries = cfg.tdx_request_retries if args.source == 'tdx' else cfg.retries
            provider = get_provider(
                args.source, interval=req_interval, retries=req_retries
            )
        except UnsupportedCapability as exc:
            raise SystemExit(str(exc)) from exc
    cfg.prepare()
    db_path = str(args.db) if getattr(args, 'db', None) is not None else cfg.db_path
    if args.command == 'watch-replay':
        if not Path(db_path).exists():
            raise SystemExit('数据库不存在，请先同步数据')
        _run_watch_replay(db_path, args)
        return
    if args.command in ('rank', 'heat', 'select', 'regime', 'sector-capital') and not Path(db_path).exists():
        raise SystemExit('数据库不存在，请先同步数据')
    read_only = (
        args.command in ('rank', 'select')
        or (args.command in ('regime', 'sector-capital') and not getattr(args, 'persist', False))
    )
    repo = SectorRepository(db_path, read_only=read_only)
    try:
        if args.command == 'rank':
            if args.top < 1: parser.error('top 必须为正数')
            dates = repo.available_dates(args.source,args.type,args.end,args.days,args.start)
            if not dates: raise SystemExit('指定范围内没有已同步交易日')
            print(repo.rank(args.source,args.type,dates[0],dates[-1],args.top).to_string(index=False))
        elif args.command == 'heat':
            _run_heat(repo, args, cfg, parser)
        elif args.command == 'members-sync':
            _run_members_sync(repo, args)
        elif args.command == 'kline-backfill':
            _run_kline_backfill(repo, args, cfg)
        elif args.command == 'select':
            _run_select(repo, args, cfg, parser)
        elif args.command == 'regime':
            _run_regime(repo, args, cfg)
        elif args.command == 'sector-capital':
            _run_sector_capital(repo, args, cfg)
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
    finally:
        if provider is not None and hasattr(provider, 'close'):
            provider.close()
        repo.close()


def _csv_rows(path):
    with path.open(encoding='utf-8-sig', newline='') as stream:
        return list(csv.DictReader(stream))


def _aware_datetime(value, field):
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise SystemExit(f'{field} 必须包含时区')
    return parsed.astimezone(SHANGHAI)


def _is_missing(value):
    if value is None or (isinstance(value, str) and value == ''):
        return True
    if isinstance(value, float):
        return not math.isfinite(value)
    try:
        import pandas as pd
        return bool(pd.isna(value))
    except (ImportError, TypeError, ValueError):
        return False


def _optional_float(value):
    if _is_missing(value):
        return None
    parsed = float(value)
    return parsed if math.isfinite(parsed) else None


def _optional_int(value):
    if _is_missing(value):
        return None
    return int(value)


def _optional_bool(value):
    if _is_missing(value):
        return None
    return bool(value)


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


def _load_calendar_csv(path):
    calendar_rows = _csv_rows(path)
    if not calendar_rows or 'trade_date' not in calendar_rows[0]:
        raise SystemExit('交易日历 CSV 必须包含 trade_date 列')
    calendar_values = [date.fromisoformat(row['trade_date']) for row in calendar_rows]
    if len(calendar_values) != len(set(calendar_values)):
        raise SystemExit('交易日历存在重复日期')
    return sorted(calendar_values)


def _run_members_sync(repo, args):
    from .services.members_sync import sync_members_and_stocks

    calendar = _load_calendar_csv(args.calendar) if args.calendar else trading_dates()
    try:
        result = sync_members_and_stocks(
            repo,
            trade_date=args.date,
            trading_days=calendar,
            source=args.source,
            bars=args.bars,
            raw_snapshot_dir=args.raw_dir,
            allow_intraday_probe=args.allow_intraday_probe,
            max_sectors=args.max_sectors,
            full_refresh=getattr(args, 'full_refresh', False),
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result.get('failures'):
        raise SystemExit(1)


def _df_to_sector_series(frame, source, sector_type):
    from .services.scoring import SectorDaily, SectorSeries

    series = []
    if frame.empty:
        return series
    for sector_id, sub in frame.groupby('sector_id', sort=True):
        sub = sub.sort_values('trade_date')
        name = str(sub.iloc[-1]['sector_name'])
        bars = [
            SectorDaily(
                row.trade_date.date() if hasattr(row.trade_date, 'date') else row.trade_date,
                _optional_float(row.close),
                _optional_float(row.amount),
                _optional_float(row.pct_change),
            )
            for row in sub.itertuples()
        ]
        series.append(SectorSeries(source, sector_type, str(sector_id), name, tuple(bars)))
    return series


def _df_to_members_map(frame):
    mapping = {}
    if frame.empty:
        return mapping
    for row in frame.itertuples():
        mapping.setdefault(str(row.sector_id), []).append(str(row.stock_code))
    return mapping


def _df_to_stock_bars(frame):
    from .services.breadth import StockDailyBar

    mapping = {}
    if frame.empty:
        return mapping
    for row in frame.itertuples():
        day = row.trade_date.date() if hasattr(row.trade_date, 'date') else row.trade_date
        list_dt = getattr(row, 'list_date', None)
        if _is_missing(list_dt):
            list_dt = None
        elif hasattr(list_dt, 'date'):
            list_dt = list_dt.date()
        elif str(list_dt) in ('None', 'NaT', 'nan', ''):
            list_dt = None
        stock_name = None if _is_missing(row.stock_name) or str(row.stock_name) in ('None', 'nan', '<NA>') else str(row.stock_name)
        bar = StockDailyBar(
            stock_code=str(row.stock_code),
            trade_date=day,
            open=_optional_float(row.open),
            high=_optional_float(row.high),
            low=_optional_float(row.low),
            close=_optional_float(row.close),
            pre_close=_optional_float(row.pre_close),
            volume=_optional_float(row.volume),
            amount=_optional_float(row.amount),
            pct_change=_optional_float(row.pct_change),
            stock_name=stock_name,
            market=_optional_int(row.market),
            is_st=_optional_bool(row.is_st),
            is_suspended=_optional_bool(row.is_suspended),
            is_limit_up=_optional_bool(row.is_limit_up),
            is_limit_down=_optional_bool(row.is_limit_down),
            list_date=list_dt,
            qfq_open=_optional_float(getattr(row, 'qfq_open', None)),
            qfq_high=_optional_float(getattr(row, 'qfq_high', None)),
            qfq_low=_optional_float(getattr(row, 'qfq_low', None)),
            qfq_close=_optional_float(getattr(row, 'qfq_close', None)),
            adj_factor=_optional_float(getattr(row, 'adj_factor', None)),
        )
        mapping.setdefault(str(row.stock_code), []).append(bar)
    return mapping


def _run_select(repo, args, cfg, parser):
    from .services.scoring import BenchmarkDaily
    from .services.stock_selector import build_dual_sector_selection

    if args.top < 1:
        parser.error('top 必须为正数')
    known_at = _aware_datetime(args.known_at, 'known-at')
    if known_at > datetime.now(SHANGHAI):
        raise SystemExit('known-at 不能晚于当前时间')
    if not is_final_date(args.end, known_at):
        raise SystemExit('end 在 known-at 时尚未收盘')

    calendar = _load_calendar_csv(args.calendar)
    if args.end not in calendar:
        raise SystemExit('end 不在给定交易日历中')
    end_idx = calendar.index(args.end)
    if end_idx < 22:
        raise SystemExit('双板块选股至少需要截至 end 的 23 个交易日')
    sector_window = calendar[max(0, end_idx - 44):end_idx + 1]
    stock_window = calendar[max(0, end_idx - max(cfg.stock_min_listing_bars, 65)):end_idx + 1]

    concept_df = repo.scoring_history(args.source, 'concept', sector_window, as_of=known_at)
    industry_df = repo.scoring_history(args.source, 'industry', sector_window, as_of=known_at)
    if concept_df.empty or industry_df.empty:
        raise SystemExit('缺少概念或行业收盘日线数据，请先同步')

    c_members_df, c_pit = repo.sector_members_on_date(
        args.source, 'concept', args.end, as_of=known_at,
        allow_static_members_replay=args.allow_static_members_replay,
    )
    i_members_df, i_pit = repo.sector_members_on_date(
        args.source, 'industry', args.end, as_of=known_at,
        allow_static_members_replay=args.allow_static_members_replay,
    )
    if c_pit == 'missing_pit_members' or i_pit == 'missing_pit_members':
        raise SystemExit(
            f'{args.end.isoformat()} 缺少点时板块成分股快照（严禁静默使用当前成分股回填）；'
            '请先执行 members-sync，或显式传入 --allow-static-members-replay 进行研究回放'
        )
    pit_status = 'static_members_replay' if 'static_members_replay' in (c_pit, i_pit) else 'pit_exact'

    benchmark_rows = _csv_rows(args.benchmark)
    required = {'trade_date', 'close', 'available_at'}
    if not benchmark_rows or not required.issubset(benchmark_rows[0]):
        raise SystemExit('基准 CSV 必须包含 trade_date,close,available_at 列')
    benchmark = []
    seen_bench = set()
    for row in benchmark_rows:
        day = date.fromisoformat(row['trade_date'])
        if day in seen_bench:
            raise SystemExit(f'基准 CSV 存在重复日期: {day}')
        seen_bench.add(day)
        if _aware_datetime(row['available_at'], 'benchmark.available_at') <= known_at and day <= args.end:
            benchmark.append(BenchmarkDaily(day, _optional_float(row['close'])))

    stock_df = repo.stock_daily_history(args.source, stock_window, as_of=known_at)
    payload = build_dual_sector_selection(
        trade_date=args.end,
        trading_days=calendar[:end_idx + 1],
        concept_series=_df_to_sector_series(concept_df, args.source, 'concept'),
        industry_series=_df_to_sector_series(industry_df, args.source, 'industry'),
        benchmark=sorted(benchmark, key=lambda item: item.trade_date),
        concept_members=_df_to_members_map(c_members_df),
        industry_members=_df_to_members_map(i_members_df),
        stock_bars_by_code=_df_to_stock_bars(stock_df),
        config=cfg,
        pit_status=pit_status,
        known_at=known_at,
        report_status='close',
        source=args.source,
    )
    payload['candidate_stocks'] = payload['candidate_stocks'][:args.top]
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding='utf-8')
    print(text)


def _run_regime(repo, args, cfg):
    from .services.market_regime import build_close_market_regime

    known_at = _aware_datetime(args.known_at, 'known-at')
    calendar = _load_calendar_csv(args.calendar) if args.calendar else None
    payload = build_close_market_regime(
        repo,
        args.date,
        trading_days=calendar,
        known_at=known_at,
        config=cfg,
        source=args.source,
        zt_mode=args.zt_mode,
        persist=bool(args.persist),
    )
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding='utf-8')
    if args.as_json:
        print(text)
        return
    scores = payload['scores']
    fb = payload['zt_feedback']
    lines = [
        f"日期: {payload['trade_date']}  模型: {payload['model_version']}  状态: {payload['data_status']} ({payload['research_status']})",
        f"综合总分: {payload['total_score']:.1f}  分档: {payload['regime_label']}",
        f"五维得分: 大盘趋势 {scores['index_trend']:.1f} | 全A成交额 {scores['volume']:.1f} | 赚钱效应 {scores['breadth']:.1f} | 涨停情绪 {scores['zt_emotion']:.1f} | 主力资金 {scores['capital'] if scores['capital'] is not None else '缺失(light_v1)'}",
        f"昨涨停反馈: 样本 {fb['prev_zt_count']}(有效{fb['valid_count']}) | 中位数 {fb['median_pct']}% | 正收益 {round((fb['positive_ratio'] or 0) * 100, 1)}% | 晋级 {fb['promoted_count']} | 跌停 {fb['limit_down_count']}",
        f"观察提示: {payload['advice']}",
    ]
    print('\n'.join(lines))


def _run_sector_capital(repo, args, cfg):
    from .services.intraday_selection import fetch_intraday_market_snapshot
    from .services.sector_capital import (
        SECTOR_TYPES,
        build_intraday_sector_capital_snapshot,
        sync_sector_capital_close_snapshot,
    )
    from .services.sector_capital_judge import (
        ROLE_LABELS,
        ROLE_PRIORITY,
        SIGNAL_CAPITAL_LEADING,
        SIGNAL_FERMENTING,
        SIGNAL_WARMING,
        evaluate_close_sector_capital_judgment,
        evaluate_intraday_sector_capital_judgment,
    )

    known_at = _aware_datetime(args.known_at, 'known-at')
    req_types = SECTOR_TYPES if args.type == 'all' else (args.type,)
    run_judge = bool(getattr(args, 'judge', False))
    html_output = getattr(args, 'html_output', None)
    judged_for_html = None
    quotes_for_html = None

    if args.mode == 'intraday':
        snap = fetch_intraday_market_snapshot(trade_date=args.date, now=known_at)
        quotes_for_html = snap.stock_quotes
        batch = build_intraday_sector_capital_snapshot(
            repo,
            snap,
            trade_date=args.date,
            source=args.source,
            as_of=known_at,
            config=cfg,
            persist_intraday=bool(args.persist),
        )
        if run_judge:
            judged = evaluate_intraday_sector_capital_judgment(
                repo,
                batch,
                stock_quotes=snap.stock_quotes,
                source=args.source,
                as_of=known_at,
                config=cfg,
            )
            judged_for_html = judged
            payload = judged.to_dict(top_n=args.top)
        else:
            payload = batch.to_dict(top_n=args.top)
    elif run_judge and not args.live and (
        not args.persist
        or any(
            repo.sector_capital_on_date(args.source, stype, args.date, as_of=known_at)
            for stype in SECTOR_TYPES
        )
    ):
        judged, role_persist = evaluate_close_sector_capital_judgment(
            repo,
            trade_date=args.date,
            source=args.source,
            as_of=known_at,
            config=cfg,
            persist=bool(args.persist),
        )
        if judged is None:
            raise SystemExit(f"未能生成收盘板块角色判定：{role_persist.get('reason')}")
        judged_for_html = judged
        payload = judged.to_dict(top_n=args.top)
        if args.persist:
            payload['role_persist_result'] = role_persist
    elif args.persist or args.live:
        batch, persist_res = sync_sector_capital_close_snapshot(
            repo,
            trade_date=args.date,
            now=known_at,
            source=args.source,
            config=cfg,
            persist=bool(args.persist),
        )
        if batch is None:
            raise SystemExit(f"未能生成收盘板块资金：{persist_res.get('reason')}")
        if run_judge:
            judged, role_persist = evaluate_close_sector_capital_judgment(
                repo,
                trade_date=args.date,
                batch=batch,
                source=args.source,
                as_of=known_at,
                config=cfg,
                persist=bool(args.persist),
            )
            judged_for_html = judged
            payload = judged.to_dict(top_n=args.top) if judged is not None else batch.to_dict(top_n=args.top)
            payload['role_persist_result'] = role_persist
        else:
            payload = batch.to_dict(top_n=args.top)
        payload['persist_result'] = persist_res
    else:
        types_payload = {}
        for stype in req_types:
            rows = repo.sector_capital_on_date(args.source, stype, args.date, as_of=known_at)
            types_payload[stype] = {
                'sector_count': len(rows),
                'sectors': rows[:args.top],
            }
        payload = {
            'source': args.source,
            'trade_date': args.date.isoformat(),
            'mode': 'close',
            'types': types_payload,
        }

    if html_output is not None:
        if judged_for_html is None:
            raise SystemExit('--html-output 需配合 --judge 使用')
        from .services.sector_capital_report import (
            build_sector_capital_report_payload,
            extract_resonance_scores,
            render_standalone_sector_capital_html,
        )
        from .services.stock_chart import build_stock_chart_bundle

        res_scores = extract_resonance_scores(repo=repo, trade_date=args.date, source=args.source)
        report_payload = build_sector_capital_report_payload(
            judged_for_html,
            quote_records=quotes_for_html,
            resonance_scores=res_scores,
            repo=repo,
            as_of=known_at,
        )
        chart_codes = sorted((report_payload.get('stocks') or {}).keys())
        stock_charts = (
            build_stock_chart_bundle(
                repo,
                chart_codes,
                trade_date=args.date,
                as_of=known_at,
                source=args.source,
                max_bars=max(60, int(getattr(cfg, 'stock_chart_history_bars', 180))),
                intraday_quotes=quotes_for_html if args.mode == 'intraday' else None,
                report_status=args.mode,
            )
            if chart_codes
            else None
        )
        html_text = render_standalone_sector_capital_html(
            report_payload,
            stock_charts=stock_charts,
            generated_at=known_at,
            source_note=f"CLI sector-capital ({args.source} · {args.mode})",
        )
        html_output.parent.mkdir(parents=True, exist_ok=True)
        html_output.write_text(html_text, encoding='utf-8')

    text = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding='utf-8')
    if args.as_json:
        print(text)
        return
    if run_judge:
        for stype in req_types:
            tinfo = (payload.get('types') or {}).get(stype) or {}
            rc = tinfo.get('role_counts') or {}
            sc = tinfo.get('signal_counts') or {}
            role_summary = ' | '.join(
                f"{ROLE_LABELS[r]}:{rc.get(r, 0)}" for r in ROLE_PRIORITY
            )
            print(
                f"=== {stype.upper()} 判定 ({payload.get('trade_date')} · {payload.get('mode')}, "
                f"共 {tinfo.get('sector_count', 0)} 个, 历史最长 {tinfo.get('history_days_max', 0)} 日) ==="
            )
            print(
                f"角色分布: {role_summary} | 中性观察:{rc.get('neutral_watch', 0)} "
                f"(冲突消解:{tinfo.get('conflict_count', 0)})"
            )
            print(
                f"实时信号: 实时发酵:{sc.get(SIGNAL_FERMENTING, 0)} | "
                f"升温潜伏:{sc.get(SIGNAL_WARMING, 0)} | "
                f"资金先行:{sc.get(SIGNAL_CAPITAL_LEADING, 0)}"
            )
            for idx, s in enumerate((tinfo.get('sectors') or [])[:args.top], 1):
                m = s.get('metrics') or {}
                mn = m.get('main_net_amount_yi')
                eq = m.get('equal_weight_pct')
                ur = m.get('up_ratio')
                tags = ','.join(s.get('evolution_tag_labels') or [])
                sigs = [
                    lbl
                    for flag, lbl in (
                        (s.get('fermenting'), '发酵'),
                        (s.get('warming'), '升温'),
                        (s.get('capital_leading'), '先行'),
                    )
                    if flag
                ]
                extra = []
                if tags:
                    extra.append(f"演化:{tags}")
                if sigs:
                    extra.append(f"信号:{'/'.join(sigs)}")
                if s.get('conflict_resolved'):
                    extra.append(f"兼:{'/'.join(s.get('secondary_role_labels') or [])}")
                extra_s = f" [{' | '.join(extra)}]" if extra else ''
                print(
                    f"{idx:>2}. [{s.get('role_label')}] {s.get('sector_name')}({s.get('sector_id')}) "
                    f"净额:{f'{mn:+.2f}亿' if mn is not None else '—'} "
                    f"均涨:{f'{eq:+.2f}%' if eq is not None else '—'} "
                    f"上涨比:{f'{ur * 100:.1f}%' if ur is not None else '—'}{extra_s}"
                )
        return
    for stype in req_types:
        tinfo = (payload.get('types') or {}).get(stype) or {}
        print(f"=== {stype.upper()} ({payload.get('trade_date')} · {payload.get('mode')}, 共 {tinfo.get('sector_count', 0)} 个) ===")
        for idx, s in enumerate((tinfo.get('sectors') or [])[:args.top], 1):
            mn = s.get('main_net_amount_yi')
            if mn is None and s.get('main_net_amount') is not None:
                mn = round(float(s['main_net_amount']) / 1e8, 2)
            nr = s.get('net_inflow_ratio')
            eq = s.get('equal_weight_pct')
            ur = s.get('up_ratio')
            print(
                f"{idx:>2}. {s.get('sector_name')}({s.get('sector_id')}) "
                f"净额:{f'{mn:+.2f}亿' if mn is not None else '—'} "
                f"净占比:{f'{nr * 100:+.2f}%' if nr is not None else '—'} "
                f"均涨:{f'{eq:+.2f}%' if eq is not None else '—'} "
                f"上涨比:{f'{ur * 100:.1f}%' if ur is not None else '—'}"
            )


def _run_kline_backfill(repo, args, cfg):
    from .services.members_sync import backfill_stock_chart_history

    codes = None
    if args.codes:
        codes = [c.strip() for c in str(args.codes).split(',') if c.strip()]
    try:
        result = backfill_stock_chart_history(
            repo,
            trade_date=args.date,
            bars=args.bars,
            min_bars=args.min_bars,
            stock_codes=codes,
            limit=args.limit,
            force=args.force,
            chunk_size=args.chunk_size,
            source=args.source,
            config=cfg,
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc

    text = json.dumps(result, ensure_ascii=False, indent=2, default=str)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding='utf-8')
    if args.as_json:
        print(text)
        return
    audit = result.get('qfq_audit') or {}
    audited_total = sum(
        int(audit.get(k, 0))
        for k in ('verified', 'verified_with_ex_rights', 'partial_qfq_fallback_raw', 'missing_qfq_raw_only', 'anomaly')
    )
    print(
        f"K线回补完成 ({result.get('trade_date')}, 目标 {result.get('target_bars')} 日): "
        f"候选 {result.get('candidates')} / 待补 {result.get('requested')} / "
        f"本次回补 {result.get('updated')} / 跳过 {result.get('skipped_complete')} / "
        f"失败 {result.get('failed')} / 写入 {result.get('bars_written')} 行"
    )
    print(
        f"QFQ 复权校验 (已补 {audited_total} 只, ≥120日={audit.get('ge_120_bars', 0)}, ≥180日={audit.get('ge_180_bars', 0)}): "
        f"通过={audit.get('verified', 0)} | 含除权通过={audit.get('verified_with_ex_rights', 0)} | "
        f"部分回退={audit.get('partial_qfq_fallback_raw', 0)} | 缺失={audit.get('missing_qfq_raw_only', 0)} | "
        f"异常={audit.get('anomaly', 0)}"
    )
    if result.get('failed'):
        raise SystemExit(1)


def _run_watch_replay(db_path, args):
    from .services.volume_price_watch import (
        VolumePriceWatchConfig,
        replay_volume_price_watch_duckdb,
        run_payoff_study_duckdb,
    )

    watch_config = VolumePriceWatchConfig(enable_c=Config().vp_watch_c_enabled)
    if args.study:
        result = run_payoff_study_duckdb(
            db_path,
            source=args.source,
            config=watch_config,
            tuning_ratio=args.tuning_ratio,
            primary_cost_bps=args.cost_bps,
            min_space_risk_ratio=args.min_rr,
            n_bootstrap=args.bootstrap,
            bootstrap_seed=args.seed,
        )
    else:
        result = replay_volume_price_watch_duckdb(
            db_path,
            source=args.source,
            config=watch_config,
            tuning_ratio=args.tuning_ratio,
            include_trade_details=bool(args.include_trades),
        )

    text = json.dumps(result, ensure_ascii=False, indent=2, default=str)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding='utf-8')
    if args.as_json:
        print(text)
        return

    print(
        f"量价形态观察榜回放完成 | 数据截止: {result.get('data_cutoff_date')} | "
        f"配置版本: {result.get('config_version')} | 区间: {result.get('date_range')}"
    )
    if args.study and isinstance(result.get('variants'), dict):
        bps_key = f"{int(round(args.cost_bps))}bps"
        for sp in ('tuning', 'holdout'):
            print(f"\n=== {sp.upper()} ({bps_key}) ===")
            for vn in (
                'all_hits', 'passed_threshold', 'baseline_top20',
                'only_a_displayed', 'only_a_top20_no_floor',
                'rerank_in_pattern', 'filter_rr_1x_orig_order', 'filter_b_rr_1x',
                'baseline_gap_filter', 'baseline_invalidation_stop',
                'baseline_b_only_stop', 'filter_b_rr_1x_b_stop',
            ):
                m = (result['variants'].get(vn) or {}).get(sp, {}).get(bps_key) or {}
                pr = f"{m['payoff_ratio']:.2f}" if m.get('payoff_ratio') is not None else 'NA'
                exp = f"{m['net_expectancy'] * 100:+.2f}%" if m.get('net_expectancy') is not None else 'NA'
                w5 = f"{m['worst_5pct_mean'] * 100:+.2f}%" if m.get('worst_5pct_mean') is not None else 'NA'
                print(f"  {vn:<28} n={m.get('sample_count', 0):>4} PR={pr:<6} exp={exp:<8} w5={w5}")
    else:
        print(f"回放日数: {result.get('replay_days')} | 空榜率: {result.get('empty_board_ratio')}")
        if 'payoff_summary' in result:
            bps_key = f"{int(round(args.cost_bps))}bps"
            for sp in ('tuning', 'holdout'):
                m = result['payoff_summary'][sp]['by_cost_bps'].get(bps_key, {}).get('displayed_top20', {})
                print(
                    f"  {sp}: n={m.get('sample_count')} PR={m.get('payoff_ratio')} "
                    f"exp={m.get('net_expectancy')} w5={m.get('worst_5pct_mean')}"
                )


if __name__ == '__main__': main()
