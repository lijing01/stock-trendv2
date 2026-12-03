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
