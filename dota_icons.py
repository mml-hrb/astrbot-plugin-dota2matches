"""团战回放里的官方技能图标。

为什么要这个：回放画面上是「一团彩色光斑 + 一句中文技能名」。名字都认识，
画面却对不上号 —— 手绘的形态和人记忆里的游戏画面差得太远。技能图标是玩家
天天在游戏里看的东西，一眼就能对上「哦，是这个技能」。

图标取自 Valve 自己的图片 CDN，不是自己画的，也不需要本机装游戏：

    技能   abilities/<实体名>.png
    物品   items/<实体名去掉 item_ 前缀>.png

实体名直接来自战斗日志的 ``inf`` 字段，所以不维护任何映射表。上一版想用中文
名反查，结果发现插件的译名表和官方本地化是两套（``fade_bolt`` 这里叫
「衰退之光」，官方叫「弱化能流」），根本对不上。

## 内联，并且让它慢慢下

回放是一份要能离线看的单文件，底图和头像都是 base64 内联的，图标走外链会
变成「网断了就少一块」—— 这个文件经常是发给别人看的，不能赌对方网络。

代价是 CDN 单张要 1~3 秒（TLS 握手占大头），一场团战去重三十来个，首次要
十几秒。所以必须配磁盘缓存：同一批技能下过一次就落盘，之后整场只剩 base64
编码的毫秒级开销。缓存放 ``plugin_data`` 而不是录像目录 —— 后者会被录像
回收连带清掉，等于每次都得重下。

取不到的图标**不会**出现在结果里，前端按「没有图标」继续画文字标签。图标
是锦上添花，不该因为它把一个能看的回放搞失败。
"""

from __future__ import annotations

import base64
import concurrent.futures
import os
import re
import urllib.error
import urllib.request

# 日志记录器**必须且只能**从 `astrbot.api` 导入。插件市场自动检查把
# 「`import logging` / `logging.getLogger`」列为硬性违规，直接判不通过
# （v2.11.4~v2.11.10 连续七次被这一条卡掉，见 CHANGELOG）。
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
                print(f"[dota2.icons] {label} {msg}", file=sys.stderr)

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

CDN_BASE = "https://cdn.cloudflare.steamstatic.com/apps/dota2/images/dota_react"

# 实体名会被拼进 URL 和缓存文件名，两条路都不能让奇怪字符过去。
# 游戏里的实体名只可能是小写字母、数字、下划线。
_SAFE_NAME = re.compile(r"^[a-z0-9_]{1,80}$")

# 单张上限：正常的 128px 图标在 10~40 KB，超过这个数是拿到了错误页之类。
MAX_ICON_BYTES = 200 * 1024
# 一场团战去重后的技能通常 20~40 个，留一倍余量防止脏数据放大 HTML。
MAX_ICONS = 64
DEFAULT_TIMEOUT = 10.0
# CDN 对高并发会掉连接（实测 16 路开始有失败），10 路稳且够快。
DEFAULT_WORKERS = 10


def is_usable_name(inf: str) -> bool:
    """实体名能不能安全地拼进 URL / 文件名。"""
    return bool(_SAFE_NAME.match(str(inf or "").strip()))


def icon_url(inf: str) -> str:
    """实体名 -> 图标地址。不认识的名字返回空串。"""
    inf = str(inf or "").strip()
    if not is_usable_name(inf):
        return ""
    if inf.startswith("item_"):
        core = inf[5:]
        # item_ 后面也可能是空串（脏数据）
        if not core:
            return ""
        return f"{CDN_BASE}/items/{core}.png"
    return f"{CDN_BASE}/abilities/{inf}.png"


def icon_urls(infs, limit: int = MAX_ICONS) -> dict[str, str]:
    """批量转地址，返回 ``{实体名: URL}``，去重并剔除不合法的。"""
    out: dict[str, str] = {}
    for inf in infs or ():
        inf = str(inf or "").strip()
        if not inf or inf in out:
            continue
        url = icon_url(inf)
        if not url:
            continue
        out[inf] = url
        if len(out) >= limit:
            break
    return out


def _cache_path(cache_dir: str, inf: str) -> str:
    """缓存文件名带上 ``item_`` 前缀，避免和同名技能撞车。"""
    return os.path.join(cache_dir, f"{inf}.png")


def _read_cached(path: str) -> bytes | None:
    try:
        size = os.path.getsize(path)
        if not 0 < size <= MAX_ICON_BYTES:
            return None
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None


def _write_cached(path: str, blob: bytes) -> None:
    """先写临时文件再改名 —— 中途失败别留半张图在缓存里骗下一次。"""
    tmp = path + ".part"
    try:
        with open(tmp, "wb") as f:
            f.write(blob)
        os.replace(tmp, path)
    except OSError as e:
        logger.debug(f"[dota2] 图标缓存写入失败 {path}: {e}")
        try:
            os.remove(tmp)
        except OSError:
            pass


def _download(url: str, timeout: float) -> bytes | None:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "astrbot-dota2"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            blob = resp.read(MAX_ICON_BYTES + 1)
    except (urllib.error.URLError, OSError, ValueError):
        return None
    if not blob or len(blob) > MAX_ICON_BYTES:
        return None
    # CDN 找不到图时可能回一段 HTML，认 magic 比认状态码可靠。
    if not blob.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    return blob


def _one(inf: str, url: str, cache_dir: str | None, timeout: float) -> tuple[str, str]:
    """取一张图，返回 ``(实体名, data URI)``；失败时 URI 为空串。"""
    path = _cache_path(cache_dir, inf) if cache_dir else ""
    blob = _read_cached(path) if path else None
    if blob is None:
        blob = _download(url, timeout)
        if blob is None:
            return inf, ""
        if path and cache_dir:
            os.makedirs(cache_dir, exist_ok=True)
            _write_cached(path, blob)
    return inf, "data:image/png;base64," + base64.b64encode(blob).decode("ascii")


def fetch_icons(
    infs,
    cache_dir: str | None = None,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    workers: int = DEFAULT_WORKERS,
    limit: int = MAX_ICONS,
) -> dict[str, str]:
    """批量取图标，返回 ``{实体名: data URI}``。

    只返回取到的；取不到的条目**不会**出现在结果里，调用方按「没有图标」处理。
    任何异常都不会往外抛 —— 图标缺失不该让整份回放渲染失败。

    Args:
        infs: 实体名序列，会去重并剔除不合法的。
        cache_dir: 磁盘缓存目录；``None`` 表示不落盘（每次都从网上取）。
        timeout: 单张超时秒数。
        workers: 并发数。CDN 单张 1~3 秒，10 路并发把首次等待压到几秒。
        limit: 最多取多少张。
    """
    wants = icon_urls(infs, limit=limit)
    if not wants:
        return {}

    out: dict[str, str] = {}
    try:
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=max(1, min(workers, len(wants)))
        ) as pool:
            futures = [
                pool.submit(_one, inf, url, cache_dir, timeout) for inf, url in wants.items()
            ]
            for fut in concurrent.futures.as_completed(futures):
                inf, uri = fut.result()
                if uri:
                    out[inf] = uri
    except Exception as e:  # noqa: BLE001 - 线程池本身出问题也不能连累渲染
        logger.warning(f"[dota2] 技能图标获取异常，按无图标继续：{e}")
        return out

    logger.info(f"[dota2] 技能图标 {len(out)}/{len(wants)} 张")
    return out
