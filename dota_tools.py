"""工具层：把插件的**全部能力**暴露给模型按需调用。

为什么要这一层
--------------
「dota2助手 钢板最近打得怎么样？顺便给他推荐几个轮椅英雄」这类问题
**一次要用到多个功能**：既要个人战绩，又要版本榜的个人适配。意图分类
一次只能给一个 label，无论判成哪个都注定少答一半。做法是把每个能力包成
一个工具，让模型自己决定调几次、调哪些，结果回填后再作答 —— 也就是
标准的 function calling 循环。

三层边界（改动前必须整段读完，别只看一行）
------------------------------------------
* **只读工具**（:data:`TOOL_READ_NAMES`）直接执行，把真实数据回填给模型。
* **写操作工具**（:data:`TOOL_WRITE_NAMES`）**绝不直接执行**。它们只把动作
  登记成「待确认」，再由插件把确认请求发给用户；用户回「确认」才真的落地。
  理由：模型判断失误的代价不对称 —— 它会真的往监听列表里塞人、真的解绑账号。
  但一刀切不给它手，用户就得多打一遍指令，「用说的就能干所有事」也就落了空。
  折中是**给手，但握手之前要用户点头**。
* **慢工具**（:data:`TOOL_ASYNC_NAMES`）不阻塞对话。单场复盘可能触发催解析
  并等上十分钟，同步等会把整轮问答卡死；因此它们只**发起**后台任务并立刻
  回执，正文稍后由后台任务直接发回会话。
* **每个工具的输出都截断**（:data:`MAX_OUTPUT_CHARS`，少数天然长的工具在
  :data:`_OUTPUT_LIMITS` 里单独放宽）。模型不需要全文，
  上下文里塞两万字只会稀释重点、还把成本抬上去。

本模块不依赖 AstrBot，也不直接依赖插件主体：所有外部能力都通过
:class:`ToolContext` 注入，因此可以脱离框架单独测试。
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from astrbot.api import logger

try:  # 插件目录被作为包加载时的相对导入
    from . import dota_chat, dota_esports, dota_hero_kb, dota_hero_playstyle, dota_pool
    from .dota_format import (
        format_hero_meta_board,
        format_match_list,
        format_player_profile,
        format_summary_block,
        hero_meta_note,
        hero_meta_rows,
        match_position,
        pick_heroes_for_player,
        summarize_matches,
    )
except ImportError:  # 兜底：以普通模块方式加载时，把插件目录加入 sys.path
    import os
    import sys

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import dota_chat  # type: ignore[no-redef]
    import dota_esports  # type: ignore[no-redef]
    import dota_hero_kb  # type: ignore[no-redef]
    import dota_hero_playstyle  # type: ignore[no-redef]
    import dota_pool  # type: ignore[no-redef]
    from dota_format import (  # type: ignore[no-redef]
        format_hero_meta_board,
        format_match_list,
        format_player_profile,
        format_summary_block,
        hero_meta_note,
        hero_meta_rows,
        match_position,
        pick_heroes_for_player,
        summarize_matches,
    )

#: 单个工具返回给模型的文本上限。超出的部分截掉并标注 —— 只留最前面
#: 最有信息量的部分，比塞满上下文更有用。
MAX_OUTPUT_CHARS = 2000

#: 少数工具天然就长，单独放宽上限。
#:
#: 赛事类一次要给「参赛队伍 + 名次 + 积分榜 + 赛程」四块，2000 字会把后面几块
#: 整块截掉 —— 而后面那几块（名次、积分榜、出线）恰恰是用户要判断的东西。
#: **不要顺手把 MAX_OUTPUT_CHARS 一起抬高**：那是拿所有工具的上下文成本换的，
#: 而绝大多数工具的输出远用不到 2000。渲染顺序也配合做了调整（见
#: :func:`dota_esports.format_tournament`：参赛队伍放最后）。
_OUTPUT_LIMITS: dict[str, int] = {
    # 3200（原 2600）：2026-10-16 加「赛程 + 比分」表格后，一场 8 队 24 行的赛事
    # 光表就 ~900 字，2600 会把「参赛队 / 名次」整块挤掉 —— 而那几块正是用户
    # 要判断的东西。只抬这一个工具，不抬 MAX_OUTPUT_CHARS（那是全局成本）。
    "query_tournament": 3200,
    "query_esports_team": 2400,
    "query_transfers": 2200,
}


def _output_limit(name: str) -> int:
    """这个工具的返回文本上限。未单独配置的走 :data:`MAX_OUTPUT_CHARS`。"""
    return _OUTPUT_LIMITS.get(str(name or "").strip(), MAX_OUTPUT_CHARS)

#: 单个工具的执行超时（秒）。工具内部可能串行调多个数据源接口
#: （英雄表 + 玩家资料 + 英雄池），给得比单接口宽一些。
#:
#: 180 有实测依据：``compare_players`` 一次对比群里 6 个人要跑 **92.7 秒**
#: （6 人逐个取近期对局，串行叠加），旧的 30 秒默认值会把整条定时播报误杀
#: 成「全卡了拿不到数」。这个常量只在配置项缺失时兜底，实际值由
#: ``nlu_chat_tool_timeout`` 决定。
DEFAULT_TOOL_TIMEOUT = 180.0

#: 战绩类工具一次最多取多少场
MAX_MATCHES_PER_CALL = 50

#: ``mode`` 参数 → OpenDota ``game_mode`` 编号。
#:
#: **只有两个值**，因为接口只接受**单个** game_mode：玩家嘴里常见的
#: 「除 Turbo 以外的局」没有任何参数能表达（2026-10-27 实测，文档里也没有），
#: 硬编一个 ``all_except_turbo`` 出来就是假实现 —— 要么漏掉别的模式，
#: 要么把 Turbo 一起放进来，两种都是错的。
#: 22 = 全阵营选择（日常说的「普通局」），23 = Turbo。
MODE_VALUES: dict[str, int] = {
    "normal": 22,
    "turbo": 23,
}

#: ``lobby`` 参数 → OpenDota ``lobby_type`` 编号。0 = 普通匹配，7 = 天梯。
LOBBY_VALUES: dict[str, int] = {
    "normal": 0,
    "ranked": 7,
}

#: ``result`` 参数 → 传给数据源的键名（``win`` / ``lose``）。值恒为 1。
RESULT_VALUES: dict[str, str] = {
    "win": "win",
    "lose": "lose",
}

#: 筛选口径的中文说法（渲染「本次筛选」那一行用）
_MODE_ZH: dict[int, str] = {22: "全阵营选择", 23: "Turbo"}
_LOBBY_ZH: dict[int, str] = {0: "普通匹配", 7: "天梯"}

#: ``compare_players`` 一次最多比几个人。六七个是群规模，再多也没人真要看，
#: 反而会把调用预算烧光（每人一次取数）。
MAX_COMPARE_PLAYERS = 8

#: 没点名比谁时，默认拿本会话名单里的前几位。
DEFAULT_COMPARE_PLAYERS = 6


class ConfirmUnavailable(Exception):
    """写操作**登记不上**，``str(e)`` 是**给模型看的**原因。

    为什么要把原因抛上来：以前这里只有一句笼统的「没能登记成功」，模型
    拿不到任何细节，只能自己编 —— 真机上它编出的是「建议你定个 2 小时后
    的手机闹钟」，而真实原因是「没解析出时间」。工具是模型唯一的眼睛，
    失败时不给原因，它就只能给用户一个看起来像样、实际上跑偏的建议。

    所以插件侧（``main._nlu_ask_confirm``）在每一条失败分支上都要带上
    「为什么 + 用户怎么改」，这里原样转给模型。
    """

#: 同一个工具**连续失败**多少次之后就不再真的执行、直接短路。
#:
#: 起因是一次真实故障（2026-09-18，OpenDota 大面积 521/500）：模型为了回答
#: 「昨天群里谁输得最惨」逐个玩家调 `query_matches`，6 个人各超时 30 秒，
#: 合计沉默 194 秒，还把调用预算烧光，导致真正想要的 `recommend_heroes`
#: 一次都没轮到。数据源整体挂掉时，重试同一个工具不会有任何新结果 ——
#: 必须让它**快速失败并说清楚**，把剩下的预算留给别的工具。
#:
#: 取 2 而不是 1：单次失败可能只是这一个账号 / 这一次网络抖动，
#: 立刻禁用会让一次偶发失败白白废掉一个工具。
MAX_TOOL_FAILURES = 2

#: 比赛 ID 的合理下界。Dota2 的比赛 ID 早就越过百亿，低于这个数的
#: 基本可以断定是模型把账号 ID（< 43 亿）或场次数当成了比赛 ID ——
#: 与其拿它去查、拿回一个「查不到」，不如当场说清楚。
MIN_MATCH_ID = 1_000_000_000

#: 慢工具的 ``kind``（对应 :attr:`ToolContext.trigger_async` 的第一个参数）。
ASYNC_KINDS: tuple[str, ...] = ("match_detail", "parse", "teamfight", "clip")


@dataclass
class ToolContext:
    """工具执行需要的一切外部能力（由插件主体注入）。"""

    #: 数据源门面（OpenDota / STRATZ 的 FallbackDataSource）
    api: Any
    #: ``cfg(key, default)``：读插件配置
    cfg: Callable[[str, Any], Any]
    #: ``await heroes()``：英雄常量表（含中文名），带缓存
    heroes: Callable[[], Awaitable[dict]]
    #: ``await resolve_player(text)``：把昵称 / 「我」/ 账号 ID 解析成
    #: ``(account_id, 显示名)``；解析不了抛异常
    resolve_player: Callable[[str], Awaitable[tuple[int, str]]]
    #: 本会话可查的玩家列表（本地数据，不联网）：
    #: ``[{"name", "account_id", "relation"}]``
    session_players: Callable[[], list[dict]]
    #: ``await fetch_matches(account_id, limit, filters=None)``：近期对局，**带缓存**
    #: （与闲聊兜底共用同一份缓存，避免同一个账号被拉两遍）。
    #:
    #: ``filters`` 是给数据源的筛选关键字（``hero_id`` / ``win`` / ``lose`` /
    #: ``game_mode`` / ``lobby_type``），``None`` 表示不筛。**实现方必须把筛选
    #: 并进缓存键**：不并的话，「所有英雄」的缓存会把「只看斧王」的查询顶掉，
    #: 用户拿到一份看起来正常、实际是全英雄的成绩。
    #:
    #: 用 ``Callable[..., ...]`` 而不是写死三参：不带筛选时仍按老的两参调用，
    #: 离线单测里的简易 context 不必跟着改。
    fetch_matches: Callable[..., Awaitable[list[dict]]]
    #: ``await items()``：道具常量表（``dname`` 已中文化），带缓存。
    #: 为 ``None``（离线单测里的简化 context）时，工具退回 ``api.get_items()``，
    #: 至少能拿到名字，不会把出装整段渲染成 ``-``。
    items: Callable[[], Awaitable[dict]] | None = None
    #: ``await ask_confirm(action)``：把**待确认动作**登记到插件侧，返回
    #: **给用户看的确认文案**。``action`` 有两种形状::
    #:
    #:     {"kind": "handler", "name": "bind", "args": "天鸽",
    #:      "verb": "绑定账号", "desc": "绑定账号「天鸽」"}
    #:     {"kind": "schedule", "request": "每天早上七点通报群里战绩情况"}
    #:
    #: ``desc`` 是**给人读的整句描述**，插件的确认文案直接用它 ——
    #: 不能拿 ``verb`` + ``args`` 现拼：解绑 / 取消监听的目标本来就为空，
    #: 拼出来会是「解除绑定「」」；定时任务管理的 ``args`` 又是控制词
    #: （「删 2」），拼进去读起来像另一个动作。
    #:
    #: 登记失败时**抛 :class:`ConfirmUnavailable`**（带「为什么 + 怎么改」，
    #: 会原样转给模型）；返回空串表示「登记失败但没原因」；为 ``None``
    #: 表示当前环境不支持待确认操作（例如离线单测），写工具会据此回一句
    #: 「请改用指令」。
    ask_confirm: Callable[[dict], Awaitable[str]] | None = None
    #: ``await trigger_async(kind, params)``：发起一个**慢任务**并返回给模型
    #: 看的回执。``kind`` 取 :data:`ASYNC_KINDS` 里的值。为 ``None`` 时慢工具
    #: 会拒绝执行，而不是假装受理。
    trigger_async: Callable[[str, dict], Awaitable[str]] | None = None
    #: ``await schedules_text()``：本会话定时任务列表的**渲染文本**。
    #: 渲染留在插件主体（工具层不重复实现一套排版，否则两处会漂移）。
    schedules_text: Callable[[], Awaitable[str]] | None = None
    #: 赛事数据源客户端（:class:`dota_esports.LiquipediaClient`）。
    #: 职业赛事 / 战队 / 转会那三个工具要用；为 ``None``（离线单测、或
    #: 用户在配置里关掉了赛事数据源）时，它们回一句「这块没开」而不是报错。
    esports: Any = None
    #: ``await hero_kb_search(query, hero=None)``：在**英雄画像知识库**里检索。
    #:
    #: 为 ``None`` 时（离线单测、或宿主没配嵌入模型导致知识库建不起来），
    #: ``query_hero_profile`` 会退化到**本地精确查找**（按英雄名命中
    #: ``hero_profiles.json`` 那一条）—— 这条路不需要嵌入、也不需要联网，
    #: 保证「查某个英雄的画像」在任何环境下都答得出来；只是少了语义检索
    #: （「什么英雄克制高蓝法师」这种不带英雄名的问法会答不了）。
    hero_kb_search: Callable[..., Awaitable[str]] | None = None
    #: ``dota_hero_kb.HeroKnowledge`` 实例：知识库不可用时的**本地兜底**。
    #: 按英雄名精确命中 ``hero_profiles.json`` 那一条，不需要嵌入、不联网。
    hero_kb: Any = None
    #: 当前时间戳
    now: float = 0.0
    #: 单工具超时
    timeout: float = DEFAULT_TOOL_TIMEOUT
    #: 工具调用日志（每次调用追加一条，供排障取证）
    trace: list[str] = field(default_factory=list)
    #: 各工具**连续**失败次数（成功即清零），用于 :data:`MAX_TOOL_FAILURES`
    #: 的短路判断。放在 context 上而不是模块全局：一次提问一个实例，
    #: 上一轮问答的失败不该影响下一轮。
    failures: dict[str, int] = field(default_factory=dict)
    #: 写工具登记成功后追加的、**待发给用户**的确认文案。调用方在 agent 循环
    #: 结束后统一取走发送 —— 由插件发而不是让模型转述：确认文案（尤其定时任务
    #: 的计划文本）要和用户逐字对齐，模型顺手改一个字，用户点头的东西就和
    #: 实际建的不是一回事了。
    pending_prompts: list[str] = field(default_factory=list)

    def note_failure(self, name: str) -> None:
        """显式登记一次工具失败 —— **给内部降级路径用**。

        为什么要单独有它：:func:`run_tool` 只在工具**抛出**异常时累加失败计数，
        而有一批工具把异常吞成了**正常返回值**（``_safe_data`` / ``_esports_guard``
        把异常转成 ``(None, 说明)``，``_compare_one`` 内部消化，``_tool_compare_players``
        也不抛）。于是数据源整体挂掉时，``compare_players`` 每被调一次就重新并行
        取 N 个人（各默认 180 秒）并以说明收场 —— **配额照烧、短路永不生效**，
        而同一份故障下 ``query_matches`` 却能正常短路：同一个问题两种相反行为。

        实测源头（2026-09-18）：OpenDota 大面积 521/500，模型逐个玩家调
        ``query_matches``，6 个人各超时 30 秒，合计沉默 194 秒、烧光调用预算。
        ``MAX_TOOL_FAILURES`` 正是为这类故障设计的，却被降级路径绕过了。

        降级路径拿到说明后**必须**调一次本方法；成功时不要调（成功由
        :func:`run_tool` 的清零逻辑负责，且降级路径本来就没有「成功」可谈）。
        """
        key = str(name or "").strip()
        if not key:
            return
        self.failures[key] = self.failures.get(key, 0) + 1


# ======================================================================
# 工具定义（OpenAI function calling schema）
# ======================================================================


def _spec(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
            },
        },
    }


_PLAYER_PROP = {
    "type": "string",
    "description": (
        "要查的玩家：昵称（本会话绑定或监听过的人最准）、32 位账号 ID，"
        "或『我』表示提问者本人。留空等同于『我』。"
    ),
}

_POSITION_PROP = {
    "type": "string",
    "description": "位置筛选：核心 / 中单 / 三号位 / 辅助 / 一号位 / 四号位 等，留空表示不筛。",
}

_HERO_PROP = {
    "type": "string",
    "description": (
        "英雄名（**中文名**，如「敌法师」「水晶室女」「影魔」）或英雄 ID，一次一个。"
        "用户说的名字认不出时不要猜，照用户原话填进来即可，工具会判它认不认得。"
    ),
}

_TOURNAMENT_PROP = {
    "type": "string",
    "description": (
        "赛事名，照用户原话填（中文 / 缩写 / 英文都行，如「TI 2026」「利雅得大师赛」"
        "「梦幻联赛s30」「BLAST SLAM IX 中国区」）。**不要自己翻译或补全**成你以为的英文名，"
        "工具内部有对照表，也认赛季号（s30 / 第 30 赛季）与赛区词（中国区 / 东南亚 / 东欧…）。"
        "用户问「今天 / 现在 / 接下来有什么比赛」或「最近有什么职业比赛」而说不出赛事名时"
        "**留空** —— 那条路会列出当天全部赛事的日程（**含还没开打的**）。"
        "用户只说了赛区而没说赛事（「那个中国区预选赛」）时填赛区词（「中国区」），"
        "工具会按该赛区给出当天的赛程。"
    ),
}

_TEAM_PROP = {
    "type": "string",
    "description": (
        "战队名，照用户原话填（中文昵称 / 英文名 / 缩写都行，如「雪碧」「Team Spirit」"
        "「液体」）。**不要自己补全**成你以为的正式名。"
    ),
}


def build_tool_specs(*, include_write: bool = True) -> list[dict]:
    """返回工具清单（每次新拷贝，调用方随意改动不会互相影响）。

    Args:
        include_write: 是否把**写操作**工具（绑定 / 监听 / 定时任务）放进
            清单。**定时任务到点执行时必须传 ``False``** —— 写操作走确认
            闸门，而那一刻没有任何人守着回「确认」，模型会把「已登记待
            确认」当成「已经办好了」报告给群里，用户收到的是一句假话。
    """
    specs = [
        _spec(
            "list_players",
            "列出本会话里已绑定或正在监听的玩家（含账号 ID）。"
            "当用户说的是「群里的人」「监听的几个人」而你没把握是谁时，先调这个。",
            {},
            [],
        ),
        _spec(
            "query_matches",
            "查询某位玩家最近的 Dota2 对局：逐场明细（时间 / 英雄 / 胜负 / KDA / "
            "位置 / 模式）加汇总统计（胜率、场均 KDA、GPM、位置分布、组队情况）。"
            "问「他最近打得怎么样」「谁最菜」时用。只查一个人，多个人要分别调用。"
            "用户**明确说了时间范围**（「这三天」「最近一周」「昨天」）时必须填 "
            "days 或 day_offset，否则你会把好几天前的局当成这段时间的成绩。"
            "用户**点名了英雄 / 只看赢的 / 只看 Turbo / 只看天梯**时填对应的"
            " hero / result / mode / lobby —— 这四个都是服务端筛选，"
            "填了之后 count 指的是「**符合这些条件的**最近 N 场」。",
            {
                "player": _PLAYER_PROP,
                "count": {
                    "type": "integer",
                    "description": (
                        "查最近几场，默认 10，最多 50。"
                        "**带了 hero / result / mode / lobby 时**，它指的是"
                        "「符合那些条件的最近 N 场」（比如「斧王的最近 10 场」），"
                        "不是「最近 10 场里再挑斧王」。"
                    ),
                },
                "days": {
                    "type": "integer",
                    "description": (
                        "只看**最近几天**的对局（**含今天**）。用户说了「一段范围」才填："
                        "「这三天 / 最近三天」填 3，「最近一周」填 7，「这两天」填 2。"
                        "**「昨天」不要填这里** —— days=1 指的是「今天」；"
                        "说「昨天 / 前天 / 大前天 / N 天前某一天」请用 day_offset。"
                        "用户没提时间就两个都别填（此时按最近 N 场统计）。"
                    ),
                },
                "day_offset": {
                    "type": "integer",
                    "description": (
                        "指定**某一天**：0=今天、1=**昨天**、2=前天、3=大前天（N 天前）。"
                        "那一整天按**凌晨 4 点**起算（熬夜打到凌晨的局算前一天）。"
                        "用户说「昨天」就填 1、「前天」填 2。**「昨天」必须用它**，"
                        "不能用 days（days=1 是今天，会把昨天整天漏掉）。"
                    ),
                },
                "hero": {
                    "type": "string",
                    "description": (
                        "只看**某个英雄**的对局，照用户原话填（「斧王」「juggernaut」"
                        "「96」都行，工具里会认中文名 / 英文名 / 英雄 ID）。"
                        "用户问「我斧王打得怎么样」「这个英雄最近几场」「敌法我胜率多少」"
                        "时填。**不填 = 所有英雄**。"
                    ),
                },
                "result": {
                    "type": "string",
                    "enum": ["win", "lose"],
                    "description": (
                        "只看赢（win）或只看输（lose）。用户问「我最近赢的那几场」"
                        "「输的几把都是怎么输的」时填。不填 = 胜负都算。"
                    ),
                },
                "mode": {
                    "type": "string",
                    "enum": ["normal", "turbo"],
                    "description": (
                        "只看某一种游戏模式：normal=全阵营选择（日常说的「普通局」）、"
                        "turbo=加速模式。**只有这两个值** —— 接口只能按单个模式筛，"
                        "没有「除 Turbo 以外的全部」这种口径，用户这么问时不要瞎填，"
                        "改用不填 + 在回答里说明加速局会混进来。"
                    ),
                },
                "lobby": {
                    "type": "string",
                    "enum": ["ranked", "normal"],
                    "description": (
                        "只看天梯（ranked）还是普通匹配（normal）。"
                        "用户说「天梯最近怎么样」「非排位的局」时填。"
                    ),
                },
            },
            [],
        ),
        _spec(
            "compare_players",
            "把**多位玩家**放在同一时间范围里横向对比：每人的战绩摘要与逐场明细、"
            "胜率 / KDA / GPM 的分项排名、以及他们**一起打过哪些场**（判断是否开黑）。"
            "问「群里谁最猛 / 谁最菜 / 谁在掉分」「昨天谁打得好」「我们昨晚开黑打得怎么样」"
            "这类**涉及多人**的问题就用它，一次调用把所有人一起比完。"
            "只问一个人时用 query_matches，不要用这个。",
            {
                "players": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "要比的玩家昵称列表，例如 [\"钢板\", \"天鸽\"]。"
                        "用户说的就是「群里的人 / 被监听的几个人 / 所有人」时不填，"
                        "默认比本会话全部绑定与监听的人。"
                    ),
                },
                "days": {
                    "type": "integer",
                    "description": (
                        "只看**最近几天**的对局（**含今天**）。用户说了「一段范围」才填："
                        "「这三天 / 最近三天」填 3，「最近一周」填 7，「这两天」填 2。"
                        "**「昨天」不要填这里** —— days=1 指的是「今天」，会把昨天整天"
                        "漏掉；说「昨天 / 前天 / 大前天」请用 day_offset。"
                        "用户没提时间就两个都别填（此时按最近 N 场统计）。"
                    ),
                },
                "day_offset": {
                    "type": "integer",
                    "description": (
                        "指定**某一天**：0=今天、1=**昨天**、2=前天、3=大前天（N 天前），"
                        "按**凌晨 4 点**起算的那一整个游戏日。用户说「昨天谁打得好」"
                        "就填 1。**「昨天」必须用它**不能用 days。"
                    ),
                },
                "count": {
                    "type": "integer",
                    "description": "每人取最近几场，默认 10，最多 50。",
                },
            },
            [],
        ),
        _spec(
            "query_hero_pool",
            "查询某位玩家的英雄池统计：每个英雄的场次与胜率。"
            "口径是**当前版本**（样本太少时会自动并入更早的版本并说明），"
            "并且**包含加速模式**——这群人多数对局是加速局，不带上它池子几乎是空的。"
            "问「他会玩什么」「绝活是什么」「英雄池深不深」时用。",
            {"player": _PLAYER_PROP},
            [],
        ),
        _spec(
            "query_profile",
            "查询某位玩家的账号资料：段位、生涯总场次与胜率、当前版本的常用英雄。"
            "问「他什么段位」「打了多少场」时用。",
            {"player": _PLAYER_PROP},
            [],
        ),
        _spec(
            "query_meta",
            "查询**当前版本**的强势英雄榜单（最近 7 天全分段公开对局）："
            "胜率最高的英雄、热门里胜率最突出的、以及胜率垫底的。"
            "问「这版本什么英雄强」「轮椅有哪些」「版本答案」时用。",
            {"position": _POSITION_PROP},
            [],
        ),
        _spec(
            "recommend_heroes",
            "在**当前版本强势英雄**里，结合某位玩家的英雄池与近期表现，挑出适合他"
            "上手/上分的英雄（纯数据交叉，给出名次、他会玩的证据与理由）。"
            "问「给他推荐几个英雄上分」「他这版本该玩什么」时用。",
            {"player": _PLAYER_PROP, "position": _POSITION_PROP},
            [],
        ),
        _spec(
            "query_hero_playstyle",
            "查**某个英雄当前版本怎么玩**（和具体玩家无关）：高分段（超凡入圣及以上）"
            "的流行位置与该位置场均表现、对线优劣、出门装与鞋子、**出装热度与典型成型时间**；"
            "全分段的出装路线（开局 / 前期 / 中期 / 后期）；以及最近 7 天职业赛的出场与被 ban 情况。"
            "问「XX 现在怎么出装」「XX 打几号位」「XX 这个英雄怎么玩 / 强不强 / 打法」"
            "「XX 是不是必出某件装备」时用。一次只查一个英雄。"
            "**三条边界**：① 技能加点顺序**给不了**（公开数据源没有这项聚合统计），"
            "问加点就如实说给不了，可以基于出装与定位给思路，**不要编具体加点顺序**；"
            "② **没有「出装率 / 依赖度」这种数据** —— 出装那块只有「热度排序 + 该装备的对局胜率」，"
            "**没有「不出这件装备」的对照**，所以只能说「常见 / 主流」，**不能说「必须出 / 依赖 / 非出不可」**；"
            "③ 高分段出装与全分段出装路线是**两个不同口径的样本**，别把两边的数字放一起比。",
            {"hero": _HERO_PROP},
            ["hero"],
        ),
        _spec(
            "query_hero_profile",
            "查**英雄的判读基准**（人工整理，不是统计）：这个英雄的输出来自哪里、"
            "**克制什么**、**怕什么**、怕的东西怎么应对、**不能做什么**、什么算失职。"
            "问「XX 克谁 / 怕谁 / 该怎么打 / 什么算打得差」时用。"
            "也支持**不带英雄名**的语义问法，如「什么英雄克制高蓝上限的法师」"
            "「谁怕力丸」—— 这类问题直接把整句放进 hero 参数。"
            "**与 query_hero_playstyle 分工不同**：那个查的是当前版本统计（出装热度、"
            "出场率、职业赛表现），本工具查的是判读基准，**没有任何统计数字**。"
            "问「怎么出装 / 出场率」用 playstyle，问「他该克制谁 / 这局他该做什么」用本工具。",
            {
                "hero": {
                    "type": "string",
                    "description": "英雄中文名（如「敌法师」），或一句语义化的问法。",
                },
                "topic": {
                    "type": "string",
                    "description": "可选，只关心某一方面时填，如「克制」「出装思路」「失职标准」。",
                },
            },
            ["hero"],
        ),
        # ---------------- 只读：职业赛事 / 战队 / 转会 ----------------
        _spec(
            "query_tournament",
            "查**职业赛事**信息：赛事状态（未开始 / 进行中 / 已结束）与日期、级别、主办、"
            "线下线上、奖池、参赛队伍（含各队阵容）、名次与奖金分配、小组积分榜与出线形势、"
            "**赛程与结果（日期 + 时刻 + 对阵 + 比分，一张表）**；"
            "**不填赛事名时给「今天 / 接下来有什么比赛」（跨赛事的日程表，含还没开打的）**。"
            "问「TI 什么时候打」「XX 赛事谁参加了」「最后谁夺冠 / 前三名是谁」"
            "「积分榜怎么样」「XX 队出线形势」「接下来有哪些比赛」「今天几点打」"
            "「今天有什么比赛」「现在在打什么」时用。\n"
            "**赛事名照用户原话填**，可以带赛季与赛区，工具内部会翻成页面名："
            "赛季写法 ``梦幻联赛s30`` / ``BLAST SLAM IX`` 都认；"
            "赛区写法 ``中国区`` / ``东南亚`` / ``东欧`` / ``南美`` / ``西欧`` 都认"
            "（预选赛常常按赛区分页，带上赛区才落得到那一页）。\n"
            "**用户问「今天 / 现在 / 接下来有什么比赛」而说不出赛事名时，`query` 留空**"
            "—— 那条路按 Liquipedia 的日程列出当天**全部**赛事（含还没开打的），"
            "**不要自己猜一个赛事名去试**（猜错的代价是答非所问）。"
            "用户顺带说了赛区（「今天在打的那个中国区预选」）就把赛区词填进 `query`"
            "（``中国区``），工具会按赛区筛出当天的赛程。\n"
            "**五条边界**：① 数据来自社区维护的 Dota2 赛事 wiki（Liquipedia），"
            "**不是官方**，且**限流很紧**（同一时间只能查一个赛事）；查不到就如实说没取到，"
            "**不要用记忆里的赛果替它作答**；② **不要编比分 / 不要编名次** —— "
            "工具没给的名次与比分一律说没有；「名次与奖金分配」那一块是**按名次区间划分的"
            "奖金档位，不指名战队**，别把某一档说成「某队拿了第几」；"
            "③ 赛程表里比分那一列是 ``-`` 时，意思是**还没打完 / 两边都还没记**，"
            "**不是 0 分、也不是输了**；赛程与比分**都以赛事页为准**"
            "（页面未开打就挂着赛程，打完则逐局记下胜负）——"
            "只有当赛事页那一场还没记结果时，才用对局库补上，此时该行没有时区、"
            "时刻是插件本地时间；"
            "④ 「某队能否出线」只能基于**积分榜上该队的位置与赛事定义的晋级区**来判断，"
            "问的是**形势**而不是保证，别下结论式断言；"
            "⑤ 未开赛的赛事常常还没有排期，此时如实说「对阵尚未排出」；"
            "对阵表里某一方写着 ``待定``，意思是**那一方等前一场决出**（另一方是确定的），"
            "照实转述，**不要**把它当成「对手叫待定」或「这场没对手」。",
            {"query": _TOURNAMENT_PROP},
            [],
        ),
        _spec(
            "query_esports_team",
            "查**战队 / 选手**信息：赛区（地区）、成立时间、教练、当前阵容、"
            "近期职业战绩（对手、比分、胜负）与职业总胜负。"
            "问「XX 队什么阵容」「XX 队在哪个赛区」「XX 队最近战绩怎么样」"
            "「XX 这个选手在哪个队」时用。一次查一支队。\n"
            "**三条边界**：① 阵容以「**现役**」为准（工具已经过滤掉离队的老成员），"
            "别把历史成员说成现役；② 战绩是**该队**的胜负 —— 工具写「胜 / 负」就是"
            "**这支队伍**的胜负，不要按比分自己反推；③ 拿不到的字段一律说没有，"
            "**不要猜转会、不要猜身价**。",
            {"team": _TEAM_PROP},
            ["team"],
        ),
        _spec(
            "query_transfers",
            "查**选手转会 / 人员变动**动态：谁从哪支队转到了哪支队、什么时候。"
            "问「最近有什么转会」「XX 去哪了」「谁离队了」「阵容有什么变动」时用。"
            "可以带一个选手名做筛选。\n"
            "**两条边界**：① 数据源是社区维护的赛事 wiki，更新可能有延迟，"
            "**不要把它当成官方公告**；② 列表里没有的人就是**没取到**，"
            "**不要说成「他没有转会」**。",
            {
                "player": {
                    "type": "string",
                    "description": (
                        "可选：只看某位选手的转会记录（选手 ID / 昵称）。留空表示看最近的转会列表。"
                    ),
                }
            },
            [],
        ),
        # ---------------- 只读：定时任务 ----------------
        _spec(
            "query_schedules",
            "列出本会话已建的定时任务：按时间触发的和按场次触发的都在内，"
            "含编号、周期、下次执行时间、启停状态。"
            "问「我建了哪些定时任务」「每天几点播报」「有没有定时任务」时用。",
            {},
            [],
        ),
        # ---------------- 慢任务：只发起，不等待 ----------------
        _spec(
            "query_match_detail",
            "让插件为**指定的一场**比赛写完整复盘（战报 / 分路 / 出装 / 关键节点）。"
            "这个动作在后台跑：会优先获取 Valve replay 并用内置 dota-tracks 本地解析，"
            "不需要等待 OpenDota 的异步 parsed 状态；取回录像与解析仍需一些时间。"
            "工具只负责**发起**并立刻返回受理回执，复盘正文稍后由插件直接发到本会话。"
            "比赛 ID 必须由用户给出，或者来自会话上下文里"
            "已经出现过的某一场（工具会自行取用，不要编造）。"
            "**用户用「回复 / 引用」指着的那条消息里若写了比赛 ID，用那个** —— "
            "他就是那个意思。"
            "**用户点名了要看谁**（「焦点玩家是某某」「以某某为焦点」「重点看某某」）"
            "时，必须把那个名字填进 `focus`，否则复盘会按默认对象写。"
            "问「复盘这一局」「刚才那场打得怎么样」时用。",
            {
                "match_id": {
                    "type": "integer",
                    "description": "要复盘的比赛 ID（8~10 位数字）。",
                },
                "focus": {
                    "type": "string",
                    "description": (
                        "可选：用户**点名**要聚焦的对象（昵称 / 32 位账号 ID / "
                        "64 位 SteamID / **英雄名**；多位用「、」「,」分隔）。"
                        "用户说「焦点玩家是青丘有狐名不规」「以某某为焦点」"
                        "「重点看某某」时，把名字**原样**填进来，别漏、别换成别人、"
                        "也别塞进别的字段。用户点的是**英雄**（「以祈求者为主视角」"
                        "「看看那个斧王」）时把英雄名原样填进来即可，"
                        "插件会用本局十人名单自己查出是谁在玩。"
                        "**只能用用户这一句话里出现的名字**：不要取对话历史里的昵称，"
                        "也不要把提问者本人顶上来。留空表示用户没点名。"
                    ),
                },
            },
            ["match_id"],
        ),
        _spec(
            "request_match_parse",
            "可选地向 OpenDota 提交某场比赛的远端录像解析申请。它不同于插件本地 dota-tracks 解析，"
            "也不保证 replay URL 立即可用。只在用户**明确要求催 OpenDota**时调用；"
            "不要主动替用户催。",
            {
                "match_id": {
                    "type": "integer",
                    "description": "要催解析的比赛 ID（8~10 位数字）。",
                }
            },
            ["match_id"],
        ),
        _spec(
            "analyze_teamfight",
            "对**某一波团战**做录像级深度复盘：能看到技能命中与施放顺序、控制的实际"
            "持续时长、双方血量与蓝量轨迹、相对位置、眼位。"
            "这些是普通战报（只看伤害击杀）看不出来的。"
            "只有用户**点名要看某一波团**时才用 —— 例如「分析第 7 波」「看看 10 分钟"
            "那波团为什么输」「第 3 波我打得怎么样」。编号来自复盘报告末尾的候选清单"
            "（「本场值得单独深挖的团战」），不要自己编一个编号。"
            "这个动作要下载并解析录像，通常 1–3 分钟，所以工具只**发起**并立刻返回，"
            "复盘正文稍后由插件直接发到本会话。"
            "如果用户没说第几波，先用 query_match_detail 出报告、让他从候选清单里挑。",
            {
                "match_id": {
                    "type": "integer",
                    "description": "比赛 ID（8~10 位数字）。用户说「这波」「刚才那场」时，"
                                   "从会话上下文里取，不要编。",
                },
                "fight_index": {
                    "type": "integer",
                    "description": "第几波团（从 1 开始，对应候选清单里的「第 N 波」）。"
                                   "用户说「第 7 波」就填 7。",
                },
                "focus": {
                    "type": "string",
                    "description": (
                        "可选：以谁为主视角复盘（昵称 / 32 位账号 ID / **英雄名**）。"
                        "用户说「看看我这波打得怎么样」时填他本人；"
                        "用户说「以祈求者为主视角」「看看那个斧王」时，"
                        "把**英雄名原样**填进来 —— 插件会用本局十人名单查出谁在玩，"
                        "不要自己替它挑一个人，也不要用对话历史里的昵称。"
                    ),
                },
            },
            ["match_id", "fight_index"],
        ),
        _spec(
            "make_highlight_reel",
            "给**某一场**比赛生成「高光集锦」：按数据挑出焦点玩家击杀、多杀、"
            "精彩团战、极限逃生、残血反杀、救人这些片段。插件会自动检测跑 bot 的这台机器"
            "能不能直接录视频（Windows + 本机 Dota 2 + ffmpeg，且 Dota 2 没在运行）："
            "能 → 直接用 Dota 2 离线回放逐段录、拼成 mp4，把**视频**发到会话；"
            "不能 → 发「录制包 zip」（任务文件 .clip.json + 一键录制脚本 START.cmd / capture.py + 说明），"
            "用户在自己那台装有 Dota 2 的 Windows 电脑上解压、双击 START.cmd 录。"
            "这是后台任务：只**发起**并立刻返回受理回执，视频或录制包稍后由插件直接发到本会话。"
            "**什么时候用**：用户明确要「集锦 / 高光集锦 / 精彩片段做成视频 / 把击杀剪出来」时；"
            "只要复盘报告 / 战报文字时不要用它（那是 query_match_detail）。"
            "不传 focus 就按 MVP 自动挑焦点；用户点名了谁（「以祈求者为主视角」）就填 focus。"
            "用户对时长 / 段数有要求（「长一点」「两分钟」「剪短点」）就按他说的填 total_seconds / "
            "clip_seconds / max_clips。",
            {
                "match_id": {
                    "type": "integer",
                    "description": "要做集锦的比赛 ID（8~10 位数字）。",
                },
                "focus": {
                    "type": "string",
                    "description": (
                        "可选：用户**点名**的焦点玩家（昵称 / 32 位账号 ID / **英雄名**）。"
                        "用户说「以祈求者为主视角」「焦点玩家是某某」时把名字**原样**填进来，"
                        "不要换人、不要漏；不点名就留空（按 MVP 自动选）。"
                    ),
                },
                "total_seconds": {
                    "type": "integer",
                    "description": (
                        "成片总时长上限（秒），默认 150。用户说「短一点」填 60~90、"
                        "「两分钟」填 120、「长一点」填 200 左右；范围 15~600。"
                    ),
                },
                "clip_seconds": {
                    "type": "integer",
                    "description": "单段最长秒数，默认 25；范围 5~60。",
                },
                "max_clips": {
                    "type": "integer",
                    "description": "最多剪几段，默认 12；范围 1~30。",
                },
            },
            ["match_id"],
        ),
        # ---------------- 写操作：只登记，必须用户确认 ----------------
        _spec(
            "manage_binding",
            "绑定或解绑某个玩家的 Dota2 账号。「绑定」问「把 XX 绑上」「我是 XXX」"
            "时用；「解绑」问「不是我」「换一个」时用（解绑作用于提问者自己的绑定）。"
            "**这个动作不会立刻生效**：插件会请用户确认，用户回「确认」才真的执行。",
            {
                "action": {
                    "type": "string",
                    "enum": ["bind", "unbind"],
                    "description": "bind = 绑定，unbind = 解绑提问者自己的绑定。",
                },
                "player": {
                    "type": "string",
                    "description": (
                        "要绑定的玩家：昵称、32 位账号 ID 或 64 位 SteamID。"
                        "只有在 action=bind 时是必需的；解绑不用填。"
                    ),
                },
            },
            ["action"],
        ),
        _spec(
            "manage_watch",
            "添加或取消「监听某个人的比赛，打完自动往本会话推送短评」。"
            "**这个动作不会立刻生效**：插件会请用户确认，用户回「确认」才真的执行。"
            "取消时不填 player 就取消当前绑定的那个人的监听。",
            {
                "action": {
                    "type": "string",
                    "enum": ["add", "remove"],
                    "description": "add = 加监听，remove = 取消监听。",
                },
                "player": {
                    "type": "string",
                    "description": (
                        "要监听 / 取消监听的人：昵称或账号 ID。"
                        "取消时留空表示提问者当前绑定的那个人。"
                    ),
                },
            },
            ["action"],
        ),
        _spec(
            "manage_schedule",
            "创建 / 删除 / 停用 / 启用 / 修改定时任务的触发时间。"
            "**这个动作不会立刻生效**：插件会请用户确认，用户回「确认」才真的执行。"
            "创建时 request 必须填**用户的原话**（例如「每天早上七点通报群里战绩情况」"
            "「每监听到十盘战绩就生成一份总结」「两小时后重新查看一下 9017256966 这场」），"
            "不要自己改写或拆成时间字段 —— 「每 N 场」这类说法只有原句才能解析对。"
            "插件认的时间说法包括**相对时间**（几分钟后 / 几小时后 / 过一会儿 / 几天后），"
            "用户这么说时照原话填，别替他换成每天或别的时刻。"
            "**到点执行的就是这句话本身**：时间一到，插件会把原话重新交给模型，"
            "按那一刻的真实数据执行。所以 request 要写清「要做什么」"
            "（「每天早上七点通报群里战绩」），而不是「提醒用户去看战绩」——"
            "后者到点只会发出一句让用户自己动手的提醒。"
            "删除 / 停用 / 启用 / 改时间之前先调 query_schedules 拿编号。",
            {
                "action": {
                    "type": "string",
                    "enum": ["create", "delete", "disable", "enable", "retime"],
                    "description": (
                        "create = 新建（用 request）；delete = 删除；"
                        "disable = 停用；enable = 启用；retime = 改触发时间。"
                    ),
                },
                "request": {
                    "type": "string",
                    "description": (
                        "仅 action=create 时必需：用户的**原话**，"
                        "要带上时间（可以是「两小时后」「明天早上八点」这类说法）"
                        "或「每 N 场」，以及要做什么。"
                        "**这句话到点会被原样交给模型按当时的数据执行**，"
                        "所以要写成「做什么」（「每天七点通报群里战绩」），"
                        "不要写成「提醒我」—— 那到点只会吐一句提醒。"
                    ),
                },
                "target": {
                    "type": "string",
                    "description": (
                        "仅 action 为 delete/disable/enable/retime 时必需："
                        "query_schedules 列表里的编号（数字）或任务编号。"
                        "用户说的是「所有 / 全部 / 都」这类**整批**操作时填 `*`"
                        "（delete / disable / enable 支持；retime 不支持，"
                        "因为改时间必须落到某一个任务上）。"
                    ),
                },
                "when": {
                    "type": "string",
                    "description": (
                        "仅 action=retime 时必需：新的触发时间，例如「早上八点」"
                        "「每天 22:30」。**只给钟点时会沿用原来的周期**"
                        "（原来每周五，改完还是每周五）。"
                    ),
                },
            },
            ["action"],
        ),
    ]
    if not include_write:
        # 定时通道：把写操作**整个摘掉**，而不是「留着但禁用」——
        # 留着的话模型仍会去调，然后拿到一句「当前环境不支持」，
        # 白烧一轮调用，还把「本来能做」的错觉留给它。
        specs = [
            spec for spec in specs if spec["function"]["name"] not in TOOL_WRITE_NAMES
        ]
    return specs


#: **只读**工具：直接执行，把真实数据回填给模型。
TOOL_READ_NAMES: tuple[str, ...] = (
    "list_players",
    "query_matches",
    "compare_players",
    "query_hero_pool",
    "query_profile",
    "query_meta",
    "recommend_heroes",
    "query_hero_playstyle",
    "query_hero_profile",
    "query_tournament",
    "query_esports_team",
    "query_transfers",
    "query_schedules",
)

#: **慢任务**工具：只发起后台任务、立刻回执，**不等待结果**。
#: 它们本质上也是只读的，单列出来是因为「不等」这个约束必须显式可见 ——
#: 谁把它们改成同步等待，谁就会把整轮问答卡死几分钟。
TOOL_ASYNC_NAMES: tuple[str, ...] = (
    "query_match_detail",
    "request_match_parse",
    "analyze_teamfight",
    "make_highlight_reel",
)

#: **写操作**工具：只登记待确认动作，**绝不直接执行**。
#: 测试里有一条硬断言：这三个必须在 :data:`TOOL_WRITE_NAMES` 里，
#: 且执行它们不能改变任何插件状态（除了登记待确认）。
TOOL_WRITE_NAMES: tuple[str, ...] = (
    "manage_binding",
    "manage_watch",
    "manage_schedule",
)

#: 全部工具名。顺序与 :func:`build_tool_specs` 一致，便于对照。
TOOL_NAMES: tuple[str, ...] = TOOL_READ_NAMES + TOOL_ASYNC_NAMES + TOOL_WRITE_NAMES

#: 定时任务**到点执行**时允许用的工具：只读 + 慢任务，**不含写操作**。
#: 到点那一刻没有任何人守着回「确认」，写操作只会产出一句
#: 「已登记待确认」的假回执（见 :func:`build_tool_specs` 的 ``include_write``）。
SCHEDULE_TOOL_NAMES: tuple[str, ...] = TOOL_READ_NAMES + TOOL_ASYNC_NAMES


# ======================================================================
# 执行
# ======================================================================


def _clamp_int(value: Any, *, default: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(number, high))


def _truncate(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "\n…（内容过长，已截断）"


def _resolve_tool_window(
    args: dict, now: float | None
) -> "dota_chat.TimeWindow | None":
    """工具参数 → 时间窗口。**``day_offset`` 优先于 ``days``。**

    * ``day_offset``（0/1/2/3）= 「今天 / 昨天 / 前天 / 大前天」那一**整个游戏日**；
    * ``days``（N）= 「最近 N 天（**含今天**）」。

    两者都能表达「最近 N 天」，但**只有 ``day_offset`` 能表达「昨天」**——
    ``days=1`` 是今天。2026-10-08 的真事：模型想表达「昨天」填了 ``days=1``，
    窗口落到今天、查出 0 场，回了「昨天没查到你有开打的记录」（实际打了 10 场）。
    """
    raw_offset = args.get("day_offset")
    if raw_offset is not None and str(raw_offset).strip() != "":
        try:
            value = int(raw_offset)
        except (TypeError, ValueError):
            value = None
        if value is not None and 0 <= value <= 30:
            window = dota_chat.day_offset_window(value, now)
            if window is not None:
                return window
    days = _clamp_int(args.get("days"), default=0, low=0, high=30)
    return dota_chat.recent_days_window(days, now) if days else None


def _time_args(
    args: dict, ctx: ToolContext
) -> tuple[int, "dota_chat.TimeWindow | None"]:
    """把「场次」与「时间窗口」一起解析出来，返回 ``(count, window)``。

    两者**必须一起算**，所以放在同一个函数里 —— 这正是原先两处逐字重复的那段
    逻辑（2026-10-14 审查报告 4.3「取数准备重复」）：

    * ``count`` = 用户/模型要的场次（``count`` 参数，默认 10，上限
      :data:`MAX_MATCHES_PER_CALL`）；
    * ``window`` = 时间范围（``day_offset`` 优先于 ``days``，见
      :func:`_resolve_tool_window`）；
    * **只要给了时间范围，就把 ``count`` 放宽**到
      :data:`dota_chat.WINDOW_FETCH_LIMIT`：默认 10 场常常只覆盖一两天，
      用户说「这三天」时手上很可能压根没取全，于是答出「他就打了 2 场」这种
      **假否定**。取多了不吃亏（多的场次会被窗口过滤掉）。

    上一句就是为什么不能只抽个「读 count」的 helper 了事 —— 漏掉放宽那一步，
    功能会**静默退化**成原来那个假否定，而且测试不一定抓得到（两处都漏才等价，
    只改一处则是「有时对、有时错」）。
    """
    count = _clamp_int(
        args.get("count"), default=10, low=1, high=MAX_MATCHES_PER_CALL
    )
    window = _resolve_tool_window(args, ctx.now or None)
    if window is not None:
        count = max(count, min(dota_chat.WINDOW_FETCH_LIMIT, MAX_MATCHES_PER_CALL))
    return count, window


async def _fetch(
    ctx: ToolContext,
    account_id: int,
    limit: int,
    filters: dict[str, int] | None = None,
) -> list[dict]:
    """取近期对局。**不带筛选时按两参调用**，兼容离线单测里的简易 context。"""
    if filters:
        return await ctx.fetch_matches(account_id, limit, filters)
    return await ctx.fetch_matches(account_id, limit)


async def _match_filters(
    args: dict, ctx: ToolContext
) -> tuple[dict[str, int], str, list[str]]:
    """把 ``hero`` / ``result`` / ``mode`` / ``lobby`` 解析成数据源参数。

    Returns:
        ``(filters, note, problems)``

        * ``filters`` —— 直接展开给 ``fetch_matches`` 的关键字
          （``hero_id`` / ``win`` / ``lose`` / ``game_mode`` / ``lobby_type``）；
        * ``note`` —— 给人看的口径说明（「英雄 斧王 · 只算胜局」），空串 = 没筛选；
        * ``problems`` —— **认不出的取值**。非空时调用方必须停手，不能当没填：

          把「斧王」猜成别的英雄、或者悄悄退回全英雄，用户拿到的都是一份
          跟他问的不一样的数据，而且看起来完全像真的 —— 这比直接说「没认出来」
          糟得多。同理，接口只支持单个模式，模型要是填了不认识的模式，
          也不能悄悄忽略。
    """
    filters: dict[str, int] = {}
    parts: list[str] = []
    problems: list[str] = []

    raw_hero = str(args.get("hero") or "").strip()
    if raw_hero:
        try:
            heroes = await _guarded(ctx.heroes(), ctx)
        except Exception as e:  # noqa: BLE001 - 拿不到英雄表就没法按英雄筛
            heroes = None
            problems.append(f"取不到英雄表（{type(e).__name__}），没法按英雄筛")
            logger.warning(f"[dota2] query_matches 取英雄表失败：{e}")
        if heroes is not None:
            hit = dota_hero_playstyle.resolve_hero(heroes, raw_hero)
            if hit is None:
                problems.append(f"认不出英雄「{raw_hero}」")
            else:
                filters["hero_id"] = int(hit[0])
                parts.append(f"英雄 {hit[1]}")

    raw_result = str(args.get("result") or "").strip().lower()
    if raw_result:
        key = RESULT_VALUES.get(raw_result)
        if key is None:
            problems.append(f"result 只能填 win / lose，收到「{raw_result}」")
        else:
            filters[key] = 1
            parts.append("只算胜局" if key == "win" else "只算败局")

    raw_mode = str(args.get("mode") or "").strip().lower()
    if raw_mode:
        mode = MODE_VALUES.get(raw_mode)
        if mode is None:
            problems.append(f"mode 只能填 normal / turbo，收到「{raw_mode}」")
        else:
            filters["game_mode"] = mode
            parts.append(f"模式 {_MODE_ZH[mode]}")

    raw_lobby = str(args.get("lobby") or "").strip().lower()
    if raw_lobby:
        lobby = LOBBY_VALUES.get(raw_lobby)
        if lobby is None:
            problems.append(f"lobby 只能填 ranked / normal，收到「{raw_lobby}」")
        else:
            filters["lobby_type"] = lobby
            parts.append(f"大厅 {_LOBBY_ZH[lobby]}")

    return filters, " · ".join(parts), problems


def _window_blank_note(
    name: str,
    window: "dota_chat.TimeWindow",
    matches: list[dict],
    now: float | None,
) -> str:
    """窗口内一场都没有时的回话。

    除了「这段时间没记录」，还必须**告诉模型最近一场是什么时候**，并**明令它
    不要替用户猜原因** —— 否则它会自己编一个解释（2026-10-08 真事：回了
    「昨天没查到你有开打的记录。**是不是熬夜打到凌晨过了四点？**那时候系统就
    划到今天算啦」，纯属脑补，用户看到的是一句假话）。
    """
    lines = [
        f"{name} 在{window.describe()}内没有对局记录"
        "（这份数据是对的，就是**这段时间**他没打）。"
    ]
    newest = None
    for row in matches:
        try:
            ts = int(row.get("start_time") or 0)
        except (TypeError, ValueError):
            continue
        if ts and (newest is None or ts > newest):
            newest = ts
    if newest:
        current = float(now) if now is not None else time.time()
        hours = max(0, int((current - newest) // 3600))
        stamp = time.strftime("%m-%d %H:%M", time.localtime(newest))
        lines.append(
            f"（手上另有最近 {len(matches)} 场其它时段的记录，未计入本次统计；"
            f"最近一场是 {stamp}，约 {hours} 小时前）"
        )
    else:
        lines.append("（手上也没有它其它时段的记录。）")
    lines.append(
        "**如实说这段时间没有记录就行，不要替用户猜原因** —— 别猜「是不是熬夜"
        "打到凌晨过了四点」「是不是没登录」这类话，也不要把口径改成「你最近没打」"
        "（他问的只是那一个时间段）；可以顺手提一句最近一场是什么时候。"
    )
    return "\n".join(lines)


def parse_arguments(raw: Any) -> dict:
    """把模型给的参数解析成字典（容错：非法 JSON 一律当空参数）。"""
    if isinstance(raw, dict):
        return raw
    text = str(raw or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


async def _person(args: dict, ctx: ToolContext) -> tuple[int, str]:
    """解析工具参数里的「查谁」，返回 ``(account_id, 显示名)``。"""
    raw = str(args.get("player") or "").strip()
    return await ctx.resolve_player(raw)


async def _guarded(
    coro: Awaitable[Any], ctx: ToolContext, *, factor: float = 1.0
) -> Any:
    """给工具内部的数据源调用加超时。

    下限只取 0.1 秒：超时值由配置决定，配置成 0 / 负数时回落到
    :data:`DEFAULT_TOOL_TIMEOUT`。**不要**在这里写死一个较大的下限
    （例如 5 秒）—— 那会让「把超时调小」这个配置项彻底失效，
    测试也没法验证超时分支。

    Args:
        factor: 放大倍数。有些调用内部要串好几个接口（英雄池按版本放宽时
            可能连查 3 个版本、每个两次请求），按单接口的超时去卡它必然误杀。
    """
    timeout = float(ctx.timeout or 0) or DEFAULT_TOOL_TIMEOUT
    return await asyncio.wait_for(coro, timeout=max(0.1, timeout * max(1.0, factor)))


async def _pool_of(ctx: ToolContext, account_id: int) -> "dota_pool.HeroPool":
    """按插件配置取一位玩家的英雄池（版本口径 + 含加速模式）。

    口径配置集中在这里读，三个用到英雄池的工具共用一份，避免各读各的
    导致同一个回答里出现两种口径。**取数失败时返回空池**（不抛异常）。
    """
    min_games = _clamp_int(
        ctx.cfg("hero_pool_min_games", dota_pool.DEFAULT_MIN_GAMES),
        default=dota_pool.DEFAULT_MIN_GAMES,
        low=1,
        high=100000,
    )
    max_patches = _clamp_int(
        ctx.cfg("hero_pool_max_patches", dota_pool.DEFAULT_MAX_PATCHES),
        default=dota_pool.DEFAULT_MAX_PATCHES,
        low=1,
        high=20,
    )
    cfg_turbo = ctx.cfg("hero_pool_include_turbo", True)
    cfg_scope = ctx.cfg("hero_pool_patch_scope", True)
    pool = await _guarded(
        dota_pool.collect_hero_pool(
            ctx.api,
            account_id,
            min_games=min_games,
            max_patches=max_patches,
            include_turbo=False if cfg_turbo is False else True,
            patch_scope=False if cfg_scope is False else True,
            timeout=ctx.timeout or dota_pool.DEFAULT_TIMEOUT,
        ),
        ctx,
        factor=3.0,
    )
    return pool


# ---------------------------------------------------------------- 各工具实现


async def _tool_list_players(args: dict, ctx: ToolContext) -> str:
    players = ctx.session_players() or []
    if not players:
        return "本会话没有绑定或监听的玩家，无法按名字查人。可以让用户先绑定账号。"
    lines = [f"本会话可查的玩家共 {len(players)} 位（绑定 / 监听）："]
    for row in players:
        name = str(row.get("name") or "未命名")
        relation = str(row.get("relation") or "")
        account_id = row.get("account_id")
        lines.append(f"· {name}（account_id {account_id}，{relation}）")
    return "\n".join(lines)


async def _tool_query_matches(args: dict, ctx: ToolContext) -> str:
    account_id, name = await _person(args, ctx)
    # 场次与时间窗口一起解析：``day_offset``（「昨天」这类**单日**）优先，其次
    # ``days``（「最近 N 天」，含今天）；都没给 = 不限时间（按最近 N 场统计）。
    # 有窗口时 :func:`_time_args` 会自动放宽取数场次（否则会答出假否定）。
    count, window = _time_args(args, ctx)
    filters, filter_note, problems = await _match_filters(args, ctx)
    if problems:
        # 条件认不出就**停手**：带着半份条件去查，回来的数据跟用户问的不是一回事，
        # 而它看起来完全像真的。宁可让模型换个说法再调一次。
        return (
            "这次没查："
            + "；".join(problems)
            + "。请把认不出的条件去掉或换成能认的写法（英雄可用中文名 / 英文名 / "
            "英雄 ID；result 填 win 或 lose；mode 填 normal 或 turbo；lobby 填 "
            "ranked 或 normal），**不要**当成没填继续查。"
        )
    matches = await _guarded(_fetch(ctx, account_id, count, filters), ctx)
    if not matches:
        if filter_note:
            return (
                f"{name} 没有符合条件的对局（筛选：{filter_note}）。\n"
                "**这不代表他没打过** —— 只是按这些条件筛下来没有记录。"
                "如实说「按这些条件没查到」，不要写成「他最近没打」。"
            )
        return (
            f"{name} 最近没有可用的对局记录"
            "（可能未公开比赛数据，或这段时间没打）。"
        )
    scope_note = ""
    if window is not None:
        scoped = dota_chat.scope_matches(matches, window)
        if not scoped:
            note = _window_blank_note(name, window, matches, ctx.now or None)
            if filter_note:
                note += f"\n（本次筛选条件：{filter_note}）"
            return note
        scope_note = (
            f"（统计口径：{window.describe()}——手上最近 {len(matches)} 场里"
            f"有 {len(scoped)} 场落在范围内，其余 {len(matches) - len(scoped)} 场不计）"
        )
        matches = scoped
    heroes = await _guarded(ctx.heroes(), ctx)
    summary = summarize_matches(matches)
    head = (
        f"=== {name} {window.describe()} 共 {len(matches)} 场 ==="
        if window is not None
        else f"=== {name} 最近 {len(matches)} 场 ==="
    )
    blocks = [head]
    if filter_note:
        # 这一行是给模型看的口径声明：不说清，「最近 N 场」会被它读成全量近况，
        # 进而拿一份「只看斧王」的成绩去评价这个人整体的状态。
        blocks.append(
            f"【筛选】{filter_note} —— 上面这句「最近 {len(matches)} 场」指的是"
            "**符合该条件的**场次，不是他全部的对局。"
        )
    blocks += [
        format_summary_block(summary, heroes),
        "",
        format_match_list(name, account_id, matches, heroes, title="逐场明细"),
    ]
    text = "\n".join(blocks)
    return f"{text}\n\n{scope_note}" if scope_note else text


def _split_names(raw: Any) -> list[str]:
    """把模型给的玩家列表归一成字符串列表（容忍它填成逗号分隔的一整串）。"""
    if isinstance(raw, (list, tuple, set)):
        items = [str(x) for x in raw]
    else:
        text = str(raw or "")
        for sep in ("，", "、", ",", ";", "；", "/", "|", "\n"):
            text = text.replace(sep, "\n")
        items = text.split("\n")
    out: list[str] = []
    for item in items:
        token = item.strip()
        if token and token not in out:
            out.append(token)
    return out


async def _compare_one(
    ctx: ToolContext,
    account_id: int,
    name: str,
    relation: str,
    count: int,
    window: "dota_chat.TimeWindow | None",
) -> tuple["dota_chat.PlayerSnapshot", int]:
    """取一位玩家的近期战绩并套上时间窗口，返回 ``(快照, 窗口外场次数)``。

    单人失败**不影响**其他人：这一位的快照带上 ``error``，其余照常比。
    """
    snapshot = dota_chat.PlayerSnapshot(
        account_id=account_id, name=name, relation=relation
    )
    try:
        rows = await _guarded(ctx.fetch_matches(account_id, count), ctx)
    except asyncio.TimeoutError:
        snapshot.error = "请求超时"
        return snapshot, 0
    except Exception as e:  # noqa: BLE001 - 单人失败不该拖垮整次对比
        # 带上原始消息：模型要靠它判断「是这人没数据」还是「数据源在抖」，
        # 只给一个类型名（`RuntimeError`）等于什么都没说。
        snapshot.error = f"{type(e).__name__}: {str(e)[:80]}"
        logger.warning(f"[dota2] compare_players 取 {name}({account_id}) 失败: {e}")
        return snapshot, 0
    rows = [m for m in (rows or []) if isinstance(m, dict)]
    if window is None:
        snapshot.matches = rows
        return snapshot, 0
    # 口径只在一处生效：``window`` 同时挂到快照上，摘要/明细/对比三处
    # 读的都是 ``scoped``，不会出现「胜率按窗口算、明细却不是」的错位。
    snapshot.matches = dota_chat.scope_matches(rows, window)
    snapshot.window = window
    return snapshot, len(rows) - len(snapshot.matches)


async def _tool_compare_players(args: dict, ctx: ToolContext) -> str:
    """多人横向对比：一次把若干玩家的战绩摊开，并找出同场开黑。

    为什么要有这个工具：横向对比（谁最猛 / 谁最菜 / 谁跟谁一起打的）需要
    **多个人在同一口径下的数据**，而其余查询类工具都是单人视角。让模型逐个调
    ``query_matches`` 会串行取六次数（用户干等好几分钟），且各次的时间范围
    一旦不一致，比出来的高下就站不住。这里一次取完，口径天然一致。
    """
    # 同 query_matches：场次与时间窗口一起解析（见 :func:`_time_args`）。
    count, window = _time_args(args, ctx)

    names = _split_names(args.get("players"))
    problems: list[str] = []
    targets: list[tuple[int, str, str]] = []

    if names:
        limit = _clamp_int(
            ctx.cfg("nlu_chat_max_players", DEFAULT_COMPARE_PLAYERS),
            default=DEFAULT_COMPARE_PLAYERS,
            low=1,
            high=MAX_COMPARE_PLAYERS,
        )
        if len(names) > limit:
            problems.append(f"一次最多比 {limit} 个人，后面的先略过了。")
        for raw in names[:limit]:
            try:
                account_id, label = await ctx.resolve_player(raw)
            except Exception as e:  # noqa: BLE001 - 认不出人要让模型自己换说法
                problems.append(f"「{raw}」没认出来：{str(e)[:80]}")
                continue
            targets.append((account_id, label, ""))
    else:
        rows = ctx.session_players() or []
        limit = _clamp_int(
            ctx.cfg("nlu_chat_max_players", DEFAULT_COMPARE_PLAYERS),
            default=DEFAULT_COMPARE_PLAYERS,
            low=1,
            high=MAX_COMPARE_PLAYERS,
        )
        for row in rows[:limit]:
            try:
                account_id = int(row.get("account_id") or 0)
            except (TypeError, ValueError):
                continue
            if account_id > 0:
                targets.append(
                    (
                        account_id,
                        str(row.get("name") or f"账号{account_id}"),
                        str(row.get("relation") or ""),
                    )
                )

    if not targets:
        hint = "、".join(problems) if problems else ""
        return (
            "没有可对比的对象：本会话既没有绑定 / 监听的玩家，也没认出你点的人。"
            + (f"\n（{hint}）" if hint else "")
            + "\n可以先让用户说清楚要比谁的昵称。"
        )

    # ⚠️ `return_exceptions=True` 不能省（P1-6，2026-10-14 审查）：
    # `_compare_one` 的 docstring 承诺「单人失败不影响其他人」，但它只把
    # `fetch_matches` 包进 try —— 其后的行过滤与 `scope_matches` 并无保护。
    # 一旦那里抛出非预期异常，默认的 gather 会**取消整批**，run_tool 只回一句
    # 「[compare_players 执行失败]」，六个人（含已成功取到的）全部丢弃。
    # 传 True 之后异常会作为返回值出现，下面统一转成带 error 的快照。
    raw_results = await asyncio.gather(
        *(
            _compare_one(ctx, account_id, name, relation, count, window)
            for account_id, name, relation in targets
        ),
        return_exceptions=True,
    )
    results: list[tuple["dota_chat.PlayerSnapshot", int]] = []
    for target, item in zip(targets, raw_results):
        if isinstance(item, BaseException):
            account_id, name, relation = target
            logger.warning(f"[dota2] compare_players 处理 {name}({account_id}) 失败: {item}")
            snap = dota_chat.PlayerSnapshot(
                account_id=account_id, name=name, relation=relation
            )
            snap.error = f"{type(item).__name__}: {str(item)[:80]}"
            results.append((snap, 0))
        elif isinstance(item, tuple) and len(item) == 2:
            results.append(item)
        else:
            # 形状不对也算这一位失败，同样不拖垮整批。
            account_id, name, relation = target
            logger.warning(f"[dota2] compare_players 处理 {name} 返回形状异常: {item!r}")
            snap = dota_chat.PlayerSnapshot(
                account_id=account_id, name=name, relation=relation
            )
            snap.error = "内部返回形状异常"
            results.append((snap, 0))
    snapshots = [item[0] for item in results]
    excluded = sum(item[1] for item in results)
    heroes = await _guarded(ctx.heroes(), ctx)
    now = ctx.now or None

    with_data = [s for s in snapshots if s.games]
    failed = [s for s in snapshots if s.error]
    empty = [s for s in snapshots if not s.error and not s.games]
    if not with_data:
        # ⚠️ **一个人都没取到 = 这个工具这次失败了**，必须显式登记。
        # 这一条是 P0 级修复（2026-10-14 审查）：本函数把取数异常吞成快照的
        # `error` 正常返回，`run_tool` 看不到抛出、失败计数永不累加 ——
        # 于是数据源整体挂掉时，模型每轮重调 `compare_players` 都会**重新并行
        # 取 N 个人**（各默认 180 秒），配额照烧、短路永不生效；
        # 而同一份故障下 `query_matches` 却能正常短路，两种相反行为。
        # 注意只在**全员失败**时登记：有人取到（哪怕别人失败）说明工具本身没坏，
        # 那是「某个账号没数据」，不是「工具坏了」。
        if failed and len(failed) == len(snapshots):
            ctx.note_failure("compare_players")
        period = window.describe() if window is not None else "最近一段时间"
        detail = "；".join(
            f"{s.name}（{s.error}）" if s.error else f"{s.name}（{period}内 0 场）"
            for s in snapshots
        )
        return (
            f"{period}内这 {len(snapshots)} 个人都没有可用的对局记录：{detail}。\n"
            "**如实说这段时间没有记录就行，不要替用户猜原因** —— 别猜「是不是熬夜"
            "打到凌晨过了四点」「是不是没登录」，也不要把口径改成「最近没人打」"
            "（他问的只是那一个时间段）。"
        )

    head = (
        f"=== {len(snapshots)} 人横向对比（口径：{window.describe()}）==="
        if window is not None
        else f"=== {len(snapshots)} 人横向对比（每人最近 {count} 场）==="
    )
    lines = [head]
    if window is not None and excluded:
        lines.append(
            f"（时间范围外的场次已剔除，共 {excluded} 场不计入任何统计；"
            "下面每人的数字都只算范围内的场次）"
        )
    lines.append("")

    for snap in snapshots:
        lines.append(snap.summary_line(now))
        # 变量名带上 `_lines`：本函数上面已经有一个 `detail`（是**字符串**，
        # 拼「哪些人没有数据」那句），复用同一个名字会被静态检查器判成
        # 「把 list 赋给 str」（2026-10-14 引入 mypy 时抓到）。
        detail_lines = snap.detail_lines(heroes, now)
        if detail_lines:
            lines.extend(detail_lines)
    lines.append("（上面缩进的行是对应玩家的逐场明细）")

    comparison = dota_chat.format_comparison_block(snapshots)
    if comparison:
        lines.append("")
        lines.append(comparison)

    # 同场开黑：唯一能直接横向比高下的场景（同一局里对位 / 同队）。
    party = dota_chat.format_party_block(snapshots, heroes, now)
    if party:
        lines.append("")
        lines.append(party)

    tail: list[str] = []
    if failed:
        tail.append(
            "没取到数据的："
            + "、".join(f"{s.name}（{s.error}）" for s in failed)
            + " —— 别提他们的数字。"
        )
    if empty:
        period = window.describe() if window is not None else "最近这段时间"
        tail.append(
            f"{'、'.join(s.name for s in empty)} 在{period}内一场没打"
            "（这是「确实没打」，不是数据没取到）。"
        )
    if problems:
        tail.append("另外：" + " ".join(problems))
    if tail:
        lines.append("")
        lines.extend(tail)

    return "\n".join(lines)


async def _tool_query_hero_pool(args: dict, ctx: ToolContext) -> str:
    account_id, name = await _person(args, ctx)
    pool = await _pool_of(ctx, account_id)
    if pool.failed:
        # ⚠️ 「没取到」≠「没公开」（P1-2）：前者是这一次的取数故障（可重试），
        # 后者是对账号下的结论。以前两者共用一句话，超时会被讲成
        # 「该账号未公开比赛数据」—— 一个查不出来的指控。
        return (
            f"⚠️ 查询 {name} 的英雄池时数据源没有返回结果（{pool.error}）。\n"
            "这是**这一次没取到**，不代表该账号没有公开数据 —— 可以稍后重试。"
        )
    if not pool.has_data:
        return f"没有取到 {name} 的英雄池数据（可能该账号未公开比赛数据）。"
    heroes = await _guarded(ctx.heroes(), ctx)
    text = dota_pool.format_hero_pool(pool, name, heroes, top=12)
    note = dota_pool.hero_pool_note(pool)
    return text + ("\n\n（口径：" + note + "）" if note else "")


async def _tool_query_profile(args: dict, ctx: ToolContext) -> str:
    account_id, name = await _person(args, ctx)
    profile = await _guarded(ctx.api.get_player(account_id), ctx)
    if not profile:
        return f"数据源查不到账号 {account_id}（{name}）。"
    wl = await _guarded(ctx.api.get_player_wl(account_id), ctx)
    heroes = await _guarded(ctx.heroes(), ctx)
    # 「常用英雄」也按同一份版本口径取，否则档案里的英雄会是几年前的老黄历
    pool = await _pool_of(ctx, account_id)
    text = format_player_profile(profile, wl or {}, pool.rows, heroes)
    if pool.has_data:
        text += f"\n常用英雄口径: {dota_pool.hero_pool_scope_text(pool)}"
    return text


async def _meta_board(ctx: ToolContext, position: str = "") -> tuple[list[dict], dict, dict]:
    """拉版本英雄榜的行与口径信息（供两个工具共用）。"""
    hero_stats = await _guarded(ctx.api.get_hero_stats(), ctx)
    heroes = await _guarded(ctx.heroes(), ctx)
    patch = await _guarded(ctx.api.get_latest_patch(), ctx)
    rows, meta = hero_meta_rows(
        hero_stats or [],
        position=position,
        min_pick=int(ctx.cfg("hero_meta_min_pick", 0) or 0),
    )
    return rows, meta, {"heroes": heroes, "patch": patch}


def _board_sizes(ctx: ToolContext) -> dict[str, int]:
    return {
        "top": max(1, int(ctx.cfg("hero_meta_board_size", 10) or 10)),
        "hot_top": max(0, int(ctx.cfg("hero_meta_hot_size", 5) or 0)),
        "cold_top": max(0, int(ctx.cfg("hero_meta_cold_size", 3) or 0)),
    }


async def _tool_query_meta(args: dict, ctx: ToolContext) -> str:
    position = match_position(str(args.get("position") or ""))
    rows, meta, extra = await _meta_board(ctx, position)
    if not rows:
        return "没有拿到版本英雄数据（数据源可能暂时不可用），稍后再试。"
    sizes = _board_sizes(ctx)
    text = format_hero_meta_board(
        rows, meta, extra["heroes"], patch=extra["patch"], **sizes
    )
    note = hero_meta_note(meta, extra["patch"])
    return text + ("\n\n" + note if note else "")


async def _tool_recommend_heroes(args: dict, ctx: ToolContext) -> str:
    position = match_position(str(args.get("position") or ""))
    account_id, name = await _person(args, ctx)
    rows, meta, extra = await _meta_board(ctx, position)
    if not rows:
        return "没有拿到版本英雄数据（数据源可能暂时不可用），稍后再试。"

    pool = await _pool_of(ctx, account_id)
    hero_rows = pool.rows
    matches = await _guarded(
        ctx.fetch_matches(
            account_id,
            _clamp_int(
                ctx.cfg("default_match_count", 20),
                default=20,
                low=1,
                high=MAX_MATCHES_PER_CALL,
            ),
        ),
        ctx,
    )
    if not hero_rows and not matches:
        return f"没有查到 {name} 的英雄池与近期对局，做不了个人适配。"

    text = pick_heroes_for_player(rows, hero_rows or [], matches or [], extra["heroes"])
    scope = f"（位置筛选：{position}）" if position else ""
    if not text:
        return (
            f"{name} 的英雄池里没有版本强势英雄，近期记录也不足以判断他常打的位置，"
            f"筛不出合适的{scope}。"
        )
    header = f"=== 版本强势英雄里适合 {name} 的{scope} ==="
    lines = [header]
    if pool.has_data:
        lines.append(f"（英雄池口径：{dota_pool.hero_pool_scope_text(pool)}）")
    lines.append(hero_meta_note(meta, extra["patch"]))
    lines.append(text)
    return "\n".join(lines)


async def _tool_query_hero_playstyle(args: dict, ctx: ToolContext) -> str:
    """英雄当前版本打法：高分段（STRATZ）+ 职业局 / 全分段出装（OpenDota）。

    两块数据源分工明确、各自可能缺席，所以是「分别取、缺哪块说哪块」，
    而不是「一起失败就整段不给」：
    ``get_hero_playstyle``（固定走 STRATZ）拿位置 / 出门装 / 鞋子；
    ``get_hero_item_popularity`` 与 ``get_hero_stats``（走 OpenDota）拿出装路线
    与职业赛数据。

    对线（``laneOutcome``）要**问两次**：主位置得先从 ``stats`` 里算出来，
    才能拿它去限定 ``positionIds`` —— 那个接口返回行里的 ``position`` 字段
    不可信（实测斧王 94% 三号位，行却全标成 ``POSITION_1``），只能靠请求参数
    筛。算不出主位置时干脆不问（问了也是混合位置的糊涂数据）。
    """
    heroes = await _guarded(ctx.heroes(), ctx)
    if not heroes:
        return "没有拿到英雄常量表（数据源暂时不可用），查不了英雄打法，稍后再试。"
    resolved = dota_hero_playstyle.resolve_hero(heroes, args.get("hero"))
    if resolved is None:
        raw = str(args.get("hero") or "").strip() or "（没给名字）"
        return (
            f"认不出英雄「{raw}」。请让用户说中文英雄名（如「敌法师」）或英雄 ID；"
            "拿不准的名字不要猜，问清楚再查。"
        )
    hero_id, hero_name = resolved

    notes: list[str] = []
    bracket = dota_hero_playstyle.BRACKET_HIGH

    # ① 高分段：位置 / 出门装 / 鞋子 —— 只在 STRATZ 侧存在
    play = await _guarded(ctx.api.get_hero_playstyle(hero_id, bracket=bracket), ctx)
    play = play if isinstance(play, dict) else {}
    if not play.get("stats"):
        notes.append("高分段这一块没取到：STRATZ 未配置 Key 或暂时不可用。")

    # ①' 对线：必须带上主位置去问（见上面的说明）
    lane: list[dict] = []
    position = dota_hero_playstyle.main_position(play.get("stats"))
    if position:
        lane_rows = await _guarded(
            ctx.api.get_hero_lane_outcome(hero_id, position=position, bracket=bracket),
            ctx,
        )
        if isinstance(lane_rows, list):
            lane = lane_rows
    elif play.get("stats"):
        notes.append("位置样本太少，判不出主位置，对线这一块没有取。")

    # ①'' 高分段完整出装（``itemFullPurchase``）—— 同样必须带上主位置去问。
    # 它的计数**不能折算百分比**（与 stats 场次不是一个样本池），
    # 只用来排先后、算典型成型时间与对局胜率。口径见 dota_hero_playstyle 模块。
    high_items: list[dict] = []
    if position:
        hi_rows = await _guarded(
            ctx.api.get_hero_item_purchase(hero_id, position=position, bracket=bracket),
            ctx,
        )
        if isinstance(hi_rows, list):
            high_items = hi_rows
        if play.get("stats") and not high_items:
            notes.append("高分段出装这一块没取到（STRATZ 暂时不可用）。")

    # ② 全分段出装路线（OpenDota）
    item_pop = await _guarded(ctx.api.get_hero_item_popularity(hero_id), ctx)
    item_pop = item_pop if isinstance(item_pop, dict) else {}
    if not item_pop:
        notes.append("全分段出装路线没取到（OpenDota 暂时不可用）。")

    # ③ 职业局：OpenDota /heroStats 里该英雄的 pro_* 字段（最近 7 天职业赛）
    pro: dict = {}
    stats_rows = await _guarded(ctx.api.get_hero_stats(), ctx)
    if not stats_rows:
        notes.append("职业赛数据没取到（OpenDota 暂时不可用）。")
    for row in stats_rows or []:
        if not isinstance(row, dict):
            continue
        raw_row_id = row.get("id")
        if raw_row_id is None:
            continue
        try:
            row_id = int(raw_row_id)
        except (TypeError, ValueError):
            continue
        if row_id == hero_id:
            pro = {
                "pro_pick": row.get("pro_pick"),
                "pro_win": row.get("pro_win"),
                "pro_ban": row.get("pro_ban"),
            }
            break

    # 道具中文名：优先用插件注入的**已中文化**常量表，没有才退回数据源原始表
    items: dict = {}
    if ctx.items is not None:
        raw_items = await _guarded(ctx.items(), ctx)
        if isinstance(raw_items, dict):
            items = raw_items
    if not items:
        raw_items = await _guarded(ctx.api.get_items(), ctx)
        if isinstance(raw_items, dict):
            items = raw_items

    return dota_hero_playstyle.format_hero_playstyle(
        hero_name=hero_name,
        stats=play.get("stats"),
        starting=play.get("starting"),
        boots=play.get("boots"),
        lane=lane,
        high_items=high_items,
        item_pop=item_pop,
        pro=pro,
        items=items,
        notes=notes,
    )


# ---------------------------------------------------- 英雄画像知识库


#: 知识库没接上时的统一答复。**不能拿模型自己的常识顶上** ——
#: 那正是这套画像要防的事（换个模型结论就飘）。但要说清「查不到」而不说「不存在」。
_HERO_KB_OFF = (
    "英雄画像知识库暂时不可用（宿主没配嵌入模型，或知识库没建起来）。"
    "如实告诉用户「这一块查不了」；**不要用你自己的常识替他作答** —— "
    "这份画像的意义就是替代模型凭印象判断。"
)


async def _tool_query_hero_profile(args: dict, ctx: ToolContext) -> str:
    """查**单个或一组英雄的画像**：克制谁、被谁克制、什么算失职。

    与 ``query_hero_playstyle`` 的分工（**这条必须分清，否则模型会混用**）：

    * ``query_hero_playstyle`` 查的是**统计出来的当前版本数据**：出装热度、
      出场率、职业赛表现、高分段位置分布。它回答「这版本大家怎么玩」。
    * 本工具查的是**人工整理的判读基准**：这英雄的输出来自哪里、做不到什么、
      克谁、怕谁、怕的东西怎么应对、什么算失职。它回答「他这局该做什么」，
      **不含任何统计数字**，也不随版本更新。

    两条取数路径：

    1. 有知识库（``ctx.hero_kb_search``）→ 走向量检索，支持**不带英雄名的
       语义问法**（「什么英雄克制高蓝上限的法师」）。
    2. 没有知识库 → 退化到**本地精确查找**：按英雄名命中
       ``hero_profiles.json`` 里那一条。这条路不需要嵌入也不联网，
       只是答不了语义问法（会如实说明）。
    """
    raw = str(args.get("hero") or "").strip()
    topic = str(args.get("topic") or "").strip()
    hero = raw
    if not hero:
        return (
            "没给英雄名或问题。请让用户说要查哪个英雄（如「敌法师」），"
            "或者直接问「什么英雄克制高蓝上限的法师」这类问题。"
        )

    # 有知识库：走检索（能处理语义问法，也能处理「英雄名 + 话题」）
    if ctx.hero_kb_search is not None:
        query = hero if not topic else f"{hero} {topic}"
        try:
            text = await ctx.hero_kb_search(query, hero=hero)
        except Exception as e:  # noqa: BLE001
            ctx.note_failure("query_hero_profile")
            return (
                f"知识库检索出错（{type(e).__name__}: {e}）。"
                "如实说明这一块暂时查不到，不要自己编一份画像。"
            )
        if text:
            return text
        # 走到这里说明知识库在、但没命中 —— 继续走本地精确查找兜底

    # 本地精确查找（也作为知识库没命中时的兜底）
    kb = getattr(ctx, "hero_kb", None)
    if kb is None:
        return _HERO_KB_OFF
    heroes = await _guarded(ctx.heroes(), ctx)
    profile = {}
    display = hero
    if isinstance(heroes, dict):
        # 先按中文名反查 id，再把 id 交给画像表
        for hid, info in heroes.items():
            name = ""
            if isinstance(info, dict):
                name = str(info.get("name_zh") or info.get("localized_name") or "")
            if name and name == hero:
                profile = kb.profile(hid)
                display = name
                break
    if not profile:
        return (
            f"没有找到「{hero}」的画像。可能原因：① 这个名字不在英雄表里；"
            "② 知识库与本地表都没有这一条。如实告诉用户查不到，不要凭印象编。"
        )
    return dota_hero_kb.render_profile_text(display, profile)


# ---------------------------------------------------- 职业赛事 / 战队 / 转会


#: 赛事数据源没接上时的统一答复。**要模型如实说没取到**，不能拿记忆里的赛果顶上。
_ESPORTS_OFF = (
    "赛事数据源没有启用（插件配置里关掉了，或当前环境没有它）。"
    "如实告诉用户「职业赛事这块暂时查不了」，**不要用你记忆里的赛果替他作答**。"
)


async def _esports_guard(
    coro: Awaitable[Any], ctx: ToolContext, *, tool: str = ""
) -> tuple[Any, str]:
    """给赛事数据源调用套上超时与降级，返回 ``(结果, 说明)``。

    说明非空即「这块没取到」，文字直接可读、可以原样转述给用户。限流单独
    区分出来：它**不是**「没有这条数据」，而模型最容易在这里犯错 ——
    把「查不到」讲成「不存在」。所以这里点名要求不许拿记忆补。

    限流这条还多一层纪律（2026-10-13 加）：**不许给时间承诺**。避让时长是插件
    自己估的止损，站点那侧的解封要人工过校验，写「稍后再试」就是替我们许一个
    兑现不了的承诺（原来那句「请如实说明稍后再试」就是这个毛病）。

    ``tool``：**对外工具名**，必传。降级路径不抛异常，:func:`run_tool` 看不到
    失败，所以这里要替它登记（见 :meth:`ToolContext.note_failure`）——
    没有名字就记不了账，数据源整体挂掉时赛事类工具会一直重试、短路永不生效。

    ⚠️ 为什么不从协程对象反推名字（试过，不可靠）：实测调用方传进来的是
    ``dota_esports.collect_tournament`` / ``collect_team_page`` / ``collect_transfers``,
    即**赛事模块内的函数**，按函数名映射到工具名要维护一份易漂的对照表。
    直接由调用方传名字最稳 —— 它本来就知道自己在实现哪个工具。
    """
    try:
        return await _guarded(coro, ctx, factor=2.0), ""
    except dota_esports.EsportsRateLimited as e:
        ctx.note_failure(tool)
        # 注意**别把它括在括号里**：e 自己的文案里就可能带括号（HTTP 429 那种），
        # 套一层就变成嵌套括号。（`DEFAULT_UA` 上就栽过同一坑。）
        return None, (
            f"赛事数据源被限流：{e}。这不是「没有这条数据」，而是**这一块现在取不到**；"
            "如实说明取不到即可，**不要**给用户任何「等多久就能查到」的时间承诺"
            "（那个分钟数只是插件自己估的止损，不是数据源恢复时间），"
            "也不要改用你记忆里的赛果作答。"
        )
    except dota_esports.EsportsError as e:
        ctx.note_failure(tool)
        return None, f"赛事数据源暂时不可用：{e}。这块没取到，请如实说明。"
    except asyncio.TimeoutError:
        ctx.note_failure(tool)
        return None, "赛事数据源响应超时，这块没取到。"
    except Exception as e:  # noqa: BLE001 —— 赛事源挂掉不该打断整轮问答
        ctx.note_failure(tool)
        return None, f"赛事数据源读取失败（{type(e).__name__}），这块没取到。"


async def _safe_data(coro: Awaitable[Any], ctx: ToolContext) -> tuple[Any, str]:
    """跑一次**插件自有数据源**（OpenDota / STRATZ）的调用，返回 ``(结果, 说明)``。

    ``ctx.api`` 正常时永不抛（门面把异常都转成了空结果），但工具层不该
    赌这一点：一旦这里抛出去，整轮问答只剩一句「执行失败」，连另一条
    数据源（赛事 wiki）已经拿到的内容也一起丢了。所以这里兜住并记一句
    说明，让另一条链路照常输出。

    ⚠️ 这里**不登记失败计数**，理由是它认不出调用者：``_safe_data`` 被
    ``query_matches`` / ``query_player_info`` / ``compare_players`` /
    ``query_tournament`` 等多处复用，传进来的协程名五花八门
    （``_fetch_matches`` / ``_compare_one`` / ``get_pro_matches`` …），
    按函数名记账会记到一堆永远不会被 :func:`is_disabled` 查到的键上 ——
    **记账记错比不记账更糟**（失败计数分散在假键里，真工具永远短路不了）。

    所以「谁失败了」由**调用方自己**在拿到非空说明时登记 —— 见
    :func:`_tool_compare_players`（全员失败分支）等处的 ``ctx.note_failure(...)``。
    """
    try:
        return await _guarded(coro, ctx), ""
    except asyncio.TimeoutError:
        return None, "数据源响应超时，这块没取到。"
    except Exception as e:  # noqa: BLE001
        return None, f"数据源读取失败（{type(e).__name__}），这块没取到。"




#: ``/proMatches`` 最多往回翻几页（每页约 100 场）来建「队 ID → 队名」对照。
#:
#: 为什么要翻页：``/leagues/{id}/matches`` **队名恒为 null**，只有 team_id；
#: 而 ``/proMatches`` 的行两样都带。实测一页约覆盖两个月，翻到赛事开始日期
#: 通常 1~2 页就够；6 页是硬上限（防止查一个远古赛事时把预算烧光）。
MAX_PRO_MATCH_PAGES = 6


async def _league_team_names(
    ctx: "ToolContext", needed: set[int], since_ts: float
) -> tuple[dict[int, str], str]:
    """``/proMatches`` 翻页建 ``team_id → 队名``；返回 ``(映射, 说明)``。

    停止条件有三个，命中任一即停：**需要的 ID 全齐了** / 已经翻回赛事开始日期
    之前 / 撞到页数上限。第一个条件是为了**少发请求** —— 一场赛事的参赛队只有
    个位数，通常第一页就齐了。
    """
    names: dict[int, str] = {}
    cursor: int | None = None
    pages = 0
    note = ""
    while pages < MAX_PRO_MATCH_PAGES:
        rows, why = await _safe_data(
            ctx.api.get_pro_matches(limit=100, before_match_id=cursor), ctx
        )
        if not isinstance(rows, list) or not rows:
            note = why or ""
            break
        pages += 1
        for team_id, name in dota_esports.od_team_name_index(rows).items():
            names.setdefault(team_id, name)
        if needed and needed <= set(names):
            break
        stamps = [r.get("start_time") for r in rows if isinstance(r.get("start_time"), (int, float))]
        earliest = min(stamps) if stamps else 0
        if since_ts and earliest and earliest < since_ts - 3 * 86400:
            break
        try:
            cursor = min(int(r["match_id"]) for r in rows if r.get("match_id"))
        except (TypeError, ValueError, KeyError):
            break
    return names, note


async def _tournament_results(
    ctx: "ToolContext", data: dict
) -> tuple[list[dict], list[str]]:
    """从对局库给这个赛事**兜底**，返回 ``(结果行, 说明)``。

    赛程与比分**以赛事页为准** —— 页面自己就逐局记着胜负（见
    :func:`dota_esports._series_from_maps`）。这里只解决两种缺口：赛事页**还没记**
    结果的那几场，以及赛事页**压根没列**出的对局（后者由 :func:`merge_schedule`
    单独计数交代）。:func:`merge_schedule` 保证已经给出的比分不会被这里覆盖。

    两步（报告 §7 方案 C 实测可行的那条路）：

    1. ``/leagues/{league_id}/matches`` 一次拿全部对局；
    2. 用赛事页给出的**参赛队名单**求交集切出这个赛区的那些对局 —— 因为同一个
       ``leagueid`` 会把多个赛区合在一起（``DreamLeague Season 30 Qualifiers``
       就是 SEA / 中国 / 东欧 … 合体）。

    **切不出来就不给结果**，绝不把别的赛区的对局当成这个赛事的；这一点宁可
    说「对不上」也不能猜 —— 猜出来的比分会被模型当成事实讲给用户。
    """
    league_id = str(data.get("leagueid") or "").strip()
    if not league_id:
        return [], [
            "这个赛事页里没有 OpenDota 的联赛编号，**比分 / 结果**这一块取不到"
            "（上面的赛程是社区 wiki 的排期，照常可用）。"
        ]
    rows, why = await _safe_data(ctx.api.get_league_matches(int(league_id)), ctx)
    if not isinstance(rows, list) or not rows:
        return [], [f"OpenDota 那边这个联赛的对局没取到（{why or '空结果'}）。"]

    info = data.get("info") or {}
    since = dota_esports.date_to_ts(dota_esports.parse_date(str(info.get("sdate") or "")))
    until = dota_esports.date_to_ts(dota_esports.parse_date(str(info.get("edate") or "")))
    team_names = {
        str(t.get("name") or "").strip()
        for t in (data.get("teams") or [])
        if str(t.get("name") or "").strip()
    }
    needed: set[int] = set()
    for row in rows:
        stamp = row.get("start_time")
        if since and isinstance(stamp, (int, float)) and stamp < since - 86400:
            continue
        if until and isinstance(stamp, (int, float)) and stamp > until + 86400:
            continue
        for side in ("radiant", "dire"):
            try:
                needed.add(int(row.get(f"{side}_team_id") or 0))
            except (TypeError, ValueError):
                continue
    needed.discard(0)
    team_ids, _page_note = await _league_team_names(ctx, needed, since)

    series = dota_esports.od_league_series(
        rows, team_ids=team_ids, team_names=team_names, since=since, until=until
    )
    if series:
        return series, []
    if not team_names:
        return [], [
            "赛事页没有参赛队名单，切不出这个赛区的对局 —— **不给比分**，"
            "免得把同一个联赛里别的赛区的比赛算到这里。"
        ]
    return [], [
        f"联赛里共 {len(rows)} 场，但没有一场能同时对上本赛事的参赛队名单 ——"
        "可能还没开打、也可能是 OpenDota 把多个赛区合在一个联赛名下切不开；"
        "**这里不给比分**，赛程以赛事页为准。"
    ]


#: 「今天 / 接下来」赛程末尾的引导句。
_SCHEDULE_TAIL = (
    "\n> 想看某个赛事的**完整赛程与比分**，直接说赛事名"
    "（如「BLAST SLAM IX 中国区」）。"
)


async def _today_schedule(ctx: "ToolContext", *, region: str = "", days: int = 2) -> str:
    """「今天 / 接下来有什么比赛」—— Liquipedia 的**日程池**，跨赛事。

    这条路**默认不走 OpenDota**。``/proMatches`` 是**结果池**（滞后约 2.4 小时、
    只有已结束的对局），结构上答不了「正在打 / 还没打」这件事：2026-10-16 真机，
    用户问「今天正在打的中国区预选赛」，模型连问两轮拿到的都是东南亚 / 西欧的
    **已结束**对局，一场中国区都没有 —— 于是开始猜赛事名，三次全错。
    Liquipedia 的赛事页则把**没开打**的比赛也挂着，``insource`` 搜索还能一次
    列出当天的全部赛事页（实测 6 页，含用户问的 BLAST 中国区）。

    降级是**明示的**：只有 Liquipedia 一条都没给出时才退回结果池 —— 不是为凑数，
    是让用户知道「今天确实有比赛，只是都打完了」（口径由结果池自己写出来）。
    """
    if ctx.esports is None:
        return _ESPORTS_OFF
    data, note = await _esports_guard(
        dota_esports.collect_daily_schedule(ctx.esports, days=days, region=region),
        ctx, tool="query_tournament",
    )
    data = data if isinstance(data, dict) else {}
    notes: list[str] = [str(n) for n in (data.get("notes") or []) if n]
    if note:
        notes.append(note)
    data["notes"] = notes
    if data.get("events"):
        return dota_esports.format_daily_schedule(data) + _SCHEDULE_TAIL
    if region or note:
        # ① 用户点名了赛区 ② 数据源本身有问题 —— 都不拿结果池搪塞
        return dota_esports.format_daily_schedule(data)
    # ③ Liquipedia 没搜到排期：明示降级到「已收录（已打完）的战果」
    return await _recent_pro_matches(ctx)


async def _recent_pro_matches(ctx: "ToolContext") -> str:
    """**降级路径**：Liquipedia 没给出排期时，退回「已收录（= 已打完）的战果」。

    这条路是 OpenDota 的**结果池**（滞后约 2.4 小时、只有已结束的对局），
    所以**只能**由 :func:`_today_schedule` 在明知今日无排期时调用 —— 它长得像
    「今天有什么比赛」的标准答案，不标注口径，模型就会把「今天没别的比赛了」
    当成事实讲给用户（报告方案 B-10）。
    """
    rows, note = await _safe_data(ctx.api.get_pro_matches(limit=200), ctx)
    if note and ctx.esports is None:
        return _ESPORTS_OFF
    rendered = dota_esports.format_pro_matches(
        dota_esports.od_pro_match_rows(rows if isinstance(rows, list) else [], limit=12)
    )
    if not rows:
        rendered += f"\n> {note or '近期职业比赛没取到。'}"
    rendered += (
        "\n> Liquipedia 上没搜到今天/明天的排期，上面这些是 OpenDota 里"
        "**已经打完**的对局。想知道某个赛事的赛程 / 名次 / 积分榜，说赛事名即可"
        "（如「TI 2026」「梦幻联赛 S30 中国区」）。"
    )
    return rendered


async def _tool_query_tournament(args: dict, ctx: ToolContext) -> str:
    """赛事信息：不填赛事名时退回「近期职业比赛一览」。"""
    query = str(args.get("query") or "").strip()

    # ① 没给赛事名 —— 「今天 / 接下来有什么比赛」（Liquipedia 日程池，跨赛事）
    if not query:
        return await _today_schedule(ctx)

    # ② 只给了赛区、没有赛事基干（「那个中国区预选赛」）——
    #    不再干巴巴地反问，直接按赛区给出**今天的赛程**（用户要的就是这个）
    base, _year, _season, region = dota_esports.tournament_parts(query)
    if not base:
        if region:
            return await _today_schedule(ctx, region=region, days=1)
        return (
            "需要先知道是哪个赛事。给个赛事名（「TI 2026」「BLAST Slam 9 中国区」），"
            "或者说个赛区（「中国区」）我按今天的赛程找。"
        )

    # ③ 指定赛事
    if ctx.esports is None:
        return _ESPORTS_OFF
    data, note = await _esports_guard(
        dota_esports.collect_tournament(ctx.esports, query), ctx, tool="query_tournament"
    )
    data = data if isinstance(data, dict) else {}
    notes: list[str] = list(data.get("notes") or [])
    if note:
        notes.append(note)
    if not data.get("page"):
        head = f"没查到赛事「{query}」的页面。"
        return "\n".join([head] + [f"> {n}" for n in notes])

    # ④ 用对局库兜底：赛事页**自己就逐局记着胜负**（比分以它为准），
    #    只有它还没记的那几场、以及赛事页压根没列的对局，才从这里补。
    results, extra_notes = await _tournament_results(ctx, data)
    notes.extend(extra_notes)

    return dota_esports.format_tournament(
        query=query,
        page=str(data.get("page") or ""),
        info=data.get("info") or {},
        teams=data.get("teams") or [],
        slots=data.get("slots") or [],
        tables=data.get("tables") or [],
        swiss=data.get("swiss") or {},
        matches=data.get("matches") or [],
        results=results,
        notes=notes,
    )


async def _tool_query_esports_team(args: dict, ctx: ToolContext) -> str:
    """战队/选手：OpenDota 给队 ID 与战绩，Liquipedia 给赛区与阵容。"""
    query = str(args.get("team") or "").strip()
    if not query:
        return "需要给出战队名（中文昵称、英文名或缩写都行）。"

    notes: list[str] = []
    info: dict = {}
    roster_rows: list[dict] = []
    inactive_rows: list[dict] = []
    page = ""

    # ① OpenDota：名字 → 队 ID → 评分 / 总胜负 / 现役阵容 / 近期战绩
    #
    # OpenDota 的队伍索引只有**英文名与英文简称**，所以中文昵称（「雪碧」「液体」）
    # 必须先用别名表换成英文名再去匹配 —— 真机第一次验收就是漏了这一步，
    # 结果问「雪碧」时整块 OpenDota 数据（评分 / 阵容 / 战绩）全丢。
    od: dict = {}
    recent: list[dict] = []

    async def _load_od(team_row: dict) -> tuple[dict, list[dict], list[dict]]:
        """按队 ID 取评分 / 总胜负 + 现役阵容 + 近期战绩。"""
        team_id = team_row.get("team_id")
        detail, _ = await _safe_data(ctx.api.get_team(team_id), ctx)
        detail = detail if isinstance(detail, dict) and detail else dict(team_row)
        players, _ = await _safe_data(ctx.api.get_team_players(team_id), ctx)
        rows = dota_esports.od_roster(players if isinstance(players, list) else [])
        matches, _ = await _safe_data(ctx.api.get_team_matches(team_id, limit=20), ctx)
        recent_rows = dota_esports.od_recent_rows(
            matches if isinstance(matches, list) else [],
            int(team_id or 0),
            limit=10,
        )
        return detail, rows, recent_rows

    index, index_note = await _safe_data(ctx.api.get_teams_index(), ctx)
    index = index if isinstance(index, list) else []
    alias = dota_esports.team_alias(query)
    row = dota_esports.match_od_team(index, query)
    if row is None and alias != query:
        row = dota_esports.match_od_team(index, alias)
    if row is None:
        # 兜底：`/teams` 索引**恰好只有评分最高的 1000 支**（实测最低 1084 分），
        # 二线队根本不进去 —— 问 Nemiga Gaming 时整块 OpenDota 数据全丢，
        # 而它在最近职业比赛里明明有记录。`/proMatches` 的行里带队名与队 ID，
        # 正好补上这个映射（只认完整队名的精确匹配，不放宽成猜）。
        prov, _ = await _safe_data(ctx.api.get_pro_matches(limit=100), ctx)
        row = dota_esports.find_team_in_pro_matches(
            prov if isinstance(prov, list) else [], query, alias
        )
    if row:
        od, roster_rows, recent = await _load_od(row)
    else:
        notes.append(
            index_note
            or (
                f"OpenDota 的队伍索引里没匹配到「{query}」"
                "（索引只覆盖评分最高的 1000 支队，最近职业比赛里也没找到这个队名），"
                "所以没有评分与近期战绩。"
            )
        )

    # ② Liquipedia：赛区 / 教练 / 阵容（社区数据，可能滞后）
    if ctx.esports is not None:
        data, note = await _esports_guard(
            dota_esports.collect_team_page(ctx.esports, query),
            ctx,
            tool="query_esports_team",
        )
        if isinstance(data, dict) and data:
            page = str(data.get("page") or "")
            info = data.get("info") or {}
            lp_roster = data.get("roster") or []
            if lp_roster:
                roster_rows = lp_roster
            inactive_rows = data.get("inactive") or []
            notes.extend(data.get("notes") or [])
        if note:
            notes.append(note)
    else:
        notes.append("赛事数据源没启用，赛区 / 教练 / 阵容这块没有取。")

    if not info and not od:
        return "\n".join(
            [f"没查到战队「{query}」的信息。"] + [f"> {n}" for n in notes]
        )

    # ⚠️ 走到这里说明**至少有一半**有内容（P1-7，2026-10-14 审查）。
    # 注意 ``_esports_guard`` 失败时会返回 ``(None, note)``，此时 ``info`` 是
    # 空的，但 ``od``（评分 / 总胜负 / 近期战绩）已经取成功了 —— 上面那个
    # 分支正是为了**不**把这份成果丢掉。渲染时把 note 一起带出去，
    # 用户既能看到战绩，也知道赛区 / 阵容那块现在取不到。

    # 近期参加过哪些赛事（去重后给模型一个「在册赛事」的视角）
    leagues: list[str] = []
    for m in recent:
        name = str(m.get("league") or "").strip()
        if name and name not in leagues:
            leagues.append(name)

    return dota_esports.format_team(
        query=query,
        page=page,
        info=info,
        roster=roster_rows,
        inactive=inactive_rows,
        od=od,
        recent=recent,
        leagues=leagues,
        notes=notes,
    )


async def _tool_query_transfers(args: dict, ctx: ToolContext) -> str:
    """转会动态：只有渲染页一条路，被限流时如实说明。"""
    if ctx.esports is None:
        return _ESPORTS_OFF
    player = str(args.get("player") or "").strip()
    rows, note = await _esports_guard(
        dota_esports.collect_transfers(ctx.esports, limit=80), ctx, tool="query_transfers"
    )
    rows = rows if isinstance(rows, list) else []
    if note and not rows:
        return note + "转会数据只有「渲染页」这条路，被限流时绕不开。"

    filtered = dota_esports.filter_transfers(rows, player) if player else rows
    if player and not filtered:
        return (
            f"最近的转会记录里没有「{player}」。**这不等于他没转会** —— "
            "只说明这份社区维护的列表里这段时间没有他的记录，请如实这么说。"
        )
    # 有筛选词时就渲染筛选后的列表 —— 渲染全量再标一句「筛选」会让模型
    # 把别人的转会记到这个人头上。
    text = dota_esports.format_transfers(filtered, query=player, limit=20)
    if note:
        text += f"\n> {note}"
    return text


async def _tool_query_schedules(args: dict, ctx: ToolContext) -> str:
    if ctx.schedules_text is None:
        return "当前环境不支持查看定时任务，请让用户用 `/d2 定时 列表`。"
    text = await ctx.schedules_text()
    return text or "本会话还没有定时任务。"


def _match_id_arg(args: dict) -> tuple[int | None, str]:
    """解析比赛 ID，返回 ``(ID, 说明)``；说明非空表示没解析成功。"""
    raw = args.get("match_id")
    if raw is None or str(raw).strip() == "":
        return None, "需要比赛 ID 才能做这件事（8~10 位数字）。"
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None, f"比赛 ID 得是数字，{raw!r} 不是。"
    if value < MIN_MATCH_ID:
        # 常见误用：把账号 ID 或「第 N 场」的序号当成了比赛 ID。
        # 与其拿去查、拿回一个「查不到」，不如当场说清 —— 后者会被模型
        # 解读成「这场不存在」，进而编一个理由出来。
        return None, (
            f"{value} 不像比赛 ID（太小了，Dota2 的比赛 ID 是 8~10 位）。"
            "如果那是账号 ID 或列表里的序号，请换一个真正的比赛 ID。"
        )
    return value, ""


async def _async_or_refuse(ctx: ToolContext, kind: str, params: dict) -> str:
    """慢工具的统一出口：发起后台任务，不等待结果。"""
    if ctx.trigger_async is None:
        return "当前环境不支持后台任务，请让用户直接用对应指令发起。"
    try:
        return await ctx.trigger_async(kind, params)
    except Exception as e:  # noqa: BLE001 - 触发失败不该打断整轮回答
        logger.warning(f"[dota2] 后台任务 {kind} 触发失败: {e}")
        return (
            f"[{kind} 启动失败] 后台任务没能起来，请如实告诉用户这次没发起成功，"
            "稍后重试或改用指令。"
        )


async def _tool_query_match_detail(args: dict, ctx: ToolContext) -> str:
    match_id, why = _match_id_arg(args)
    if match_id is None:
        return why
    params: dict = {"match_id": match_id}
    # 用户点名的焦点玩家**原样**带下去，由插件用本局十人名单去消歧解析
    # （名字怎么变成 account_id 是插件的事，工具只管转达）。漏掉这个参数
    # 就等于没听见 —— 真机上出过：用户写了「焦点玩家青丘有狐名不规」，
    # 工具只传了 match_id，复盘于是按默认对象写，用户以为插件没识别出来。
    focus = str(args.get("focus") or "").strip()
    if focus:
        params["focus"] = focus
    return await _async_or_refuse(ctx, "match_detail", params)


async def _tool_request_match_parse(args: dict, ctx: ToolContext) -> str:
    match_id, why = _match_id_arg(args)
    if match_id is None:
        return why
    return await _async_or_refuse(ctx, "parse", {"match_id": match_id})


async def _tool_analyze_teamfight(args: dict, ctx: ToolContext) -> str:
    match_id, why = _match_id_arg(args)
    if match_id is None:
        return why
    index = _clamp_int(args.get("fight_index"), default=0, low=0, high=60)
    if index <= 0:
        # 不给编号等于没被告知是哪一波。这里**不猜**：猜错了要花 1–3 分钟
        # 解析录像，还会给用户一份「不是你要的那波」的复盘。
        return (
            "需要指定「第几波团」（fight_index，从 1 开始）。"
            "用户没说是哪一波的话，先用 query_match_detail 出一份复盘，"
            "报告末尾的「值得单独深挖的团战」里有编号，让他挑一个。"
        )
    params: dict = {"match_id": match_id, "fight_index": index}
    focus = str(args.get("focus") or "").strip()
    if focus:
        params["focus"] = focus
    return await _async_or_refuse(ctx, "teamfight", params)


async def _tool_make_highlight_reel(args: dict, ctx: ToolContext) -> str:
    """高光集锦录制包（后台任务，``kind="clip"``）。

    只做参数收敛与转达；zip 怎么生成、怎么发、发什么说明全在插件侧
    （``main._clip_job``）—— 工具层不碰文件系统，也拿不到「回放产物在哪」。
    """
    match_id, why = _match_id_arg(args)
    if match_id is None:
        return why
    params: dict = {"match_id": match_id}
    focus = str(args.get("focus") or "").strip()
    if focus:
        params["focus"] = focus
    if args.get("total_seconds") not in (None, ""):
        params["max_total_seconds"] = _clamp_int(
            args.get("total_seconds"), default=150, low=15, high=600
        )
    if args.get("clip_seconds") not in (None, ""):
        params["max_clip_seconds"] = _clamp_int(
            args.get("clip_seconds"), default=25, low=5, high=60
        )
    if args.get("max_clips") not in (None, ""):
        params["max_clips"] = _clamp_int(
            args.get("max_clips"), default=12, low=1, high=30
        )
    return await _async_or_refuse(ctx, "clip", params)


# ---------------------------------------------------------------- 写操作


async def _request_confirm(ctx: ToolContext, action: dict) -> str:
    """登记一个待确认动作，返回**给模型看**的说明。

    写工具的统一出口。登记成功后把「给用户看的确认文案」塞进
    :attr:`ToolContext.pending_prompts`，由调用方在 agent 循环结束后发送 ——
    **不让模型转述**：确认文案要和用户逐字对齐（尤其定时任务的计划文本），
    模型顺手改一个字，用户点头的东西就和实际建的不是一回事了。
    """
    if ctx.ask_confirm is None:
        return (
            "当前环境没接上待确认通道（插件侧没提供 ask_confirm），"
            "请让用户改用 `/d2` 指令完成这个操作。"
        )
    prompt = ""
    try:
        prompt = await ctx.ask_confirm(action)
    except ConfirmUnavailable as e:
        # 原因由插件侧给出，**原样转给模型**：模型要能告诉用户「怎么改」。
        # 只回一句「没登记上」，模型就只能自己编理由（真机上编出的是
        # 「你定个手机闹钟吧」）。
        logger.info(f"[dota2] 写操作未能登记：{e}")
        return str(e)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[dota2] 登记待确认动作失败: {e}")
    if not prompt:
        return (
            "这个操作没能登记成功，而且插件侧没给出原因。"
            "请让用户改用 `/d2` 指令再试一次。"
        )
    ctx.pending_prompts.append(prompt)
    ctx.trace.append(f"待确认({action.get('name') or action.get('kind')})")
    return (
        "已登记待确认动作，插件的确认请求已经发给用户。"
        "**注意**：这件事还没发生，不要说「已完成 / 已绑定 / 已建好」；"
        "也不要重复描述操作细节，简短说一句「请回复确认」即可。"
    )


#: 写工具的 action → 用户可读的动词（确认文案里用）。
BIND_VERBS: dict[str, str] = {"bind": "绑定账号", "unbind": "解除绑定"}
WATCH_VERBS: dict[str, str] = {"add": "添加监听", "remove": "取消监听"}
SCHEDULE_VERBS: dict[str, str] = {
    "create": "建一个定时任务",
    "delete": "删掉定时任务",
    "disable": "停用定时任务",
    "enable": "启用定时任务",
    "retime": "改定时任务的触发时间",
}
#: 管理类 action → ``d2_schedule`` 认的控制词。
SCHEDULE_CONTROL: dict[str, str] = {
    "delete": "删",
    "disable": "停",
    "enable": "开",
    "retime": "改",
}


def _desc(verb: str, target: str = "") -> str:
    """拼一句给人读的操作描述；目标为空时只留动词（不出现空的「」）。"""
    target = str(target or "").strip()
    if target == ALL_TARGET:
        target = "全部"
    return f"{verb}「{target}」" if target else verb


#: 整批操作的槽位值。值与 ``dota_schedule.ALL_TOKEN`` 相同（``"*"``），
#: 但**故意不 import 过来**：工具层只负责把模型给的参数拼成 ``d2_schedule``
#: 认得的那串控制文本（``删 *``），认不认是口径层的事。少一层依赖，
#: 少一处「改了口径忘了改工具层」的机会。
ALL_TARGET = "*"

#: 模型把「全部」按**人类说法**原样填进 target 时会出现的形式。
#: 指令层的 ``dota_schedule.normalize_target`` 也认这些词，但那里是给
#: 用户打字用的；工具参数由模型生成，写法五花八门（还会带英文 all），
#: 在这里一次性收敛成槽位值，比让两道正则各维护一份名单稳。
_ALL_TARGET_WORDS = frozenset(
    {"*", "all", "全部", "所有", "一切", "全都", "统统", "全", "都"}
)


def _is_all_target(text: str) -> bool:
    """这个 target 是不是在说「全部任务」。"""
    return str(text or "").strip().lower() in _ALL_TARGET_WORDS


async def _tool_manage_binding(args: dict, ctx: ToolContext) -> str:
    action = str(args.get("action") or "").strip().lower()
    if action not in BIND_VERBS:
        return "action 只能是 bind（绑定）或 unbind（解绑），收到的是 " + repr(action)
    player = str(args.get("player") or "").strip()
    if action == "bind" and not player:
        # 缺参数时**不猜**：猜错的代价是绑错账号，而绑定是长期状态。
        return "要绑定谁还没确定。请先问清用户，再带上昵称或账号 ID 重新调用。"
    # 解绑作用于提问者自己的绑定，文案里不必（也不该）再出现目标。
    return await _request_confirm(
        ctx,
        {
            "kind": "handler",
            "name": "bind" if action == "bind" else "unbind",
            "args": player,
            "verb": BIND_VERBS[action],
            "desc": _desc(BIND_VERBS[action], player if action == "bind" else ""),
        },
    )


async def _tool_manage_watch(args: dict, ctx: ToolContext) -> str:
    action = str(args.get("action") or "").strip().lower()
    if action not in WATCH_VERBS:
        return "action 只能是 add（加监听）或 remove（取消监听），收到的是 " + repr(action)
    player = str(args.get("player") or "").strip()
    if action == "add" and not player:
        return "要监听谁还没确定。请先问清用户，再带上昵称或账号 ID 重新调用。"
    # 取消监听允许不带人：指令侧会回落到「当前绑定的那个人」。
    return await _request_confirm(
        ctx,
        {
            "kind": "handler",
            "name": "watch" if action == "add" else "unwatch",
            "args": player,
            "verb": WATCH_VERBS[action],
            "desc": _desc(WATCH_VERBS[action], player),
        },
    )


async def _tool_manage_schedule(args: dict, ctx: ToolContext) -> str:
    action = str(args.get("action") or "").strip().lower()
    if action not in SCHEDULE_VERBS:
        return (
            "action 只能是 create / delete / disable / enable / retime 之一，"
            "收到的是 " + repr(action)
        )

    if action == "create":
        request = str(args.get("request") or "").strip()
        if not request:
            return (
                "创建定时任务要把**用户的原话**放进 request（例如"
                "「每天早上七点通报群里战绩情况」），不要自己拆成时间字段。"
            )
        # create 的确认文案由插件用**解析后的计划**渲染（几时、做什么、发到哪），
        # 原话本身不是给人核对的好文本，因此这里不带 desc。
        return await _request_confirm(ctx, {"kind": "schedule", "request": request})

    target = str(args.get("target") or "").strip()
    if not target:
        return (
            "要操作哪一个定时任务？请先调 query_schedules 拿到列表编号，"
            "再把编号填进 target；用户说的是「所有 / 全部」时填 `*`。"
        )
    # 整批操作的写法收敛到槽位值 `*`：模型很容易把「全部」按人类说法原样
    # 填进来，而 `d2_schedule.normalize_target` 认的也是这些词 —— 与其指望
    # 两道正则各认一套，不如在这里一次性归一。**retime 不接受 `*`**：
    # 改时间必须落到某一个任务上，"把所有任务的触发时间都改成八点" 在
    # 指令层也走不通（`改 * 早上八点` 会被当成编号越界）。
    if action != "retime" and _is_all_target(target):
        target = ALL_TARGET
    if action == "retime" and _is_all_target(target):
        return (
            "改时间要指定具体某一个任务（先调 query_schedules 拿编号），"
            "不能对全部任务一起改。"
        )
    payload = f"{SCHEDULE_CONTROL[action]} {target}"
    desc = _desc(SCHEDULE_VERBS[action], target)
    if action == "retime":
        when = str(args.get("when") or "").strip()
        if not when:
            return "改时间要给出新的时间，例如「早上八点」「每天 22:30」。"
        payload = f"{payload} {when}"
        desc = f"{desc}，改成「{when}」"
    return await _request_confirm(
        ctx,
        {
            "kind": "handler",
            "name": "schedule",
            "args": payload,
            "verb": SCHEDULE_VERBS[action],
            "desc": desc,
        },
    )


_DISPATCH: dict[str, Callable[[dict, ToolContext], Awaitable[str]]] = {
    "list_players": _tool_list_players,
    "query_matches": _tool_query_matches,
    "compare_players": _tool_compare_players,
    "query_hero_pool": _tool_query_hero_pool,
    "query_profile": _tool_query_profile,
    "query_meta": _tool_query_meta,
    "recommend_heroes": _tool_recommend_heroes,
    "query_hero_playstyle": _tool_query_hero_playstyle,
    "query_hero_profile": _tool_query_hero_profile,
    "query_tournament": _tool_query_tournament,
    "query_esports_team": _tool_query_esports_team,
    "query_transfers": _tool_query_transfers,
    "query_schedules": _tool_query_schedules,
    "query_match_detail": _tool_query_match_detail,
    "request_match_parse": _tool_request_match_parse,
    "analyze_teamfight": _tool_analyze_teamfight,
    "make_highlight_reel": _tool_make_highlight_reel,
    "manage_binding": _tool_manage_binding,
    "manage_watch": _tool_manage_watch,
    "manage_schedule": _tool_manage_schedule,
}


def is_disabled(name: str, ctx: ToolContext) -> bool:
    """这个工具是否已因**连续失败**被短路。

    短路的调用是「零成本」的（不发任何请求），因此调用方**不该**把它算进
    ``nlu_chat_tool_max_calls`` 配额 —— 否则数据源挂掉时，几次短路就把预算
    吃光，真正还能用的工具反而轮不上。
    """
    return ctx.failures.get(str(name or "").strip(), 0) >= MAX_TOOL_FAILURES


async def run_tool(name: str, arguments: Any, ctx: ToolContext) -> str:
    """执行一个工具。

    **永不抛异常**：任何失败都转成一段可读的说明回填给模型 ——
    工具挂掉不该让整条回答消失，模型可以基于「这块没拿到」继续作答。
    返回文本统一截断到 :data:`MAX_OUTPUT_CHARS`。

    同一个工具**连续失败**到 :data:`MAX_TOOL_FAILURES` 次后会被**短路**：
    不再真的执行，直接回一句「数据源本次不可用，别再调它了」。这一条是
    为了止血 —— 没有它，数据源整体挂掉时模型会逐个玩家重试同一个工具，
    6 个人各等 30 秒超时，用户要盯着三分钟没有任何动静。
    """
    tool = _DISPATCH.get(str(name or "").strip())
    if tool is None:
        return f"[未知工具 {name}] 插件没有这个工具，请改用清单里的工具。"

    # 短路：这个工具已经连续失败太多次，再试一次也不会有新结果。
    # 明确告诉模型「别再调了」，否则它会一直重试到轮数 / 次数用尽。
    if is_disabled(name, ctx):
        ctx.trace.append(f"{name}(短路：已连续失败 {MAX_TOOL_FAILURES} 次)")
        return (
            f"[{name} 本次不可用] 这个工具已经连续失败 {MAX_TOOL_FAILURES} 次，"
            "多半是数据源整体不可用，**不要再调用它**。"
            "请基于已经拿到的数据作答，并如实说明哪部分没取到。"
        )

    args = parse_arguments(arguments)
    started = asyncio.get_running_loop().time()
    failed = False
    #: 调用前的失败计数。工具内部可能通过 :meth:`ToolContext.note_failure`
    #: **自我登记**失败（降级路径不抛异常，run_tool 看不到）—— 所以要靠
    #: 「调用前后计数有没有涨」来判定，而不是只看有没有抛出。
    #:
    #: ⚠️ 这一点踩过一次：`_tool_compare_players` 在全员失败时登记了失败，
    #: 但它**正常返回了文本**，于是走到下面的「成功即清零」把刚记的删掉 ——
    #: 登记等于没做。判定必须基于**增量**，而不是返回值形态。
    before = ctx.failures.get(name, 0)
    try:
        text = await tool(args, ctx)
    except asyncio.TimeoutError:
        failed = True
        text = f"[{name} 查询超时] 数据源响应太慢，这块数据这次没取到。"
    except Exception as e:  # noqa: BLE001 - 工具失败不该打断回答
        failed = True
        logger.warning(f"[dota2] 兜底工具 {name} 执行失败: {e}")
        text = f"[{name} 执行失败] {type(e).__name__}: {str(e)[:120]}"
    # 工具自我登记的增量（降级路径不抛异常，只有这条路能看见它们的失败）。
    noted = max(0, ctx.failures.get(name, 0) - before)
    if failed:
        ctx.failures[name] = before + 1
    elif noted:
        # 工具明确说「我这次失败了」：保留它的登记，**不清零**。
        # 注意不用 `before + noted`：工具若一次调用里登记多次（例如内部重试
        # 各记一次），累加会虚高、过早触发短路。这里统一按**一次调用算一次失败**。
        ctx.failures[name] = before + 1
    else:
        # 既没抛、也没自我登记 —— 这才是「成功」，清零。
        # 失败计数说的是「连续」，一次成功就说明工具本身没坏。
        ctx.failures.pop(name, None)
    elapsed = asyncio.get_running_loop().time() - started
    out = _truncate(text, _output_limit(name))
    ctx.trace.append(f"{name}({_brief_args(args)}) {elapsed:.1f}s {len(out)}字")
    return out


#: 参数摘要里**每个值**最多留多少字符。
#:
#: 原来是 16，对 `focus` 这种「多值塞一个字符串」的参数太短：`focus` 是
#: 用「、」分隔的焦点玩家列表，截到 16 连第一个人名都露不全，排障时等于
#: 看不出真实入参（2026-10-24 就因此把截断后的值当成完整参数，误判成
#: 「焦点被悄悄带偏」）。放宽到 48 能看清头几个名字，一行 trace 仍可控。
ARG_PREVIEW_LIMIT = 48


def _brief_args(args: dict) -> str:
    parts = []
    for key, value in args.items():
        text = str(value or "").strip()
        if text:
            parts.append(f"{key}={text[:ARG_PREVIEW_LIMIT]}")
    return ", ".join(parts)


# ======================================================================
# 提示词
# ======================================================================

TOOL_GUIDE = """=== 你可以调用工具查数据、也可以调用工具改设置 ===
你手上的工具分**三类**，用法完全不同，务必分清：

【一、查询类】直接执行，返回真实数据
1. 需要真实数据时**直接调用工具**，不要凭上下文猜，也不要让用户自己去敲指令。
   **逐场战绩里的胜负是「那名玩家」自己的胜负** —— 工具一律写成「该玩家胜 /
   该玩家负 / 该玩家胜负未知」这种带主语的形式，直接引用这几个字就行。
   **不要根据 KDA、补刀、经济或「这数据看着该赢」去反推输赢**：工具说的话
   就是事实，凭数据反推很容易把胜局讲成负局（这是最容易犯的错）。
   单场数据里同时出现的「天辉阵营获胜」说的是**两个阵营**谁赢，跟「该玩家
   胜负」是两件事，不要混为一谈。
2. **一次可以调用多个工具**：问题里同时要好几样东西就分别调（例如既问某人战绩、
   又要给他推荐上分英雄，就 query_matches + recommend_heroes 各调一次；
   并行发起的多个调用会一起执行）。
3. 工具返回的就是插件的真实数据。**只讲工具给过的内容**，不要补充记忆里的
   战绩、段位、数字；工具报错或明确说没取到，就如实说这块没拿到。
   **没拿到就说没拿到，不要替用户猜原因** —— 别猜「是不是没登录」「是不是熬夜
   打到凌晨过了四点」这类话，也不要把口径偷偷改成「你最近没打」（他问的可能
   只是某一个时间段）。
4. **不要重复调用**同一个工具同一组参数；信息够了就停止调用，直接回答。
5. **多人横向对比（「谁最惨 / 谁最强 / 昨天谁打得好」「我们昨晚开黑怎么样」）
   一律用 `compare_players` 一次调完**，不要逐个调 `query_matches`。
   它把这些玩家放在**同一个时间范围**里一次取完，直接给你每人的摘要、
   分项排名与「同场局」；逐个查六个人既慢（用户要干等好几分钟），
   各次口径还可能不一致，比出来的高下站不住。
   **时间范围怎么填（很容易搞错，填错整段结论就作废）：**
   - 「**昨天 / 前天 / 大前天**」这种**单独某一天**填 `day_offset`
     （今天=0、昨天=**1**、前天=2）。**不要填 `days`** —— `days=1` 指的是
     「今天」，会把昨天一整天的局全漏掉，害你答出「昨天没查到记录」这种假话。
   - 「这三天 / 最近一周 / 这两天」这种**一段范围**才填 `days`（**含今天**）。
   - 一天的分界是**凌晨 4 点**：熬夜到凌晨 1 点打的局算**前一天**。
   - 「上周 / 本周 / 上个月」这类**插件没有精确参数**的范围，用最接近的天数
     （上周≈ 7 天），但**必须在回答里说清你实际统计的是哪一段**
     （「我按最近 7 天给你算的」），**不要假装刚好就是那一周**。
   - 没说时间就两个都不填（此时按「最近 N 场」统计）。
6. 工具回「本次不可用 / 已经连续失败」时就**别再调它了**，换别的数据或直接作答 ——
   那说明数据源整体有问题，重试不会有新结果。
7. 「谁跟谁一起开黑」是**关系型**结论，单人视角的 `query_matches` 答不了：
   要用 `compare_players` —— 它会把各人取到的场次按比赛 ID 归并，列出
   「同场局」（同一场比赛里出现两人以上，这是开黑的确凿证据）。没有同场局
   就如实说「这几场没看到你们一起打」，不要替他们编队友。
8. 英雄池类工具（`query_hero_pool` / `recommend_heroes`）返回的口径行里会写明
   **覆盖了哪个版本、共多少场、其中加速模式多少场**。这群人多数对局是加速局，
   所以「加速占比很高」是常态，别当成异常；但也别把加速局的胜率直接说成
   天梯强度 —— 提到胜率时把口径一起说清楚。

**英雄当前版本打法（`query_hero_playstyle`）**：它给的是「这个英雄现在怎么玩」，
**跟具体玩家无关** —— 高分段（超凡入圣及以上）的流行位置与该位置场均表现、
对线结果（**只给比例**）、出门装与鞋子、**主位置出装热度与典型成型时间**；
全分段出装路线（开局 / 前期 / 中期 / 后期）；以及最近 7 天职业赛的出场与被 ban 情况。
几条纪律：
- 它**给不了技能加点顺序**（公开数据源没有这项聚合统计）。用户问「这个英雄怎么加点 /
  什么技能先升」时，如实说这块查不到，可以结合出装与定位给打法思路，
  **不要编出一套加点顺序**。
- **它给不了「某件装备的出场率 / 依赖度」**。出装那块只有「热度排序 + 该装备的对局胜率」：
  **没有「不出这件装备」的对照**，也**没有能当分母的场次**（高分段出装的样本池与场次
  不是同一个口径）。所以问「XX 是不是必出 YY / 依赖 YY」时，只能答「YY 是常见的主流件 /
  排第几」；**不许**说「必须出」「依赖」「非出不可」，也**不许**拿那个胜率反推因果
  （胜率偏高可能只是顺风局才有钱出它）。
- 位置分布里**样本不足 30 场**的位置会被单独标出来、不计入结论。别拿那种小样本
  （例如「4 号位 24 场」）当作这个英雄的常见打法。
- 段位 / 窗口口径**三者不同**：位置、对线、出门装与鞋子、主位置出装都是**高分段**；
  「出装路线」那四行是**全分段**；职业局是**最近 7 天职业赛**。别混着说成同一个样本。
- 对线那两行**只有百分比、没有场次**：数据源是按「对位」计的，同一局遇到两个对手
  会各记一次，折算不出场次。**不要**给它补一个「对线 N 场」，也不要拿这个比例去
  和上面的位置场次做除法。
- 出门装 / 鞋子 / 出装路线里的数字都是**购买次数**（消耗品一局能买多个），
  不是「多少局这么出」，**不要**当成出场率。

**职业赛事 / 战队 / 转会（`query_tournament` / `query_esports_team` / `query_transfers`）**：
这三块的数据来自**社区维护的 Dota2 赛事 wiki（Liquipedia）**，不是官方、且**限流很紧**
（同一时刻只能查一个赛事），另有 OpenDota 提供队伍评分与近期职业战绩。几条纪律：
- **查不到就说查不到，一个字都不要脑补。**这是本组工具最容易犯的错：赛事数据源被限流
  或临时不可用时，工具会明确写「限流 / 没取到」，此时**必须**如实转述，
  **绝对不能**用你记忆里的赛果、冠军、比分、名次来填 —— 你记忆里的（比如某届 TI 谁夺冠）
  很可能已经过时或根本记错，说出来就是假消息。
- **不要给「没取到」编原因。**只有**工具自己写出来的原因**（例如它明说「限流」）才可以
  转述；工具只写了「没取到 / 没匹配到 / 这一项拿不到」这类事实时，**只照说这一句**，
  不许自己补「因为限流了」「因为数据源挂了」「因为它没报名」这类解释。
  实机上真出过这件事：工具明明抓到了完整页面、只是那一块没解析出来，
  模型却对用户说「数据源那边限流了」，用户当真了。**工具没给的原因，就是没有原因。**
- **工具说「限流」时，不许给时间承诺。**只说「这一块现在取不到」，
  **不要**说「过一会儿再试」「等几分钟就能查到」「稍后再查」这类话 ——
  工具写出的那个分钟数是**插件自己估的止损时间**，**不等于**数据源恢复时间
  （站点那侧要人工在浏览器过一次校验才可能解封）。凡是要把「多久以后就会好」
  讲给用户的，一律不讲；用户追问「要等多久」，就答「说不好，得那边解封才行」。
- **不要编比分、不要编名次、不要编转会。**工具没给出的具体数字一律说「没取到」。
  名单里没有某个选手，只能说「这份列表里没有他的记录」，**不要说成「他没转会」**。
- **赛程表**是「日期 | 时间 | 对阵 | 比分/结果」四列，这是回答「打了几场 / 几点打 /
  谁赢了」的唯一依据：
  · 比分那一列是 ``-`` 时，意思是**还没打完或还没被 OpenDota 收录** ——
    **不是 0 分、不是「输了」、也不是「没这个比赛」**；
  · 谁赢只看比分的前后（先写的是一方的局分），**不要**按队名或印象反推；
  · 时刻后面带 ``CST`` / ``CEST`` 这类缩写时，那是**页面标注的时区**（工具会给出
    中文释义），不是用户本地时间；没标的行来自 OpenDota，是本地时间。用户说
    「怎么是中午」这类对不上时间的话时，先说明时区口径，**不要**改口成别的时间。
- **赛事名要带上赛季与赛区。**预选赛常常按赛区单独一页（「梦幻联赛 S30 中国区」），
  只说系列名（「梦幻联赛」）时工具会按**最新一届**解析并把这件事写出来；
  用户要的若是别的届次或别的赛区，让他补上（「梦幻联赛 S30 中国区」）。
- **「今天 / 现在 / 接下来有什么比赛」走 `query_tournament` 留空 `query` 那条路。**
  它按 Liquipedia 的**日程**列出当天**全部**赛事，**含还没开打的**（时刻、对阵、
  时区都有）—— 这正是「正在打什么」「今天几点打」的答案，别再答「查不到」。
  用户顺带说了赛区（「今天在打的那个中国区预选」）就把赛区词填进 `query`
  （「中国区」），工具按该赛区筛当天的赛程。
  **说不出赛事名时不要自己猜一个去试**（真机记录：模型猜了 BetBoom / ESL One /
  TI 2026，三次全错）—— 空 `query` 或赛区词就是为这个问题准备的入口。
  只有 Liquipedia 一条排期都没有时，工具才退回 OpenDota 的**已结束**对局，
  并自己写明口径 —— 那时照实转述「这些是已经打完的」。
- 赛事名/队名**照用户原话填**，不要自己翻译或补全（内部有中文对照表与搜索）。
- 对阵表里某一方写着 `待定`，说的是**那一方等前一场决出**（另一方已确定）——
  照实转述，**不要**讲成「这场没有对手」，也不要自己补一个队名进去。
- 「**某队能否出线**」问的是**形势**：只能基于积分榜上该队的位置与赛事定义的晋级区
  来说明（在晋级区 / 在淘汰区 / 边缘），**不要**下断言式的保证，也不要把
  「晋级区」讲成「已经出线」。
- 名次那块的百分比是**奖金分配比例**（不是夺冠概率），而且**只有档位、不指名战队** ——
  **不要**把「第 1 名约 42.5%」讲成「某队拿了第一」，逐队名次要以赛事实际给出的名单为准，
  没有名单就如实说没取到。带「积分」字样的那一列是**排名积分**，不是奖金。
  「已结束」的赛事才谈最终名次。
- 阵容以**现役**为准：拿到的名单只列现役成员，别把历史成员（或你记忆里的旧阵容）
  说成现在这支队的人。
- 一次只查一个赛事 / 一支队；要问几支队就分几次调。

【二、后台任务类】只发起，**不等待结果**
9. `query_match_detail`（单场复盘）与 `request_match_parse`（催解析）都是**异步**的：
   调用后立刻返回受理回执，真正的正文由插件稍后直接发到本会话。
   - 拿到回执就告诉用户「已经开始了，结果稍后发到本群」，然后该干嘛干嘛。
   - **只在同一轮里**别为等结果反复调：本轮已经拿到回执就停下，连调三四次去
     「查进度」只会重复申请、也不会更快。
   - 但**用户新说一句话就是新的一轮**：他再问同一场（哪怕一字不差），必须
     重新调一次 `query_match_detail`。上一轮的回执、以及历史里你自己说过的
     「已受理 / 解析中 / 稍后发 / 再等等」，都只代表**当时**的状态，**不是
     现在的事实** —— 那会儿还没解析好的录像，现在很可能已经好了。这次工具
     说已解析就照实把复盘发出来，**别再说「还在排队」**。
   - `query_match_detail` 需要比赛 ID：要么用户直接给了，要么会话上下文里已经
     出现过那一场（插件会按上下文自行解析）。**不要编造比赛 ID**，拿不准就先问。
     · **【用户本条消息引用的内容】里那场最权威** —— 用户用「回复 / 引用」指着的
       那一条就是他说「这盘」时的所指；同一轮里它优先于「本会话涉及过的比赛」。
   - **用户点名了要看谁**（「焦点玩家是某某」「以某某为焦点」「重点看某某」）时，
     必须把那个名字填进 `focus` 参数。**漏了就等于没听见**：复盘会按默认对象
     （提问者自己绑定的账号，或全场净经济靠前的人）来写，用户会以为你没识别出来。
     名字**照抄用户的写法**（昵称、32 位账号 ID、64 位 SteamID 都行），
     不要自己换成别人，也不要塞进 `match_id` 或其它参数。
   - `request_match_parse` 只在用户明确说要催、或复盘提示「录像还没解析好」时用。
   - `make_highlight_reel`（高光集锦）同样是后台任务：用户要「集锦 / 高光集锦 /
     精彩片段做成视频 / 把击杀剪出来」时调它。插件会自动检测**跑 bot 的这台机器**能不能
     直接录视频（Windows + 本机 Dota 2 + ffmpeg，且 Dota 2 没在运行）：
     · 能 → 直接录成 mp4，把**视频**发到本会话（用户什么都不用做）；
     · 不能 → 发 zip 录制包（任务文件 + 录制脚本 + 说明），视频要在用户自己装有 Dota 2 的
       Windows 电脑上跑那个包才录得出来。
     · 回执到手后告诉用户「高光集锦正在生成，稍后发到本群」，**不要说「视频已经生成 /
       已经剪好」**（插件会自己判断发视频还是发录制包，你不用说死）。
     · 如果后面发来的是录制包，**执行要求要说清**（别省）：要用户自己那台 **Windows +
       已安装 Dota 2（Steam）** 的电脑；**Python 3.8+ 和 ffmpeg 要他自己准备好**（插件不随包
       提供运行环境）；先把正在运行的 Dota 2 关掉，再把 zip 整个解压到同一文件夹、双击
       `START.cmd`（录制时会弹出 Dota 2 窗口，不要关）。成片在 `clips\\` 里。
     · 用户点了焦点（「以祈求者为主视角」）就填 `focus`；对时长/段数有要求（「长一点」
       「两分钟」「剪短点」）就填 `total_seconds` / `clip_seconds` / `max_clips`
       （默认总时长 150 秒、单段最长 25 秒、最多 12 段）。

【三、修改设置类】调了也**不会立刻生效**
10. `manage_binding` / `manage_watch` / `manage_schedule` 覆盖绑定、解绑、加监听、
    取消监听、以及定时任务的增删改停。用户说「帮我绑定 XX」「以后每天七点播报
    战绩」这类**要改设置**的请求时，就调用它们。
11. 调用后插件会给用户发一条确认请求，**用户回「确认」才会真的执行**。因此：
    - **绝对不要说「已完成 / 已绑定 / 已建好」** —— 那时候什么都还没发生；
    - 也不要重复描述操作细节：确认请求里已经写全了时间、周期、发到哪，
      你只需简短说一句「请回复确认」；
    - 用户想自己来，就告诉他可以用 `/d2 绑定 …`、`/d2 监听 …`、`/d2 定时 …`。
12. `manage_schedule` 的 `request` 必须填**用户的原话**，不要自己改写、不要拆成
    时间字段。「每监听到十盘战绩就生成一份总结」这种按场次的说法只有原句才解析
    得对，拆开就变成另一个任务了。
    插件认这些时间说法：钟点（每天早上七点 / 明天早上八点）、**相对时间**
    （两小时后 / 半小时后 / 十分钟后 / 三天后 / 过一会儿）、周期（每周五晚上十点）、
    按场次（每监听到十场）。用户说「两小时后重新看一下这场」时**照原话填**，
    别自作主张替他换成每天、或改成别的时刻。他说「这场」而插件补不出比赛 ID 时，
    工具会让你去问用户，照做即可。
13. 写工具返回的文本**如果是在说「为什么没登记上」，那是在给你解释原因**：
    把它翻成人话告诉用户，并把它建议的那种说法给出来。**不要假装已经成功**，
    也不要自己另编理由或另提建议（真机上曾编出「你定个 2 小时后的手机闹钟」，
    而真实原因是「没解析出时间」）。
14. 删除 / 停用 / 启用 / 改定时任务之前，**先调 `query_schedules` 拿编号**，
    不要凭记忆猜编号。
15. 如果你发现手上**没有**修改设置类的工具（只有查询与后台任务），说明你正在
    **定时任务到点执行**的上下文里 —— 那一刻没有人守着回「确认」，所以写操作
    被摘掉了。此时：
    - **不要承诺**「我已经帮你把监听关了」这类还没发生的事；
    - 需要用户确认的设置改动，就在回答里说一句「你可以回一句 XXX 让我来做」；
    - 你的主要任务是按**现在**的真实数据把事情办了（查最新战绩、出复盘、做总结），
      用户当初那句话说的是什么，就按那个来。
"""
