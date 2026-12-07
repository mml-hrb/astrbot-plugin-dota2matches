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


def _extract(name, extra=None):
    """从 main.py 的 AST 里抽出指定函数单独编译；``extra`` 补环境变量。"""
    fn = next(
        node
        for node in ast.walk(MAIN_TREE)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == name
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
    if extra:
        env.update(extra)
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

    def __init__(self, matches, backfill=3):
        self._matches = matches
        self._backfill = backfill
        self.queued: list[int] = []
        self.saved: dict[str, int] = {}
        self.store = SimpleNamespace(
            update_watcher_last_match_bulk=self._save,
        )

    async def _save(self, updates):
        self.saved.update(updates)

    def _watch_source(self):
        return SimpleNamespace(get_player_matches=self._fetch)

    def cfg(self, key, default=None):
        if key == "watch_backfill_limit":
            return self._backfill
        return default

    async def _discover_matches(self, account_id):
        # 与真实实现同形：返回 (比赛列表, 用了哪个源)
        return list(self._matches), "OpenDota"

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


class BackfillLimitTests(unittest.TestCase):
    """一次冒出太多新比赛时，只补最近的几场，更早的推进基线不推。

    触发场景是「换了发现源」「停机很久」「数据源卡完突然放出」—— 2026-12-07
    切到 OpenDota 后第一轮吐出 20 场，把群刷屏了。
    """

    def _run(self, plugin, watchers, account_id=42):
        fn = MethodType(CHECK_ACCOUNT, plugin)
        return asyncio.run(fn(account_id, watchers))

    def test_only_latest_three_queued(self):
        # 9000..9009 共 10 场，上限 3 → 只推 9007/9008/9009
        plugin = _FakePlugin([_match(9000 + i, 19) for i in range(10)])
        report = self._run(plugin, [_watcher("w1", 8999)])
        self.assertEqual(plugin.queued, [9007, 9008, 9009])
        self.assertEqual(plugin.saved, {"w1": 9006})
        self.assertEqual(report["queued"], 3)

    def test_small_batch_still_all_queued(self):
        plugin = _FakePlugin([_match(9000 + i, 22) for i in range(3)])
        self._run(plugin, [_watcher("w1", 8999)])
        self.assertEqual(plugin.queued, [9000, 9001, 9002])
        self.assertEqual(plugin.saved, {})

    def test_zero_disables_backfill(self):
        plugin = _FakePlugin([_match(9000 + i, 23) for i in range(5)], backfill=0)
        self._run(plugin, [_watcher("w1", 8999)])
        self.assertEqual(plugin.queued, [])
        self.assertEqual(plugin.saved, {"w1": 9004})

    def test_only_advanced_for_watchers_behind(self):
        """已经看到 9005 的监听者不该被往回推，也不该重复收。"""
        plugin = _FakePlugin([_match(9000 + i, 22) for i in range(10)])
        watchers = [_watcher("w1", 8999), _watcher("w2", 9005)]
        self._run(plugin, watchers)
        # w1 的基线推到 9006；w2 本来就在 9005，同样落后于 9006，也要推
        self.assertEqual(plugin.saved, {"w1": 9006, "w2": 9006})
        # 两人都只看得到 9006 之后的场 → 9007/9008/9009
        self.assertEqual(plugin.queued, [9007, 9008, 9009])

    def test_watcher_already_ahead_not_touched(self):
        plugin = _FakePlugin([_match(9000 + i, 22) for i in range(10)])
        watchers = [_watcher("w1", 8999), _watcher("w2", 9009)]
        self._run(plugin, watchers)
        self.assertEqual(plugin.saved, {"w1": 9006})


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


# ---------------------------------------------------------------- 发现环节

class _FakeOpenDota:
    """只提供 ``get_recent_matches`` 的 OpenDota 替身。"""

    SOURCE_KIND = "opendota"

    def __init__(self, rows=None, error=None):
        self._rows = rows or []
        self._error = error
        self.calls = 0

    async def get_recent_matches(self, account_id, limit=20):
        self.calls += 1
        if self._error is not None:
            raise self._error
        return list(self._rows)


class _DiscoverHost:
    """给 :meth:`_discover_matches` 用的最小宿主。"""

    def __init__(self, *, od=None, stratz_rows=None, choice="auto", steam_key=""):
        if od is not None:
            self._opendota_client = od
        self._stratz_client = SimpleNamespace(
            SOURCE_KIND="stratz", get_player_matches=self._stratz_fetch
        )
        self._stratz_rows = stratz_rows if stratz_rows is not None else []
        self._choice = choice
        self._steam_key = steam_key
        self.stratz_calls = 0

    def cfg(self, key, default=None):
        if key == "watch_discover_source":
            return self._choice
        if key == "steam_api_key":
            return self._steam_key
        return default

    def _watch_source(self):
        return self._stratz_client

    async def _stratz_fetch(self, account_id, limit=8):
        self.stratz_calls += 1
        return list(self._stratz_rows)


class _FakeSteam:
    """只提供 ``get_match_history`` 的 ``dota_steam`` 替身。"""

    def __init__(self, rows=None):
        self._rows = rows or []
        self.calls = 0
        self.last_args = None

    async def get_match_history(self, account_id, api_key, *, limit=20):
        self.calls += 1
        self.last_args = (account_id, api_key, limit)
        return list(self._rows)


#: 当前用例要用的 Steam 替身；``DISCOVER`` 里的 ``dota_steam`` 通过它转发。
_CURRENT_STEAM = None


async def _steam_dispatch(*args, **kwargs):
    if _CURRENT_STEAM is None:
        return []
    return await _CURRENT_STEAM.get_match_history(*args, **kwargs)


DISCOVER = _extract(
    "_discover_matches",
    {"asyncio": asyncio, "dota_steam": SimpleNamespace(get_match_history=_steam_dispatch)},
)
DISCOVER_CHOICE = _extract("_discover_source_choice")


def _host(choice="auto", od=None, stratz_rows=None, steam_key=""):
    host = _DiscoverHost(od=od, stratz_rows=stratz_rows, choice=choice, steam_key=steam_key)
    host._discover_source_choice = MethodType(DISCOVER_CHOICE, host)
    return host


class DiscoverSourceTests(unittest.TestCase):
    """「发现新比赛」优先走 OpenDota 的比赛历史，失败才回退 STRATZ。"""

    OD_ROWS = [{"match_id": 9125079122}, {"match_id": 9125000000}]
    ST_ROWS = [{"match_id": 9121992778}]

    def test_prefers_opendota(self):
        host = _host(od=_FakeOpenDota(self.OD_ROWS), stratz_rows=self.ST_ROWS)
        rows, src = asyncio.run(DISCOVER(host, 1))
        self.assertEqual(src, "OpenDota")
        self.assertEqual([r["match_id"] for r in rows], [9125079122, 9125000000])
        self.assertEqual(host.stratz_calls, 0)

    def test_falls_back_on_error(self):
        od = _FakeOpenDota(error=RuntimeError("429 Too Many Requests"))
        host = _host(od=od, stratz_rows=self.ST_ROWS)
        rows, src = asyncio.run(DISCOVER(host, 1))
        self.assertEqual(src, "STRATZ")
        self.assertEqual([r["match_id"] for r in rows], [9121992778])
        self.assertEqual(host.stratz_calls, 1)

    def test_falls_back_on_empty(self):
        host = _host(od=_FakeOpenDota([]), stratz_rows=self.ST_ROWS)
        rows, src = asyncio.run(DISCOVER(host, 1))
        self.assertEqual(src, "STRATZ")
        self.assertEqual([r["match_id"] for r in rows], [9121992778])

    def test_forced_opendota_does_not_switch(self):
        od = _FakeOpenDota(error=RuntimeError("boom"))
        host = _host(choice="opendota", od=od, stratz_rows=self.ST_ROWS)
        rows, src = asyncio.run(DISCOVER(host, 1))
        self.assertEqual((rows, src), ([], "OpenDota"))
        self.assertEqual(host.stratz_calls, 0)

    def test_forced_stratz_skips_opendota(self):
        od = _FakeOpenDota(self.OD_ROWS)
        host = _host(choice="stratz", od=od, stratz_rows=self.ST_ROWS)
        rows, src = asyncio.run(DISCOVER(host, 1))
        self.assertEqual(src, "STRATZ")
        self.assertEqual([r["match_id"] for r in rows], [9121992778])
        self.assertEqual(od.calls, 0)

    def test_cancelled_propagates(self):
        """取消要原样抛出去，不能当成「失败」吞掉再回退。"""
        od = _FakeOpenDota(error=asyncio.CancelledError())
        host = _host(od=od, stratz_rows=self.ST_ROWS)
        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(DISCOVER(host, 1))
        self.assertEqual(host.stratz_calls, 0)

    def test_unknown_choice_falls_back_to_auto(self):
        host = _host(choice="whatever", od=_FakeOpenDota(self.OD_ROWS))
        self.assertEqual(host._discover_source_choice(), "auto")


class SteamDiscoverTests(unittest.TestCase):
    """``watch_discover_source=steam`` 才走 Valve，且必须有 key。

    这条路与 OpenDota 的 ``recentMatches`` 同源同速、但不占 OpenDota 额度；
    因为必须配 key、玩家设私密时还会返回空，所以**不能做成默认**。
    """

    OD_ROWS = [{"match_id": 9125079122}]
    ST_ROWS = [{"match_id": 9121992778}]
    STEAM_ROWS = [
        {"match_id": 9125079122, "start_time": 1796595354, "lobby_type": 12},
        {"match_id": 9125022625, "start_time": 1796590000, "lobby_type": 12},
    ]

    def setUp(self):
        global _CURRENT_STEAM
        self.addCleanup(self._reset_steam)
        _CURRENT_STEAM = _FakeSteam(self.STEAM_ROWS)
        self.steam = _CURRENT_STEAM

    @staticmethod
    def _reset_steam():
        global _CURRENT_STEAM
        _CURRENT_STEAM = None

    def test_uses_steam_when_chosen(self):
        od = _FakeOpenDota(self.OD_ROWS)
        host = _host(choice="steam", od=od, steam_key="KEY123")
        rows, src = asyncio.run(DISCOVER(host, 202435477))
        self.assertEqual(src, "Steam")
        self.assertEqual([r["match_id"] for r in rows], [9125079122, 9125022625])
        self.assertEqual(od.calls, 0)
        self.assertEqual(host.stratz_calls, 0)
        self.assertEqual(self.steam.last_args, (202435477, "KEY123", 20))

    def test_missing_key_falls_back_to_opendota(self):
        od = _FakeOpenDota(self.OD_ROWS)
        host = _host(choice="steam", od=od, steam_key="")
        rows, src = asyncio.run(DISCOVER(host, 1))
        self.assertEqual(src, "OpenDota")
        self.assertEqual(self.steam.calls, 0)
        self.assertEqual(od.calls, 1)

    def test_empty_history_falls_back_to_opendota(self):
        """玩家把比赛历史设成私密时 Valve 返回空 —— 不能因此漏掉比赛。"""
        _CURRENT_STEAM._rows = []
        od = _FakeOpenDota(self.OD_ROWS)
        host = _host(choice="steam", od=od, steam_key="KEY123")
        rows, src = asyncio.run(DISCOVER(host, 1))
        self.assertEqual(src, "OpenDota")
        self.assertEqual([r["match_id"] for r in rows], [9125079122])
        self.assertEqual(self.steam.calls, 1)

    def test_auto_never_touches_steam(self):
        """默认（auto）不许因为配了 key 就偷偷改走 Steam。"""
        od = _FakeOpenDota(self.OD_ROWS)
        host = _host(choice="auto", od=od, steam_key="KEY123")
        rows, src = asyncio.run(DISCOVER(host, 1))
        self.assertEqual(src, "OpenDota")
        self.assertEqual(self.steam.calls, 0)

    def test_steam_option_is_recognized(self):
        host = _host(choice="steam")
        self.assertEqual(host._discover_source_choice(), "steam")


WATCH_CAP = _extract("_watch_cap_exceeded")


class WatchSessionCapTests(unittest.TestCase):
    """单会话监听上限：默认不限，配了正数才拦。

    默认值从 5 改成 0 是因为额度已经由 ``watch_daily_budget`` /
    ``watch_discover_source`` 接管，人数多时轮询会自动变慢。这里守住三件事：
    0 与负数都不拦、正数到点才拦、刚好少于上限时放行。
    """

    def test_zero_means_unlimited(self):
        for current in (0, 1, 5, 99, 10000):
            self.assertFalse(WATCH_CAP(0, current), f"0 应当不限，current={current}")

    def test_negative_is_treated_as_unlimited(self):
        """手滑填了 -1 不该变成「一个都不许加」。"""
        self.assertFalse(WATCH_CAP(-1, 0))
        self.assertFalse(WATCH_CAP(-1, 50))

    def test_positive_cap_blocks_at_threshold(self):
        self.assertFalse(WATCH_CAP(5, 4))   # 还差一个，放行
        self.assertTrue(WATCH_CAP(5, 5))    # 到点即拦
        self.assertTrue(WATCH_CAP(5, 6))
        self.assertTrue(WATCH_CAP(1, 1))


def _const(name):
    """从 main.py 顶层取出常量字面量，避免测试里复制一份数值。"""
    for node in MAIN_TREE.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    return ast.literal_eval(node.value)
    raise KeyError(name)


_WATCH_ENV = {
    "WATCH_SOURCE_CAPACITY": _const("WATCH_SOURCE_CAPACITY"),
    "WATCH_AUTO_BUDGET_RATIO": _const("WATCH_AUTO_BUDGET_RATIO"),
    "WATCH_MANUAL_BUDGET_RATIO": _const("WATCH_MANUAL_BUDGET_RATIO"),
    "WATCH_AUTO_MIN_INTERVAL": _const("WATCH_AUTO_MIN_INTERVAL"),
    "WATCH_AUTO_MAX_INTERVAL": _const("WATCH_AUTO_MAX_INTERVAL"),
    "OPENDOTA_DAILY_QUOTA": _const("OPENDOTA_DAILY_QUOTA"),
}

BUDGET_FOR = _extract("_watch_budget_for", _WATCH_ENV)
POLL_PLAN = _extract(
    "_watch_poll_plan", dict(_WATCH_ENV, _watch_budget_for=BUDGET_FOR)
)


class _PlanHost:
    """给 :meth:`_watch_poll_plan` 用的最小宿主：只提供它读的两样东西。"""

    def __init__(self, choice="auto", **cfg):
        self._choice = choice
        self._cfg = cfg

    def cfg(self, key, default=None):
        return self._cfg.get(key, default)

    def _discover_source_choice(self):
        return self._choice


def _plan(choice, players, **cfg):
    host = _PlanHost(choice, **cfg)
    return MethodType(POLL_PLAN, host)([{"account_id": i} for i in range(players)])


class WatchBudgetBySourceTests(unittest.TestCase):
    """预算跟着发现源走 —— 换了源不该逼用户再改一次数字。"""

    def test_opendota_auto_keeps_old_default(self):
        """auto/opendota 档必须还是 1800，老部署升级后行为不变。"""
        self.assertEqual(BUDGET_FOR("opendota", 0), 1800)
        self.assertEqual(BUDGET_FOR("auto", 0), 1800)
        self.assertEqual(BUDGET_FOR("", 0), 1800)

    def test_steam_auto_is_wide(self):
        self.assertEqual(BUDGET_FOR("steam", 0), 60000)

    def test_stratz_auto_uses_token_quota(self):
        self.assertEqual(BUDGET_FOR("stratz", 0), 6000)

    def test_manual_value_respected_below_cap(self):
        self.assertEqual(BUDGET_FOR("steam", 9000), 9000)

    def test_manual_value_capped_by_source(self):
        """OpenDota 档手动填 9000 也只给 2400，别把 3000 的额度吃穿。"""
        self.assertEqual(BUDGET_FOR("opendota", 9000), 2400)
        self.assertEqual(BUDGET_FOR("steam", 900000), 80000)


class WatchIntervalBySourceTests(unittest.TestCase):
    """同一个 6 人规模，换源之后间隔该明显变短。"""

    def test_six_players_opendota_is_288s(self):
        interval, note = _plan("opendota", 6)
        self.assertEqual(interval, 288)
        self.assertIn("OpenDota", note)

    def test_six_players_steam_hits_the_floor(self):
        """6 人走 Steam：公式算得 8.6 秒，按 120 秒下限走。"""
        interval, note = _plan("steam", 6)
        self.assertEqual(interval, 120)
        self.assertIn("Steam", note)
        self.assertIn("按源自动", note)

    def test_manual_budget_changes_interval(self):
        """手动填 2400：6 人 216 秒，说明「填了正数就以用户为准」是通的。"""
        interval, note = _plan("steam", 6, watch_daily_budget=2400)
        self.assertEqual(interval, 216)
        self.assertIn("手动设定", note)

    def test_fixed_interval_when_auto_disabled(self):
        interval, note = _plan("steam", 6, watch_auto_interval=False)
        self.assertEqual(interval, 180)
        self.assertIn("关掉了自动间隔", note)


if __name__ == "__main__":
    unittest.main()
