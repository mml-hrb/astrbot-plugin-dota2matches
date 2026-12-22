"""把 OpenDota 的原始数据整理成「给人看的文本」与「给大模型看的结构化文本」。

本模块不依赖 AstrBot，纯函数式，方便单独测试。
"""

from __future__ import annotations

import datetime
import time
from collections import Counter
from typing import Any

# ----------------------------------------------------------------------
# 常量映射
# ----------------------------------------------------------------------

#: 游戏模式对照表。**键类型写成 ``Any``** 而不是 ``int``：查表用的是数据源给的
#: 原始 JSON 值，它可能是字符串、也可能整个字段不存在。``dict[int, str]`` 会让
#: ``mypy`` 拒绝 `GAME_MODES.get(match.get("game_mode"))`（``.get()`` 的结果是
#: ``Any | None``），而**不能**用 `or 0` 绕过去 —— 0 在本表里是合法键
#: （"Unknown"），那样会把「字段缺失」悄悄说成「未知模式」。值仍然是有类型的 str。
GAME_MODES: dict[Any, str] = {
    0: "Unknown",
    1: "All Pick",
    2: "Captains Mode",
    3: "Random Draft",
    4: "Single Draft",
    5: "All Random",
    6: "Intro",
    7: "Diretide",
    8: "Reverse Captains Mode",
    9: "Greeviling",
    10: "Tutorial",
    11: "Mid Only",
    12: "Least Played",
    13: "Limited Heroes",
    14: "Compendium Matchmaking",
    15: "Custom",
    16: "Captains Draft",
    17: "Balanced Draft",
    18: "Ability Draft",
    19: "Event",
    20: "All Random Death Match",
    21: "1v1 Mid",
    22: "All Pick",
    23: "Turbo",
    24: "Mutation",
}

#: 活动模式的游戏模式编号（OpenDota / STRATZ 都是 ``19``，即 ``EVENT``）。
#:
#: 用户 2026-12-03 定的口径：活动模式**照常发一条监听播报，但只报胜负** ——
#: 不分析战绩、不出现比赛编号。活动模式的英雄、地图、经济规则都被改过，
#: K/D/A 与胜负还在，但任何「和常规局比」的分析都是胡话；不给编号则是为了
#: 不让人顺手说一句「分析一下这场」，把胡话报告又请回来。
EVENT_GAME_MODE = 19

#: 大厅类型对照表（键放宽为 ``Any`` 的理由同 :data:`GAME_MODES`）。
LOBBY_TYPES: dict[Any, str] = {
    -1: "Invalid",
    0: "Normal",
    1: "Practice",
    2: "Tournament",
    3: "Tutorial",
    4: "Co-op vs Bots",
    5: "Team Match",
    6: "Solo Mid",
    7: "Ranked",
    8: "1v1 Mid",
    9: "Battle Cup",
}

LANE_ROLES: dict[int, str] = {
    1: "优势路(Safe Lane)",
    2: "中路(Mid)",
    3: "劣势路(Off Lane)",
    4: "野区(Jungle)",
}

#: STRATZ 的 ``position`` 枚举 → 中文「几号位」。
#:
#: 只作**第二顺位**使用：号位的主口径是 :func:`infer_positions`（分路 +
#: 补刀：普通模式第 10 分钟、加速模式第 5 分钟），因为两个数据源给的号位都是推算出来的，实测会错。
#:
#: ⚠️ **不要再用 OpenDota 的 ``position_est`` 当号位**。它是按经济/补刀倒推的
#: 估算，加速模式下「辅助经济高于大哥」是常态，直接判反。实测 match
#: ``9073189779``：力丸走优势路、第 10 分钟补刀 8（同路大哥 54），
#: ``position_est`` 却是 3 —— 报告于是写成「三号位」，而同一行还写着
#: 「优势路(Safe Lane)」，自相矛盾。模型取前半句、丢掉「（数据源估算）」，
#: 最终结论就错了。
#:
#: 括号里**不再绑定分路**（「1号位=优势路」在换线版本里不成立）。
POSITION_TEXT: dict[str, str] = {
    "POSITION_1": "1号位（核心）",
    "POSITION_2": "2号位（中单）",
    "POSITION_3": "3号位（对抗路核心）",
    "POSITION_4": "4号位（游走辅助）",
    "POSITION_5": "5号位（保人辅助）",
}

#: 号位推断用的补刀采样点（第几分钟）。选 10 分钟是因为此时对线期刚结束、
#: 双人路还没拆开，同一条路上谁在吃线一眼能看出来。
POSITION_LH_MINUTE = 10

#: 加速模式（Turbo，game_mode=23）的补刀采样点：对线期约为常规局一半，取第 5 分钟。
POSITION_LH_MINUTE_TURBO = 5

#: OpenDota / STRATZ 的游戏模式编号：23 = Turbo（加速模式）。
GAME_MODE_TURBO = 23


def position_lh_minute(match: dict) -> int:
    """号位补刀采样点：加速模式取第 5 分钟，其余（普通匹配等）取第 10 分钟。"""
    try:
        mode = int(match.get("game_mode"))
    except (TypeError, ValueError):
        mode = None
    return POSITION_LH_MINUTE_TURBO if mode == GAME_MODE_TURBO else POSITION_LH_MINUTE

#: 1~5 号位的中文短名（推断结果用，不带分路暗示）。
POSITION_NAMES: dict[int, str] = {
    1: "1号位（核心）",
    2: "2号位（中单）",
    3: "3号位（对抗路核心）",
    4: "4号位（游走辅助）",
    5: "5号位（保人辅助）",
}

# ----------------------------------------------------------------------
# 功能开关
# ----------------------------------------------------------------------

#: 「同英雄分位」（OpenDota ``benchmarks``）总开关 —— **当前为关闭状态**。
#:
#: 关闭原因（用户决定，2026-10-14）：这个数据对生成报告的帮助不大，且它在
#: **默认链路上本来就永远拿不到** —— 默认主源是 STRATZ，而 STRATZ 的
#: ``_normalize_player`` 是显式白名单，会把 ``benchmarks`` 丢掉
#: （``dota_stratz.get_benchmarks`` 也是空实现）。只有降级到 OpenDota 路径时
#: 该字段才存在，于是**同一个报告里的两套文案经常对不上**：渲染层静默消失、
#: 提示词层却照旧承诺有这个参照系，模型只好自己写一句「同英雄分位数据未提供，
#: 此处以其…为参照系」来交代 —— 正是写作纪律明令封杀的那类填充。
#:
#: 关闭后**不改任何一处原逻辑**（常量表 / 两个渲染函数 / 十人概览块 / 焦点玩家块 /
#: 口径说明第 1·2 条 / 模式提醒 / 全局提示词全部原样保留），只让它们**不下发**：
#: 渲染侧返回空串、提示词侧跳过对应段落。想恢复时把这里改回 ``True`` 即可，
#: 不需要重新接线。
BENCHMARK_ENABLED: bool = False

#: OpenDota ``benchmarks`` 的键 → ``(中文名, 是否越低越好)``。
#:
#: ``benchmarks`` 是**同一个英雄**所有玩家的分位表，每条形如
#: ``{"raw": 725, "pct": 0.1097}``，``pct`` 是原始值在该英雄总体里的分位（0~1）。
#: 这是「这名选手这个英雄本局打得怎么样」唯一的外部参照系 —— 没有它，模型只能
#: 对着「GPM 725」这种孤立绝对值硬猜水平，而 GPM 在辅助和核心身上根本不是一回事。
#:
#: 唯一需要反向的是 ``deaths_per_min``：原始值越大代表死得越多，直接照搬分位
#: 会让模型把「死得多」读成「排得高所以打得好」。渲染见 :func:`benchmark_text`。
BENCHMARK_METRICS: dict[str, tuple[str, bool]] = {
    "gold_per_min": ("GPM", False),
    "xp_per_min": ("XPM", False),
    "kills_per_min": ("击杀频率", False),
    "deaths_per_min": ("死亡频率", True),
    "assists_per_min": ("助攻频率", False),
    "last_hits_per_min": ("补刀频率", False),
    "denies_per_min": ("反补频率", False),
    "hero_damage_per_min": ("英雄伤害频率", False),
    "hero_healing_per_min": ("治疗频率", False),
    "tower_damage": ("建筑伤害", False),
}

#: 十人概览里只挑这几项分位，避免把 10 个指标 × 10 个玩家铺满提示词。
BENCHMARK_DIGEST: tuple[tuple[str, str], ...] = (
    ("gold_per_min", "GPM"),
    ("xp_per_min", "XPM"),
    ("last_hits_per_min", "补刀"),
    ("hero_damage_per_min", "伤害"),
    ("deaths_per_min", "生存"),
)

#: 8 档奖章的中文名（**报告里显示的就是这一套**）。
#:
#: 用的是国服官方译名：先锋 / 卫士 / 中军 / 统帅 / 传奇 / 万古流芳 / 超凡入圣 /
#: 冠绝一世（2026-09-30 用户确认）。早期译名（守卫 / 十字军 / 执政官 / 神圣 /
#: 不朽）在 :data:`RANK_MEDAL_ALIASES` 里仍认，但**不再出现在渲染结果里**。
RANK_MEDALS: list[str] = [
    "无段位",
    "先锋 Herald",
    "卫士 Guardian",
    "中军 Crusader",
    "统帅 Archon",
    "传奇 Legend",
    "万古流芳 Ancient",
    "超凡入圣 Divine",
    "冠绝一世 Immortal",
]

OBJECTIVE_HINTS: dict[str, str] = {
    "CHAT_MESSAGE_ROSHAN_KILL": "肉山被击杀",
    "CHAT_MESSAGE_AEGIS": "拾取不朽之守护",
    "CHAT_MESSAGE_AEGIS_STOLEN": "抢到不朽之守护",
    "CHAT_MESSAGE_AEGIS_DENIED": "不朽之守护被打断",
    "CHAT_MESSAGE_COURIER_LOST": "信使被击杀",
    "CHAT_MESSAGE_FIRSTBLOOD": "一血",
    "CHAT_MESSAGE_BUYBACK": "买活",
    "CHAT_MESSAGE_MINIBOSS_KILL": "击杀小型首领",
    "CHAT_MESSAGE_GLYPH_USED": "使用防御符文",
}

BUILDING_HINTS: list[tuple[str, str]] = [
    ("tower1", "一塔"),
    ("tower2", "二塔"),
    ("tower3", "三塔"),
    ("tower4", "四塔"),
    ("fort", "基地"),
    # 键名取自 OpenDota objectives 的真实 key：``..._melee_rax_bot`` /
    # ``..._range_rax_bot``（顺序不能与下面通用的 "rax" 对调，否则会被吃掉）
    ("melee_rax", "近战兵营"),
    ("range_rax", "远程兵营"),
    ("rax", "兵营"),
    ("shrine", "圣坛"),
    ("fillers", "建筑"),
]

LANE_HINTS: list[tuple[str, str]] = [
    ("top", "上路"),
    ("mid", "中路"),
    ("bot", "下路"),
]

#: OpenDota ``gold_reasons`` 的语义。
#:
#: 口径取自 Valve 官方枚举 ``EDOTA_ModifyGold_Reason``（不是网上流传的
#: YASP 旧表——旧表把 14 写成 Roshan、15 写成 Courier，与现行引擎对不上：
#: 实测拿野怪击杀数与 key 14 相除恒为 50~70 金币/只，key 17 则同队五人完全
#: 相等，正是赏金符的「全队均分」特征）。这张表是「金币从哪来」的分解：
#: 补刀占比高 = 刷子型；击杀英雄占比高 = 打架型；拆建筑占比高 = 推进型。
GOLD_REASONS: dict[int, str] = {
    0: "其他/初始金",
    1: "死亡损失",
    2: "买活支出",
    3: "购买消耗品",
    4: "购买装备",
    5: "队友放弃后分配",
    6: "卖出物品",
    7: "技能耗金",
    10: "随时间自然增长",
    11: "拆建筑",
    12: "击杀英雄",
    13: "补刀小兵",
    14: "击杀野怪",
    15: "击杀肉山",
    16: "击杀信使",
    17: "赏金符",
    18: "团队共享",
    19: "技能产金",
    20: "击杀守卫",
}

#: OpenDota ``xp_reasons`` 的语义（Valve 官方枚举 ``EDOTA_ModifyXP_Reason``）。
XP_REASONS: dict[int, str] = {
    0: "其他",
    1: "击杀英雄",
    2: "补刀/野怪",
    3: "肉山",
    4: "经验书",
    5: "前哨站",
}

#: ``multi_kills`` 的键（连杀人数）→ 中文。
MULTI_KILL_TEXT: dict[int, str] = {
    2: "双杀",
    3: "三杀",
    4: "四杀",
    5: "暴走",
    6: "6 连杀以上",
}

#: ``life_state`` 的键 → 中文语义。实测三者之和恒等于比赛时长，且键 ``2``
#: 的数值随死亡次数单调增长（11 死 → 433s、4 死 → 168s），因此 ``2`` 是
#: 「阵亡 + 复活等待」。
LIFE_STATE_TEXT: dict[int, str] = {
    0: "存活",
    1: "其他状态",
    2: "阵亡/复活等待",
}

#: 视野类日志的字段名 → 中文，用于统一渲染
WARD_LOGS: list[tuple[str, str, str]] = [
    ("obs_log", "假眼", "obs_left_log"),
    ("sen_log", "真眼", "sen_left_log"),
]


# ----------------------------------------------------------------------
# 小工具
# ----------------------------------------------------------------------
def fmt_duration(seconds: Any) -> str:
    """把秒数格式化成 ``mm:ss`` / ``h:mm:ss``。"""
    try:
        total = int(seconds)
    except (TypeError, ValueError):
        return "??:??"
    if total < 0:
        return "??:??"
    minutes, sec = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{sec:02d}"
    return f"{minutes}:{sec:02d}"


def fmt_clock(seconds: Any) -> str:
    """把「距比赛开始 N 秒」格式化成 ``mm:ss``（负数返回 ``-`` ）。"""
    try:
        total = int(seconds)
    except (TypeError, ValueError):
        return "-"
    if total < 0:
        return f"赛前 {abs(total)}s"
    return fmt_duration(total)


def fmt_timestamp(ts: Any) -> str:
    """Unix 时间戳 → 本地时间字符串。"""
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(int(ts)))
    except (TypeError, ValueError, OSError):
        return "未知时间"


def fmt_ago(ts: Any) -> str:
    """Unix 时间戳 → ``3 小时前``。"""
    try:
        delta = int(time.time()) - int(ts)
    except (TypeError, ValueError):
        return ""
    if delta < 0:
        return "刚刚"
    if delta < 60:
        return f"{delta} 秒前"
    if delta < 3600:
        return f"{delta // 60} 分钟前"
    if delta < 86400:
        return f"{delta // 3600} 小时前"
    return f"{delta // 86400} 天前"


def fmt_num(value: Any, default: str = "-") -> str:
    """整数千分位格式化。"""
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return default


def fmt_float(value: Any, digits: int = 2, default: str = "-") -> str:
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return default


def fmt_k(value: Any) -> str:
    """把大数字缩写成 ``12.3k``。"""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "-"
    if abs(num) >= 1000:
        return f"{num / 1000:.1f}k"
    return f"{num:.0f}"


def hname(heroes: dict[int, dict] | None, hero_id: Any) -> str:
    """hero_id → 英雄名。

    形参接受 ``None``：调用方手里未必有英雄表（数据源没给、或者工具在
    「先渲染后取数」的路径上），而函数体本来就用 ``heroes.get(...) if heroes
    else None`` 兜住了。``mypy`` 在 ``format_hero_pool(heroes=None)`` 那条路上
    抓到了这个不一致（2026-10-14 第三批）—— **签名把「可空」说漏了**。
    """
    try:
        hid = int(hero_id)
    except (TypeError, ValueError):
        return "未知英雄"
    info = heroes.get(hid) if heroes else None
    if not info:
        return f"英雄#{hid}"
    return info.get("localized_name") or f"英雄#{hid}"


def hname_by_npc(heroes: dict[int, dict], npc_key: Any) -> str:
    """``npc_dota_hero_xxx`` → 英雄名（``killed`` 字段用的是这种内部名）。"""
    raw = str(npc_key)
    if raw.startswith("npc_dota_hero_"):
        raw = raw[len("npc_dota_hero_"):]
    for info in (heroes or {}).values():
        if not isinstance(info, dict):
            continue
        name = info.get("name")
        if isinstance(name, str) and name == f"npc_dota_hero_{raw}":
            return info.get("localized_name") or raw
    # 常量表拿不到时，退化成可读的短名
    return raw.replace("_", " ").title()


class ItemIndex:
    """道具常量查询器。

    单场比赛里 ``item_0`` ~ ``item_5``、``item_neutral`` 存的是道具**数字 ID**，
    而出装日志 ``purchase_log`` 里存的是道具 **key**（如 ``blink``），
    这里统一把两种写法都解析成道具信息。
    """

    def __init__(self, items: dict[str, dict] | None = None) -> None:
        self._by_key: dict[str, dict] = {}
        self._by_id: dict[int, dict] = {}
        self._key_by_id: dict[int, str] = {}
        for key, value in (items or {}).items():
            if not isinstance(value, dict):
                continue
            self._by_key[str(key)] = value
            item_id = _as_int(value.get("id"))
            if item_id is None:
                continue
            self._by_id[item_id] = value
            self._key_by_id[item_id] = str(key)

    def key_of_id(self, value: Any) -> str | None:
        """道具数字 ID → 道具 key（如 ``blink``）；常量表里没有就返回 None。"""
        item_id = _as_int(value)
        if item_id is None or item_id <= 0:
            return None
        return self._key_by_id.get(item_id)

    def get(self, value: Any) -> dict | None:
        """按 key 或数字 ID 查询道具信息。"""
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, int):
            return self._by_id.get(value) if value > 0 else None
        text = str(value).strip()
        if not text or text in ("0", "null", "None"):
            return None
        info = self._by_key.get(text)
        if info is not None:
            return info
        if text.isdigit():
            return self._by_id.get(int(text))
        return None

    def name(self, value: Any, default: str = "-") -> str:
        """道具显示名。"""
        info = self.get(value)
        if not info:
            return default
        return info.get("dname") or info.get("name") or default

    def cost(self, value: Any) -> int:
        """道具价格。"""
        info = self.get(value)
        if not info:
            return 0
        try:
            return int(info.get("cost") or 0)
        except (TypeError, ValueError):
            return 0


#: 兼容旧调用方的两个薄封装
def imname(items: dict[str, dict], key: Any) -> str:
    """道具 key / ID → 道具显示名（无索引缓存的简化版）。"""
    return ItemIndex(items).name(key, default=str(key))


def item_cost(items: dict[str, dict], key: Any) -> int:
    """道具 key / ID → 道具价格（无索引缓存的简化版）。"""
    return ItemIndex(items).cost(key)


def is_radiant(player_slot: Any) -> bool:
    """player_slot < 128 表示天辉。

    ``None`` / 无法解析时**默认 True** —— 这是 OpenDota 的历史约定（缺失 slot
    的多是单人视角数据，按天辉处理）。但要注意：这个默认值会让「未知阵营」
    被当成天辉，所以**数据源必须保证 player_slot 有值**，别指望这里兜底。
    """
    try:
        return int(player_slot) < 128
    except (TypeError, ValueError):
        return True


def match_result(match: dict) -> bool | None:
    """判断「**该玩家视角**的一行比赛」是胜、是负，还是**判不出来**。

    ``None`` = 判不出来。**绝不能把 ``None`` 当成负**：那会让胜率被系统性
    低估，更会让模型手上同时出现「这句是胜、那处标着负」的自相矛盾数据 ——
    它就会把胜负讲反（真实故障：用户说「他说我的敌法师输了，但实际上赢了」）。

    判定顺序（**权威字段优先，绝不用 slot 去推翻数据源给的结论**）：

    1. ``player_win`` / ``isVictory`` / ``is_victory`` / ``win`` —— 数据源
       直接给的、**该玩家视角**的胜负布尔。STRATZ 写的是 ``player_win``
       （见 :mod:`dota_stratz`），OpenDota 的行使里没有这些键，会落到第 2、3 条。
    2. ``radiant_win`` + ``is_radiant``（两个都是布尔才敢用）。
    3. ``radiant_win`` + ``player_slot``（``<128`` 为天辉）。

    .. note::
       这里**不用** :func:`is_radiant` 去兜底 —— 它「无法解析时默认天辉」的
       约定在「阵营未知」时会把夜魇玩家算成胜方（历史故障：标题「天辉获胜」
       配「焦点❌负」）。阵营取不到就老实返回 ``None``。
    """
    for key in ("player_win", "isVictory", "is_victory", "win"):
        flag = match.get(key)
        if isinstance(flag, bool):
            return flag

    radiant_win = match.get("radiant_win")
    if not isinstance(radiant_win, bool):
        return None

    is_rad = match.get("is_radiant")
    if isinstance(is_rad, bool):
        return radiant_win == is_rad

    slot = _as_int(match.get("player_slot"))
    if slot is None:
        return None
    return radiant_win == (slot < 128)


def player_win(match: dict) -> bool | None:
    """:func:`match_result` 的旧名（保留，调用方不必改名）。

    .. warning::
       返回值是**三态**：``True`` 胜 / ``False`` 负 / ``None`` 判不出来。
       渲染时 ``None`` 要写成「胜负未知」而不是「负」；统计时也要把它
       从胜率分母里剔除（见 :func:`summarize_matches`）。
    """
    return match_result(match)


def result_text(match: dict) -> str:
    """胜负的**三态文字**：``胜`` / ``负`` / ``胜负未知``。

    所有面向用户与模型的逐场渲染都走这里，避免出现「胜 / 负」二选一却把
    未知场次也说成负。**不要加 ✅❌ 之类的 emoji**：模型会把它和相邻文字
    脱钩，从而把「胜」读成负（真实故障就是这么来的）。
    """
    win = match_result(match)
    if win is True:
        return "胜"
    if win is False:
        return "负"
    return "胜负未知"


def mode_text(match: dict) -> str:
    """拼出 ``All Pick · Ranked`` 这样的模式描述。"""
    mode = GAME_MODES.get(match.get("game_mode"), f"模式{match.get('game_mode')}")
    lobby = LOBBY_TYPES.get(match.get("lobby_type"))
    if lobby and lobby not in ("Normal", "Invalid", "Practice"):
        return f"{mode} · {lobby}"
    return mode


def rank_text(rank_tier: Any) -> str:
    """rank_tier 数值 → ``冠绝一世 Immortal`` 之类的段位描述。"""
    try:
        tier = int(rank_tier)
    except (TypeError, ValueError):
        return "无段位"
    if tier <= 0:
        return "无段位（未定级 / 未公开）"
    medal, stars = divmod(tier, 10)
    if medal >= len(RANK_MEDALS):
        medal = len(RANK_MEDALS) - 1
    name = RANK_MEDALS[medal]
    return f"{name} {stars}★" if stars else name


#: 同一档段位在别处的中文叫法（**只用于提示词里说明口径，不影响渲染**）。
#:
#: 为什么需要这一层：模型的记忆对这套中文名非常乱，会直接否认真实存在的段位。
#: 实测（qwen3.7-flash，2026-09-30）：用户拿着本插件渲染的「执政官 2★」问
#: 「dota 里有这个段位吗」，模型答「根本没有执政官这个段位，那是 Captain's Mode
#: 模式名；天梯只有 1★~4★」，被追问后又现编了一整套**不存在的**体系
#: （「学徒 1-3 星 / 信士 / 侍僧 / 百夫长 … 共 24 星」）。
#: 而当时它自己的上一句就在上下文里 —— 它宁可信自己的先验，也不认自己刚说的话。
#:
#: 所以口径必须由插件下发，并且要写清「同一档的不同名字指同一个东西、都真实存在」，
#: 否则用户换个叫法问一次，它又答错一次。
#:
#: **命名口径（2026-09-30 用户确认）**：主名称用国服官方译名那一套（见
#: :data:`RANK_MEDALS`），早期译名——守卫 / 十字军 / 执政官 / 神圣 / 不朽——
#: 降为别名。两套名字都认（用户嘴里可能还是旧叫法），但**报告里渲染出来的、
#: 模型在正文里看到的**只有主名称那一套。
RANK_MEDAL_ALIASES: dict[str, tuple[str, ...]] = {
    "卫士 Guardian": ("守卫",),
    "中军 Crusader": ("十字军",),
    "统帅 Archon": ("执政官",),
    "超凡入圣 Divine": ("神圣",),
    "冠绝一世 Immortal": ("不朽",),
}


def rank_guide_text() -> str:
    """段位口径说明（下发给模型，防止它拿自己的记忆否认真段位）。

    从 :data:`RANK_MEDALS` 生成，**不另写一份** —— 段位表只有一个事实来源，
    加档 / 改名时这句自动跟着变。
    """
    parts: list[str] = []
    for name in RANK_MEDALS[1:]:
        alias = RANK_MEDAL_ALIASES.get(name)
        parts.append(f"{name}（也叫 {('/'.join(alias))}）" if alias else name)
    return (
        "Dota2 天梯段位 = 8 档奖章，每档 1★~5★（最高档没有星，只有区服排名）："
        + " / ".join(parts)
        + "。写法形如「统帅 2★」= Archon II，本插件报告用的就是这个口径。"
        "**同一档在不同资料里中文叫法不同，它们是同一个段位、都真实存在** ——"
        "用户问「有没有某某段位」时先在表里找，找得到就是有；"
        "不要因为这个名字你没见过就说「没有这回事」。"
    )


def is_valid_game(match: dict, min_duration: int = 600) -> bool:
    """过滤掉明显无效的对局（秒退、自定义、时长过短）。"""
    try:
        if int(match.get("duration") or 0) < min_duration:
            return False
    except (TypeError, ValueError):
        return False
    return int(match.get("lobby_type") or 0) != -1


def is_event_mode(match: dict) -> bool:
    """是否是活动模式（``game_mode=19``）。见 :data:`EVENT_GAME_MODE`。

    数据源给的 ``game_mode`` 可能是 ``int``、字符串，也可能字段不存在。
    取不到时**不**判为活动模式 —— 宁可把一局活动模式当成常规局多分析一次，
    也不要把正常比赛当成活动模式、只发一句胜负了事。
    """
    try:
        return int(match.get("game_mode")) == EVENT_GAME_MODE  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False


def event_watch_text(
    match: dict,
    focus_account_ids: int | list[int] | tuple[int, ...] | None = None,
    focus_names: dict[int, str] | None = None,
) -> str:
    """活动模式的监听播报：**只说胜负**。

    刻意不出现的东西，每一样都是用户的要求（2026-12-03）：

    * **比赛编号** —— 有了它，用户一句「分析一下这场」就会把活动模式的录像
      喂进复盘链路，出来的还是胡话；
    * **K/D/A、比分、时长** —— 活动模式的经济与战斗节奏和常规局没有可比性，
      报数字只会招来「那这局算不算」这类没有答案的追问；
    * **任何分析** —— 这条推送完全不经过模型。

    第一行给胜负（多位焦点玩家逐个列），后面只留开赛时间与一句说明。
    """
    focus_ids = normalize_focus_ids(focus_account_ids)
    by_account = {
        int(p["account_id"]): p
        for p in (match.get("players") or [])
        if isinstance(p, dict) and p.get("account_id")
    }
    results: list[str] = []
    for focus_id in focus_ids:
        player = by_account.get(int(focus_id))
        if player is None:
            continue
        display = (
            (focus_names or {}).get(int(focus_id))
            or player.get("name")
            or player.get("personaname")
            or f"账号{focus_id}"
        )
        # ``result_text`` 吃的是「该玩家视角的一行」，判定要靠 ``radiant_win``。
        # 真实数据里选手行不带这个字段（它是整场的），这里补进去 —— 否则
        # 三位一体的三级判定第一关就过不去，全被写成「胜负未知」。
        probe = dict(player)
        probe.setdefault("radiant_win", match.get("radiant_win"))
        results.append(f"{display} {result_text(probe)}")
    if not results:
        radiant_win = match.get("radiant_win")
        results.append(
            "天辉阵营获胜"
            if radiant_win is True
            else ("夜魇阵营获胜" if radiant_win is False else "胜负未知")
        )

    ago = fmt_ago(match.get("start_time"))
    when = fmt_timestamp(match.get("start_time"))
    lines = [
        "🎉 活动模式 · " + "、".join(results),
        f"{when}（{ago}）" if ago else when,
        "这局是 Dota2 的活动模式，玩法与常规对局不同，不做战绩分析。",
    ]
    return "\n".join(lines)


# ----------------------------------------------------------------------
# 比赛列表
# ----------------------------------------------------------------------
def format_match_list(
    player_name: str,
    account_id: int,
    matches: list[dict],
    heroes: dict[int, dict],
    title: str | None = None,
) -> str:
    """把比赛列表整理成一条可读的战绩文本。"""
    if not matches:
        return f"没有查询到 {player_name} 的比赛记录。"

    wins = 0
    losses = 0
    unknown = 0
    lines: list[str] = []
    for index, match in enumerate(matches, start=1):
        flag = result_text(match)
        if flag == "胜":
            wins += 1
        elif flag == "负":
            losses += 1
        else:
            unknown += 1
        # 每一行都自带主语（「该玩家胜」而不是「✅胜」）：模型有过把 emoji 与
        # 相邻文字读脱钩、进而把胜负讲反的真实故障，主语写进行内最不易误读。
        flag = f"该玩家{flag}"
        kills = match.get("kills", 0) or 0
        deaths = match.get("deaths", 0) or 0
        assists = match.get("assists", 0) or 0
        kda = (kills + assists) / max(1, deaths)
        lines.append(
            f"{index:>2}. {time.strftime('%m-%d %H:%M', time.localtime(int(match.get('start_time') or 0)))} "
            f"{flag} · {hname(heroes, match.get('hero_id'))} · KDA {kills}/{deaths}/{assists} ({kda:.2f}) "
            f"· GPM {match.get('gold_per_min') or '-'} · 补刀 {match.get('last_hits') or '-'} "
            f"· 时长 {fmt_duration(match.get('duration'))} · {mode_text(match)} "
            f"· ID {match.get('match_id')}"
        )

    total = len(matches)
    head = title or f"{player_name} 的最近 {total} 场比赛"
    decided = wins + losses
    summary = f"{wins} 胜 {losses} 负"
    if unknown:
        summary += f"（另有 {unknown} 场胜负未知，不计入胜率）"
    if decided:
        summary += f" · 胜率 {wins / decided * 100:.1f}%（按 {decided} 场可判定场次计算）"
    else:
        summary += " · 胜率不可计算"
    note = (
        "（每行开头的「该玩家胜 / 该玩家负」是**这名玩家**这一场的胜负，"
        "不是天辉或夜魇的胜负；请直接引用，不要根据 KDA、补刀或经济反推输赢。）"
    )
    return f"{head}\n账号 ID {account_id} · {summary}\n{note}\n\n" + "\n".join(lines)


def summarize_matches(matches: list[dict], economy_samples: int | None = None) -> dict[str, Any]:
    """统计一组比赛的关键指标。

    Args:
        matches: 比赛列表。
        economy_samples: 其中带经济类字段（GPM 等）的场次数。不传则自动统计。
    """
    valid = [m for m in matches if isinstance(m, dict)]
    result: dict[str, Any] = {"games": len(valid)}
    if not valid:
        return result

    # 胜负三态：胜 / 负 / 判不出来。**判不出来既不是负也不能进胜率分母** ——
    # 把未知当败会让胜率被系统性低估，还会和「逐场明细里的胜负」对不上。
    results = [match_result(m) for m in valid]
    wins = sum(1 for r in results if r is True)
    losses = sum(1 for r in results if r is False)
    decided = wins + losses
    result["wins"] = wins
    result["losses"] = losses
    result["unknown"] = len(valid) - decided
    result["decided"] = decided
    result["winrate"] = wins / decided * 100 if decided else 0.0

    def _winrate(rows: list[dict]) -> float:
        """一段场次的胜率（分母只用**判得出胜负**的场次）。"""
        flags = [match_result(m) for m in rows]
        known = [f for f in flags if f is not None]
        return sum(1 for f in known if f) / len(known) * 100 if known else 0.0

    def _nums(key: str) -> list[float]:
        nums: list[float] = []
        for match in valid:
            value = match.get(key)
            if value is None:
                continue
            try:
                nums.append(float(value))
            except (TypeError, ValueError):
                continue
        return nums

    def _avg(key: str) -> float:
        nums = _nums(key)
        return sum(nums) / len(nums) if nums else 0.0

    # 经济类字段只有 recentMatches 接口才提供，实际样本数可能小于总场次
    detected = len(_nums("gold_per_min"))
    result["economy_samples"] = (
        int(economy_samples) if economy_samples is not None else detected
    )

    result["avg_kills"] = _avg("kills")
    result["avg_deaths"] = _avg("deaths")
    result["avg_assists"] = _avg("assists")
    result["avg_gpm"] = _avg("gold_per_min")
    result["avg_xpm"] = _avg("xp_per_min")
    result["avg_last_hits"] = _avg("last_hits")
    result["avg_denies"] = _avg("denies")
    result["avg_hero_damage"] = _avg("hero_damage")
    result["avg_tower_damage"] = _avg("tower_damage")
    result["avg_hero_healing"] = _avg("hero_healing")
    result["avg_duration"] = _avg("duration")
    result["avg_kda"] = (result["avg_kills"] + result["avg_assists"]) / max(
        1.0, result["avg_deaths"]
    )
    # 场均击杀参与度（K+A 占全队击杀的比例，粗略衡量参团程度）
    kp_values: list[float] = []
    for match in valid:
        team_kills = match.get("_team_kills")
        if not team_kills:
            continue
        try:
            kp_values.append(
                ((match.get("kills") or 0) + (match.get("assists") or 0))
                / float(team_kills)
                * 100
            )
        except (TypeError, ValueError):
            continue
    result["avg_kill_participation"] = (
        sum(kp_values) / len(kp_values) if kp_values else 0.0
    )
    result["kp_samples"] = len(kp_values)

    # 胜负走势：从最近一场往前看（遇到判不出来的场次就停，不猜）
    streak_kind = None
    streak_len = 0
    for match in valid:
        win = match_result(match)
        if win is None:
            break
        if streak_kind is None:
            streak_kind, streak_len = win, 1
        elif streak_kind == win:
            streak_len += 1
        else:
            break
    result["streak"] = (streak_kind, streak_len)

    # 最近 10 场胜率
    recent10 = valid[:10]
    result["recent10_winrate"] = _winrate(recent10)
    # 前后半段胜率对比，用于判断状态趋势
    half = max(1, len(valid) // 2)
    result["half_winrate_newer"] = _winrate(valid[:half])
    result["half_winrate_older"] = _winrate(valid[half:]) if valid[half:] else 0.0

    # 分路倾向
    lane_counter: Counter = Counter()
    for match in valid:
        role = match.get("lane_role")
        if role:
            lane_counter[int(role)] += 1
    result["lanes"] = lane_counter
    result["roaming_games"] = sum(1 for m in valid if m.get("is_roaming"))

    # 英雄池（每个英雄的胜率分母同样只算**判得出胜负**的场次）
    hero_counter: Counter = Counter()
    hero_wins: Counter = Counter()
    hero_decided: Counter = Counter()
    for match in valid:
        hid = match.get("hero_id")
        if not hid:
            continue
        hid = int(hid)
        hero_counter[hid] += 1
        win = match_result(match)
        if win is None:
            continue
        hero_decided[hid] += 1
        if win:
            hero_wins[hid] += 1
    result["hero_counter"] = hero_counter
    result["hero_wins"] = hero_wins
    result["hero_decided"] = hero_decided

    # 组队情况（是否单排）
    party: Counter[int] = Counter()
    for match in valid:
        size = match.get("party_size")
        if size is None:
            size = 1
        party[int(size)] += 1
    result["party"] = party
    return result


def format_summary_block(
    summary: dict[str, Any], heroes: dict[int, dict]
) -> str:
    """把 summarize_matches 的结果整理成文本块（供大模型阅读）。"""
    if not summary.get("games"):
        return "（没有可用于统计的比赛）"

    streak_kind, streak_len = summary.get("streak", (None, 0))
    streak_text = (
        ("连胜" if streak_kind else "连败") + f" {streak_len} 场"
        if streak_kind is not None and streak_len
        else "无"
    )

    lanes = summary.get("lanes") or Counter()
    lane_text = (
        "、".join(
            f"{LANE_ROLES.get(int(role), f'位置{role}')} {count} 场"
            for role, count in lanes.most_common()
        )
        or "未知"
    )

    hero_counter: Counter = summary.get("hero_counter") or Counter()
    hero_wins: Counter = summary.get("hero_wins") or Counter()
    hero_decided: Counter = summary.get("hero_decided") or Counter()

    def _hero_rate(hid: int) -> str:
        """该英雄的胜率；分母只用判得出胜负的场次，一场都判不出就给 "-"。"""
        decided = hero_decided.get(hid, 0)
        if not decided:
            return "-"
        return f"{hero_wins.get(hid, 0) / decided * 100:.0f}%"

    hero_text = (
        "、".join(
            f"{hname(heroes, hid)} {count}场(胜率{_hero_rate(hid)})"
            for hid, count in hero_counter.most_common(6)
        )
        or "无"
    )

    party: Counter = summary.get("party") or Counter()
    solo = party.get(1, 0)
    party_text = f"单排 {solo} 场 / 组队 {summary['games'] - solo} 场"

    economy_samples = summary.get("economy_samples", 0)
    economy_note = (
        f"（经济与分路类数据仅 {economy_samples}/{summary['games']} 场可用，"
        f"来自 OpenDota recentMatches 接口，最多 20 场）"
        if 0 < economy_samples < summary["games"]
        else ""
    )

    kp_line = ""
    if summary.get("kp_samples"):
        kp_line = (
            f"场均击杀参与率: {summary.get('avg_kill_participation', 0):.1f}%"
            f"（样本 {summary.get('kp_samples', 0)} 场）\n"
        )

    unknown = int(summary.get("unknown", 0) or 0)
    unknown_note = f"，另有 {unknown} 场胜负未知（未计入胜率）" if unknown else ""
    return (
        "说明: 本块的「胜 / 负」都是**该玩家**的胜负，直接引用即可；"
        "不要根据 KDA、GPM、补刀或经济反推输赢。\n"
        f"样本场次: {summary['games']} 场（{summary.get('wins', 0)} 胜 "
        f"{summary.get('losses', 0)} 负{unknown_note}，胜率 {summary.get('winrate', 0):.1f}%）\n"
        f"最近 10 场胜率: {summary.get('recent10_winrate', 0):.1f}%\n"
        f"状态趋势: 后一半场次胜率 {summary.get('half_winrate_newer', 0):.1f}% "
        f"vs 前一半 {summary.get('half_winrate_older', 0):.1f}%\n"
        f"当前连续战绩: {streak_text}\n"
        f"场均 K/D/A: {summary.get('avg_kills', 0):.1f} / {summary.get('avg_deaths', 0):.1f} "
        f"/ {summary.get('avg_assists', 0):.1f}（KDA {summary.get('avg_kda', 0):.2f}）\n"
        f"{kp_line}"
        f"场均 GPM/XPM: {summary.get('avg_gpm', 0):.0f} / {summary.get('avg_xpm', 0):.0f}{economy_note}\n"
        f"场均补刀/反补: {summary.get('avg_last_hits', 0):.0f} / {summary.get('avg_denies', 0):.0f}\n"
        f"场均英雄伤害/建筑伤害/治疗: {summary.get('avg_hero_damage', 0):.0f} / "
        f"{summary.get('avg_tower_damage', 0):.0f} / {summary.get('avg_hero_healing', 0):.0f}\n"
        f"场均时长: {fmt_duration(summary.get('avg_duration', 0))}\n"
        f"分路分布: {lane_text}\n"
        f"游走对局: {summary.get('roaming_games', 0)} 场\n"
        f"英雄池: {hero_text}\n"
        f"组队情况: {party_text}"
    )


# ----------------------------------------------------------------------
# 单场比赛
# ----------------------------------------------------------------------
def _describe_objective(objective: dict) -> str:
    """把一条 objectives 记录翻译成中文描述。"""
    obj_type = str(objective.get("type") or "")
    when = fmt_clock(objective.get("time"))
    team = objective.get("team")

    if obj_type == "building_kill":
        key = str(objective.get("key") or "")
        # npc_dota_badguys_tower1_mid → 夜魇（Dire）建筑被摧毁
        if "badguys" in key:
            side, target = "天辉", "夜魇"
        elif "goodguys" in key:
            side, target = "夜魇", "天辉"
        else:
            side, target = "未知方", "未知方"
        building = str(objective.get("building") or "")
        if not building:
            # OpenDota 侧没有 building 字段，只能从 key 里认；STRATZ 侧
            # （dota_stratz_events.build_objectives）会直接把中文名填进来，
            # 因为它的 towerDeaths 只有 npcId，没有 ``tower1_mid`` 这种 key。
            building = "建筑"
            for token, name in BUILDING_HINTS:
                if token in key:
                    building = name
                    break
        lane = ""
        for token, name in LANE_HINTS:
            if key.endswith(token):
                lane = name
                break
        return f"{when} [{side}] 摧毁 {target} 的{lane}{building}"

    if obj_type in OBJECTIVE_HINTS:
        text = OBJECTIVE_HINTS[obj_type]
        # 部分事件只有 player_slot，需要反推阵营
        if team not in (2, 3):
            slot = objective.get("player_slot")
            if slot is not None:
                team = 2 if is_radiant(slot) else 3
        if team in (2, 3):
            side = "天辉" if team == 2 else "夜魇"
            return f"{when} [{side}] {text}"
        return f"{when} {text}"

    return f"{when} {obj_type}"


def summarize_objectives(objectives: list[dict]) -> list[str]:
    """整理关键事件时间轴。"""
    rows: list[str] = []
    for objective in objectives or []:
        if not isinstance(objective, dict):
            continue
        obj_type = str(objective.get("type") or "")
        if obj_type in (
            "CHAT_MESSAGE_COURIER_LOST",
            "CHAT_MESSAGE_GLYPH_USED",
            "CHAT_MESSAGE_MINIBOSS_KILL",
        ):
            # 信使与符文类事件过多，只在后面单独统计
            continue
        rows.append(_describe_objective(objective))
    return rows


def summarize_gold_advance(match: dict, step_minutes: int = 3) -> list[str]:
    """把 radiant_gold_adv 采样成可读的经济走势。"""
    adv = match.get("radiant_gold_adv")
    if not isinstance(adv, list) or not adv:
        return []
    rows: list[str] = []
    for minute in range(0, len(adv), step_minutes):
        value = adv[minute]
        try:
            num = float(value)
        except (TypeError, ValueError):
            continue
        rows.append(f"{minute}m {num / 1000:+.1f}k")
    # 补上最后一分钟
    try:
        last = float(adv[-1])
        rows.append(f"{len(adv) - 1}m {last / 1000:+.1f}k")
    except (TypeError, ValueError):
        pass
    return rows


def peak_gold_advance(match: dict) -> tuple[float, int]:
    """返回 ``(最大经济领先绝对值, 出现分钟)``。"""
    adv = match.get("radiant_gold_adv")
    if not isinstance(adv, list) or not adv:
        return 0.0, 0
    best_value = 0.0
    best_minute = 0
    for minute, value in enumerate(adv):
        try:
            num = float(value)
        except (TypeError, ValueError):
            continue
        if abs(num) > abs(best_value):
            best_value, best_minute = num, minute
    return best_value, best_minute


def gold_adv_metrics(match: dict) -> dict[str, Any] | None:
    """从 ``radiant_gold_adv`` 自行推导局势波动指标（口径明确、不依赖 OpenDota 语义模糊的字段）。

    返回 ``{"lead_changes", "winner_behind", "final_margin", "radiant_win"}``；
    数据缺失时返回 ``None``。
    """
    adv = match.get("radiant_gold_adv")
    if not isinstance(adv, list) or not adv:
        return None
    series: list[float] = []
    for value in adv:
        try:
            series.append(float(value))
        except (TypeError, ValueError):
            return None
    if not series:
        return None
    radiant_win = bool(match.get("radiant_win"))

    # 领先易手：过滤掉平局段后统计符号变化次数
    signs = [1 if v > 0 else (-1 if v < 0 else 0) for v in series]
    lead_changes = 0
    last = 0
    for sign in signs:
        if sign == 0:
            continue
        if last and sign != last:
            lead_changes += 1
        last = sign

    # 最终胜方曾经落后的最大幅度（翻盘深度）
    winner_behind = 0.0
    if radiant_win:
        winner_behind = abs(min(series)) if min(series) < 0 else 0.0
    else:
        winner_behind = max(series) if max(series) > 0 else 0.0

    return {
        "lead_changes": lead_changes,
        "winner_behind": winner_behind,
        "final_margin": series[-1],
        "radiant_win": radiant_win,
    }


#: 团战里值得单独点名的**技能**片段（小写匹配技能内部名）。
#:
#: 这是筛子不是白名单：只用来从「这波团所有人放的所有技能」里挑出控制、
#: 切入、保命这几类，纯输出小技能不占篇幅。漏判的代价是少提一句，
#: 误判的代价是多占一行 prompt —— 所以宁可宽一点。
#:
#: 为什么不做「技能类型」的精确判断：OpenDota 只给技能内部名，没有
#: is_control / is_ultimate 标注；STRATZ 的常量表也没有可靠字段。
#: 与其维护一张 120 个英雄的表，不如按名字筛，剩下的交给模型判断。
#:
#: ⚠️ 关键词按**子串**匹配，所以要避开英雄名前缀：``doom`` 会把
#: ``doom_bringer_devour`` / ``doom_bringer_scorched_earth`` 一起捞进来，
#: 写成 ``_doom`` 才只命中大招 ``doom_bringer_doom``。
FIGHT_KEY_ABILITY_HINTS: tuple[str, ...] = (
    # 硬控 / 沉默 / 减速类
    "stun", "impale", "hex", "root", "silence", "sleep", "fear", "leash",
    "cyclone", "chronosphere", "black_hole", "ravage", "echo_slam",
    "fiends_grip", "reverse_polarity", "vacuum", "hook", "arrow", "net",
    "entangle", "shackle", "nightmare", "dream_coil", "deafening_blast",
    "ice_path", "frostbite", "cold_feet", "berserkers_call", "_doom",
    "culling_blade", "finger_of_death", "laguna_blade", "reaper_scythe",
    "sonic_wave", "nether_blast", "soul_assumption", "last_word",
    "static_storm", "tornado", "emp", "global_silence", "shrapnel",
    # 切入 / 逃生 / 拉扯
    "blink", "leap", "charge", "skewer", "shukuchi", "scurry", "pounce",
    "burrowstrike", "waveform", "ball_lightning", "relocate", "sprout",
)

#: 团战里值得点名的**主动道具**（先手 / 保命 / 视野）。
FIGHT_KEY_ITEM_HINTS: tuple[str, ...] = (
    "blink", "black_king_bar", "bkb", "cyclone", "manta", "ghost", "lotus",
    "glimmer", "force_staff", "hurricane_pike", "pipe", "crimson_guard",
    "guardian_greaves", "mekansm", "solar_crest", "sheepstick", "orchid",
    "bloodthorn", "nullifier", "atos", "diffusal", "heavens_halberd",
    "smoke_of_deceit", "dust", "ward_dispenser", "gem", "refresher",
    "aeon_disk", "satanic",
)

#: 团战附近算「相关视野」的最大距离（地图网格，整张图约 0~255）。
FIGHT_VISION_RADIUS = 45

#: 视野窗口：团战开打前多少秒开始算（团战本身通常几十秒）。
FIGHT_VISION_WINDOW = 30


def _matches_hint(name: Any, hints: tuple[str, ...]) -> bool:
    """技能/道具内部名是否命中关键词表；空表视为「全部命中」。"""
    if not hints:
        return True
    raw = str(name or "").lower()
    return bool(raw) and any(h in raw for h in hints)


def _key_uses(data: Any, hints: tuple[str, ...], limit: int) -> list[tuple[str, int]]:
    """``{技能/道具名: 次数}`` → 命中关键词的前 ``limit`` 项（次数降序）。

    只保留次数为正的项：``ability_uses`` 里偶尔会出现 0 次占位，
    列出来会让模型误以为「他试过但没放出来」。
    """
    if not isinstance(data, dict):
        return []
    rows: list[tuple[str, int]] = []
    for key, value in data.items():
        if not _matches_hint(key, hints):
            continue
        count = _as_int(value)
        if not count:
            continue
        rows.append((ability_label(key), count))
    rows.sort(key=lambda item: (-item[1], item[0]))
    return rows[:limit]


def _fight_center(fight: dict) -> tuple[float, float] | None:
    """用本波团所有阵亡坐标的均值当「交战中心」。

    ``deaths_pos`` 的形状是 ``{x: {y: 次数}}``（两层嵌套），偶尔也会有
    ``{x: y}`` 的扁平写法，两种都兼容。一个都没死（团战只消耗没死人）时
    返回 ``None``，此时退化到用眼位坐标本身，不做距离过滤。
    """
    xs: list[float] = []
    ys: list[float] = []
    for entry in fight.get("players") or []:
        if not isinstance(entry, dict):
            continue
        pos = entry.get("deaths_pos")
        if not isinstance(pos, dict):
            continue
        for raw_x, inner in pos.items():
            try:
                x = float(raw_x)
            except (TypeError, ValueError):
                continue
            if isinstance(inner, dict):
                for raw_y, count in inner.items():
                    try:
                        y = float(raw_y)
                    except (TypeError, ValueError):
                        continue
                    times = max(1, _as_int(count) or 1)
                    xs.extend([x] * times)
                    ys.extend([y] * times)
            else:
                try:
                    y = float(inner)
                except (TypeError, ValueError):
                    continue
                xs.append(x)
                ys.append(y)
    if not xs:
        return None
    return (sum(xs) / len(xs), sum(ys) / len(ys))


def _map_zone(x: float, y: float) -> str:
    """把地图坐标粗分成「天辉侧 / 夜魇侧 / 地图中部」。

    Dota 的网格坐标约 0~255：天辉基地在左下（约 60,60），夜魇在右上
    （约 195,195）。**按到两个基地的距离分**，比按 ``x + y`` 阈值稳 ——
    实测中路团战的死亡点 ``x + y`` 落在 218~328 之间，用阈值划分会把
    几乎全部团战都判成「中部」，这个字段就白给了。

    阈值 85 是「基地周围一片」的量级：再大就把河道也吞进去，再小则
    连高地团都判不出来。**只用来给模型一个方位感**，不是精确区域名。
    """
    radiant = ((x - 60) ** 2 + (y - 60) ** 2) ** 0.5
    dire = ((x - 195) ** 2 + (y - 195) ** 2) ** 0.5
    if radiant <= 85 and radiant < dire:
        return "天辉侧"
    if dire <= 85 and dire < radiant:
        return "夜魇侧"
    return "地图中部"


def _clustered_fight_events(
    fight: dict, heroes: dict[int, dict], *, limit: int = 8
) -> list[str]:
    """STRATZ 事件聚类团战的「逐次阵亡」明细。

    这是 OpenDota 的 ``teamfights`` 完全给不了的：它只有聚合后的伤害与死亡
    摘要，而 STRATZ 的每条死亡事件都带引擎判定 —— 买活死（``isDieBack``）、
    被秒（``isBurst``，进战 2 秒内暴毙）、临死想传送（``isAttemptTpOut``）。

    **只留稀有标签**。实测 113 条死亡事件里，``isEngagedOnDeath`` 占 42%、
    ``isWardWalkThrough`` 出现得更多 —— 这类「团战里被围着打死」本来就是常态，
    写出来只会把真正稀有的买活死/被秒淹没。``isWardWalkThrough`` 尤其不能
    翻成「踩眼位」：STRATZ 这个字段的名字是「死亡时途经眼位视野」，
    照字面写成「踩眼位阵亡」会被读成「他主动送」。
    """
    events = fight.get("_events")
    if not isinstance(events, list):
        return []
    rows: list[str] = []
    shown = 0
    for event in events:
        if not isinstance(event, dict):
            continue
        tags: list[str] = []
        if event.get("is_die_back"):
            tags.append("买活死")
        if event.get("is_burst"):
            tags.append("被秒")
        if event.get("is_tp_attempt"):
            tags.append("临死想TP")
        killer_id = _as_int(event.get("killer_hero"))
        victim_id = _as_int(event.get("victim_hero"))
        if not tags:
            # 没有稀有标签的阵亡不占篇幅：团战一段里「谁死了」上面那行
            # 「阵亡: 天辉 xxx」已经写全了。
            continue
        victim = hname(heroes, victim_id) if victim_id else "未知单位"
        killer = hname(heroes, killer_id) if killer_id else ""
        text = f"{fmt_clock(event.get('time'))} "
        text += f"{killer} 击杀 {victim}" if killer else f"{victim} 阵亡"
        text += f"（{'、'.join(tags)}）"
        rows.append(text)
        shown += 1
        if shown >= limit:
            break
    return rows


def _fight_actions(
    fight: dict,
    ordered_players: list[dict],
    heroes: dict[int, dict],
    focus_set: set[int],
    *,
    limit: int = 5,
) -> list[str]:
    """这波团里值得点名的技能 / 道具。

    **焦点玩家全给**（技能 3 项 + 道具 2 项，不筛），因为复盘的重点就是他
    做了什么；**其他人只给命中控制/切入/保命关键词的**（技能 2 项、道具 1 项），
    否则十个人各列五个技能会把数据块刷爆，重点反而被淹掉。

    输出形如 ``天辉 Hoodwink: bushwhack×3、scurry×2、道具·famango×1``。
    道具带 ``道具·`` 前缀，是因为 ``ability_uses`` 里也可能出现物品名，
    不区分的话模型会把「用了魔棒」当成「放了个技能」。
    """
    focus_rows: list[str] = []
    other_rows: list[tuple[int, str]] = []

    for slot, entry in enumerate(fight.get("players") or []):
        if not isinstance(entry, dict):
            continue
        owner = ordered_players[slot] if slot < len(ordered_players) else {}
        hero = hname(heroes, owner.get("hero_id")) if owner else ""
        if not hero:
            continue
        side = "天辉" if slot < 5 else "夜魇"
        account = _as_int(owner.get("account_id")) or 0
        is_focus = account in focus_set

        abilities = _key_uses(
            entry.get("ability_uses"),
            () if is_focus else FIGHT_KEY_ABILITY_HINTS,
            3 if is_focus else 2,
        )
        items = _key_uses(
            entry.get("item_uses"),
            () if is_focus else FIGHT_KEY_ITEM_HINTS,
            2 if is_focus else 1,
        )
        if not abilities and not items:
            continue

        bits = [f"{label}×{count}" for label, count in abilities]
        bits += [f"道具·{label}×{count}" for label, count in items]
        text = f"{side} {hero}: " + "、".join(bits)

        if is_focus:
            focus_rows.append(text)
        else:
            weight = sum(count for _, count in abilities + items)
            other_rows.append((weight, text))

    other_rows.sort(key=lambda item: (-item[0], item[1]))
    ordered = focus_rows + [text for _, text in other_rows]
    return ordered[:limit]


def _vision_notes(
    players: list[dict],
    start: int,
    end: int,
    heroes: dict[int, dict],
    center: tuple[float, float] | None,
    *,
    window: int = FIGHT_VISION_WINDOW,
    limit: int = 5,
) -> list[str]:
    """团战窗口内（开打前 ``window`` 秒 ~ 团战结束）的插眼 / 排眼动作。

    为什么这个有用：``obs_log`` / ``sen_log`` 带**时间 + 坐标**，
    ``obs_left_log`` / ``sen_left_log`` 带**是谁排的**（``attackername``）。
    按团战窗口一切，就能看出「这波团开打前一分钟，有没有人提前做视野 /
    对面有没有把眼排掉」—— 这是伤害数字完全体现不出来的信息。

    只保留团战附近的动作（``FIGHT_VISION_RADIUS`` 以内）：否则一场比赛里
    全图插眼都会挤进每一波团，反而淹没重点。拿不到中心点时不做距离过滤。
    """
    rows: list[tuple[int, str]] = []
    for player in players:
        if not isinstance(player, dict):
            continue
        hero = hname(heroes, player.get("hero_id"))
        for key, kind, removed in (
            ("obs_log", "真眼", False),
            ("sen_log", "假眼", False),
            ("obs_left_log", "真眼", True),
            ("sen_left_log", "假眼", True),
        ):
            for event in player.get(key) or []:
                if not isinstance(event, dict):
                    continue
                when = _as_int(event.get("time"))
                if when is None or not (start - window <= when <= end):
                    continue
                x = event.get("x")
                y = event.get("y")
                distance = None
                if center and x is not None and y is not None:
                    try:
                        distance = (
                            (float(x) - center[0]) ** 2
                            + (float(y) - center[1]) ** 2
                        ) ** 0.5
                    except (TypeError, ValueError):
                        distance = None
                    if distance is not None and distance > FIGHT_VISION_RADIUS:
                        continue
                offset = when - start
                clock = "开打前 %ds" % abs(offset) if offset < 0 else "开打后 %ds" % offset
                if removed:
                    killer = hname_by_npc(heroes, event.get("attackername"))
                    # attackername 常常就是插眼者自己（眼自然到期 / 自己收掉），
                    # 写「被自己排掉」会显得荒谬，这种情况只报「消失」。
                    if killer and killer != hero:
                        note = f"{clock} {hero} 的{kind}被 {killer} 排掉"
                    else:
                        note = f"{clock} {hero} 的{kind}到期消失"
                else:
                    note = f"{clock} {hero} 插{kind}"
                if distance is not None:
                    note += f"（距交战 {distance:.0f} 格）"
                rows.append((when, note))
    # 按**时间**排序，不是按字符串：否则「开打后」会排在「开打前」前面。
    rows.sort(key=lambda item: (item[0], item[1]))
    return [text for _, text in rows[:limit]]


def summarize_teamfights(
    teamfights: list[dict],
    limit: int = 12,
    *,
    heroes: dict[int, dict] | None = None,
    players: list[dict] | None = None,
    focus_ids: list[int] | None = None,
    focus_names: dict[int, str] | None = None,
) -> list[str]:
    """整理团战列表。

    Args:
        heroes: 英雄常量表，用于把 ``killed`` 里的 NPC 名翻成英雄名。
        players: 本场十名玩家，用来建立「团战里的第 N 个位置 → 是哪位玩家」
            的映射（``teamfights[].players`` 按 player_slot 顺序排列）。
        focus_ids: 焦点玩家，会在每次团战里单独列出他们的贡献。
        focus_names: ``{account_id: 昵称}``。

    每场团战输出主行（时间、阵亡人数、双方经济）＋可选的细节：
    「阵亡名单」「焦点玩家贡献」「交战区域」「关键动作」「视野」。

    解析产物里 ``teamfights[].players`` 本来就带 ``damage`` / ``healing`` /
    ``killed`` / ``deaths`` / ``gold_delta`` / ``xp_delta``，还带
    ``ability_uses`` / ``item_uses`` / ``deaths_pos`` —— 早期版本只把前几项
    求和成一条经济数字，把「这波团他放了什么技能、用了什么道具、死在哪」
    这些纯看伤害看不出来的东西全扔了。

    三样新细节的边界（必须让模型知道，见 ``dota_analyzer`` 的口径约束）：

    * ``ability_uses`` 只有**次数**，没有出手顺序、也没有「打中了谁」；
    * 视野来自 ``obs_log`` / ``sen_log`` 的**时间 + 坐标**，按团战窗口
      对齐，只说明「有人在某时某地插/排了眼」，不等于「视野压制」；
    * 交战区域是阵亡坐标的均值，只能给方位感，不是精确落点。
    """
    heroes = heroes or {}
    ordered_players = sorted(
        [p for p in (players or []) if isinstance(p, dict)],
        key=lambda p: int(p.get("player_slot") or 0),
    )
    focus_set = {int(i) for i in (focus_ids or [])}
    names = focus_names or {}

    rows: list[str] = []
    for index, fight in enumerate(teamfights or [], start=1):
        if not isinstance(fight, dict):
            continue
        if index > limit:
            break
        # STRATZ 侧没有服务端聚合的团战段，这里的 ``teamfights`` 是由逐次死亡
        # 事件聚类出来的（见 ``dota_stratz_events.build_teamfights``）。
        # 它的 ``gold_delta`` 是「本段阵亡掉的钱」（负值），与 OpenDota 的
        # 「团战期间净赚」方向相反 —— 所以这一类只报伤亡，绝不写经济差。
        clustered = bool(fight.get("_clustered"))
        start = fmt_clock(fight.get("start"))
        end = fmt_clock(fight.get("end"))
        raw_start = _as_int(fight.get("start"))
        raw_end = _as_int(fight.get("end"))
        deaths = fight.get("deaths", 0)
        fighters = fight.get("players") or []
        radiant_gold = 0
        dire_gold = 0
        radiant_deaths = 0
        dire_deaths = 0
        radiant_dead_names: list[str] = []
        dire_dead_names: list[str] = []
        focus_notes: list[str] = []

        for slot, entry in enumerate(fighters):
            if not isinstance(entry, dict):
                continue
            try:
                delta = int(entry.get("gold_delta") or 0)
            except (TypeError, ValueError):
                delta = 0
            # teamfights.players 按 player_slot 顺序排列（0-4 天辉，128-132 夜魇）
            is_rad = slot < 5
            if is_rad:
                radiant_gold += delta
            else:
                dire_gold += delta

            # 找出这一位是哪名玩家（用于把击杀/阵亡翻译成人名英雄名）
            owner: dict = {}
            if slot < len(ordered_players):
                owner = ordered_players[slot]
            own_label = ""
            if owner:
                hero_name = hname(heroes, owner.get("hero_id"))
                own_label = (
                    f"{names.get(int(owner.get('account_id') or 0)) or owner.get('name') or owner.get('account_id')}·{hero_name}"
                )

            entry_deaths = int(entry.get("deaths") or 0)
            if entry_deaths:
                if is_rad:
                    radiant_deaths += entry_deaths
                    if own_label:
                        radiant_dead_names.append(own_label)
                else:
                    dire_deaths += entry_deaths
                    if own_label:
                        dire_dead_names.append(own_label)

            account_id = int((owner or {}).get("account_id") or 0)
            if account_id and account_id in focus_set:
                bits = [f"{names.get(account_id) or account_id}"]
                kills = entry.get("killed")
                if isinstance(kills, dict) and kills:
                    killed_names = [
                        hname_by_npc(heroes, k)
                        for k in kills
                        if str(k).startswith("npc_dota_hero_")
                    ]
                    if killed_names:
                        bits.append("击杀 " + "、".join(killed_names))
                if entry_deaths:
                    bits.append(f"阵亡 {entry_deaths} 次")
                if not clustered:
                    damage = entry.get("damage")
                    if damage:
                        bits.append(f"打出 {fmt_num(damage)} 伤害")
                    healing = entry.get("healing")
                    if healing:
                        bits.append(f"治疗 {fmt_num(healing)}")
                    bits.append(f"经济 {delta:+d}")
                    try:
                        bits.append(f"经验 {int(entry.get('xp_delta') or 0):+d}")
                    except (TypeError, ValueError):
                        pass
                if entry.get("buybacks"):
                    bits.append("交了买活")
                focus_notes.append("　".join(bits))

        time_note = "（时间轴未经校准）" if fight.get("_time_approximate") else ""
        rows.append(
            f"#{index} {start}-{end}{time_note} 阵亡 {deaths} 人"
            f"（天辉 {radiant_deaths} / 夜魇 {dire_deaths}）· "
            + (
                "由逐次击杀/死亡事件聚类"
                if clustered
                else f"天辉合计经济 {radiant_gold:+d} / 夜魇 {dire_gold:+d}"
            )
        )
        center = _fight_center(fight)
        if center:
            rows.append(
                f"   交战区域: {_map_zone(*center)}"
                f"（阵亡点中心约 {center[0]:.0f},{center[1]:.0f}）"
            )
        if radiant_dead_names or dire_dead_names:
            dead_bits = []
            if radiant_dead_names:
                dead_bits.append("天辉 " + "、".join(radiant_dead_names))
            if dire_dead_names:
                dead_bits.append("夜魇 " + "、".join(dire_dead_names))
            rows.append("   阵亡: " + "；".join(dead_bits))
        for note in focus_notes:
            rows.append(f"   焦点贡献: {note}")
        if clustered:
            detail = _clustered_fight_events(fight, heroes)
            if detail:
                rows.append("   逐次阵亡: " + "；".join(detail))
        actions = _fight_actions(fight, ordered_players, heroes, focus_set)
        if actions:
            rows.append("   关键动作: " + "；".join(actions))
        if raw_start is not None and raw_end is not None:
            vision = _vision_notes(
                ordered_players, raw_start, raw_end, heroes, center
            )
            if vision:
                rows.append("   视野: " + "；".join(vision))
    return rows


# ----------------------------------------------------------------------
# 解析产物的通用渲染工具
# ----------------------------------------------------------------------
#: ``damage`` / ``killed`` 这类字典的键是「单位内部名」，这里把它们收敛成
#: 少量可读类别，避免提示词里出现一长串 ``npc_dota_neutral_xxx``。
def unit_label(heroes: dict[int, dict], key: Any) -> str:
    """把单位内部名翻成可读标签（英雄名 / 小兵 / 野怪 / 建筑）。"""
    raw = str(key or "").strip()
    if not raw or raw.lower() in ("null", "none"):
        return "普攻/未记录来源"
    if raw.startswith("npc_dota_hero_"):
        return hname_by_npc(heroes, raw)
    if raw.startswith("npc_dota_creep_"):
        return "小兵"
    if raw.startswith("npc_dota_neutral_"):
        return "野怪"
    if raw.startswith("npc_dota_badguys_") or raw.startswith("npc_dota_goodguys_"):
        return "建筑"
    if raw.startswith("npc_dota_"):
        return raw[len("npc_dota_"):].replace("_", " ")
    return raw


def ability_label(key: Any) -> str:
    """技能 / 物品内部名 → 可读标签（``ogre_magi_fireblast`` → ``Ogre Magi Fireblast``）。"""
    raw = str(key or "").strip()
    if not raw or raw.lower() in ("null", "none"):
        return "普攻/未记录"
    if raw.startswith("npc_dota_"):
        return raw[len("npc_dota_"):].replace("_", " ")
    return raw.replace("_", " ")


def _breakdown_text(
    data: Any,
    limit: int = 5,
    *,
    labels: dict[int, str] | None = None,
    labeler: Any = None,
    percent: bool = True,
) -> str:
    """把 ``{键: 数值}`` 形状的解析数据渲染成「标签 数值(占比)」。

    解析产物里大量字段都是这个形状（``gold_reasons`` / ``damage`` /
    ``item_uses`` / ``killed`` / ``damage_taken`` …），统一在这里处理：

    * 数值解析失败的项直接跳过（``None`` / 嵌套 dict 等）；
    * 按绝对值倒序取前 ``limit`` 项；
    * 占比按绝对值之和算，这样「死亡损失」这类负值不会把分母搞错。
    """
    if not isinstance(data, dict) or not data:
        return ""
    rows: list[tuple[float, float, str]] = []
    for key, value in data.items():
        if isinstance(value, bool):
            continue
        try:
            num = float(value)
        except (TypeError, ValueError):
            continue
        if num == 0:
            continue
        if labeler is not None:
            label = labeler(key)
        elif labels is not None:
            try:
                label = labels.get(int(key), f"原因{key}")
            except (TypeError, ValueError):
                label = f"原因{key}"
        else:
            label = str(key)
        rows.append((abs(num), num, label))
    if not rows:
        return ""
    total = sum(row[0] for row in rows) or 1.0
    rows.sort(key=lambda item: item[0], reverse=True)
    parts: list[str] = []
    for _, num, label in rows[:limit]:
        if percent:
            parts.append(f"{label} {num:,.0f}({abs(num) / total * 100:.0f}%)")
        else:
            parts.append(f"{label} {num:,.0f}")
    return "、".join(parts)


def summarize_series(values: Any, step: int = 3) -> str:
    """把逐分钟数组采样成 ``0m 0 · 3m 2.1k · …``。

    解析产物动辄 40~60 个采样点，全部塞进提示词性价比极低：采样后既保住
    走势形状，又不会把其它信息淹掉。
    """
    if not isinstance(values, list) or not values:
        return ""
    step = max(1, int(step))
    parts: list[str] = []
    for minute in range(0, len(values), step):
        parts.append(f"{minute}m {fmt_k(values[minute])}")
    last = len(values) - 1
    if last % step:  # 末尾没落在采样点上时补一个，避免丢掉终局值
        parts.append(f"{last}m {fmt_k(values[last])}")
    return " · ".join(parts)


def summarize_player_curve(player: dict, step: int = 3) -> list[str]:
    """逐分钟发育曲线（经济 / 经验 / 补刀 / 反补 / 英雄伤害 / 堆野）。

    只有 OpenDota 的完整解析产物才带这些数组；缺哪条就跳过哪条。
    """
    rows: list[str] = []
    pairs = [
        ("gold_t", "逐分钟累计金钱"),
        ("xp_t", "逐分钟累计经验"),
        ("lh_t", "逐分钟累计补刀"),
        ("dn_t", "逐分钟累计反补"),
        ("net_worth_t", "DEM净资产"),
        ("dem_gold_t", "DEM累计金钱"),
        ("dem_xp_t", "DEM累计经验"),
        ("dem_lh_t", "DEM累计补刀"),
        ("dem_dn_t", "DEM累计反补"),
        ("dem_net_worth_t", "DEM净资产"),
        ("hero_damage_t", "逐分钟累计英雄伤害"),
    ]
    for key, title in pairs:
        text = summarize_series(player.get(key), step)
        if text:
            rows.append(f"{title}: {text}")
    stacked = player.get("camps_stacked_t")
    if isinstance(stacked, list) and any(int(x or 0) for x in stacked if isinstance(x, (int, float))):
        rows.append("逐分钟堆野: " + summarize_series(stacked, step))
    healed = player.get("hero_healing_t")
    if isinstance(healed, list) and any(int(x or 0) for x in healed if isinstance(x, (int, float))):
        rows.append("逐分钟累计治疗: " + summarize_series(healed, step))
    return rows


def apply_dem_purchases(players: list[dict], item_index: ItemIndex) -> None:
    """把本地 DEM 的原始购买事件（``_dem_purchases``：``{time, id}``）翻成
    OpenDota 形状的 ``purchase_log``（``{time, key}``），并补买眼数量。

    为什么要等渲染层来做：PURCHASE 事件的 ``val`` 是物品引擎数字 ID，翻译成
    ``blink`` 这类 key 需要 OpenDota 物品常量表（``ItemIndex``）；常量表为空
    （拉取失败）时保持 ``purchase_log`` 缺失，让缺口清单照实报，不写裸数字。
    """
    for player in players:
        if not isinstance(player, dict) or player.get("purchase_log") is not None:
            continue
        raw = player.get("_dem_purchases")
        if not isinstance(raw, list):
            continue
        log: list[dict[str, Any]] = []
        for row in raw:
            if not isinstance(row, dict):
                continue
            key = item_index.key_of_id(row.get("id"))
            when = _as_int(row.get("time"))
            if key and when is not None:
                log.append({"time": when, "key": key})
        if not log:
            continue
        log.sort(key=lambda e: e["time"])
        player["purchase_log"] = log
        for field, item_key in (
            ("purchase_ward_observer", "ward_observer"),
            ("purchase_ward_sentry", "ward_sentry"),
        ):
            if player.get(field) is None:
                player[field] = sum(1 for row in log if row["key"] == item_key)


def dead_time_text(player: dict) -> str:
    """由 ``life_state`` 推算「阵亡 + 复活等待」时长（占比赛时长比例）。"""
    states = player.get("life_state")
    if not isinstance(states, dict):
        return "-"
    total = 0.0
    dead = 0.0
    found = False
    for key, value in states.items():
        try:
            num = float(value)
            index = int(key)
        except (TypeError, ValueError):
            continue
        total += num
        if index == 2:
            dead = num
            found = True
    if not found or total <= 0:
        return "-"
    return f"{dead:,.0f}s（占总时长 {dead / total * 100:.0f}%）"


def summarize_damage_targets(
    player: dict, heroes: dict[int, dict], limit: int = 4
) -> str:
    """``damage_targets``（技能 → 受害者）汇总成「对谁造成最多英雄伤害」。

    这是判断「谁在对线/团战里针对谁」最直接的证据，比单纯的
    ``hero_damage`` 总量信息量大得多。
    """
    targets = player.get("damage_targets")
    if not isinstance(targets, dict):
        return ""
    total: dict[str, float] = {}
    for victims in targets.values():
        if not isinstance(victims, dict):
            continue
        for victim, value in victims.items():
            name = str(victim)
            if not name.startswith("npc_dota_hero_"):
                continue
            try:
                num = float(value)
            except (TypeError, ValueError):
                continue
            total[name] = total.get(name, 0.0) + num
    if not total:
        return ""
    ordered = sorted(total.items(), key=lambda kv: kv[1], reverse=True)
    return "、".join(
        f"对{hname_by_npc(heroes, name)} {int(value):,}" for name, value in ordered[:limit]
    )


def summarize_wards(player: dict, heroes: dict[int, dict]) -> str:
    """视野：插眼数量 + 时间跨度 + 被敌方清除的数量。

    ``obs_left_log`` / ``sen_left_log`` 里 ``attackername`` 是「是谁让它消失的」，
    自己把自己插的眼换掉（补位）也会记进去，因此这里只把「敌方英雄清除」算作被反。
    """
    hero_info = _hero_info(heroes, player.get("hero_id"))
    own_npc = (hero_info or {}).get("name")

    def _times(rows: Any) -> list[int]:
        out: list[int] = []
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            stamp = row.get("time")
            if isinstance(stamp, bool) or not isinstance(stamp, (int, float)):
                continue
            out.append(int(stamp))
        return out

    parts: list[str] = []
    for log_key, label, left_key in WARD_LOGS:
        placed = _times(player.get(log_key))
        if not placed:
            continue
        text = f"{label} {len(placed)} 个（首次 {fmt_clock(min(placed))}"
        if len(placed) > 1:
            text += f" / 末次 {fmt_clock(max(placed))}"
        text += "）"
        denied = 0
        for row in player.get(left_key) or []:
            if not isinstance(row, dict):
                continue
            attacker = row.get("attackername")
            if not isinstance(attacker, str) or not attacker.startswith("npc_dota_hero_"):
                continue
            if own_npc and attacker == own_npc:
                continue  # 自己换的眼，不算被反
            denied += 1
        if denied:
            text += f"（被敌方清除 {denied} 个）"
        parts.append(text)
    return "　".join(parts)


def summarize_kill_log(player: dict, heroes: dict[int, dict]) -> str:
    """``kills_log`` → 「时间 目标」的击杀时间线（判断节奏点用）。"""
    log = player.get("kills_log")
    if not isinstance(log, list) or not log:
        return ""
    parts: list[str] = []
    for row in log:
        if not isinstance(row, dict):
            continue
        parts.append(f"{fmt_clock(row.get('time'))} {hname_by_npc(heroes, row.get('key'))}")
    return "、".join(parts)


def summarize_killed_by(player: dict, heroes: dict[int, dict], limit: int = 5) -> str:
    """``killed_by`` → 「被谁击杀了几次」。"""
    killed_by = player.get("killed_by")
    if not isinstance(killed_by, dict) or not killed_by:
        return ""
    rows: list[tuple[float, str]] = []
    for name, value in killed_by.items():
        if not str(name).startswith("npc_dota_hero_"):
            continue
        try:
            num = float(value)
        except (TypeError, ValueError):
            continue
        rows.append((num, hname_by_npc(heroes, name)))
    if not rows:
        return ""
    rows.sort(key=lambda item: item[0], reverse=True)
    return "、".join(f"{label}×{int(num)}" for num, label in rows[:limit])


def summarize_multi_kills(player: dict) -> str:
    """``multi_kills`` / ``kill_streaks`` → 「双杀×2、三杀×1」这种描述。"""
    parts: list[str] = []
    multi = player.get("multi_kills")
    if isinstance(multi, dict):
        rows: list[tuple[int, int]] = []
        for key, value in multi.items():
            try:
                rows.append((int(key), int(value)))
            except (TypeError, ValueError):
                continue
        rows.sort()
        text = "、".join(
            f"{MULTI_KILL_TEXT.get(size, f'{size}连杀')}×{count}"
            for size, count in rows
            if count
        )
        if text:
            parts.append(text)
    streaks = player.get("kill_streaks")
    if isinstance(streaks, dict):
        rows = []
        for key, value in streaks.items():
            try:
                rows.append((int(key), int(value)))
            except (TypeError, ValueError):
                continue
        rows.sort(reverse=True)
        if rows:
            parts.append(
                "最长连杀 %d 次" % rows[0][0]
                + (f"（达成 {sum(c for _, c in rows)} 次）" if rows[0][1] else "")
            )
    return "；".join(parts)


def benchmark_text(player: dict, *, only: tuple[str, ...] | None = None) -> str:
    """``benchmarks`` → 「相对**同一个英雄**的玩家，他这项优于多少人」。

    统一口径成百分比：``pct`` 是原始值在该英雄总体里的分位，越高代表原始值越大。
    ``deaths_per_min`` 原始值越大代表死得越多，因此反向成「生存」，否则模型会把
    「死得多」读成「排得高 = 打得好」。

    这是全篇唯一的外部参照系。没有它，报告只能拿「GPM 725」这种孤立绝对值硬下
    判断 —— 而 725 的 GPM 放在辅助身上是优秀、放在 1 号位身上是拉胯。

    Args:
        only: 只渲染这几个键（十人概览用）；``None`` = 全部。
    """
    if not BENCHMARK_ENABLED:
        # 开关关闭：如实返回空，由调用方的 ``if bench:`` 跳过整块
        # （见 :data:`BENCHMARK_ENABLED` 的关闭原因）。
        return ""
    data = player.get("benchmarks")
    if not isinstance(data, dict) or not data:
        return ""
    parts: list[str] = []
    for key in only or tuple(BENCHMARK_METRICS):
        label, lower_is_better = BENCHMARK_METRICS.get(key, (key, False))
        row = data.get(key)
        if not isinstance(row, dict):
            continue
        pct = row.get("pct")
        if isinstance(pct, bool) or not isinstance(pct, (int, float)):
            continue
        better = 1.0 - float(pct) if lower_is_better else float(pct)
        better = min(1.0, max(0.0, better))
        parts.append(f"{label} {better * 100:.0f}%")
    return " · ".join(parts)


def benchmark_digest(player: dict) -> str:
    """十人概览用的分位摘要（见 :data:`BENCHMARK_DIGEST`）。"""
    if not BENCHMARK_ENABLED:
        # 开关关闭：如实返回空，由调用方的 ``if digest:`` 跳过整块。
        return ""
    parts: list[str] = []
    data = player.get("benchmarks")
    if not isinstance(data, dict) or not data:
        return ""
    for key, short in BENCHMARK_DIGEST:
        row = data.get(key)
        if not isinstance(row, dict):
            continue
        pct = row.get("pct")
        if isinstance(pct, bool) or not isinstance(pct, (int, float)):
            continue
        lower_is_better = BENCHMARK_METRICS.get(key, ("", False))[1]
        better = 1.0 - float(pct) if lower_is_better else float(pct)
        parts.append(f"{short} {min(1.0, max(0.0, better)) * 100:.0f}%")
    return "/".join(parts)


def healing_breakdown(player: dict, heroes: dict[int, dict], limit: int = 5) -> str:
    """``healing`` → 「治疗量给了谁」，并把**自我治疗**单独摘出来。

    口径已用样本交叉验证：``healing`` 的键是**被治疗的英雄**，指向自己英雄的那一项
    是自我治疗，**其余项之和恰好等于 ``hero_healing``**。样本 ``8995536921`` 的十名
    玩家逐条吻合 —— 例如 Life Stealer ``hero_healing=999``，而 ``healing`` 里除自己
    以外的 117+235+45+602 正好是 999；Winter Wyvern 的 1125+274+338 也正好等于
    它的 ``hero_healing=1737``。

    所以这里必须把「给自己」与「给队友」分开说：把自我治疗算成团队贡献，会把一个
    只顾自己的选手夸成团队型辅助。
    """
    data = player.get("healing")
    if not isinstance(data, dict) or not data:
        return ""
    hero_info = _hero_info(heroes, player.get("hero_id"))
    own_npc = (hero_info or {}).get("name")
    entries: list[tuple[float, str, str]] = []
    for npc, value in data.items():
        try:
            num = float(value)
        except (TypeError, ValueError):
            continue
        if num <= 0:
            continue
        entries.append((num, str(npc), hname_by_npc(heroes, npc)))
    if not entries:
        return ""

    def _infer_self_npc() -> str | None:
        """用已验证过的等式反推哪一条是自我治疗。

        ``healing`` 的非自我部分之和恰好等于 ``hero_healing``，因此
        「总和 − hero_healing」就是自我治疗量，再回到明细里找是哪一条。
        """
        raw_healing = player.get("hero_healing")
        if raw_healing is None:
            return None
        try:
            expected = float(raw_healing)
        except (TypeError, ValueError):
            return None
        amount = sum(num for num, _, _ in entries) - expected
        if amount <= 0:
            return None
        for num, npc, _label in entries:
            if abs(num - amount) < 1:
                return npc
        return None

    self_npc = str(own_npc) if own_npc else None
    # 常量表里的 npc 名与 ``healing`` 的键对不上时（合成常量表、常量降级等），
    # 不能默认「没有自我治疗」—— 那会把自我治疗算成团队贡献，正好是这个字段
    # 最容易骗人的地方。此时改用反推。
    if not self_npc or not any(npc == self_npc for _num, npc, _label in entries):
        self_npc = _infer_self_npc()

    own = 0.0
    mates: list[tuple[float, str]] = []
    for num, npc, label in entries:
        if self_npc and npc == self_npc:
            own = num
        else:
            mates.append((num, label))
    mates.sort(key=lambda item: -item[0])
    bits: list[str] = []
    if own:
        bits.append(f"自我治疗 {own:,.0f}")
    if mates:
        shown = "、".join(f"{label} {num:,.0f}" for num, label in mates[:limit])
        bits.append(f"给队友合计 {sum(num for num, _ in mates):,.0f}（{shown}）")
    elif own:
        bits.append("给队友合计 0（本场没有给队友提供治疗）")
    return "治疗分布: " + "　".join(bits)


def rune_times_text(player: dict, limit: int = 10) -> str:
    """``runes_log`` → 吃符的**时间点**（故意不给符文类型）。

    ``runes`` / ``runes_log`` 的 ``key`` 是引擎内部的 ``DOTA_RUNE_*`` 枚举。样本
    ``8995536921`` 里出现过 0/1/2/4/5/6/7/8/9 九种取值，其中只有「5」能用证据钉住
    语义（8 次里有 6 次落在 0:00 这类 3 分钟倍数上，符合赏金符的刷新节奏），其余
    取值本仓库证伪不了任何一副候选名字表。

    符文名表一旦猜错，会被报告原样写成「他 8 分钟吃了双倍伤害符」这种不存在的
    结论 —— 而「他有没有在符点去抢符」这个判断，光看时间点就够用了。
    """
    log = player.get("runes_log")
    if not isinstance(log, list) or not log:
        return ""
    times: list[int] = []
    for row in log:
        if not isinstance(row, dict):
            continue
        stamp = row.get("time")
        if isinstance(stamp, bool) or not isinstance(stamp, (int, float)):
            continue
        times.append(int(stamp))
    if not times:
        return ""
    times.sort()
    shown = "、".join(fmt_clock(item) for item in times[:limit])
    return f"吃符时间点: {shown}（共 {len(times)} 次）"


def ward_economy_text(player: dict) -> str:
    """购买 / 插下 / 排掉：视野工作的收支三条线。

    * ``purchase_ward_observer`` / ``purchase_ward_sentry``：买了几个。样本里与
      ``obs_placed`` / ``sen_placed`` 逐人吻合（Grimstroke 买 16 真眼插 16 真眼），
      两者的差值就是「买了没插」。
    * ``observer_kills`` / ``sentry_kills``：**排掉几个敌方的眼**。用
      ``obs_left_log`` / ``sen_left_log`` 的 ``attackername`` 独立数了一遍做交叉
      验证：10 人里 9 人完全相等（剩下 1 人 ``sentry_kills`` 比日志多 1，属于日志
      缺行），语义可以确认，方向没有歧义。

    原先报告里只有「插了几个」，于是「眼插了但一个都没排掉」和「插满眼还顺手把对面
    视野清空」两种完全不同的辅助拿到的评语一模一样。
    """
    pairs = [
        ("假眼", "purchase_ward_observer", "obs_placed"),
        ("真眼", "purchase_ward_sentry", "sen_placed"),
    ]
    bits: list[str] = []
    for label, buy_key, place_key in pairs:
        placed_n = _as_int(player.get(place_key))
        bought_n = _as_int(player.get(buy_key))
        # 两个都是 0/缺失时整条不写：核心位常常一辈子不买眼，冒出
        # 「假眼 插0 · 真眼 插0」只是噪音，还会把上下文挤掉。
        if not placed_n and not bought_n:
            continue
        if bought_n is not None and placed_n is not None:
            gap = bought_n - placed_n
            text = f"{label} 买{bought_n}/插{placed_n}"
            if gap:
                text += f"（差{gap}）"
        elif placed_n is not None:
            text = f"{label} 插{placed_n}"
        else:
            text = f"{label} 买{bought_n}"
        bits.append(text)
    dewards: list[str] = []
    for label, key in (("敌方假眼", "observer_kills"), ("敌方真眼", "sentry_kills")):
        value = _as_int(player.get(key))
        if value:
            dewards.append(f"{label}{value}")
    if dewards:
        bits.append("排眼 " + "、".join(dewards))
    if not bits:
        return ""
    return "视野收支: " + " · ".join(bits)


def farm_detail_text(player: dict) -> str:
    """刷钱方式的细节：远古野 / 堆野 / 死灵书单位。

    ``camps_stacked``（堆了几个野点）与 ``creeps_stacked``（堆了多少只野怪）是两个
    不同口径的字段，分开写；``ancient_kills`` 只统计远古野，是判断「这个核心有没有
    吃高效野区」的直接证据（样本里 Meepo 19 只、Sniper 20 只，而两个辅助都是 0）。
    """
    bits: list[str] = []
    for label, key, unit in (
        ("远古野", "ancient_kills", "只"),
        ("野怪", "neutral_kills", "只"),
        ("死灵书单位", "necronomicon_kills", "只"),
        ("肉山", "roshans_killed", "次"),
    ):
        value = _as_int(player.get(key))
        if value:
            bits.append(f"{label} {value} {unit}")
    camps = _as_int(player.get("camps_stacked"))
    creeps = _as_int(player.get("creeps_stacked"))
    if camps:
        bits.append(f"堆野点 {camps} 次")
    if creeps and creeps != camps:
        bits.append(f"堆野怪 {creeps} 只")
    return "刷钱细节: " + "、".join(bits) if bits else ""


def match_integrity_text(match: dict) -> str:
    """对局完整性：放弃 / 掉线标记 / 暂停。全部正常时返回空串。

    这些字段平时都是 0，一旦非 0 就足以改变整篇报告的定性（有人挂机/掉线的局，
    「他为什么被抓这么多次」的答案可能根本不在他的操作里），因此值得单独占一行。
    """
    players = [p for p in (match.get("players") or []) if isinstance(p, dict)]
    abandons = 0
    leavers = 0
    for player in players:
        value = _as_int(player.get("abandons"))
        if value:
            abandons += value
        status = _as_int(player.get("leaver_status"))
        if status:
            leavers += 1
    pauses = match.get("pauses")
    pause_count = len(pauses) if isinstance(pauses, list) else 0
    bits: list[str] = []
    if abandons:
        bits.append(f"{abandons} 人次放弃比赛")
    if leavers:
        bits.append(f"{leavers} 人有掉线/放弃标记")
    if pause_count:
        bits.append(f"暂停 {pause_count} 次")
    return "对局完整性: " + "、".join(bits) if bits else ""


def chat_text(match: dict, heroes: dict[int, dict], limit: int = 10) -> list[str]:
    """对局内**手打**的聊天（``type == "chat"``），最多 ``limit`` 条。

    轮盘消息（``type == "chatwheel"``）的 ``key`` 是数字 id，本仓库没有可信的
    「轮盘 id → 文案」对照表，猜错会把一条「打得好」渲染成不存在的话，因此这里
    只渲染真正带文本的手打消息。
    """
    chat = match.get("chat")
    if not isinstance(chat, list) or not chat:
        return []
    # ⚠️ 原先这里是个字典推导，用 `int(p.get("player_slot"))` 直接当键 ——
    # 那个 `int()` **没有** try/except 兜着，slot 一旦是非数字字符串就会
    # 抛 ValueError 把整条渲染打断（2026-10-14 顺手改成 `_as_int` 时发现）。
    # 现在按项目口径处理：转不了的 slot 直接跳过这条记录。
    by_slot: dict[int, dict] = {}
    for p in match.get("players") or []:
        if not isinstance(p, dict):
            continue
        slot = _as_int(p.get("player_slot"))
        if slot is None:
            continue
        by_slot[slot] = p
    rows: list[str] = []
    for entry in chat:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("type") or "") != "chat":
            continue
        text = str(entry.get("key") or "").strip()
        if not text:
            continue
        owner = by_slot.get(int(entry.get("player_slot") or 0)) or {}
        who = hname(heroes, owner.get("hero_id")) if owner else "未知玩家"
        rows.append(f"{fmt_clock(entry.get('time'))} {who}: {text}")
        if len(rows) >= limit:
            break
    return rows


def summarize_item_timeline(
    player: dict, item_index: ItemIndex, min_cost: int = 2000
) -> str:
    """``purchase_log`` → 关键装备（≥ ``min_cost``）的购买时间线。"""
    log = player.get("purchase_log")
    if not isinstance(log, list) or not log:
        return ""
    parts: list[str] = []
    for entry in log:
        if not isinstance(entry, dict):
            continue
        key = entry.get("key")
        if item_index.cost(key) < min_cost:
            continue
        parts.append(
            f"{item_index.name(key, default=str(key))}@{fmt_clock(entry.get('time'))}"
        )
    return "、".join(parts)


def summarize_neutral_items(player: dict, item_index: ItemIndex) -> str:
    """``neutral_item_history`` → 中立物品（含附魔）的获取时间线。"""
    history = player.get("neutral_item_history")
    if not isinstance(history, list) or not history:
        return ""
    parts: list[str] = []
    for entry in history:
        if not isinstance(entry, dict):
            continue
        name = item_index.name(
            entry.get("item_neutral"), default=str(entry.get("item_neutral") or "?")
        )
        enhancement = entry.get("item_neutral_enhancement")
        text = f"{name}@{fmt_clock(entry.get('time'))}"
        if enhancement:
            text += f"[{str(enhancement).replace('enhancement_', '')}]"
        parts.append(text)
    return "、".join(parts)


def summarize_ability_build(
    player: dict,
    ability_names: dict[int, str] | None,
    limit: int = 20,
    displays: dict[int, str] | None = None,
) -> str:
    """``ability_upgrades_arr`` → 加点顺序。

    数组里存的是技能**数字 ID**，没有常量表就完全不可读（``5439`` 是什么
    谁也猜不出来），因此拿不到名字映射时**宁可不输出**，也不喂一串数字。

    天赋单独走显示名：内部名 ``special_bonus_unique_furion_6`` 经
    :func:`ability_label` 也只是把下划线换成空格，读起来等于没翻译；它的
    显示名才是 ``-10s Nature's Call Cooldown``。显示名不单独传参 ——
    STRATZ 链路已经把它落在 ``player["ability_build"]`` 里，直接从那儿取，
    免得给整条调用链再加一个参数。
    """
    upgrades = player.get("ability_upgrades_arr")
    if not isinstance(upgrades, list) or not upgrades or not ability_names:
        return ""
    talent_display: dict[int, str] = dict(displays or {})
    # 每条加点的「当时英雄等级」，**按位置**对应 ``ability_upgrades_arr``
    # （两者是同一次构建出来的，顺序一致）。不能按技能 ID 建表 —— 同一个技能
    # 会被学 4 次，按 ID 查只会拿到第一次的等级，后面全错。
    #
    # OpenDota 没有 ``ability_build``，那边按数组下标当地级即可（它的数组
    # 本来就是每级一格）；STRATZ 侧存在「攒着天赋点晚点选」的情况
    # （实测龙骑 10 级天赋记在 11 级），用下标会把后面所有条目都写低一级。
    build_rows = [r for r in (player.get("ability_build") or []) if isinstance(r, dict)]
    for row in build_rows:
        ability_id = row.get("ability_id")
        display = row.get("display")
        if isinstance(ability_id, int) and isinstance(display, str) and display:
            talent_display.setdefault(ability_id, display)
    ordinals = [
        "1级", "2级", "3级", "4级", "5级", "6级", "7级", "8级", "9级", "10级",
        "11级", "12级", "13级", "14级", "15级", "16级", "17级", "18级",
        "19级", "20级", "21级", "22级", "23级", "24级", "25级",
    ]
    parts: list[str] = []
    for index, ability_id in enumerate(upgrades[:limit]):
        try:
            key = int(ability_id)
        except (TypeError, ValueError):
            continue
        name = ability_names.get(key)
        label = ability_label(name) if name else f"技能#{ability_id}"
        if isinstance(name, str) and name.startswith("special_bonus"):
            display = talent_display.get(key)
            if display:
                label = display
        level_text = ordinals[index] if index < len(ordinals) else f"第{index + 1}次"
        if index < len(build_rows):
            hero_level = build_rows[index].get("hero_level")
            if isinstance(hero_level, int):
                level_text = f"{hero_level}级"
        parts.append(f"{level_text} {label}")
    return " → ".join(parts)


def summarize_ability_uses(player: dict, limit: int = 6) -> str:
    """``ability_uses`` → 用得最多的技能（看这名玩家实际在干什么）。"""
    return _breakdown_text(player.get("ability_uses"), limit, labeler=ability_label)


def summarize_item_uses(player: dict, limit: int = 6) -> str:
    """``item_uses`` → 用得最多的主动道具（跳刀/魔棒/雾…看行动力）。"""
    return _breakdown_text(player.get("item_uses"), limit, labeler=ability_label)


# ----------------------------------------------------------------------
# STRATZ 独有指标（OpenDota 没有这些字段）
# ----------------------------------------------------------------------
# 下面这几个函数读的键**只有 STRATZ 链路会产生**（见 dota_stratz_rich）。
# OpenDota 的解析产物里没有它们，所以这里必须逐项判空 —— 拿不到就整行不输出，
# 绝不能渲染出一排「-」，那会让模型以为「他确实没做这些」。
def summarize_talent_picks(player: dict) -> str:
    """天赋选择（10/15/20/25 级）。

    OpenDota 的 ``ability_upgrades_arr`` 里天赋和普通技能长得一样，只能看到
    「某个 ID 在 10 级被学了」；STRATZ 的 ``abilityLearnEvents`` 直接带
    ``isTalent`` 与技能名，于是「10 级选了哪个天赋」第一次变得可读。
    """
    rows = player.get("talent_picks")
    if not isinstance(rows, list) or not rows:
        return ""
    parts: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        # 天赋优先用显示名：内部名 ``special_bonus_unique_furion_6`` 经
        # ability_label 也只是把下划线换成空格，等于没翻译。
        display = row.get("display")
        name = row.get("name")
        if isinstance(display, str) and display:
            label = display
        elif isinstance(name, str) and name:
            label = ability_label(name)
        else:
            continue
        level = row.get("hero_level")
        parts.append(f"{level}级 {label}" if isinstance(level, int) else label)
    return " → ".join(parts)


def control_breakdown(player: dict) -> str:
    """控制与减速，分「打出」与「承受」两侧。

    OpenDota 只有一个 ``stuns``（被打出去的控制总秒数），分不清是谁控谁、
    也分不出减速。STRATZ 的 ``heroDamageReport`` 两侧都给，且眩晕/缠绕/减速
    三类分开 —— 判断「这局谁控住了团战」终于有据可依。
    """
    bits: list[str] = []
    for title, key in (("打出", "control_dealt"), ("承受", "control_taken")):
        node = player.get(key)
        if not isinstance(node, dict):
            continue
        parts: list[str] = []
        for field, label in (
            ("stun", "眩晕"),
            ("disable", "缠绕/束缚"),
            ("slow", "减速"),
        ):
            item = node.get(field)
            if not isinstance(item, dict):
                continue
            count = item.get("count")
            seconds = item.get("seconds")
            if not count and not seconds:
                continue
            seg = label
            if count:
                seg += f" {count} 次"
            if seconds:
                seg += f"/{float(seconds):.0f} 秒"
            parts.append(seg)
        if parts:
            bits.append(f"{title} " + "、".join(parts))
    return "控制: " + "；".join(bits) if bits else ""


def summarize_ability_casts(player: dict, limit: int = 5) -> str:
    """技能施放次数，以及其中「对英雄成交」了多少次。

    和「技能使用次数」的区别：那个是总数，这个带了分母，能看出一个技能是被
    拿去清线还是拿去打架。注意 ``对英雄 X 次`` **不等于命中率** ——
    范围技能一次施放可能打到多个人，成交次数会大于施放次数。
    """
    rows = player.get("ability_casts")
    if not isinstance(rows, list) or not rows:
        return ""
    parts: list[str] = []
    for row in rows[:limit]:
        if not isinstance(row, dict):
            continue
        name = row.get("name")
        count = row.get("count")
        if not name or not count:
            continue
        label = ability_label(name)
        hit = row.get("target_casts") or 0
        parts.append(f"{label} {count} 次" + (f"（对英雄 {hit} 次）" if hit else ""))
    return "、".join(parts)


def farm_sources_text(player: dict) -> str:
    """打野 / 远古 / 建筑收益（STRATZ 独有）。

    只给这三项，且**不给占比** —— 三项之和不是总收入（击杀、赏金符、
    被动收入都不在 ``farmDistributionReport`` 里），算出来的百分比会虚高。
    线上兵那块刻意没做，理由见 :func:`dota_stratz_rich.build_farm_report`。
    """
    rows = player.get("farm_sources")
    if not isinstance(rows, dict) or not rows:
        return ""
    ordered = sorted(rows.items(), key=lambda kv: -float(kv[1] or 0))
    return "、".join(
        f"{name} {int(value):,}" for name, value in ordered if value
    )


def action_report_text(player: dict) -> str:
    """扫描 / 塔防 / 标记次数。

    这是「谁在指挥」的直接证据：扫描 0 次的辅助和扫描 5 次的中单，
    复盘时该说的话完全不同。OpenDota 一个都拿不到。
    """
    rows = player.get("actions")
    if not isinstance(rows, dict) or not rows:
        return ""
    labels = (("scan", "扫描"), ("glyph", "塔防"), ("ping", "标记"))
    return "、".join(
        f"{label} {rows[key]} 次" for key, label in labels if rows.get(key)
    )


def stratz_profile_text(player: dict) -> str:
    """IMP / 称号 / 拉野 / 回泉 / 反眼 —— OpenDota 全都没有。

    ``IMP`` 是 STRATZ 自己的「相对同位平均的表现分」，可正可负（实测
    ``-17`` / ``+3``），**不是 0~100 的评分**。这里照原值带符号输出，
    并在提示词里点明这个口径，避免模型把 ``-17`` 读成「评分很低」。
    """
    parts: list[str] = []
    imp = player.get("imp")
    if isinstance(imp, int):
        parts.append(f"IMP {imp:+d}")
    award = player.get("award")
    if isinstance(award, str) and award:
        parts.append(f"本场称号 {award}")
    stacks = player.get("camp_stacks")
    if stacks:
        parts.append(f"拉野 {stacks} 次")
    fountain = player.get("fountain_trips")
    if fountain:
        parts.append(f"回泉 {fountain} 次")
    ward_kills = player.get("ward_kills")
    if isinstance(ward_kills, list) and ward_kills:
        gold = player.get("ward_kill_gold") or 0
        parts.append(f"反眼 {len(ward_kills)} 个（{int(gold):,} 金币）")
    return "、".join(parts)


def player_advanced_line(
    player: dict,
    heroes: dict[int, dict],
    item_index: ItemIndex,
    *,
    limit: int = 3,
) -> str:
    """十人表里的「进阶一行」：把解析产物按最影响判断的几个维度压缩成一行。

    与焦点玩家的深入小节故意保持不同粒度 —— 十人表要的是横向可比，
    焦点要的是纵向细节。
    """
    parts: list[str] = []
    dealt = _breakdown_text(player.get("damage_inflictor"), limit, labeler=ability_label)
    if dealt:
        parts.append(f"输出构成 {dealt}")
    taken = _breakdown_text(
        player.get("damage_taken"), limit, labeler=lambda k: unit_label(heroes, k)
    )
    if taken:
        parts.append(f"承伤构成 {taken}")
    # 说明：经济来源已在上一条「进阶行」里给过（那里还带死亡耗时等），
    # 这里不再重复，避免同一份提示词里同一条信息出现两次。
    xp_from = _breakdown_text(player.get("xp_reasons"), limit, labels=XP_REASONS)
    if xp_from:
        parts.append(f"经验来源 {xp_from}")
    targets = summarize_damage_targets(player, heroes, limit)
    if targets:
        parts.append(f"主要输出对象 {targets}")
    uses = summarize_item_uses(player, limit)
    if uses:
        parts.append(f"道具使用 {uses}")
    abilities = summarize_ability_uses(player, limit)
    if abilities:
        parts.append(f"技能使用 {abilities}")
    return " | ".join(parts)


def _player_row(
    player: dict,
    heroes: dict[int, dict],
    item_index: ItemIndex,
) -> str:
    """生成一名玩家的单行数据。"""
    account_id = player.get("account_id")
    name = player.get("name") or player.get("personaname") or (
        f"账号{account_id}" if account_id else "匿名玩家"
    )
    slot = player.get("player_slot")
    side = "天辉" if is_radiant(slot) else "夜魇"
    kda = f"{player.get('kills', 0)}/{player.get('deaths', 0)}/{player.get('assists', 0)}"
    tf = player.get("teamfight_participation")
    tf_text = f"{float(tf) * 100:.0f}%" if isinstance(tf, (int, float)) and not isinstance(tf, bool) else "-"
    net = fmt_k(player.get("net_worth") or player.get("total_gold") or 0)

    inventory = []
    for index in range(6):
        item_name = item_index.name(player.get(f"item_{index}"), default="")
        if item_name:
            inventory.append(item_name)
    for index in range(3):
        backpack_item = item_index.name(player.get(f"backpack_{index}"), default="")
        if backpack_item:
            inventory.append(f"[背包]{backpack_item}")
    neutral = item_index.name(player.get("item_neutral"), default="")
    if neutral:
        inventory.append(f"[中立]{neutral}")
    neutral2 = item_index.name(player.get("item_neutral2"), default="")
    if neutral2:
        inventory.append(f"[中立2]{neutral2}")
    if player.get("aghanims_scepter"):
        inventory.append("[已出神杖]")
    if player.get("aghanims_shard"):
        inventory.append("[已出魔晶]")
    if player.get("moonshard"):
        inventory.append("[已吃月之碎片]")

    # 受伤/死亡相关的进阶字段：只有完整解析才有，缺失时整段不输出
    extras: list[str] = []
    income = player.get('dem_income')
    if income:
        extras.append('DEM 收入分项 ' + '、'.join(
            f'{label}{income[key]}' for label, key in (
                ('兵线', 'creep_gold'), ('英雄', 'hero_gold'), ('野怪', 'neutral_gold'),
                ('建筑', 'building_gold'), ('其他', 'other_gold'), ('翻盘', 'comeback_gold')
            )))
        extras.append(f"买活支出 {income['gold_spent_buyback']}")
    gold_reasons = _breakdown_text(player.get("gold_reasons"), 3, labels=GOLD_REASONS)
    if gold_reasons:
        extras.append(f"经济来源 {gold_reasons}")
    dead_time = dead_time_text(player)
    if dead_time != "-":
        extras.append(f"阵亡+复活耗时 {dead_time}")
    gold_spent = player.get("gold_spent")
    gold_left = player.get("gold")
    if gold_spent is not None or gold_left is not None:
        extras.append(f"已花费{fmt_num(gold_spent)}/余额{fmt_num(gold_left)}")
    if player.get("firstblood_claimed"):
        extras.append("拿到一血")
    multi = summarize_multi_kills(player)
    if multi:
        extras.append(multi)
    for label, key in (
        ("击杀建筑", "towers_killed"),
        ("击杀肉山", "roshans_killed"),
        ("堆野", "camps_stacked"),
        ("吃符", "rune_pickups"),
        ("信使击杀", "courier_kills"),
        ("野怪击杀", "neutral_kills"),
    ):
        value = player.get(key)
        if value:
            extras.append(f"{label}{_int_or_dash(value)}")
    pings = player.get("pings")
    if pings is not None:
        extras.append(f"打点 {pings} 次")
    # 段位与组队：判断「这个发挥算不算达标」需要知道对手/队友的水平层次。
    rank = player.get("rank_tier")
    if rank:
        extras.append(f"段位 {rank_text(rank)}")
    party = _as_int(player.get("party_size"))
    if party and party > 1:
        extras.append(f"组队 {party} 人")

    # 号位短标（表格里不展开，详细口径见「=== 号位与分路 ===」）。
    # 未解析局推不出来就整段不写，绝不拿 position_est 补一个。
    pos = _as_int(player.get("_pos"))
    pos_tag = f"[{pos}号位] " if pos in POSITION_NAMES else ""

    lines = [
        (
            f"{side} | {name}"
            f"{'(→焦点)' if player.get('_focus') else ''} | {pos_tag}{hname(heroes, player.get('hero_id'))} "
            f"Lv{player.get('level', '-')} | {kda} KDA{fmt_float(player.get('_kda', 0))} "
            f"| 净经济{net} GPM{player.get('gold_per_min', '-')}/XPM{player.get('xp_per_min', '-')} "
            f"| 补刀{player.get('last_hits', '-')}/{player.get('denies', '-')} "
            # 伤害三项同样**不能用 0 兜底**：未解析时字段缺失，写成 0 会让
            # 模型以为「他真的零伤害、零建筑输出」。缺失 → `-`。
            f"| 英雄伤害{fmt_num(player.get('hero_damage'))} 塔伤{fmt_num(player.get('tower_damage'))} "
            f"治疗{fmt_num(player.get('hero_healing'))} | 参团率{tf_text} "
            f"| 控制{_num_or_dash(player.get('stuns'), 1, suffix='s')} "
            f"假眼{_int_or_dash(player.get('obs_placed'))}/真眼{_int_or_dash(player.get('sen_placed'))} "
            f"| 出装: {', '.join(inventory) or '-'}"
        )
    ]
    if extras:
        lines.append("    　" + " | ".join(extras))
    advanced = player_advanced_line(player, heroes, item_index)
    if advanced:
        lines.append("    　" + advanced)
    return "\n".join(lines)


def lane_efficiency_text(player: dict) -> str:
    """对线补刀效率（把两种口径统一成百分比）。

    OpenDota 同时给两个字段，而且**量纲不一样**，早期实现直接把
    ``lane_efficiency_pct`` 又乘了一次 100，于是 119% 变成了「11900%」：

    * ``lane_efficiency``：比率，1.2 表示 120%；
    * ``lane_efficiency_pct``：已经是百分数，119 表示 119%。

    优先用比率，其次用百分数（值 ≤5 时按比率处理，兼容少数把百分数字段
    写成比率的解析结果）。两者都缺时返回 ``-``。
    """
    ratio = player.get("lane_efficiency")
    if isinstance(ratio, (int, float)) and not isinstance(ratio, bool):
        return f"{float(ratio) * 100:.0f}%"
    pct = player.get("lane_efficiency_pct")
    if isinstance(pct, (int, float)) and not isinstance(pct, bool):
        value = float(pct)
        return f"{value * 100:.0f}%" if value <= 5 else f"{value:.0f}%"
    return "-"


def last_hits_at(player: dict, minute: int = POSITION_LH_MINUTE) -> int | None:
    """第 N 分钟的累计补刀（OpenDota ``lh_t``，缺失时回退 DEM 的 ``dem_lh_t``）。

    两条曲线都是**逐分钟累计值**，索引即分钟（``lh_t[10]`` = 第 10 分钟结束时
    的补刀数）。未解析局 OpenDota 不给 ``lh_t``，但本地 DEM 的 econ.csv 会挂
    ``dem_lh_t``（见 :func:`dota_econ.attach_econ`）；两者都没有才返回 ``None``
    —— 这时宁可不判号位，也不要编一个。
    """
    for key in ("lh_t", "dem_lh_t"):
        curve = player.get(key)
        if not isinstance(curve, list) or not curve:
            continue
        index = minute if minute < len(curve) else len(curve) - 1
        value = curve[index]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        return int(value)
    return None


def infer_positions(players: list[dict], minute: int = POSITION_LH_MINUTE) -> None:
    """按「分路 + 补刀」推断 1~5 号位，就地写 ``_pos`` / ``_lh10`` / ``_lh_minute``。

    口径（用户定，2026-11-04）：**分路决定候选，补刀决定核心/辅助**。
    补刀采样点按模式取（用户定，2026-12-21）：普通匹配第 10 分钟、加速模式第 5 分钟。

    * 中路（``lane_role=2``）→ 2 号位；
    * 优势路（``lane_role=1``）里补刀多的 → 1 号位，其余 → 5 号位；
    * 劣势路（``lane_role=3``）里补刀多的 → 3 号位，其余 → 4 号位；
    * 野区（``lane_role=4``）判不出是 1 还是 3，不猜；
    * 缺 ``lane_role`` 或 ``lh_t`` 就不猜。

    **未解析局一个号位都给不出来**：实测 ``match 9019193878``（``version=None``）
    里 10 名玩家的 ``lane_role`` / ``lane`` / ``position_est`` / ``lh_t``
    全是 ``None`` —— OpenDota 对未解析局只给 KDA、经济、装备这些基础字段。
    所以这里不会有「至少给个中单 2 号位」的情况：连中路的 ``lane_role=2``
    都拿不到，全员落在「号位未知」。中路那条分支的前提是**分路已经拿到**，
    只是缺补刀曲线。

    为什么不信数据源：``position_est`` 是按经济倒推的，加速模式下辅助经济
    经常高于大哥（用户实测反馈），5 号位会被判成 3 号位；STRATZ 的
    ``position`` 同样是模型推算，且插件在 :func:`dota_stratz._normalize_player`
    里早把它压成 ``lane_role`` 丢掉了。比同一条路上两个人的补刀，
    跟经济膨胀无关，这也是唯一拿得到原始证据的口径。

    组内只有一个人时没有对比对象，退化成「跟他同队最高补刀比」：
    达到 60% 及以上算核心，否则算辅助。
    """
    # 先清一遍，避免上一次渲染的残留（player dict 可能被复用）
    for player in players:
        player["_pos"] = None
        player["_lh_minute"] = minute
        player["_lh10"] = last_hits_at(player, minute)

    by_side: dict[int, list[dict]] = {0: [], 1: []}
    groups: dict[tuple[int, int], list[dict]] = {}
    for player in players:
        slot = _as_int(player.get("player_slot"))
        if slot is None:
            continue
        side = 0 if slot < 128 else 1
        by_side[side].append(player)
        lane_role = _as_int(player.get("lane_role"))
        if lane_role is None:
            continue
        groups.setdefault((side, lane_role), []).append(player)

    def _rank_key(player: dict) -> tuple[bool, int, bool]:
        """补刀降序；缺数据的排最后；补刀相同时游走的那个靠后（当辅助）。"""
        lh = _as_int(player.get("_lh10"))
        return (lh is None, -(lh or 0), bool(player.get("is_roaming")))

    def _team_peak(side: int, exclude: dict | None = None) -> int | None:
        """同队最高的采样点补刀（排除自己，避免「自己跟自己比」恒成立）。"""
        values: list[int] = []
        for teammate in by_side[side]:
            if teammate is exclude:
                continue
            value = _as_int(teammate.get("_lh10"))
            if value is not None:
                values.append(value)
        return max(values) if values else None

    for (side, lane_role), members in groups.items():
        # 只拿有补刀数据的人参与比较。未解析局全员没有 lh_t，这里就是空的 ——
        # 绝不能因为「组里有两个人」就按表的顺序硬分一个核心出来。
        known = [m for m in members if _as_int(m.get("_lh10")) is not None]
        known.sort(key=_rank_key)

        if lane_role == 2:
            # 中路的结构性事实：这条路上站的是中单，不需要补刀佐证。
            # 前提是**已经拿到 lane_role**（未解析局连这个都没有，走不到这里）。
            # 同队出现第二个「中路」时（换线残留），才按补刀分核心/辅助。
            if known:
                known[0]["_pos"] = 2
                for extra in known[1:]:
                    extra["_pos"] = 4
            elif len(members) == 1:
                members[0]["_pos"] = 2
            continue

        if lane_role == 4:
            # 野区：分不出是 1 号位打野还是 4 号位拉野，不猜。
            continue

        core_pos, support_pos = (1, 5) if lane_role == 1 else (3, 4)

        if len(known) >= 2:
            known[0]["_pos"] = core_pos
            for support in known[1:]:
                support["_pos"] = support_pos
            continue

        # 单人路（或同组只有一个人有数据）：跟同队其他最高的补刀比
        for only in known:
            lh = _as_int(only.get("_lh10"))
            peak = _team_peak(side, exclude=only)
            if lh is not None and peak:
                only["_pos"] = core_pos if lh >= peak * 0.6 else support_pos


def _lane_text(player: dict) -> str:
    """位置描述：**号位在前、分路在后，两者分开写，不互相换算**。

    号位优先用 :func:`infer_positions` 写进来的 ``_pos``（分路 + 补刀，采样点按模式：
    普通 10 分钟 / 加速 5 分钟），
    其次才是数据源直给的 ``position`` 枚举。取不到就明说「号位未知」，
    **绝不再拿 ``position_est`` 顶** —— 那正是「五号位力丸被写成三号位」的源头。
    """
    parts: list[str] = []
    pos = _as_int(player.get("_pos"))
    if pos in POSITION_NAMES:
        lh10 = player.get("_lh10")
        lh_minute = _as_int(player.get("_lh_minute")) or POSITION_LH_MINUTE
        suffix = f"（{lh_minute}分钟补刀 {lh10}）" if lh10 is not None else ""
        parts.append(POSITION_NAMES[pos] + suffix)
    else:
        raw = str(player.get("position") or "").upper()
        if raw in POSITION_TEXT:
            parts.append(POSITION_TEXT[raw] + "（数据源直给）")
        else:
            parts.append("号位未知")
    role = player.get("lane_role")
    if role:
        parts.append("分路 " + LANE_ROLES.get(int(role), f"位置{role}"))
    lane = player.get("lane")
    if lane:
        # OpenDota 的 ``lane`` 是地图路：1=下路、2=中路、3=上路（与 lane_role
        # 的「优势路/劣势路」是两套编号，夜魇侧正好相反）。
        try:
            lane_no = int(lane)
        except (TypeError, ValueError):
            lane_no = None
        lane_name = {1: "下路", 2: "中路", 3: "上路"}.get(lane_no)
        parts.append(f"地图路 {lane_name}" if lane_name else f"lane={lane}")
    if player.get("is_roaming"):
        parts.append("游走")
    return " ".join(parts) or "未识别"


def curve_points_text(
    player: dict, minutes: tuple[int, ...] = (5, 10, 15, 20, 30, 40)
) -> str:
    """把逐分钟曲线抽成「第 N 分钟累计值」，方便十人横向对比。

    与 :func:`summarize_player_curve` 的分工：这里只取几个关键节点，
    用来横向比谁发育快；那里保留完整走势，用来看单人的曲线形状。

    采样点特意从 10 分钟起步改成 **5 分钟起步**：原来的 ``(10, 20, 30, 40)``
    对线期整段是盲区，而「对线被压了多少」恰恰要靠第 5 分钟这个点才看得出来
    （第 10 分钟时优势路双人组早就分开了）。30 分钟往后保留是为了长局。
    """
    bits: list[str] = []
    series = [
        ("gold_t", "金钱累计"),
        ("lh_t", "补刀累计"),
        ("xp_t", "经验累计"),
    ]
    # 反补只在自己确实反补过时才输出，否则十行尾巴上全是「反补累计 0」。
    denies = player.get("dn_t")
    if isinstance(denies, list) and denies and any(
        isinstance(item, (int, float)) and item for item in denies
    ):
        series.append(("dn_t", "反补累计"))
    for key, title in series:
        values = player.get(key)
        if not isinstance(values, list) or not values:
            continue
        points = []
        for minute in minutes:
            if minute < len(values):
                points.append(f"{minute}m {fmt_k(values[minute])}")
        if points:
            bits.append(title + " " + " / ".join(points))
    return "；".join(bits)


def normalize_focus_ids(value: Any) -> list[int]:
    """把「焦点玩家」入参统一成 account_id 列表。

    同时兼容三种写法（调用方既有单场复盘的单焦点，也有监听推送的多焦点）：

    * ``None`` / 空 → ``[]``
    * 单个 ``int`` → ``[value]``
    * 任意 ``int`` 可迭代对象 → 去重后的列表（保持顺序）
    """
    if value is None:
        return []
    if isinstance(value, bool):  # bool 是 int 的子类，但不是合法账号
        return []
    if isinstance(value, int):
        return [value] if value else []
    if isinstance(value, (str, bytes)):
        return []
    result: list[int] = []
    for item in value:
        try:
            account_id = int(item)
        except (TypeError, ValueError):
            continue
        if account_id and account_id not in result:
            result.append(account_id)
    return result


def build_match_data_text(
    match: dict,
    heroes: dict[int, dict],
    items: dict[str, dict] | None = None,
    focus_account_ids: int | list[int] | tuple[int, ...] | None = None,
    include_timeline: bool = True,
    *,
    abilities: dict[int, str] | None = None,
    ability_names: dict[int, str] | None = None,
    curve_ids: list[int] | None = None,
) -> str:
    """把单场比赛整理成详尽的文本，供大模型复盘使用。

    ``focus_account_ids`` 支持传一位或多位焦点玩家（同一局里可能有多位被监听
    的玩家参战）；每位焦点玩家都会得到一份独立的「深入数据」小节。

    ``abilities`` / ``ability_names``：技能常量映射 ``{技能ID: 技能内部名}``。
    只有拿到它才能把 ``ability_upgrades_arr``（一串数字）翻译成加点顺序，
    因此这是个可选增强项，拿不到就不输出加点小节。

    ``curve_ids``：额外需要「逐分钟发育曲线」的玩家。焦点玩家默认都有，
    这里主要给「无焦点玩家时也要看两边核心的发育节奏」这种场景用。
    """
    items = items or {}
    item_index = ItemIndex(items)
    ability_map = ability_names if ability_names is not None else abilities
    players = [p for p in (match.get("players") or []) if isinstance(p, dict)]
    apply_dem_purchases(players, item_index)

    # 号位必须在渲染前统一算一次：推断要跨十个人比较同路补刀，
    # 单个 player dict 自己是看不出「这条路上谁补刀多」的。
    # 采样点按模式取：普通匹配第 10 分钟、加速模式第 5 分钟。
    lh_minute = position_lh_minute(match)
    infer_positions(players, lh_minute)

    radiant = [p for p in players if is_radiant(p.get("player_slot"))]
    dire = [p for p in players if not is_radiant(p.get("player_slot"))]
    radiant_win = bool(match.get("radiant_win"))
    winner = "天辉" if radiant_win else "夜魇"

    focus_ids = normalize_focus_ids(focus_account_ids)
    curve_id_list = normalize_focus_ids(curve_ids)

    for player in players:
        try:
            player["_kda"] = (
                (player.get("kills") or 0) + (player.get("assists") or 0)
            ) / max(1, player.get("deaths") or 0)
        except (TypeError, ValueError):
            player["_kda"] = 0.0
        player["_focus"] = bool(player.get("account_id") in focus_ids)

    focuses = [p for p in players if p.get("_focus")]

    lines: list[str] = []
    lines.append("=== 对局基本信息 ===")
    lines.append(f"match_id: {match.get('match_id')}")
    lines.append(
        f"开始时间: {fmt_timestamp(match.get('start_time'))}"
        f"（{fmt_ago(match.get('start_time'))}）"
    )
    lines.append(f"时长: {fmt_duration(match.get('duration'))}")
    lines.append(f"模式: {mode_text(match)}")
    lines.append(
        f"比分: 天辉 {match.get('radiant_score', 0)} - {match.get('dire_score', 0)} 夜魇"
        f"　获胜方: {winner}"
    )
    radiant_buyback = sum(
        len(p.get("buyback_log") or []) for p in radiant if isinstance(p, dict)
    )
    dire_buyback = sum(
        len(p.get("buyback_log") or []) for p in dire if isinstance(p, dict)
    )
    lines.append(f"一血时间: {fmt_clock(match.get('first_blood_time'))}")
    if players and all(isinstance(p.get('buyback_log'), list) for p in players):
        lines.append(f"买活次数: 天辉 {radiant_buyback}/夜魇 {dire_buyback}")
    region = match.get("region")
    cluster = match.get("cluster")
    if match.get("patch"):
        lines.append(f"补丁版本代号(patch): {match.get('patch')}")
    if region or cluster:
        lines.append(
            f"region: {region if region is not None else '未提供'}"
            f"　cluster: {cluster if cluster is not None else '未提供'}"
        )
    buildings = building_states_text(match)
    if buildings:
        lines.append("建筑存活: " + buildings)
    if match.get("average_rank"):
        lines.append(f"双方平均段位: {rank_text(match.get('average_rank'))}")
    if match.get("human_players") is not None:
        lines.append(f"真人玩家数: {match.get('human_players')}/10")
    league = match.get("leagueid")
    if league:
        lines.append(
            f"联赛对局: leagueid={league}"
            + (f"　series_id={match.get('series_id')}" if match.get("series_id") else "")
        )
    _parsed, _parsed_note = parsed_state(match)
    lines.append(f"数据完整度: {_parsed_note}")
    dem_facts = match.get("_dem_econ")
    if isinstance(dem_facts, dict) and dem_facts.get("minutes"):
        line = ("本地 DEM 经济/发育数据：净资产、累计收入/经验、补刀/反补、买活与 K/D/A；"
                "逐分钟曲线由约2.1秒 econ.csv 快照取每分钟最近样本生成。")
        if dem_facts.get("xpm_limited_by_level_cap"):
            line += " 满级玩家累计经验封顶，XPM可能偏低。"
        lines.append(line)
    integrity = match_integrity_text(match)
    if integrity:
        lines.append(integrity)

    # 阵容
    lines.append("")
    lines.append("=== 阵容 ===")
    lines.append(
        "天辉: " + ", ".join(hname(heroes, p.get("hero_id")) for p in radiant)
    )
    lines.append(
        "夜魇: " + ", ".join(hname(heroes, p.get("hero_id")) for p in dire)
    )
    picks_bans = match.get("picks_bans")
    if isinstance(picks_bans, list) and picks_bans:
        draft = []
        for entry in picks_bans:
            if not isinstance(entry, dict):
                continue
            side = "天辉" if entry.get("team") == 0 else "夜魇"
            action = "选" if entry.get("is_pick") else "禁"
            draft.append(f"{side}{action}{hname(heroes, entry.get('hero_id'))}")
        lines.append("BP 顺序: " + " → ".join(draft))

    # 经济走势
    advance = summarize_gold_advance(match)
    if advance:
        lines.append("")
        lines.append("=== 经济走势（radiant_gold_adv，正=天辉领先，负=夜魇领先）===")
        lines.append(" ".join(advance))
        peak, minute = peak_gold_advance(match)
        side = "天辉" if peak >= 0 else "夜魇"
        lines.append(f"最大领先: {side} {abs(peak) / 1000:.1f}k @ {minute} 分钟")
    xp_adv = match.get("radiant_xp_adv")
    if isinstance(xp_adv, list) and xp_adv:
        sampled = []
        for minute in range(0, len(xp_adv), 3):
            try:
                sampled.append(f"{minute}m {float(xp_adv[minute]) / 1000:+.1f}k")
            except (TypeError, ValueError):
                continue
        if sampled:
            lines.append("经验差采样（每 3 分钟）: " + " ".join(sampled))

    swing = gold_adv_metrics(match)
    if swing:
        lines.append(f"经济领先易手次数: {swing['lead_changes']} 次")
        if swing["winner_behind"] > 0:
            lines.append(
                f"最终胜方曾落后的最大幅度: {swing['winner_behind'] / 1000:.1f}k（翻盘深度）"
            )
        else:
            lines.append("最终胜方全场未曾落后（一路领先）")

    # 关键事件时间轴
    if include_timeline:
        events = summarize_objectives(match.get("objectives") or [])
        if events:
            lines.append("")
            lines.append("=== 关键事件时间轴 ===")
            lines.extend(events)

    # 对局内手打聊天：能解释「这局队内是不是出了状况」，拿不到就不占篇幅
    chat_lines = chat_text(match, heroes)
    if chat_lines:
        lines.append("")
        lines.append("=== 对局内聊天（仅手打消息）===")
        lines.extend(chat_lines)

    # 团战：带上英雄/玩家映射，才能说清「哪场团战谁先死、焦点玩家打出了什么」
    fights = summarize_teamfights(
        match.get("teamfights") or [],
        heroes=heroes,
        players=players,
        focus_ids=focus_ids,
        focus_names={
            int(p.get("account_id") or 0): str(p.get("name") or "") for p in players
        },
    )
    if fights:
        lines.append("")
        all_fights = match.get("teamfights") or []
        clustered = any(
            isinstance(item, dict) and item.get("_clustered") for item in all_fights
        )
        if clustered:
            lines.append(
                f"=== 团战（由逐次击杀/死亡事件聚类，共 {len(all_fights)} 段，列出前 12 段）==="
            )
            lines.append(
                "口径: 同一时间窗（相邻阵亡 ≤12 秒、阵亡点相距 ≤30 格、整段 ≤45 秒）内"
                "至少 3 人阵亡，或双方各 1 人在 5 秒内互换。段内**没有**服务端聚合的"
                "伤害与净经济差，只有伤亡、阵亡点位与稀有死法（买活死/被秒/临死想TP）。"
                "不要把「阵亡人数」当成「输赢」：以少换多也可能是赢的。"
            )
        else:
            lines.append(
                f"=== 团战（共 {len(all_fights)} 次，列出前 12 次）==="
            )
        lines.extend(fights)

    # 十人数据
    lines.append("")
    lines.append("=== 十人数据 ===")
    for player in sorted(players, key=lambda p: int(p.get("player_slot") or 0)):
        lines.append(_player_row(player, heroes, item_index))

    # 号位与分路：号位是推断出来的，必须把口径一并写给模型，
    # 否则它会拿「分路」自己二次换算成号位（这正是上一版出错的路径）。
    lines.append("")
    lines.append("=== 号位与分路 ===")
    lines.append(
        f"口径: 号位按「分路 + 第 {lh_minute} 分钟补刀」推断（普通匹配取第 10 分钟、"
        "加速模式取第 5 分钟）—— 同一条路上补刀多的"
        "是核心（优势路=1号位 / 劣势路=3号位），补刀少的是辅助"
        "（优势路=5号位 / 劣势路=4号位），中路=2号位。"
        "**分路不等于号位**：一条优势路上同时站着 1 号和 5 号，"
        "不要把「优势路」直接说成 1 号位，也不要拿分路反推号位；"
        "写「号位未知」的场次就照实说不知道。"
    )
    for player in players:
        detail = _lane_text(player)
        efficiency = lane_efficiency_text(player)
        if efficiency != "-":
            detail += f"　对线补刀效率 {efficiency}"
        lines.append(
            f"{('天辉' if is_radiant(player.get('player_slot')) else '夜魇')} "
            f"{hname(heroes, player.get('hero_id'))}"
            f"（{player.get('name') or player.get('account_id')}）: {detail}"
        )

    # 十人发育节奏对比（只对完整解析产物有效）
    comparison = []
    for player in sorted(players, key=lambda p: int(p.get("player_slot") or 0)):
        points = curve_points_text(player)
        if points:
            comparison.append(
                f"{('天辉' if is_radiant(player.get('player_slot')) else '夜魇')} "
                f"{hname(heroes, player.get('hero_id'))}"
                f"（{player.get('name') or player.get('account_id')}）: {points}"
            )
    if comparison:
        lines.append("")
        lines.append("=== 发育节奏节点对比（累计值，可横向比发育速度）===")
        lines.extend(comparison)

    # 同英雄分位：把「这个发挥算好还是一般」变成可核对的百分比。
    # 放在这里而不是塞进「十人数据」行尾，是为了让十行的口径说明只出现一次。
    digests = []
    for player in sorted(players, key=lambda p: int(p.get("player_slot") or 0)):
        digest = benchmark_digest(player)
        if digest:
            digests.append(
                f"{('天辉' if is_radiant(player.get('player_slot')) else '夜魇')} "
                f"{hname(heroes, player.get('hero_id'))}"
                f"（{player.get('name') or player.get('account_id')}）: {digest}"
            )
    if digests:
        lines.append("")
        lines.append(
            "=== 同英雄分位概览（拿每人与所有玩同一个英雄的玩家比，"
            "百分比 = 优于多少比例的人，越高越好；"
            "「生存」由死亡频率反向而来，越高代表死得越少）==="
        )
        lines.extend(digests)

    # 全员视野：判断「哪边视野做得好、辅助有没有干活」的直接证据
    ward_rows = []
    for player in sorted(players, key=lambda p: int(p.get("player_slot") or 0)):
        ward = summarize_wards(player, heroes)
        if ward:
            ward_rows.append(
                f"{('天辉' if is_radiant(player.get('player_slot')) else '夜魇')} "
                f"{hname(heroes, player.get('hero_id'))}"
                f"（{player.get('name') or player.get('account_id')}）: {ward}"
            )
    if ward_rows:
        lines.append("")
        lines.append("=== 视野与守卫 ===")
        lines.extend(ward_rows)

    # 焦点玩家深入数据（可能有多位：同一局里被监听的多位玩家都参战了）
    if focuses:
        lines.append("")
        lines.append("=== 焦点玩家深入数据 ===")
        if len(focuses) > 1:
            lines.append(
                f"本局共有 {len(focuses)} 位焦点玩家（都是被关注的选手），"
                "请在报告中对他们**逐一**深入点评："
                + "、".join(
                    str(p.get("name") or p.get("account_id")) for p in focuses
                )
            )
        for index, focus in enumerate(focuses, start=1):
            if len(focuses) > 1:
                lines.append("")
                lines.append(f"--- 焦点玩家 {index} ---")
            lines.extend(
                _focus_detail_lines(
                    focus, heroes, item_index, radiant_win, ability_map
                )
            )

    # 额外指定的曲线对象（无焦点玩家时也能看到指定玩家的发育走势）
    extra_curve = [
        p
        for p in players
        if int(p.get("account_id") or 0) in curve_id_list
        and not p.get("_focus")
    ]
    if extra_curve:
        lines.append("")
        lines.append("=== 指定玩家发育曲线 ===")
        for player in extra_curve:
            lines.append(
                f"{hname(heroes, player.get('hero_id'))}"
                f"（{player.get('name') or player.get('account_id')}）:"
            )
            lines.extend(
                "　" + row for row in summarize_player_curve(player)
            )

    # 解析不完整时逐项说明缺什么（与标题行走同一套判据，不会自相矛盾）
    gaps = parsed_gaps(match)
    if not _parsed:
        lines.append("")
        if gaps:
            lines.append(
                "注意: 本场解析不完整，缺少"
                + "、".join(gaps)
                + "。这几块请直接写「数据未提供」，不要用推测代替；"
                "上面已经给出的数据可以照常分析。"
            )
        else:
            lines.append(
                "注意: 本场尚未被解析，请避免对「具体时间点的决策」下结论。"
            )
    elif dem_facts:
        lines.append(
            "本地 DEM 经济数据已提供；其他来源字段只在上文实际出现时引用，"
            "不得把上文没有给出的项当作零贡献。"
        )
        if gaps:
            lines.append('其他数据缺少：' + '、'.join(gaps) + '。')
    elif match.get("_stratz"):
        # STRATZ 链路现在能给出加点（含天赋）、伤害类型分解与控制数据，
        # 但仍然**没有**逐技能命中率、塔的路名与等级、对局内聊天文本。
        # 这段护栏按「实际缺了什么」来写：写死「缺技能加点」会主动劝退模型，
        # 让它对已经摆在提示词里的加点数据避而不谈。
        missing = [gap for gap in gaps if gap in ("技能加点", "逐分钟经济曲线")]
        if missing:
            lines.append("")
            lines.append(
                "注意: 本场数据来自 STRATZ 事件流，缺少"
                + "、".join(missing)
                + "，这方面不要展开；团战、拆塔、出装与视野有真实数据，可正常分析。"
            )

    return "\n".join(lines)


def _num_or_dash(value: Any, digits: int = 1, *, suffix: str = "") -> str:
    """数值缺失时返回 ``-``，而不是把 ``None`` 伪装成 ``0``。

    ``None`` 表示「数据源没给这个字段」（例如未解析时的团战数据），
    与「确实是 0」是完全不同的语义。把它们都渲染成 0 会误导大模型
    得出「这名选手参团率为 0」这种错误结论。
    """
    if value is None or isinstance(value, bool):
        return "-"
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "-"
    if digits <= 0:
        return f"{int(round(num))}{suffix}"
    return f"{num:.{digits}f}{suffix}"


def _int_or_dash(value: Any) -> str:
    """整数缺失时返回 ``-``。"""
    if value is None or isinstance(value, bool):
        return "-"
    try:
        return str(int(value))
    except (TypeError, ValueError):
        return "-"


def _as_int(value: Any) -> int | None:
    """能转成 int 就返回，否则返回 ``None``。

    与 :func:`_int_or_dash` 的分工：那个是给「要显示成文本」的场景用的，
    这个给「要拿去做判断」的场景用 —— ``None`` 与 ``0`` 必须能区分开，
    否则「数据源没给这个字段」会被当成「确实是 0」。
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _hero_info(heroes: Any, raw_hero_id: Any) -> dict | None:
    """按一个**可能不是数字**的 ``hero_id`` 去英雄表里取一条记录。

    抽它的原因有三个，缺一个都不够（2026-10-14 第三批）：

    1. 同一段「先判 heroes 是不是 dict → 再 ``.get(hero_id)``」在本文件里有
       3 处（战绩明细、治疗明细、位置分布统计）；
    2. ``heroes.get(x)`` 里的 ``x`` 直接来自 API 的 JSON，静态类型是
       ``Any | None``，``mypy`` 会拒绝把它当 ``dict[int, dict]`` 的键
       （``[arg-type]``）；而**不能**用 ``heroes.get(x or 0)`` 绕过 ——
       ``None`` 与 ``0`` 在本项目里是两件事（0 是合法 hero_id，None 是「没这个字段」）；
    3. 上面那条纪律在 :func:`_as_int` 里已经写死了（``None``/``bool`` 一律返回
       ``None``），这里复用它，避免在三个调用点上各写一遍判断。
    """
    if not isinstance(heroes, dict):
        return None
    hero_id = _as_int(raw_hero_id)
    return heroes.get(hero_id) if hero_id is not None else None


def _pct_or_dash(value: Any, digits: int = 1) -> str:
    """把 0~1 的比例渲染成百分比；缺失时返回 ``-``。"""
    if value is None or isinstance(value, bool):
        return "-"
    try:
        return f"{float(value) * 100:.{digits}f}%"
    except (TypeError, ValueError):
        return "-"


def _match_has_timeseries(match: dict) -> bool:
    """这场比赛是否具备「逐分钟」级别的解析产物。

    两个数据源的产物形态不同，这里统一判定，避免出现「标题说已解析、
    正文说未解析」的自相矛盾：

    - **OpenDota**：解析后会给每名玩家填 ``gold_t``（逐分钟金钱）。
    - **STRATZ**：不给 ``gold_t``，但会给比赛级的 ``radiant_gold_adv`` /
      ``radiant_xp_adv`` 曲线（逐分钟经济/经验差）。

    任一存在即视为「有逐分钟数据」。注意本函数只回答「有没有逐分钟曲线」，
    「是否已解析」的对外口径统一由 :func:`_parsed_state` 给出。
    """
    if not isinstance(match, dict):
        return False
    # STRATZ：比赛级曲线
    for key in ("radiant_gold_adv", "radiant_xp_adv"):
        series = match.get(key)
        if isinstance(series, list) and series:
            return True
    # OpenDota：玩家级逐分钟金钱
    for player in match.get("players") or []:
        if isinstance(player, dict) and player.get("gold_t"):
            return True
    dem = match.get("_dem_econ")
    if isinstance(dem, dict) and dem.get("minutes") and any(
        isinstance(player, dict) and player.get("net_worth_t") and player.get("gold_t")
        and player.get("xp_t") and player.get("lh_t") and player.get("dn_t")
        for player in match.get("players") or []
    ):
        return True
    return False


def _has_timeseries(players: list[dict]) -> bool:
    """兼容旧调用点：只按玩家 ``gold_t`` 判断（OpenDota 口径）。

    新代码请优先用 :func:`_match_has_timeseries`，它同时认 STRATZ 的曲线，
    不会误判成「未解析」。
    """
    for player in players:
        if player.get("gold_t") or player.get("net_worth_t"):
            return True
    return False


def parsed_gaps(match: dict) -> list[str]:
    """列出本场**缺**的解析产物（人话），供提示词护栏逐项说明。

    和 :func:`parsed_state` 配套：那个回答「算不算已解析」，这个回答
    「缺了哪几块」。拆开是因为「缺哪块说哪块」比一句笼统的
    「尚未被解析」有用得多 —— 只缺技能加点的比赛，不应该让模型连
    团战也不敢分析。
    """
    if not isinstance(match, dict):
        return ["全部解析产物"]
    players = [p for p in (match.get("players") or []) if isinstance(p, dict)]
    gaps: list[str] = []
    has_dem_curve = bool(
        isinstance(match.get("_dem_econ"), dict)
        and match["_dem_econ"].get("minutes")
        and all(p.get("net_worth_t") and p.get("gold_t") and p.get("xp_t")
                and p.get("lh_t") and p.get("dn_t") for p in players)
    )
    if has_dem_curve:
        # 本地 DEM 路径不再直接返回空：经济曲线虽然齐了，但技能加点 / 控制时长 /
        # 参团率 / 神符 / 堆野 / 聊天 / BP 这些现有产物给不了，照实列出来。
        # 每一项都按「字段有没有真的挂上」判断，不按固定清单写死。
        def _has(check: Any) -> bool:
            return any(check(p) for p in players)

        dem_gaps: list[str] = []
        if not _has(lambda p: p.get("ability_upgrades_arr")):
            dem_gaps.append("技能加点")
        if not _has(lambda p: p.get("stuns") is not None):
            dem_gaps.append("控制时长")
        if not _has(lambda p: p.get("teamfight_participation") is not None):
            dem_gaps.append("参团率")
        if not _has(lambda p: p.get("actions_per_min") is not None):
            dem_gaps.append("操作频率(APM)")
        if not _has(lambda p: isinstance(p.get("xp_reasons"), dict) and p.get("xp_reasons")):
            dem_gaps.append("经验来源分解")
        if not _has(lambda p: p.get("rune_pickups") is not None):
            dem_gaps.append("神符拾取")
        if not _has(lambda p: p.get("camps_stacked") is not None):
            dem_gaps.append("堆野")
        if not _has(lambda p: p.get("obs_left_log") or p.get("sen_left_log")):
            dem_gaps.append("眼位被清除明细")
        if not _has(lambda p: p.get("purchase_log")):
            dem_gaps.append("装备购买时间线")
        if not _has(lambda p: p.get("is_roaming") is not None):
            dem_gaps.append("游走判定")
        if not _has(lambda p: p.get("party_size") is not None):
            dem_gaps.append("组队人数")
        if not match.get("picks_bans"):
            dem_gaps.append("BP 顺序")
        if not match.get("chat"):
            dem_gaps.append("对局内聊天")
        return dem_gaps
    if not any(p.get("gold_t") for p in players):
        gaps.append("逐分钟经济曲线")
    if not match.get("teamfights"):
        gaps.append("团战分布")
    if not any(p.get("purchase_log") for p in players):
        gaps.append("出装日志")
    if not any(p.get("obs_log") or p.get("sen_log") for p in players):
        gaps.append("视野记录")
    if not any(p.get("ability_upgrades_arr") for p in players):
        gaps.append("技能加点")
    if not match.get("objectives"):
        gaps.append("关键事件时间轴")
    return gaps


def parsed_state(match: dict) -> tuple[bool, str]:
    """统一的「解析状态」判定，返回 ``(是否已解析, 人类可读说明)``。

    这是**唯一**的解析口径，标题行与提示词正文都必须用它，否则同一条信息
    在两处会打架。判定顺序（2026-11-11 拆档）：

    1. **OpenDota 完整解析**：玩家级 ``gold_t`` 存在 → 已解析；
    2. **STRATZ 事件级解析**：``_stratz`` 且拿到了团战 / 关键事件 / 逐分钟曲线
       中的任意一项 → 已解析，但**必须在文案里写清缺什么**（STRATZ 没有
       技能加点与伤害分解）；
    3. **只有曲线**：有团队或玩家曲线，但团战、出装、视野一样都没有
       → **部分解析**，返回 False（护栏会列出缺的项）；
    4. **只剩声明**：``od_data.has_parsed`` 为真却什么都没取到 → 部分解析；
    5. 其余 → 未解析。

    第 2 档的文案以前写的是「已解析（含逐分钟曲线）」，于是 STRATZ 只给
    一条团队经济曲线时也报「已解析」，提示词里的护栏被整段跳过，模型
    照样编团战与出装 —— 这正是用户 2026-11-11 反馈的那个假象。
    """
    if not isinstance(match, dict):
        return False, "未知（无数据）"

    players = [p for p in (match.get("players") or []) if isinstance(p, dict)]
    dem = match.get("_dem_econ")
    has_dem_curve = isinstance(dem, dict) and dem.get('minutes') and all(
        p.get("net_worth_t") and p.get("gold_t") and p.get("xp_t")
        and p.get("lh_t") and p.get("dn_t") for p in players
    )
    if has_dem_curve:
        return True, (
            f"已解析（本地 DEM：{len(players)} 人经济与发育曲线，至第 {dem['minutes']} 分钟；"
            "其余缺项见缺口清单）"
        )
    has_player_curve = any(p.get("gold_t") for p in players)
    has_teamfights = bool(match.get("teamfights"))
    has_objectives = bool(match.get("objectives"))
    is_stratz = bool(match.get("_stratz"))

    # STRATZ 必须先判：它现在**也**有玩家级 gold_t（由事件流还原），
    # 若按「有 gold_t = OpenDota 完整解析」的旧顺序，会一直落到第一档，
    # 文案写成「含逐分钟曲线」而掩盖「没有技能加点/伤害分解」的事实。
    if is_stratz:
        if has_teamfights or has_objectives:
            bits = []
            if has_teamfights:
                bits.append(f"{len(match.get('teamfights') or [])} 段团战")
            if has_objectives:
                bits.append(f"{len(match.get('objectives') or [])} 条关键事件")
            detail = "、".join(bits) or "基础统计"
            # STRATZ 在 2026-11-11 之后补齐了技能加点（含天赋）与伤害/控制分解，
            # 所以这句后缀必须按**实际拿到什么**来写，不能写死。写死「无技能加点」
            # 会主动劝退模型，让它对已经有的数据避而不谈。
            extra: list[str] = []
            if any(p.get("ability_upgrades_arr") for p in players):
                extra.append("加点含天赋")
            if any(p.get("damage_inflictor") for p in players):
                extra.append("伤害与控制分解")
            if extra:
                suffix = "；另有" + "、".join(extra)
            else:
                suffix = "；缺少技能加点与伤害分解"
            return True, f"已解析（STRATZ 事件流：{detail}{suffix}）"
        if has_player_curve or _match_has_timeseries(match):
            return False, "部分解析（只有逐分钟曲线，缺团战/出装/视野）"
        return False, "未解析（仅基础统计）"

    if has_player_curve:
        dates = []
        for key in ("radiant_gold_adv", "radiant_xp_adv"):
            series = match.get(key)
            if isinstance(series, list) and series:
                dates.append(f"{len(series)} 分钟")
        detail = "含逐分钟经济/经验曲线"
        if dates:
            detail += f"（{dates[0]}）"
        return True, f"已解析（{detail}）"

    if _match_has_timeseries(match):
        return False, "部分解析（只有逐分钟曲线，缺团战/出装/视野）"

    od_data = match.get("od_data")
    if isinstance(od_data, dict) and od_data.get("has_parsed") is True:
        # 声明已解析，却没有拿到任何解析产物 —— 数据源在骗人，照实写。
        return False, "部分解析（数据源声明已解析，但未取到任何解析产物）"

    return False, "未解析（仅基础统计）"


def _focus_win(player: dict, radiant_win: bool) -> bool:
    return radiant_win if is_radiant(player.get("player_slot")) else not radiant_win


def _focus_detail_lines(
    focus: dict,
    heroes: dict[int, dict],
    item_index: ItemIndex,
    radiant_win: bool,
    ability_names: dict[int, str] | None = None,
    *,
    curve_step: int = 3,
) -> list[str]:
    """生成一位焦点玩家的「深入数据」小节。

    这里的原则是**把解析产物榨干**：凡是能影响「这名玩家打得怎么样」判断的
    字段，只要数据源给了，就都翻成可读文本喂进去。整段都是「有则输出、
    无则跳过」，所以未解析的比赛不会出现半截空小节。

    ⚠️ **「没给」绝不能渲染成「0」**。实测踩过：伤害三件套用 ``or 0`` 兜底，
    未解析的对局就变成「建筑伤害 0」，模型照着写出「零推进贡献」这种负面评价。
    因此：缺失一律 ``-``，真 0 才写 ``0``；一整行全是 ``-`` 的行干脆不出。

    但有几类字段**故意不渲染** —— 本仓库钉不死它们的口径，而猜错会被报告
    原样写成结论：

    * ``lane_kills``：看着像「对线期击杀」，样本 ``8995536921`` 却两边都对不上
      —— Ogre Magi 全场只有 4 个人头却记了 ``lane_kills=17``；Meepo 第 10 分钟
      已经补了 53 刀，``lane_kills`` 却只有 28。既不是人头也不是对线补刀，
      在没有能证伪的口径之前不写。
    * ``lane_pos`` / ``obs`` / ``sen`` 坐标网格：用夜魇（基地在右上）与天辉
      （基地在左下）两组玩家的坐标重心验证过，两边半区分不开，坐标约定拿不到
      证据，换算成「他 60% 时间在自家野区」这种话就是编的。
    * ``runes`` / ``runes_log`` 的符文**类型**：见 :func:`rune_times_text`，
      只输出时间点。
    * ``permanent_buffs``：``permanent_buff`` 是引擎内部 id，样本里出现过
      2/12/16/22 四种取值，没有可信对照表；神杖/魔晶/月之碎片几个已知的
      已经由 ``aghanims_scepter`` 等专用字段渲染过了。
    """
    lines: list[str] = []
    lines.append(
        f"玩家: {focus.get('name') or focus.get('account_id')}（account_id={focus.get('account_id')}）"
    )
    lines.append(
        f"英雄: {hname(heroes, focus.get('hero_id'))}　结果: "
        f"{'胜' if _focus_win(focus, radiant_win) else '负'}"
    )
    lines.append(
        f"K/D/A {focus.get('kills')}/{focus.get('deaths')}/{focus.get('assists')} "
        f"（KDA {focus.get('_kda'):.2f}）　等级 {focus.get('level')}"
    )
    lines.append(
        f"GPM {focus.get('gold_per_min')} / XPM {focus.get('xp_per_min')} "
        f"净经济 {fmt_num(focus.get('net_worth') or focus.get('total_gold') or 0)} "
        f"补刀 {focus.get('last_hits')} 反补 {focus.get('denies')}"
    )
    # 伤害三件套：**「没给」必须与「确实是 0」分开**。
    # 未解析的对局里这三个字段数据源根本不返回（实测 9033548881：OpenDota 已解析，
    # 而 STRATZ 通道未解析，字段缺失），早期实现用 `or 0` 兜底，于是渲染出
    # 「建筑伤害 0」—— 模型把假 0 当真，写出「零推进贡献 / 没能对建筑造成伤害」
    # 这类负面评价，挤掉了真正的原因。现在缺失一律是 `-`，真 0 才写 0；
    # 三个都缺失时整行不输出（不给「没数据」留任何被点评的把手）。
    hero_damage = fmt_num(focus.get("hero_damage"))
    tower_damage = fmt_num(focus.get("tower_damage"))
    healing = fmt_num(focus.get("hero_healing"))
    if "-" != hero_damage or "-" != tower_damage or "-" != healing:
        lines.append(
            f"英雄伤害 {hero_damage} 建筑伤害 {tower_damage} 治疗 {healing}"
        )
    # 下面两行同理：未解析时它们会退化成「参团率 - 控制时长 - 击杀建筑 - 击杀肉山 -」
    # 与一整行 `-`。整行都没有真数据时不出这一行 —— 否则模型会对着 `-` 写
    # 「他本场基本没做视野 / 抢符堆野都没做」，那是把「没数据」当成「没做」。
    tf_part = _pct_or_dash(focus.get("teamfight_participation"))
    stun_part = _num_or_dash(focus.get("stuns"), 1, suffix="s")
    tower_kills = _int_or_dash(focus.get("towers_killed"))
    roshan_kills = _int_or_dash(focus.get("roshans_killed"))
    if any(v != "-" for v in (tf_part, stun_part, tower_kills, roshan_kills)):
        lines.append(
            f"参团率 {tf_part} 控制时长 {stun_part} "
            f"击杀建筑 {tower_kills} 击杀肉山 {roshan_kills}"
        )
    ward_fields = [
        ("假眼", _int_or_dash(focus.get("obs_placed"))),
        ("真眼", _int_or_dash(focus.get("sen_placed"))),
        ("堆野", _int_or_dash(focus.get("camps_stacked"))),
        ("吃符", _int_or_dash(focus.get("rune_pickups"))),
        ("信使击杀", _int_or_dash(focus.get("courier_kills"))),
    ]
    if any(value != "-" for _label, value in ward_fields):
        lines.append(" ".join(f"{label} {value}" for label, value in ward_fields))
    lines.append(
        f"位置: {_lane_text(focus)}　"
        f"补刀效率 {lane_efficiency_text(focus)}"
    )
    # 操作频率：APM 高通常意味着更主动（也可能只是无效操作），交给模型结合
    # 参团率与击杀一起判断，这里只给数字。
    apm = _as_int(focus.get("actions_per_min"))
    if apm is not None:
        lines.append(f"操作频率(APM): {apm}")

    # ---- 同英雄分位：全篇唯一的外部参照系 --------------------------
    bench = benchmark_text(focus)
    if bench:
        lines.append(
            "同英雄分位（拿他与所有玩同一个英雄的玩家比，百分比 = 优于多少比例的人，"
            "越高越好；「死亡频率」已按「越低越好」反向）: " + bench
        )

    # ---- 经济与经验：钱和经验到底从哪来 ------------------------------
    gold_from = _breakdown_text(focus.get("gold_reasons"), 6, labels=GOLD_REASONS)
    if gold_from:
        lines.append("经济来源分解: " + gold_from)
    xp_from = _breakdown_text(focus.get("xp_reasons"), 5, labels=XP_REASONS)
    if xp_from:
        lines.append("经验来源分解: " + xp_from)
    money_bits = []
    for label, key in (
        ("总金钱", "total_gold"),
        ("总经验", "total_xp"),
        ("已花费", "gold_spent"),
        ("未花费", "gold"),
        ("野怪击杀", "neutral_kills"),
        ("堆野", "camps_stacked"),
        ("吃符", "rune_pickups"),
    ):
        value = focus.get(key)
        if value is not None:
            money_bits.append(f"{label} {fmt_num(value)}")
    if money_bits:
        lines.append("　".join(money_bits))
    farm = farm_detail_text(focus)
    if farm:
        lines.append(farm)

    # ---- 输出 / 承伤构成：判断「他到底在打谁、被谁打」----------------
    dealt_by_ability = _breakdown_text(
        focus.get("damage_inflictor"), 6, labeler=ability_label
    )
    if dealt_by_ability:
        lines.append("输出构成（按技能，null 为普攻）: " + dealt_by_ability)
    dealt_by_target = _breakdown_text(
        focus.get("damage"), 6, labeler=lambda k: unit_label(heroes, k)
    )
    if dealt_by_target:
        lines.append("输出构成（按目标单位）: " + dealt_by_target)
    hero_matrix = summarize_damage_targets(focus, heroes, limit=5)
    if hero_matrix:
        lines.append("对英雄伤害明细: " + hero_matrix)
    taken_from = _breakdown_text(
        focus.get("damage_taken"), 6, labeler=lambda k: unit_label(heroes, k)
    )
    if taken_from:
        lines.append("承伤构成（按来源单位）: " + taken_from)
    taken_by_ability = _breakdown_text(
        focus.get("damage_inflictor_received"), 6, labeler=ability_label
    )
    if taken_by_ability:
        lines.append("承伤构成（按技能）: " + taken_by_ability)
    max_hit = focus.get("max_hero_hit")
    if isinstance(max_hit, dict) and max_hit.get("value"):
        lines.append(
            f"单次最高英雄伤害 {fmt_num(max_hit.get('value'))}"
            f"（{fmt_clock(max_hit.get('time'))}，"
            f"{ability_label(max_hit.get('inflictor'))} → "
            f"{hname_by_npc(heroes, max_hit.get('key'))}）"
        )
    healing = healing_breakdown(focus, heroes)
    if healing:
        lines.append(healing)

    # ---- 击杀网络 -------------------------------------------------
    killed = focus.get("killed")
    if isinstance(killed, dict):
        hero_kills = {
            k: v
            for k, v in killed.items()
            if str(k).startswith("npc_dota_hero_")
        }
        if hero_kills:
            ordered = sorted(
                hero_kills.items(), key=lambda kv: (-int(kv[1]), str(kv[0]))
            )
            lines.append(
                "击杀记录: "
                + "、".join(f"{hname_by_npc(heroes, k)}×{v}" for k, v in ordered)
            )
    killed_by = summarize_killed_by(focus, heroes, 5)
    if killed_by:
        lines.append("被谁击杀: " + killed_by)
    kill_log = summarize_kill_log(focus, heroes)
    if kill_log:
        lines.append("击杀时间线: " + kill_log)
    multi = summarize_multi_kills(focus)
    if multi:
        lines.append("连杀记录: " + multi)

    # ---- 生存能力 -------------------------------------------------
    dead_time = dead_time_text(focus)
    if dead_time != "-":
        lines.append("阵亡+复活耗时: " + dead_time)

    # ---- 视野 -----------------------------------------------------
    wards = summarize_wards(focus, heroes)
    if wards:
        lines.append("视野: " + wards)
    ward_economy = ward_economy_text(focus)
    if ward_economy:
        lines.append(ward_economy)
    runes = rune_times_text(focus)
    if runes:
        lines.append(runes)

    # ---- 技能与道具 ------------------------------------------------
    build = summarize_ability_build(focus, ability_names)
    if build:
        lines.append("技能加点顺序: " + build)
    # 「技能使用次数」与「技能施放明细」信息重叠：后者带「对英雄成交次数」，
    # 是前者的超集。有明细就不再重复一遍总数。
    if not focus.get("ability_casts"):
        ability_uses = summarize_ability_uses(focus, 8)
        if ability_uses:
            lines.append("技能使用次数: " + ability_uses)
    ability_targets = focus.get("ability_targets")
    if isinstance(ability_targets, dict) and ability_targets:
        bits = []
        for ability, victims in list(ability_targets.items())[:4]:
            if not isinstance(victims, dict) or not victims:
                continue
            top = sorted(
                ((str(k), v) for k, v in victims.items()),
                key=lambda kv: -float(kv[1] or 0),
            )[0]
            bits.append(
                f"{ability_label(ability)} 主要给 {unit_label(heroes, top[0])}×{top[1]}"
            )
        if bits:
            lines.append("技能施放对象: " + "、".join(bits))
    item_uses = summarize_item_uses(focus, 8)
    if item_uses:
        lines.append("道具使用次数: " + item_uses)
    hero_hits = _breakdown_text(focus.get("hero_hits"), 6, labeler=ability_label)
    if hero_hits:
        lines.append("技能命中英雄次数（按技能）: " + hero_hits)

    # ---- STRATZ 独有数据（OpenDota 给不了这些字段）------------------
    # 整段逐项判空：OpenDota 链路上这些键根本不存在，硬写会渲染出一排
    # 「-」，反而让模型以为「他确实没做这些」。
    damage_type = _breakdown_text(focus.get("damage_by_type"), 4)
    if damage_type:
        lines.append("输出类型构成: " + damage_type)
    taken_type = _breakdown_text(focus.get("damage_taken_by_type"), 4)
    if taken_type:
        lines.append("承伤类型构成: " + taken_type)
    control = control_breakdown(focus)
    if control:
        lines.append(control)
    talents = summarize_talent_picks(focus)
    if talents:
        lines.append("天赋选择: " + talents)
    casts = summarize_ability_casts(focus)
    if casts:
        lines.append("技能施放明细: " + casts)
    farm_sources = farm_sources_text(focus)
    if farm_sources:
        lines.append("野区与建筑收益: " + farm_sources)
    actions = action_report_text(focus)
    if actions:
        lines.append("地图动作: " + actions)
    profile = stratz_profile_text(focus)
    if profile:
        lines.append("表现指标: " + profile)

    # ---- 装备 -----------------------------------------------------
    neutral_items = summarize_neutral_items(focus, item_index)
    if neutral_items:
        lines.append("中立物品获取: " + neutral_items)
    buybacks = focus.get("buyback_log")
    if isinstance(buybacks, list) and buybacks:
        lines.append(
            "买活时间: "
            + "、".join(
                fmt_clock(item.get("time"))
                for item in buybacks
                if isinstance(item, dict)
            )
        )
    major_timeline = summarize_item_timeline(focus, item_index, min_cost=2000)
    if major_timeline:
        lines.append("关键装备时间线（≥2000 金币）: " + major_timeline)
    all_timeline = summarize_item_timeline(focus, item_index, min_cost=500)
    if all_timeline and all_timeline != major_timeline:
        lines.append("全部装备时间线（≥500 金币）: " + all_timeline)

    # ---- 逐分钟发育曲线 --------------------------------------------
    curve = summarize_player_curve(focus, curve_step)
    if curve:
        lines.append("逐分钟发育曲线（每 %d 分钟采样）:" % curve_step)
        lines.extend("　" + row for row in curve)

    # ---- 行动节奏 -------------------------------------------------
    pings = focus.get("pings")
    if pings is not None:
        lines.append(f"信号打点次数: {pings}")
    return lines


# ----------------------------------------------------------------------
# 玩家资料 / 英雄统计
# ----------------------------------------------------------------------
def summarize_hero_history(hero_rows: list[dict], min_games: int = 1) -> list[dict]:
    """把 ``/players/{id}/heroes`` 的结果精简成有实际对局的英雄列表。

    Returns:
        形如 ``[{"hero_id": 48, "games": 12, "win": 7, "winrate": 58.3}, ...]``，
        按场次倒序。
    """
    rows: list[dict] = []
    for row in hero_rows or []:
        if not isinstance(row, dict):
            continue
        games = int(row.get("games") or 0)
        if games < min_games:
            continue
        wins = int(row.get("win") or 0)
        rows.append(
            {
                "hero_id": int(row.get("hero_id") or 0),
                "games": games,
                "win": wins,
                "winrate": wins / games * 100 if games else 0.0,
                "last_played": int(row.get("last_played") or 0),
            }
        )
    rows.sort(key=lambda item: item["games"], reverse=True)
    return rows


def format_hero_stats(
    player_name: str,
    hero_rows: list[dict],
    heroes: dict[int, dict],
    top: int = 12,
) -> str:
    """按英雄维度展示玩家统计（**生涯累计口径**）。

    .. note::
        命令层已改用 :mod:`dota_pool` 的版本口径（只看当前版本、含加速模式），
        本函数保留给「确实要看生涯累计」的场景与既有测试。
        直接拿 ``/players/{id}/heroes`` 的默认返回有两个坑：不认版本、
        且 OpenDota 默认把加速模式整套丢掉（详见
        :meth:`dota_api.OpenDotaClient.get_player_heroes`）。

    这里**不展示「最近使用」**：唯一的时间来源是 ``/players/{id}/heroes``
    的 ``last_played``，而该字段实测系统性陈旧（见 :func:`recent_hero_usage`
    的说明），照抄会把「昨天刚打过」的英雄标成「3 年前用过」。
    要近期时效请走 :func:`recent_hero_usage`（需要近期对局列表）。
    """
    rows = summarize_hero_history(hero_rows)
    if not rows:
        return f"没有查询到 {player_name} 的英雄使用记录。"

    total_games = sum(row["games"] for row in rows)
    lines = [
        f"🦸 {player_name} 的英雄统计（共 {len(rows)} 个英雄、{total_games} 场有效对局）",
        "",
    ]
    for index, row in enumerate(rows[:top], start=1):
        lines.append(
            f"{index:>2}. {hname(heroes, row['hero_id'])}　{row['games']} 场 "
            f"{row['win']} 胜　胜率 {row['winrate']:.1f}%"
        )
    if len(rows) > top:
        lines.append(f"... 以及另外 {len(rows) - top} 个英雄")
    return "\n".join(lines)


# ----------------------------------------------------------------------
# 英雄版本胜率（「轮椅」榜）
# ----------------------------------------------------------------------

#: 官方英雄定位 → 中文。取值就是 ``/heroStats`` 里的 ``roles``。
HERO_ROLE_ZH: dict[str, str] = {
    "Carry": "核心",
    "Support": "辅助",
    "Initiator": "先手",
    "Durable": "耐久",
    "Disabler": "控制",
    "Nuker": "爆发",
    "Escape": "灵动",
    "Pusher": "推进",
}

#: 主属性 → 中文。Dota 现在还有「全才」英雄（``all``）。
HERO_ATTR_ZH: dict[str, str] = {
    "str": "力量",
    "agi": "敏捷",
    "int": "智力",
    "all": "全才",
}

#: 口语位置词 → 内部类目。
#:
#: .. warning::
#:   ``roles`` 是**官方英雄定位**，不是分路统计。用它推位置只能是近似：
#:   带 ``Carry`` 的通常走 1/2 号位、带 ``Support`` 的通常走 4/5 号位，
#:   但一个常年打辅助的力量英雄同样带 ``Durable``，会被归进「三号位」。
#:   所以报告里必须写明这是「按官方定位近似」，不能让人当成分路数据。
POSITION_ALIASES: dict[str, tuple[str, ...]] = {
    "core": (
        "核心", "大哥", "1号位", "一号位", "2号位", "二号位", "中单", "carry", "c位",
    ),
    "offlane": ("三号位", "3号位", "劣单", "上单", "offlane", "前排", "肉盾"),
    "support": (
        "辅助", "酱油", "4号位", "四号位", "5号位", "五号位", "support", "挂件",
    ),
}

#: 内部类目 → 给人看的名字
POSITION_LABELS: dict[str, str] = {
    "core": "核心（1/2 号位）",
    "offlane": "三号位",
    "support": "辅助（4/5 号位）",
}


def fmt_wan(value: Any) -> str:
    """把大数字缩写成「49.3 万」（中文场景比 ``k`` 好读）。"""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "-"
    if abs(num) >= 10000:
        return f"{num / 10000:.1f} 万"
    return f"{num:.0f}"


def match_position(text: str) -> str:
    """认出参数里的位置词，返回 ``core`` / ``offlane`` / ``support``。

    只做**整词**匹配（去掉空白后与别名完全相等）。不这样做的话，
    「中」这种单字会把玩家昵称咬掉一块 —— 而这个参数位也可能是昵称。
    """
    token = "".join(str(text or "").split()).lower()
    if not token:
        return ""
    for position, aliases in POSITION_ALIASES.items():
        if token in aliases:
            return position
    return ""


def _in_position(roles: list[str], position: str) -> bool:
    """按官方定位粗略判断英雄是否属于某个位置类目。

    用**互斥**判定，而不是「挂了某个标签就算」：官方 ``roles`` 里不少英雄同时
    挂着 ``Carry`` 与 ``Support``（骷髅王两个都有），只看「含 Carry」会让两边
    的榜单混进同一个英雄。这里要求标签**不冲突**才收 —— 宁可漏掉几个打法兼容
    的英雄，也不能把辅助英雄摆进核心榜榜首。
    """
    if not position:
        return True
    values = {str(role) for role in (roles or [])}
    is_carry = "Carry" in values
    is_support = "Support" in values
    if position == "core":
        return is_carry and not is_support
    if position == "support":
        return is_support and not is_carry
    if position == "offlane":
        # 三号位没有对应标签，只能用「耐久 / 先手」近似；
        # 带核心或辅助标签的一律排除，否则幽鬼会被当成三号位。
        return (
            ("Durable" in values or "Initiator" in values)
            and not is_carry
            and not is_support
        )
    return True


#: 趋势至少要多少样本才给结论。几百场的胜率波动纯属噪声，
#: 拿去说「某某正在变强」会误导人。
TREND_MIN_SAMPLES = 200


def hero_meta_rows(
    hero_stats: list[dict],
    *,
    position: str = "",
    min_pick: int | None = None,
) -> tuple[list[dict], dict[str, Any]]:
    """把 ``/heroStats`` 的原始行整理成可排序的榜单行。

    只使用 ``pub_pick`` / ``pub_win``（全分段公开对局）与它们的逐日趋势。

    .. note::
       接口还带 ``1_pick`` … ``7_pick`` 这套**分档**字段，但项目里**不启用**：
       实测各档的样本分布与真实天梯分布对不上（且第 8 档恒为 0），
       编号到段位的映射无法验证。与其猜一个映射去误导人，不如不用。

    Args:
        hero_stats: ``/heroStats`` 的原始返回。
        position: ``core`` / ``offlane`` / ``support``，空串表示不过滤。
        min_pick: 最小场次门槛；``None`` 或 ``<=0`` 表示按样本中位数自适应
            （版本刚发布时总样本会骤降，写死门槛会出空榜）。

    Returns:
        ``(rows, meta)``。``rows`` 按胜率降序；``meta`` 是口径信息，供渲染与
        提示词标注使用。
    """
    rows: list[dict] = []
    for raw in hero_stats or []:
        if not isinstance(raw, dict):
            continue
        hero_id = _as_int(raw.get("id"))
        if hero_id is None:
            continue
        roles = [str(role) for role in (raw.get("roles") or [])]
        if not _in_position(roles, position):
            continue
        pick = int(raw.get("pub_pick") or 0)
        win = int(raw.get("pub_win") or 0)
        if pick <= 0:
            continue

        wins_trend = [int(value or 0) for value in (raw.get("pub_win_trend") or [])]
        picks_trend = [int(value or 0) for value in (raw.get("pub_pick_trend") or [])]
        recent_winrate: float | None = None
        trend: float | None = None
        if len(wins_trend) >= 4 and len(picks_trend) == len(wins_trend):
            recent_pick = sum(picks_trend[-3:])
            recent_win = sum(wins_trend[-3:])
            early_pick = sum(picks_trend[:-3])
            early_win = sum(wins_trend[:-3])
            if recent_pick >= TREND_MIN_SAMPLES and early_pick >= TREND_MIN_SAMPLES:
                recent_winrate = recent_win / recent_pick
                trend = recent_winrate - early_win / early_pick

        rows.append(
            {
                "hero_id": hero_id,
                "npc": str(raw.get("name") or ""),
                "english_name": str(raw.get("localized_name") or ""),
                "roles": roles,
                "attr": str(raw.get("primary_attr") or ""),
                "pick": pick,
                "win": win,
                "winrate": win / pick,
                "recent_winrate": recent_winrate,
                "trend": trend,
            }
        )

    picks_sorted = sorted(row["pick"] for row in rows)
    median = picks_sorted[len(picks_sorted) // 2] if picks_sorted else 0
    if min_pick is None or int(min_pick) <= 0:
        # 中位数的 10%：剔掉「两万场」这种冷门小样本，同时保住主流英雄。
        # 写死绝对量的门槛（例如 2 万场）会在版本刚发布时出空榜，
        # 所以再压一个 200 场的绝对下限，随样本总量自动缩放。
        threshold = max(200, int(median * 0.1))
        threshold_source = "auto"
    else:
        threshold = int(min_pick)
        threshold_source = "config"

    kept = [row for row in rows if row["pick"] >= threshold]
    kept.sort(key=lambda row: (-row["winrate"], -row["pick"]))
    meta: dict[str, Any] = {
        "window_days": 7,
        "threshold": threshold,
        "threshold_source": threshold_source,
        "median_pick": median,
        "heroes_total": len(hero_stats or []),
        "heroes_pool": len(rows),
        "heroes_kept": len(kept),
        "total_pick": sum(row["pick"] for row in kept),
        "position": position,
    }
    return kept, meta


def hero_meta_note(meta: dict[str, Any], patch: dict | None = None) -> str:
    """渲染口径说明（含版本号与「窗口混版本」提醒）。"""
    days = int(meta.get("window_days") or 7)
    total_pick = int(meta.get("total_pick") or 0)
    # 位置过滤时「过门槛数 / 全部英雄数」会误导（分母是全英雄），
    # 所以分母用位置内的候选数。
    pool = int(meta.get("heroes_pool") or meta.get("heroes_total") or 0)
    parts = [
        f"📊 口径：最近 {days} 天全分段公开对局",
        f"{meta.get('heroes_kept', 0)}/{pool} 个英雄过门槛",
        f"约 {fmt_wan(total_pick / 10)}场",
    ]
    position = str(meta.get("position") or "")
    if position:
        parts.append(f"位置：{POSITION_LABELS.get(position, position)}")

    threshold = int(meta.get("threshold") or 0)
    source = str(meta.get("threshold_source") or "auto")
    if source == "config":
        gate = f"门槛 ≥ {fmt_wan(threshold)}场（配置）"
    else:
        gate = f"门槛 ≥ {fmt_wan(threshold)}场（按样本中位数自适应）"

    lines = ["　· ".join(parts), f"　{gate}"]

    # ⚠️ 统计窗口是「滚动 7 天」，不是按补丁切 —— 补丁刚发布时窗口里混着旧版本
    patch_name = str((patch or {}).get("name") or "")
    patch_date = str((patch or {}).get("date") or "")
    if patch_name:
        fresh = _patch_age_days(patch_date)
        if fresh is not None and fresh < days:
            lines.append(
                f"　⚠️ 补丁 {patch_name} 才发布 {fresh} 天，而统计窗口是最近 {days} 天，"
                "数据里混着上个版本的对局，只作参考。"
            )
    return "\n".join(lines)


def _patch_age_days(patch_date: str) -> int | None:
    """补丁发布日期距今天数；解析不了返回 ``None``（不猜）。"""
    text = str(patch_date or "").strip()
    if not text:
        return None
    # 这里原先还有一个**函数内的 `import datetime`**，把文件顶部那个同名的
    # 模块级 import 遮住了 —— 于是顶部那行「看起来没人用」（F401）、这一行
    # 「重定义了一个没被用过的名字」（F811）。两处都由 `ruff` 在引入当天抓出
    # （2026-10-14 第三批）。删掉这个局部 import，顶部的就变成正常使用。
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d"):
        try:
            when = datetime.datetime.strptime(text[: len(fmt) + 6], fmt).replace(
                tzinfo=datetime.timezone.utc
            )
        except ValueError:
            continue
        delta = datetime.datetime.now(datetime.timezone.utc) - when
        return max(0, int(delta.total_seconds() // 86400))
    return None


def hero_meta_label(row: dict, heroes: dict[int, dict] | None = None) -> str:
    """英雄显示名：优先用已本地化的常量表，回退到接口自带的英文名。"""
    if heroes:
        name = hname(heroes, row.get("hero_id"))
        if name and not name.startswith("英雄#"):
            return name
    return str(row.get("english_name") or f"英雄#{row.get('hero_id')}")


def _hero_meta_line(row: dict, heroes: dict[int, dict] | None, index: int) -> str:
    """榜单的一行：`` 1. 冥魂大帝　54.9%　50.6 万场　力量·核心/耐久　↑0.3``"""
    roles = "/".join(
        HERO_ROLE_ZH.get(role, role) for role in (row.get("roles") or [])[:3]
    )
    tags = "·".join(
        part
        for part in (
            HERO_ATTR_ZH.get(row.get("attr") or "", ""),
            roles,
        )
        if part
    )
    trend = row.get("trend")
    if trend is None:
        trend_text = ""
    else:
        delta = trend * 100
        if abs(delta) < 0.2:
            trend_text = "　→持平"
        else:
            arrow = "↑" if delta > 0 else "↓"
            trend_text = f"　{arrow}{abs(delta):.1f}"
    return (
        f"{index:>2}. {hero_meta_label(row, heroes)}　{row['winrate'] * 100:.1f}%"
        f"　{fmt_wan(row['pick'])}场"
        + (f"　{tags}" if tags else "")
        + trend_text
    )


def format_hero_meta_board(
    rows: list[dict],
    meta: dict[str, Any],
    heroes: dict[int, dict] | None = None,
    *,
    patch: dict | None = None,
    top: int = 10,
    hot_top: int = 5,
    cold_top: int = 5,
) -> str:
    """渲染「版本轮椅榜」：胜率最高 + 热门里最横的 + 垫底的。

    Args:
        rows: :func:`hero_meta_rows` 的输出（已按胜率降序）。
        meta: 同上的口径信息。
        heroes: 英雄常量表（用于中文名）。
        patch: 最新补丁信息，用来标注版本号。
        top: 胜率榜长度。
        hot_top: 「热门里最横的」条数。
        cold_top: 「悠着点」条数，``0`` 表示不显示。
    """
    if not rows:
        return "没有拿到英雄版本数据（数据源可能暂时不可用），稍后再试。"

    position = str(meta.get("position") or "")
    patch_name = str((patch or {}).get("name") or "")
    title = f"🏆 版本轮椅榜 · {patch_name}" if patch_name else "🏆 版本轮椅榜"
    if position:
        title += f"（{POSITION_LABELS.get(position, position)}）"

    lines = [title, hero_meta_note(meta, patch), ""]

    hottest = rows[:top]
    lines.append(f"【胜率最高 TOP {len(hottest)}】")
    for index, row in enumerate(hottest, start=1):
        lines.append(_hero_meta_line(row, heroes, index))

    # 「悠着点」要保住「真正的垫底」这个语义，所以**先算它**，再让「热门」避开它。
    # 反过来（热门先挑、垫底再避开热门）会出问题：位置筛选后池子本来就小
    # （三号位只过门槛 15 个），「热门」那段会把整个池子都扫进去，于是一批
    # 胜率 44~46% 的英雄同时出现在「热门里最横的」和「悠着点」两段 —— 用户
    # 看到同一批名字被两头点名，只会觉得榜单坏了。谁更该说真话？
    # 「悠着点」的职责就是点名最差的三个，让位给「热门」就等于说谎。
    shown = {row["hero_id"] for row in hottest}
    cold: list[dict] = []
    if cold_top > 0:
        cold = [row for row in rows if row["hero_id"] not in shown][-cold_top:]
        cold.reverse()
        shown |= {row["hero_id"] for row in cold}

    # 「轮椅」的本义是「大家都在玩、而且真的能赢」：只看胜率会把
    # 冷门绝活英雄（样本小、胜率高）顶上榜首，那不是轮椅。这里从**场次最高**
    # 的一批里再筛胜率，两层都满足才是真·轮椅。
    hot: list[dict] = []
    hot_pool_size = 0
    if hot_top > 0:
        hot_pool_size = max(15, len(rows) // 5)
        by_pick = sorted(rows, key=lambda row: -row["pick"])[:hot_pool_size]
        hot = [row for row in by_pick if row["hero_id"] not in shown]
        hot.sort(key=lambda row: -row["winrate"])
        hot = hot[:hot_top]

    if hot:
        lines.append("")
        # 池子本身不到扫描条数时，说「场次前 N 名」会让人以为还有更热门的没被算进来
        scope = (
            f"全部 {len(rows)} 个过门槛英雄"
            if hot_pool_size >= len(rows)
            else f"场次前 {hot_pool_size} 名"
        )
        lines.append(f"【热门里最横的】（{scope}中胜率最高）")
        for index, row in enumerate(hot, start=1):
            lines.append(_hero_meta_line(row, heroes, index))

    if cold:
        lines.append("")
        lines.append("【悠着点】（胜率垫底，非绝活慎选）")
        for index, row in enumerate(cold, start=1):
            lines.append(_hero_meta_line(row, heroes, index))

    return "\n".join(lines).rstrip()


def format_hero_meta_footer(meta: dict[str, Any]) -> str:
    """榜单尾部提示（告诉用户还能怎么用）。"""
    return (
        "💡 想按位置看，用 `/d2 轮椅 辅助`（或 核心 / 三号位）；\n"
        "想看自己该练哪个，用 `/d2 轮椅 我`（或 `/d2 轮椅 <昵称>`）。"
    )


#: 判断「最近还在玩」的天数门槛
RECENT_PLAY_DAYS = 30

#: 「他玩过这个英雄」至少要几场才算有效样本。低于此的只作参考，
#: 不能据此下「他擅长 / 不擅长」的结论（1 场 100% 和 1 场 0% 都不是信息）。
MIN_HERO_SAMPLE_GAMES = 3


def recent_hero_usage(
    matches: list[dict], days: int = RECENT_PLAY_DAYS
) -> tuple[dict[int, int], dict[int, int]]:
    """从**近期对局列表**统计每个英雄的出场次数与最近一次开赛时间。

    Returns:
        ``(counts, latest)``：``counts[hero_id]`` 是出场次数，
        ``latest[hero_id]`` 是最近一次开赛时间戳。``days <= 0`` 表示不按时间过滤。

    **为什么不用 ``/players/{id}/heroes`` 的 ``last_played``**（实测取证）：
    该字段**系统性陈旧**，不能用来判断「最近还在玩吗」。实测账号 153659639
    近 20 场打过的 18 个英雄，池内 ``last_played`` **全部**早于实际出场
    （主宰的真实最近出场是 2026-09-13，池内写 2024-07-26），整个池子里
    最新的 ``last_played`` 停在 69 天前 —— 而那个账号三天前还在打。
    用它分类会把当下最常玩的英雄判成「很久没动」，进而给出反向建议。

    近期对局是我们自己拉的，时间取自比赛本身的 ``start_time``，
    以它为准才是可辩护的口径。
    """
    counts: dict[int, int] = {}
    latest: dict[int, int] = {}
    now = time.time()
    for match in matches or []:
        hero_id = _as_int(match.get("hero_id"))
        if hero_id is None:
            continue
        start = int(match.get("start_time") or 0)
        if days > 0 and start and (now - start) > days * 86400:
            continue
        counts[hero_id] = counts.get(hero_id, 0) + 1
        if start > latest.get(hero_id, 0):
            latest[hero_id] = start
    return counts, latest

#: 从主力英雄推断玩家偏好时，一个标签至少要在几个英雄上出现
ROLE_HINT_MIN = 2


def _player_role_hints(
    pool: list[dict], heroes: dict[int, dict] | None, limit: int = 8
) -> set[str]:
    """从主力英雄的官方定位反推玩家偏好标签。

    一个英雄的 ``roles`` 不能说明什么（很多英雄横跨好几种定位），但**一批**
    主力英雄反复出现的标签（≥ :data:`ROLE_HINT_MIN` 个）就足以说明他平时
    在玩哪一类。
    """
    counter: dict[str, int] = {}
    for row in (pool or [])[:limit]:
        info = _hero_info(heroes, row.get("hero_id")) or {}
        for role in info.get("roles") or []:
            key = str(role)
            counter[key] = counter.get(key, 0) + 1
    return {role for role, count in counter.items() if count >= ROLE_HINT_MIN}


def pick_heroes_for_player(
    meta_rows: list[dict],
    hero_rows: list[dict],
    matches: list[dict],
    heroes: dict[int, dict] | None = None,
    *,
    top: int = 3,
    board_size: int = 30,
) -> str:
    """规则版推荐：在版本强势英雄里，按「他已经会什么」挑几个出来。

    这是大模型不可用时的降级方案，只做**数据交叉**、不做主观解读：

    * **已经在玩**：他玩过 ≥3 场，且出现在近期对局里；
    * **会玩但没动了**：玩过 ≥3 场，但近期对局里没出现；
    * **没玩过但定位相近**：版本榜靠前，且官方定位与他主力英雄的标签有交集。

    三类都只在版本榜 ``board_size`` 名以内挑，不碰榜外英雄 —— 与提示词里
    对模型的要求共用同一条口径。全空时返回空串，由调用方决定怎么措辞。

    「近期」以 :func:`recent_hero_usage` 从 ``matches`` 现算，**不用**
    ``/players/{id}/heroes`` 的 ``last_played``（实测该字段系统性陈旧，
    详见该函数说明）。
    """
    pool = summarize_hero_history(hero_rows)
    if not meta_rows:
        return ""
    by_id = {row["hero_id"]: row for row in meta_rows}
    rank_index = {row["hero_id"]: rank for rank, row in enumerate(meta_rows, start=1)}
    board_ids = [row["hero_id"] for row in meta_rows[:board_size]]
    played = {row["hero_id"]: row for row in pool}
    recent_counts, _recent_latest = recent_hero_usage(matches)
    split = f"最近 {len(matches)} 场" if matches else "近期"

    playing: list[tuple[int, dict, dict]] = []
    idle: list[tuple[int, dict, dict]] = []
    for hero_id in board_ids:
        entry = played.get(hero_id)
        if entry is None or entry["games"] < MIN_HERO_SAMPLE_GAMES:
            continue
        fresh = recent_counts.get(hero_id, 0) > 0
        (playing if fresh else idle).append((rank_index[hero_id], by_id[hero_id], entry))

    hints = _player_role_hints(pool, heroes)
    never: list[tuple[int, dict, dict | None]] = []
    for hero_id in board_ids:
        if hero_id in played:
            continue
        row = by_id[hero_id]
        if hints and not (set(row.get("roles") or []) & hints):
            continue
        never.append((rank_index[hero_id], row, None))

    playing.sort(key=lambda item: item[0])
    idle.sort(key=lambda item: item[0])
    never.sort(key=lambda item: item[0])

    def render(rank: int, row: dict, entry: dict | None) -> str:
        name = hero_meta_label(row, heroes)
        if entry:
            hero_id = row["hero_id"]
            mine = f"你玩过 {entry['games']} 场，胜率 {entry['winrate']:.0f}%"
            hits = recent_counts.get(hero_id, 0)
            mine += f"（{split}出场 {hits} 次）" if hits else f"（{split}未出现）"
        else:
            mine = "你没用过"
        return f"  {name} — 版本第 {rank}（{row['winrate'] * 100:.1f}%）· {mine}"

    sections: list[tuple[str, list]] = [
        ("【已经在玩、版本又强】", playing[:top]),
        ("【会玩但最近没动】", idle[:top]),
        ("【没玩过、定位相近】", never[:top]),
    ]
    lines: list[str] = []
    for title, items in sections:
        if not items:
            continue
        if lines:
            lines.append("")
        lines.append(title)
        lines.extend(render(rank, row, entry) for rank, row, entry in items)

    if not lines:
        return ""
    lines.append("")
    lines.append(
        "（未启用大模型分析，以上只做了数据交叉，没有额外解读）"
    )
    return "\n".join(lines)


def format_player_profile(
    profile_data: dict,
    wl: dict,
    hero_rows: list[dict],
    heroes: dict[int, dict],
) -> str:
    """把玩家资料整理成可读文本。"""
    profile = profile_data.get("profile") or {}
    personaname = profile.get("personaname") or "未知玩家"
    account_id = profile.get("account_id")
    steam_id = profile.get("steamid") or (to_steam_id64(account_id) if account_id else "")

    lines = [f"👤 {personaname}"]
    if profile.get("name"):
        lines.append(f"曾用昵称/备注: {profile['name']}")
    lines.append(f"账号 ID: {account_id}")
    if steam_id:
        lines.append(f"SteamID64: {steam_id}")
    if profile.get("profileurl"):
        lines.append(f"个人主页: {profile['profileurl']}")
    if profile.get("loccountrycode"):
        lines.append(f"地区: {profile['loccountrycode']}")

    lines.append(f"段位: {rank_text(profile_data.get('rank_tier'))}")
    leaderboard = profile_data.get("leaderboard_rank")
    if leaderboard:
        lines.append(f"排行榜名次: 第 {leaderboard} 名")
    if profile.get("plus"):
        lines.append("Dota Plus: 已订阅")

    wins = int(wl.get("win") or 0)
    loses = int(wl.get("lose") or 0)
    total = wins + loses
    if total:
        lines.append(
            f"生涯战绩: {total} 场 · {wins} 胜 {loses} 负 · 胜率 {wins / total * 100:.1f}%"
        )

    rows = summarize_hero_history(hero_rows)
    if rows:
        top = "、".join(
            f"{hname(heroes, row['hero_id'])} {row['games']}场/{row['winrate']:.0f}%"
            for row in rows[:5]
        )
        lines.append(f"最常用英雄: {top}")
    return "\n".join(lines)


def to_steam_id64(account_id: Any) -> str:
    """32 位 account_id → 64 位 SteamID。"""
    try:
        return str(int(account_id) + 76561197960265728)
    except (TypeError, ValueError):
        return ""


def _popcount(value: Any, mask: int) -> int:
    """位掩码里被置位的数量（用于塔/兵营存活状态）。"""
    try:
        return bin(int(value) & mask).count("1")
    except (TypeError, ValueError):
        return 0


def building_states_text(match: dict) -> str:
    """由塔 / 兵营的状态位掩码推算出「丢了多少、还剩多少」。

    **口径（踩过坑，别再改回去）**：OpenDota 的 ``tower_status_*`` /
    ``barracks_status_*`` 位掩码里，**置位 = 这座建筑还活着（standing）**，
    不是「已被摧毁」。``0x7FF``（11 位全 1）= 11 座塔全在，``0`` = 全丢。

    取证方式（两处独立字段互证）：样本 ``8995536921`` 里
    ``tower_status_radiant = 54``（popcount 4）、``tower_status_dire = 1974``
    （popcount 8），而 ``objectives`` 的 ``building_kill`` 事件显示天辉被拆
    7 座、夜魇被拆 3 座 —— ``11 - 7 = 4``、``11 - 3 = 8``，正好等于置位数。
    兵营同理（``barracks_status_radiant = 15`` → 4 存活，而事件只拆了
    下路近战/远程两座）。
    """
    parts: list[str] = []
    tower_mask = 0x7FF  # 11 座塔（三路各 3 座 + 2 座四塔）
    barracks_mask = 0x3F  # 6 座兵营（三路各 近战/远程）
    for key, label, mask, total in (
        ("tower_status_radiant", "天辉塔", tower_mask, 11),
        ("tower_status_dire", "夜魇塔", tower_mask, 11),
        ("barracks_status_radiant", "天辉兵营", barracks_mask, 6),
        ("barracks_status_dire", "夜魇兵营", barracks_mask, 6),
    ):
        if match.get(key) is None:
            continue
        alive = _popcount(match.get(key), mask)
        lost = total - alive
        if lost >= total:
            parts.append(f"{label} 全丢（{total}/{total}）")
        elif lost:
            parts.append(f"{label} 丢 {lost}/{total}（剩 {alive}）")
        else:
            parts.append(f"{label} 完好（{total}/{total}）")
    return "　".join(parts)


def match_quality_block(match: dict) -> str:
    """比赛质量评估用到的客观指标。"""
    players = match.get("players") or []
    duration = int(match.get("duration") or 0)
    total_kills = int(match.get("radiant_score") or 0) + int(match.get("dire_score") or 0)
    peak, minute = peak_gold_advance(match)
    fights = match.get("teamfights")

    rows = [
        f"总击杀数: {total_kills}（{(total_kills / max(1, duration / 60)):.2f} 次/分钟）",
        f"时长: {fmt_duration(duration)}",
        f"最大经济领先: {'天辉' if peak >= 0 else '夜魇'} {abs(peak) / 1000:.1f}k @ {minute} 分钟",
    ]
    # 数据源自带的翻盘/碾压指标（与上面自行推导的口径可以互相印证）
    comeback = match.get("comeback")
    stomp = match.get("stomp")
    if comeback is not None and stomp is not None:
        rows.append(
            f"数据源判定: 最终输方全场最大领先 {float(comeback) / 1000:.1f}k（翻盘深度）、"
            f"最终胜方全场最大领先 {float(stomp) / 1000:.1f}k（碾压程度）"
        )
    # 团战数据只在真的解析出来时才可用。未解析时 teamfights 缺失/为空，
    # 此时必须说「不可用」；说「0 次」会让模型以为这局没有团战。
    if isinstance(fights, list) and fights:
        rows.append(f"团战次数（5 人以上交战）: {len(fights)}")
    else:
        rows.append("团战数据: 不可用（该局未产出团战解析数据，请勿据此推断团战次数）")
    swing = gold_adv_metrics(match)
    if swing:
        rows.append(f"经济领先易手次数: {swing['lead_changes']} 次")
        if swing["winner_behind"] > 0:
            rows.append(
                f"最终胜方曾落后的最大幅度（翻盘深度）: {swing['winner_behind'] / 1000:.1f}k"
            )
        else:
            rows.append("最终胜方全场未曾落后（一路领先/碾压局）")
        rows.append(f"终局经济差: {swing['final_margin'] / 1000:+.1f}k（正=天辉）")
    # 塔 / 兵营 / 视野 / 经济总量：判断「优势有没有转化成推进」的关键
    buildings = building_states_text(match)
    if buildings:
        rows.append("建筑存活: " + buildings)
    sides: dict[str, list[dict]] = {"天辉": [], "夜魇": []}
    for player in players:
        if not isinstance(player, dict):
            continue
        sides["天辉" if is_radiant(player.get("player_slot")) else "夜魇"].append(player)
    if all(sides.values()):
        net_lines = []
        for side, members in sides.items():
            net = 0
            obs = 0
            sen = 0
            for member in members:
                try:
                    net += int(member.get("net_worth") or member.get("total_gold") or 0)
                except (TypeError, ValueError):
                    pass
                try:
                    obs += int(member.get("obs_placed") or 0)
                    sen += int(member.get("sen_placed") or 0)
                except (TypeError, ValueError):
                    pass
            net_lines.append(f"{side} 总净经济 {net / 1000:.1f}k、合计插眼 {obs}假/{sen}真")
        rows.append("　".join(net_lines))
    deaths = sum(int(p.get("deaths") or 0) for p in players if isinstance(p, dict))
    rows.append(f"十人合计阵亡: {deaths}")
    average_rank = match.get("average_rank")
    if average_rank:
        rows.append(f"双方平均段位: {rank_text(average_rank)}")
    # computed_mmr：数据源给部分玩家估的 MMR。段位字段经常整局都缺，这个能补上
    # 「这局是什么水平的对局」；只有个别玩家有值时按已有的人取平均并说明样本数，
    # 不能让人以为是全队平均。
    mmr_sides: list[str] = []
    for side, members in sides.items():
        values = [
            float(value)
            for member in members
            if (value := member.get("computed_mmr")) is not None
        ]
        if values:
            mmr_sides.append(
                f"{side} 约 {sum(values) / len(values):.0f}"
                f"（{len(values)}/{len(members)} 人有估值）"
            )
    if mmr_sides:
        rows.append("数据源估算 MMR: " + "　".join(mmr_sides))
    human = match.get("human_players")
    if human is not None:
        rows.append(f"真人玩家数: {human}/10")
    league = match.get("leagueid")
    series = match.get("series_id")
    if league:
        rows.append(f"联赛对局: leagueid={league}" + (f" series_id={series}" if series else ""))
    if match.get("pre_game_duration"):
        rows.append(f"赛前准备时长: {fmt_duration(match.get('pre_game_duration'))}")
    integrity = match_integrity_text(match)
    if integrity:
        rows.append(integrity)
    return "\n".join(rows)
