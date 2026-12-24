"""团战回放的在线分享：插件数据目录里的副本 + 插件自带的只读 HTTP 服务。

回放 HTML 除了当文件发出去，还会另存一份到插件数据目录
（``data/plugin_data/astrbot_plugin_dota2/replay_share/``），再由插件自己在
后台起一个只读的 HTTP 服务把它对外提供出来，返回一条可点链接。

为什么是这个形态（2026-12-24 插件市场整改）：

* 市场要求持久化文件一律落在 ``data/plugin_data/<插件名>/`` 下。早先版本把
  回放写进 AstrBot dashboard 的静态目录（``dist/``）—— 那是宿主程序的目录，
  升级 / 重建容器就丢，也不符合「数据入插件数据目录」这条规定。
* 而 dashboard 的静态目录是唯一匿名可取的 HTTP 入口（插件注册的
  ``register_web_api`` 与插件页面全部按 dashboard 登录态鉴权，文档原话
  「接口按当前登录用户鉴权」）。搬走之后要保住「手机上点开就看」，只能由
  插件自己监听一个端口。

安全边界（端口即使被扫到也不能出事）：

* 只认 GET / HEAD；只服务 ``/d2r-<token>.html`` 这种**自己起的文件名**
  —— 其余路径一律 404，不列目录、不读别的文件（``_NAME_RE`` 里不含 ``/``
  也不含 ``.``，路径穿越天然进不来）。
* 文件名带 72 bit 随机 token，不可枚举（链接谁拿到谁能看，与旧方案一致）。
* 默认 72 小时过期：每次发布顺手清掉 ``replay_share/`` 里过期的自己人，
  别的一概不碰。
* 端口 / 对外前缀都可配（``replay_share_port`` / ``replay_share_base_url``）；
  服务起不来（端口被占）只记 warning —— 链接是附加品，回放照常发文件。

服务端用标准库 ``asyncio`` 手写（不引入 aiohttp 之类依赖）：只做一件事 ——
按行读一个请求头、校验路径、把文件吐出去。

⚠️ 端口映射不是插件能做的事：容器部署时要在 ``docker run`` 里多映射这个端口
（``-p 6200:6200``），并在防火墙 / 云安全组放行，链接才点得开。
"""

from __future__ import annotations

import asyncio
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
#: 内置回放服务的默认端口。容器默认只映射了 6185（dashboard）与 6199
#: （napcat 反向 WS 预留），所以另挑一个：6200。
DEFAULT_PORT = 6200
#: 分享目录名（相对插件数据目录）。
SHARE_SUBDIR = "replay_share"
# 12 个 base64url 字符 = 72 bit，猜不出来，也不会长到贴出去难看
TOKEN_BYTES = 9
_NAME_RE = re.compile(r"^d2r-[A-Za-z0-9_-]{8,32}\.html$")
#: 单个请求头最大字节数 / 读写超时（秒）：防止有人拿大包头或半开连接占着不放。
_MAX_HEAD_BYTES = 8192
_IO_TIMEOUT = 5.0
_CHUNK = 64 * 1024


def share_dir_for(data_dir: str | os.PathLike) -> Path:
    """插件数据目录下的分享目录（不存在就建）。"""
    path = Path(data_dir) / SHARE_SUBDIR
    path.mkdir(parents=True, exist_ok=True)
    return path


def detect_public_base(port: int = DEFAULT_PORT, timeout: float = 3.0) -> str:
    """猜这台机器的公网访问前缀；猜不到返回空字符串。

    先问阿里云元数据（同机房内网地址，快且不会因为出网策略失败），
    再退回 ipify。两者都失败就放弃 —— 宁可只发文件，也不要发一个
    `http://127.0.0.1:6200/...` 这种点不开的链接。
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


def prune(share_dir: Path, *, ttl_hours: float = DEFAULT_TTL_HOURS, now: float | None = None) -> int:
    """删掉过期的回放。只认自己起的名字，别的一概不碰。"""
    if not share_dir.is_dir() or ttl_hours <= 0:
        return 0
    deadline = (now if now is not None else time.time()) - ttl_hours * 3600
    removed = 0
    for path in share_dir.iterdir():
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
    share_dir: str | os.PathLike | None = None,
    base_url: str = "",
    port: int = DEFAULT_PORT,
    ttl_hours: float = DEFAULT_TTL_HOURS,
) -> str | None:
    """把一份回放另存进分享目录并返回可点链接；任一步不成立就返回 None。

    落盘位置是插件数据目录里的 ``replay_share/``（由调用方传入 ``share_dir``），
    不再碰 AstrBot dashboard 的任何目录。

    失败**只记 warning**：链接是锦上添花，不该让一份已经渲染好的回放
    因为发不出去链接而算作失败。
    """
    src = Path(html_path)
    if not src.is_file():
        logger.warning(f"[dota2] 回放文件不存在，跳过在线分享：{html_path}")
        return None
    if share_dir is None:
        logger.warning("[dota2] 未提供回放分享目录，跳过在线分享")
        return None
    target_dir = Path(share_dir)
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        logger.warning(f"[dota2] 创建回放分享目录失败：{e}")
        return None

    base = normalize_base(base_url) or detect_public_base(port)
    if not base:
        logger.warning("[dota2] 探测不到公网地址，跳过在线分享")
        return None

    try:
        prune(target_dir, ttl_hours=ttl_hours)
        name = new_name()
        # copyfile 而不是 copy2：新建文件的 mtime 就是「发布时刻」，
        # 清理按它算年龄才准（copy2 会把源文件的旧时间带过来，刚发出去
        # 就可能被当成过期删掉）。
        shutil.copyfile(src, target_dir / name)
    except OSError as e:
        logger.warning(f"[dota2] 写入回放分享目录失败：{e}")
        return None

    logger.info(f"[dota2] 回放已分享：{base}/{name}")
    return f"{base}/{name}"


class ShareServer:
    """分享目录的只读 HTTP 服务（标准库 asyncio）。

    只服务 ``share_dir`` 下名字符合 ``d2r-<token>.html`` 的文件；其余路径回
    404，非 GET/HEAD 回 405。生命周期跟着插件走：``initialize`` 里
    :meth:`start`，``terminate`` 里 :meth:`stop`。
    """

    def __init__(
        self,
        share_dir: str | os.PathLike,
        *,
        host: str = "0.0.0.0",
        port: int = DEFAULT_PORT,
    ) -> None:
        self.share_dir = Path(share_dir)
        self.host = host
        self.port = int(port)
        self._server: asyncio.AbstractServer | None = None

    @property
    def running(self) -> bool:
        return self._server is not None

    @property
    def bound_port(self) -> int:
        """实际监听的端口（配置写 0 时由系统分配，测试用）。"""
        try:
            return int(self._server.sockets[0].getsockname()[1])
        except Exception:  # noqa: BLE001 - 拿不到就退回配置值
            return self.port

    async def start(self) -> bool:
        """启动监听。成功返回 True；失败只记 warning、返回 False（不抛）。"""
        if self._server is not None:
            return True
        try:
            self.share_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            logger.warning(f"[dota2] 创建回放分享目录失败：{e}")
            return False
        try:
            server = await asyncio.start_server(
                self._handle_client,
                self.host,
                self.port,
                limit=_MAX_HEAD_BYTES,
            )
        except OSError as e:  # 端口被占 / 权限不足
            logger.warning(f"[dota2] 内置回放服务启动失败（{self.host}:{self.port}）：{e}")
            return False
        self._server = server
        logger.info(
            f"[dota2] 内置回放服务已启动：{self.host}:{self.bound_port} → {self.share_dir}"
        )
        return True

    async def stop(self) -> None:
        """停止监听并释放端口（可重复调用）。"""
        server, self._server = self._server, None
        if server is None:
            return
        server.close()
        try:
            await asyncio.wait_for(server.wait_closed(), timeout=_IO_TIMEOUT)
        except Exception as e:  # noqa: BLE001 - 卸载清理失败不能挡住流程
            logger.warning(f"[dota2] 停止内置回放服务出错：{e}")

    # ------------------------------------------------------------------
    # 连接处理
    # ------------------------------------------------------------------
    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            try:
                raw = await asyncio.wait_for(
                    reader.readuntil(b"\r\n\r\n"), timeout=_IO_TIMEOUT
                )
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError,
                    asyncio.TimeoutError, ConnectionError, OSError):
                return
            request_line = raw.split(b"\r\n", 1)[0].decode("latin-1", "replace")
            parts = request_line.split()
            if len(parts) != 3:
                await self._send_text(writer, 400, "Bad Request", b"bad request\n")
                return
            method, target, _version = parts
            head_only = method == "HEAD"
            if method not in ("GET", "HEAD"):
                await self._send_text(
                    writer, 405, "Method Not Allowed", b"method not allowed\n",
                    extra={"Allow": "GET, HEAD"},
                )
                return
            path = target.split("?", 1)[0].split("#", 1)[0]
            name = path[1:] if path.startswith("/") else ""
            if not _NAME_RE.match(name):
                await self._send_text(writer, 404, "Not Found", b"not found\n",
                                      head_only=head_only)
                return
            file_path = self.share_dir / name
            try:
                size = file_path.stat().st_size if file_path.is_file() else -1
            except OSError:
                size = -1
            if size < 0:
                await self._send_text(writer, 404, "Not Found", b"not found\n",
                                      head_only=head_only)
                return
            await self._send_file(writer, file_path, size, head_only=head_only)
        except Exception:  # noqa: BLE001 - 单个连接出问题不能带崩服务
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass

    async def _send_file(
        self,
        writer: asyncio.StreamWriter,
        file_path: Path,
        size: int,
        *,
        head_only: bool,
    ) -> None:
        try:
            fh = open(file_path, "rb")
        except OSError:
            await self._send_text(writer, 404, "Not Found", b"not found\n",
                                  head_only=head_only)
            return
        try:
            writer.write(
                (
                    "HTTP/1.1 200 OK\r\n"
                    "Content-Type: text/html; charset=utf-8\r\n"
                    f"Content-Length: {size}\r\n"
                    "Cache-Control: no-store\r\n"
                    "X-Content-Type-Options: nosniff\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("ascii")
            )
            await writer.drain()
            if head_only:
                return
            while True:
                chunk = fh.read(_CHUNK)
                if not chunk:
                    break
                writer.write(chunk)
                await writer.drain()
        finally:
            fh.close()

    async def _send_text(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        reason: str,
        body: bytes,
        *,
        head_only: bool = False,
        extra: dict[str, str] | None = None,
    ) -> None:
        lines = [
            f"HTTP/1.1 {status} {reason}",
            "Content-Type: text/plain; charset=utf-8",
            f"Content-Length: {len(body)}",
            "Cache-Control: no-store",
            "X-Content-Type-Options: nosniff",
            "Connection: close",
        ]
        if extra:
            lines.extend(f"{k}: {v}" for k, v in extra.items())
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("ascii"))
        if not head_only:
            writer.write(body)
        await writer.drain()
