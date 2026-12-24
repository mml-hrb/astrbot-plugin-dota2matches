"""高光集锦「直出视频」：看跑 bot 的这台机器能不能直接录出 mp4，以及怎么调录制脚本。

插件默认只产出「录制包 zip」，让用户拿到自己那台有 Dota 2 的 Windows 电脑上跑
``tools/dota-clip/capture.py``。但如果**跑 bot 的这台机器本身**就具备条件
（Windows + 本机装了 Dota 2 + ffmpeg 可用，且 Dota 2 当前没在运行），那就没必要
再让用户折腾一遍 —— 直接在后台把视频录出来发出去；不满足（或录失败了）再退回
录制包。

「条件」的判定全部复用 ``capture.py`` 自己的 ``find_dota2`` / ``find_ffmpeg`` /
``dota_running``（同一份找法，不另写一套），免得两边哪天对不上。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

# 日志记录器**必须且只能**从 `astrbot.api` 导入（插件市场硬性红线，见 CHANGELOG）。
try:
    from astrbot.api import logger
except ImportError:  # 离线单测 / 从工作区脚本直接 import 时

    class _FallbackLogger:
        def _emit(self, label: str, level: int, msg: object) -> None:
            if level >= 30:  # WARNING
                print(f"[dota2.clipvideo] {label} {msg}", file=sys.stderr)

        def debug(self, msg: object, *args: object, **kwargs: object) -> None:
            self._emit("DEBUG", 10, msg)

        def info(self, msg: object, *args: object, **kwargs: object) -> None:
            self._emit("INFO", 20, msg)

        def warning(self, msg: object, *args: object, **kwargs: object) -> None:
            self._emit("WARNING", 30, msg)

        def error(self, msg: object, *args: object, **kwargs: object) -> None:
            self._emit("ERROR", 40, msg)

        def exception(self, msg: object, *args: object, **kwargs: object) -> None:
            self._emit("ERROR", 40, msg)

    logger = _FallbackLogger()

#: 录制脚本相对插件根目录的位置（与打 zip 时拷的是同一个文件）。
CAPTURE_RELPATH = ("tools", "dota-clip", "capture.py")
#: 整段录制的默认超时（秒）。起游戏最多 180s + 逐段录（60fps 录 150 秒成片约
#: 要录 9000 帧、还有 ffmpeg 转码与拼片），给足 30 分钟。超时按失败处理、回退录制包。
DEFAULT_TIMEOUT = 1800.0

_CAPTURE = None
_CAPTURE_LOADED = False


def capture_script() -> str:
    """随包录制脚本 ``tools/dota-clip/capture.py`` 的绝对路径。"""
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(here, *CAPTURE_RELPATH)


def _load_capture():
    """把随包的 capture.py 当模块加载（只用它的查找函数）。失败返回 None。"""
    global _CAPTURE, _CAPTURE_LOADED
    if _CAPTURE_LOADED:
        return _CAPTURE
    _CAPTURE_LOADED = True
    path = capture_script()
    if not os.path.isfile(path):
        logger.warning(f"[dota2] 找不到集锦录制脚本：{path}")
        return None
    try:
        spec = importlib.util.spec_from_file_location("_dota_clip_capture", path)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _CAPTURE = mod
    except Exception as e:  # noqa: BLE001 - 加载不了就当作「不具备条件」
        logger.warning(f"[dota2] 加载集锦录制脚本失败：{e}")
        _CAPTURE = None
    return _CAPTURE


@dataclass
class VideoEnv:
    """本机能不能直出集锦视频的检测结果。"""

    ok: bool = False
    #: 不能直出时给用户看的原因（一句话）；能直出时是空串。
    reason: str = ""
    platform: str = ""
    dota2: str = ""
    ffmpeg: str = ""
    dota_running: bool = False


def detect_env(dota2_path: str = "", ffmpeg_path: str = "") -> VideoEnv:
    """看这台机器能不能直接跑 capture.py 录出视频。

    只做静态判断（不启动游戏、不探端口）：系统是 Windows、找得到 dota2.exe
    和 ffmpeg、并且 Dota 2 现在没在跑 —— capture.py 遇到正在运行的客户端会
    直接退出（它不碰用户自己在用的游戏）。

    Args:
        dota2_path: 配置里显式指定的 dota2.exe（空则自动找）。
        ffmpeg_path: 配置里显式指定的 ffmpeg（空则自动找）。
    """
    platform = "nt" if os.name == "nt" else os.name
    if os.name != "nt":
        return VideoEnv(False, f"本机不是 Windows（{os.name}）", platform)
    cap = _load_capture()
    if cap is None:
        return VideoEnv(False, "找不到录制脚本 tools/dota-clip/capture.py", platform)
    d2 = cap.find_dota2((dota2_path or "").strip())
    if not d2:
        return VideoEnv(
            False, "本机没找到 dota2.exe（没装 Dota 2，或 Steam 库不在常见位置）", platform
        )
    ff = cap.find_ffmpeg((ffmpeg_path or "").strip())
    if not ff:
        return VideoEnv(False, "本机没找到 ffmpeg", platform, dota2=d2)
    if cap.dota_running():
        return VideoEnv(
            False, "Dota 2 正在运行（要先关掉客户端才能自动录）", platform,
            dota2=d2, ffmpeg=ff, dota_running=True,
        )
    return VideoEnv(True, "", platform, dota2=d2, ffmpeg=ff)


def _combined_from_result(result_json: Path) -> str:
    """读 capture.py 写的 result.json，取合成好的整片路径（没有就空串）。"""
    try:
        data = json.loads(result_json.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("combined") or "")


def _tail_text(path: Path, limit: int = 400) -> str:
    """日志末几行（给失败原因用）。"""
    try:
        data = path.read_bytes()[-limit * 4:]
    except OSError:
        return ""
    text = data.decode("utf-8", "replace").replace("\r", "").strip()
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return " / ".join(lines[-3:])[:limit]


async def _kill_tree(proc: "asyncio.subprocess.Process") -> None:
    """超时后收掉录制进程 —— Windows 上连 Dota 2 子进程一起杀（否则窗口会留着）。"""
    try:
        if os.name == "nt":
            killer = await asyncio.create_subprocess_exec(
                "taskkill", "/T", "/F", "/PID", str(proc.pid),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await killer.wait()
        else:
            proc.kill()
    except Exception as e:  # noqa: BLE001 - 收尸失败也只能放弃
        logger.warning(f"[dota2] 收掉录制进程失败：{e}")
    try:
        await asyncio.wait_for(proc.wait(), timeout=10.0)
    except Exception:  # noqa: BLE001
        pass


async def export_video(
    task_path: str | os.PathLike,
    out_dir: str | os.PathLike,
    *,
    dota2: str = "",
    ffmpeg: str = "",
    timeout: float = DEFAULT_TIMEOUT,
) -> tuple[bool, str, str]:
    """调 capture.py 把任务录成 mp4，返回 ``(成功?, 视频路径, 失败原因摘要)``。

    capture.py 的退出码（0 全成 / 1 部分成 / 2 预检失败）只作参考：**以
    result.json 里合成好的整片文件为准** —— 部分成功时整片也是一段能看的视频。

    录制日志写到 ``<out_dir>/capture.log``，失败时把末几行带回来当原因。
    """
    script = capture_script()
    if not os.path.isfile(script):
        return False, "", "找不到录制脚本 capture.py"
    out_path = Path(out_dir)
    try:
        out_path.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return False, "", f"建不了输出目录：{e}"

    cmd = [sys.executable, script, str(task_path), "--out", str(out_path / "clips")]
    if dota2:
        cmd += ["--dota2", dota2]
    if ffmpeg:
        cmd += ["--ffmpeg", ffmpeg]

    log_path = out_path / "capture.log"
    try:
        fh = open(log_path, "wb")
    except OSError as e:
        return False, "", f"写不了录制日志：{e}"
    try:
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=fh,
                stderr=asyncio.subprocess.STDOUT,
                stdin=asyncio.subprocess.DEVNULL,
            )
        except Exception as e:  # noqa: BLE001
            return False, "", f"起不了录制脚本：{e}"
        try:
            code = await asyncio.wait_for(proc.wait(), timeout=float(timeout))
        except asyncio.TimeoutError:
            await _kill_tree(proc)
            return False, "", f"录制超时（超过 {timeout:.0f} 秒）"
    finally:
        fh.close()

    combined = _combined_from_result(out_path / "clips" / "result.json")
    if combined and os.path.isfile(combined):
        return True, combined, ""
    tail = _tail_text(log_path)
    why = f"capture.py 退出码 {code}" + (f"：{tail}" if tail else "")
    return False, "", why
