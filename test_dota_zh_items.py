import json
import unittest
from pathlib import Path

import dota_zh


class ItemNameMappingTests(unittest.TestCase):
    def test_recent_item_keys_have_static_chinese_names(self):
        items = dota_zh._static_table()[dota_zh.KIND_ITEM]
        expected = {
            "bloodslinger": "血腥投带",
            "blood_grenade": "血腥榴弹",
            "royale_with_cheese": "奶酪块",
            "angels_demise": "绝刃",
            "devastator": "圣斧",
            "skypiercer": "破天之矛",
            "splintmail": "片甲",
            "shawl": "披巾",
            "tiara_of_selemene": "赛莉蒙妮之冠",
            "recipe_bloodslinger": "血腥投带卷轴",
            "recipe_skypiercer": "破天之矛卷轴",
            "recipe_angels_demise": "绝刃卷轴",
            "recipe_devastator": "圣斧卷轴",
        }
        for key, name in expected.items():
            with self.subTest(key=key):
                self.assertEqual(items[key], name)

    def test_new_hero_bex_has_chinese_name_and_abilities(self):
        table = dota_zh._static_table()
        self.assertEqual(table["hero"]["150"], "贝格至友")
        expected = {
            "bex_madness": "疯狂之渊",
            "bex_cosmic_horrors": "寰宇魔物",
            "bex_cosmic_horrors_unit": "寰宇魔物",
            "bex_eldritch_grasp": "邪异之握",
            "bex_shriek": "舒格斯尖啸",
            "bex_shriek_stop": "停止尖啸",
            "bex_howling_mass": "神嚎之沌",
            "bex_engorge": "鲸吞",
            "bex_tendril": "彼端触须",
            "bex_tendril_strike": "触手猛击",
        }
        for key, name in expected.items():
            with self.subTest(key=key):
                self.assertEqual(table["ability"][key], name)

    def test_item_keys_are_unique_json_object_entries(self):
        text = Path("dota_zh_data.json").read_text(encoding="utf-8")
        pairs = json.loads(text, object_pairs_hook=lambda pairs: pairs)
        item_pairs = next(value for key, value in pairs if key == "items")
        keys = [key for key, _ in item_pairs]
        self.assertEqual(len(keys), len(set(keys)))


if __name__ == "__main__":
    unittest.main()
