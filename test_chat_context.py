"""闲聊上下文 / 人格 / 话题判定的回归测试（不依赖 AstrBot 宿主）。

覆盖 2026-12-01 那次「出戏」的三个成因：

1. 插件与宿主**两套上下文互不相通** —— 合并与写回的正确性；
2. 判定只看一轮原文，看不出「这是一场进行中的对话」—— prompt 的形态；
3. 插件闲聊**从未套用 AstrBot 的人格** —— 系统提示词的优先级。
"""

import sys
import types
import unittest

# 本地没有装 AstrBot：只为 ``dota_conv`` 的 logger 打个最小桩，
# 不要在这里模拟宿主的完整行为（那会把测试变成「测自己的假实现」）。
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

import dota_chat  # noqa: E402
import dota_conv  # noqa: E402
import dota_router  # noqa: E402


class _FakeConversation:
    def __init__(self, history, persona_id=None):
        self.history = history
        self.persona_id = persona_id


class _FakeConvManager:
    """只实现被测代码用到的四个方法，行为按需注入。"""

    def __init__(self, cid="cid-1", conv=None, fail_pair=False):
        self.cid = cid
        self.conv = conv
        self.fail_pair = fail_pair
        self.pairs = []
        self.created = 0

    async def get_curr_conversation_id(self, umo):
        return self.cid

    async def get_conversation(self, umo, cid):
        return self.conv

    async def new_conversation(self, umo):
        self.created += 1
        self.cid = "cid-new"
        return self.cid

    async def add_message_pair(self, cid, user_msg, assistant_msg):
        if self.fail_pair and cid != "cid-new":
            raise RuntimeError("conversation not found")
        self.pairs.append((cid, user_msg, assistant_msg))


class _FakePersonaManager:
    def __init__(self, prompt=""):
        self.prompt = prompt
        self.calls = []

    async def resolve_selected_persona(
        self, *, umo, conversation_persona_id, platform_name
    ):
        self.calls.append((umo, conversation_persona_id, platform_name))
        if not self.prompt:
            return None, None, None, False
        return "p-1", {"prompt": self.prompt}, None, False


class _FakeContext:
    def __init__(self, conv_manager=None, persona_manager=None):
        if conv_manager is not None:
            self.conversation_manager = conv_manager
        if persona_manager is not None:
            self.persona_manager = persona_manager


# ======================================================================
# 一、话题判定：要认出「这是同一场对话的延续」
# ======================================================================


class TopicPromptTests(unittest.TestCase):
    def test_prompt_carries_session_note_and_recent_bot_turns(self):
        prompt = dota_router.build_user_prompt(
            "我记得我给你弄了个表情包插件的啊",
            prev_user="数据源的开黑标记可能有问题",
            recent_bot=["对，你说的没错", "那波确实可以不打的", "开黑标记可能不准"],
            session_note="最近 15 分钟内这个助手刚回答过 6 轮。",
        )
        self.assertIn("本会话：最近 15 分钟内这个助手刚回答过 6 轮。", prompt)
        self.assertIn("用户：数据源的开黑标记可能有问题", prompt)
        # 三条助手回复都要在 —— 一条看不出「连续在聊」
        self.assertEqual(prompt.count("助手："), 3)
        self.assertIn("现在这句：我记得我给你弄了个表情包插件的啊", prompt)

    def test_recent_bot_is_capped_at_three(self):
        prompt = dota_router.build_user_prompt(
            "接着聊",
            recent_bot=["一", "二", "三", "四", "五"],
        )
        self.assertEqual(prompt.count("助手："), 3)
        self.assertNotIn("助手：一", prompt)
        self.assertIn("助手：五", prompt)

    def test_falls_back_to_prev_bot_when_no_recent_bot(self):
        prompt = dota_router.build_user_prompt(
            "这个怎么下载",
            prev_user="找到 3 个源",
            prev_bot="给了三个可用源",
        )
        self.assertIn("助手：给了三个可用源", prompt)
        self.assertNotIn("本会话：", prompt)

    def test_empty_context_has_no_history_block(self):
        prompt = dota_router.build_user_prompt("看看我的胜率")
        self.assertNotIn("最近对话：", prompt)
        self.assertIn("现在这句：看看我的胜率", prompt)

    def test_system_prompt_keeps_continuation_rule(self):
        """回归保护：这两条规则是那次出戏的直接修法，别被后来的人删掉。"""
        self.assertIn("延续", dota_router.TOPIC_SYSTEM)
        self.assertIn("说这个助手自己", dota_router.TOPIC_SYSTEM)

    def test_parse_verdict_still_three_state(self):
        self.assertTrue(dota_router.parse_verdict("YES"))
        self.assertFalse(dota_router.parse_verdict("NO"))
        self.assertIsNone(dota_router.parse_verdict("（无输出）"))


# ======================================================================
# 二、宿主会话桥：读、写、合并
# ======================================================================


class _TurnExtractionTests(unittest.TestCase):
    def test_skips_tool_roles_and_empty_assistant(self):
        raw = [
            {"role": "user", "content": "帮我看看这盘"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "1"}],
            },
            {"role": "tool", "content": "工具结果", "tool_call_id": "1"},
            {"role": "assistant", "content": "这盘输在中路"},
        ]
        turns = dota_conv._turns_from_history(raw, turns=10, max_chars=9999)
        self.assertEqual(
            turns,
            [
                {"role": "user", "content": "帮我看看这盘"},
                {"role": "assistant", "content": "这盘输在中路"},
            ],
        )

    def test_multimodal_content_keeps_only_text_parts(self):
        raw = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "这张图里是什么"},
                    {"type": "image_url", "image_url": {"url": "http://x/y.png"}},
                ],
            }
        ]
        turns = dota_conv._turns_from_history(raw, turns=10, max_chars=9999)
        self.assertEqual(turns[0]["content"], "这张图里是什么")

    def test_budget_keeps_newest(self):
        raw = [
            {"role": "user", "content": "旧" * 100},
            {"role": "assistant", "content": "新" * 100},
        ]
        turns = dota_conv._turns_from_history(raw, turns=10, max_chars=150)
        self.assertEqual(len(turns), 1)
        self.assertTrue(turns[0]["content"].startswith("新"))


class _MergeTests(unittest.TestCase):
    def test_host_superset_wins(self):
        plugin = [
            {"role": "user", "content": "a"},
            {"role": "assistant", "content": "b"},
        ]
        host = [
            {"role": "user", "content": "漫画"},
            {"role": "assistant", "content": "好"},
            {"role": "user", "content": "a"},
            {"role": "assistant", "content": "b"},
        ]
        self.assertEqual(dota_conv.merge_messages(plugin, host), host)

    def test_plugin_tail_is_appended_when_writeback_failed(self):
        plugin = [
            {"role": "user", "content": "a"},
            {"role": "assistant", "content": "b"},
        ]
        host = [{"role": "user", "content": "漫画"}]
        merged = dota_conv.merge_messages(plugin, host)
        self.assertEqual([m["content"] for m in merged], ["漫画", "a", "b"])

    def test_empty_sides(self):
        one = [{"role": "user", "content": "x"}]
        self.assertEqual(dota_conv.merge_messages(one, []), one)
        self.assertEqual(dota_conv.merge_messages([], one), one)
        self.assertEqual(dota_conv.merge_messages([], []), [])

    def test_trim_keeps_the_newest_within_budget(self):
        msgs = [{"role": "user", "content": "x" * 100} for _ in range(6)]
        trimmed = dota_conv.trim_messages(msgs, max_chars=250, max_items=99)
        self.assertEqual(len(trimmed), 2)


class _AsyncBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_read_recent_returns_empty_without_conversation(self):
        ctx = _FakeContext(conv_manager=_FakeConvManager(cid=None, conv=None))
        self.assertEqual(await dota_conv.read_recent(ctx, "umo"), [])

    async def test_read_recent_returns_empty_without_manager(self):
        self.assertEqual(await dota_conv.read_recent(_FakeContext(), "umo"), [])

    async def test_read_recent_parses_history_json(self):
        conv = _FakeConversation(
            history='[{"role": "user", "content": "在吗"}, '
            '{"role": "assistant", "content": "在"}]'
        )
        ctx = _FakeContext(conv_manager=_FakeConvManager(conv=conv))
        turns = await dota_conv.read_recent(ctx, "umo")
        self.assertEqual(
            turns,
            [
                {"role": "user", "content": "在吗"},
                {"role": "assistant", "content": "在"},
            ],
        )

    async def test_broken_json_degrades_to_empty(self):
        conv = _FakeConversation(history="{not json")
        ctx = _FakeContext(conv_manager=_FakeConvManager(conv=conv))
        self.assertEqual(await dota_conv.read_recent(ctx, "umo"), [])

    async def test_append_round_writes_pair(self):
        mgr = _FakeConvManager()
        ok = await dota_conv.append_round(_FakeContext(conv_manager=mgr), "umo", "问", "答")
        self.assertTrue(ok)
        self.assertEqual(mgr.pairs[0][1], {"role": "user", "content": "问"})
        self.assertEqual(mgr.pairs[0][2], {"role": "assistant", "content": "答"})

    async def test_append_round_creates_conversation_when_missing(self):
        mgr = _FakeConvManager(cid=None)
        ok = await dota_conv.append_round(_FakeContext(conv_manager=mgr), "umo", "问", "答")
        self.assertTrue(ok)
        self.assertEqual(mgr.created, 1)

    async def test_append_round_rebuilds_once_on_stale_cid(self):
        mgr = _FakeConvManager(cid="cid-stale", fail_pair=True)
        ok = await dota_conv.append_round(_FakeContext(conv_manager=mgr), "umo", "问", "答")
        self.assertTrue(ok)
        self.assertEqual(mgr.created, 1)
        self.assertEqual(mgr.pairs[-1][0], "cid-new")

    async def test_append_round_skips_empty_text(self):
        mgr = _FakeConvManager()
        self.assertFalse(
            await dota_conv.append_round(_FakeContext(conv_manager=mgr), "umo", "  ", "答")
        )
        self.assertEqual(mgr.pairs, [])

    async def test_append_round_without_manager_is_noop(self):
        self.assertFalse(
            await dota_conv.append_round(_FakeContext(), "umo", "问", "答")
        )


# ======================================================================
# 三、人格：宿主人格优先，能力说明永远保留
# ======================================================================


class PersonaTests(unittest.IsolatedAsyncioTestCase):
    async def test_resolves_persona_prompt(self):
        pm = _FakePersonaManager("你是傲慢的猫娘，嘴上不饶人。")
        ctx = _FakeContext(persona_manager=pm)
        text = await dota_conv.resolve_persona_prompt(ctx, "qq:group:1")
        self.assertEqual(text, "你是傲慢的猫娘，嘴上不饶人。")
        # 平台名与对话人格要按宿主的规则传进去
        self.assertEqual(pm.calls[0][2], "qq")

    async def test_missing_persona_returns_empty(self):
        self.assertEqual(
            await dota_conv.resolve_persona_prompt(_FakeContext(), "qq:group:1"), ""
        )
        ctx = _FakeContext(persona_manager=_FakePersonaManager(""))
        self.assertEqual(await dota_conv.resolve_persona_prompt(ctx, "qq:group:1"), "")

    async def test_conversation_persona_id_is_forwarded(self):
        pm = _FakePersonaManager("猫娘")
        conv = _FakeConversation(history="[]", persona_id="p-9")
        ctx = _FakeContext(
            conv_manager=_FakeConvManager(conv=conv), persona_manager=pm
        )
        await dota_conv.resolve_persona_prompt(ctx, "qq:group:1")
        self.assertEqual(pm.calls[0][1], "p-9")

    def test_persona_replaces_style_but_keeps_capability(self):
        text = dota_chat.build_chat_system_prompt("", persona_prompt="你是猫娘。")
        self.assertIn("# Persona Instructions", text)
        self.assertIn("你是猫娘。", text)
        # 能力说明（用真实数据回答）必须保留，否则换人格就开始编数据
        self.assertIn("优先使用这些数据", text)
        # 内置的「老玩家」口吻必须让位，两套口吻同时在场会随机出戏
        self.assertNotIn("老玩家", text)

    def test_configured_prompt_used_when_no_persona(self):
        text = dota_chat.build_chat_system_prompt(" 你是群友  ")
        self.assertEqual(text, "你是群友")

    def test_default_prompt_when_nothing_configured(self):
        text = dota_chat.build_chat_system_prompt("")
        self.assertIn("老玩家", text)
        self.assertIn("优先使用这些数据", text)


if __name__ == "__main__":
    unittest.main()
