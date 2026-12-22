"""本地 DEM 产物 → OpenDota 口径的玩家 / 比赛派生字段（第一批，不改导出器）。

只读现有 ``dota-tracks`` 产物：``combat.jsonl`` / ``hp.csv`` / ``ward.csv`` /
``econ.csv``，把本地解析相对 OpenDota 已解析局缺的那批字段尽量补回来：
伤害构成与击杀网络、技能/道具使用、目标资源、眼位、对线效率、存活时长、
关键事件时间轴、逐分钟伤害/治疗曲线等。**不覆盖已有字段**（OpenDota / STRATZ
已经给出的值一律保留）。

口径对齐的是 OpenDota 已解析局（实测基准 9073189779，game_mode=23 加速模式）：

* ``damage``：按目标单位聚合全部 DAMAGE 事件（含对自身、对建筑、对幻象的伤害）；
* ``damage_inflictor`` / ``damage_targets``：**只统计对真实敌方英雄的伤害**，
  不含自伤；技能名去掉 ``item_`` 前缀（与 OpenDota 的 ``spirit_vessel`` 一致）；
* ``hero_hits``：对真实英雄的命中次数（含自伤事件），按技能名分组；
* ``damage_taken``：承受的全部伤害，按**攻击者单位名**分组（含小兵/建筑/自伤）；
* ``damage_inflictor_received``：只统计**敌方英雄**造成的伤害，按技能名分组；
* ``hero_damage_t`` / ``tower_damage_t`` / ``hero_healing_t``：``[0] + 每个完整分钟``
  的累计值（第 0 格恒为初始 0；不完整的最后一分钟不计入）；
* ``lane_efficiency``：第 10 分钟累计金钱（含出门 600）÷ 4948（OpenDota 的固定分母），
  ``lane_efficiency_pct = int(lane_efficiency * 100)``；
* ``kills_log`` / ``killed`` / ``killed_by`` / ``kills`` 全部来自 DEATH 事件。

**口径边界（如实记录，不当成精确值用）**：

1. **幻象目标**：OpenDota 靠战斗日志的逐事件幻象标记区分 ``illusion_npc_*``；
   现有导出只给了 ``modifier_illusion`` 的生效窗口（按英雄名的 ADD/REMOVE 计数），
   这里在窗口内把同名英雄目标近似记为幻象。窗口边界（±0.1 秒）与混战里
   「真身和幻象同时在场」的伤害归属可能与 OpenDota 差几个百分点。
2. **阵亡时长** ``deaths_log[].time_dead``：用 ``hp.csv`` 的存活翻转观测，采样间隔
   约 2.1 秒，可能比真实复活时刻晚 1~2 秒；``deaths_log`` 目前没有渲染消费方。
3. **眼位归属**：``ward.csv`` 只带阵营和时间/坐标，没有插眼人；这里用
   ``combat.jsonl`` 的守卫类 ITEM 施放事件按「同阵营 + 类型相容 + 时间对齐」配对，
   配对偏移量由本场数据自己估（时间轴统一后的新产物约 0.1 秒；老产物约 19.6 秒，
   是旧导出器 ward 时间列的轴偏差），不用写死常数；找不到簇时退回默认值 19.58。

另外把 ``DOTA_COMBATLOG_PURCHASE`` 的原始购买事件（物品数字 ID）挂到
``player["_dem_purchases"]``，由渲染层 :func:`dota_format.apply_dem_purchases`
拿 OpenDota 物品常量表翻成 ``purchase_log``（``{time, key}``）并补买眼数量；
常量表缺失时不写，留给缺口清单。

**第二批（导出器改过之后，读 ``meta.json`` / ``lane.csv`` 与 ``combat.jsonl`` 的新键）**：

* ``stuns``：赛后元数据 ``meta_players[].stun_duration``（与 OpenDota 的 ``stuns`` 逐人相等）；
* ``teamfight_participation`` / ``firstblood_claimed`` / ``camps_stacked`` /
  ``creeps_stacked`` / ``rune_pickups`` / ``tower_kills``：``meta.players[pid]``
  （PlayerResource 终局计数器，与 OpenDota 逐人相等）；
* ``ability_upgrades_arr``：``meta_players[].ability_upgrades``（与 OpenDota 逐人相等）；
* ``runes_log``：``meta.chat_events`` 里 ``type == 22``（符文拾取聊天事件）→
  ``{time, key: "<rune_type>"}``，与 OpenDota 逐条相等；
* ``purchase_log``：``combat.jsonl`` 的 ``PURCHASE``（``vn`` 物品 key）+
  ``meta.starting_items``（出门装），过滤 ``recipe_*`` / ``ward_dispenser`` 后
  按 tick 排序，与 OpenDota 序列逐条相等（时间差 ≤1 秒）；
* ``gold_reasons`` / ``xp_reasons``：``combat.jsonl`` 的 GOLD/XP 事件按 ``gr`` / ``xr``
  汇总（与 OpenDota 逐人相等）；
* ``is_roaming``：``lane.csv``（每人每秒的地图格子）复算 ``lane_for_cell`` 众数占比 < 45%；
* ``picks_bans``：``meta.picks_bans``（赛后总结 ``CMsgDotaMatch``，与 OpenDota 相等）；
* ``chat``：``meta.chat``（文字聊天）+ ``meta.chat_wheels``（聊天轮盘，
  ``type="chatwheel"``、``key`` 是 ``chat_message_id``、时间是 ``raw_s − opendota_start_s``，
  与 OpenDota 的 chat 条目逐条相等）；
* ``actions`` / ``actions_per_min``：``meta.players[pid]``（``SpectatorPlayerUnitOrders``
  按指令类型计数；APM = ``floor(指令总数 / (duration + pre_game_duration) × 60)``，
  与 OpenDota 逐人相等）；
* ``obs_left_log`` / ``sen_left_log``：``meta.ward_events`` 里被排掉（``killed_tick``）
  或到期（``expires_tick``）的眼位，``attackername`` 是拆眼者；
* 幻象：``combat.jsonl`` 新增的逐事件标志 ``ti``（``target_is_illusion``）替代第一批
  按 ``modifier_illusion`` 窗口的近似（老产物没有该键时仍走窗口近似）。

**仍缺**：``party_size``（匹配分组信息，只存在于平台侧，DEM 本身没有）。
它由 :func:`dota_format.parsed_gaps` 列为缺口。
"""

from __future__ import annotations

import csv
import json
import os
from collections import Counter, defaultdict
from typing import Any

#: OpenDota 对线效率的固定分母：前 10 分钟理论最大线上金钱（3448 线上兵 +
#: 900 被动金钱 + 600 出门金钱 = 4948）。
LANE_EFFICIENCY_DENOMINATOR = 4948.0
#: 对线效率采样点：第 10 分钟（真实比赛时钟）。
LANE_EFFICIENCY_SECOND = 600.0
#: 守卫类主动道具（``item_`` 前缀前的原始 inflictor 名）。
WARD_ITEM_INFLICTORS = (
    "item_ward_observer",
    "item_ward_sentry",
    "item_ward_dispenser",
)
#: 插眼施放事件与 ``ward.csv`` 出生时间列的默认差值（秒）——只在样本估不出
#: 本场偏移时兜底；正常情况下用本场配对差值的中位数。
WARD_DEFAULT_LAG = 19.58
#: 守卫 ITEM 事件与 ward 行配对的容差（秒）。
WARD_PAIR_TOLERANCE = 2.5


def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out else None


def _as_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _canon_npc(name: Any) -> str:
    """与 ``dota_replay_parse.canon_npc`` 同规则的英雄名归一（去前缀/下划线/小写）。"""
    raw = str(name or "").strip()
    for prefix in ("npc_dota_hero_", "CDOTA_Unit_Hero_"):
        if raw.startswith(prefix):
            raw = raw[len(prefix):]
            break
    return "npc_dota_hero_" + "".join(ch for ch in raw.lower() if ch.isalnum())


def _inflictor_key(raw: Any) -> str:
    """战斗日志 inflictor → OpenDota 的键：空为 ``null``，物品去 ``item_`` 前缀。"""
    key = str(raw or "").strip()
    if not key:
        return "null"
    if key.startswith("item_"):
        return key[len("item_"):]
    return key


def _is_building_target(tgt: str) -> bool:
    """OpenDota ``tower_damage`` / ``building_kill`` 认的建筑：塔、兵营、基地。
    不含 ``fillers``（填充建筑）与圣坛。"""
    return ("tower" in tgt) or ("rax" in tgt) or tgt.endswith("_fort")


def _is_objective_building(tgt: str) -> bool:
    """进 ``objectives`` 时间轴的建筑（与上面一致；``fillers`` 被 OpenDota 排除）。"""
    return _is_building_target(tgt)


def _side_of_npc(npc: str, player_by_npc: dict[str, dict]) -> int:
    """2=天辉 / 3=夜魇（ward.csv 的 team 列同口径）。"""
    player = player_by_npc.get(npc) or {}
    slot = _as_int(player.get("player_slot")) or 0
    return 2 if slot < 128 else 3


def _read_combat_file(path: str) -> list[dict]:
    rows: list[dict] = []
    if not path or not os.path.isfile(path):
        return rows
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    rows.sort(key=lambda e: _as_float(e.get("t")) or 0.0)
    return rows


def _read_hp_file(path: str) -> dict[str, list[tuple]]:
    """读 hp.csv 并挑出本体序列。

    返回 ``{canon_npc: [(t, hp, maxHp, mana, maxMana, lvl, alive, x, y, respawn)]}``，
    与 ``dota_replay_parse._read_hp`` 同形。按实体句柄分组、取「曾达到的最大 maxHp」
    最高者为本体（满血幻象与本体同血量，单帧分不出）。
    """
    groups: dict[str, dict[int, list[tuple]]] = {}
    if not path or not os.path.isfile(path):
        return {}
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            parts = line.strip().split(",")
            if len(parts) not in (11, 12):
                continue
            try:
                handle = int(parts[1])
                row = (
                    float(parts[0]), int(parts[3]), int(parts[4]), int(parts[5]),
                    int(parts[6]), int(parts[7]), int(parts[8]),
                    float(parts[9]), float(parts[10]),
                    float(parts[11]) if len(parts) > 11 else -1.0,
                )
            except ValueError:
                continue
            groups.setdefault(_canon_npc(parts[2]), {}).setdefault(handle, []).append(row)
    out: dict[str, list[tuple]] = {}
    for npc, by_handle in groups.items():
        rows = max(
            by_handle.values(),
            key=lambda rs: (max(r[2] for r in rs), len(rs)),
        )
        rows = sorted(rows, key=lambda r: r[0])
        out[npc] = rows
    return out


def _read_ward_file(path: str) -> list[dict]:
    """读 ``ward.csv``：``class,ehandle,team,born,x,y,last,?``。"""
    wards: list[dict] = []
    if not path or not os.path.isfile(path):
        return wards
    with open(path, encoding="utf-8") as fh:
        for parts in csv.reader(fh):
            if len(parts) != 8:
                continue
            try:
                wards.append({
                    "kind": "obs" if parts[0].endswith("_Ward") else "sen",
                    "ehandle": int(parts[1]),
                    "team": int(parts[2]),
                    "born": float(parts[3]),
                    "x": float(parts[4]),
                    "y": float(parts[5]),
                    "last": float(parts[6]),
                })
            except ValueError:
                continue
    return wards


def _read_econ_file(path: str) -> list[dict]:
    """只取派生字段需要的 econ 列；``t`` 是录像时间（与 hp/combat 同轴）。"""
    rows: list[dict] = []
    if not path or not os.path.isfile(path):
        return rows
    with open(path, newline="", encoding="utf-8") as fh:
        for raw in csv.DictReader(fh):
            if not raw or not raw.get("pid"):
                continue
            try:
                game_t = float(raw["game_t"]) if raw.get("game_t") else None
                row = {
                    "t": float(raw["t"]),
                    "game_t": game_t,
                    "pid": int(raw["pid"]),
                    "earned_gold": int(raw["earned_gold"]),
                    "earned_xp": int(raw["earned_xp"]),
                    "gold_spent_buyback": int(raw.get("gold_spent_buyback") or 0),
                }
            except (KeyError, TypeError, ValueError):
                continue
            if game_t is not None and game_t < 0:
                continue
            rows.append(row)
    rows.sort(key=lambda r: r["t"])
    return rows


#: OpenDota 的 is_roaming 判据：最常见分路的采样占比低于 45% 记为游走。
ROAMING_SHARE = 0.45
#: OpenDota 的 lane_pos 网格原点与边长（格子 64~191）。
LANE_GRID_ORIGIN = 64
LANE_GRID_SIZE = 128
#: 符文拾取的聊天事件类型（``DotaChatMessage::ChatMessageRunePickup``）。
CHAT_EVENT_RUNE_PICKUP = 22


def _read_meta_file(path: str) -> dict:
    """读 ``meta.json``（第二批产物）：时钟、每人计数器、选人、符文、眼位离场、聊天。"""
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _read_lane_file(path: str) -> dict[int, Counter]:
    """读 ``lane.csv``（``t,pid,x,y``，格子编号已是 OpenDota 的 128 网格）。"""
    out: dict[int, Counter] = defaultdict(Counter)
    if not path or not os.path.isfile(path):
        return {}
    with open(path, newline="", encoding="utf-8") as fh:
        for raw in csv.DictReader(fh):
            try:
                pid = int(raw["pid"])
                x = int(raw["x"])
                y = int(raw["y"])
            except (KeyError, TypeError, ValueError):
                continue
            out[pid][(x, y)] += 1
    return dict(out)


def _lane_for_cell(x: int, y: int) -> int | None:
    """复刻 OpenDota ``lane_for_cell``（gem ``extractors/lane.py``）：格子 → 1..5。"""
    col = x - LANE_GRID_ORIGIN
    row = LANE_GRID_SIZE - (y - LANE_GRID_ORIGIN)
    if not (0 <= row < LANE_GRID_SIZE and 0 <= col < LANE_GRID_SIZE):
        return None
    if abs(row - (LANE_GRID_SIZE - 1 - col)) < 8:
        return 2
    if col < 27 or row < 27:
        return 3
    if col >= 100 or row >= 100:
        return 1
    if row < 50:
        return 5
    if row >= 77:
        return 4
    return 2


def _assign_lane(cells: Counter, team: int) -> tuple[int, int, bool]:
    """格子采样 → ``(lane, lane_role, is_roaming)``。

    平局按 OpenDota 的读取顺序（x 升序、y 升序，每格计 count 次，严格更大才替换）。
    """
    counts: dict[int, int] = {}
    total = 0
    mode = 0
    mode_count = 0
    for x, y in sorted(cells):
        lane = _lane_for_cell(x, y)
        if lane is None:
            continue
        for _ in range(cells[(x, y)]):
            total += 1
            counts[lane] = counts.get(lane, 0) + 1
            if counts[lane] > mode_count:
                mode, mode_count = lane, counts[lane]
    if total == 0:
        return 0, 0, False
    radiant = team == 2
    role = {1: 1 if radiant else 3, 2: 2, 3: 3 if radiant else 1, 4: 4, 5: 4}[mode]
    return mode, role, (mode_count / total) < ROAMING_SHARE


def _pid_of_slot(slot: Any) -> int | None:
    """OpenDota 的 player_slot（0-4 / 128-132）→ gem 的 pid（0-9）。"""
    value = _as_int(slot)
    if value is None:
        return None
    if 0 <= value <= 4:
        return value
    if 128 <= value <= 132:
        return 5 + (value - 128)
    return None


def _slot_of_pid(pid: int) -> int:
    """gem 的 pid（0-9）→ OpenDota 的 player_slot（0-4 / 128-132）。"""
    return pid if pid < 5 else 128 + (pid - 5)


def _is_count_only_purchase(key: str) -> bool:
    """OpenDota 的 purchase_log 不收合成卷轴与眼位合成件（但 purchase 计数里收）。"""
    return key.startswith("recipe_") or key == "ward_dispenser"


def _illusion_windows(combat: list[dict]) -> dict[str, list[tuple[float, float]]]:
    """``modifier_illusion`` 的生效窗口 ``{npc: [(start, end), ...]}``。

    同一英雄可能同时存在多个幻象（Manta 两个幻象各有一条 ADD），因此按计数配对：
    计数从 0→1 记开始、从 1→0 记结束；没有 REMOVE 的窗口延伸到无穷。
    """
    windows: dict[str, list[tuple[float, float]]] = {}
    count: dict[str, int] = {}
    start: dict[str, float] = {}
    for event in combat:
        if str(event.get("inf") or "") != "modifier_illusion":
            continue
        tgt = str(event.get("tgt") or "")
        t = _as_float(event.get("t"))
        if not tgt or t is None:
            continue
        kind = str(event.get("type") or "")
        if kind.endswith("MODIFIER_ADD"):
            if count.get(tgt, 0) == 0:
                start[tgt] = t
            count[tgt] = count.get(tgt, 0) + 1
        elif kind.endswith("MODIFIER_REMOVE"):
            if count.get(tgt, 0) > 0:
                count[tgt] -= 1
                if count[tgt] == 0:
                    windows.setdefault(tgt, []).append((start[tgt], t))
    for tgt, alive in count.items():
        if alive > 0 and tgt in start:
            windows.setdefault(tgt, []).append((start[tgt], 1e18))
    return windows


def _is_illusion(windows: dict[str, list[tuple[float, float]]], npc: str, t: float) -> bool:
    for begin, end in windows.get(npc, ()):
        if begin <= t <= end:
            return True
    return False


def _minute_curve(minutes_min: Counter, slots: int) -> list[int]:
    """``{分钟下标: 该分钟发生量}`` → ``[0, 累到第0分钟, 累到第1分钟, ...]``。

    ``slots`` 是 OpenDota 曲线的总长度（含开头恒 0 那格）；只累计前 ``slots - 1``
    个完整分钟，最后不完整的一分钟不计入 —— 与 OpenDota 的 interval 一致。
    """
    out = [0]
    total = 0
    for minute in range(max(0, slots - 1)):
        total += int(minutes_min.get(minute) or 0)
        out.append(total)
    return out


def _death_spans(hp_rows: list[tuple] | None) -> list[tuple[float, float | None]]:
    """从本体血量序列里认每次死亡：``[(首次见 0 血的时刻, 复活时刻或 None), ...]``。"""
    if not hp_rows:
        return []
    seq = sorted(hp_rows, key=lambda r: r[0])
    spans: list[tuple[float, float | None]] = []
    idx = 1
    while idx < len(seq):
        if seq[idx - 1][6] == 1 and seq[idx][6] == 0:
            dead_at = seq[idx][0]
            j = idx
            while j < len(seq) - 1 and seq[j][6] == 0:
                j += 1
            revive = seq[j][0] if seq[j][6] == 1 else None
            spans.append((dead_at, revive))
            idx = j + 1
            continue
        idx += 1
    return spans


def _life_state(
    hp_rows: list[tuple] | None, start_demo: float, end_demo: float
) -> dict[str, int] | None:
    """用 hp 采样的存活状态累计时长（截在比赛时钟窗口内），键 0=存活/2=阵亡。"""
    if not hp_rows or end_demo <= start_demo:
        return None
    seq = sorted(hp_rows, key=lambda r: r[0])
    alive_s = dead_s = 0.0
    for i in range(len(seq) - 1):
        t0 = seq[i][0]
        if t0 >= end_demo:
            break
        t1 = seq[i + 1][0]
        lo = max(t0, start_demo)
        hi = min(t1, end_demo)
        if hi <= lo:
            continue
        if seq[i][6] == 1:
            alive_s += hi - lo
        else:
            dead_s += hi - lo
    if alive_s + dead_s <= 0:
        return None
    return {"0": int(round(alive_s)), "2": int(round(dead_s))}


def _attach_wards(
    match_players_by_npc: dict[str, dict],
    ward_rows: list[dict],
    combat: list[dict],
    combatlog_to_match: float,
) -> int:
    """把 ward.csv 的每条眼位配到一次守卫类 ITEM 施放上，挂到插眼人的
    ``obs_log`` / ``sen_log`` 并写 ``obs_placed`` / ``sen_placed``。返回归属条数。"""
    if not ward_rows or not match_players_by_npc:
        return 0
    team_of_npc = {
        npc: (2 if (_as_int(p.get("player_slot")) or 0) < 128 else 3)
        for npc, p in match_players_by_npc.items()
    }
    items: list[dict] = []
    for event in combat:
        if str(event.get("type") or "") != "DOTA_COMBATLOG_ITEM":
            continue
        inf = str(event.get("inf") or "")
        atk = str(event.get("atk") or "")
        t = _as_float(event.get("t"))
        if inf not in WARD_ITEM_INFLICTORS or atk not in match_players_by_npc or t is None:
            continue
        items.append({"t": t, "atk": atk, "inf": inf, "kind": {
            "item_ward_observer": "obs",
            "item_ward_sentry": "sen",
        }.get(inf)})
    if not items:
        return 0

    def _compatible(item: dict, ward: dict) -> bool:
        if team_of_npc.get(item["atk"]) != ward["team"]:
            return False
        return item["kind"] is None or item["kind"] == ward["kind"]

    # 估本场 ward 时间列与战斗日志的固定差值：所有同阵营、类型相容的
    # （眼位出生, 施放时刻）差值里，真正的配对会在某个 0.5 秒小格上聚成一簇
    # （本场约 19.6 秒）；取最密的小格再把簇内中位数当偏移，不写死常数。
    lag = WARD_DEFAULT_LAG
    buckets: dict[int, list[float]] = defaultdict(list)
    for ward in ward_rows:
        for item in items:
            if not _compatible(item, ward):
                continue
            delta = item["t"] - ward["born"]
            # 时间轴统一（导出端 ward 已换到引擎轴）后施放只比出生晚约 0.1 秒；
            # 上限保留 90 秒兼容老产物 / 边界，下限给负值留余量。
            if -5.0 < delta < 90.0:
                buckets[int(round(delta * 2))].append(delta)
    if buckets:
        # 相邻两个 0.5s 格合并看密度，避免边界把一簇劈成两半
        best_key = max(
            buckets,
            key=lambda k: len(buckets[k]) + len(buckets.get(k - 1, [])) + len(buckets.get(k + 1, [])),
        )
        cluster = sorted(
            buckets.get(best_key - 1, []) + buckets[best_key] + buckets.get(best_key + 1, [])
        )
        if cluster:
            lag = cluster[len(cluster) // 2]

    used: set[int] = set()
    placed: dict[str, dict[str, list[dict]]] = defaultdict(lambda: {"obs": [], "sen": []})
    assigned = 0
    for ward in sorted(ward_rows, key=lambda w: w["born"]):
        best_idx = None
        best_dt = None
        for idx, item in enumerate(items):
            if idx in used or not _compatible(item, ward):
                continue
            delta = item["t"] - lag - ward["born"]
            if abs(delta) > WARD_PAIR_TOLERANCE:
                continue
            if best_dt is None or abs(delta) < abs(best_dt):
                best_dt, best_idx = delta, idx
        if best_idx is None:
            continue
        used.add(best_idx)
        item = items[best_idx]
        placed[item["atk"]][ward["kind"]].append({
            "time": int(round(item["t"] - combatlog_to_match)),
            # ward.csv 是世界坐标（约 0~16384+），dota_format 的距离判断用
            # OpenDota 的 0~255 网格（实测 grid = world / 128）。
            "x": round(ward["x"] / 128.0, 2),
            "y": round(ward["y"] / 128.0, 2),
            "ehandle": ward["ehandle"],
        })
        assigned += 1

    for npc, player in match_players_by_npc.items():
        if player.get("obs_log") is not None or player.get("sen_log") is not None:
            continue
        obs = sorted(placed.get(npc, {}).get("obs", []), key=lambda e: e["time"])
        sen = sorted(placed.get(npc, {}).get("sen", []), key=lambda e: e["time"])
        player["obs_log"] = obs
        player["sen_log"] = sen
        if player.get("obs_placed") is None:
            player["obs_placed"] = len(obs)
        if player.get("sen_placed") is None:
            player["sen_placed"] = len(sen)
    return assigned


def attach_dem_facts(
    match: dict,
    workdir: str | None,
    heroes: dict[int, dict] | None,
    offsets: dict | None = None,
    *,
    combat: list[dict] | None = None,
    hp_series: dict[str, list[tuple]] | None = None,
) -> dict:
    """把现有 DEM 产物能还原的玩家/比赛字段补到 ``match`` 上（不覆盖已有值）。

    Args:
        match: OpenDota 未解析局的 match（含 10 名 ``players`` 与 ``duration``）。
        workdir: 该场比赛的产物目录（读 ``ward.csv`` / ``econ.csv``；
            ``combat.jsonl`` / ``hp.csv`` 也可由调用方预读后传入）。
        heroes: ``{hero_id: {"name": "npc_dota_hero_xxx"}}``。
        offsets: ``dota_replay_parse.calibrate`` 的返回值
            （``demo_to_combatlog`` / ``combatlog_to_match``）。
        combat / hp_series: 调用方已读好的战斗事件与本体血量序列（省一次读盘）。

    Returns:
        ``{"players": 10, "assigned_wards": n}``；前置条件不满足时返回 ``{}``
        （缺 heroes 映射、不是 10 人、没有可用时钟偏移或没有战斗事件）。
    """
    players = [p for p in (match.get("players") or []) if isinstance(p, dict)]
    if len(players) != 10 or not isinstance(heroes, dict):
        return {}
    offsets = offsets or {}
    combatlog_to_match = _as_float(offsets.get("combatlog_to_match"))
    if combatlog_to_match is None or combatlog_to_match <= 0:
        # 没有比赛时钟锚点时所有时间都会落进赛前/错位，宁可不写。
        return {}
    demo_to_combatlog = _as_float(offsets.get("demo_to_combatlog")) or 0.0
    demo_to_match = demo_to_combatlog - combatlog_to_match

    player_by_npc: dict[str, dict] = {}
    for player in players:
        hero_id = _as_int(player.get("hero_id"))
        info = heroes.get(hero_id) if hero_id is not None else None
        npc = str(info.get("name") or "") if isinstance(info, dict) else ""
        if not npc:
            return {}
        player_by_npc[npc] = player
    if len(player_by_npc) != 10:
        return {}

    if workdir and combat is None:
        combat = _read_combat_file(os.path.join(workdir, "combat.jsonl"))
    if not combat:
        return {}
    if workdir and hp_series is None:
        hp_series = _read_hp_file(os.path.join(workdir, "hp.csv"))
    hp_series = hp_series or {}

    duration = _as_int(match.get("duration")) or 0
    curve_slots = max(2, duration // 60 + 1) if duration > 0 else 0

    # ---- 第二批产物：meta.json（时钟 / 每人计数器 / 选人 / 符文 / 眼位离场 / 聊天）----
    meta = _read_meta_file(os.path.join(workdir, "meta.json")) if workdir else {}
    clock = meta.get("clock") if isinstance(meta.get("clock"), dict) else {}
    net_offset = _as_float(clock.get("net_tick_offset")) or 0.0
    meta_start = _as_float(clock.get("start_offset"))
    if meta_start is None:
        meta_start = combatlog_to_match

    def _meta_time(tick: Any) -> float | None:
        """meta.json 里的事件 tick（回放 tick）→ 比赛秒。"""
        value = _as_float(tick)
        if value is None:
            return None
        return (value + net_offset) / 30.0 - meta_start

    meta_players = {
        pid: row
        for row in (meta.get("players") or [])
        if isinstance(row, dict)
        for pid in (_as_int(row.get("pid")),)
        if pid is not None
    }
    meta_extra = {
        pid: row
        for row in (meta.get("meta_players") or [])
        if isinstance(row, dict)
        for pid in (_as_int(row.get("pid")),)
        if pid is not None
    }
    # OpenDota 的聊天事件时间是「整秒的 tick_start_raw_s − opendota_start_s」，
    # 与 tick 精确换算在 .5 秒附近会差 1 秒；有这两个整数就照 OD 的口径来。
    opendota_start = _as_int(clock.get("opendota_start_s"))
    pid_of_npc = {npc: _pid_of_slot(p.get("player_slot")) for npc, p in player_by_npc.items()}

    windows = _illusion_windows(combat)
    side_of = {npc: _side_of_npc(npc, player_by_npc) for npc in player_by_npc}
    player_team = {npc: (2 if (_as_int(p.get("player_slot")) or 0) < 128 else 3)
                   for npc, p in player_by_npc.items()}

    damage: dict[str, Counter] = defaultdict(Counter)
    damage_inflictor: dict[str, Counter] = defaultdict(Counter)
    damage_targets: dict[str, dict[str, Counter]] = defaultdict(lambda: defaultdict(Counter))
    hero_hits: dict[str, Counter] = defaultdict(Counter)
    max_hit: dict[str, tuple] = {}
    damage_taken: dict[str, Counter] = defaultdict(Counter)
    recv_inflictor: dict[str, Counter] = defaultdict(Counter)
    hero_dmg_min: dict[str, Counter] = defaultdict(Counter)
    tower_dmg_min: dict[str, Counter] = defaultdict(Counter)
    heal_min: dict[str, Counter] = defaultdict(Counter)
    ability_uses: dict[str, Counter] = defaultdict(Counter)
    ability_targets: dict[str, dict[str, Counter]] = defaultdict(lambda: defaultdict(Counter))
    item_uses: dict[str, Counter] = defaultdict(Counter)

    def _owner(event: dict) -> str | None:
        # 召唤物/幻象打出的伤害记到英雄头上：atk 不是英雄时看 src（伤害来源）。
        atk = str(event.get("atk") or "")
        if atk in player_by_npc:
            return atk
        src = str(event.get("src") or "")
        return src if src in player_by_npc else None

    for event in combat:
        kind = str(event.get("type") or "")
        t = _as_float(event.get("t"))
        val = _as_int(event.get("val")) or 0
        if t is None:
            continue
        if kind == "DOTA_COMBATLOG_DAMAGE":
            owner = _owner(event)
            tgt = str(event.get("tgt") or "")
            is_hero_target = tgt in player_by_npc
            if "tick" in event or "g" in event:
                # 第二批导出带逐事件幻象标志（ti 只在为真时写，缺键即真身）。
                illusion = bool(event.get("ti"))
            else:
                illusion = is_hero_target and _is_illusion(windows, tgt, t)
            real_hero = is_hero_target and not illusion
            inf = _inflictor_key(event.get("inf"))
            gt = _as_float(event.get("g"))
            minute = int((gt if gt is not None else (t - combatlog_to_match)) // 60)
            if owner:
                damage[owner]["illusion_" + tgt if illusion else tgt] += val
                if real_hero:
                    hero_hits[owner][inf] += 1
                    damage_targets[owner][inf][tgt] += val
                    if tgt != owner:
                        damage_inflictor[owner][inf] += val
                        prev = max_hit.get(owner)
                        if prev is None or val > prev[4]:
                            max_hit[owner] = (t, owner, inf, tgt, val)
                if _is_building_target(tgt):
                    if 0 <= minute < curve_slots - 1:
                        tower_dmg_min[owner][minute] += val
                elif real_hero and tgt != owner:
                    if 0 <= minute < curve_slots - 1:
                        hero_dmg_min[owner][minute] += val
            if real_hero:
                atk = str(event.get("atk") or "")
                damage_taken[tgt][atk] += val
                if atk in player_by_npc and atk != tgt:
                    recv_inflictor[tgt][inf] += val
        elif kind == "DOTA_COMBATLOG_HEAL":
            atk = str(event.get("atk") or "")
            tgt = str(event.get("tgt") or "")
            if atk in player_by_npc and tgt in player_by_npc and tgt != atk:
                gt = _as_float(event.get("g"))
                minute = int((gt if gt is not None else (t - combatlog_to_match)) // 60)
                if 0 <= minute < curve_slots - 1:
                    heal_min[atk][minute] += val
        elif kind == "DOTA_COMBATLOG_ABILITY":
            atk = str(event.get("atk") or "")
            inf = str(event.get("inf") or "")
            if atk in player_by_npc and inf:
                ability_uses[atk][inf] += 1
                tgt = str(event.get("tgt") or "")
                # OpenDota 的 ability_targets 只记「对英雄目标」的施放
                if tgt in player_by_npc and tgt != atk:
                    ability_targets[atk][inf][tgt] += 1
        elif kind == "DOTA_COMBATLOG_ITEM":
            atk = str(event.get("atk") or "")
            inf = _inflictor_key(event.get("inf"))
            if atk in player_by_npc and inf != "null":
                item_uses[atk][inf] += 1

    # ---- 死亡事件：击杀网络 / 目标资源 / 关键事件 / 阵亡日志 ----
    killed: dict[str, Counter] = defaultdict(Counter)
    killed_by: dict[str, Counter] = defaultdict(Counter)
    kills_log: dict[str, list[dict]] = defaultdict(list)
    deaths_log: dict[str, list[dict]] = defaultdict(list)
    purchases: dict[str, list[dict]] = defaultdict(list)
    # 第二批：PURCHASE 带物品 key（vn）时直接收成 (tick, time, key)，不再走数字 ID 翻译。
    purchase_keys: dict[str, list[tuple[int, int, str]]] = defaultdict(list)
    streak_events: dict[str, Counter] = defaultdict(Counter)
    multi_events: dict[str, Counter] = defaultdict(Counter)
    gold_events: list[tuple[float, str, int]] = []
    for event in combat:
        if str(event.get("type") or "") == "DOTA_COMBATLOG_GOLD":
            t = _as_float(event.get("t"))
            tgt = str(event.get("tgt") or "")
            val = _as_int(event.get("val")) or 0
            if t is not None and tgt in player_by_npc:
                gold_events.append((t, tgt, val))
        elif str(event.get("type") or "") == "DOTA_COMBATLOG_PURCHASE":
            t = _as_float(event.get("t"))
            tgt = str(event.get("tgt") or "")
            item_id = _as_int(event.get("val"))
            if t is None or tgt not in player_by_npc:
                continue
            vn = str(event.get("vn") or "").strip()
            if vn:
                # 第二批导出：value_name 就是物品 key（item_ 前缀去掉即 OpenDota 的 key）。
                key = _inflictor_key(vn)
                if not _is_count_only_purchase(key):
                    gt = _as_float(event.get("g"))
                    purchase_keys[tgt].append((
                        _as_int(event.get("tick")) or 0,
                        int(round(gt if gt is not None else (t - combatlog_to_match))),
                        key,
                    ))
            elif item_id and item_id > 0:
                # 老产物：PURCHASE 的 val 是物品的引擎数字 ID；这里先存原始 ID，
                # 等渲染层拿到 OpenDota 物品常量表（ItemIndex）再翻成 key。
                purchases[tgt].append({
                    "time": int(round(t - combatlog_to_match)),
                    "id": item_id,
                })
        elif str(event.get("type") or "") == "DOTA_COMBATLOG_KILLSTREAK":
            atk = str(event.get("atk") or "")
            val = _as_int(event.get("val"))
            if atk in player_by_npc and val is not None:
                streak_events[atk][str(val)] += 1
        elif str(event.get("type") or "") == "DOTA_COMBATLOG_MULTIKILL":
            atk = str(event.get("atk") or "")
            val = _as_int(event.get("val"))
            if atk in player_by_npc and val is not None:
                multi_events[atk][str(val)] += 1

    # ---- 金币/经验来源（第二批导出的 GOLD/XP 事件带 gr / xr 原因码）----
    gold_reasons: dict[str, Counter] = defaultdict(Counter)
    xp_reasons: dict[str, Counter] = defaultdict(Counter)
    for event in combat:
        kind = str(event.get("type") or "")
        if kind not in ("DOTA_COMBATLOG_GOLD", "DOTA_COMBATLOG_XP"):
            continue
        tgt = str(event.get("tgt") or "")
        if tgt not in player_by_npc:
            continue
        val = _as_int(event.get("val")) or 0
        if kind == "DOTA_COMBATLOG_GOLD":
            code = _as_int(event.get("gr"))
            if code is not None:
                gold_reasons[tgt][str(code)] += val
        else:
            code = _as_int(event.get("xr"))
            if code is not None:
                xp_reasons[tgt][str(code)] += val

    # ---- 出门装（meta.starting_items）：OpenDota 的 purchase_log 把它们记在开赛前 ----
    for item in meta.get("starting_items") or []:
        if not isinstance(item, dict):
            continue
        npc = str(item.get("npc") or "")
        key = _inflictor_key(item.get("item"))
        if npc not in player_by_npc or not key or _is_count_only_purchase(key):
            continue
        t_sec = _as_int(item.get("game_time_s"))
        if t_sec is None:
            mt = _meta_time(item.get("tick"))
            t_sec = int(round(mt)) if mt is not None else None
        if t_sec is None:
            continue
        purchase_keys[npc].append((_as_int(item.get("tick")) or 0, t_sec, key))

    spans_by_npc = {
        npc: _death_spans(hp_series.get(_canon_npc(npc)))
        for npc in player_by_npc
    }
    objectives: list[dict] = []
    first_blood_killer: str | None = None
    for event in combat:
        if str(event.get("type") or "") != "DOTA_COMBATLOG_DEATH":
            continue
        t = _as_float(event.get("t"))
        if t is None:
            continue
        # 第二批导出带 will_reincarnate（不朽盾 / 冥魂续命）：这类死亡不算击杀、
        # 也不记阵亡，OpenDota 与 gem 的 aggregator 都直接跳过。
        if event.get("wl"):
            continue
        atk = str(event.get("atk") or "")
        tgt = str(event.get("tgt") or "")
        match_time = int(round(t - combatlog_to_match))
        atk_is_hero = atk in player_by_npc
        if tgt in player_by_npc:
            # 英雄阵亡（幻象的死亡不走这条：幻象死亡事件目标名不是英雄）
            if atk_is_hero:
                kills_log[atk].append({"time": match_time, "key": tgt})
                killed[atk][tgt] += 1
            if atk:
                killed_by[tgt][atk] += 1
            fed = sum(
                gval for gt, gtgt, gval in gold_events
                if abs(gt - t) <= 0.12 and player_team[gtgt] != player_team[tgt]
            )
            lost = -sum(
                gval for gt, gtgt, gval in gold_events
                if abs(gt - t) <= 0.12 and gtgt == tgt and gval < 0
            )
            entry: dict[str, Any] = {
                "time": match_time, "key": atk, "gold_fed": fed, "gold_lost": lost,
            }
            time_dead = None
            for dead_at, revive in spans_by_npc.get(tgt, ()):
                if abs(dead_at - t) <= 2.6 and revive is not None:
                    time_dead = int(round(revive - t))
                    break
            if time_dead is not None:
                entry["time_dead"] = time_dead
            deaths_log[tgt].append(entry)
            if first_blood_killer is None and atk_is_hero:
                first_blood_killer = atk
                killer_player = player_by_npc[atk]
                victim_player = player_by_npc[tgt]
                objectives.append({
                    "time": match_time,
                    "type": "CHAT_MESSAGE_FIRSTBLOOD",
                    "key": "6",
                    "slot": _as_int(killer_player.get("player_slot")) or 0,
                    "player_slot": _as_int(killer_player.get("player_slot")) or 0,
                    "victim_player_slot": _as_int(victim_player.get("player_slot")) or 0,
                })
        elif atk_is_hero:
            killed[atk][tgt] += 1
        if _is_objective_building(tgt):
            entry = {
                "time": match_time,
                "type": "building_kill",
                "unit": atk,
                "key": tgt,
            }
            if atk_is_hero:
                slot = _as_int(player_by_npc[atk].get("player_slot")) or 0
                entry["slot"] = slot
                entry["player_slot"] = slot
            objectives.append(entry)
        elif "roshan" in tgt:
            objectives.append({
                "time": match_time,
                "type": "CHAT_MESSAGE_ROSHAN_KILL",
                "team": _as_int(event.get("at")) or player_team.get(atk, 0),
            })

    # ---- 玩家级字段写入（只补缺失的） ----
    def _fill(player: dict, key: str, value: Any) -> None:
        if player.get(key) is None and value is not None:
            player[key] = value

    first_blood_claimed = first_blood_killer is not None
    for npc, player in player_by_npc.items():
        pid = pid_of_npc.get(npc)
        mp = meta_players.get(pid) if pid is not None else None
        me = meta_extra.get(pid) if pid is not None else None
        # ---- 第二批：PlayerResource 终局计数器 / 赛后元数据 ----
        if mp:
            _fill(player, "teamfight_participation", _as_float(mp.get("teamfight_participation")))
            _fill(player, "firstblood_claimed", _as_int(mp.get("firstblood_claimed")))
            _fill(player, "camps_stacked", _as_int(mp.get("camps_stacked")))
            _fill(player, "creeps_stacked", _as_int(mp.get("creeps_stacked")))
            _fill(player, "rune_pickups", _as_int(mp.get("rune_pickups")))
            _fill(player, "tower_kills", _as_int(mp.get("tower_kills")))
            _fill(player, "obs_placed", _as_int(mp.get("obs_placed")))
            _fill(player, "sen_placed", _as_int(mp.get("sen_placed")))
            _fill(player, "actions_per_min", _as_int(mp.get("actions_per_min")))
            acts = mp.get("actions")
            if isinstance(acts, dict) and acts:
                _fill(player, "actions", {
                    str(k): int(v) for k, v in acts.items() if _as_int(v) is not None
                })
        if me:
            stun = _as_float(me.get("stun_duration"))
            if stun is not None:
                _fill(player, "stuns", round(stun, 6))
            ups = me.get("ability_upgrades")
            if isinstance(ups, list) and ups:
                _fill(player, "ability_upgrades_arr", [
                    int(v) for v in ups if _as_int(v) is not None
                ])
        _fill(player, "gold_reasons", dict(gold_reasons.get(npc, {})))
        _fill(player, "xp_reasons", dict(xp_reasons.get(npc, {})))
        _fill(player, "damage", dict(damage.get(npc, {})))
        _fill(player, "damage_inflictor", dict(damage_inflictor.get(npc, {})))
        _fill(player, "damage_targets", {
            inf: dict(victims) for inf, victims in damage_targets.get(npc, {}).items()
        })
        _fill(player, "hero_hits", dict(hero_hits.get(npc, {})))
        if npc in max_hit:
            t, unit, inf, key, val = max_hit[npc]
            entry = {
                "time": int(round(t - combatlog_to_match)),
                "type": "max_hero_hit",
                "unit": unit,
                "key": key,
                "value": val,
                "slot": _as_int(player.get("player_slot")) or 0,
                "player_slot": _as_int(player.get("player_slot")) or 0,
                "max": True,
            }
            # OpenDota 在普攻（inflictor=null）时不写 inflictor 键
            if inf != "null":
                entry["inflictor"] = inf
            _fill(player, "max_hero_hit", entry)
        _fill(player, "ability_uses", dict(ability_uses.get(npc, {})))
        _fill(player, "ability_targets", {
            inf: dict(victims) for inf, victims in ability_targets.get(npc, {}).items()
        })
        _fill(player, "item_uses", dict(item_uses.get(npc, {})))
        _fill(player, "damage_taken", dict(damage_taken.get(npc, {})))
        _fill(player, "damage_inflictor_received", dict(recv_inflictor.get(npc, {})))
        if curve_slots:
            _fill(player, "hero_damage_t", _minute_curve(hero_dmg_min.get(npc, Counter()), curve_slots))
            _fill(player, "tower_damage_t", _minute_curve(tower_dmg_min.get(npc, Counter()), curve_slots))
            _fill(player, "hero_healing_t", _minute_curve(heal_min.get(npc, Counter()), curve_slots))
        _fill(player, "kills_log", sorted(kills_log.get(npc, []), key=lambda e: e["time"]))
        _fill(player, "deaths_log", sorted(deaths_log.get(npc, []), key=lambda e: e["time"]))
        if player.get("purchase_log") is None and purchase_keys.get(npc):
            # 第二批：物品 key 直接可用（含出门装），按 tick 排序后写 purchase_log。
            log = [
                {"time": t_sec, "key": key}
                for _, t_sec, key in sorted(purchase_keys[npc], key=lambda e: e[0])
            ]
            player["purchase_log"] = log
            # OpenDota 只在买过眼时写这两个计数（0 时缺键）
            for field, item_key in (
                ("purchase_ward_observer", "ward_observer"),
                ("purchase_ward_sentry", "ward_sentry"),
            ):
                bought = sum(1 for row in log if row["key"] == item_key)
                if bought:
                    _fill(player, field, bought)
        elif player.get("purchase_log") is None and npc in purchases:
            # 老产物：原始购买事件（物品数字 ID）留给渲染层用物品常量表翻译成 key；
            # 常量表拿不到时不会凭空写一串数字。
            player["_dem_purchases"] = sorted(
                purchases[npc], key=lambda e: e["time"]
            )
        _fill(player, "killed", dict(killed.get(npc, {})))
        _fill(player, "killed_by", dict(killed_by.get(npc, {})))
        _fill(player, "kill_streaks", dict(streak_events.get(npc, {})))
        _fill(player, "multi_kills", dict(multi_events.get(npc, {})))
        if player.get("firstblood_claimed") is None:
            player["firstblood_claimed"] = 1 if npc == first_blood_killer else 0

        counts = killed.get(npc, Counter())
        _fill(player, "towers_killed", sum(v for k, v in counts.items() if "tower" in k))
        _fill(player, "roshans_killed", sum(v for k, v in counts.items() if "roshan" in k))
        _fill(player, "neutral_kills", sum(v for k, v in counts.items() if "neutral" in k))
        _fill(player, "courier_kills", sum(v for k, v in counts.items() if "courier" in k))
        _fill(player, "observer_kills", int(counts.get("npc_dota_observer_wards", 0)))
        _fill(player, "sentry_kills", int(counts.get("npc_dota_sentry_wards", 0)))

        # lane：OpenDota 的 lane 是地图路（1=下路 / 2=中路 / 3=上路），
        # 与 lane_role（1=优势路 / 2=中 / 3=劣势路）在夜魇侧正好相反。
        lane_role = _as_int(player.get("lane_role"))
        if player.get("lane") is None and lane_role in (1, 2, 3):
            radiant = player_team[npc] == 2
            player["lane"] = lane_role if (lane_role == 2 or radiant) else 4 - lane_role

        _fill(player, "life_state", _life_state(
            hp_series.get(_canon_npc(npc)),
            start_demo=combatlog_to_match - demo_to_combatlog,
            end_demo=combatlog_to_match - demo_to_combatlog + duration,
        ))

    # ---- 眼位：ward.csv + 守卫 ITEM 施放配对 ----
    assigned_wards = 0
    if workdir:
        ward_rows = _read_ward_file(os.path.join(workdir, "ward.csv"))
        assigned_wards = _attach_wards(
            player_by_npc, ward_rows, combat, combatlog_to_match
        )
        # 没有插过眼的玩家也要有 0，别让「没数据」和「没插眼」混在一起
        for player in players:
            _fill(player, "obs_placed", 0)
            _fill(player, "sen_placed", 0)

    # ---- 第二批：meta.json 里的整场 / 整人数据 ----
    if meta:
        # 符文拾取日志（OpenDota 的 runes_log 来自 PICKUP_RUNE 聊天事件）
        runes_log: dict[int, list[dict]] = defaultdict(list)
        for event in meta.get("chat_events") or []:
            if not isinstance(event, dict) or _as_int(event.get("type")) != CHAT_EVENT_RUNE_PICKUP:
                continue
            pid = _as_int(event.get("p1"))
            mt = _meta_time(event.get("tick"))
            rune_type = _as_int(event.get("value"))
            if pid is None or not (0 <= pid < 10) or mt is None or rune_type is None:
                continue
            raw_s = _as_int(event.get("raw_s"))
            time_sec = (
                raw_s - opendota_start
                if raw_s is not None and opendota_start is not None
                else int(round(mt))
            )
            runes_log[pid].append({"time": time_sec, "key": str(rune_type)})
        # 买活（meta.buybacks 带 tick；econ 的跳变是兜底）
        buybacks_by_pid: dict[int, list[dict]] = defaultdict(list)
        for b in meta.get("buybacks") or []:
            if not isinstance(b, dict):
                continue
            team = _as_int(b.get("team"))
            slot = _as_int(b.get("team_slot"))
            mt = _meta_time(b.get("tick"))
            if team not in (2, 3) or slot is None or not (0 <= slot < 5) or mt is None:
                continue
            pid = slot if team == 2 else 5 + slot
            buybacks_by_pid[pid].append({"time": int(round(mt))})
        # 眼位离场（被排掉 / 到期）：OpenDota 的 obs_left_log / sen_left_log
        ward_left: dict[int, dict[str, list[dict]]] = defaultdict(lambda: {"obs": [], "sen": []})
        for w in meta.get("ward_events") or []:
            if not isinstance(w, dict):
                continue
            left_tick = w.get("killed_tick")
            if left_tick is None:
                left_tick = w.get("expires_tick")
            mt = _meta_time(left_tick) if left_tick is not None else None
            pid = _as_int(w.get("player_id"))
            wx = _as_float(w.get("x"))
            wy = _as_float(w.get("y"))
            if mt is None or pid is None or not (0 <= pid < 10) or wx is None or wy is None:
                continue
            kind = "obs" if w.get("type") == "observer" else "sen"
            gx = round(wx / 128.0, 1)
            gy = round(wy / 128.0, 1)
            # OpenDota 的 key 是四舍五入的整数格子（.5 进位，不是 Python 的银行家舍入）
            ward_left[pid][kind].append({
                "time": int(round(mt)),
                "type": f"{kind}_left_log",
                "key": f"[{int(gx + 0.5)},{int(gy + 0.5)}]",
                "slot": pid,
                "player_slot": _slot_of_pid(pid),
                # OpenDota 的 attackername 是拆眼者（自然到期时退回放眼的英雄）
                "attackername": str(w.get("killer") or "") or str(w.get("placer") or ""),
                "x": gx,
                "y": gy,
                "entityleft": True,
            })
        for npc, player in player_by_npc.items():
            pid = pid_of_npc.get(npc)
            if pid is None:
                continue
            _fill(player, "runes_log", sorted(runes_log.get(pid, []), key=lambda e: e["time"]))
            _fill(player, "buyback_log", sorted(buybacks_by_pid.get(pid, []), key=lambda e: e["time"]))
            _fill(player, "obs_left_log", sorted(ward_left[pid]["obs"], key=lambda e: e["time"]))
            _fill(player, "sen_left_log", sorted(ward_left[pid]["sen"], key=lambda e: e["time"]))
        # 选人/禁用（OpenDota 的 picks_bans 来自赛后总结 CMsgDotaMatch）
        if not match.get("picks_bans") and meta.get("picks_bans"):
            match["picks_bans"] = [
                {
                    "is_pick": bool(pb.get("is_pick")),
                    "hero_id": _as_int(pb.get("hero_id")),
                    "team": _as_int(pb.get("team")),
                    "order": _as_int(pb.get("order")),
                }
                for pb in meta["picks_bans"]
                if isinstance(pb, dict)
            ]
        # 聊天：文字聊天（meta.chat）+ 聊天轮盘（meta.chat_wheels）
        chat_entries: list[dict] = []
        for c in meta.get("chat") or []:
            if not isinstance(c, dict):
                continue
            mt = _meta_time(c.get("tick"))
            pid = _as_int(c.get("player_slot"))
            if mt is None or pid is None or not (0 <= pid < 10):
                continue
            chat_entries.append({
                "time": int(round(mt)),
                "type": "chat",
                "key": str(c.get("text") or ""),
                "slot": pid,
                "player_slot": _slot_of_pid(pid),
            })
        for w in meta.get("chat_wheels") or []:
            if not isinstance(w, dict):
                continue
            pid = _as_int(w.get("pid"))
            key = _as_int(w.get("key"))
            raw_s = _as_int(w.get("raw_s"))
            if raw_s is not None and opendota_start is not None:
                t_sec: int | None = raw_s - opendota_start
            else:
                mt = _meta_time(w.get("tick"))
                t_sec = int(round(mt)) if mt is not None else None
            if pid is None or key is None or t_sec is None or not (0 <= pid < 10):
                continue
            chat_entries.append({
                "time": t_sec,
                "type": "chatwheel",
                "key": str(key),
                "slot": pid,
                "player_slot": _slot_of_pid(pid),
            })
        if chat_entries and not match.get("chat"):
            match["chat"] = sorted(chat_entries, key=lambda e: e["time"])

    # ---- is_roaming / lane：lane.csv（每人每秒地图格子）复算 ----
    lane_cells = _read_lane_file(os.path.join(workdir, "lane.csv")) if workdir else {}
    if lane_cells:
        for npc, player in player_by_npc.items():
            pid = pid_of_npc.get(npc)
            if pid is None or pid not in lane_cells:
                continue
            lane, role, roaming = _assign_lane(lane_cells[pid], player_team[npc])
            if lane:
                _fill(player, "lane", lane)
                _fill(player, "lane_role", role)
            _fill(player, "is_roaming", roaming)

    # ---- 经济侧：总金钱/总经验、对线效率、买活日志 ----
    econ_rows = _read_econ_file(os.path.join(workdir, "econ.csv")) if workdir else []
    if econ_rows:
        by_pid: dict[int, list[dict]] = defaultdict(list)
        for row in econ_rows:
            by_pid[row["pid"]].append(row)
        slot_pid = {}
        for npc, player in player_by_npc.items():
            slot = _as_int(player.get("player_slot"))
            if slot is None:
                continue
            slot_pid[npc] = slot if slot < 5 else slot - 123
        if len(set(slot_pid.values())) == 10 and all(p in by_pid for p in slot_pid.values()):
            for npc, pid in slot_pid.items():
                player = player_by_npc[npc]
                rows = by_pid[pid]
                timed = [r for r in rows if r["game_t"] is not None] or rows
                latest = max(timed, key=lambda r: r["t"])
                _fill(player, "total_gold", int(latest["earned_gold"]))
                _fill(player, "total_xp", int(latest["earned_xp"]))
                if duration >= LANE_EFFICIENCY_SECOND:
                    target_t = combatlog_to_match + LANE_EFFICIENCY_SECOND
                    near = min(rows, key=lambda r: abs(r["t"] - target_t))
                    if abs(near["t"] - target_t) <= 5.0:
                        eff = round(near["earned_gold"] / LANE_EFFICIENCY_DENOMINATOR, 6)
                        _fill(player, "lane_efficiency", eff)
                        _fill(player, "lane_efficiency_pct", int(eff * 100))
                buybacks: list[dict] = []
                prev = 0
                for row in rows:
                    spent = row["gold_spent_buyback"]
                    if spent > prev:
                        buybacks.append({"time": int(round(row["t"] - combatlog_to_match))})
                    prev = max(prev, spent)
                _fill(player, "buyback_log", buybacks)
    match.setdefault("_dem_facts", {})
    match["_dem_facts"].update({
        "source": "combat.jsonl/hp.csv/ward.csv/econ.csv/meta.json/lane.csv",
        "players": 10,
        "assigned_wards": assigned_wards,
        "meta": bool(meta),
    })
    if objectives and not match.get("objectives"):
        match["objectives"] = objectives
    return {"players": 10, "assigned_wards": assigned_wards}
