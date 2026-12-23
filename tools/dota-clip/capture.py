#!/usr/bin/env python3
"""dota-clip：按 task.json 在本机 Dota 2 上录制高光片段（Windows / Python 3.8+ / 仅标准库）。

用法::

    python capture.py 9073189779.clip.json --out clips

流程（每一步的判定标志见 runbook.md）：

  1. 预检：dota2.exe / ffmpeg / 端口 / 磁盘 / dota2 是否在运行
  2. 备料：下载 dem（任务里的 url，.bz2 自动解压）→ 拷进 game/dota/replays/
           → 写临时 GSI 配置（改前备份）→ 记录要改的控制台变量原值
  3. 起游戏：dota2.exe -netconport <p> -insecure -novid -console ...
  4. 逐段：playdemo → demo_resume → demo_gototick <demo tick> → 等
           "Demo Skipping finished at tick" → demo_pause → 设镜头 →
           startmovie <id> wav tga framerate <fps> → demo_resume →
           按帧数录满 → demo_pause → endmovie → ffmpeg（字幕烧进画面）
  5. 拼片：所有段转完后用 concat 拼成一个整片 `<match_id>_highlights.mp4`
  6. 收尾（无论成败）：恢复控制台变量、还原/删除 GSI 配置、退出游戏、删拷入的 dem

注意：``demo_gototick`` 要的是 **demo tick**（= net tick − net_tick_offset）；
GSI 的 ``map.clock_time`` 仍是「号角为 0」的整秒 = ``t − start_offset``。

只动这几样东西：``%TEMP%\\dota-clip``、out 目录、``game/dota/replays/<dem>``、
``game/dota/cfg/gamestate_integration/gamestate_integration_d2clip.cfg``、
``game/dota/movie`` 下本次录出来的帧。

时间轴约定：task 里 ``net_tick = t × 30``（产物 t 轴 = net_tick/30，含赛前）；
GSI 的 ``map.clock_time`` 是「号角为 0」的整秒 = ``t − start_offset``。
"""

from __future__ import annotations

import argparse
import bz2
import glob
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

GSI_CFG_NAME = "gamestate_integration_d2clip.cfg"
GSI_TOKEN = "d2clip"

#: 录制期间要改的控制台变量（原值记下来，收尾逆序恢复）。
CONSOLE_VARS = (
    ("sv_cheats", "1"),
    ("dota_hide_cursor", "1"),
    ("dota_anonymous_mode", "0"),
    ("dota_hero_overhead_names", "1"),
    ("dota_hud_netgraph", "0"),
    ("dota_spectator_options_enabled", "0"),
    ("dota_spectator_enable_edgepan_temporary_free_camera", "0"),
    ("engine_no_focus_sleep", "0"),
    ("fps_max", "60"),
    ("mat_vsync", "0"),
    ("dota_ignore_invites", "1"),
    ("dota_ignore_nonfriend_invites", "1"),
)

FONT_CANDIDATES = (
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
)


def log(msg: str) -> None:
    print(f"[dota-clip] {msg}", flush=True)


# ------------------------------------------------------------------ 参数

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="按 task.json 在本机 Dota 2 上录制高光片段")
    ap.add_argument("task", help="task.json 路径（插件生成的录制任务）")
    ap.add_argument("--out", default="", help="输出目录（默认：task 同目录的 clips/）")
    ap.add_argument("--dota2", default="", help="dota2.exe 路径（默认自动找 Steam 库）")
    ap.add_argument("--ffmpeg", default="", help="ffmpeg.exe 路径（默认 PATH / 脚本同目录）")
    ap.add_argument("--netcon-port", type=int, default=2121)
    ap.add_argument("--gsi-port", type=int, default=2122)
    ap.add_argument("--keep-tga", action="store_true", help="保留 TGA 帧序列（默认转完就删）")
    ap.add_argument("--no-subtitle", action="store_true", help="不烧字幕")
    ap.add_argument("--perfectworld", action="store_true", help="国服客户端加 -perfectworld")
    ap.add_argument("--no-size", action="store_true", help="启动时不带 -w/-h/-windowed")
    ap.add_argument("--max-clip-seconds", type=float, default=0)
    ap.add_argument("--max-clips", type=int, default=0)
    ap.add_argument("--max-total-seconds", type=float, default=0)
    ap.add_argument("--startup-timeout", type=float, default=180.0)
    ap.add_argument("--dry-run", action="store_true", help="只做预检并打印计划，不启动游戏")
    return ap.parse_args(argv)


# ------------------------------------------------------------------ 查找

def find_dota2(given: str) -> str | None:
    tail = os.path.join("steamapps", "common", "dota 2 beta", "game", "bin", "win64", "dota2.exe")
    cands: list[str] = []
    if given:
        cands.append(given)
    env = os.environ.get("DOTA2_PATH")
    if env:
        cands.append(env)
    steam_roots: list[str] = []
    if os.name == "nt":
        try:
            import winreg  # type: ignore
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
                steam = winreg.QueryValueEx(key, "SteamPath")[0]
                steam_roots.append(str(steam))
        except Exception:  # noqa: BLE001
            pass
    for root in (os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
                 os.environ.get("ProgramFiles", r"C:\Program Files"), r"D:\Steam", r"E:\Steam",
                 r"D:\Program Files (x86)\Steam"):
        p = os.path.join(root, "Steam")
        if os.path.isdir(p):
            steam_roots.append(p)
    for steam in steam_roots:
        cands.append(os.path.join(steam, tail))
        vdf = os.path.join(steam, "steamapps", "libraryfolders.vdf")
        try:
            with open(vdf, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
            for m in re.finditer(r'"path"\s+"([^"]+)"', text):
                cands.append(os.path.join(m.group(1).replace("\\\\", "\\"), tail))
        except OSError:
            pass
    for c in cands:
        if c and os.path.isfile(c):
            return os.path.abspath(c)
    return None


def find_ffmpeg(given: str) -> str | None:
    cands = [given] if given else []
    here = os.path.dirname(os.path.abspath(__file__))
    cands += [os.path.join(here, "ffmpeg.exe"), os.path.join(here, "ffmpeg", "ffmpeg.exe")]
    for c in cands:
        if c and os.path.isfile(c):
            return os.path.abspath(c)
    found = shutil.which("ffmpeg")
    return found


def dota_running() -> bool:
    if os.name != "nt":
        return False
    try:
        p = subprocess.run(["tasklist", "/FI", "IMAGENAME eq dota2.exe"],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10)
        return b"dota2.exe" in p.stdout.lower()
    except Exception:  # noqa: BLE001
        return False


def port_free(port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


# ------------------------------------------------------------------ GSI

class GsiState:
    def __init__(self) -> None:
        self.cond = threading.Condition()
        self.data: dict | None = None

    def update(self, payload: dict) -> None:
        with self.cond:
            self.data = payload
            self.cond.notify_all()

    def clock(self) -> int | None:
        """``map.clock_time``（号角为 0 的整秒）；没有就 None。"""
        with self.cond:
            if not isinstance(self.data, dict):
                return None
            mp = self.data.get("map") or {}
            v = mp.get("clock_time")
            try:
                return int(v)
            except (TypeError, ValueError):
                return None

    def wait(self, pred, timeout: float, what: str) -> dict:
        deadline = time.time() + timeout
        with self.cond:
            while True:
                cur = self.data
                if cur is not None and pred(cur):
                    return cur
                left = deadline - time.time()
                if left <= 0:
                    raise TimeoutError(f"GSI 等不到「{what}」（{timeout:.0f}s）")
                self.cond.wait(min(left, 0.5))


def start_gsi_server(port: int, state: GsiState) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else b""
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")
            try:
                payload = json.loads(body.decode("utf-8", "replace"))
            except ValueError:
                return
            if isinstance(payload, dict):
                auth = payload.get("auth") or {}
                if auth.get("token") not in (None, GSI_TOKEN):
                    return
            state.update(payload if isinstance(payload, dict) else {})

        def log_message(self, *args) -> None:  # noqa: D401
            return

    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def gsi_cfg_text(port: int) -> str:
    return (
        '"{token}"\n{{\n'
        '  "uri" "http://127.0.0.1:{port}/"\n'
        '  "timeout" "5.0"\n  "buffer" "0.1"\n  "throttle" "0.1"\n'
        '  "heartbeat" "1.0"\n'
        '  "auth" {{ "token" "{token}" }}\n'
        '  "data" {{ "map" "1" "hero" "1" }}\n'
        '}}\n'
    ).format(token=GSI_TOKEN, port=port)


# ------------------------------------------------------------------ netcon（TCP 控制台）

class Console:
    def __init__(self, port: int, connect_timeout: float = 180.0) -> None:
        deadline = time.time() + connect_timeout
        last: Exception | None = None
        while True:
            try:
                self.sock = socket.create_connection(("127.0.0.1", port), timeout=2.0)
                # create_connection 的超时也会留在 socket 上；读线程遇到 2s 无输出会误判断线。
                self.sock.settimeout(None)
                break
            except OSError as e:  # noqa: PERF203
                last = e
                if time.time() > deadline:
                    raise TimeoutError(f"netcon 端口 {port} 在 {connect_timeout:.0f}s 内没开（{last}）")
                time.sleep(0.5)
        self.lines: list[str] = []
        self.pos = 0
        self.cond = threading.Condition()
        self._buf = b""
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self) -> None:
        while True:
            try:
                chunk = self.sock.recv(4096)
            except OSError:
                break
            if not chunk:
                break
            self._buf += chunk
            while b"\n" in self._buf:
                raw, self._buf = self._buf.split(b"\n", 1)
                text = raw.decode("utf-8", "replace").rstrip("\r")
                if os.environ.get("DOTA_CLIP_TRACE_CONSOLE"):
                    print(f"[netcon] {text}", file=sys.stderr, flush=True)
                with self.cond:
                    self.lines.append(text)
                    self.cond.notify_all()

    def send(self, cmd: str) -> None:
        self.sock.sendall((cmd + "\n").encode("utf-8"))

    def wait_line(self, needle: str, timeout: float = 30.0) -> str:
        deadline = time.time() + timeout
        with self.cond:
            while True:
                for i in range(self.pos, len(self.lines)):
                    if needle in self.lines[i]:
                        self.pos = i + 1
                        return self.lines[i]
                left = deadline - time.time()
                if left <= 0:
                    tail = self.lines[-3:]
                    raise TimeoutError(f"控制台等不到「{needle}」（{timeout:.0f}s）；最近输出：{tail}")
                self.cond.wait(min(left, 0.3))

    def take_line(self, needle: str) -> str | None:
        """非阻塞取一条已到达的匹配行（找到时推进读取位置）。"""
        with self.cond:
            for i in range(self.pos, len(self.lines)):
                if needle in self.lines[i]:
                    self.pos = i + 1
                    return self.lines[i]
        return None

    def discard_pending(self) -> None:
        """丢弃已到达的旧控制台行，避免把上一次跳转的提示当成新结果。"""
        with self.cond:
            self.pos = len(self.lines)

    def get(self, name: str, timeout: float = 2.5) -> str | None:
        """读取控制台变量；Source 里直接输入变量名会回显 name = value。"""
        try:
            with self.cond:
                self.pos = len(self.lines)
            self.send(name)
            line = self.wait_line(name, timeout)
        except (TimeoutError, OSError):
            return None
        if "=" in line:
            return line.split("=", 1)[1].strip()
        return None

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


class ConsoleVars:
    """改控制台变量前记原值，收尾逆序恢复。"""

    def __init__(self, con: Console) -> None:
        self.con = con
        self.saved: dict[str, str | None] = {}

    def set(self, name: str, value: str) -> None:
        if name not in self.saved:
            self.saved[name] = self.con.get(name)
        self.con.send(f"{name} {value}")

    def restore(self) -> None:
        for name, orig in reversed(list(self.saved.items())):
            if orig is None:
                continue
            try:
                self.con.send(f"{name} {orig}")
            except OSError as e:
                log(f"恢复 {name} 失败：{e}")


# ------------------------------------------------------------------ ffmpeg

def run_ffmpeg(ffmpeg: str, args: list[str], cwd: str | None = None) -> None:
    p = subprocess.run([ffmpeg] + args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode != 0:
        raise RuntimeError("ffmpeg 失败：" + p.stderr.decode("utf-8", "replace")[-600:])


def pick_font() -> str | None:
    for f in FONT_CANDIDATES:
        if os.path.isfile(f):
            return f
    return None


def encode_clip(ffmpeg: str, frames_dir: str, prefix: str, first_idx: int, fps: float,
                out_mp4: str, caption: str,
                frame_count: int | None = None, audio_trim_s: float = 0.0) -> None:
    """TGA 序列 + 游戏 wav → mp4。字幕烧进画面（不做 TTS 旁白）。"""
    base = [
        "-y", "-hide_banner", "-loglevel", "error",
        "-framerate", str(fps), "-start_number", str(first_idx),
        "-i", f"{prefix}%08d.tga",
    ]
    wav_path = os.path.join(frames_dir, f"{prefix}.wav")
    audio_in: list[str] = []
    if os.path.isfile(wav_path):
        if audio_trim_s > 0:
            audio_in += ["-ss", f"{audio_trim_s:.6f}"]
        audio_in += ["-i", wav_path]
    tail = ["-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p"]
    if audio_in:
        tail += ["-c:a", "aac", "-b:a", "160k", "-af", "apad"]
        if frame_count:
            # 用精确时长收尾，避免 -shortest 因 AAC 尾部略短而裁掉最后几帧。
            tail += ["-t", f"{frame_count / fps:.6f}"]
        else:
            tail += ["-shortest"]
    if frame_count:
        tail += ["-frames:v", str(frame_count)]
    tail += ["-movflags", "+faststart", out_mp4]

    vf: list[str] = []
    local_font: str | None = None
    if caption and not os.environ.get("DOTA_CLIP_NO_SUBTITLE"):
        font = pick_font()
        cap = os.path.join(frames_dir, "cap.txt")
        with open(cap, "w", encoding="utf-8") as fh:
            fh.write(caption)
        if font:
            # ffmpeg 9 的滤镜解析器会拆坏带盘符冒号的 fontfile 路径；复制到帧目录用相对名。
            local_font = os.path.join(frames_dir, "d2clip_font" + os.path.splitext(font)[1])
            try:
                shutil.copyfile(font, local_font)
            except OSError:
                local_font = None
        if local_font:
            vf = ["-vf", (
                f"drawtext=fontfile={os.path.basename(local_font)}:textfile=cap.txt:fontsize=40:fontcolor=white:"
                "borderw=2:x=(w-text_w)/2:y=h-110:enable='lt(t,6)'"
            )]
    try:
        run_ffmpeg(ffmpeg, base + audio_in + vf + tail, cwd=frames_dir)
    except RuntimeError as e:
        # 字幕滤镜失败（字体/转义）→ 退回无字幕重试一次
        log(f"带字幕编码失败，改无字幕重试：{e}")
        run_ffmpeg(ffmpeg, base + audio_in + tail, cwd=frames_dir)
    if local_font:
        try:
            os.remove(local_font)
        except OSError:
            pass


def combine_mp4s(ffmpeg: str, mp4_paths: list[str], out_mp4: str, work_dir: str) -> None:
    """把各段 mp4 按顺序拼成一个整片（流复制；各段编码参数一致）。

    用 concat demuxer；失败由调用方兜住（单段 mp4 仍然留在 out_dir）。
    """
    if not mp4_paths:
        return
    if len(mp4_paths) == 1:
        shutil.copyfile(mp4_paths[0], out_mp4)
        return
    lst = os.path.join(work_dir, "concat_list.txt")
    with open(lst, "w", encoding="utf-8") as fh:
        for p in mp4_paths:
            q = os.path.abspath(p).replace("\\", "/").replace("'", "'\\''")
            fh.write(f"file '{q}'\n")
    run_ffmpeg(ffmpeg, [
        "-y", "-hide_banner", "-loglevel", "error",
        "-f", "concat", "-safe", "0", "-i", lst,
        "-c", "copy", "-movflags", "+faststart", out_mp4,
    ])


# ------------------------------------------------------------------ 文件辅助

def download_dem(url: str, dest_dem: str, dest_raw: str) -> str:
    """下载回放并尽量解成明文 dem 落到 dest_dem。

    返回：``"bz2"`` / ``"zstd"``（已解成明文）、``"zstd-raw"``（本机没有 ``zstd``
    命令，dest_dem 仍是 zstd 原样，调用方要按 ``.dem.bz2`` 交给 Dota 客户端读）或
    ``"plain"``（下载到的是明文 dem）。

    Valve 的 CDN 回放 URL 都叫 ``.dem.bz2``，但实际压缩有的是 bzip2、有的是 zstd
    （2026-12 实测 9153955061 是 zstd；bz2 用标准库解，zstd 没有标准库）。
    """
    os.makedirs(os.path.dirname(dest_dem), exist_ok=True)
    log(f"下载回放：{url}")
    req = urllib.request.Request(url, headers={"User-Agent": "dota-clip/0.1"})
    with urllib.request.urlopen(req, timeout=120) as resp, open(dest_raw, "wb") as out:
        while True:
            chunk = resp.read(1 << 16)
            if not chunk:
                break
            out.write(chunk)
    try:
        with open(dest_raw, "rb") as fh:
            head = fh.read(4)
        if head[:3] == b"BZh":
            with bz2.open(dest_raw, "rb") as src, open(dest_dem, "wb") as out:
                shutil.copyfileobj(src, out)
            kind = "bz2"
        elif head[:4] == b"\x28\xb5\x2f\xfd":
            zstd = shutil.which("zstd")
            if zstd:
                p = subprocess.run([zstd, "-d", "-f", "-o", dest_dem, dest_raw],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                if p.returncode != 0:
                    raise RuntimeError("zstd 解压失败：" + p.stderr.decode("utf-8", "replace")[-300:])
                kind = "zstd"
            else:
                shutil.copyfile(dest_raw, dest_dem)
                kind = "zstd-raw"
                log("回放是 zstd 压缩的（URL 仍叫 .dem.bz2）；本机没有 zstd 命令 → 原样按 .dem.bz2 交给 Dota 客户端自己解。")
        else:
            shutil.copyfile(dest_raw, dest_dem)
            kind = "plain"
    finally:
        try:
            os.remove(dest_raw)
        except OSError:
            pass
    return kind


def find_recording(game_dir: str, prefix: str) -> tuple[str, list[str]] | None:
    root = os.path.join(game_dir, "dota", "movie")
    hits = sorted(glob.glob(os.path.join(root, "**", prefix + "*.tga"), recursive=True))
    if not hits:
        return None
    hits = [h for h in hits if os.path.basename(h).startswith(prefix) and h.lower().endswith(".tga")]
    if not hits:
        return None
    # 同一前缀可能在旧目录里也有：取最新的那批
    hits.sort(key=lambda p: os.path.getmtime(p))
    d = os.path.dirname(hits[-1])
    frames = sorted(p for p in hits if os.path.dirname(p) == d)
    return d, frames


def remove_recording(game_dir: str, prefix: str) -> None:
    """删除同前缀的旧 TGA/WAV，避免失败重跑时把旧帧混进新片段。"""
    found = find_recording(game_dir, prefix)
    if not found:
        return
    frames_dir, frames = found
    for f in frames:
        try:
            os.remove(f)
        except OSError:
            pass
    for extra_name in (f"{prefix}.wav", "cap.txt"):
        try:
            os.remove(os.path.join(frames_dir, extra_name))
        except OSError:
            pass
    try:
        os.rmdir(frames_dir)
    except OSError:
        pass


def frame_index(path: str, prefix: str) -> int:
    name = os.path.basename(path)[len(prefix):-4]
    return int(name) if name.isdigit() else 0


# ------------------------------------------------------------------ 主流程

def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    with open(args.task, encoding="utf-8") as fh:
        task = json.load(fh)
    # 命令行额度覆盖（bot 一般已写进 task.limits；这里只做收窄）
    for k, v in (("max_clip_seconds", args.max_clip_seconds), ("max_clips", args.max_clips),
                 ("max_total_seconds", args.max_total_seconds)):
        if v:
            task.setdefault("limits", {})[k] = v
    lim = task.get("limits") or {}
    clips = list(task.get("clips") or [])
    max_clips = int(lim.get("max_clips") or 12)
    max_clip = float(lim.get("max_clip_seconds") or 25.0)
    max_total = float(lim.get("max_total_seconds") or 90.0)
    picked: list[dict] = []
    total = 0.0
    for c in clips:
        if len(picked) >= max_clips:
            break
        t0, t1 = float(c["t0"]), float(c["t1"])
        if t1 - t0 > max_clip:
            t1 = t0 + max_clip
        if total + (t1 - t0) > max_total + 1e-6:
            continue
        cc = dict(c)
        cc["t0"], cc["t1"] = t0, t1
        cc["net_tick0"] = int(round(t0 * 30))
        cc["net_tick1"] = int(round(t1 * 30))
        picked.append(cc)
        total += t1 - t0
    if not picked:
        log("任务里没有可录的片段（clips 为空），退出。")
        return 2

    if args.no_subtitle:
        os.environ["DOTA_CLIP_NO_SUBTITLE"] = "1"
    task_dir = os.path.dirname(os.path.abspath(args.task))
    out_dir = os.path.abspath(args.out or os.path.join(task_dir, "clips"))
    work_dir = os.path.join(os.environ.get("TEMP") or tempfile_dir(), "dota-clip")
    os.makedirs(work_dir, exist_ok=True)
    os.makedirs(out_dir, exist_ok=True)
    video = task.get("video") or {}
    fps = float(video.get("fps") or 60)
    width = int(video.get("width") or 1920)
    height = int(video.get("height") or 1080)
    start_offset = float((task.get("clock") or {}).get("start_offset") or 0.0)
    net_tick_offset = int((task.get("clock") or {}).get("net_tick_offset") or 0)
    dem = task.get("dem") or {}

    # ---- 预检 ----
    dota2 = find_dota2(args.dota2)
    if not dota2:
        log("找不到 dota2.exe：用 --dota2 指定，或确认 Steam 库里有 Dota 2。")
        return 2
    ffmpeg = find_ffmpeg(args.ffmpeg)
    if not ffmpeg:
        log("找不到 ffmpeg：用 --ffmpeg 指定 ffmpeg.exe，或把它装到 PATH。")
        return 2
    if dota_running():
        log("检测到 dota2.exe 正在运行：请先关掉你正在用的客户端再跑（脚本不碰你在跑的游戏）。")
        return 2
    for p in (args.netcon_port, args.gsi_port):
        if not port_free(p):
            log(f"端口 {p} 被占用：换 --netcon-port / --gsi-port。")
            return 2
    game_dir = os.path.dirname(os.path.dirname(os.path.dirname(dota2)))  # …/dota 2 beta/game
    # TGA 临时帧写在 game/dota/movie 下、每段转完即删 → 峰值按「最长的一段」算，查 game_dir 所在盘
    longest = max(float(c["t1"]) - float(c["t0"]) for c in picked)
    need_gb = longest * fps * width * height * 4 / (1024 ** 3) * 1.2 + 1.0
    free_gb = shutil.disk_usage(game_dir).free / (1024 ** 3)
    if free_gb < need_gb:
        log(f"磁盘不够：最长一段 {longest:.0f}s 的 TGA 临时帧要约 {need_gb:.1f} GB，{game_dir} 所在盘只剩 {free_gb:.1f} GB。可加 --max-clip-seconds 压短。")
        return 2
    log(f"dota2  : {dota2}")
    log(f"ffmpeg : {ffmpeg}")
    log(f"game   : {game_dir}")
    log(f"片段   : {len(picked)} 段，共 {total:.1f}s → {out_dir}")
    if args.dry_run:
        for c in picked:
            log(f"  {c.get('id')} {c.get('kind')} {c['t0']:.1f}-{c['t1']:.1f} tick {c['net_tick0']}-{c['net_tick1']} | {c.get('label')}")
        return 0

    # ---- 备料：dem ----
    dem_name = str(dem.get("name") or f"{task.get('match_id')}.dem")
    stem = os.path.splitext(dem_name)[0]
    local_dem = os.path.join(work_dir, dem_name)
    dem_raw = ""   # 'zstd-raw'：本机没 zstd 命令，local_dem 仍是 zstd 原样，按 .dem.bz2 交给客户端
    if not os.path.isfile(local_dem):
        # 任务同目录里放了 dem 也算（用户手动备料最省事的位置）
        task_dem = os.path.join(os.path.dirname(os.path.abspath(args.task)), dem_name)
        if os.path.isfile(task_dem):
            log(f"用任务同目录的回放：{task_dem}")
            shutil.copyfile(task_dem, local_dem)
        else:
            url = str(dem.get("url") or "")
            if not url:
                log(f"本地没有 {dem_name}，任务里也没有 dem.url：把 {dem_name} 放到任务同目录（或 {work_dir}）再跑。")
                return 2
            try:
                kind = download_dem(url, local_dem, local_dem + ".bz2")
            except Exception as e:  # noqa: BLE001
                log(f"下载回放失败（可能已过期或不可解析）：{e}")
                return 2
            if kind == "zstd-raw":
                dem_raw = kind
    replays = os.path.join(game_dir, "dota", "replays")
    os.makedirs(replays, exist_ok=True)
    if dem_raw == "zstd-raw":
        # zstd 原样：按回放本来的 .dem.bz2 名字放（Dota 2 客户端认这种文件，会自己解）
        game_dem = os.path.join(replays, stem + ".dem.bz2")
        play_arg = f"replays/{stem}.dem.bz2"
    else:
        game_dem = os.path.join(replays, stem + ".dem")
        play_arg = f"replays/{stem}"
    copied_dem = False
    if not os.path.isfile(game_dem):
        shutil.copyfile(local_dem, game_dem)
        copied_dem = True
    dem_already_existed = not copied_dem

    # ---- 备料：GSI 配置（改前备份）----
    cfg_dir = os.path.join(game_dir, "dota", "cfg", "gamestate_integration")
    os.makedirs(cfg_dir, exist_ok=True)
    cfg_path = os.path.join(cfg_dir, GSI_CFG_NAME)
    cfg_backup: bytes | None = None
    if os.path.isfile(cfg_path):
        with open(cfg_path, "rb") as fh:
            cfg_backup = fh.read()
    with open(cfg_path, "w", encoding="utf-8") as fh:
        fh.write(gsi_cfg_text(args.gsi_port))

    state = GsiState()
    srv = None
    con: Console | None = None
    cvar: ConsoleVars | None = None
    proc: subprocess.Popen | None = None
    results: list[dict] = []
    try:
        srv = start_gsi_server(args.gsi_port, state)
        env = dict(os.environ)
        env["SteamAppId"] = "570"
        env["SteamGameId"] = "570"
        cmd = [dota2, "-netconport", str(args.netcon_port), "-insecure", "-novid", "-console"]
        cmd.append("-high")
        if not args.no_size:
            cmd += ["-w", str(width), "-h", str(height), "-windowed"]
        if args.perfectworld:
            cmd.append("-perfectworld")
        log("启动 Dota 2：" + " ".join(cmd))
        flags = 0
        if os.name == "nt":
            flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        proc = subprocess.Popen(cmd, env=env, creationflags=flags,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        con = Console(args.netcon_port, connect_timeout=args.startup_timeout)
        con.send("echo dota_clip_ready")
        con.wait_line("dota_clip_ready", timeout=30)
        log("netcon 已连通，开始加载回放并等 GSI 上报……")
        log(f"播放回放：playdemo {play_arg} timescale=1")
        con.send(f"playdemo {play_arg} timescale=1")
        state.wait(lambda d: state.clock() is not None, timeout=args.startup_timeout + 60,
                   what="GSI map.clock_time")
        log(f"GSI 已连通，回放已加载（clock={state.clock()}）。")
        con.send("demo_timescale 1")
        con.send("popups_force_close")
        con.send("demo_pause")
        time.sleep(0.3)
        cvar = ConsoleVars(con)
        for name, val in CONSOLE_VARS:
            try:
                cvar.set(name, val)
            except OSError as e:
                log(f"设 {name} 失败（忽略）：{e}")

        for c in picked:
            cid = str(c.get("id") or "clip")
            res = {"id": cid, "kind": c.get("kind"), "mp4": "", "frames": 0, "error": ""}
            results.append(res)
            try:
                cam = c.get("camera") or {}
                pid = int(cam.get("pid") or 0)
                mode = int(cam.get("mode") or 3)
                # 跳转：播放状态才能跳
                con.send("demo_resume")
                time.sleep(0.25)
                clip_dur = float(c["t1"]) - float(c["t0"])
                lead_s = min(1.5, max(0.0, float(c["t0"])))
                lead_frames = int(round(lead_s * fps))
                clip_frames = int(round(clip_dur * fps))
                total_frames = lead_frames + clip_frames
                # 任务里的 net_tick 是 game tick；demo_gototick 要的是 demo tick，
                # 两者相差 demo 头的 server_start_tick（任务字段 net_tick_offset）。
                target_tick0 = int(round((float(c["t0"]) - lead_s) * 30)) - net_tick_offset
                con.discard_pending()
                con.send(f"demo_gototick {target_tick0}")
                line = con.wait_line("Demo Skipping finished at tick", timeout=90)
                con.send("demo_pause")
                con.send("demo_timescale 1")
                con.send("popups_force_close")
                if os.environ.get("DOTA_CLIP_TRACE_CONSOLE"):
                    con.send("demo_info")
                    con.send("host_timescale")
                    con.send("demo_timescale")
                    time.sleep(0.5)
                log(f"{cid}: {line.strip()}")
                exp_g = float(c["t0"]) - lead_s - start_offset
                try:
                    state.wait(lambda d: abs((state.clock() or 0) - exp_g) <= 3, 15,
                               what=f"跳转后时钟≈{exp_g:.0f}s")
                except TimeoutError as e:
                    log(f"{cid}: 时钟校验没通过（继续）：{e}")
                log(f"{cid}: 暂停在 clock={state.clock()}，预卷 {lead_s:.1f}s，目标终点 clock={float(c['t1']) - start_offset:.2f}")
                # 镜头
                con.send(f"dota_spectator_mode {mode}")
                con.send(f"dota_spectator_hero_index {pid}")
                con.send(f"dota_camera_focus_player {pid}")
                con.send("popups_force_close")
                # 跳转/换镜头后的游戏内圆形遮罩退场需要墙钟时间，暂停状态下等待它消散。
                time.sleep(5.0)
                # 开录
                remove_recording(game_dir, cid)
                con.send("popups_force_close")
                con.discard_pending()
                con.send(f"startmovie {cid} tga wav framerate {int(round(fps))}")
                con.wait_line("Started recording movie:", timeout=30)
                started_found = find_recording(game_dir, cid)
                pre_count = len(started_found[1]) if started_found else 0
                log(f"{cid}: 开录 → {os.path.basename(started_found[0]) if started_found else '?'}（clock={state.clock()}，暂停帧 {pre_count}）")
                resume_wall = time.time()
                con.send("demo_resume")
                target_total = pre_count + total_frames
                record_deadline = time.time() + (lead_s + clip_dur) / 0.35 + 60
                frame_count_now = pre_count
                next_popup_close = 0.0
                while time.time() < record_deadline:
                    if time.time() >= next_popup_close:
                        # 录制时好友/战队邀请弹窗会盖住画面，定时让 Dota 自己关闭弹窗。
                        con.send("popups_force_close")
                        next_popup_close = time.time() + 0.25
                    snap = find_recording(game_dir, cid)
                    frame_count_now = len(snap[1]) if snap else 0
                    if frame_count_now >= target_total:
                        break
                    time.sleep(0.05)
                else:
                    raise TimeoutError(f"录制到 {frame_count_now}/{target_total} 帧超时")
                log(f"{cid}: 录到目标帧数 {frame_count_now}（clock={state.clock()}，墙钟 {time.time() - resume_wall:.2f}s）")
                con.send("demo_pause")
                con.send("endmovie")
                # 优先认 Finishing movie 行；若无该行，则等 TGA 数量和 WAV 大小稳定。
                finish_line = None
                finish_deadline = time.time() + 120
                last_sig: tuple[int, int] | None = None
                stable_since = 0.0
                while time.time() < finish_deadline:
                    finish_line = con.take_line("Finishing movie:")
                    snap = find_recording(game_dir, cid)
                    sig: tuple[int, int] | None = None
                    if snap:
                        wav_path = os.path.join(snap[0], f"{cid}.wav")
                        sig = (len(snap[1]), os.path.getsize(wav_path) if os.path.isfile(wav_path) else -1)
                    now = time.time()
                    if finish_line:
                        break
                    if sig is not None and sig[0] > 0 and sig == last_sig:
                        if now - stable_since >= 1.5:
                            break
                    else:
                        last_sig = sig
                        stable_since = now
                    time.sleep(0.2)
                else:
                    raise TimeoutError("endmovie 后 120s 内录制文件仍未写完")
                found = find_recording(game_dir, cid)
                if not found:
                    raise RuntimeError("找不到录出来的 TGA 帧（game/dota/movie 下没有本次前缀）")
                frames_dir, frames = found
                trim_count = pre_count + lead_frames
                selected = frames[trim_count:trim_count + clip_frames]
                if len(selected) < clip_frames:
                    raise RuntimeError(f"可用帧不足：需要 {clip_frames}，实际 {len(selected)}（总 {len(frames)}）")
                res["frames"] = len(selected)
                prefix = cid
                first_idx = frame_index(selected[0], prefix)
                audio_trim_s = trim_count / fps
                log(f"{cid}: 录到 {len(frames)} 帧，裁掉前 {trim_count} 帧，输出 {len(selected)} 帧，开始转码……")
                out_mp4 = os.path.join(out_dir, f"{cid}.mp4")
                encode_clip(ffmpeg, frames_dir, prefix, first_idx, fps, out_mp4,
                            str(c.get("caption") or ""),
                            frame_count=len(selected), audio_trim_s=audio_trim_s)
                res["mp4"] = out_mp4
                log(f"{cid}: 完成 → {out_mp4}")
                if not args.keep_tga:
                    for f in frames:
                        try:
                            os.remove(f)
                        except OSError:
                            pass
                    for extra_name in (f"{prefix}.wav", "cap.txt"):
                        try:
                            os.remove(os.path.join(frames_dir, extra_name))
                        except OSError:
                            pass
            except Exception as e:  # noqa: BLE001
                res["error"] = f"{type(e).__name__}: {e}"
                log(f"{cid}: 失败 —— {res['error']}")
    finally:
        if cvar is not None:
            try:
                cvar.restore()
            except Exception as e:  # noqa: BLE001
                log(f"恢复控制台变量出错：{e}")
        if con is not None:
            try:
                con.send("quit")
            except Exception:  # noqa: BLE001
                pass
        if proc is not None:
            try:
                proc.wait(timeout=15)
            except Exception:  # noqa: BLE001
                try:
                    proc.terminate()
                except Exception:  # noqa: BLE001
                    pass
        if con is not None:
            con.close()
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:  # noqa: BLE001
                pass
        try:
            if cfg_backup is not None:
                with open(cfg_path, "wb") as fh:
                    fh.write(cfg_backup)
            elif os.path.isfile(cfg_path):
                os.remove(cfg_path)
        except OSError as e:
            log(f"还原 GSI 配置失败：{e}")
        try:
            if copied_dem and not dem_already_existed and os.path.isfile(game_dem):
                os.remove(game_dem)
        except OSError:
            pass

    # ---- 拼片：所有成功段按时间顺序拼成一个整片 ----
    combined = ""
    ok_mp4s = [r["mp4"] for r in results
               if r.get("mp4") and not r.get("error") and os.path.isfile(r["mp4"])]
    if ok_mp4s:
        combined = os.path.join(out_dir, f"{task.get('match_id') or 'dota'}_highlights.mp4")
        try:
            combine_mp4s(ffmpeg, ok_mp4s, combined, work_dir)
            log(f"拼片完成：{len(ok_mp4s)} 段 → {combined}")
        except Exception as e:  # noqa: BLE001
            log(f"拼片失败（单段 mp4 仍在）：{e}")
            combined = ""

    out_results = os.path.join(out_dir, "result.json")
    with open(out_results, "w", encoding="utf-8") as fh:
        json.dump({"match_id": task.get("match_id"), "combined": combined, "clips": results},
                  fh, ensure_ascii=False, indent=2)
    ok = sum(1 for r in results if r["mp4"] and not r["error"])
    log(f"收尾完成：成功 {ok}/{len(results)} 段，结果在 {out_results}")
    return 0 if ok == len(results) and ok > 0 else 1


def tempfile_dir() -> str:
    import tempfile
    return tempfile.gettempdir()


if __name__ == "__main__":
    sys.exit(main())
