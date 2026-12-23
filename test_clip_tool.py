"""``make_highlight_reel`` 工具层的离线测试：只验参数收敛与派发，不碰网络/文件。

（插件的后台落地 ``main._clip_job`` 需要 AstrBot 环境，不在这里测。）
"""

import sys
import types
import unittest

# dota_tools 顶层 `from astrbot.api import logger`：离线环境给一个空 logger
if "astrbot" not in sys.modules:
    _astrbot = types.ModuleType("astrbot")
    _api = types.ModuleType("astrbot.api")

    class _SilentLogger:
        def __getattr__(self, name):  # noqa: N807
            return lambda *a, **k: None

    _api.logger = _SilentLogger()
    sys.modules["astrbot"] = _astrbot
    sys.modules["astrbot.api"] = _api

import dota_tools  # noqa: E402


def _make_ctx(calls: list):
    async def _trigger(kind, params):
        calls.append((kind, dict(params)))
        return "已开始"

    async def _noop(*a, **k):
        return None

    return dota_tools.ToolContext(
        api=None,
        cfg=lambda key, default=None: default,
        heroes=_noop,
        resolve_player=_noop,
        session_players=lambda: [],
        fetch_matches=_noop,
        trigger_async=_trigger,
    )


class HighlightReelToolTest(unittest.IsolatedAsyncioTestCase):
    def test_spec_registered_as_async(self):
        specs = {s["function"]["name"]: s for s in dota_tools.build_tool_specs()}
        self.assertIn("make_highlight_reel", specs)
        self.assertIn("make_highlight_reel", dota_tools.TOOL_ASYNC_NAMES)
        self.assertIn("clip", dota_tools.ASYNC_KINDS)
        fn = specs["make_highlight_reel"]["function"]
        self.assertEqual(fn["parameters"]["required"], ["match_id"])
        # 时长 / 段数参数都有默认值说明，不设成 required
        for key in ("focus", "total_seconds", "clip_seconds", "max_clips"):
            self.assertIn(key, fn["parameters"]["properties"])
            self.assertNotIn(key, fn["parameters"]["required"])

    async def test_forwards_match_focus_and_limits(self):
        calls: list = []
        ctx = _make_ctx(calls)
        out = await dota_tools.run_tool(
            "make_highlight_reel",
            {"match_id": 9153955061, "focus": "祈求者", "total_seconds": 120,
             "clip_seconds": 30, "max_clips": 12},
            ctx,
        )
        self.assertIn("已开始", out)
        self.assertEqual(len(calls), 1)
        kind, params = calls[0]
        self.assertEqual(kind, "clip")
        self.assertEqual(params["match_id"], 9153955061)
        self.assertEqual(params["focus"], "祈求者")
        self.assertEqual(params["max_total_seconds"], 120)
        self.assertEqual(params["max_clip_seconds"], 30)
        self.assertEqual(params["max_clips"], 12)

    async def test_limits_are_clamped_and_optional(self):
        calls: list = []
        ctx = _make_ctx(calls)
        await dota_tools.run_tool("make_highlight_reel", {"match_id": 9153955061}, ctx)
        self.assertEqual(calls[0][1], {"match_id": 9153955061})
        calls.clear()
        await dota_tools.run_tool(
            "make_highlight_reel",
            {"match_id": 9153955061, "total_seconds": 5, "clip_seconds": 999, "max_clips": 0},
            ctx,
        )
        params = calls[0][1]
        self.assertEqual(params["max_total_seconds"], 15)
        self.assertEqual(params["max_clip_seconds"], 60)
        self.assertEqual(params["max_clips"], 1)

    async def test_missing_or_bad_match_id_refused_without_trigger(self):
        calls: list = []
        ctx = _make_ctx(calls)
        out = await dota_tools.run_tool("make_highlight_reel", {}, ctx)
        self.assertIn("需要比赛 ID", out)
        out = await dota_tools.run_tool("make_highlight_reel", {"match_id": "abc"}, ctx)
        self.assertIn("数字", out)
        out = await dota_tools.run_tool("make_highlight_reel", {"match_id": 12345}, ctx)
        self.assertIn("不像比赛 ID", out)
        self.assertEqual(calls, [])

    async def test_no_async_channel_refused(self):
        async def _noop(*a, **k):
            return None

        ctx = dota_tools.ToolContext(
            api=None,
            cfg=lambda key, default=None: default,
            heroes=_noop,
            resolve_player=_noop,
            session_players=lambda: [],
            fetch_matches=_noop,
            trigger_async=None,
        )
        out = await dota_tools.run_tool("make_highlight_reel", {"match_id": 9153955061}, ctx)
        self.assertIn("不支持后台任务", out)


if __name__ == "__main__":
    unittest.main()
