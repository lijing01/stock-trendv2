from datetime import datetime, timedelta
import json
from pathlib import Path

from ..services.calendar import SHANGHAI

class SectorRepository:
    def __init__(self, path, read_only=False):
        import duckdb
        self.db = duckdb.connect(str(path), read_only=read_only)
        if not read_only:
            self.db.execute(Path(__file__).with_name('schema.sql').read_text())

    def close(self):
        self.db.close()

    def available_dates(self, source, sector_type, end, days, start=None):
        rows = self.db.execute('''SELECT DISTINCT trade_date FROM sector_coverage
            WHERE source=? AND sector_type=? AND trade_date<=?
              AND (? IS NULL OR trade_date>=?) ORDER BY trade_date DESC LIMIT ?''',
            [source, sector_type, end, start, start, days if start is None else 2147483647]).fetchall()
        return [row[0] for row in reversed(rows)]

    def rank(self, source, sector_type, start, end, top):
        return self.db.execute('''WITH ranked AS (
            SELECT trade_date, sector_id, sector_name, pct_change, source, status, fetched_at,
              ROW_NUMBER() OVER (PARTITION BY trade_date ORDER BY pct_change DESC, sector_id ASC) AS rank
            FROM sector_daily WHERE source=? AND sector_type=? AND trade_date BETWEEN ? AND ?
            AND status='final' AND pct_change IS NOT NULL AND isfinite(pct_change))
            SELECT r.*, c.expected_count, c.valid_count, c.universe_status, c.as_of,
              CASE WHEN c.expected_count > 0 THEN c.valid_count::DOUBLE / c.expected_count ELSE NULL END AS coverage
            FROM ranked r LEFT JOIN sector_coverage c ON c.source=r.source AND c.sector_type=? AND c.trade_date=r.trade_date
            WHERE rank<=? ORDER BY r.trade_date DESC, rank''', [source,sector_type,start,end,sector_type,top]).df()

    def coverage(self, source, sector_type, start, end):
        return self.db.execute('SELECT * FROM sector_coverage WHERE source=? AND sector_type=? AND trade_date BETWEEN ? AND ? ORDER BY trade_date DESC', [source,sector_type,start,end]).df()

    def sector_history(self, source, sector_type, sector_id, start, end):
        return self.db.execute('''WITH ranked AS (SELECT *, row_number() OVER (PARTITION BY trade_date ORDER BY pct_change DESC, sector_id) rank FROM sector_daily WHERE source=? AND sector_type=? AND status='final' AND pct_change IS NOT NULL) SELECT * FROM ranked WHERE sector_id=? AND trade_date BETWEEN ? AND ? ORDER BY trade_date DESC''',[source,sector_type,sector_id,start,end]).df()

    def snapshot_rank(self, source, sector_type, top=20, batch_id=None, *, as_of=None, stale_after=timedelta(minutes=10), trading_days=None):
        """Return one snapshot batch only, with coverage and freshness metadata."""
        if top < 1:
            raise ValueError('top 必须为正数')
        if stale_after.total_seconds() <= 0:
            raise ValueError('stale_after 必须为正数')
        if as_of is not None and as_of.tzinfo is None:
            raise ValueError('as_of 必须包含时区')
        as_of = (as_of or datetime.now(SHANGHAI)).astimezone(SHANGHAI)
        from ..services.intraday import is_trading_time
        calendar_known = trading_days is not None
        check_age = calendar_known and is_trading_time(as_of, trading_days)
        if batch_id is None:
            row = self.db.execute(
                '''SELECT batch_id FROM snapshot_batch b
                   WHERE source=? AND sector_type=?
                     AND EXISTS (
                       SELECT 1 FROM sector_snapshot s
                       WHERE s.batch_id=b.batch_id AND s.status='realtime'
                         AND s.pct_change IS NOT NULL AND isfinite(s.pct_change))
                   ORDER BY started_at DESC LIMIT 1''',
                [source, sector_type],
            ).fetchone()
            batch_id = row[0] if row is not None else ''
        cutoff = as_of - stale_after
        return self.db.execute(
            '''WITH ranked AS (
                 SELECT s.*,
                   ROW_NUMBER() OVER (ORDER BY pct_change DESC, sector_id) AS rank
                 FROM sector_snapshot s
                 WHERE source=? AND sector_type=? AND batch_id=?
                   AND status='realtime' AND pct_change IS NOT NULL AND isfinite(pct_change)
               )
               SELECT r.*, b.expected_count, b.valid_count, b.failed_count,
                 b.status AS batch_status, b.error_summary,
                 CASE WHEN b.expected_count > 0
                   THEN b.valid_count::DOUBLE / b.expected_count ELSE NULL END AS coverage,
                 (r.trade_date < ? OR (? AND r.fetched_at < ?)) AS is_stale,
                 CASE WHEN r.trade_date < ? THEN 'stale'
                      WHEN NOT ? THEN 'unknown'
                      WHEN ? AND r.fetched_at < ? THEN 'stale'
                      WHEN NOT ? THEN 'closed'
                      ELSE 'current' END AS freshness_status,
                 r.quote_at IS NOT NULL AS quote_time_available
               FROM ranked r JOIN snapshot_batch b ON b.batch_id=r.batch_id
               WHERE rank<=? ORDER BY rank''',
            [source, sector_type, batch_id,
             as_of.date(), check_age, cutoff,
             as_of.date(), calendar_known, check_age, cutoff, check_age, top],
        ).df()

    def snapshot_batches(self, source, sector_type, trade_date=None):
        """Expose capture evidence, including failed batches with no data rows."""
        return self.db.execute(
            '''SELECT b.* FROM snapshot_batch b
               WHERE source=? AND sector_type=?
                 AND (? IS NULL OR trade_date=?)
               ORDER BY started_at DESC''',
            [source, sector_type, trade_date, trade_date],
        ).df()

    def upsert_heat_scores(self, rows):
        """Atomically replace complete V3 result groups without zero-filling factors."""
        values = []
        for row in rows:
            values.append([
                row['source'], row['sector_type'], row['sector_id'], row['trade_date'],
                row['model_version'], row.get('score'), row.get('rs_score'),
                row.get('persistence_score'), row.get('amount_score'),
                row.get('trend_score'), row.get('breadth_score'), row.get('stage'),
                row.get('available_at'), json.dumps(row.get('raw_factors'), ensure_ascii=False),
                json.dumps(row.get('stage_evidence'), ensure_ascii=False),
                row.get('data_status'),
            ])
        if not values:
            return 0
        groups = sorted({(row[0], row[1], row[3], row[4]) for row in values})
        try:
            self.db.execute('BEGIN TRANSACTION')
            self.db.executemany(
                '''DELETE FROM sector_heat_daily
                   WHERE source=? AND sector_type=? AND trade_date=? AND model_version=?''',
                groups,
            )
            self.db.executemany(
                '''INSERT INTO sector_heat_daily
                   (source, sector_type, sector_id, trade_date, model_version,
                    score, rs_score, persistence_score, amount_score, trend_score,
                    breadth_score, stage, available_at, raw_factors,
                    stage_evidence, data_status) VALUES
                   (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                values,
            )
            self.db.execute('COMMIT')
        except Exception:
            self.db.execute('ROLLBACK')
            raise
        return len(values)

    def heat_scores(self, source, sector_type, trade_date, model_version, top=20):
        if top < 1:
            raise ValueError('top 必须为正数')
        return self.db.execute(
            '''SELECT source, sector_type, sector_id, trade_date, model_version,
                 score, rs_score, persistence_score, amount_score, trend_score,
                 breadth_score, stage, available_at, raw_factors,
                 stage_evidence, data_status
               FROM sector_heat_daily
               WHERE source=? AND sector_type=? AND trade_date=? AND model_version=?
               ORDER BY score DESC NULLS LAST, sector_id LIMIT ?''',
            [source, sector_type, trade_date, model_version, top],
        ).df()

    def scoring_history(self, source, sector_type, dates, *, as_of=None):
        """Load final rows for exact requested dates; absent dates stay absent and detectable."""
        dates = list(dates)
        if not dates:
            return self.db.execute('SELECT * FROM sector_daily WHERE FALSE').df()
        placeholders = ','.join('?' for _ in dates)
        params = [as_of, as_of, source, sector_type, *dates, as_of, as_of]
        return self.db.execute(
            f'''SELECT d.*, c.expected_count, c.valid_count, c.universe_status,
                 c.as_of AS coverage_as_of,
                 CASE WHEN c.expected_count > 0
                   THEN c.valid_count::DOUBLE / c.expected_count ELSE NULL END AS coverage
               FROM sector_daily d
               LEFT JOIN sector_coverage c ON c.source=d.source
                 AND c.sector_type=d.sector_type AND c.trade_date=d.trade_date
                 AND (? IS NULL OR c.as_of<=?)
               WHERE d.source=? AND d.sector_type=?
                 AND d.trade_date IN ({placeholders}) AND d.status='final'
                 AND (? IS NULL OR (d.available_at IS NOT NULL AND d.available_at<=?))
               ORDER BY d.trade_date, d.sector_id''',
            params,
        ).df()

    def sector_catalog_map(self, source, sector_type, *, as_of_date=None):
        """Return {sector_id: sector_name} from sector_daily (on as_of_date) or sector_info."""
        if as_of_date is not None:
            rows = self.db.execute(
                '''SELECT DISTINCT sector_id, sector_name
                   FROM sector_daily
                   WHERE source=? AND sector_type=? AND trade_date=? AND status='final'
                   ORDER BY sector_id''',
                [source, sector_type, as_of_date],
            ).fetchall()
        else:
            rows = self.db.execute(
                '''SELECT sector_id, sector_name
                   FROM sector_info
                   WHERE source=? AND sector_type=?
                   ORDER BY sector_id''',
                [source, sector_type],
            ).fetchall()
        return {str(row[0]): str(row[1]) for row in rows if row[0] is not None and row[1] is not None}

    def load_sector_series_from_db(self, source, sector_type, dates, *, as_of=None):
        """Load confirmed sector_daily rows into (catalog_map, list[SectorSeries])."""
        import math
        from ..services.scoring import SectorDaily, SectorSeries

        dates = sorted(set(dates))
        if not dates:
            return {}, []
        df = self.scoring_history(source, sector_type, dates, as_of=as_of)
        if df.empty:
            return {}, []

        def _opt_pos(val):
            try:
                num = float(val)
            except (TypeError, ValueError):
                return None
            return num if math.isfinite(num) and num > 0 else None

        def _opt_nonneg(val):
            try:
                num = float(val)
            except (TypeError, ValueError):
                return None
            return num if math.isfinite(num) and num >= 0 else None

        def _opt_finite(val):
            try:
                num = float(val)
            except (TypeError, ValueError):
                return None
            return num if math.isfinite(num) else None

        names: dict[str, str] = {}
        by_sector: dict[str, list[SectorDaily]] = {}
        for row in df.to_dict(orient='records'):
            sid = str(row['sector_id'])
            name = str(row.get('sector_name') or sid)
            names[sid] = name
            raw_dt = row['trade_date']
            day = raw_dt.date() if hasattr(raw_dt, 'date') else raw_dt
            by_sector.setdefault(sid, []).append(
                SectorDaily(
                    trade_date=day,
                    close=_opt_pos(row.get('close')),
                    amount=_opt_nonneg(row.get('amount')),
                    pct_change=_opt_finite(row.get('pct_change')),
                )
            )

        series_list = [
            SectorSeries(
                source=source,
                sector_type=sector_type,
                sector_id=sid,
                sector_name=names[sid],
                daily=tuple(sorted(by_sector[sid], key=lambda item: item.trade_date)),
            )
            for sid in sorted(names)
        ]
        return names, series_list

    @staticmethod
    def _ensure_aware(value, field):
        if value is None:
            return None
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        if getattr(value, 'tzinfo', None) is None:
            raise ValueError(f'{field} 必须包含时区')
        return value.astimezone(SHANGHAI)

    def upsert_sector_members_snapshot(self, rows):
        """Atomically replace daily point-in-time sector member snapshots."""
        values = []
        for row in rows:
            observed_at = self._ensure_aware(row['observed_at'], 'observed_at')
            available_at = self._ensure_aware(row.get('available_at', observed_at), 'available_at')
            values.append([
                row['source'],
                row['sector_type'],
                str(row['sector_id']),
                str(row['stock_code']),
                observed_at,
                row['trade_date'],
                available_at,
                row.get('stock_name'),
                row.get('market'),
                row.get('pit_status', 'pit_exact'),
            ])
        if not values:
            return 0
        groups = sorted({(row[0], row[1], row[5]) for row in values})
        try:
            self.db.execute('BEGIN TRANSACTION')
            self.db.executemany(
                '''DELETE FROM sector_members
                   WHERE source=? AND sector_type=? AND trade_date=?''',
                groups,
            )
            self.db.executemany(
                '''INSERT INTO sector_members
                   (source, sector_type, sector_id, stock_code, observed_at,
                    trade_date, available_at, stock_name, market, pit_status)
                   VALUES (?,?,?,?,?,?,?,?,?,?)''',
                values,
            )
            self.db.execute('COMMIT')
        except Exception:
            self.db.execute('ROLLBACK')
            raise
        return len(values)

    def _table_columns(self, table_name):
        rows = self.db.execute(
            '''SELECT column_name FROM information_schema.columns
               WHERE table_schema='main' AND table_name=?''',
            [table_name],
        ).fetchall()
        return {row[0] for row in rows}

    def sector_members_on_date(
        self,
        source,
        sector_type,
        trade_date,
        *,
        as_of=None,
        allow_static_members_replay=False,
    ):
        """Load point-in-time sector members for trade_date.

        Never silently backfills missing historical dates with current members.
        Only falls back when allow_static_members_replay=True, and explicitly
        tags the returned pit_status as 'static_members_replay'.
        """
        import pandas as pd

        cutoff = self._ensure_aware(as_of, 'as_of')
        cols = self._table_columns('sector_members')
        required_cols = {'trade_date', 'available_at', 'pit_status', 'stock_name', 'market'}
        if not required_cols <= cols:
            empty = pd.DataFrame(columns=[
                'source', 'sector_type', 'sector_id', 'stock_code', 'stock_name',
                'market', 'trade_date', 'observed_at', 'available_at', 'pit_status',
            ])
            return empty, 'missing_pit_members'

        exact = self.db.execute(
            '''SELECT source, sector_type, sector_id, stock_code, stock_name,
                 market, trade_date, observed_at, available_at, pit_status
               FROM sector_members
               WHERE source=? AND sector_type=? AND trade_date=?
                 AND (? IS NULL OR (available_at IS NOT NULL AND available_at<=?))
               ORDER BY sector_id, stock_code''',
            [source, sector_type, trade_date, cutoff, cutoff],
        ).df()
        if not exact.empty:
            statuses = {str(v) for v in exact['pit_status'].dropna().unique()}
            pit_status = 'static_members_replay' if 'static_members_replay' in statuses else 'pit_exact'
            return exact, pit_status

        if not allow_static_members_replay:
            return exact, 'missing_pit_members'

        fallback_row = self.db.execute(
            '''SELECT trade_date FROM sector_members
               WHERE source=? AND sector_type=? AND trade_date IS NOT NULL
               ORDER BY trade_date DESC LIMIT 1''',
            [source, sector_type],
        ).fetchone()
        if fallback_row is None:
            return exact, 'missing_pit_members'
        fallback_date = fallback_row[0]
        replay = self.db.execute(
            '''SELECT source, sector_type, sector_id, stock_code, stock_name,
                 market, ?::DATE AS trade_date, observed_at, available_at,
                 'static_members_replay' AS pit_status
               FROM sector_members
               WHERE source=? AND sector_type=? AND trade_date=?
               ORDER BY sector_id, stock_code''',
            [trade_date, source, sector_type, fallback_date],
        ).df()
        return replay, 'static_members_replay'

    def upsert_stock_daily(self, rows):
        """Atomically upsert stock daily bars by (source, stock_code, trade_date)."""
        values = []
        for row in rows:
            fetched_at = self._ensure_aware(row['fetched_at'], 'fetched_at')
            available_at = self._ensure_aware(row.get('available_at'), 'available_at')
            values.append([
                row['source'],
                str(row['stock_code']),
                row['trade_date'],
                row.get('stock_name'),
                row.get('market'),
                row.get('open'),
                row.get('high'),
                row.get('low'),
                row.get('close'),
                row.get('pre_close'),
                row.get('pct_change'),
                row.get('volume'),
                row.get('amount'),
                row.get('is_st'),
                row.get('is_suspended'),
                row.get('is_limit_up'),
                row.get('is_limit_down'),
                row.get('list_date'),
                fetched_at,
                available_at,
                row.get('status', 'final'),
                row.get('qfq_open'),
                row.get('qfq_high'),
                row.get('qfq_low'),
                row.get('qfq_close'),
                row.get('adj_factor'),
            ])
        if not values:
            return 0
        keys = [(row[0], row[1], row[2]) for row in values]
        try:
            self.db.execute('BEGIN TRANSACTION')
            self.db.executemany(
                '''DELETE FROM stock_daily
                   WHERE source=? AND stock_code=? AND trade_date=?''',
                keys,
            )
            self.db.executemany(
                '''INSERT INTO stock_daily
                   (source, stock_code, trade_date, stock_name, market,
                    open, high, low, close, pre_close, pct_change, volume,
                    amount, is_st, is_suspended, is_limit_up, is_limit_down,
                    list_date, fetched_at, available_at, status,
                    qfq_open, qfq_high, qfq_low, qfq_close, adj_factor)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                values,
            )
            self.db.execute('COMMIT')
        except Exception:
            self.db.execute('ROLLBACK')
            raise
        return len(values)

    def stock_sync_watermarks(self, source, *, before_date, as_of=None):
        """Return per-stock watermark before before_date for incremental K-line sync."""
        cols = self._table_columns('stock_daily')
        if not cols:
            return {}
        cutoff = self._ensure_aware(as_of, 'as_of')
        has_qfq = 'qfq_close' in cols
        qfq_count_expr = 'COUNT(qfq_close)' if has_qfq else '0'
        qfq_last_expr = 'arg_max(qfq_close, trade_date)' if has_qfq else 'NULL'
        rows = self.db.execute(
            f'''SELECT stock_code,
                  MAX(trade_date) AS max_trade_date,
                  COUNT(CASE WHEN close IS NOT NULL AND close > 0 THEN 1 END) AS bar_count,
                  {qfq_count_expr} AS qfq_bar_count,
                  arg_max(close, trade_date) AS last_raw_close,
                  {qfq_last_expr} AS last_qfq_close
                FROM stock_daily
                WHERE source=? AND status='final' AND trade_date < ?
                  AND (? IS NULL OR (available_at IS NOT NULL AND available_at<=?))
                GROUP BY stock_code''',
            [source, before_date, cutoff, cutoff],
        ).fetchall()
        watermarks = {}
        for code, max_dt, bar_cnt, qfq_cnt, last_raw, last_qfq in rows:
            if max_dt is None:
                continue
            day = max_dt.date() if hasattr(max_dt, 'date') else max_dt
            watermarks[str(code)] = {
                'max_trade_date': day,
                'bar_count': int(bar_cnt or 0),
                'qfq_bar_count': int(qfq_cnt or 0),
                'last_raw_close': float(last_raw) if last_raw is not None else None,
                'last_qfq_close': float(last_qfq) if last_qfq is not None else None,
            }
        return watermarks

    def stock_daily_history(self, source, dates, *, stock_codes=None, as_of=None):
        """Load final stock daily bars for exact requested dates honoring as_of."""
        import pandas as pd

        dates = list(dates)
        if not self._table_columns('stock_daily'):
            return pd.DataFrame()
        if not dates:
            return self.db.execute('SELECT * FROM stock_daily WHERE FALSE').df()
        cutoff = self._ensure_aware(as_of, 'as_of')
        date_placeholders = ','.join('?' for _ in dates)
        params = [source, *dates]
        code_clause = ''
        if stock_codes is not None:
            codes = sorted({str(code) for code in stock_codes})
            if not codes:
                return self.db.execute('SELECT * FROM stock_daily WHERE FALSE').df()
            code_placeholders = ','.join('?' for _ in codes)
            code_clause = f' AND stock_code IN ({code_placeholders})'
            params.extend(codes)
        params.extend([cutoff, cutoff])
        return self.db.execute(
            f'''SELECT * FROM stock_daily
                WHERE source=? AND trade_date IN ({date_placeholders})
                  {code_clause}
                  AND status='final'
                  AND (? IS NULL OR (available_at IS NOT NULL AND available_at<=?))
                ORDER BY stock_code, trade_date''',
            params,
        ).df()

    def upsert_sector_breadth(self, rows):
        """Atomically replace daily sector breadth metrics per (source, sector_type, trade_date)."""
        values = []
        for row in rows:
            available_at = self._ensure_aware(row.get('available_at'), 'available_at')
            values.append([
                row['source'],
                row['sector_type'],
                str(row['sector_id']),
                row['trade_date'],
                row.get('member_count'),
                row.get('valid_member_count'),
                row.get('breadth_coverage'),
                row.get('up_ratio'),
                row.get('limit_up_ratio'),
                row.get('median_pct_change'),
                row.get('vol_up_ratio'),
                row.get('above_ma20_up_ratio'),
                available_at,
                row.get('pit_status', 'pit_exact'),
            ])
        if not values:
            return 0
        groups = sorted({(row[0], row[1], row[3]) for row in values})
        try:
            self.db.execute('BEGIN TRANSACTION')
            self.db.executemany(
                '''DELETE FROM sector_breadth_daily
                   WHERE source=? AND sector_type=? AND trade_date=?''',
                groups,
            )
            self.db.executemany(
                '''INSERT INTO sector_breadth_daily
                   (source, sector_type, sector_id, trade_date,
                    member_count, valid_member_count, breadth_coverage,
                    up_ratio, limit_up_ratio, median_pct_change,
                    vol_up_ratio, above_ma20_up_ratio, available_at, pit_status)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                values,
            )
            self.db.execute('COMMIT')
        except Exception:
            self.db.execute('ROLLBACK')
            raise
        return len(values)

    def sector_breadth_on_date(self, source, sector_type, trade_date, *, as_of=None):
        """Load sector breadth rows visible at as_of."""
        import pandas as pd

        if not self._table_columns('sector_breadth_daily'):
            return pd.DataFrame()
        cutoff = self._ensure_aware(as_of, 'as_of')
        return self.db.execute(
            '''SELECT * FROM sector_breadth_daily
               WHERE source=? AND sector_type=? AND trade_date=?
                 AND (? IS NULL OR (available_at IS NOT NULL AND available_at<=?))
               ORDER BY sector_id''',
            [source, sector_type, trade_date, cutoff, cutoff],
        ).df()
