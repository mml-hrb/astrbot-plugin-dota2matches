"""Regression tests for high-frame replay spell target positions."""
import unittest

import dota_fight_html as renderer


class CastTargetPositionTests(unittest.TestCase):
    def test_dump_ability_xy_is_a_direct_cast_location(self):
        event = {"type": "DOTA_COMBATLOG_ABILITY", "x": 18000, "y": 19000}
        self.assertEqual(renderer._combat_event_location(event), {"x": 18000.0, "y": 19000.0})

    def test_damage_event_location_is_extracted_as_hit_point_candidate(self):
        event = {"type": "DOTA_COMBATLOG_DAMAGE", "x": 18000, "y": 19000}
        self.assertEqual(renderer._combat_event_location(event), {"x": 18000.0, "y": 19000.0})

    def test_combat_location_outside_map_is_rejected(self):
        event = {"type": "DOTA_COMBATLOG_ABILITY", "x": 100, "y": 100}
        self.assertIsNone(renderer._combat_event_location(event))
    def test_target_hero_coordinates_are_sampled_at_cast_time(self):
        series = {
            "lina": {10.0: (100, 100, 0, 1000, 1000)},
            "pudge": {
                109.9: (100, 100, 0, 2000, 3000),
                110.0: (100, 100, 0, 2100, 3100),
                110.1: (100, 100, 0, 2200, 3200),
            },
        }
        result = renderer._target_positions([1, 1, -1], 110.0, ["lina", "pudge"], series)
        self.assertEqual(result, [{"g": 1, "x": 2100, "y": 3100}])

    def test_non_hero_targets_are_omitted_without_inventing_coordinates(self):
        series = {"lina": {10.0: (100, 100, 0, 1000, 1000)}}
        result = renderer._target_positions([-1, 4], 110.0, ["lina"], series)
        self.assertEqual(result, [])

    def test_missing_target_series_is_omitted(self):
        result = renderer._target_positions([1], 110.0, ["lina", "pudge"], {"lina": {}})
        self.assertEqual(result, [])


if __name__ == "__main__":
    unittest.main()
