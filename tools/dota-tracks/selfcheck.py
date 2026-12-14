"""接线自检：run_tracks 产出 -> read_fine 解析 -> 关键指标。

不属于插件发布内容，验证完可删。
"""
import asyncio
import os
import sys

import dota_fight_html as H
import dota_replay
import dota_replay_parse as P

DEM = sys.argv[1] if len(sys.argv) > 1 else (
    "D:/document/workbuddy/2026-10-16-15-47-44/.workbuddy/replay-lab/demo/m.dem"
)
OUT = sys.argv[2] if len(sys.argv) > 2 else (
    "D:/code/astrbotPluginDota2/.workbuddy/fxprobe/demo/fine_wire.csv"
)


async def main():
    binary = dota_replay.tracks_binary()
    print("二进制:", binary)
    assert binary, "tracks_binary() 没找到内置导出器"
    await P.run_tracks(binary, DEM, OUT, stride=2)
    print("产物:", os.path.getsize(OUT) // 1024, "KB")


asyncio.run(main())

series, lvl = H.read_fine(OUT)
print("read_fine 英雄数:", len(series))
print("等级:", dict(list(lvl.items())[:5]))
for slug in sorted(series)[:3]:
    seq = series[slug]
    t0 = min(seq)
    print(f"  {slug}: {len(seq)} 帧, 首帧 t={t0} -> {seq[t0]}")

# 同一份 dem 的 Java 基线（917 场外的那份）不在本机，只做自洽性检查：
xs = [v[3] for s in series.values() for v in s.values()]
ys = [v[4] for s in series.values() for v in s.values()]
print("坐标范围 x=%.0f..%.0f y=%.0f..%.0f" % (min(xs), max(xs), min(ys), max(ys)))
