"""宿主会话桥：让插件的闲聊和 AstrBot 自己的会话上下文连成一本账。

背景（用户原话）：

    「dota闲聊和外面的上下文好像不通啊，另外我刚才聊天的过程中有一次
      脱离了 dota 闲聊的判定，导致 ai 整个出戏了」

这两句其实是同一个病。插件的对话历史存在 ``chat_history.json``
（:class:`dota_history.ChatHistoryStore`），**只在消息过了闸门之后才写**；
而 AstrBot 默认模型和别的插件用的是 ``ConversationManager`` 那套数据库。
两条链路互不读写 —— 于是一句「我记得我给你弄了个表情包插件的啊」被话题
判定放行之后，接手的默认模型手里是「下漫画 / 删备份 / 查章节」那一场对话，
人格和历史双双断裂，用户看到的就是「整个出戏」。

本模块只做两件事，都是**失败即放弃**的（桥断了不该拖垮回答）：

* :func:`read_recent` —— 把宿主会话里最近的纯文本轮次取出来，给插件的
  闲聊当历史（这就是「外面的上下文」）。
* :func:`append_round` —— 把插件答完的一轮写回宿主会话，让默认模型 /
  别的插件下次接话时看得见（这就是「判否也不断片」）。

**为什么不干脆同步成同一份存储**：插件那份是 TTL 12 小时、按会话裁剪、
可以被用户整体关掉的；宿主那份是全局的、别的插件也在往里写。合成一份就要
同时处理两套生命周期、两套预算，还要面对「插件关了历史、宿主仍在写」这种
半开状态。桥接比合并便宜得多，也不用改动任何一方的既有契约。

.. note::

    宿主历史的条目**不保证**都是纯文本：多模态消息的 ``content`` 是列表，
    工具调用的 ``assistant`` 可能根本没有 ``content``，还有 ``role="tool"``
    的中间结果。这里统一只取「能拼成人话」的部分，其余一律丢弃 ——
    闲聊要的是语境，不是原始报文。
"""

from __future__ import annotations

import json
from typing import Any

from astrbot.api import logger

#: 默认读最近几轮（user / assistant 各算一轮的一半，按条目数算）。
DEFAULT_TURNS = 8

#: 单条读入时的字符上限。宿主历史里可能躺着几千字的报告，整段塞进
#: 闲聊上下文只会把真正相关的对话挤出去。
MAX_ITEM_CHARS = 600

#: 读入后的总字符预算（从新到旧装填，装不下就停）。
MAX_TOTAL_CHARS = 4000


def _manager(context: Any) -> Any | None:
    """取宿主的会话管理器；老版本 AstrBot 或测试桩上可能没有，返回 ``None``。"""
    return getattr(context, "conversation_manager", None)


def _text_of(content: Any) -> str:
    """把一条消息的 ``content`` 压成纯文本。

    多模态消息是 ``[{"type": "text", "text": "..."}, {"type": "image_url"...}]``
    这种结构，只取 ``text`` 段；图片本身取不出字，留着也没用。
    """
    if isinstance(content, str):
        return " ".join(content.split())
    if isinstance(content, list):
        chunks: list[str] = []
        for part in content:
            if isinstance(part, str):
                chunks.append(part)
            elif isinstance(part, dict):
                # OpenAI 的 ``{"type": "text", "text": "..."}``
                value = part.get("text")
                if isinstance(value, str) and value.strip():
                    chunks.append(value)
        return " ".join(" ".join(chunks).split())
    return ""


def _turns_from_history(raw: Any, *, turns: int, max_chars: int) -> list[dict[str, str]]:
    """把宿主 conversation 的 ``content`` 列表转成闲聊可用的消息序列。

    从**新到旧**装填（新的对话比旧的更有用），装够 ``turns`` 条或
    ``max_chars`` 字就停，最后翻回由旧到新交给模型。
    """
    if not isinstance(raw, list):
        return []
    picked: list[dict[str, str]] = []
    used = 0
    for record in reversed(raw):
        if not isinstance(record, dict):
            continue
        role = str(record.get("role") or "")
        if role not in ("user", "assistant"):
            continue
        # 带工具调用的 assistant 往往 content 为空：那段历史没有可读的话，
        # 留着只会让模型看到一串「空回复」。
        body = _text_of(record.get("content"))
        if not body:
            continue
        if len(body) > MAX_ITEM_CHARS:
            body = body[:MAX_ITEM_CHARS].rstrip() + "…（后文略）"
        if picked and (len(picked) >= turns or used + len(body) > max_chars):
            break
        picked.append({"role": role, "content": body})
        used += len(body)
    picked.reverse()
    return picked


async def read_recent(
    context: Any,
    umo: str,
    *,
    turns: int = DEFAULT_TURNS,
    max_chars: int = MAX_TOTAL_CHARS,
) -> list[dict[str, str]]:
    """读出宿主会话最近的纯文本轮次（由旧到新）。

    任何一步失败都返回空列表：拿不到宿主历史只说明「这回没有外部语境」，
    不该让整条闲聊链路失败。
    """
    mgr = _manager(context)
    if mgr is None or not str(umo or ""):
        return []
    try:
        cid = await mgr.get_curr_conversation_id(umo)
        if not cid:
            return []
        conv = await mgr.get_conversation(umo, cid)
        if conv is None:
            return []
        raw = json.loads(getattr(conv, "history", "") or "[]")
    except Exception as e:  # noqa: BLE001 - 桥接失败一律降级为空
        logger.debug(f"[dota2] 读取宿主会话历史失败（{umo}）：{e}")
        return []
    return _turns_from_history(raw, turns=max(1, int(turns or 1)), max_chars=max_chars)


async def append_round(
    context: Any,
    umo: str,
    user_text: str,
    assistant_text: str,
) -> bool:
    """把插件答完的一轮写回宿主会话，返回是否写成功。

    为什么必须写：插件用 ``@take_over_event`` 接管了事件，宿主那条链路
    既不读也不写会话库。不写回的话，这一轮在宿主看来**从未发生过** ——
    下一次某句被话题判定放行，默认模型就会拿着十几分钟前的旧上下文开口。

    ``cid`` 失效（会话库被清过、换过对话）时才重建一次；只为写一条历史
    就切走用户当前的对话是不合适的，所以**先尝试沿用，失败再重建**。
    """
    mgr = _manager(context)
    if mgr is None or not str(umo or ""):
        return False
    user_text = " ".join(str(user_text or "").split())
    assistant_text = " ".join(str(assistant_text or "").split())
    if not user_text or not assistant_text:
        return False

    user_msg = {"role": "user", "content": user_text}
    bot_msg = {"role": "assistant", "content": assistant_text}

    try:
        cid = await mgr.get_curr_conversation_id(umo)
    except Exception as e:  # noqa: BLE001
        logger.debug(f"[dota2] 取宿主对话 ID 失败（{umo}）：{e}")
        cid = None

    try:
        if not cid:
            cid = await mgr.new_conversation(umo)
        await mgr.add_message_pair(cid, user_msg, bot_msg)
        return True
    except Exception as e:  # noqa: BLE001
        logger.debug(f"[dota2] 写回宿主会话失败，尝试重建对话（{umo}）：{e}")

    # 走到这里多半是「cid 记着、库里没有」的脏数据。重建一次，仍失败就放弃。
    try:
        cid = await mgr.new_conversation(umo)
        await mgr.add_message_pair(cid, user_msg, bot_msg)
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[dota2] 写回宿主会话失败（{umo}）：{e}")
        return False


def merge_messages(
    plugin_msgs: list[dict[str, str]],
    host_msgs: list[dict[str, str]],
) -> list[dict[str, str]]:
    """把插件自己的历史与宿主会话历史并成一条（去重，保持时间顺序）。

    正常情况下 ``plugin_msgs`` 是 ``host_msgs`` 的子序列 —— 插件每一轮都
    通过 :func:`append_round` 写回了宿主，所以宿主那份是超集，直接用宿主
    就够了，还顺带带上别的插件 / 默认模型的对话（这就是「外面的上下文」）。

    但写回是会失败的（会话库被清过、AstrBot 版本没有这个 API），那时宿主
    里就缺插件最近几轮。用「插件最后一条能否在宿主里找到」判断两种情形：
    找得到 ⇒ 宿主完整覆盖，用宿主；找不到 ⇒ 以宿主为底、把插件独有的补在
    后面。补的时候按 ``(role, content)`` 去重，避免同一句出现两遍。
    """
    if not host_msgs:
        return list(plugin_msgs)
    if not plugin_msgs:
        return list(host_msgs)
    tail = plugin_msgs[-1]
    for record in reversed(host_msgs):
        if record == tail:
            return list(host_msgs)
    seen = {(str(m.get("role")), str(m.get("content"))) for m in host_msgs}
    merged = list(host_msgs)
    for record in plugin_msgs:
        key = (str(record.get("role")), str(record.get("content")))
        if key not in seen:
            merged.append(record)
            seen.add(key)
    return merged


def trim_messages(
    messages: list[dict[str, str]],
    *,
    max_chars: int = MAX_TOTAL_CHARS,
    max_items: int = DEFAULT_TURNS * 2,
) -> list[dict[str, str]]:
    """从**最新**往前装填，把合并后的历史压回预算内（保持时间顺序）。

    两边的预算各自够用、合起来却可能超：宿主侧 4k 字 + 插件侧 8k 字。
    不裁的话，一次闲聊的提示词会被十几分钟的旧对话吃掉一截。
    """
    if not messages:
        return []
    picked: list[dict[str, str]] = []
    used = 0
    for record in reversed(messages):
        body = str(record.get("content") or "")
        if picked and (len(picked) >= max_items or used + len(body) > max_chars):
            break
        picked.append(record)
        used += len(body)
    picked.reverse()
    return picked


async def resolve_persona_prompt(context: Any, umo: str) -> str:
    """取当前会话最终生效的 AstrBot 人格提示词；没配就是空串。

    背景（用户原话）：「dota闲聊不会套用 astr 的人格设定」。

    宿主在 :func:`astrbot.core.astr_main_agent._ensure_persona_and_skills`
    里把人格拼成 ``"\\n# Persona Instructions\\n\\n" + persona["prompt"]``
    追加到 system prompt 后面。插件自己调模型时不走那条链路，于是人格
    永远是插件内置的「群里老玩家」——同一个会话里，@ 插件时是一个口吻，
    消息漏给默认模型时又是另一个人格，落差非常明显。

    解析顺序必须跟宿主一致（**会话级设定 > 当前对话的 persona_id > 全局
    默认**），否则「我在这个群单独设了人格」在插件这边不生效。宿主把它
    封装在 :meth:`PersonalityManager.resolve_selected_persona` 里，这里
    直接复用，不自己拼这套优先级。
    """
    mgr = getattr(context, "persona_manager", None)
    if mgr is None or not str(umo or ""):
        return ""

    conversation_persona_id: str | None = None
    conv_mgr = _manager(context)
    if conv_mgr is not None:
        try:
            cid = await conv_mgr.get_curr_conversation_id(umo)
            conv = await conv_mgr.get_conversation(umo, cid) if cid else None
            conversation_persona_id = getattr(conv, "persona_id", None)
        except Exception as e:  # noqa: BLE001 - 取不到就按「没设会话人格」走
            logger.debug(f"[dota2] 读取对话人格失败（{umo}）：{e}")

    try:
        _pid, persona, _forced, _webchat = await mgr.resolve_selected_persona(
            umo=umo,
            conversation_persona_id=conversation_persona_id,
            platform_name=str(umo or "").split(":")[0],
        )
    except Exception as e:  # noqa: BLE001
        logger.debug(f"[dota2] 解析人格失败（{umo}）：{e}")
        return ""

    if not persona:
        # WebChat 的特殊默认人格走的是另一套内置文案，插件侧不复制它：
        # 那种会话本来也不会出现在 QQ 群里。
        return ""
    prompt = str(persona.get("prompt") or "").strip()
    return prompt
