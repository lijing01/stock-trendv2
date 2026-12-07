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
