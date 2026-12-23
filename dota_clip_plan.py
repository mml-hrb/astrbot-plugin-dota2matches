"""高光集锦的选段与任务文件（给用户端录制器 / agent 的 ``task.json``）。

设计见工作区《设计_集锦录制器_用户本机形态_20261223.md》§10 / §11。本模块**只读**
本地 DEM 产物，不改现有团战复盘、不改导出器：

* 输入：``workdir`` 下的 ``combat.jsonl`` / ``fine.csv`` / ``hp.csv`` / ``meta.json`` /
  ``winchance.json``，以及 ``match``（OpenDota 结构，
  需要 ``players`` 与 ``teamfights``）；
* 输出：一个 ``task.json`` dict（``clips`` 里每段带 ``net_tick0/net_tick1``、
  镜头、``why`` 事实、模板解说 ``narration`` 与字幕 ``caption``）。

五类候选
--------
* ``focus_kill``：焦点玩家击杀（窗口从「击杀者 ↔ 被杀者」这波交手的第一下
  ``DAMAGE`` 起回溯，不固定前几秒；见 ``kill_window``）；
* ``multi_kill``：多杀（``DOTA_COMBATLOG_MULTIKILL``，焦点本人的必选；起点同样
  跟着首杀的伤害事件走）；
* ``teamfight``：精彩团战（按精彩分排序，含胜率变化加权；全场 ``|Δ胜率|`` 最大的一波
  打「胜率最大拐点」标签）；
* ``escape``：极限逃生（``fine.csv`` 0.1 秒血量 + 位置）：濒死、挨打，6 秒内**没死
  也没拿到击杀**，靠回血或甩开距离活下来；
* ``clutch_kill``：残血反杀：低血段内拿到英雄击杀，且自己活了下来（与 ``escape``
  互斥，低血段里反杀了就不再算逃生）；
* ``rescue``：救人（低血目标收到高额治疗且 5 秒内未死）。

（「关键控制」类按反馈已整体去掉：硬控/先手抓核心的判定不够准，宁可不切。）

时间轴约定
----------
内部一律用产物的 ``t`` 轴（= ``net_tick / 30``，含赛前）。``teamfights`` 的
``start / end`` 是「号角为 0」轴（= ``t − start_offset``），用前加回 ``start_offset``；
``net_tick0 = round(t0 × 30)``。``combat.jsonl`` 的 ``tick`` 列是**回放 tick**，
本模块不用它。

边界（如实记录）
----------------
* ``escape`` 需要 0.1 秒粒度的 ``fine.csv``（现有本地复盘解析 ``skip_fine=True``
  不产它）；缺文件时该类直接跳过，不报错。
* ``clutch_kill`` 与 ``escape`` 共用 ``fine.csv`` 的低血段，只按「击杀发生的时间、
  击杀的是不是敌方英雄」判；不看伤害来源/斩杀线，残血双杀会同时命中 ``multi_kill``
  （重叠时取分高者）；
* ``rescue`` 只认 ``DOTA_COMBATLOG_HEAL``（救人类 modifier 白名单待补）；
* 阈值都是启发式初版，按样片再调。
"""

from __future__ import annotations

import bisect
import json
import os
from collections import defaultdict
from typing import Any

TICK_HZ = 30.0

DEFAULT_LIMITS: dict[str, Any] = {
    "max_total_seconds": 150.0,
    "max_clip_seconds": 25.0,
    "max_clips": 12,
}

#: 每类最多入选几段（防一水同款）；``focus_kill`` 不设限。
KIND_QUOTA: dict[str, int] = {
    "teamfight": 3, "multi_kill": 2, "escape": 2, "clutch_kill": 2, "rescue": 2,
    "focus_kill": 99,
}

KIND_BASE: dict[str, float] = {
    "focus_kill": 1.8, "multi_kill": 2.5, "teamfight": 2.0,
    "escape": 2.6, "clutch_kill": 3.0, "rescue": 2.8,
}

MULTI_NAMES: dict[int, str] = {2: "双杀", 3: "三杀", 4: "四杀", 5: "五杀"}

#: 逃生 / 残血反杀：濒死血线、追兵距离阈值、判定窗口（秒）与「脱险」标准。
ESCAPE_HP_RATIO = 0.15
ESCAPE_RECOVER_RATIO = 0.45
ESCAPE_SAFE_DIST = 1500.0
ESCAPE_CHASE_DIST = 1200.0
ESCAPE_WINDOW = 6.0

#: 残血反杀：低血段之后多少秒内拿到击杀还算「这波反杀」。
CLUTCH_WINDOW = 6.0

#: 击杀镜头窗口：从「击杀者 ↔ 被杀者」的交手伤害事件回溯（不再固定前几秒）。
KILL_GAP = 3.0            # 相邻两次交手伤害间隔超过它 → 算另一波，停止回溯
KILL_LOOKBACK_MAX = 12.0  # 最多回溯到击杀前这么久
KILL_FALLBACK_LEAD = 3.0  # 完全找不到交手伤害时的兜底前情
KILL_MIN_LEAD = 2.5       # 窗口前端至少留这么久前情
KILL_PAD = 0.8            # 交手第一下伤害之前再留一点
KILL_TAIL = 1.5           # 击杀后留这么久的收尾

#: 团战里「胜率拐点」标签的最低 |Δ胜率|（百分点）。
SWING_LABEL_MIN = 5.0


# ------------------------------------------------------------------ 小工具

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


def canon_npc(name: Any) -> str:
    """英雄名归一：``npc_dota_hero_xxx``（小写无下划线分隔）。"""
    raw = str(name or "").strip()
    for prefix in ("npc_dota_hero_", "CDOTA_Unit_Hero_"):
        if raw.startswith(prefix):
            raw = raw[len(prefix):]
            break
    return "npc_dota_hero_" + "".join(ch for ch in raw.lower() if ch.isalnum())


def _short_hero(npc: str) -> str:
    return npc[len("npc_dota_hero_"):] if npc.startswith("npc_dota_hero_") else npc


def _pid_of_slot(slot: Any) -> int | None:
    """OpenDota 的 ``player_slot``（0-4 / 128-132）→ gem 的 pid（0-9）。"""
    value = _as_int(slot)
    if value is None:
        return None
    if 0 <= value <= 4:
        return value
    if 128 <= value <= 132:
        return 5 + (value - 128)
    return None


def _fmt_clock(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s // 60}:{s % 60:02d}"


# ------------------------------------------------------------------ 读产物

def _read_json(path: str) -> Any:
    try:
        if path and os.path.isfile(path):
            with open(path, encoding="utf-8") as fh:
                return json.load(fh)
    except (OSError, ValueError):
        return None
    return None


def _read_combat(path: str) -> list[dict]:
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
            except ValueError:
                continue
    rows.sort(key=lambda e: _as_float(e.get("t")) or 0.0)
    return rows


def _read_fine(path: str) -> dict[str, dict[float, tuple[float, float, float, float]]]:
    """``fine.csv`` → ``{npc: {t: (hp, maxhp, x, y)}}``（只留活着且 hp>0 的行）。

    同一时刻同一英雄可能同时有本体与幻象（``alive=1`` 且满血），这里沿用
    ``dota_fight_html.read_fine`` 的判据：同一 t 多条候选取「与上一帧位置最近」的那条
    （首帧取 hp 最大的）。
    """
    if not path or not os.path.isfile(path):
        return {}
    cand: dict[str, dict[float, list[tuple[float, float, float, float]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            parts = line.rstrip("\n").split(",")
            if len(parts) < 12:
                continue
            try:
                t = float(parts[0])
                hp = float(parts[4])
                maxhp = float(parts[5])
                alive = int(parts[9])
                x = float(parts[10])
                y = float(parts[11])
            except ValueError:
                continue
            if alive != 1 or hp <= 0:
                continue
            npc = canon_npc(parts[3])
            cand[npc][round(t, 2)].append((hp, maxhp, x, y))
    series: dict[str, dict[float, tuple[float, float, float, float]]] = {}
    for npc, by_t in cand.items():
        seq: dict[float, tuple[float, float, float, float]] = {}
        last: tuple[float, float] | None = None
        for t in sorted(by_t):
            rows = by_t[t]
            if len(rows) == 1 or last is None:
                pick = max(rows, key=lambda r: r[0]) if last is None else rows[0]
            else:
                pick = min(
                    rows,
                    key=lambda r: ((r[2] - last[0]) ** 2 + (r[3] - last[1]) ** 2) ** 0.5,
                )
            seq[t] = pick
            last = (pick[2], pick[3])
        series[npc] = seq
    return series


def _read_hp(path: str) -> dict[str, list[tuple[float, float, float]]]:
    """``hp.csv``（约 2.1 秒一档）→ ``{npc: [(t, hp, maxhp), ...]}``（按 t 升序）。

    不做「本体/幻象」分家：这里只拿来取 maxHp 与粗略的低血判定，取「该 npc 见过的
    最大 maxhp」与「同一 t 里 hp 最大的那条」足够。
    """
    if not path or not os.path.isfile(path):
        return {}
    grouped: dict[str, dict[float, tuple[float, float]]] = defaultdict(dict)
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            parts = line.strip().split(",")
            if len(parts) < 11:
                continue
            try:
                t = float(parts[0])
                hp = float(parts[3])
                maxhp = float(parts[4])
            except ValueError:
                continue
            npc = canon_npc(parts[2])
            prev = grouped[npc].get(round(t, 2))
            if prev is None or hp > prev[0]:
                grouped[npc][round(t, 2)] = (hp, maxhp)
    out: dict[str, list[tuple[float, float, float]]] = {}
    for npc, by_t in grouped.items():
        best_max = max(v[1] for v in by_t.values())
        out[npc] = [(t, by_t[t][0], max(best_max, by_t[t][1])) for t in sorted(by_t)]
    return out


def _win_deltas(workdir: str, match: dict, n_fights: int) -> dict[int, dict]:
    """``winchance.json`` → ``{团战序号(1 起): {before, after, delta}}``。

    复用 ``dota_replay.align_curve``（与「胜负走势」同一口径：团前胜率为 ``start``
    时刻、团后为 ``end + 15s``）。拿不到曲线或对不上时返回 ``{}``（**不估算**）。
    """
    path = os.path.join(workdir, "winchance.json")
    raw = _read_json(path)
    if not isinstance(raw, dict):
        return {}
    curve = raw.get("curve") if isinstance(raw.get("curve"), dict) else raw
    if not curve.get("chance") and not curve.get("series"):
        return {}
    try:
        try:
            from . import dota_replay  # type: ignore
        except ImportError:
            import dota_replay  # type: ignore
        aligned = dota_replay.align_curve(curve, match)
    except Exception:  # noqa: BLE001 - 曲线是加分项，失败就不加分
        return {}
    if not getattr(aligned, "ok", False):
        return {}
    out: dict[int, dict] = {}
    for f in aligned.fights:
        if 1 <= f.index <= max(n_fights, 0):
            out[f.index] = {
                "before": round(f.before, 1),
                "after": round(f.after, 1),
                "delta": round(f.delta, 1),
            }
    return out


# ------------------------------------------------------------------ 玩家索引

def _players_index(match: dict, heroes: dict | None) -> tuple[dict[int, dict], dict[str, int]]:
    """``{pid: {npc, cn, team, hero_id, ...}}`` 与 ``{npc: pid}``。"""
    heroes = heroes or {}
    info: dict[int, dict] = {}
    npc_to_pid: dict[str, int] = {}
    for player in match.get("players") or []:
        if not isinstance(player, dict):
            continue
        slot = player.get("player_slot")
        pid = _pid_of_slot(slot)
        if pid is None:
            continue
        hid = _as_int(player.get("hero_id"))
        h: Any = None
        if hid is not None:
            h = heroes.get(hid)
            if h is None:
                h = heroes.get(str(hid))
        h = h if isinstance(h, dict) else {}
        npc = canon_npc(h.get("name") or "")
        cn = str(h.get("localized_name") or "").strip() or _short_hero(npc)
        info[pid] = {
            "pid": pid, "hero_id": hid, "npc": npc, "cn": cn,
            "slot": _as_int(slot) or 0, "team": 2 if (_as_int(slot) or 0) < 128 else 3,
        }
        if npc:
            npc_to_pid[npc] = pid
    return info, npc_to_pid


# ------------------------------------------------------------------ 焦点玩家

def _pick_focus(match: dict, pid_info: dict[int, dict], kills: dict[int, int],
                deaths: dict[int, int]) -> tuple[list[int], str]:
    """没有显式焦点时的兜底：MVP（击杀优先，其次少死）→ ``(pids, "mvp")``。"""
    if not pid_info:
        return [], "none"
    best = max(
        pid_info,
        key=lambda p: (kills.get(p, 0), -deaths.get(p, 0), -p),
    )
    return [best], "mvp"


# ------------------------------------------------------------------ 候选构建

def collect_candidates(
    match: dict,
    workdir: str,
    heroes: dict | None,
    *,
    focus_pids: list[int] | None = None,
    include: tuple[str, ...] | None = None,
) -> tuple[list[dict], dict]:
    """生成五类高光候选（未去重、未截断）。

    Returns:
        ``(candidates, ctx)``；``ctx`` 里带 ``focus``（pids / source）与
        ``warnings``（缺什么数据导致哪类被跳过）。
    """
    include = tuple(include or ("focus_kill", "multi_kill", "teamfight",
                                "escape", "clutch_kill", "rescue"))
    warnings: list[str] = []
    pid_info, npc_to_pid = _players_index(match, heroes)
    if len(pid_info) != 10:
        return [], {"focus": {"pids": [], "source": "none"}, "warnings": ["英雄映射不全（需要 10 人 heroes）"]}

    workdir = workdir or ""
    combat = _read_combat(os.path.join(workdir, "combat.jsonl"))
    fine = _read_fine(os.path.join(workdir, "fine.csv"))
    hp_series = _read_hp(os.path.join(workdir, "hp.csv"))
    meta = _read_json(os.path.join(workdir, "meta.json")) or {}
    clock = meta.get("clock") if isinstance(meta, dict) else None
    clock = clock if isinstance(clock, dict) else {}
    start_offset = (
        _as_float(clock.get("start_offset"))
        or _as_float(clock.get("game_start_time_s"))
        or 0.0
    )

    def cn_of(pid: int | None) -> str:
        return pid_info[pid]["cn"] if pid is not None and pid in pid_info else ""

    def team_of(pid: int | None) -> int:
        return pid_info[pid]["team"] if pid is not None and pid in pid_info else 0

    # ---- 死亡 / 击杀事件 ----
    deaths: list[dict] = []
    kills: dict[int, int] = defaultdict(int)
    deaths_of: dict[int, int] = defaultdict(int)
    deaths_by_npc: dict[str, list[float]] = defaultdict(list)
    for e in combat:
        if str(e.get("type") or "") != "DOTA_COMBATLOG_DEATH" or e.get("wl"):
            continue
        t = _as_float(e.get("t"))
        if t is None:
            continue
        atk = canon_npc(e.get("atk"))
        tgt = canon_npc(e.get("tgt"))
        ap = npc_to_pid.get(atk)
        tp = npc_to_pid.get(tgt)
        if tp is None:
            continue
        deaths.append({"t": t, "atk": ap, "tgt": tp, "atk_npc": atk, "tgt_npc": tgt})
        deaths_by_npc[tgt].append(t)
        if ap is not None and ap != tp:
            kills[ap] += 1
        deaths_of[tp] += 1
    for npc in deaths_by_npc:
        deaths_by_npc[npc].sort()

    # ---- 伤害事件（只要英雄打英雄）与治疗 ----
    dmg_on: dict[str, list[tuple[float, int | None, int, float]]] = defaultdict(list)
    heals: list[dict] = []
    for e in combat:
        kind = str(e.get("type") or "")
        t = _as_float(e.get("t"))
        if t is None:
            continue
        if kind == "DOTA_COMBATLOG_DAMAGE":
            atk = canon_npc(e.get("atk"))
            tgt = canon_npc(e.get("tgt"))
            ap = npc_to_pid.get(atk)
            if ap is None or tgt not in npc_to_pid:
                continue
            val = _as_float(e.get("val")) or 0.0
            if val > 0:
                dmg_on[tgt].append((t, ap, team_of(ap), val))
        elif kind == "DOTA_COMBATLOG_HEAL":
            atk = canon_npc(e.get("atk"))
            tgt = canon_npc(e.get("tgt"))
            ap = npc_to_pid.get(atk)
            tp = npc_to_pid.get(tgt)
            if ap is None or tp is None or ap == tp:
                continue
            heals.append({"t": t, "by": ap, "to": tp, "val": _as_float(e.get("val")) or 0.0})
    for npc in dmg_on:
        dmg_on[npc].sort(key=lambda r: r[0])

    def dmg_between(npc: str, a: float, b: float, enemy_of_team: int) -> list[tuple[float, int, float]]:
        rows = dmg_on.get(npc) or []
        lo = bisect.bisect_left(rows, (a,))
        out = []
        for r in rows[lo:]:
            if r[0] > b:
                break
            if r[2] != enemy_of_team:
                out.append((r[0], r[1], r[3]))
        return out

    def death_between(npc: str, a: float, b: float) -> float | None:
        for dt in deaths_by_npc.get(npc, ()):  # 已升序
            if dt > a:
                return dt if dt <= b else None
        return None

    # ---- 血量 / maxHp 查询 ----
    fine_ts: dict[str, list[float]] = {npc: sorted(seq) for npc, seq in fine.items()}
    hp_ts: dict[str, list[float]] = {npc: [r[0] for r in rows] for npc, rows in hp_series.items()}

    def maxhp_at(npc: str, t: float) -> float | None:
        seq = fine.get(npc)
        if seq:
            ts = fine_ts[npc]
            i = bisect.bisect_right(ts, t + 0.25) - 1
            for j in (i, i - 1):
                if 0 <= j < len(ts) and abs(ts[j] - t) <= 0.3:
                    return seq[ts[j]][1]
        rows = hp_series.get(npc)
        if rows:
            ts = hp_ts[npc]
            i = bisect.bisect_right(ts, t + 2.2) - 1
            if i >= 0 and abs(ts[i] - t) <= 5.0:
                return rows[i][2]
        return None

    def hp_ratio_at(npc: str, t: float) -> float | None:
        seq = fine.get(npc)
        if seq:
            ts = fine_ts[npc]
            i = bisect.bisect_right(ts, t + 0.25) - 1
            if i >= 0 and abs(ts[i] - t) <= 0.3:
                hp, mx = seq[ts[i]][0], seq[ts[i]][1]
                if mx > 0:
                    return hp / mx
        rows = hp_series.get(npc)
        if rows:
            ts = hp_ts[npc]
            i = bisect.bisect_right(ts, t + 2.2) - 1
            if i >= 0 and abs(ts[i] - t) <= 5.0 and rows[i][2] > 0:
                return rows[i][1] / rows[i][2]
        return None

    def pos_near(npc: str, t: float, tol: float = 0.25) -> tuple[float, float] | None:
        seq = fine.get(npc)
        if not seq:
            return None
        ts = fine_ts[npc]
        i = bisect.bisect_right(ts, t + tol) - 1
        if i >= 0 and abs(ts[i] - t) <= tol:
            return seq[ts[i]][2], seq[ts[i]][3]
        return None

    # ---- 焦点 ----
    if focus_pids:
        focus = [p for p in (list(focus_pids) or []) if p in pid_info]
        focus_source = "explicit"
    else:
        focus, focus_source = _pick_focus(match, pid_info, kills, deaths_of)
    focus_set = set(focus)

    def focus_bonus(lead_pid: int | None, window: tuple[float, float]) -> float:
        if not focus_set:
            return 0.0
        if lead_pid is not None and lead_pid in focus_set:
            return 1.0
        # 主角不是焦点，但焦点在该片段窗口里出现（参战/被控/被救）
        for d in deaths:
            if window[0] <= d["t"] <= window[1] and (d["atk"] in focus_set or d["tgt"] in focus_set):
                return 0.5
        return 0.0

    cands: list[dict] = []

    def add(kind: str, t0: float, t1: float, score: float, camera_pid: int,
            camera_mode: int, label: str, narration: str, caption: str,
            why: dict) -> None:
        cands.append({
            "kind": kind, "t0": float(t0), "t1": float(t1),
            "score": float(score),
            "camera": {"pid": int(camera_pid), "mode": int(camera_mode)},
            "label": label, "narration": narration, "caption": caption, "why": why,
        })

    def clk(t: float) -> str:
        return _fmt_clock(t - start_offset)

    def meet_damage_ts(ap: int | None, tp: int | None) -> list[float]:
        """击杀者与被杀者互相造成的英雄伤害时间（升序）。"""
        if ap is None or tp is None:
            return []
        a_npc, b_npc = pid_info[ap]["npc"], pid_info[tp]["npc"]
        out = [t for t, p, _team, _v in dmg_on.get(b_npc, ()) if p == ap]
        out += [t for t, p, _team, _v in dmg_on.get(a_npc, ()) if p == tp]
        out.sort()
        return out

    def kill_window(d: dict) -> tuple[float, float]:
        """一次击杀的镜头窗口：从双方这波交手的第一下伤害起，到击杀后 ``KILL_TAIL`` 秒。

        从击杀时刻向前沿「击杀者 ↔ 被杀者」的伤害事件回溯（相邻间隔超过
        ``KILL_GAP`` 视为另一波，最长回 ``KILL_LOOKBACK_MAX`` 秒）；没有任何交手
        伤害时退回 ``tk - KILL_FALLBACK_LEAD``；窗口前端至少留 ``KILL_MIN_LEAD`` 秒。
        """
        tk = d["t"]
        t0 = tk - KILL_FALLBACK_LEAD
        first: float | None = None
        ref = tk
        for t in reversed(meet_damage_ts(d.get("atk"), d.get("tgt"))):
            if t > tk + 0.05:
                continue
            if ref - t > KILL_GAP or tk - t > KILL_LOOKBACK_MAX:
                break
            first = t
            ref = t
        if first is not None:
            t0 = max(first - KILL_PAD, tk - KILL_LOOKBACK_MAX)
        t0 = min(t0, tk - KILL_MIN_LEAD)
        return t0, tk + KILL_TAIL

    # ================= 1. focus_kill =================
    if "focus_kill" in include:
        for d in deaths:
            if d["atk"] is None or d["atk"] not in focus_set or d["atk"] == d["tgt"]:
                continue
            if team_of(d["atk"]) == team_of(d["tgt"]):
                continue
            t = d["t"]
            t0, t1 = kill_window(d)
            k, v = cn_of(d["atk"]), cn_of(d["tgt"])
            sc = KIND_BASE["focus_kill"] + 1.0
            add("focus_kill", t0, t1, sc, d["atk"], 3,
                f"{clk(t)} {k} 击杀 {v}",
                f"{clk(t)}，{k}击杀了{v}。",
                f"{clk(t)} {k} 击杀 {v}",
                {"killer_hero": k, "victim_hero": v, "engage_s": round(t - t0, 1)})

    # ================= 2. multi_kill =================
    if "multi_kill" in include:
        for e in combat:
            if str(e.get("type") or "") != "DOTA_COMBATLOG_MULTIKILL":
                continue
            atk = canon_npc(e.get("atk"))
            ap = npc_to_pid.get(atk)
            val = _as_int(e.get("val"))
            t = _as_float(e.get("t"))
            if ap is None or val is None or val < 2 or t is None:
                continue
            # 向前回溯该击杀者 ≤10 秒内的击杀，凑够 val 个
            seq = [d["t"] for d in deaths if d["atk"] == ap and d["t"] <= t + 0.5 and d["tgt"] != ap]
            seq.sort()
            pick: list[float] = []
            last = t + 0.5
            for tt in reversed(seq):
                if not pick:
                    if abs(tt - t) <= 1.5:
                        pick.append(tt)
                        last = tt
                    continue
                if last - tt <= 10.0 and len(pick) < val:
                    pick.append(tt)
                    last = tt
                else:
                    break
            t_first = min(pick) if pick else t
            first_d = next((d for d in deaths if d["atk"] == ap and d["t"] == t_first), None)
            t0 = kill_window(first_d)[0] if first_d is not None else t_first - 3.0
            t1 = t + KILL_TAIL
            name = MULTI_NAMES.get(val, f"{val} 杀")
            cn = cn_of(ap)
            victims = [cn_of(d["tgt"]) for d in deaths if d["atk"] == ap and t_first - 0.1 <= d["t"] <= t + 0.5]
            fb = focus_bonus(ap, (t0, t1))
            sc = KIND_BASE["multi_kill"] + 0.7 * val + fb
            add("multi_kill", t0, t1, sc, ap, 3,
                f"{clk(t)} {cn} {name}",
                f"{clk(t)}，{cn}拿下一波{name}。",
                f"{clk(t)} {cn} {name}",
                {"killer_hero": cn, "val": int(val), "victims": victims})

    # ================= 3. teamfight =================
    fights = [f for f in (match.get("teamfights") or []) if isinstance(f, dict)]
    win_map = _win_deltas(workdir, match, len(fights)) if fights else {}
    if "teamfight" in include and fights:
        abs_deltas = {i: abs(w["delta"]) for i, w in win_map.items()}
        biggest_idx = max(abs_deltas, key=lambda i: abs_deltas[i]) if abs_deltas else None
        if biggest_idx is not None and abs_deltas[biggest_idx] < SWING_LABEL_MIN:
            biggest_idx = None
        hid_to_cn = {pid_info[p]["hero_id"]: pid_info[p]["cn"] for p in pid_info}
        hid_to_pid = {pid_info[p]["hero_id"]: p for p in pid_info}
        for idx, f in enumerate(fights, start=1):
            start = _as_float(f.get("start"))
            end = _as_float(f.get("end"))
            if start is None or end is None:
                continue
            ts, te = start + start_offset, end + start_offset
            if te < ts:
                ts, te = te, ts
            rows = f.get("players") or []
            row = [r if isinstance(r, dict) else {} for r in rows[:10]]
            while len(row) < 10:
                row.append({})
            deaths_n = _as_int(f.get("deaths")) or 0
            rad_dead = sum(_as_int(row[i].get("deaths")) or 0 for i in range(5))
            dire_dead = sum(_as_int(row[i].get("deaths")) or 0 for i in range(5, 10))
            if not deaths_n:
                deaths_n = rad_dead + dire_dead
            if not deaths_n:
                continue
            # 焦点参与情况
            fk_base = 0
            fk_pid = None
            f_died = False
            f_involved = False
            for fp in focus:
                fk = sum(_as_int(v) or 0 for v in (row[fp].get("killed") or {}).values())
                fd = _as_int(row[fp].get("deaths")) or 0
                if fk > fk_base:
                    fk_base, fk_pid = fk, fp
                f_died = f_died or fd > 0
                f_involved = f_involved or fk > 0 or fd > 0
            ev_list = f.get("_events") or []
            if focus and not f_involved:
                for ev in ev_list:
                    if not isinstance(ev, dict):
                        continue
                    kh, vh = ev.get("killer_hero"), ev.get("victim_hero")
                    for fp in focus:
                        if hid_to_cn.get(kh) and pid_info[fp]["hero_id"] in (kh, vh):
                            f_involved = True
            # 胜方
            if rad_dead < dire_dead:
                winner_team = 2
            elif dire_dead < rad_dead:
                winner_team = 3
            else:
                winner_team = 0
            focus_team = team_of(focus[0]) if focus else 0
            win_focus = bool(winner_team and focus_team and winner_team == focus_team)
            # 谁死得多的一方「被团灭」叙述：取死得多的一方
            dead_team = 2 if rad_dead > dire_dead else (3 if dire_dead > rad_dead else 0)
            dead_h = []
            for ev in ev_list:
                if not isinstance(ev, dict):
                    continue
                vid_pid = hid_to_pid.get(ev.get("victim_hero"))
                if dead_team and vid_pid is not None and team_of(vid_pid) != dead_team:
                    continue
                nm = hid_to_cn.get(ev.get("victim_hero"))
                if nm and nm not in dead_h:
                    dead_h.append(nm)
            wd = win_map.get(idx) or {}
            delta = wd.get("delta")
            dur = te - ts
            sc = (
                KIND_BASE["teamfight"]
                + 0.5 * min(deaths_n, 6)
                + 0.8 * fk_base
                + (0.6 if win_focus else 0.0)
                + 0.4 * min(dur, 20)
                + (0.25 * min(abs(delta), 30.0) if delta is not None else 0.0)
                + (1.0 if f_involved else 0.0)
            )
            t0, t1 = ts - 4.0, te + 1.5
            if t1 - t0 < 8.0:
                t0 = t1 - 8.0
            if t1 - t0 > 25.0:
                t1 = t0 + 25.0  # 超长保留开头（先手/开团在开头）
            # 镜头
            if f_involved and focus:
                cam_pid, cam_mode = focus[0], 3
            else:
                cam_pid = max(range(10), key=lambda i: sum(
                    _as_int(v) or 0 for v in (row[i].get("killed") or {}).values()))
                cam_mode = 2
            side_txt = {2: "天辉", 3: "夜魇"}.get(dead_team, "")
            if dead_team and rad_dead != dire_dead:
                win_txt = f"{side_txt} {max(rad_dead, dire_dead)} 换 {min(rad_dead, dire_dead)}"
            else:
                win_txt = f"{deaths_n} 人阵亡"
            label = f"{clk(ts)} 团战 · {win_txt}"
            why: dict[str, Any] = {"deaths": int(deaths_n), "radiant_dead": rad_dead,
                                   "dire_dead": dire_dead, "focus_kills": int(fk_base),
                                   "focus_died": bool(f_died), "dead_heroes": dead_h}
            if delta is not None:
                why.update({"win_before": wd.get("before"), "win_after": wd.get("after"),
                            "win_delta": delta})
                if idx == biggest_idx:
                    label = f"胜率最大拐点 · {label}"
                    why["biggest_swing"] = True
            # 解说（只用 why 里的事实）
            bits: list[str] = []
            if idx == biggest_idx and delta is not None:
                sgn = f"跌到 {round(wd.get('after', 0))}%" if delta < 0 else f"涨到 {round(wd.get('after', 0))}%"
                bits.append(f"这波是全场胜率的最大拐点：{win_txt}，胜率从 {round(wd.get('before', 0))}% {sgn}")
                if dead_h:
                    bits.append("，{}阵亡".format("、".join(dead_h[:5])))
                bits.append("。")
            elif dead_h:
                bits.append(f"{clk(ts)} 这波团 {win_txt}")
                bits.append("，{}阵亡".format("、".join(dead_h[:5])))
                if fk_base and fk_pid is not None:
                    bits.append(f"，{cn_of(fk_pid)} {fk_base} 杀")
                bits.append("。")
            else:
                bits.append(f"{clk(ts)} 这波团 {win_txt}。")
            narration = "".join(bits)
            caption = label
            add("teamfight", t0, t1, sc, cam_pid, cam_mode, label, narration, caption, why)

    # ================= 4. escape / clutch_kill（需要 fine） =================
    if "escape" in include or "clutch_kill" in include:
        if not fine:
            for _kind in ("escape", "clutch_kill"):
                if _kind in include:
                    warnings.append(f"{_kind} 跳过：没有 fine.csv（0.1 秒粒度）")
        else:
            for npc, seq in fine.items():
                pid = npc_to_pid.get(npc)
                if pid is None or not seq:
                    continue
                team = team_of(pid)
                enemies = [n for n, p in npc_to_pid.items()
                           if p != pid and team_of(p) != team and n in fine]
                if not enemies:
                    continue
                ts = fine_ts[npc]
                # 该玩家击杀敌方英雄的事件（时间升序）
                kill_ts = [d["t"] for d in deaths
                           if d["atk"] == pid and d["tgt"] != pid and team_of(d["tgt"]) != team]
                # 连续濒死段
                runs: list[list[float]] = []
                run: list[float] = []
                for tt in ts:
                    hp, mx = seq[tt][0], seq[tt][1]
                    low = mx > 0 and hp / mx <= ESCAPE_HP_RATIO
                    if low:
                        if run and tt - run[-1] > 0.6:
                            runs.append(run)
                            run = []
                        run.append(tt)
                    elif run:
                        runs.append(run)
                        run = []
                if run:
                    runs.append(run)
                for r in runs:
                    t_low = min(r, key=lambda x: (seq[x][0] / max(1.0, seq[x][1]), x))
                    low_hp, low_mx = seq[t_low][0], seq[t_low][1]
                    low_ratio = low_hp / max(1.0, low_mx)
                    # 前提：最低点前 3 秒内挨过敌方英雄伤害
                    pre = dmg_between(npc, t_low - 3.0, t_low + 0.05, team)
                    if not pre:
                        continue
                    # 6 秒内自己死了 → 既不算逃生也不算反杀
                    td = death_between(npc, t_low, t_low + ESCAPE_WINDOW)
                    if td is not None:
                        continue
                    cn = cn_of(pid)
                    pct = round(low_ratio * 100, 1)
                    # 追兵数（t_low 时 1200 内的敌人数）
                    chasers = 0
                    lp = seq[t_low][2], seq[t_low][3]
                    for en in enemies:
                        ep = pos_near(en, t_low)
                        if ep is not None and ((ep[0] - lp[0]) ** 2 + (ep[1] - lp[1]) ** 2) ** 0.5 <= ESCAPE_CHASE_DIST:
                            chasers += 1
                    chase_s = min(3.0, max(0.0, t_low - pre[0][0]))
                    fb = 1.0 if pid in focus_set else 0.0

                    # ---- 残血反杀：低血段（起）→ 之后 CLUTCH_WINDOW 秒内拿到英雄击杀 ----
                    hits: list[float] = []
                    if kill_ts:
                        k_lo = bisect.bisect_left(kill_ts, r[0])
                        hits = [tk for tk in kill_ts[k_lo:] if r[0] <= tk <= t_low + CLUTCH_WINDOW]
                    if hits:
                        if "clutch_kill" in include:
                            tk = hits[0]
                            victims: list[str] = []
                            for d in deaths:
                                if (d["atk"] == pid and d["tgt"] != pid
                                        and team_of(d["tgt"]) != team
                                        and tk - 0.1 <= d["t"] <= hits[-1] + 0.5):
                                    v = cn_of(d["tgt"])
                                    if v and v not in victims:
                                        victims.append(v)
                            t0 = t_low - 2.5
                            t1 = max(hits[-1] + 1.5, t_low + 2.5)
                            if t1 - t0 < 6.0:
                                t0 = t1 - 6.0
                            if t1 - t0 > 15.0:
                                t0 = t1 - 15.0
                            sc = (KIND_BASE["clutch_kill"]
                                  + 0.8 * (1.0 - low_ratio / ESCAPE_HP_RATIO)
                                  + 0.5 * chase_s
                                  + 0.3 * max(0, len(victims) - 1)
                                  + fb)
                            v_txt = "、".join(victims) if victims else "对手"
                            narr = f"{cn}只剩 {pct}% 血，回头反杀了{v_txt}。"
                            add("clutch_kill", t0, t1, sc, pid, 3,
                                f"{clk(t_low)} {cn} 残血反杀 · 残血 {pct}%", narr,
                                f"{clk(t_low)} {cn} 残血反杀",
                                {"hero": cn, "hp_low_pct": pct, "victims": victims,
                                 "kill_delay_s": round(tk - t_low, 1), "chasers": chasers})
                        # 反杀段不再落进「极限逃生」
                        continue
                    if "escape" not in include:
                        continue

                    # 找脱险时刻
                    t_esc: float | None = None
                    how = ""
                    for tt in ts:
                        if tt <= t_low:
                            continue
                        if tt > t_low + ESCAPE_WINDOW:
                            break
                        hp, mx, x, y = seq[tt]
                        if mx > 0 and hp / mx >= ESCAPE_RECOVER_RATIO:
                            t_esc, how = tt, "hp"
                            break
                        near: float | None = None
                        for en in enemies:
                            ep = pos_near(en, tt)
                            if ep is not None:
                                d = ((ep[0] - x) ** 2 + (ep[1] - y) ** 2) ** 0.5
                                near = d if near is None else min(near, d)
                        if near is not None and near >= ESCAPE_SAFE_DIST:
                            t_esc, how = tt, "dist"
                            break
                    if t_esc is None:
                        continue
                    t0, t1 = t_low - 2.5, t_esc + 1.0
                    if t1 - t0 < 6.0:
                        t0 = t1 - 6.0
                    if t1 - t0 > 15.0:
                        t0 = t1 - 15.0
                    sc = (KIND_BASE["escape"]
                          + 0.8 * (1.0 - low_ratio / ESCAPE_HP_RATIO)
                          + 0.5 * chase_s
                          + fb)
                    if chasers:
                        narr = f"{cn}只剩 {pct}% 血，硬是甩掉 {chasers} 个人的追杀。"
                    else:
                        narr = f"{cn}只剩 {pct}% 血，硬是从鬼门关爬了回来。"
                    add("escape", t0, t1, sc, pid, 3,
                        f"{clk(t_low)} {cn} 极限逃生 · 残血 {pct}%", narr,
                        f"{clk(t_low)} {cn} 极限逃生",
                        {"hero": cn, "hp_low_pct": pct, "chasers": chasers, "escaped_by": how})

    # ================= 5. rescue =================
    if "rescue" in include:
        for h in heals:
            t, by, to = h["t"], h["by"], h["to"]
            if team_of(by) != team_of(to):
                continue
            tgt_npc = pid_info[to]["npc"]
            mx = maxhp_at(tgt_npc, t)
            if not mx or mx <= 0:
                continue
            if h["val"] < 0.10 * mx:
                continue
            hurt = sum(v for _, _, v in dmg_between(tgt_npc, t - 3.0, t, team_of(to)))
            ratio = hp_ratio_at(tgt_npc, t)
            # 救人：治疗时血量确实低，或者 3 秒内挨过重伤害且血线不高
            cond = (ratio is not None and ratio <= 0.35) or (
                hurt >= 0.30 * mx and (ratio is None or ratio <= 0.50))
            if not cond:
                continue
            if death_between(tgt_npc, t, t + 5.0) is not None:
                continue
            sc = (KIND_BASE["rescue"]
                  + 0.4
                  + 0.6 * (1.0 - min(ratio if ratio is not None else 0.35, 0.35) / 0.35)
                  + (1.0 if by in focus_set else 0.0))
            b_cn, t_cn = cn_of(by), cn_of(to)
            pct = round(ratio * 100) if ratio is not None else None
            if pct is not None and pct <= 35:
                narr = f"{clk(t)}，{b_cn}把只剩 {pct}% 血的{t_cn}救了回来。"
            else:
                narr = f"{clk(t)}，{b_cn}把被集火的{t_cn}救了回来。"
            why = {"by_hero": b_cn, "target_hero": t_cn, "heal": round(h["val"])}
            if pct is not None:
                why["target_hp_pct"] = int(pct)
            add("rescue", t - 2.0, t + 2.5, sc, by, 3,
                f"{clk(t)} {b_cn} 救人 · {t_cn}", narr,
                f"{clk(t)} {b_cn} 救人", why)

    ctx = {
        "focus": {"pids": focus, "source": focus_source},
        "warnings": warnings,
        "start_offset": start_offset,
        "clock": clock,
    }
    return cands, ctx


# ------------------------------------------------------------------ 去重 / 配额 / 预算

def _overlap(a: dict, b: dict) -> bool:
    return a["t0"] < b["t1"] and b["t0"] < a["t1"]


def select_clips(cands: list[dict], limits: dict | None = None) -> list[dict]:
    """按分数降序、带类型配额与总时长预算挑片段；返回按时间轴排好的列表。"""
    lim = dict(DEFAULT_LIMITS)
    for k, v in (limits or {}).items():
        if v is not None:
            lim[k] = v
    max_total = float(lim.get("max_total_seconds") or 0) or 150.0
    max_clip = float(lim.get("max_clip_seconds") or 0) or 25.0
    max_clips = int(lim.get("max_clips") or 0) or 12

    ordered = sorted(cands, key=lambda c: (-c["score"], c["t0"]))
    kept: list[dict] = []
    quota: dict[str, int] = defaultdict(int)
    total = 0.0
    for c in ordered:
        if len(kept) >= max_clips:
            break
        if quota[c["kind"]] >= KIND_QUOTA.get(c["kind"], 2):
            continue
        if any(_overlap(c, k) for k in kept):
            continue
        t0, t1 = float(c["t0"]), float(c["t1"])
        if t1 - t0 > max_clip:
            t1 = t0 + max_clip
        dur = t1 - t0
        if dur <= 0 or total + dur > max_total + 1e-6:
            continue
        item = dict(c)
        item["t0"], item["t1"] = round(t0, 2), round(t1, 2)
        kept.append(item)
        quota[c["kind"]] += 1
        total += dur
    kept.sort(key=lambda c: c["t0"])
    for i, c in enumerate(kept, start=1):
        c["id"] = f"h{i:02d}"
        c["net_tick0"] = int(round(c["t0"] * TICK_HZ))
        c["net_tick1"] = int(round(c["t1"] * TICK_HZ))
        c["score"] = round(c["score"], 2)
    # 字段顺序：id 在最前
    ordered_keys = ("id", "kind", "label", "t0", "t1", "net_tick0", "net_tick1",
                    "camera", "score", "why", "narration", "caption")
    return [{k: c[k] for k in ordered_keys if k in c} for c in kept]


# ------------------------------------------------------------------ 入口

def build_task(
    match: dict,
    workdir: str,
    heroes: dict | None,
    *,
    focus_pids: list[int] | None = None,
    limits: dict | None = None,
    video: dict | None = None,
    dem_url: str = "",
    dem_bytes: int = 0,
    dem_name: str = "",
    match_id: int | None = None,
    include: tuple[str, ...] | None = None,
    extra: dict | None = None,
) -> dict:
    """生成 ``task.json`` dict。

    Args:
        match: OpenDota 结构的 match（``players`` / ``teamfights`` / ``duration``）。
        workdir: ``replays/<match_id>/`` 产物目录。
        heroes: ``{hero_id: {name, localized_name}}``（``localized_name`` 最好是中文）。
        focus_pids: 0-9 的 pid 列表；空则 MVP 兜底。
        limits: 覆盖默认额度（``max_total_seconds`` / ``max_clip_seconds`` / ``max_clips``）。
        video: ``{width, height, fps}``。
        dem_url / dem_bytes / dem_name: 回放地址（OpenDota 的 ``replay_url``）与大小。
        match_id: 缺省从 ``match["match_id"]`` 取。
    """
    cands, ctx = collect_candidates(match, workdir, heroes, focus_pids=focus_pids, include=include)
    clips = select_clips(cands, limits)
    lim = dict(DEFAULT_LIMITS)
    for k, v in (limits or {}).items():
        if v is not None:
            lim[k] = v
    vid = {"width": 1920, "height": 1080, "fps": 60}
    vid.update({k: v for k, v in (video or {}).items() if v is not None})
    clock = ctx.get("clock") or {}
    mid = match_id if match_id is not None else _as_int(match.get("match_id")) or 0
    if not dem_name and mid:
        dem_name = f"{mid}.dem"
    task: dict[str, Any] = {
        "version": 1,
        "match_id": mid,
        "dem": {"name": dem_name, "url": dem_url or "", "bytes": int(dem_bytes or 0)},
        "clock": {
            "net_tick_offset": _as_int(clock.get("net_tick_offset")) or 0,
            "start_offset": round(float(ctx.get("start_offset") or 0.0), 2),
            "ticks_per_second": int(TICK_HZ),
        },
        "video": vid,
        "limits": {
            "max_total_seconds": float(lim["max_total_seconds"]),
            "max_clip_seconds": float(lim["max_clip_seconds"]),
            "max_clips": int(lim["max_clips"]),
        },
        "focus": ctx["focus"],
        "clips": clips,
        "warnings": list(ctx.get("warnings") or []),
    }
    if extra:
        task.update(extra)
    return task


def write_task(path: str, task: dict) -> str:
    """把 task 写成 JSON 文件（UTF-8，缩进 2），返回路径。"""
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(task, fh, ensure_ascii=False, indent=2)
    return path
