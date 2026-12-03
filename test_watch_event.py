"""活动模式（``game_mode=19``）的监听播报：**只报胜负，不分析、不带编号**。

用户口径（2026-12-03）：活动模式照常发一条，但
- 不做战绩分析（不调模型）；
- 不出现比赛编号（否则用户一句「分析一下这场」就把胡话报告请回来了）；
- 胜负要发出来。

这里验证的是 ``main`` 里的**真实函数体**（从源码 AST 抽出后单独编译），
以及 ``dota_format.event_watch_text`` 的真实输出 —— 不是复制一份判定逻辑。
"""
import ast
import asyncio
import time
import unittest
from pathlib import Path
from types import MethodType, SimpleNamespace

from dota_format import event_watch_text, is_event_mode

MAIN_SOURCE = Path(__file__).with_name("main.py").read_text(encoding="utf-8")
MAIN_TREE = ast.parse(MAIN_SOURCE)


def _extract(name):
    fn = next(
        node
        for node in ast.walk(MAIN_TREE)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == name
    )
    env: dict = {
        "is_event_mode": is_event_mode,
        "event_watch_text": event_watch_text,
        "OpenDotaError": RuntimeError,
        "logger": SimpleNamespace(
            info=lambda *a, **k: None,
            warning=lambda *a, **k: None,
        ),
    }
    module = ast.Module(body=[fn], type_ignores=[])
    exec(compile(ast.fix_missing_locations(module), f"<{name}>", "exec"), env)
    return env[name]


CHECK_ACCOUNT = _extract("_check_account")


def _match(match_id, mode, **extra):
    data = {"match_id": match_id, "game_mode": mode}
    data.update(extra)
    return data


def _watcher(watcher_id, last_match_id, umo="aiocqhttp:GroupMessage:1"):
    return {
        "id": watcher_id,
        "umo": umo,
        "last_match_id": last_match_id,
        "personaname": "钢板",
    }


class _FakePlugin:
    """只提供 ``_check_account`` 真正用到的那几个接口。"""

    def __init__(self, matches):
        self._matches = matches
        self.queued: list[int] = []
        self.saved: dict[str, int] = {}
        self.store = SimpleNamespace(
            update_watcher_last_match_bulk=self._save,
        )

    async def _save(self, updates):
        self.saved.update(updates)

    def _watch_source(self):
        return SimpleNamespace(get_player_matches=self._fetch)

    async def _fetch(self, account_id, limit=8):
        return list(self._matches)

    def _queue_pending(self, match_id, account_id, targets, focus_name=""):
        self.queued.append(match_id)


class IsEventModeTests(unittest.TestCase):
    def test_event(self):
        self.assertTrue(is_event_mode({"game_mode": 19}))
        self.assertTrue(is_event_mode({"game_mode": "19"}))

    def test_regular(self):
        self.assertFalse(is_event_mode({"game_mode": 22}))
        self.assertFalse(is_event_mode({"game_mode": 23}))

    def test_missing_mode_is_not_event(self):
        # 字段缺失时按常规局处理：多分析一次，好过把正常比赛只发一句胜负
        self.assertFalse(is_event_mode({}))
        self.assertFalse(is_event_mode({"game_mode": None}))
        self.assertFalse(is_event_mode({"game_mode": "EVENT"}))


class EventTextTests(unittest.TestCase):
    def _make_match(self):
        return {
            "match_id": 8999999999,
            "game_mode": 19,
            "start_time": int(time.time()) - 300,
            "radiant_win": True,
            "radiant_score": 42,
            "dire_score": 17,
            "duration": 1520,
            "players": [
                {
                    "account_id": 42,
                    "is_radiant": True,
                    "kills": 12,
                    "deaths": 3,
                    "assists": 9,
                    "name": "钢板",
                },
                {
                    "account_id": 77,
                    "is_radiant": False,
                    "kills": 2,
                    "deaths": 11,
                    "assists": 4,
                    "name": "天鸽",
                },
            ],
        }

    def test_only_win_loss(self):
        text = event_watch_text(
            self._make_match(), [42, 77], {42: "钢板", 77: "天鸽"}
        )
        self.assertIn("钢板 胜", text)
        self.assertIn("天鸽 负", text)

    def test_no_match_id(self):
        text = event_watch_text(self._make_match(), [42], {42: "钢板"})
        self.assertNotIn("8999999999", text)
        self.assertNotIn("比赛回顾", text)

    def test_no_stats(self):
        text = event_watch_text(self._make_match(), [42], {42: "钢板"})
        # K/D/A、比分、时长都不该出现 —— 活动模式这些数字没有可比性
        for leaked in ("12/3/9", "42 : 17", "25:20", "1520"):
            self.assertNotIn(leaked, text)

    def test_says_no_analysis(self):
        text = event_watch_text(self._make_match(), [42], {42: "钢板"})
        self.assertIn("不做战绩分析", text)

    def test_falls_back_to_team_winner(self):
        # 拿不到焦点玩家时至少要把阵营胜负说清楚
        match = {"match_id": 1, "game_mode": 19, "radiant_win": False}
        text = event_watch_text(match, [42], {42: "钢板"})
        self.assertIn("夜魇阵营获胜", text)


class CheckAccountTests(unittest.TestCase):
    def _run(self, plugin, watchers, account_id=42):
        fn = MethodType(CHECK_ACCOUNT, plugin)
        return asyncio.run(fn(account_id, watchers))

    def test_event_match_is_still_queued(self):
        plugin = _FakePlugin([_match(101, 19)])
        watchers = [_watcher("w1", 100)]
        report = self._run(plugin, watchers)
        # 活动模式要照常入队（播报由 _deliver_event 负责简化），不能在这里丢掉
        self.assertEqual(plugin.queued, [101])
        self.assertEqual(plugin.saved, {})
        self.assertEqual(report["queued"], 1)

    def test_mixed_matches_all_queued_in_order(self):
        plugin = _FakePlugin([_match(101, 22), _match(102, 19), _match(103, 23)])
        watchers = [_watcher("w1", 100)]
        report = self._run(plugin, watchers)
        self.assertEqual(plugin.queued, [101, 102, 103])
        self.assertEqual(plugin.saved, {})
        self.assertEqual(report["queued"], 3)


class DeliverEventMustNotLeakTests(unittest.TestCase):
    """静态守住三条「后门」：调模型、记语境、计场次。

    只看**调用**（``ast.Call``），不看注释 —— 文档里提到这些名字是正常的。
    """

    def setUp(self):
        self.node = next(
            node
            for node in ast.walk(MAIN_TREE)
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "_deliver_event"
        )
        self.called = set()
        for node in ast.walk(self.node):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Attribute):
                self.called.add(func.attr)
            elif isinstance(func, ast.Name):
                self.called.add(func.id)

    def test_no_llm_call(self):
        self.assertNotIn("_call_report_llm", self.called)

    def test_no_context_memory(self):
        self.assertNotIn("_nlu_remember_match", self.called)

    def test_no_batch_summary_counter(self):
        self.assertNotIn("_push_count_tasks", self.called)

    def test_uses_event_text(self):
        self.assertIn("event_watch_text", self.called)


if __name__ == "__main__":
    unittest.main()
