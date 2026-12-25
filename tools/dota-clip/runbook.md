# dota-clip 集锦录制包（runbook）

本目录是**一场比赛的高光集锦录制任务**：在装有 Dota 2 的 Windows 电脑上，用游戏自身
「离线回放 + 逐帧录制」把任务里选好的高光片段导出成 mp4，并拼成一个整片。
不注入进程、不模拟键鼠、不改游戏文件；只通过 Dota 2 自带的 TCP 控制台端口（`-netconport`）、
GSI 状态推送和 ffmpeg 干活。

> 普通用户看 §0 就够了；有 shell 的 coding agent 照 §2 起照做，不要跳步、不要改写脚本。

## 0. 最简单：双击 `START.cmd`

1. 把整个包里**所有文件解压到同一个文件夹**（不要只拖出来一个）。
2. 双击 `START.cmd`。它会依次：找任务文件 → 找 Python → 预检（不启动游戏）→
   按任意键开始 → 自动启动 Dota 2、逐段录制、转码、拼片 → 打开 `clips\` 目录。
3. 录完的结果在 `clips\` 里：`<比赛ID>_highlights.mp4` 是拼好的整片，`h01.mp4 …` 是各分段。

前置条件（缺一项 START.cmd 会给出中文提示并停住）：

| # | 条件 | 说明 |
|---|---|---|
| 1 | Windows 本机 | WSL / 容器 / 远程主机不行，必须碰得到本机 Steam 与 Dota 2 |
| 2 | Python 3.8+ | 优先用包里的 `runtime\python.exe`（若随包带了），否则本机 `py -3` / `python` |
| 3 | 已安装并登录过 Steam + Dota 2 | `capture.py` 自动从注册表与 `libraryfolders.vdf` 找 `dota2.exe`；找不到时用 `--dota2` 指定 |
| 4 | ffmpeg | PATH 里，或放在包目录（`ffmpeg.exe` / `ffmpeg\ffmpeg.exe`） |
| 5 | 当前**没有** `dota2.exe` 在运行 | 脚本会检测并退出；请先关掉自己开的客户端，不许强杀 |
| 6 | 磁盘够 | TGA 临时帧约 `fps × 1920 × 1080 × 4` 字节/秒（≈ 0.46 GB/秒），**每段转完即删**；脚本会自己算并拒绝 |

## 1. 包里有什么

| 文件 | 用途 |
|---|---|
| `START.cmd` | 双击入口（自动找任务 / Python / 预检 / 录制 / 收尾暂停） |
| `<比赛ID>.clip.json` | 录制任务：每段的时间（`t0/t1`、`net_tick0/1`）、镜头、字幕（`caption`）与解说文案（`narration`） |
| `capture.py` | 录制器（单文件、仅标准库；Windows / Python 3.8+） |
| `runbook.md` | 本说明 |
| `<比赛ID>.candidates.json` | （可选）本场全部候选片段清单，方便看判定；`capture.py` 不读它 |

## 2. 命令行 / agent 执行步骤

1. 把包解压到同一个目录（例如 `%USERPROFILE%\Downloads\dota-clip\`）。
2. 预检（**不启动游戏**）：
   ```
   python capture.py <任务文件>.clip.json --dry-run
   ```
   期望：打印 `dota2` / `ffmpeg` / 片段清单（`h01 …`），退出码 0。
   若说找不到 dota2.exe / ffmpeg → 用 `--dota2` / `--ffmpeg` 给路径，别自己猜。
3. 正式录制：
   ```
   python capture.py <任务文件>.clip.json --out clips
   ```
   - 会弹出 Dota 2 窗口（**正常，别关**）。脚本录完会自动退出游戏、还原改过的设置。
   - 期望收尾行：`拼片完成：N 段 → …\clips\<比赛ID>_highlights.mp4` 与
     `收尾完成：成功 N/N 段，结果在 …\clips\result.json`
   - 产物：`clips\h01.mp4…`、`clips\<比赛ID>_highlights.mp4`、`clips\result.json`
4. 把 `result.json` 里的 `combined` 与每段 `id / kind / mp4 / frames / error` 报给用户；有 `error` 就贴原文。

## 3. 脚本内部在等什么（判定标志；不要自己另加步骤）

| 阶段 | 等的东西 | 超时 |
|---|---|---|
| 起游戏 | TCP 控制台端口可连 + `echo dota_clip_ready` 回显 | 180s（`--startup-timeout`） |
| GSI 连通 | `playdemo replays/<id> timescale=1` 后 GSI 上报 `map.clock_time` | +60s |
| 跳转 | 控制台行 `Demo Skipping finished at tick`（`demo_gototick` 要的是 **demo tick** = `net_tick − net_tick_offset`） | 90s |
| 录制开始 | `Started recording movie:` | 30s |
| 录满 | TGA 帧数 ≥ 暂停帧 + 预卷帧（1.5s）+ 片段帧数 | (预卷+时长)/0.35 + 60s |
| 录制结束 | `endmovie` 后出现 `Finishing movie:`，或 TGA 数 / WAV 大小稳定 1.5s | 120s |

录满后按帧裁剪（去掉暂停帧与预卷），ffmpeg 把 `caption` 烧成画面底部字幕（无 TTS 旁白），
H.264 + AAC。所有段转完后用 concat 拼成整片。

## 4. 失败分支

| 现象 | 处理 |
|---|---|
| 退出码 2 +「找不到 dota2.exe」 | 用 `--dota2 "<…\game\bin\win64\dota2.exe>"`，或确认 Steam 库里有 Dota 2 |
| 「检测到 dota2.exe 正在运行」 | 先关游戏；**不要** taskkill |
| 「下载回放失败（可能已过期或不可解析）」 | 这场回放取不到了；若本地已有 `<比赛ID>.dem`，放到任务同目录或 `%TEMP%\dota-clip\` 再跑 |
| 起游戏 / GSI 超时 | 多半是 Steam 没登录、客户端在更新、或窗口被拦。手动开一次 Dota 2 确认能进主菜单，再重试 |
| `result.json` 某段有 `error` | 其它段照常完成；把 `error` 原文给用户；重跑同一命令即可（已成的段会重录） |
| 脚本被中途关掉、游戏没退 | 手动关掉 Dota 2；下次跑脚本会重写临时 GSI 配置并在结束时删掉 |
| 回放是 zstd 压缩的（日志有「回放是 zstd 压缩的」） | 本机没装 `zstd` 命令时脚本会把原始回放按 `.dem.bz2` 交给 Dota 客户端自己解；若客户端读不出，装一个 `zstd` 后重跑即可 |

## 5. 安全边界（必须遵守）

- 只运行本目录的 `capture.py`，**不要改写、截断、重写它的逻辑**。
- 只碰这几样：`game/dota/replays/<本次>.dem`（脚本拷入、结束删）、
  `game/dota/cfg/gamestate_integration/gamestate_integration_d2clip.cfg`（脚本写、结束删）、
  `game/dota/movie/` 下本次前缀 `h01…` 的帧（脚本录、转完删）、`%TEMP%\dota-clip\`、`--out` 目录。
  游戏目录里其它文件一律不动。
- 录制期间会临时改 Dota 2 设置，正常收尾全部还原：控制台变量（`fps_max` 等，退出前逆序恢复并回读确认）、
  启动参数 `-w/-h/-windowed` 改的分辨率；设置文件（`game/dota/cfg` 与
  `Steam/userdata/<id>/570/{local,remote}/cfg` 下的 video.txt / config.cfg 等）录前拍快照，
  等游戏进程完全退出后再覆盖回去（日志有「已还原 Dota 2 设置文件」才算走完）。
- 不强杀正在运行的 `dota2.exe`；不留下改过的设置。
- 不联网上传任何东西（脚本只下载任务里给的 dem 地址）。

## 6. 参数（可选）

| 参数 | 用途 |
|---|---|
| `--dota2 <path>` / `--ffmpeg <path>` | 显式指定路径 |
| `--out <dir>` | 输出目录（默认 task 同目录的 `clips/`） |
| `--max-clip-seconds N` / `--max-clips N` / `--max-total-seconds N` | 按要求收窄（默认用 task.json 的 `limits`） |
| `--no-subtitle` | 不烧字幕 |
| `--keep-tga` | 保留 TGA 帧（默认转完就删） |
| `--perfectworld` | 国服客户端加 `-perfectworld` |
| `--no-size` | 启动不传 `-w/-h/-windowed`（分辨率问题时的退路） |
| `--netcon-port P`（默认 2121） / `--gsi-port P`（默认 2122） | 端口冲突时换 |

## 7. 产物

```
clips/
  h01.mp4 …                     每段一个 mp4（H.264 + AAC；字幕已烧进画面）
  <比赛ID>_highlights.mp4       所有成功段按时间顺序拼好的整片
  result.json                   {"match_id": …, "combined": "<整片路径>",
                                  "clips": [{"id","kind","mp4","frames","error"}, …]}
```

`task.json` 里每段的 `label` / `caption` 是插件侧按数据事实写好的「为什么切这一段」；
脚本只负责把 `caption` 烧成画面底部字幕（没有语音旁白）。
