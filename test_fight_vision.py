"""Regression tests for replay vision (visibility.csv → per-frame enemy-visibility series)."""
import os
import tempfile
import unittest

import dota_fight_html as renderer


class VisibilityReadingTests(unittest.TestCase):
    def _write(self, text):
        fd, path = tempfile.mkstemp(suffix=".csv")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        self.addCleanup(os.remove, path)
        return path

    def test_enemy_side_column_is_used_per_team(self):
        # 0–4 天辉看 dire 列；5–9 夜魇看 radiant 列；unknown 跳过
        path = self._write(
            "t,player_id,hero,entity_index,entity_serial,radiant,dire\n"
            "12.0,3,npc_dota_hero_mirana,1,1,visible,hidden\n"
            "10.0,7,npc_dota_hero_pangolier,2,1,visible,hidden\n"
            "11.0,8,npc_dota_hero_rubick,3,1,unknown,hidden\n"
            "13.0,0,npc_dota_hero_silencer,4,1,hidden,visible\n"
        )
        events = renderer.read_visibility(path)
        self.assertEqual(
            events,
            [
                {"t": 10.0, "key": "pangolier", "sees": True},   # 夜魇，看 radiant=visible
                {"t": 12.0, "key": "mirana", "sees": False},     # 天辉，看 dire=hidden
                {"t": 13.0, "key": "silencer", "sees": True},    # 天辉，看 dire=visible
            ],
        )

    def test_missing_file_is_empty(self):
        self.assertEqual(renderer.read_visibility("/no/such/visibility.csv"), [])

    def test_holder_filter_ignores_fresh_flip(self):
        events = [
            {"t": 8.0, "key": "x", "sees": True},
            {"t": 10.0, "key": "x", "sees": True},
            {"t": 10.5, "key": "x", "sees": False},
        ]
        # 10.6 刚翻转 0.1s：不算数，沿用之前站得住的 visible
        self.assertIs(renderer.visibility_at(events, 10.6), True)
        # 12.0 时 hidden 已维持 1.5s：算数
        self.assertIs(renderer.visibility_at(events, 12.0), False)
        # 第一条之前没有任何记录 → None（不是 False）
        self.assertIsNone(renderer.visibility_at(events, 7.9))

    def test_build_vision_converts_vis_axis_to_combat_axis(self):
        # vis 轴 80.0=hidden、81.0=visible；off=18.4 → 对应 combat 轴 98.4 / 99.4
        events = [
            {"t": 80.0, "key": "silencer", "sees": False},
            {"t": 81.0, "key": "silencer", "sees": True},
        ]
        t0, dt, nf, off = 100.0, 0.1, 25, 18.4
        vision = renderer.build_vision(events, ["silencer", "skeleton_king"], t0, nf, dt, off)
        arr = vision["series"]["silencer"]
        self.assertEqual(vision["hold"], renderer.VIS_MIN_HOLD)
        self.assertEqual(vision["step"], dt)
        self.assertEqual(len(arr), nf)
        # 帧 8 = combat 100.8 → vis 82.4：visible 只站住 1.4s，按 held 规则仍算 0
        self.assertEqual(arr[8], 0)
        # 帧 9 = combat 100.9 → vis 82.5：visible 满 1.5s → 1
        self.assertEqual(arr[9], 1)
        # 完全没有记录的英雄整段是 2（未知），不能当成「在雾里」
        self.assertEqual(vision["series"]["skeleton_king"], [2] * nf)


if __name__ == "__main__":
    unittest.main()
