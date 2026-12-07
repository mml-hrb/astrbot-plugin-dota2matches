"""提示词缓存策略的回归测试。

覆盖 2026-12-01 那次「战报在给缓存白付钱」的改动：

* ``auto`` 必须**逐字节**与旧版本一致（一个字段都不多带），否则老模型 400；
* ``off`` 必须真的发 ``prompt_cache_options``，让写入归零；
* 对面不认这个字段时要能自动退回去，而不是把整篇战报赔进去。
"""

import sys
import types
import unittest

# 本地没有装 AstrBot：只给 ``dota_analyzer`` 的 logger 打个最小桩。
_astrbot = types.ModuleType("astrbot")
_astrbot_api = types.ModuleType("astrbot.api")


class _QuietLogger:
    def debug(self, *args, **kwargs):
        pass

    def info(self, *args, **kwargs):
        pass

    def warning(self, *args, **kwargs):
        pass

    def error(self, *args, **kwargs):
        pass


setattr(_astrbot_api, "logger", _QuietLogger())
setattr(_astrbot, "api", _astrbot_api)
sys.modules.setdefault("astrbot", _astrbot)
sys.modules.setdefault("astrbot.api", _astrbot_api)

from dota_analyzer import (  # noqa: E402
    LLMRequestError,
    OpenAICompatibleClient,
    normalize_cache_mode,
)


def _client(mode: str = "auto") -> OpenAICompatibleClient:
    return OpenAICompatibleClient(
        api_key="sk-test",
        base_url="https://api.example.com/v1",
        model="gpt-6.2-astra",
        prompt_cache=mode,
    )


class NormalizeModeTest(unittest.TestCase):
    def test_known_values(self):
        self.assertEqual(normalize_cache_mode("auto"), "auto")
        self.assertEqual(normalize_cache_mode("off"), "off")
        self.assertEqual(normalize_cache_mode("on"), "on")

    def test_colloquial_values(self):
        self.assertEqual(normalize_cache_mode("DISABLE"), "off")
        self.assertEqual(normalize_cache_mode("false"), "off")
        self.assertEqual(normalize_cache_mode("implicit"), "auto")

    def test_unknown_falls_back_to_auto(self):
        # 拼错一个词不该让整篇战报 400：宁可多花 25%，也要能出报告。
        self.assertEqual(normalize_cache_mode(""), "auto")
        self.assertEqual(normalize_cache_mode("把缓存关掉"), "auto")
        self.assertEqual(normalize_cache_mode(None), "auto")


class PayloadTest(unittest.TestCase):
    def test_auto_sends_nothing(self):
        """auto 的请求体必须和改动前完全一致（老模型只认它认识的字段）。"""
        payload = _client("auto").build_payload("sys", "user")
        self.assertNotIn("prompt_cache_options", payload)
        self.assertEqual(
            sorted(payload), ["messages", "model", "stream"]
        )

    def test_off_disables_cache(self):
        payload = _client("off").build_payload("sys", "user")
        self.assertEqual(payload["prompt_cache_options"], {"mode": "explicit"})
        # 关键：explicit 但**不放断点** —— 官方口径是「不使用缓存、也不写缓存」。
        body = payload["messages"]
        self.assertNotIn("prompt_cache_breakpoint", repr(body))

    def test_off_applies_to_tool_payload_too(self):
        payload = _client("off").build_tool_payload(
            [{"role": "user", "content": "hi"}], []
        )
        self.assertEqual(payload["prompt_cache_options"], {"mode": "explicit"})

    def test_tool_payload_auto_sends_nothing(self):
        payload = _client("auto").build_tool_payload(
            [{"role": "user", "content": "hi"}], []
        )
        self.assertNotIn("prompt_cache_options", payload)


class FallbackTest(unittest.TestCase):
    def test_detects_param_rejection(self):
        exc = LLMRequestError(
            "HTTP 400 Bad Request：Unrecognized request argument supplied: "
            "prompt_cache_options",
            kind="http",
        )
        self.assertTrue(
            OpenAICompatibleClient._cache_param_rejected(exc)
        )

    def test_ignores_unrelated_400(self):
        # 「提示词太长」也是 400，不能因此把参数去掉后原样重发一次。
        exc = LLMRequestError(
            "HTTP 400 Bad Request：context length exceeded", kind="http"
        )
        self.assertFalse(
            OpenAICompatibleClient._cache_param_rejected(exc)
        )

    def test_ignores_prompt_cache_mention_without_code(self):
        exc = LLMRequestError("network reset while sending prompt_cache", kind="network")
        self.assertFalse(
            OpenAICompatibleClient._cache_param_rejected(exc)
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
