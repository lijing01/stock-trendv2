import unittest
from datetime import date, timedelta

from sector_rotation.services.scoring import (
    BenchmarkDaily,
    SectorDaily,
    SectorSeries,
    observe_basic,
    percentile_scores,
    score_hotspots,
)


class ScoringTests(unittest.TestCase):
    def setUp(self):
        start = date(2026, 10, 1)
        self.days = [start + timedelta(days=index) for index in range(30)]
        self.benchmark = [BenchmarkDaily(day, 100 + index) for index, day in enumerate(self.days)]

    def sector(self, sector_id, slope, *, missing_amount=False, breadth=True):
        bars = []
        for index, day in enumerate(self.days):
            amount = 100.0 if index < 27 else 200.0
            if missing_amount and index == 10:
                amount = None
            bars.append(SectorDaily(day, 100 + slope * index, amount, slope))
        return SectorSeries(
            "fixture", "concept", sector_id, sector_id, bars,
            rising_member_ratio=0.9 if breadth else None,
            above_ma10_member_ratio=0.8 if breadth else None,
            breadth_coverage=0.95 if breadth else None,
        )

    def test_percentile_uses_average_tie_rank_and_rejects_single_sample(self):
        self.assertEqual(percentile_scores({"a": 1, "b": 1, "c": 3}), {"a": 25.0, "b": 25.0, "c": 100.0})
        self.assertEqual(percentile_scores({"only": 2}), {"only": None})

    def test_full_and_light_scores_are_versioned_and_do_not_reweight_missing(self):
        sectors = [self.sector("strong", 2), self.sector("weak", 0.2, breadth=False)]
        full = score_hotspots(sectors, self.benchmark, self.days, as_of=self.days[-1])
        light = score_hotspots(sectors, self.benchmark, self.days, as_of=self.days[-1], model_version="light_v1")
        full_by_id = {item.sector_id: item for item in full}
        light_by_id = {item.sector_id: item for item in light}
        self.assertIsNotNone(full_by_id["strong"].total_score)
        self.assertIsNone(full_by_id["weak"].total_score)
        self.assertEqual(full_by_id["weak"].missing_factors, ("breadth",))
        self.assertIsNotNone(light_by_id["weak"].total_score)
        self.assertEqual(light_by_id["weak"].model_version, "light_v1")

    def test_missing_calendar_bar_propagates_to_factor_and_unknown_stage(self):
        incomplete = self.sector("incomplete", 1)
        incomplete = SectorSeries(
            incomplete.source, incomplete.sector_type, incomplete.sector_id, incomplete.sector_name,
            [bar for bar in incomplete.daily if bar.trade_date != self.days[-6]],
        )
        peer = self.sector("peer", 0.5)
        result = {item.sector_id: item for item in score_hotspots(
            [incomplete, peer], self.benchmark, self.days, as_of=self.days[-1], model_version="light_v1"
        )}["incomplete"]
        self.assertIsNone(result.rs_score)
        self.assertIsNone(result.total_score)
        self.assertIn("rs", result.missing_factors)
        self.assertEqual(result.stage, "未知")
        self.assertEqual(result.stage_reasons, ("更高优先级阶段的关键字段缺失",))

    def test_stage_priority_selects_climax_before_fermentation(self):
        sectors = [self.sector(f"s{index:02}", 30 - index) for index in range(21)]
        result = {item.sector_id: item for item in score_hotspots(
            sectors, self.benchmark, self.days, as_of=self.days[-1]
        )}["s00"]
        self.assertEqual(result.stage, "高潮")
        self.assertEqual(result.current_rank, 1.0)
        self.assertIn("当前Top5", result.stage_reasons)

    def test_daily_rank_breaks_equal_change_by_stable_sector_id(self):
        sectors = [self.sector(f"s{index:02}", 1) for index in reversed(range(21))]
        result = {item.sector_id: item for item in score_hotspots(
            sectors, self.benchmark, self.days, as_of=self.days[-1]
        )}
        self.assertEqual(result["s00"].current_rank, 1.0)
        self.assertEqual(result["s20"].current_rank, 21.0)

    def test_unknown_higher_priority_rule_blocks_lower_priority_label(self):
        target_bars = []
        for index, day in enumerate(self.days):
            target_bars.append(SectorDaily(day, 100 + index, 200 if index >= 27 else 100, 2 if index == 29 else 0))
        target = SectorSeries("fixture", "concept", "target", "target", target_bars)
        peers = [self.sector(f"peer{index:02}", 1) for index in range(20)]
        result = {item.sector_id: item for item in score_hotspots(
            [target, *peers], self.benchmark, self.days, as_of=self.days[-1]
        )}["target"]
        self.assertEqual(result.current_rank, 1.0)
        self.assertEqual(result.stage, "未知")
        self.assertNotEqual(result.stage, "启动")

    def test_model_validates_calendar_and_breadth_coverage(self):
        with self.assertRaises(ValueError):
            score_hotspots([], [], list(reversed(self.days)), as_of=self.days[-1])
        low_coverage = self.sector("low", 1)
        low_coverage = SectorSeries(
            low_coverage.source, low_coverage.sector_type, low_coverage.sector_id,
            low_coverage.sector_name, low_coverage.daily, 0.9, 0.9, 0.89,
        )
        peer = self.sector("peer", 0.5)
        result = {item.sector_id: item for item in score_hotspots(
            [low_coverage, peer], self.benchmark, self.days, as_of=self.days[-1]
        )}["low"]
        self.assertIsNone(result.breadth_score)
        self.assertIsNone(result.total_score)
        self.assertEqual(result.stage, "未知")

    def test_r5_r10_populated_and_basic_observation_has_no_model_score(self):
        sectors = [self.sector("strong", 2), self.sector("weak", 0.2, breadth=False)]
        light = {
            item.sector_id: item
            for item in score_hotspots(sectors, self.benchmark, self.days, as_of=self.days[-1], model_version="light_v1")
        }
        self.assertIsNotNone(light["strong"].r5)
        self.assertIsNotNone(light["strong"].r10)

        basic = {
            item.sector_id: item
            for item in observe_basic(sectors, self.days, as_of=self.days[-1])
        }
        self.assertEqual(basic["strong"].r5, light["strong"].r5)
        self.assertEqual(basic["strong"].r10, light["strong"].r10)
        self.assertEqual(basic["strong"].trend_score, light["strong"].trend_score)
        self.assertIn("benchmark", basic["strong"].missing_factors)


if __name__ == "__main__":
    unittest.main()
