from pathlib import Path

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
