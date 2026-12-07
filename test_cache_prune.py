"""录像解析产物的回收：只删该删的，别的一律不动。

这个模块会**真的删目录**，所以测试要钉死的不是「删得快不快」，而是
「有没有删错」四条：

1. 超期该删、没超期不许碰；
2. 总量超标时按时间从老到新删，且删到刚好达标就停；
3. ``protect`` 里的场次即使超期也一条不删（解析线程可能正开着它）；
4. 只认 ``replays/`` 下的纯数字目录，根目录只碰白名单文件名 ——
   引擎的 ``dota_replay.py``、``classes/`` 必须原封不动。

全部在 ``tempfile`` 里造，不碰任何真实目录。

最后一组是给 ``main.py`` 的静态检查：``_attach_bundled_deps`` 依赖模块级
``import sys``，而 ``sys`` 曾经只在某个函数里局部导入过 —— 那种写法能通过
``py_compile``，却会在运行时抛 ``NameError``，且只在你第一次复盘时炸。
"""
import ast
import os
import tempfile
import time
import unittest
from pathlib import Path

from dota_cache import (
    DEFAULT_KEEP_DAYS,
    prune_replay_cache,
)

MAIN_SOURCE = Path(__file__).with_name("main.py").read_text(encoding="utf-8")
MAIN_TREE = ast.parse(MAIN_SOURCE)

DAY = 86400


def _touch(path: str, size: int, mtime: float) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(b"x" * size)
    os.utime(path, (mtime, mtime))


def _match_dir(engine: str, match_id: str, size: int, mtime: float) -> str:
    """造一个场次目录，**总大小正好等于** ``size``。

    把 ``cache_version`` 的那 1 字节算进来，否则「两场各 1 MB、上限 2 MB」
    会因为多出 2 个字节而多删一场 —— 那种断言测的是字节算术，
    不是回收策略。
    """
    root = os.path.join(engine, "replays", match_id)
    _touch(os.path.join(root, "combat.jsonl"), max(0, size - 1), mtime)
    _touch(os.path.join(root, "cache_version"), 1, mtime)
    os.utime(root, (mtime, mtime))
    return root


class PruneTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.engine = os.path.join(self._tmp.name, "dota-replay")
        os.makedirs(os.path.join(self.engine, "replays"))
        self.now = time.time()

    def tearDown(self):
        self._tmp.cleanup()

    # ---- 天数判据 ----------------------------------------------------

    def test_expired_removed_fresh_kept(self):
        old = _match_dir(self.engine, "111", 1000, self.now - 30 * DAY)
        fresh = _match_dir(self.engine, "222", 1000, self.now - 1 * DAY)

        result = prune_replay_cache(
            self.engine, keep_days=14, max_bytes=0, now=self.now
        )

        self.assertEqual(result.removed, ["111"])
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(fresh))
        self.assertEqual(result.kept, 1)
        self.assertEqual(result.scanned, 2)

    def test_keep_days_zero_disables_age_rule(self):
        ancient = _match_dir(self.engine, "111", 1000, self.now - 365 * DAY)

        result = prune_replay_cache(
            self.engine, keep_days=0, max_bytes=0, now=self.now
        )

        self.assertEqual(result.removed, [])
        self.assertTrue(os.path.exists(ancient))

    # ---- 体积判据 ----------------------------------------------------

    def test_oldest_removed_until_under_budget(self):
        # 三场各 1 MB，上限 2 MB → 只能删最老的那一场。
        _match_dir(self.engine, "111", 1024 * 1024, self.now - 3 * DAY)
        mid = _match_dir(self.engine, "222", 1024 * 1024, self.now - 2 * DAY)
        newest = _match_dir(self.engine, "333", 1024 * 1024, self.now - 1 * DAY)

        result = prune_replay_cache(
            self.engine, keep_days=14, max_bytes=2 * 1024 * 1024, now=self.now
        )

        self.assertEqual(result.removed, ["111"])
        self.assertTrue(os.path.exists(mid))
        self.assertTrue(os.path.exists(newest))
        self.assertLessEqual(result.kept_bytes, 2 * 1024 * 1024)

    def test_budget_stops_as_soon_as_it_fits(self):
        # 4 场 × 1 MB，上限 3 MB → 只该删 1 场，不能把后面的也一起清掉。
        for i, age in enumerate((4, 3, 2, 1), start=1):
            _match_dir(self.engine, str(100 + i), 1024 * 1024, self.now - age * DAY)

        result = prune_replay_cache(
            self.engine, keep_days=14, max_bytes=3 * 1024 * 1024, now=self.now
        )

        self.assertEqual(len(result.removed), 1)
        self.assertEqual(result.kept, 3)

    def test_max_bytes_zero_disables_size_rule(self):
        for i, age in enumerate((4, 3), start=1):
            _match_dir(self.engine, str(200 + i), 5 * 1024 * 1024, self.now - age * DAY)

        result = prune_replay_cache(
            self.engine, keep_days=14, max_bytes=0, now=self.now
        )

        self.assertEqual(result.removed, [])

    # ---- 保护正在用的场次 --------------------------------------------

    def test_protected_survives_both_rules(self):
        keep = _match_dir(self.engine, "999", 10 * 1024 * 1024, self.now - 60 * DAY)
        _match_dir(self.engine, "111", 1024 * 1024, self.now - 10 * DAY)

        # 既超期又超量，但它在 protect 里。
        result = prune_replay_cache(
            self.engine,
            keep_days=14,
            max_bytes=1024 * 1024,
            protect={999},
            now=self.now,
        )

        self.assertNotIn("999", result.removed)
        self.assertTrue(os.path.exists(keep))
        # 另一场被按体积删掉。
        self.assertIn("111", result.removed)

    def test_protect_accepts_string_ids(self):
        keep = _match_dir(self.engine, "888", 1000, self.now - 60 * DAY)

        result = prune_replay_cache(
            self.engine, keep_days=14, max_bytes=0, protect=["888"], now=self.now
        )

        self.assertEqual(result.removed, [])
        self.assertTrue(os.path.exists(keep))

    # ---- 只碰该碰的东西 ----------------------------------------------

    def test_non_numeric_dirs_untouched(self):
        junk = os.path.join(self.engine, "replays", "__pycache__")
        _touch(os.path.join(junk, "x.pyc"), 100, self.now - 100 * DAY)
        classes = os.path.join(self.engine, "classes")
        _touch(os.path.join(classes, "Snap.class"), 100, self.now - 100 * DAY)

        result = prune_replay_cache(
            self.engine, keep_days=1, max_bytes=1, now=self.now
        )

        self.assertEqual(result.scanned, 0)
        self.assertEqual(result.removed, [])
        self.assertTrue(os.path.exists(junk))
        self.assertTrue(os.path.exists(classes))

    def test_engine_root_only_whitelist_removed(self):
        # 白名单内的旧残留：删。
        _touch(os.path.join(self.engine, "m.dem"), 5000, self.now - 30 * DAY)
        _touch(os.path.join(self.engine, "m.dem.bz2"), 4000, self.now - 30 * DAY)
        # 引擎本体与脚本：一个都不能动。
        _touch(os.path.join(self.engine, "dota_replay.py"), 100, self.now - 30 * DAY)
        _touch(os.path.join(self.engine, "heroes_cache.json"), 100, self.now - 30 * DAY)

        result = prune_replay_cache(
            self.engine, keep_days=14, max_bytes=0, now=self.now
        )

        self.assertCountEqual(result.stray_removed, ["m.dem", "m.dem.bz2"])
        self.assertFalse(os.path.exists(os.path.join(self.engine, "m.dem")))
        self.assertTrue(os.path.exists(os.path.join(self.engine, "dota_replay.py")))
        self.assertTrue(
            os.path.exists(os.path.join(self.engine, "heroes_cache.json"))
        )

    def test_fresh_stray_kept(self):
        # 刚写下的根目录文件可能是正在解析的中间态，别删。
        _touch(os.path.join(self.engine, "m.dem"), 5000, self.now - 60)

        result = prune_replay_cache(
            self.engine, keep_days=14, max_bytes=0, now=self.now
        )

        self.assertEqual(result.stray_removed, [])
        self.assertTrue(os.path.exists(os.path.join(self.engine, "m.dem")))

    # ---- 预演与统计 --------------------------------------------------

    def test_dry_run_deletes_nothing_but_reports(self):
        old = _match_dir(self.engine, "111", 2 * 1024 * 1024, self.now - 30 * DAY)

        result = prune_replay_cache(
            self.engine, keep_days=14, max_bytes=0, now=self.now, dry_run=True
        )

        self.assertTrue(result.dry_run)
        self.assertEqual(result.removed, ["111"])
        self.assertAlmostEqual(result.freed_mb, 2.0, places=2)
        self.assertTrue(os.path.exists(old))

    def test_missing_engine_is_noop(self):
        result = prune_replay_cache(
            os.path.join(self._tmp.name, "nope"), keep_days=1, now=self.now
        )
        self.assertEqual(result.scanned, 0)
        self.assertEqual(result.removed, [])
        self.assertEqual(result.errors, [])

    def test_defaults_are_sane(self):
        self.assertGreater(DEFAULT_KEEP_DAYS, 0)
        self.assertLessEqual(DEFAULT_KEEP_DAYS, 90)


class MainWiringTests(unittest.TestCase):
    """``main.py`` 的接线是否真的接上了。"""

    def test_sys_imported_at_module_level(self):
        # ``_attach_bundled_deps`` 用 ``sys.path``。``sys`` 曾经只在
        # fallback 分支那个函数里 import 过，模块级没有 —— 编译能过，
        # 一跑就 NameError。
        names = set()
        for node in MAIN_TREE.body:
            if isinstance(node, ast.Import):
                names.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                names.add(node.module.split(".")[0])
        self.assertIn("sys", names)

    def test_attach_deps_method_reads_pydeps(self):
        fn = next(
            node
            for node in ast.walk(MAIN_TREE)
            if isinstance(node, ast.FunctionDef) and node.name == "_attach_bundled_deps"
        )
        src = ast.get_source_segment(MAIN_SOURCE, fn) or ""
        self.assertIn('"pydeps"', src)
        self.assertIn("sys.path", src)
        # 只加路径，不许在启动时真去联网装包。查的是**实际调用**，
        # 不查文档字符串 —— 那里写着装法，是正确的。
        called = {
            node.func.attr if isinstance(node.func, ast.Attribute) else ""
            for node in ast.walk(fn)
            if isinstance(node, ast.Call)
        }
        for forbidden in ("system", "run", "check_call", "Popen"):
            self.assertNotIn(forbidden, called)

    def test_prune_called_on_load_and_after_parse(self):
        # 两个触发点缺一不可：只挂启动，几周不重启的机器就没人清；
        # 只挂解析后，光看不解析的时段也没人清。
        self.assertIn("self._start_cache_prune()", MAIN_SOURCE)
        self.assertIn("self._schedule_cache_prune(match_id)", MAIN_SOURCE)

    def test_prune_runs_off_event_loop(self):
        # rmtree 几百 MB 会卡住事件循环 —— 卡住等于机器人在这一秒不回消息。
        fn = next(
            node
            for node in ast.walk(MAIN_TREE)
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "_prune_replay_cache"
        )
        src = ast.get_source_segment(MAIN_SOURCE, fn) or ""
        self.assertIn("asyncio.to_thread", src)


if __name__ == "__main__":
    unittest.main()
