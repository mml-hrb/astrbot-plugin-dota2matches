"""集锦录制器（tools/dota-clip/capture.py）里「读原值 / 恢复」逻辑的离线测试。

不起游戏、不连端口：用假的 Console 验 ConsoleVars 的记账与回读确认，
用字符串验 parse_cvar_echo 对各种回显格式的解析。
"""

import importlib.util
import os
import shutil
import tempfile
import unittest

_CAPTURE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "tools", "dota-clip", "capture.py"
)
_spec = importlib.util.spec_from_file_location("_dota_clip_capture_test", _CAPTURE_PATH)
capture = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(capture)


class ParseCvarEchoTest(unittest.TestCase):
    def test_plain_format(self):
        self.assertEqual(capture.parse_cvar_echo("dota_hide_cursor = 1"), "1")
        self.assertEqual(capture.parse_cvar_echo("fps_max = 400"), "400")

    def test_source_quoted_format_with_default(self):
        self.assertEqual(
            capture.parse_cvar_echo('"dota_hide_cursor" = "0" ( def. "0" )'), "0"
        )
        self.assertEqual(
            capture.parse_cvar_echo('"fps_max" = "400" ( def. "400" )'), "400"
        )

    def test_unquoted_with_trailing_default(self):
        self.assertEqual(capture.parse_cvar_echo("mat_vsync = 0 ( def. 0 )"), "0")

    def test_echo_line_without_value_is_rejected(self):
        # 输入命令的原样回显（只有名字、没有 =）不能被当成值
        self.assertIsNone(capture.parse_cvar_echo("dota_hide_cursor"))
        self.assertIsNone(capture.parse_cvar_echo(""))

    def test_empty_quoted_value_is_none(self):
        self.assertIsNone(capture.parse_cvar_echo('x = ""'))


class FakeConsole:
    """假 Console：记下送出去的每条命令；送 `name value` 会改内部值。"""

    def __init__(self, values, *, ignore=()):
        self.values = dict(values)
        self.sent: list[str] = []
        self.ignore = set(ignore)  # 原样不生效的整条命令

    def get(self, name, timeout=2.5):
        return self.values.get(name)

    def send(self, cmd):
        self.sent.append(cmd)
        if cmd in self.ignore:
            return
        parts = cmd.split(None, 1)
        if len(parts) == 2 and parts[0] in self.values:
            self.values[parts[0]] = parts[1]


class ConsoleVarsTest(unittest.TestCase):
    def test_set_and_restore_roundtrip(self):
        con = FakeConsole({"fps_max": "400", "mat_vsync": "0", "sv_cheats": "0"})
        cv = capture.ConsoleVars(con)
        self.assertTrue(cv.set("fps_max", "60"))
        self.assertTrue(cv.set("mat_vsync", "1"))
        self.assertEqual(con.values["fps_max"], "60")
        self.assertEqual(con.values["mat_vsync"], "1")

        bad = cv.restore()
        self.assertEqual(bad, [])
        self.assertEqual(con.values["fps_max"], "400")
        self.assertEqual(con.values["mat_vsync"], "0")
        # 逆序恢复
        restores = [c for c in con.sent if c in ("fps_max 400", "mat_vsync 0")]
        self.assertEqual(restores, ["mat_vsync 0", "fps_max 400"])

    def test_unreadable_orig_still_applied_and_flagged(self):
        """读不到原值：照样设（录制需要），但收尾恢复要把它报出来（交给设置文件快照兜底）。"""
        con = FakeConsole({"fps_max": "400"})
        cv = capture.ConsoleVars(con)
        self.assertTrue(cv.set("fps_max", "60"))
        self.assertTrue(cv.set("no_such_var", "1"))
        self.assertEqual(con.values["fps_max"], "60")
        self.assertIn("no_such_var 1", con.sent)
        bad = cv.restore()
        self.assertEqual(bad, ["no_such_var"])
        self.assertEqual(con.values["fps_max"], "400")

    def test_restore_succeeds_when_only_float_formatting_differs(self):
        con = FakeConsole({"fps_max": "120.000000"})
        cv = capture.ConsoleVars(con)
        cv.set("fps_max", "60")
        raw_get = con.get
        con.get = lambda name, timeout=2.5: (  # 模拟回显把浮点尾巴省掉
            "120" if raw_get(name, timeout) == "120.000000" else raw_get(name, timeout)
        )
        self.assertEqual(cv.restore(), [])
        self.assertEqual(con.values["fps_max"], "120.000000")

    def test_restore_reports_vars_that_did_not_take(self):
        """恢复命令没生效（回读还是改后的值）→ 要报出来，而不是静默当成功。"""
        con = FakeConsole({"fps_max": "400", "mat_vsync": "0"}, ignore={"fps_max 400"})
        cv = capture.ConsoleVars(con)
        cv.set("fps_max", "60")
        cv.set("mat_vsync", "1")
        bad = cv.restore()
        self.assertEqual(bad, ["fps_max"])  # fps_max 回写失败；mat_vsync 恢复成功
        self.assertEqual(con.values["mat_vsync"], "0")
        self.assertEqual(con.values["fps_max"], "60")


class UserCfgGuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dota_cfg_guard_")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _write(self, path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)

    def _read(self, path):
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read()

    def test_restores_changed_files_and_drops_new_ones(self):
        g = os.path.join(self.tmp, "game_cfg")
        self._write(os.path.join(g, "config.cfg"), 'fps_max "240"\n')
        self._write(os.path.join(g, "autoexec.cfg"), "echo hi\n")
        self._write(os.path.join(g, "gamestate_integration", "other.cfg"), "keep\n")
        guard = capture.UserCfgGuard([g, os.path.join(self.tmp, "missing")])

        # 模拟 Dota 2 退出时把改过的设置写回去：config.cfg 变、多了 video.txt、子目录也动了
        self._write(os.path.join(g, "config.cfg"), 'fps_max "60"\n')
        self._write(os.path.join(g, "video.txt"), '"setting.defaultres" "1920"\n')
        self._write(os.path.join(g, "gamestate_integration", "other.cfg"), "changed\n")
        changed = guard.restore()

        self.assertEqual(self._read(os.path.join(g, "config.cfg")), 'fps_max "240"\n')
        self.assertEqual(self._read(os.path.join(g, "autoexec.cfg")), "echo hi\n")
        self.assertFalse(os.path.exists(os.path.join(g, "video.txt")))
        # 子目录不归它管
        self.assertEqual(self._read(os.path.join(g, "gamestate_integration", "other.cfg")), "changed\n")
        self.assertEqual(
            sorted(os.path.basename(p) for p in changed), ["config.cfg", "video.txt"]
        )

    def test_untouched_files_not_reported(self):
        g = os.path.join(self.tmp, "game_cfg")
        self._write(os.path.join(g, "config.cfg"), "same\n")
        guard = capture.UserCfgGuard([g])
        self.assertEqual(guard.restore(), [])

    def test_missing_dir_created_during_recording_is_cleaned(self):
        """录前不存在的候选目录（游戏这次新建）：录完多出来的设置文件删掉。"""
        newdir = os.path.join(self.tmp, "brand_new_cfg")
        guard = capture.UserCfgGuard([newdir])
        self.assertEqual(guard.existing_dirs, [])
        self._write(os.path.join(newdir, "video.txt"), "changed\n")
        changed = guard.restore()
        self.assertFalse(os.path.exists(os.path.join(newdir, "video.txt")))
        self.assertEqual(changed, [os.path.join(newdir, "video.txt")])

    def test_dota_cfg_dirs_finds_game_and_userdata(self):
        game_dir = os.path.join(self.tmp, "steam", "steamapps", "common", "dota 2 beta", "game")
        game_cfg = os.path.join(game_dir, "dota", "cfg")
        os.makedirs(game_cfg)
        local_cfg = os.path.join(self.tmp, "steam", "userdata", "123", "570", "local", "cfg")
        remote_cfg = os.path.join(self.tmp, "steam", "userdata", "123", "570", "remote", "cfg")
        os.makedirs(local_cfg)
        dirs = capture.dota_cfg_dirs(game_dir)
        self.assertIn(game_cfg, dirs)
        self.assertIn(local_cfg, dirs)
        # remote/cfg 还没建也算候选（只要 570 目录在），由 UserCfgGuard 当「录前不存在」处理
        self.assertIn(remote_cfg, dirs)


if __name__ == "__main__":
    unittest.main()
