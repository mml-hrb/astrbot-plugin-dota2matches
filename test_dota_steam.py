# -*- coding: utf-8 -*-
"""``dota_steam.get_match_history`` —— 发现新比赛时可选的 Valve 官方入口。

它不是默认路径（必须配 ``steam_api_key``、玩家设私密时还会返回空），
但一旦选定，失败**必须**安静地返回空、由调用方回落 OpenDota，
绝不能把异常抛进轮询循环。
"""
import asyncio
import sys
import types
import unittest
from unittest.mock import patch

# 本机开发环境没有 httpx / astrbot（它们只在容器里），注入最小桩让模块可导入；
# 真正发请求的 AsyncClient 由每个用例 patch 掉，桩不需要能联网。
try:
    import httpx  # noqa: F401
except ModuleNotFoundError:
    _stub_httpx = types.ModuleType("httpx")
    setattr(_stub_httpx, "Timeout", lambda *a, **k: None)
    setattr(_stub_httpx, "AsyncClient", object)
    sys.modules["httpx"] = _stub_httpx

try:
    import astrbot.api  # noqa: F401
except ModuleNotFoundError:
    _api = types.ModuleType("astrbot.api")
    setattr(
        _api,
        "logger",
        types.SimpleNamespace(
            info=lambda *a, **k: None,
            warning=lambda *a, **k: None,
            error=lambda *a, **k: None,
        ),
    )
    _root = types.ModuleType("astrbot")
    setattr(_root, "api", _api)
    sys.modules["astrbot"] = _root
    sys.modules["astrbot.api"] = _api

import dota_steam  # noqa: E402  （必须放在桩之后）


class _FakeResp:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}

    def json(self):
        return self._payload


class _FakeClient:
    """替代 ``httpx.AsyncClient``，只实现本项目用到的那部分。"""

    resp = None
    exc = None
    last_params = None

    def __init__(self, **kwargs):
        self.kwargs = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def get(self, url, params=None):
        type(self).last_params = params
        if type(self).exc is not None:
            raise type(self).exc
        return type(self).resp


def _ok(matches, status=1):
    return _FakeResp(200, {"result": {"status": status, "matches": matches}})


class GetMatchHistoryTests(unittest.TestCase):
    def setUp(self):
        # 模块级状态会跨用例残留，逐个清干净。
        dota_steam._auth_rejected = False
        dota_steam._consecutive_failures = 0
        dota_steam._cooldown_until = 0.0
        _FakeClient.exc = None
        self.addCleanup(patch.stopall)

    def _run(self, resp=None, exc=None):
        _FakeClient.resp = resp
        _FakeClient.exc = exc
        p = patch.object(dota_steam.httpx, "AsyncClient", _FakeClient)
        p.start()
        return asyncio.run(dota_steam.get_match_history(202435477, "KEY"))

    def test_parses_matches(self):
        rows = self._run(resp=_ok([
            {"match_id": 9125079122, "start_time": 1796595354, "lobby_type": 12},
            {"match_id": 9125022625, "start_time": 1796590000},
        ]))
        self.assertEqual([r["match_id"] for r in rows], [9125079122, 9125022625])
        self.assertEqual(rows[0]["start_time"], 1796595354)
        self.assertEqual(rows[1]["lobby_type"], 0)
        self.assertEqual(_FakeClient.last_params["matches_requested"], 20)

    def test_limit_is_clamped(self):
        self._run(resp=_ok([]))
        asyncio.run(dota_steam.get_match_history(1, "K", limit=500))
        self.assertEqual(_FakeClient.last_params["matches_requested"], 100)

    def test_private_history_returns_empty(self):
        """status=15 是玩家把比赛历史设成私密，不是故障 —— 不该进冷却。"""
        rows = self._run(resp=_ok([], status=15))
        self.assertEqual(rows, [])
        self.assertEqual(dota_steam._consecutive_failures, 0)

    def test_403_disables_further_calls(self):
        rows = self._run(resp=_FakeResp(403, {}))
        self.assertEqual(rows, [])
        self.assertTrue(dota_steam._auth_rejected)
        # 之后连请求都不再发
        _FakeClient.resp = _ok([{"match_id": 1}])
        self.assertEqual(asyncio.run(dota_steam.get_match_history(1, "K")), [])

    def test_server_error_counts_as_failure(self):
        self.assertEqual(self._run(resp=_FakeResp(500, {})), [])
        self.assertEqual(dota_steam._consecutive_failures, 1)

    def test_network_error_returns_empty(self):
        rows = self._run(exc=RuntimeError("timeout"))
        self.assertEqual(rows, [])
        self.assertEqual(dota_steam._consecutive_failures, 1)

    def test_empty_key_makes_no_call(self):
        _FakeClient.last_params = None
        self.assertEqual(asyncio.run(dota_steam.get_match_history(1, "  ")), [])
        self.assertIsNone(_FakeClient.last_params)

    def test_cooldown_short_circuits(self):
        dota_steam._cooldown_until = 9e18  # 永远在冷却
        _FakeClient.last_params = None
        self.assertEqual(asyncio.run(dota_steam.get_match_history(1, "K")), [])
        self.assertIsNone(_FakeClient.last_params)


if __name__ == "__main__":
    unittest.main()
