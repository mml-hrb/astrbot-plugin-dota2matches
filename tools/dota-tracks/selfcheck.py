"""接线自检：导出器四产物 -> 分析层解析 -> 关键指标。

不属于插件发布内容，验证完可删。

    python tools/dota-tracks/selfcheck.py [demo] [临时目录]

两个层次都测：

1. **插件实际路径** ``run_tracks`` —— 只出 ``fine.csv``，喂 ``read_fine``。
2. **全量路径** ``--out`` —— 四个产物一起出，量「导出端全量、分析端过滤」
   是否真的成立（hp.csv 里幻象多，``_read_hp`` 收完后每个英雄只剩一组）。
"""
import asyncio
import collections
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
    """全量路径：六个产物，走插件真实调用的 run_tracks_all。"""
    asyncio.run(P.run_tracks_all(binary, DEM, WORK, stride=STRIDE))
    for name in ("fine.csv", "hp.csv", "ward.csv", "items.csv",
                 "combat.jsonl", "visibility.csv"):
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
    return hp, combat, wards, vis, kept


binary = dota_replay.tracks_binary()
print("二进制:", binary)
assert binary, "tracks_binary() 没找到内置导出器"
check_fine(binary, os.path.join(WORK, "fine_plugin.csv"))
print("全量产物 ->", WORK)
check_all(binary)
print("OK")
