"""回放分享的离线测试：只碰临时目录与本机回环地址，不联网、不写宿主。"""

import asyncio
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
            "http://1.2.3.4:6200/": "http://1.2.3.4:6200",
            "https://x.cn/": "https://x.cn",
            "1.2.3.4:6200": "http://1.2.3.4:6200",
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
            self.assertEqual(share.detect_public_base(port=6200), "http://203.0.113.9:6200")
        self.assertEqual(len(calls), 2)


class PublishTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.share = root / "replay_share"
        self.share.mkdir()
        self.src = root / "replay.html"
        self.src.write_text("<html>ok</html>", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_publish_copies_and_returns_url(self):
        url = share.publish(self.src, share_dir=self.share, base_url="http://1.2.3.4:6200")
        self.assertIsNotNone(url)
        name = url.rsplit("/", 1)[-1]
        self.assertRegex(name, r"^d2r-[A-Za-z0-9_-]{12}\.html$")
        copy = self.share / name
        self.assertTrue(copy.is_file())
        self.assertEqual(copy.read_text(encoding="utf-8"), "<html>ok</html>")
        # 源文件必须还在 —— 本地那份还要拿去当文件消息发
        self.assertTrue(self.src.is_file())

    def test_published_file_age_counts_from_now(self):
        old = time.time() - 10 * 86400
        os.utime(self.src, (old, old))
        url = share.publish(self.src, share_dir=self.share, base_url="http://x")
        copy = self.share / url.rsplit("/", 1)[-1]
        self.assertGreater(copy.stat().st_mtime, time.time() - 60,
                           "刚发布的文件不能带着源文件的旧 mtime，否则马上被清理")

    def test_missing_source(self):
        self.assertIsNone(share.publish(self.share / "nope.html", share_dir=self.share,
                                        base_url="http://x"))

    def test_missing_share_dir_argument(self):
        self.assertIsNone(share.publish(self.src, share_dir=None, base_url="http://x"))

    def test_creates_share_dir_when_absent(self):
        """分享目录不存在时自动建 —— 插件第一次跑不用人工先建目录。"""
        target = Path(self.tmp.name) / "fresh" / "replay_share"
        url = share.publish(self.src, share_dir=target, base_url="http://x")
        self.assertIsNotNone(url)
        self.assertTrue((target / url.rsplit("/", 1)[-1]).is_file())

    def test_no_base_url(self):
        with mock.patch.object(share, "detect_public_base", return_value=""):
            self.assertIsNone(share.publish(self.src, share_dir=self.share, base_url=""))
        self.assertEqual(list(self.share.iterdir()), [], "探测不到公网地址时不该留下文件")

    def test_trailing_slash_in_base(self):
        url = share.publish(self.src, share_dir=self.share, base_url="http://1.2.3.4:6200/")
        self.assertTrue(url.startswith("http://1.2.3.4:6200/d2r-"))
        self.assertNotIn("//d2r-", url)

    def test_never_touches_outside_share_dir(self):
        """只往 share_dir 里写，源文件所在目录不该多出任何东西。"""
        before = set(p.name for p in Path(self.tmp.name).iterdir())
        share.publish(self.src, share_dir=self.share, base_url="http://x")
        after = set(p.name for p in Path(self.tmp.name).iterdir())
        self.assertEqual(before, after)


class PruneTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.share = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _touch(self, name, age_hours):
        p = self.share / name
        p.write_text("x", encoding="utf-8")
        ts = time.time() - age_hours * 3600
        os.utime(p, (ts, ts))
        return p

    def test_removes_only_expired_own_files(self):
        old = self._touch("d2r-aaaaaaaaaaaa.html", 100)
        fresh = self._touch("d2r-bbbbbbbbbbbb.html", 1)
        foreign = self._touch("index.html", 1000)
        sneaky = self._touch("d2r-notes.txt", 1000)
        removed = share.prune(self.share, ttl_hours=72)
        self.assertEqual(removed, 1)
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())
        self.assertTrue(foreign.exists(), "别人的文件一个都不能碰")
        self.assertTrue(sneaky.exists(), "只删 .html 且名字对得上的")

    def test_ttl_zero_disables(self):
        p = self._touch("d2r-cccccccccccc.html", 1000)
        self.assertEqual(share.prune(self.share, ttl_hours=0), 0)
        self.assertTrue(p.exists())

    def test_missing_dir_is_not_an_error(self):
        self.assertEqual(share.prune(self.share / "none"), 0)

    def test_subdirectories_untouched(self):
        sub = self.share / "d2r-aaaaaaaaaaaa.html"
        sub.mkdir()
        self.assertEqual(share.prune(self.share, ttl_hours=1), 0)
        self.assertTrue(sub.is_dir())

    def test_publish_prunes_old_files(self):
        stale = self._touch("d2r-dddddddddddd.html", 200)
        src = self.share / "src.html"
        src.write_text("a", encoding="utf-8")
        url = share.publish(src, share_dir=self.share, base_url="http://x", ttl_hours=72)
        self.assertIsNotNone(url)
        self.assertFalse(stale.exists(), "发布时顺手清掉过期的")


class ShareDirTest(unittest.TestCase):
    def test_share_dir_lives_under_plugin_data_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            got = share.share_dir_for(tmp)
            self.assertEqual(got, Path(tmp) / "replay_share")
            self.assertTrue(got.is_dir())


class ShareServerTest(unittest.IsolatedAsyncioTestCase):
    """内置只读服务：起在本机回环的随机端口上，用裸 asyncio 发请求验证。"""

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.share = Path(self.tmp.name) / "replay_share"
        self.share.mkdir()
        # 一个"别人的"文件：名字不在白名单里，绝不能被服务出去
        (self.share / "index.html").write_text("secret", encoding="utf-8")
        self.src = Path(self.tmp.name) / "replay.html"
        self.src.write_text("<html>你好</html>", encoding="utf-8")
        self.srv = share.ShareServer(self.share, host="127.0.0.1", port=0)
        self.assertTrue(await self.srv.start())
        self.port = self.srv.bound_port

    async def asyncTearDown(self):
        await self.srv.stop()
        self.tmp.cleanup()

    async def _request(self, method: str, path: str):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        writer.write(
            f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n".encode()
        )
        await writer.drain()
        data = await asyncio.wait_for(reader.read(), timeout=5)
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:  # noqa: BLE001
            pass
        head, _, body = data.partition(b"\r\n\r\n")
        lines = head.split(b"\r\n")
        status = int(lines[0].split()[1])
        headers = {}
        for line in lines[1:]:
            key, _, value = line.partition(b":")
            headers[key.decode().strip().lower()] = value.decode().strip()
        return status, headers, body

    async def test_serves_published_file(self):
        url = share.publish(
            self.src, share_dir=self.share,
            base_url=f"http://127.0.0.1:{self.port}",
        )
        self.assertIsNotNone(url)
        name = url.rsplit("/", 1)[-1]
        status, headers, body = await self._request("GET", f"/{name}")
        self.assertEqual(status, 200)
        self.assertEqual(body.decode("utf-8"), "<html>你好</html>")
        self.assertIn("text/html", headers["content-type"])
        self.assertEqual(headers["cache-control"], "no-store")
        self.assertEqual(headers["x-content-type-options"], "nosniff")

    async def test_head_returns_headers_without_body(self):
        url = share.publish(self.src, share_dir=self.share, base_url="http://x")
        name = url.rsplit("/", 1)[-1]
        status, headers, body = await self._request("HEAD", f"/{name}")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")
        self.assertEqual(headers["content-length"], str(len("<html>你好</html>".encode())))

    async def test_foreign_file_is_not_served(self):
        status, _, body = await self._request("GET", "/index.html")
        self.assertEqual(status, 404)
        self.assertNotIn(b"secret", body)

    async def test_path_traversal_rejected(self):
        for path in ("/../replay.html", "/%2e%2e/replay.html",
                     "/replay_share/d2r-aaaaaaaaaaaa.html"):
            status, _, _ = await self._request("GET", path)
            self.assertEqual(status, 404, path)

    async def test_missing_own_name_is_404(self):
        status, _, _ = await self._request("GET", "/d2r-aaaaaaaaaaaa.html")
        self.assertEqual(status, 404)

    async def test_non_get_methods_rejected(self):
        status, headers, _ = await self._request("POST", "/d2r-aaaaaaaaaaaa.html")
        self.assertEqual(status, 405)
        self.assertEqual(headers["allow"], "GET, HEAD")

    async def test_start_is_idempotent_and_stop_is_clean(self):
        self.assertTrue(await self.srv.start(), "已在跑时再 start 不应报错")
        self.assertTrue(self.srv.running)
        await self.srv.stop()
        self.assertFalse(self.srv.running)
        await self.srv.stop()  # 重复 stop 不该抛
        self.assertTrue(await self.srv.start(), "停掉之后还能重新起")
        self.assertTrue(self.srv.running)


if __name__ == "__main__":
    unittest.main()
