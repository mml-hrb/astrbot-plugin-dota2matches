"""把团战回放 HTML 变成一条公网可点的链接。

为什么不另起一个 web 服务：这台机器上没有 nginx，80/443 也没在安全组里
放开，唯一对外可达的 HTTP 是 AstrBot 自己的 dashboard（6185）。而 dashboard
的**静态资源是不鉴权的**（`/assets/*.js` 匿名可取），插件注册的 `/api/plug/`
反倒要走登录态。所以最省事的托管点就是 dashboard 的 `dist/` 目录：
把文件写进去，`http://<公网IP>:6185/<文件名>` 直接可访问。

代价说清楚（也是这个方案的全部风险）：

* **写的是宿主程序的目录**。AstrBot 升级 / 重建容器会连同镜像层一起丢掉，
  旧链接随之失效。回放本来就是看完即弃的东西，认了；但不要在这里放
  「需要长期在线」的文件。
* **没有鉴权**。链接谁拿到谁能看，所以文件名用随机 token，且**不带比赛 ID**
  —— 带 ID 就等于可枚举。
* 容器可写层会被这些文件占着，所以每次发布时顺手清掉过期的。
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
import time
import urllib.request
from pathlib import Path

# 日志记录器**必须且只能**从 `astrbot.api` 导入。
# 插件市场的自动检查把「`import logging` / `logging.getLogger`」列为硬性违规，
# 直接判不通过（v2.11.4~v2.11.10 连续七次就是被这一条卡掉的，见 CHANGELOG）。
try:  # 插件目录被作为包加载时
    from astrbot.api import logger
except ImportError:  # 离线单测 / 从工作区脚本直接 import 时
    # ⚠️ 刻意**不用**内置 `logging` 模块，自带一个最小实现顶上。
    import sys

    class _FallbackLogger:
        """离线兜底 logger：只把 WARNING 及以上打到 stderr。

        门槛与内置 logging **未配置时一致**（根 logger 默认 WARNING，debug 与
        info 本就不会输出），所以这次替换不改变原有的日志可见性。
        """

        def _emit(self, label: str, level: int, msg: object) -> None:
            if level >= 30:  # WARNING
                print(f"[dota2.share] {label} {msg}", file=sys.stderr)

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

PREFIX = "d2r-"
SUFFIX = ".html"
DEFAULT_TTL_HOURS = 72
DEFAULT_PORT = 6185
# 12 个 base64url 字符 = 72 bit，猜不出来，也不会长到贴出去难看
TOKEN_BYTES = 9
_NAME_RE = re.compile(r"^d2r-[A-Za-z0-9_-]{8,32}\.html$")


def default_dist_dir() -> Path | None:
    """dashboard 的静态目录；找不到就返回 None（调用方据此退回发文件）。

    解析顺序**必须和 AstrBot 自己的 ``resolve_dashboard_dist()`` 一致**，
    否则写进去的文件不会被任何一个 HTTP 路由服务到。

    AstrBot 的优先级（astrbot/core/dashboard_assets.py）：
      1. ``get_astrbot_data_path() / "dist"``   —— 用户数据目录，优先
      2. ``astrbot.__file__/dashboard/dist``   —— 包内 bundled，回退

    **判据是目录里有没有 ``index.html``**：没有 index.html 的目录不是有效
    WebUI，AstrBot 启动时会判定「WebUI is NOT ready」并且不会用它提供服务。

    这段是 2026-12-08 踩出来的真实事故：AstrBot 在 12-07 09:01 升级后把
    WebUI 装到 ``data/dist``，服务随之切过去；本模块仍硬编码包内路径，
    于是**所有新发布的链接都是 404**。而包里还留着 12-04 的旧回放文件，
    「文件明明在、却打不开」，非常具有迷惑性 —— 直到把同名文件分别放进
    两个目录做对照，才发现服务只读 data/dist。
    """
    try:
        import astrbot  # 只在宿主里能导入
    except Exception:  # noqa: BLE001 - 独立运行时没有这个包
        return None

    candidates: list[Path] = []
    # 1. 用户数据目录（当前版本的真实服务目录）
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path

        candidates.append(Path(get_astrbot_data_path()) / "dist")
    except Exception:  # noqa: BLE001 - 老版本没有这个模块
        pass
    # 2. 包内 bundled（老版本走这条）
    try:
        candidates.append(Path(astrbot.__file__).resolve().parent / "dashboard" / "dist")
    except Exception:  # noqa: BLE001
        pass

    for path in candidates:
        try:
            if path.is_dir() and (path / "index.html").is_file():
                return path
        except OSError:
            continue
    return None


def detect_public_base(port: int = DEFAULT_PORT, timeout: float = 3.0) -> str:
    """猜这台机器的公网访问前缀；猜不到返回空字符串。

    先问阿里云元数据（同机房内网地址，快且不会因为出网策略失败），
    再退回 ipify。两者都失败就放弃 —— 宁可只发文件，也不要发一个
    `http://127.0.0.1:6185/...` 这种点不开的链接。
    """
    for url, pick in (
        ("http://100.100.100.200/latest/meta-data/eipv4", lambda s: s.strip()),
        ("https://api.ipify.org", lambda s: s.strip()),
    ):
        try:
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                ip = pick(resp.read().decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001 - 探测失败是常态，不是错误
            continue
        if re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", ip or ""):
            return f"http://{ip}:{port}"
    return ""


def normalize_base(base: str) -> str:
    """把用户填的前缀收拾干净：去空白和末尾斜杠，没写协议就补 http。"""
    text = (base or "").strip().rstrip("/")
    if not text:
        return ""
    if not re.match(r"^https?://", text):
        text = "http://" + text
    return text


def new_name() -> str:
    return f"{PREFIX}{secrets.token_urlsafe(TOKEN_BYTES)}{SUFFIX}"


def prune(dist_dir: Path, *, ttl_hours: float = DEFAULT_TTL_HOURS, now: float | None = None) -> int:
    """删掉过期的回放。只认自己起的名字，别的一概不碰。"""
    if not dist_dir.is_dir() or ttl_hours <= 0:
        return 0
    deadline = (now if now is not None else time.time()) - ttl_hours * 3600
    removed = 0
    for path in dist_dir.iterdir():
        if not path.is_file() or not _NAME_RE.match(path.name):
            continue
        try:
            if path.stat().st_mtime < deadline:
                path.unlink()
                removed += 1
        except OSError as e:  # noqa: PERF203 - 单个文件失败不该中断整轮清理
            logger.warning(f"[dota2] 清理过期回放失败：{path.name}（{e}）")
    return removed


def publish(
    html_path: str | os.PathLike,
    *,
    dist_dir: str | os.PathLike | None = None,
    base_url: str = "",
    ttl_hours: float = DEFAULT_TTL_HOURS,
    port: int = DEFAULT_PORT,
) -> str | None:
    """把一份回放复制进静态目录并返回可访问链接；任一步不成立就返回 None。

    失败**只记 warning**：链接是锦上添花，不该让一份已经渲染好的回放
    因为发不出去链接而算作失败。
    """
    src = Path(html_path)
    if not src.is_file():
        logger.warning(f"[dota2] 回放文件不存在，跳过托管：{html_path}")
        return None
    target_dir = Path(dist_dir) if dist_dir else default_dist_dir()
    if target_dir is None or not target_dir.is_dir():
        logger.warning("[dota2] 没找到 dashboard 静态目录，跳过托管")
        return None

    base = normalize_base(base_url) or detect_public_base(port)
    if not base:
        logger.warning("[dota2] 探测不到公网地址，跳过托管")
        return None

    try:
        prune(target_dir, ttl_hours=ttl_hours)
        name = new_name()
        # copyfile 而不是 copy2：新建文件的 mtime 就是「发布时刻」，
        # 清理按它算年龄才准（copy2 会把源文件的旧时间带过来，刚发出去
        # 就可能被当成过期删掉）。
        shutil.copyfile(src, target_dir / name)
    except OSError as e:
        logger.warning(f"[dota2] 写入回放托管目录失败：{e}")
        return None

    logger.info(f"[dota2] 回放已托管：{base}/{name}")
    return f"{base}/{name}"
