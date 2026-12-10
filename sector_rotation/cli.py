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
    for command in ('probe', 'sync', 'rank', 'snapshot', 'heat', 'members-sync', 'benchmark-sync', 'select', 'regime'):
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
            p.add_argument('--bars', type=int, default=80, help='个股日线拉取根数（默认 80，满足≥60日次新与20日均线）')
            p.add_argument('--raw-dir', type=Path, help='可选；保存当日点时成分股原始 JSON 快照目录')
            p.add_argument('--max-sectors', type=int, help='可选；仅调试用，限制每类采集板块数量')
            p.add_argument('--allow-intraday-probe', action='store_true', help='仅调试用，允许 16:00 前探测采集')
            p.add_argument('--full-refresh', action='store_true', help='跳过增量模式，强制全窗口重拉所有成分股日线与前复权序列')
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
    if args.command in ('rank', 'heat', 'select', 'regime') and not Path(db_path).exists():
        raise SystemExit('数据库不存在，请先同步数据')
    read_only = args.command in ('rank', 'select') or (args.command == 'regime' and not getattr(args, 'persist', False))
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
        elif args.command == 'select':
            _run_select(repo, args, cfg, parser)
        elif args.command == 'regime':
            _run_regime(repo, args, cfg)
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

if __name__ == '__main__': main()
