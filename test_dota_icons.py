"""技能图标模块的测试。

**一律不联网**：`_download` 全部打桩。真实网络会偶发失败，拿它当测试前提
等于让用例随机红 —— 而这个模块的核心承诺恰恰是「取不到也要安静地继续」。
"""

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import dota_icons as icons  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


class IconUrlTest(unittest.TestCase):
    def test_ability_uses_entity_name_directly(self):
        self.assertEqual(
            icons.icon_url("rubick_fade_bolt"),
            icons.CDN_BASE + "/abilities/rubick_fade_bolt.png",
        )

    def test_item_drops_prefix_and_changes_folder(self):
        self.assertEqual(
            icons.icon_url("item_smoke_of_deceit"),
            icons.CDN_BASE + "/items/smoke_of_deceit.png",
        )

    def test_bare_item_prefix_is_rejected(self):
        self.assertEqual(icons.icon_url("item_"), "")

    def test_rejects_names_that_could_escape_the_url(self):
        """实体名会直接拼进 URL 和缓存文件名，两种注入都要挡住。"""
        for bad in ("../etc/passwd", "Rubick_Fade_Bolt", "rubick fade", "a" * 81, "", None):
            with self.subTest(bad=bad):
                self.assertEqual(icons.icon_url(bad), "")

    def test_old_hero_prefix_is_kept_as_is(self):
        # windrunner 是游戏里的旧名，CDN 上就是这个文件名；
        # 改成 windranger 反而 404（实测过）。
        self.assertIn(
            "/abilities/windrunner_powershot.png", icons.icon_url("windrunner_powershot")
        )

    def test_nevermore_is_not_shadow_fiend(self):
        # 影魔的内部名一直是 nevermore，按常用名去猜会错。
        self.assertIn("/abilities/nevermore_requiem.png", icons.icon_url("nevermore_requiem"))


class IconUrlsTest(unittest.TestCase):
    def test_builds_mapping_and_dedups(self):
        out = icons.icon_urls(["rubick_fade_bolt", "rubick_fade_bolt", "axe_culling_blade"])
        self.assertEqual(list(out), ["rubick_fade_bolt", "axe_culling_blade"])

    def test_skips_unusable_and_empty(self):
        out = icons.icon_urls([None, "", "../evil", "ok_skill"])
        self.assertEqual(list(out), ["ok_skill"])

    def test_limit_caps_the_page_size(self):
        self.assertEqual(len(icons.icon_urls([f"skill_{i}" for i in range(100)], limit=3)), 3)

    def test_empty_input(self):
        self.assertEqual(icons.icon_urls([]), {})
        self.assertEqual(icons.icon_urls(None), {})


class FetchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dota_icon_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _patch(self, blob=PNG):
        return mock.patch.object(icons, "_download", return_value=blob)

    def test_empty_input_touches_no_network(self):
        with mock.patch.object(icons, "_download") as dl:
            self.assertEqual(icons.fetch_icons([]), {})
            self.assertEqual(icons.fetch_icons(None), {})
            dl.assert_not_called()

    def test_returns_data_uri(self):
        with self._patch():
            out = icons.fetch_icons(["rubick_fade_bolt"], self.tmp)
        self.assertEqual(len(out), 1)
        self.assertTrue(out["rubick_fade_bolt"].startswith("data:image/png;base64,"))

    def test_dedup_and_limit(self):
        with mock.patch.object(icons, "_download", return_value=PNG) as dl:
            out = icons.fetch_icons(["a_skill", "a_skill", "b_skill", "c_skill"], self.tmp, limit=2)
        self.assertEqual(sorted(out), ["a_skill", "b_skill"])
        self.assertEqual(dl.call_count, 2)

    def test_unsafe_names_never_reach_the_network(self):
        with mock.patch.object(icons, "_download", return_value=PNG) as dl:
            out = icons.fetch_icons(["../evil", "ok_skill"], self.tmp)
        self.assertEqual(list(out), ["ok_skill"])
        self.assertEqual(dl.call_count, 1)

    def test_failure_is_silent(self):
        with self._patch(blob=None):
            self.assertEqual(icons.fetch_icons(["rubick_fade_bolt"], self.tmp), {})

    def test_second_call_hits_disk_cache(self):
        with mock.patch.object(icons, "_download", return_value=PNG) as dl:
            icons.fetch_icons(["rubick_fade_bolt"], self.tmp)
            icons.fetch_icons(["rubick_fade_bolt"], self.tmp)
        self.assertEqual(dl.call_count, 1)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "rubick_fade_bolt.png")))

    def test_failure_leaves_no_cache_entry(self):
        with self._patch(blob=None):
            icons.fetch_icons(["rubick_fade_bolt"], self.tmp)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "rubick_fade_bolt.png")))

    def test_no_cache_dir_still_works(self):
        with mock.patch.object(icons, "_download", return_value=PNG) as dl:
            icons.fetch_icons(["rubick_fade_bolt"], self.tmp)
            icons.fetch_icons(["rubick_fade_bolt"], None)  # 不落盘 → 必须重新下
        self.assertEqual(dl.call_count, 2)

    def test_download_rejects_non_png_payload(self):
        """CDN 找不到图时可能回一段 HTML，认 magic 比认状态码可靠。"""
        with mock.patch.object(icons.urllib.request, "urlopen") as op:
            op.return_value.__enter__.return_value.status = 200
            op.return_value.__enter__.return_value.read.return_value = b"<html>nope</html>"
            self.assertIsNone(icons._download("http://x/y.png", 1))

    def test_download_rejects_oversized_payload(self):
        with mock.patch.object(icons.urllib.request, "urlopen") as op:
            op.return_value.__enter__.return_value.status = 200
            op.return_value.__enter__.return_value.read.return_value = (
                b"\x89PNG\r\n\x1a\n" + b"0" * (icons.MAX_ICON_BYTES + 10)
            )
            self.assertIsNone(icons._download("http://x/y.png", 1))


if __name__ == "__main__":
    unittest.main(verbosity=2)
