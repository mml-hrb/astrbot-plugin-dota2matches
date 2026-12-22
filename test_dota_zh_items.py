import asyncio
import json
import tempfile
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


class HeroNameLearnTests(unittest.TestCase):
    """新英雄的缺词补译：待译键必须是英文名，不能是数字 ID。

    2026-12-16 线上事故：静态表还没有 150 号英雄时，把 ID "150" 当词交给模型，
    模型照字面译成「一百五十」并写进缓存，监听简报里新英雄就一直叫这个名字。
    """

    def test_new_hero_learn_key_is_english_name_not_id(self):
        zh = dota_zh.ZhNames(None)
        raw = {999: {"name": "npc_dota_hero_newhero", "localized_name": "Newhero"}}
        out = dota_zh.localize_heroes(raw, zh)
        # 静态表与缓存都没有时保持数据源给的英文名，不写垃圾译名
        self.assertEqual(out[999]["localized_name"], "Newhero")
        self.assertEqual(zh.pending().get("hero"), ["newhero"])

        seen: dict[str, list[str]] = {}

        async def fake(kind: str, keys: list[str]) -> dict[str, str]:
            seen[kind] = list(keys)
            return {key: "新英雄" for key in keys}

        self.assertTrue(asyncio.run(zh.fill_missing(fake)))
        self.assertEqual(seen["hero"], ["newhero"])
        again = dota_zh.localize_heroes(raw, zh)
        self.assertEqual(again[999]["localized_name"], "新英雄")
        self.assertIsNone(zh.pending().get("hero"))

    def test_legacy_numeric_hero_cache_is_ignored(self):
        zh = dota_zh.ZhNames(None)
        zh._cache["hero"]["999"] = "一百五十"  # 历史脏缓存：按 ID 翻出来的
        self.assertIsNone(zh.hero(999, "Newhero"))
        self.assertEqual(zh.pending().get("hero"), ["newhero"])
        # 静态表（人工校对）依旧优先
        self.assertEqual(zh.hero(150), "贝格至友")

    def test_learned_hero_name_persists_by_english_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "zh_names.json"
            zh = dota_zh.ZhNames(path)
            self.assertIsNone(zh.hero(999, "Newhero"))

            async def fake(kind: str, keys: list[str]) -> dict[str, str]:
                return {key: "新英雄" for key in keys}

            self.assertTrue(asyncio.run(zh.fill_missing(fake)))
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["hero"].get("newhero"), "新英雄")
            self.assertNotIn("999", data["hero"])

            reloaded = dota_zh.ZhNames(path).load()
            self.assertEqual(reloaded.hero(999, "Newhero"), "新英雄")


if __name__ == "__main__":
    unittest.main()
