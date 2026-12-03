import unittest
from datetime import date, datetime
from zoneinfo import ZoneInfo
from sector_rotation.services.calendar import selected_dates, is_final_date
from sector_rotation.services.sync import invalid_reason

class CoreTests(unittest.TestCase):
    def test_calendar(self):
        dates = [date(2026,12,1),date(2026,12,2),date(2026,12,3)]
        self.assertEqual(selected_dates(dates,date(2026,12,6),2),dates[-2:])
        self.assertFalse(is_final_date(dates[-1],datetime(2026,12,3,15,59,tzinfo=ZoneInfo('Asia/Shanghai'))))
        self.assertTrue(is_final_date(dates[-1],datetime(2026,12,3,16,0,tzinfo=ZoneInfo('Asia/Shanghai'))))
    def test_invalid(self):
        self.assertIsNotNone(invalid_reason({'close':float('nan')}))
        self.assertIsNotNone(invalid_reason({'low':5,'high':4}))
        self.assertIsNone(invalid_reason({'close':4,'pct_change':-2}))

    def test_selected_dates_respects_start_end_and_empty_window(self):
        dates = [date(2026, 11, 30), date(2026, 12, 1), date(2026, 12, 2)]
        self.assertEqual(
            selected_dates(dates, date(2026, 12, 1), 20, start=date(2026, 12, 1)),
            [date(2026, 12, 1)],
        )
        self.assertEqual(selected_dates(dates, date(2026, 11, 1), 20), [])

    def test_final_date_converts_to_shanghai_timezone(self):
        utc = ZoneInfo('UTC')
        day = date(2026, 12, 3)
        self.assertFalse(is_final_date(day, datetime(2026, 12, 3, 7, 59, tzinfo=utc)))
        self.assertTrue(is_final_date(day, datetime(2026, 12, 3, 8, 0, tzinfo=utc)))

    def test_invalid_reason_covers_ohlc_volume_and_amount_boundaries(self):
        self.assertEqual(invalid_reason({'open': 0}), 'non-positive price')
        self.assertEqual(
            invalid_reason({'low': 4, 'high': 6, 'open': 3, 'close': 5}),
            'invalid OHLC',
        )
        self.assertEqual(invalid_reason({'volume': -1}), 'negative volume or amount')
        self.assertEqual(invalid_reason({'amount': float('inf')}), 'amount non-finite')
