"""录像解析产物的磁盘回收。

为什么需要这个模块
------------------
每完整解析一场比赛，``replays/<match_id>/`` 会留下 7–31 MB 的产物：
``combat.jsonl`` 最大（单场可到 7 MB），其次 ``hp.csv`` / ``fine.csv`` /
``items.csv`` / ``ward.csv``，以及给团战回放用的 ``fight_*.html``。

这些产物是**故意**留着的：同一场再分析别的波次，不必重下 37 MB 录像、
不必再跑一遍 JVM。问题不在保留，在于**没有上限**——实测一台跑了半个月的
机器攒了 25 场 186 MB，而云端磁盘总共 40 GB、还被别的插件占掉 7.5 GB。
攒满盘之后的表现是「解析莫名其妙失败」，而不是一条看得懂的错误。

清理的是**能重建的东西**：删掉后重新点一次复盘会重新解析。引擎本体
（``classes/`` ``lib/`` ``jre/``）、解析脚本、以及 ``replays/`` 之外的任何
文件都不动 —— 删错一个 class 就要重装引擎，这个代价不成比例。

两条判据
--------
1. **保留天数**：超过 N 天的产物删掉。录像在 Valve 那边通常只留两周，
   产物再久也没什么回看的价值。
2. **总体积**：即使都在保留期内，总量超过上限也从最老的开始删。
   这一条才是真正防满盘的 —— 用户一天解析二十场时，单靠天数拦不住。
"""

from __future__ import annotations

import os
import shutil
import time
from dataclasses import dataclass, field
from typing import Iterable

#: 默认保留天数。与 Valve 保留录像的时长同量级，够回头查一两周的比赛。
DEFAULT_KEEP_DAYS = 14.0

#: 默认总体积上限（MB）。40 GB 的盘上给录像缓存 1 GB 是比较克制的一档：
#: 大约能放下 40–80 场完整产物。
DEFAULT_MAX_MB = 1024

#: 解析中断可能散落在**引擎根目录**的文件名。
#:
#: 正常路径都写在 ``replays/<match_id>/`` 里，这些名字出现在根目录只可能是
#: 早期调试或中断残留（实测根目录躺着一份 37 MB 的 ``m.dem`` 与一份 21 MB 的
#: ``m.dem.bz2``，是 11-05 留下的）。按名白名单删除，不会碰到同目录下的
#: ``dota_replay.py``、``classes/``、``lib/`` 这些真东西。
_STRAY_FILES = (
    "m.dem",
    "m.dem.bz2",
    "win.dem",
    "win.dem.bz2",
    "combat.jsonl",
    "hp.csv",
    "ward.csv",
    "items.csv",
    "fine.csv",
    "meta.json",
    "lane.csv",
)


@dataclass
class PruneResult:
    """一次回收的结果，用来打日志与在预演时回报。"""

    #: 扫描到的场次目录数。
    scanned: int = 0
    #: 被删掉的场次（match_id，按删除顺序）。
    removed: list[str] = field(default_factory=list)
    #: 释放的字节数。
    freed_bytes: int = 0
    #: 留下的场次与它们占的字节数。
    kept: int = 0
    kept_bytes: int = 0
    #: 根目录被清掉的散落文件名。
    stray_removed: list[str] = field(default_factory=list)
    #: 预演模式（只统计，不删）。
    dry_run: bool = False
    #: 删不掉的项（权限、占用中），只记不抛。
    errors: list[str] = field(default_factory=list)

    @property
    def freed_mb(self) -> float:
        return self.freed_bytes / (1024 * 1024)

    def describe(self) -> str:
        """一行中文摘要，直接进日志。"""
        action = "可释放" if self.dry_run else "已释放"
        parts = [
            f"扫描 {self.scanned} 场",
            f"删除 {len(self.removed)} 场（{action} {self.freed_mb:.1f} MB）",
            f"保留 {self.kept} 场 / {self.kept_bytes / (1024 * 1024):.1f} MB",
        ]
        if self.stray_removed:
            parts.append(f"清掉根目录残留 {len(self.stray_removed)} 个")
        if self.errors:
            parts.append(f"失败 {len(self.errors)} 项")
        return "，".join(parts)


def _dir_size(path: str) -> int:
    """递归统计目录大小。读不到的条目跳过，不让一个坏文件毁掉整轮统计。"""
    total = 0
    try:
        for root, _dirs, files in os.walk(path):
            for name in files:
                try:
                    total += os.path.getsize(os.path.join(root, name))
                except OSError:
                    continue
    except OSError:
        pass
    return total


def _remove(path: str, *, is_dir: bool, errors: list[str]) -> bool:
    """删一个目录或文件。失败只记录，绝不抛出。"""
    try:
        if is_dir:
            shutil.rmtree(path)
        else:
            os.remove(path)
        return True
    except OSError as e:  # noqa: PERF203 - 单项失败不该中断整轮
        errors.append(f"{os.path.basename(path)}: {e}")
        return False


def prune_replay_cache(
    engine_dir: str,
    *,
    keep_days: float = DEFAULT_KEEP_DAYS,
    max_bytes: int = DEFAULT_MAX_MB * 1024 * 1024,
    protect: Iterable[int | str] = (),
    now: float | None = None,
    dry_run: bool = False,
) -> PruneResult:
    """回收 ``engine_dir/replays/`` 下的解析产物。

    Args:
        engine_dir: 引擎目录（默认是插件数据目录下的 ``dota-replay``）。
        keep_days: 保留天数。``<= 0`` 表示不按天数删。
        max_bytes: 总体积上限。``<= 0`` 表示不按体积删。
        protect: 不能删的场次（正在被读的 ``match_id``）。**即使超期也不删**：
            解析线程可能正开着里面的 ``combat.jsonl``，删了会变成一次
            说不清原因的解析失败。
        now: 当前时间戳，测试注入用。
        dry_run: 只统计不删。给「先看看能省多少」用。

    只认 ``replays/`` 下**纯数字命名**的子目录。``__pycache__``、``assets``
    这类东西一律跳过 —— 用「是不是数字」当闸门，比列黑名单更不容易漏。
    """
    now = time.time() if now is None else now
    result = PruneResult(dry_run=dry_run)
    replays_dir = os.path.join(engine_dir, "replays")

    protected = {str(item).strip() for item in protect if str(item).strip()}

    try:
        names = os.listdir(replays_dir)
    except OSError:
        # 引擎还没装 / 从没解析过，没有可回收的东西。
        return result

    entries: list[tuple[str, str, float, int]] = []
    for name in names:
        if not name.isdigit():
            continue
        path = os.path.join(replays_dir, name)
        if not os.path.isdir(path):
            continue
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        entries.append((name, path, mtime, _dir_size(path)))

    result.scanned = len(entries)

    # ---- 第一次扫：超期的整场删掉 ----
    survivors: list[tuple[str, str, float, int]] = []
    deadline = now - keep_days * 86400 if keep_days > 0 else None
    for name, path, mtime, size in entries:
        expired = deadline is not None and mtime < deadline
        if expired and name not in protected:
            if dry_run or _remove(path, is_dir=True, errors=result.errors):
                result.removed.append(name)
                result.freed_bytes += size
            continue
        survivors.append((name, path, mtime, size))

    # ---- 第二次扫：还超标就从最老的开始删 ----
    #
    # 先按时间升序排，保证删的顺序是「最没可能被回看的先走」。
    # protect 的项跳过但计入总量 —— 它确实占着盘，不能假装不存在。
    if max_bytes > 0:
        total = sum(item[3] for item in survivors)
        for name, path, _mtime, size in sorted(survivors, key=lambda x: x[2]):
            if total <= max_bytes:
                break
            if name in protected:
                continue
            if dry_run or _remove(path, is_dir=True, errors=result.errors):
                result.removed.append(name)
                result.freed_bytes += size
                total -= size
                survivors = [s for s in survivors if s[0] != name]

    result.kept = len(survivors)
    result.kept_bytes = sum(item[3] for item in survivors)

    # ---- 根目录散落残留 ----
    #
    # 只删白名单里的文件名，且同样要过保留期：正在解析时这些文件就在根目录
    # 短暂存在（早期版本的行为），立刻删可能踩到还在跑的任务。
    stray_deadline = now - (keep_days if keep_days > 0 else 1.0) * 86400
    for name in _STRAY_FILES:
        path = os.path.join(engine_dir, name)
        if not os.path.isfile(path):
            continue
        try:
            if os.path.getmtime(path) >= stray_deadline:
                continue
            size = os.path.getsize(path)
        except OSError:
            continue
        if dry_run or _remove(path, is_dir=False, errors=result.errors):
            result.stray_removed.append(name)
            result.freed_bytes += size

    return result
