"""接线自检：导出器九产物 -> 分析层解析 -> 关键指标。

不属于插件发布内容，验证完可删。

    python tools/dota-tracks/selfcheck.py [demo] [临时目录]

两个层次都测：

1. **插件实际路径** ``run_tracks`` —— 只出 ``fine.csv``，喂 ``read_fine``。
2. **全量路径** ``--out`` —— 九个产物一起出，量「导出端全量、分析端过滤」
   是否真的成立（hp.csv 里幻象多，``_read_hp`` 收完后每个英雄只剩一组）。
"""
import asyncio
import collections
import json
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

import dota_fight_html as H  # noqa: E402
import dota_replay  # noqa: E402
import dota_replay_parse as P  # noqa: E402

DEM = sys.argv[1] if len(sys.argv) > 1 else (
    "D:/document/workbuddy/2026-10-16-15-47-44/.workbuddy/replay-lab/demo/m.dem"
)
WORK = sys.argv[2] if len(sys.argv) > 2 else tempfile.mkdtemp(prefix="tracks_chk_")
STRIDE = 2


def check_fine(binary, out_csv):
    """插件路径：只出 fine.csv。"""
    asyncio.run(P.run_tracks(binary, DEM, out_csv, stride=STRIDE))
    print("fine.csv:", os.path.getsize(out_csv) // 1024, "KB")
    series, lvl = H.read_fine(out_csv)
    assert len(series) == 10, "read_fine 只认出 %d 个英雄" % len(series)
    xs = [v[3] for s in series.values() for v in s.values()]
    ys = [v[4] for s in series.values() for v in s.values()]
    print("  read_fine 英雄 %d | 等级 %s | 坐标 x=%.0f..%.0f y=%.0f..%.0f"
          % (len(series), dict(list(lvl.items())[:3]), min(xs), max(xs), min(ys), max(ys)))
    return series


def check_all(binary):
    """全量路径：九个产物，走插件真实调用的 run_tracks_all。"""
    asyncio.run(P.run_tracks_all(binary, DEM, WORK, stride=STRIDE))
    for name in ("fine.csv", "hp.csv", "ward.csv", "items.csv", "econ.csv",
                 "combat.jsonl", "visibility.csv", "meta.json", "lane.csv"):
        p = os.path.join(WORK, name)
        assert os.path.exists(p), "缺产物 %s" % name
        print("  %-14s %6d KB" % (name, os.path.getsize(p) // 1024))

    # hp.csv 是「全量」：本体与幻象各占一行。
    raw = collections.Counter()
    ticks = collections.defaultdict(set)
    with open(os.path.join(WORK, "hp.csv"), encoding="utf-8") as fh:
        for line in fh:
            p = line.split(",")
            if len(p) < 12:
                continue
            raw[p[2]] += 1
            ticks[round(float(p[0]), 1)].add(p[2])
    hp = P._read_hp(os.path.join(WORK, "hp.csv"))
    n_raw, n_kept = sum(raw.values()), sum(len(v) for v in hp.values())
    print("  hp.csv 原始 %d 行 -> _read_hp 后 %d 行（幻象收敛 %.0f%%）"
          % (n_raw, n_kept, 100 * (1 - n_kept / max(n_raw, 1))))

    assert len(hp) == 10, "_read_hp 只认出 %d 个英雄" % len(hp)
    # 每个英雄的采样点数应当一致（全局对齐采样的直接证据）
    counts = collections.Counter(len(v) for v in hp.values())
    assert max(counts) - min(counts) <= 1, "采样点不齐：%s" % dict(counts)
    # 每个时刻应当覆盖全部 10 个英雄（错相位采样会让它掉到 3~4）
    full = sum(1 for names in ticks.values() if len(names) >= 10)
    print("  采样时刻 %d 个，其中 %d 个覆盖全部英雄" % (len(ticks), full))
    assert full >= len(ticks) - 2, "多数时刻没能覆盖十人，采样相位没对齐"

    wards = P.read_wards(os.path.join(WORK, "ward.csv"), 0.0)
    combat = P._read_combat(os.path.join(WORK, "combat.jsonl"))
    print("  ward %d 条 | combat %d 条" % (len(wards), len(combat)))

    # 视野：事件流不是采样，检查「十人都有、状态只有两种」即可。
    # 没有任何事件说明掩码没取到 —— 那一段在数据块里会整段消失，必须显式报错。
    vis = P.read_visibility(os.path.join(WORK, "visibility.csv"))
    assert vis, "visibility.csv 没有可用事件（{t, hero, sees}），视野段会整段缺失"
    heroes = {v["npc"] for v in vis}
    assert len(heroes) == 10, "视野只覆盖 %d 个英雄" % len(heroes)
    seen = sum(1 for v in vis if v["sees"])
    print("  visibility %d 条事件，%d 个英雄，被看见 %d / 不在视野 %d"
          % (len(vis), len(heroes), seen, len(vis) - seen))

    # 装备：先不带句柄过滤统计原始规模，再按本体句柄过滤一遍。
    raw_items = P.read_items(os.path.join(WORK, "items.csv"))
    main = P.main_hero_handles(os.path.join(WORK, "hp.csv"))
    kept = P.read_items(os.path.join(WORK, "items.csv"), main)
    assert len(kept) == 10, "装备只认出 %d 个英雄" % len(kept)
    n_raw = sum(len(v) for v in raw_items.values())
    n_kept = sum(len(v) for v in kept.values())
    print("  items.csv 原始 %d 行 -> 剔幻象后 %d 行（收敛 %.0f%%）"
          % (n_raw, n_kept, 100 * (1 - n_kept / max(n_raw, 1))))
    empty = [k for k, v in kept.items() if not any(g for _, g in v)]
    assert not empty, "这些英雄全程没有一件装备，八成是列定位错了：%s" % empty

    check_econ()
    check_meta()
    return hp, combat, wards, vis, kept


def check_meta():
    """第二批产物：meta.json 与 lane.csv 的形状自检。"""
    with open(os.path.join(WORK, "meta.json"), encoding="utf-8") as fh:
        meta = json.load(fh)
    clock = meta.get("clock") or {}
    assert clock.get("start_offset") is not None, \
        "meta.json 缺 clock.start_offset（econ.game_t 会算错）"
    assert len(meta.get("players") or []) == 10, "meta.players 不是 10 人"
    assert all(p.get("actions_per_min") is not None for p in meta["players"]), \
        "meta.players 缺 actions_per_min（APM 没采到）"
    assert len(meta.get("meta_players") or []) == 10, "meta.meta_players 不是 10 人"
    for p in meta["meta_players"]:
        assert p.get("ability_upgrades"), "pid %s 没有技能加点" % p.get("pid")
    assert meta.get("ward_events"), "meta.ward_events 为空"
    print("  meta.json: start_offset=%.2f | players %d | draft %d | runes %d | "
          "buybacks %d | ward_events %d | chat_events %d | picks_bans %d"
          % (clock["start_offset"], len(meta["players"]), len(meta.get("draft") or []),
             len(meta.get("runes") or []), len(meta.get("buybacks") or []),
             len(meta.get("ward_events") or []), len(meta.get("chat_events") or []),
             len(meta.get("picks_bans") or [])))
    with open(os.path.join(WORK, "lane.csv"), encoding="utf-8") as fh:
        lines = fh.readlines()
    assert len(lines) > 100, "lane.csv 行数太少：%d" % len(lines)
    pids = {line.split(",")[1] for line in lines[1:] if "," in line}
    assert len(pids) == 10, "lane.csv 只覆盖 %d 人" % len(pids)
    print("  lane.csv %d 行（%d 人）" % (len(lines) - 1, len(pids)))


def check_econ():
    """经济：十人齐全、单调性、game_t 与 OpenDota 的量级对得上。

    这里只做「形状」自检 —— 绝对值要跟对局实际比，脚本里没有第二份数据源。
    但没有这几条，字段读错槽位也会安安静静地出一份看起来正常的 csv。
    """
    path = os.path.join(WORK, "econ.csv")
    rows = []
    with open(path, encoding="utf-8") as fh:
        head = fh.readline().strip().split(",")
        idx = {name: i for i, name in enumerate(head)}
        for line in fh:
            p = line.rstrip("\n").split(",")
            if len(p) != len(head):
                continue
            rows.append(p)
    assert rows, "econ.csv 没有数据行"
    print("  econ.csv %d 行，%d 列" % (len(rows), len(head)))

    for need in ("game_t", "pid", "team", "team_slot", "nw", "earned_gold",
                 "earned_xp", "last_hits", "denies", "reliable", "unreliable",
                 "gold_spent_buyback", "gold", "kills", "deaths", "assists"):
        assert need in idx, "econ.csv 缺列 %s" % need

    pids = {r[idx["pid"]] for r in rows}
    assert len(pids) == 10, "econ.csv 只有 %d 个玩家" % len(pids)

    # 每人采样点数一致 —— 和 hp.csv 同理，相位错开会在这里露出来
    per = collections.Counter(r[idx["pid"]] for r in rows)
    assert max(per.values()) - min(per.values()) <= 1, "采样点不齐：%s" % dict(per)

    # 分成两队，且每队 5 人
    by_team = collections.defaultdict(set)
    for r in rows:
        by_team[r[idx["team"]]].add(r[idx["pid"]])
    assert sorted(len(v) for v in by_team.values()) == [5, 5], \
        "分队不对：%s" % {k: len(v) for k, v in by_team.items()}

    # 每个 pid 的 earned_gold / earned_xp / last_hits 必须单调不减
    for col in ("earned_gold", "earned_xp", "last_hits"):
        bad = 0
        for pid in pids:
            seq = [int(r[idx[col]]) for r in rows if r[idx["pid"]] == pid]
            bad += sum(1 for a, b in zip(seq, seq[1:]) if b < a)
        assert bad == 0, "%s 出现 %d 处回退，槽位或字段读错了" % (col, bad)

    # game_t 末值 = 比赛时长，必须是个正数且明显小于录像绝对时间
    game_max = max(float(r[idx["game_t"]]) for r in rows if r[idx["game_t"]])
    t_max = max(float(r[idx["t"]]) for r in rows)
    assert 0 < game_max < t_max, "game_t 末值 %.0f 不合理（t 末值 %.0f）" % (game_max, t_max)
    print("  时间轴 t=%.0f..%.0f | game_t=%.0f..%.0f（开场前 %.0f 秒）"
          % (min(float(r[idx["t"]]) for r in rows), t_max,
             min(float(r[idx["game_t"]]) for r in rows if r[idx["game_t"]]),
             game_max, t_max - game_max))

    # 一次像样的对局必然有补刀，全是 0 说明列全读空了
    lh_max = max(int(r[idx["last_hits"]]) for r in rows)
    nw_max = max(int(r[idx["nw"]]) for r in rows)
    assert lh_max > 0, "全程补刀都是 0"
    assert nw_max > 5000, "最高净资产只有 %d" % nw_max
    print("  补刀最高 %d | 净资产最高 %d | 买活花费非零人数 %d"
          % (lh_max, nw_max,
             len({r[idx["pid"]] for r in rows if int(r[idx["gold_spent_buyback"]]) > 0})))


binary = dota_replay.tracks_binary()
print("二进制:", binary)
assert binary, "tracks_binary() 没找到内置导出器"
check_fine(binary, os.path.join(WORK, "fine_plugin.csv"))
print("全量产物 ->", WORK)
check_all(binary)
print("OK")
