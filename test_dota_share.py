"""回放托管的离线测试：只碰临时目录，不联网、不写宿主。"""

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import dota_share as share


class ShareNameTest(unittest.TestCase):
    def test_name_is_random_and_matches_pattern(self):
        names = {share.new_name() for _ in range(200)}
        self.assertEqual(len(names), 200, "200 次生成不该撞名")
        for name in names:
            self.assertRegex(name, r"^d2r-[A-Za-z0-9_-]{12}\.html$")

    def test_pattern_accepts_own_names_and_rejects_others(self):
        self.assertTrue(share._NAME_RE.match(share.new_name()))
        for bad in ("index.html", "d2r-x.html", "d2r-../../etc/passwd.html",
                    "assets/d2r-abcdefgh.html", "d2r-abcdefgh.htm"):
            self.assertIsNone(share._NAME_RE.match(bad), bad)


class BaseUrlTest(unittest.TestCase):
    def test_normalize(self):
        cases = {
            "": "",
            "   ": "",
            "http://1.2.3.4:6185/": "http://1.2.3.4:6185",
            "https://x.cn/": "https://x.cn",
            "1.2.3.4:6185": "http://1.2.3.4:6185",
        }
        for raw, want in cases.items():
            self.assertEqual(share.normalize_base(raw), want, raw)

    def test_detect_gives_up_when_both_probes_fail(self):
        with mock.patch("urllib.request.urlopen", side_effect=OSError("no net")):
            self.assertEqual(share.detect_public_base(), "")

    def test_detect_rejects_non_ip_payload(self):
        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b"<html>not an ip</html>"

        with mock.patch("urllib.request.urlopen", return_value=Resp()):
            self.assertEqual(share.detect_public_base(), "")

    def test_detect_falls_back_to_second_probe(self):
        class Resp:
            def __init__(self, body):
                self.body = body

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return self.body

        calls = []

        def fake(url, timeout=0):
            calls.append(url)
            if "100.100" in url:
                raise OSError("metadata blocked")
            return Resp(b"203.0.113.9\n")

        with mock.patch("urllib.request.urlopen", side_effect=fake):
            self.assertEqual(share.detect_public_base(port=6185), "http://203.0.113.9:6185")
        self.assertEqual(len(calls), 2)


class PublishTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.dist = root / "dist"
        self.dist.mkdir()
        self.src = root / "replay.html"
        self.src.write_text("<html>ok</html>", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_publish_copies_and_returns_url(self):
        url = share.publish(self.src, dist_dir=self.dist, base_url="http://1.2.3.4:6185")
        self.assertIsNotNone(url)
        name = url.rsplit("/", 1)[-1]
        self.assertRegex(name, r"^d2r-[A-Za-z0-9_-]{12}\.html$")
        copy = self.dist / name
        self.assertTrue(copy.is_file())
        self.assertEqual(copy.read_text(encoding="utf-8"), "<html>ok</html>")
        # 源文件必须还在 —— 本地那份还要拿去当文件消息发
        self.assertTrue(self.src.is_file())

    def test_published_file_age_counts_from_now(self):
        old = time.time() - 10 * 86400
        os.utime(self.src, (old, old))
        url = share.publish(self.src, dist_dir=self.dist, base_url="http://x")
        copy = self.dist / url.rsplit("/", 1)[-1]
        self.assertGreater(copy.stat().st_mtime, time.time() - 60,
                           "刚发布的文件不能带着源文件的旧 mtime，否则马上被清理")

    def test_missing_source(self):
        self.assertIsNone(share.publish(self.dist / "nope.html", dist_dir=self.dist,
                                        base_url="http://x"))

    def test_missing_dist(self):
        self.assertIsNone(share.publish(self.src, dist_dir=self.dist / "none",
                                        base_url="http://x"))

    def test_no_base_url(self):
        with mock.patch.object(share, "detect_public_base", return_value=""):
            self.assertIsNone(share.publish(self.src, dist_dir=self.dist, base_url=""))
        self.assertEqual(list(self.dist.iterdir()), [], "探测不到公网地址时不该留下文件")

    def test_trailing_slash_in_base(self):
        url = share.publish(self.src, dist_dir=self.dist, base_url="http://1.2.3.4:6185/")
        self.assertTrue(url.startswith("http://1.2.3.4:6185/d2r-"))
        self.assertNotIn("//d2r-", url)


class PruneTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dist = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _touch(self, name, age_hours):
        p = self.dist / name
        p.write_text("x", encoding="utf-8")
        ts = time.time() - age_hours * 3600
        os.utime(p, (ts, ts))
        return p

    def test_removes_only_expired_own_files(self):
        old = self._touch("d2r-aaaaaaaaaaaa.html", 100)
        fresh = self._touch("d2r-bbbbbbbbbbbb.html", 1)
        foreign = self._touch("index.html", 1000)
        sneaky = self._touch("d2r-notes.txt", 1000)
        removed = share.prune(self.dist, ttl_hours=72)
        self.assertEqual(removed, 1)
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())
        self.assertTrue(foreign.exists(), "别人的文件一个都不能碰")
        self.assertTrue(sneaky.exists(), "只删 .html 且名字对得上的")

    def test_ttl_zero_disables(self):
        p = self._touch("d2r-cccccccccccc.html", 1000)
        self.assertEqual(share.prune(self.dist, ttl_hours=0), 0)
        self.assertTrue(p.exists())

    def test_missing_dir_is_not_an_error(self):
        self.assertEqual(share.prune(self.dist / "none"), 0)

    def test_subdirectories_untouched(self):
        sub = self.dist / "d2r-aaaaaaaaaaaa.html"
        sub.mkdir()
        self.assertEqual(share.prune(self.dist, ttl_hours=1), 0)
        self.assertTrue(sub.is_dir())

    def test_publish_prunes_old_files(self):
        stale = self._touch("d2r-dddddddddddd.html", 200)
        src = self.dist / "src.html"
        src.write_text("a", encoding="utf-8")
        url = share.publish(src, dist_dir=self.dist, base_url="http://x", ttl_hours=72)
        self.assertIsNotNone(url)
        self.assertFalse(stale.exists(), "发布时顺手清掉过期的")


class DefaultDirTest(unittest.TestCase):
    def test_returns_none_without_astrbot(self):
        with mock.patch.dict("sys.modules", {"astrbot": None}):
            # astrbot 存在但导入失败时也不能抛
            self.assertIsNone(share.default_dist_dir())

    def test_returns_dir_when_package_points_here(self):
        """包内 dist 有 index.html 时可用（老版本部署走这条）。"""
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "astrbot"
            dist = fake / "dashboard" / "dist"
            dist.mkdir(parents=True)
            (dist / "index.html").write_text("", encoding="utf-8")
            (fake / "__init__.py").write_text("", encoding="utf-8")
            mod = type("M", (), {"__file__": str(fake / "__init__.py")})
            with mock.patch.dict("sys.modules", {"astrbot": mod}):
                got = share.default_dist_dir()
            self.assertEqual(got, dist.resolve())

    def test_prefers_data_dir_over_package(self):
        """data/dist 优先 —— 这是 12-07 升级后真正被服务的目录。

        回归用例：本模块曾只认包内路径，AstrBot 升级到 data/dist 之后
        写进去的文件再也访问不到，托管链接全部 404。
        """
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            (data / "dist").mkdir(parents=True)
            (data / "dist" / "index.html").write_text("", encoding="utf-8")

            fake = Path(tmp) / "astrbot"
            pkg_dist = fake / "dashboard" / "dist"
            pkg_dist.mkdir(parents=True)
            (pkg_dist / "index.html").write_text("", encoding="utf-8")
            (fake / "__init__.py").write_text("", encoding="utf-8")
            mod = type("M", (), {"__file__": str(fake / "__init__.py")})

            fake_paths = mock.MagicMock()
            fake_paths.get_astrbot_data_path = lambda: str(data)
            with mock.patch.dict("sys.modules", {
                "astrbot": mod,
                "astrbot.core.utils.astrbot_path": fake_paths,
            }):
                got = share.default_dist_dir()
            self.assertEqual(got, (data / "dist").resolve(),
                             "必须优先用 data/dist，否则服务读不到")

    def test_rejects_dir_without_index_html(self):
        """没有 index.html 的目录不是有效 WebUI，不能往里写。

        实测：包内 dist 现在就没有 index.html（AstrBot 只把它当 bundled 回退），
        选中它等于把文件丢进黑洞。
        """
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "astrbot"
            (fake / "dashboard" / "dist").mkdir(parents=True)
            (fake / "__init__.py").write_text("", encoding="utf-8")
            mod = type("M", (), {"__file__": str(fake / "__init__.py")})
            with mock.patch.dict("sys.modules", {"astrbot": mod}):
                got = share.default_dist_dir()
            self.assertIsNone(got, "没有 index.html 的目录不该被选中")


if __name__ == "__main__":
    unittest.main()
