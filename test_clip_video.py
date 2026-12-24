"""集锦「直出视频」的离线测试：环境判定用假的 capture 模块，录制用临时假脚本。

不启动 Dota 2、不联网、不写宿主（只在临时目录里跑）。
"""

import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import dota_clip_video as cv


def _fake_capture(dota2="/x/dota2.exe", ffmpeg="/x/ffmpeg", running=False):
    return types.SimpleNamespace(
        find_dota2=lambda given: dota2,
        find_ffmpeg=lambda given: ffmpeg,
        dota_running=lambda: running,
    )


class DetectEnvTest(unittest.TestCase):
    def test_non_windows_is_not_capable(self):
        with mock.patch.object(cv.os, "name", "posix"):
            env = cv.detect_env()
        self.assertFalse(env.ok)
        self.assertIn("Windows", env.reason)

    def test_windows_ok_when_dota2_and_ffmpeg_present(self):
        with mock.patch.object(cv.os, "name", "nt"), \
             mock.patch.object(cv, "_load_capture", return_value=_fake_capture()):
            env = cv.detect_env()
        self.assertTrue(env.ok)
        self.assertEqual(env.dota2, "/x/dota2.exe")
        self.assertEqual(env.ffmpeg, "/x/ffmpeg")
        self.assertEqual(env.reason, "")

    def test_missing_dota2_reported(self):
        with mock.patch.object(cv.os, "name", "nt"), \
             mock.patch.object(cv, "_load_capture", return_value=_fake_capture(dota2="")):
            env = cv.detect_env()
        self.assertFalse(env.ok)
        self.assertIn("dota2", env.reason)

    def test_missing_ffmpeg_reported(self):
        with mock.patch.object(cv.os, "name", "nt"), \
             mock.patch.object(cv, "_load_capture", return_value=_fake_capture(ffmpeg="")):
            env = cv.detect_env()
        self.assertFalse(env.ok)
        self.assertIn("ffmpeg", env.reason)

    def test_dota_running_reported(self):
        with mock.patch.object(cv.os, "name", "nt"), \
             mock.patch.object(cv, "_load_capture", return_value=_fake_capture(running=True)):
            env = cv.detect_env()
        self.assertFalse(env.ok)
        self.assertTrue(env.dota_running)
        self.assertIn("正在运行", env.reason)

    def test_explicit_paths_are_forwarded(self):
        seen = {}

        def find_dota2(given):
            seen["dota2"] = given
            return "D:/custom/dota2.exe"

        def find_ffmpeg(given):
            seen["ffmpeg"] = given
            return "D:/custom/ffmpeg.exe"

        fake = types.SimpleNamespace(
            find_dota2=find_dota2, find_ffmpeg=find_ffmpeg, dota_running=lambda: False
        )
        with mock.patch.object(cv.os, "name", "nt"), \
             mock.patch.object(cv, "_load_capture", return_value=fake):
            env = cv.detect_env("D:/custom/dota2.exe", "D:/custom/ffmpeg.exe")
        self.assertTrue(env.ok)
        self.assertEqual(
            seen, {"dota2": "D:/custom/dota2.exe", "ffmpeg": "D:/custom/ffmpeg.exe"}
        )

    def test_real_capture_script_loads(self):
        """随包的 capture.py 真能加载、查找函数都在（本机没装 Dota 也不该抛）。"""
        mod = cv._load_capture()
        self.assertIsNotNone(mod)
        self.assertTrue(callable(mod.find_dota2))
        self.assertTrue(callable(mod.find_ffmpeg))
        self.assertTrue(callable(mod.dota_running))


_OK_SCRIPT = """\
import json, os, sys
args = sys.argv[1:]
task, out = args[0], args[args.index("--out") + 1]
os.makedirs(out, exist_ok=True)
mp4 = os.path.join(out, "100_highlights.mp4")
with open(mp4, "wb") as fh:
    fh.write(b"video")
with open(os.path.join(out, "result.json"), "w", encoding="utf-8") as fh:
    json.dump({"match_id": 100, "combined": mp4, "clips": []}, fh)
with open(os.path.join(os.path.dirname(os.path.abspath(task)), "argv.txt"), "w") as fh:
    fh.write("|".join(args))
print("done")
"""

_PARTIAL_SCRIPT = """\
import json, os, sys
args = sys.argv[1:]
out = args[args.index("--out") + 1]
os.makedirs(out, exist_ok=True)
mp4 = os.path.join(out, "100_highlights.mp4")
open(mp4, "wb").write(b"video")
json.dump({"combined": mp4, "clips": []}, open(os.path.join(out, "result.json"), "w"))
sys.exit(1)
"""

_FAIL_SCRIPT = """\
import sys
print("找不到 dota2.exe：用 --dota2 指定，或确认 Steam 库里有 Dota 2。")
sys.exit(2)
"""

_SLEEP_SCRIPT = "import time\ntime.sleep(30)\n"


class ExportVideoTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.task = self.root / "100.clip.json"
        self.task.write_text("{}", encoding="utf-8")
        self.out = self.root / "out"

    async def asyncTearDown(self):
        self.tmp.cleanup()

    def _script(self, body: str) -> Path:
        path = self.root / "fake_capture.py"
        path.write_text(body, encoding="utf-8")
        return path

    async def test_success_returns_mp4_path(self):
        script = self._script(_OK_SCRIPT)
        with mock.patch.object(cv, "capture_script", return_value=str(script)):
            ok, mp4, why = await cv.export_video(self.task, self.out)
        self.assertTrue(ok, why)
        self.assertTrue(mp4.endswith("100_highlights.mp4"))
        self.assertTrue(Path(mp4).is_file())
        self.assertEqual(why, "")
        self.assertTrue((self.out / "capture.log").is_file())
        argv = (self.root / "argv.txt").read_text()
        self.assertIn("--out", argv)
        self.assertIn("clips", argv)

    async def test_dota2_and_ffmpeg_paths_forwarded(self):
        script = self._script(_OK_SCRIPT)
        with mock.patch.object(cv, "capture_script", return_value=str(script)):
            ok, _mp4, _why = await cv.export_video(
                self.task, self.out, dota2="D:/d2/dota2.exe", ffmpeg="D:/ff/ffmpeg.exe"
            )
        self.assertTrue(ok)
        argv = (self.root / "argv.txt").read_text()
        self.assertIn("--dota2|D:/d2/dota2.exe", argv)
        self.assertIn("--ffmpeg|D:/ff/ffmpeg.exe", argv)

    async def test_partial_success_still_returns_combined_video(self):
        """退出码 1（有段失败）但整片拼出来了 —— 仍算成功，把视频发出去。"""
        script = self._script(_PARTIAL_SCRIPT)
        with mock.patch.object(cv, "capture_script", return_value=str(script)):
            ok, mp4, _why = await cv.export_video(self.task, self.out)
        self.assertTrue(ok)
        self.assertTrue(Path(mp4).is_file())

    async def test_preflight_failure_reports_log_tail(self):
        script = self._script(_FAIL_SCRIPT)
        with mock.patch.object(cv, "capture_script", return_value=str(script)):
            ok, mp4, why = await cv.export_video(self.task, self.out)
        self.assertFalse(ok)
        self.assertEqual(mp4, "")
        self.assertIn("退出码 2", why)
        self.assertIn("dota2.exe", why)

    async def test_timeout_kills_and_reports(self):
        script = self._script(_SLEEP_SCRIPT)
        with mock.patch.object(cv, "capture_script", return_value=str(script)):
            ok, mp4, why = await cv.export_video(self.task, self.out, timeout=1.0)
        self.assertFalse(ok)
        self.assertEqual(mp4, "")
        self.assertIn("超时", why)

    async def test_missing_script(self):
        with mock.patch.object(cv, "capture_script", return_value=str(self.root / "nope.py")):
            ok, mp4, why = await cv.export_video(self.task, self.out)
        self.assertFalse(ok)
        self.assertEqual(mp4, "")
        self.assertIn("capture.py", why)

    async def test_result_json_without_file_is_failure(self):
        body = (
            "import json, os, sys\n"
            "args = sys.argv[1:]\n"
            "out = args[args.index('--out') + 1]\n"
            "os.makedirs(out, exist_ok=True)\n"
            "json.dump({'combined': os.path.join(out, 'ghost.mp4')}, "
            "open(os.path.join(out, 'result.json'), 'w'))\n"
        )
        script = self._script(body)
        with mock.patch.object(cv, "capture_script", return_value=str(script)):
            ok, mp4, why = await cv.export_video(self.task, self.out)
        self.assertFalse(ok)
        self.assertTrue(why)


if __name__ == "__main__":
    unittest.main()
