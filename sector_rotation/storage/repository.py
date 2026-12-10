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

    def upsert_index_daily(self, rows):
        """Atomically upsert core index daily bars by (source, index_code, trade_date)."""
        values = []
        for row in rows:
            fetched_at = self._ensure_aware(row['fetched_at'], 'fetched_at')
            available_at = self._ensure_aware(row.get('available_at'), 'available_at')
            values.append([
                row['source'],
                str(row['index_code']),
                row['trade_date'],
                row.get('index_name'),
                row.get('market'),
                row.get('open'),
                row.get('high'),
                row.get('low'),
                row.get('close'),
                row.get('pct_change'),
                row.get('volume'),
                row.get('amount'),
                fetched_at,
                available_at,
                row.get('status', 'final'),
            ])
        if not values:
            return 0
        keys = [(row[0], row[1], row[2]) for row in values]
        try:
            self.db.execute('BEGIN TRANSACTION')
            self.db.executemany(
                '''DELETE FROM index_daily
                   WHERE source=? AND index_code=? AND trade_date=?''',
                keys,
            )
            self.db.executemany(
                '''INSERT INTO index_daily
                   (source, index_code, trade_date, index_name, market,
                    open, high, low, close, pct_change, volume, amount,
                    fetched_at, available_at, status)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                values,
            )
            self.db.execute('COMMIT')
        except Exception:
            self.db.execute('ROLLBACK')
            raise
        return len(values)

    def index_daily_history(self, source, index_codes, *, end_date, as_of=None, start_date=None):
        """Load final index daily bars up to end_date honoring PIT available_at <= as_of."""
        import pandas as pd

        codes = sorted({str(c) for c in index_codes})
        if not codes or not self._table_columns('index_daily'):
            return pd.DataFrame()
        cutoff = self._ensure_aware(as_of, 'as_of')
        placeholders = ','.join('?' for _ in codes)
        params = [source, *codes, end_date, start_date, start_date, cutoff, cutoff]
        return self.db.execute(
            f'''SELECT * FROM index_daily
                WHERE source=? AND index_code IN ({placeholders})
                  AND trade_date <= ?
                  AND (? IS NULL OR trade_date >= ?)
                  AND status='final'
                  AND (? IS NULL OR (available_at IS NOT NULL AND available_at <= ?))
                ORDER BY index_code, trade_date''',
            params,
        ).df()

    def latest_index_dates(self, source, index_codes, *, as_of=None):
        """Return {index_code: max_trade_date} for final rows visible at as_of."""
        codes = sorted({str(c) for c in index_codes})
        if not codes or not self._table_columns('index_daily'):
            return {}
        cutoff = self._ensure_aware(as_of, 'as_of')
        placeholders = ','.join('?' for _ in codes)
        rows = self.db.execute(
            f'''SELECT index_code, MAX(trade_date)
                FROM index_daily
                WHERE source=? AND index_code IN ({placeholders})
                  AND status='final'
                  AND (? IS NULL OR (available_at IS NOT NULL AND available_at <= ?))
                GROUP BY index_code''',
            [source, *codes, cutoff, cutoff],
        ).fetchall()
        result = {}
        for code, dt in rows:
            if dt is not None:
                result[str(code)] = dt.date() if hasattr(dt, 'date') else dt
        return result

    def upsert_market_capital_daily(self, rows):
        """Atomically upsert daily market capital snapshot(s) by (source, trade_date)."""
        if isinstance(rows, dict):
            rows = [rows]
        values = []
        for row in rows:
            fetched_at = self._ensure_aware(row['fetched_at'], 'fetched_at')
            available_at = self._ensure_aware(row.get('available_at'), 'available_at')
            values.append([
                row['source'],
                row['trade_date'],
                row.get('main_net_amount'),
                row.get('main_buy_net_amount'),
                row.get('total_amount'),
                row.get('covered_stocks'),
                row.get('non_zero_stocks'),
                row.get('server_update_date'),
                row.get('server_update_time'),
                fetched_at,
                available_at,
                row.get('status', 'final'),
            ])
        if not values:
            return 0
        keys = [(row[0], row[1]) for row in values]
        try:
            self.db.execute('BEGIN TRANSACTION')
            self.db.executemany(
                '''DELETE FROM market_capital_daily
                   WHERE source=? AND trade_date=?''',
                keys,
            )
            self.db.executemany(
                '''INSERT INTO market_capital_daily
                   (source, trade_date, main_net_amount, main_buy_net_amount,
                    total_amount, covered_stocks, non_zero_stocks,
                    server_update_date, server_update_time, fetched_at,
                    available_at, status)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''',
                values,
            )
            self.db.execute('COMMIT')
        except Exception:
            self.db.execute('ROLLBACK')
            raise
        return len(values)

    def market_capital_on_date(self, source, trade_date, *, as_of=None):
        """Load confirmed daily market capital flow snapshot visible at as_of."""
        if not self._table_columns('market_capital_daily'):
            return None
        cutoff = self._ensure_aware(as_of, 'as_of')
        row = self.db.execute(
            '''SELECT source, trade_date, main_net_amount, main_buy_net_amount,
                 total_amount, covered_stocks, non_zero_stocks,
                 server_update_date, server_update_time, fetched_at,
                 available_at, status
               FROM market_capital_daily
               WHERE source=? AND trade_date=? AND status='final'
                 AND (? IS NULL OR (available_at IS NOT NULL AND available_at <= ?))
               LIMIT 1''',
            [source, trade_date, cutoff, cutoff],
        ).fetchone()
        if row is None:
            return None
        td = row[1].date() if hasattr(row[1], 'date') else row[1]
        upd_d = row[7].date() if hasattr(row[7], 'date') else row[7]
        return {
            'source': row[0],
            'trade_date': td,
            'main_net_amount': float(row[2]) if row[2] is not None else None,
            'main_buy_net_amount': float(row[3]) if row[3] is not None else None,
            'total_amount': float(row[4]) if row[4] is not None else None,
            'covered_stocks': int(row[5]) if row[5] is not None else None,
            'non_zero_stocks': int(row[6]) if row[6] is not None else None,
            'server_update_date': upd_d,
            'server_update_time': str(row[8]) if row[8] is not None else None,
            'fetched_at': row[9],
            'available_at': row[10],
            'status': row[11],
        }

    def upsert_market_regime_daily(self, rows):
        """Atomically upsert daily market regime score(s) by (source, trade_date, model_version)."""
        if isinstance(rows, dict):
            rows = [rows]
        values = []
        for row in rows:
            available_at = self._ensure_aware(row.get('available_at'), 'available_at')
            raw_obs = row.get('raw_observations')
            zt_fb = row.get('zt_feedback')
            values.append([
                row['source'],
                row['trade_date'],
                row['model_version'],
                row.get('total_score'),
                row.get('regime_label'),
                row.get('advice'),
                row.get('index_trend_score'),
                row.get('volume_score'),
                row.get('breadth_score'),
                row.get('zt_emotion_score'),
                row.get('capital_score'),
                json.dumps(raw_obs, ensure_ascii=False) if not isinstance(raw_obs, str) else raw_obs,
                json.dumps(zt_fb, ensure_ascii=False) if not isinstance(zt_fb, str) else zt_fb,
                available_at,
                row.get('data_status'),
            ])
        if not values:
            return 0
        keys = [(row[0], row[1], row[2]) for row in values]
        try:
            self.db.execute('BEGIN TRANSACTION')
            self.db.executemany(
                '''DELETE FROM market_regime_daily
                   WHERE source=? AND trade_date=? AND model_version=?''',
                keys,
            )
            self.db.executemany(
                '''INSERT INTO market_regime_daily
                   (source, trade_date, model_version, total_score, regime_label,
                    advice, index_trend_score, volume_score, breadth_score,
                    zt_emotion_score, capital_score, raw_observations, zt_feedback,
                    available_at, data_status)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                values,
            )
            self.db.execute('COMMIT')
        except Exception:
            self.db.execute('ROLLBACK')
            raise
        return len(values)

    @staticmethod
    def _decode_regime_row(row):
        td = row[1].date() if hasattr(row[1], 'date') else row[1]
        raw_obs = json.loads(row[11]) if isinstance(row[11], str) else row[11]
        zt_fb = json.loads(row[12]) if isinstance(row[12], str) else row[12]
        return {
            'source': row[0],
            'trade_date': td,
            'model_version': row[2],
            'total_score': float(row[3]) if row[3] is not None else None,
            'regime_label': row[4],
            'advice': row[5],
            'index_trend_score': float(row[6]) if row[6] is not None else None,
            'volume_score': float(row[7]) if row[7] is not None else None,
            'breadth_score': float(row[8]) if row[8] is not None else None,
            'zt_emotion_score': float(row[9]) if row[9] is not None else None,
            'capital_score': float(row[10]) if row[10] is not None else None,
            'raw_observations': raw_obs,
            'zt_feedback': zt_fb,
            'available_at': row[13],
            'data_status': row[14],
        }

    def market_regime_on_date(self, source, trade_date, *, model_version=None, as_of=None):
        """Load persisted market regime score for trade_date honoring as_of."""
        if not self._table_columns('market_regime_daily'):
            return None
        cutoff = self._ensure_aware(as_of, 'as_of')
        if model_version is not None:
            row = self.db.execute(
                '''SELECT source, trade_date, model_version, total_score, regime_label,
                     advice, index_trend_score, volume_score, breadth_score,
                     zt_emotion_score, capital_score, raw_observations, zt_feedback,
                     available_at, data_status
                   FROM market_regime_daily
                   WHERE source=? AND trade_date=? AND model_version=?
                     AND (? IS NULL OR (available_at IS NOT NULL AND available_at <= ?))
                   LIMIT 1''',
                [source, trade_date, model_version, cutoff, cutoff],
            ).fetchone()
        else:
            row = self.db.execute(
                '''SELECT source, trade_date, model_version, total_score, regime_label,
                     advice, index_trend_score, volume_score, breadth_score,
                     zt_emotion_score, capital_score, raw_observations, zt_feedback,
                     available_at, data_status
                   FROM market_regime_daily
                   WHERE source=? AND trade_date=?
                     AND (? IS NULL OR (available_at IS NOT NULL AND available_at <= ?))
                   ORDER BY CASE WHEN model_version='market_regime_full_v1' THEN 0 ELSE 1 END,
                            model_version
                   LIMIT 1''',
                [source, trade_date, cutoff, cutoff],
            ).fetchone()
        return self._decode_regime_row(row) if row is not None else None

    def latest_close_market_regime(self, source, *, before_date, model_version=None, as_of=None):
        """Load latest confirmed close market regime strictly before before_date."""
        if not self._table_columns('market_regime_daily'):
            return None
        cutoff = self._ensure_aware(as_of, 'as_of')
        if model_version is not None:
            row = self.db.execute(
                '''SELECT source, trade_date, model_version, total_score, regime_label,
                     advice, index_trend_score, volume_score, breadth_score,
                     zt_emotion_score, capital_score, raw_observations, zt_feedback,
                     available_at, data_status
                   FROM market_regime_daily
                   WHERE source=? AND trade_date < ? AND model_version=?
                     AND (? IS NULL OR (available_at IS NOT NULL AND available_at <= ?))
                   ORDER BY trade_date DESC
                   LIMIT 1''',
                [source, before_date, model_version, cutoff, cutoff],
            ).fetchone()
        else:
            row = self.db.execute(
                '''SELECT source, trade_date, model_version, total_score, regime_label,
                     advice, index_trend_score, volume_score, breadth_score,
                     zt_emotion_score, capital_score, raw_observations, zt_feedback,
                     available_at, data_status
                   FROM market_regime_daily
                   WHERE source=? AND trade_date < ?
                     AND (? IS NULL OR (available_at IS NOT NULL AND available_at <= ?))
                   ORDER BY trade_date DESC,
                            CASE WHEN model_version='market_regime_full_v1' THEN 0 ELSE 1 END
                   LIMIT 1''',
                [source, before_date, cutoff, cutoff],
            ).fetchone()
        return self._decode_regime_row(row) if row is not None else None

    def market_breadth_history(self, source, *, end_date, as_of=None, limit=25):
        """Aggregate daily full-A breadth, limit-up/down counts and turnover from stock_daily."""
        if not self._table_columns('stock_daily'):
            return []
        cutoff = self._ensure_aware(as_of, 'as_of')
        rows = self.db.execute(
            '''SELECT trade_date,
                 COUNT(*) AS total_stocks,
                 SUM(CASE WHEN NOT COALESCE(is_suspended, false) THEN 1 ELSE 0 END) AS active_stocks,
                 SUM(CASE WHEN COALESCE(is_suspended, false) THEN 1 ELSE 0 END) AS suspended_stocks,
                 SUM(CASE WHEN NOT COALESCE(is_suspended, false) AND pct_change > 0 THEN 1 ELSE 0 END) AS up_count,
                 SUM(CASE WHEN NOT COALESCE(is_suspended, false) AND pct_change < 0 THEN 1 ELSE 0 END) AS down_count,
                 SUM(CASE WHEN NOT COALESCE(is_suspended, false) AND pct_change = 0 THEN 1 ELSE 0 END) AS flat_count,
                 SUM(CASE WHEN COALESCE(is_limit_up, false) THEN 1 ELSE 0 END) AS zt_all,
                 SUM(CASE WHEN COALESCE(is_limit_down, false) THEN 1 ELSE 0 END) AS dt_all,
                 SUM(CASE WHEN COALESCE(is_limit_up, false) AND NOT COALESCE(is_st, false) THEN 1 ELSE 0 END) AS zt_nonst,
                 SUM(CASE WHEN COALESCE(is_limit_down, false) AND NOT COALESCE(is_st, false) THEN 1 ELSE 0 END) AS dt_nonst,
                 SUM(COALESCE(amount, 0.0)) AS stock_sum_amount
               FROM stock_daily
               WHERE source=? AND status='final' AND trade_date <= ?
                 AND (? IS NULL OR (available_at IS NOT NULL AND available_at <= ?))
               GROUP BY trade_date
               ORDER BY trade_date DESC
               LIMIT ?''',
            [source, end_date, cutoff, cutoff, int(limit)],
        ).fetchall()
        result = []
        for row in reversed(rows):
            td = row[0].date() if hasattr(row[0], 'date') else row[0]
            result.append({
                'trade_date': td,
                'total_stocks': int(row[1] or 0),
                'active_stocks': int(row[2] or 0),
                'suspended_stocks': int(row[3] or 0),
                'up_count': int(row[4] or 0),
                'down_count': int(row[5] or 0),
                'flat_count': int(row[6] or 0),
                'zt_all': int(row[7] or 0),
                'dt_all': int(row[8] or 0),
                'zt_nonst': int(row[9] or 0),
                'dt_nonst': int(row[10] or 0),
                'stock_sum_amount': float(row[11] or 0.0),
            })
        return result

    def zt_streak_and_feedback(self, source, *, trade_date, prev_trade_date=None, as_of=None, lookback_days=25):
        """Compute today's limit-up streaks and yesterday's non-ST ZT cohort today feedback."""
        if not self._table_columns('stock_daily'):
            return {
                'today_zt_all': 0,
                'today_zt_nonst': 0,
                'streak_count_all': 0,
                'max_streak_all': 0,
                'streak_count_nonst': 0,
                'max_streak_nonst': 0,
                'top_streaks_nonst': [],
                'prev_zt_rows': [],
            }
        cutoff = self._ensure_aware(as_of, 'as_of')
        # Find the last `lookback_days` distinct trade_dates <= trade_date visible at cutoff
        date_rows = self.db.execute(
            '''SELECT DISTINCT trade_date FROM stock_daily
               WHERE source=? AND status='final' AND trade_date <= ?
                 AND (? IS NULL OR (available_at IS NOT NULL AND available_at <= ?))
               ORDER BY trade_date DESC LIMIT ?''',
            [source, trade_date, cutoff, cutoff, int(lookback_days)],
        ).fetchall()
        recent_dates = [r[0].date() if hasattr(r[0], 'date') else r[0] for r in date_rows]
        if not recent_dates or recent_dates[0] != trade_date:
            today_zt_all = 0
            today_zt_nonst = 0
            streak_all = []
            streak_nonst = []
        else:
            min_dt = recent_dates[-1]
            # Only fetch history for stocks that are limit-up on trade_date
            rows = self.db.execute(
                '''WITH today_zt AS (
                     SELECT stock_code FROM stock_daily
                     WHERE source=? AND status='final' AND trade_date=?
                       AND COALESCE(is_limit_up, false)
                       AND (? IS NULL OR (available_at IS NOT NULL AND available_at <= ?))
                   )
                   SELECT d.stock_code, d.stock_name, d.trade_date,
                          COALESCE(d.is_limit_up, false) AS is_zt,
                          COALESCE(d.is_suspended, false) AS is_susp,
                          COALESCE(d.is_st, false) AS is_st
                   FROM stock_daily d
                   JOIN today_zt z ON z.stock_code = d.stock_code
                   WHERE d.source=? AND d.status='final'
                     AND d.trade_date >= ? AND d.trade_date <= ?
                     AND (? IS NULL OR (d.available_at IS NOT NULL AND d.available_at <= ?))
                   ORDER BY d.stock_code, d.trade_date DESC''',
                [source, trade_date, cutoff, cutoff, source, min_dt, trade_date, cutoff, cutoff],
            ).fetchall()
            by_code = {}
            for code, name, td, is_zt, is_susp, is_st in rows:
                day = td.date() if hasattr(td, 'date') else td
                by_code.setdefault(str(code), []).append((day, bool(is_zt), bool(is_susp), bool(is_st), name))
            streak_all = []
            streak_nonst = []
            for code, hist in by_code.items():
                if not hist or hist[0][0] != trade_date or not hist[0][1]:
                    continue
                s = 0
                for _, is_zt, is_susp, _, _ in hist:
                    if is_susp:
                        continue
                    if is_zt:
                        s += 1
                    else:
                        break
                name_str = str(hist[0][4]) if hist[0][4] else code
                is_st_today = hist[0][3]
                streak_all.append((s, code, name_str))
                if not is_st_today:
                    streak_nonst.append((s, code, name_str))
            today_zt_all = len(streak_all)
            today_zt_nonst = len(streak_nonst)

        prev_zt_rows = []
        if prev_trade_date is not None:
            fb_rows = self.db.execute(
                '''SELECT y.stock_code, y.stock_name,
                     t.pct_change,
                     COALESCE(t.is_limit_up, false) AS today_zt,
                     COALESCE(t.is_limit_down, false) AS today_dt,
                     COALESCE(t.is_suspended, false) AS today_susp,
                     t.close
                   FROM stock_daily y
                   LEFT JOIN stock_daily t
                     ON t.source = y.source AND t.stock_code = y.stock_code
                     AND t.trade_date = ? AND t.status='final'
                     AND (? IS NULL OR (t.available_at IS NOT NULL AND t.available_at <= ?))
                   WHERE y.source=? AND y.status='final' AND y.trade_date = ?
                     AND COALESCE(y.is_limit_up, false) AND NOT COALESCE(y.is_st, false)
                     AND (? IS NULL OR (y.available_at IS NOT NULL AND y.available_at <= ?))
                   ORDER BY y.stock_code''',
                [trade_date, cutoff, cutoff, source, prev_trade_date, cutoff, cutoff],
            ).fetchall()
            for code, name, pct, t_zt, t_dt, t_susp, t_close in fb_rows:
                prev_zt_rows.append({
                    'stock_code': str(code),
                    'stock_name': str(name) if name else str(code),
                    'today_pct_change': float(pct) if pct is not None else None,
                    'today_is_limit_up': bool(t_zt) if t_close is not None else False,
                    'today_is_limit_down': bool(t_dt) if t_close is not None else False,
                    'today_is_suspended': bool(t_susp) if t_close is not None else False,
                    'today_close': float(t_close) if t_close is not None else None,
                })

        streak_nonst_sorted = sorted(streak_nonst, key=lambda x: (-x[0], x[1]))
        return {
            'today_zt_all': today_zt_all,
            'today_zt_nonst': today_zt_nonst,
            'streak_count_all': sum(1 for s, _, _ in streak_all if s >= 2),
            'max_streak_all': max((s for s, _, _ in streak_all), default=0),
            'streak_count_nonst': sum(1 for s, _, _ in streak_nonst if s >= 2),
            'max_streak_nonst': max((s for s, _, _ in streak_nonst), default=0),
            'top_streaks_nonst': [
                {'stock_code': code, 'stock_name': name, 'streak': s}
                for s, code, name in streak_nonst_sorted[:8]
            ],
            'prev_zt_rows': prev_zt_rows,
        }

    def industry_day_returns(self, source, trade_date, prev_trade_date, *, as_of=None):
        """Compute industry (HY) up/down/flat counts and top/bottom sectors on trade_date."""
        if not self._table_columns('sector_daily') or prev_trade_date is None:
            return {'hy_total': 0, 'hy_up': 0, 'hy_down': 0, 'hy_flat': 0, 'top': [], 'bottom': []}
        cutoff = self._ensure_aware(as_of, 'as_of')
        rows = self.db.execute(
            '''SELECT t.sector_id, t.sector_name, t.close, p.close AS prev_close, t.pct_change
               FROM sector_daily t
               LEFT JOIN sector_daily p
                 ON p.source = t.source AND p.sector_type = t.sector_type
                 AND p.sector_id = t.sector_id AND p.trade_date = ? AND p.status='final'
                 AND (? IS NULL OR (p.available_at IS NOT NULL AND p.available_at <= ?))
               WHERE t.source=? AND t.sector_type='industry' AND t.trade_date = ?
                 AND t.status='final'
                 AND (? IS NULL OR (t.available_at IS NOT NULL AND t.available_at <= ?))
               ORDER BY t.sector_id''',
            [prev_trade_date, cutoff, cutoff, source, trade_date, cutoff, cutoff],
        ).fetchall()
        items = []
        for sid, sname, curr_c, prev_c, pct_col in rows:
            pct = None
            if pct_col is not None:
                try:
                    v = float(pct_col)
                    if v == v:
                        pct = v
                except (TypeError, ValueError):
                    pass
            if pct is None and curr_c is not None and prev_c is not None and float(prev_c) > 0:
                pct = (float(curr_c) / float(prev_c) - 1.0) * 100.0
            if pct is not None:
                items.append({'sector_id': str(sid), 'sector_name': str(sname), 'pct_change': round(pct, 2)})
        items.sort(key=lambda r: (-r['pct_change'], r['sector_id']))
        return {
            'hy_total': len(items),
            'hy_up': sum(1 for r in items if r['pct_change'] > 0),
            'hy_down': sum(1 for r in items if r['pct_change'] < 0),
            'hy_flat': sum(1 for r in items if r['pct_change'] == 0),
            'top': items[:5],
            'bottom': list(reversed(items[-3:])) if len(items) >= 3 else list(reversed(items)),
        }
