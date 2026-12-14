# dota-tracks —— 轨迹导出器（替代 Java Fine）

从 Dota 2 录像（`.dem`）导出英雄逐 tick 状态，输出与 Java `Fine.class` 的
`fine.csv` **完全同格式**，因此 `dota_fight_html.read_fine()` 不需要任何改动。

## 为什么有这个东西

原先团战回放依赖 Java：

- 需要 JRE（`openjdk-21-jre-headless`，约 159 MB）
- 需要手动把 `classes/` 与 `lib/` 放进引擎目录，其中 `Fine.class` 还得自己找
- 插件市场安装的用户基本配不起来

本工具用 Rust 写（[gem](https://pypi.org/project/gem-dota/) 的 `gem-core` 解析内核），
编译成**静态单文件**，用户端零配置。

## 二进制

| 平台 | 文件 | 大小 | 链接方式 |
|---|---|---|---|
| Linux x86_64 | `bin/dota-tracks-linux-x64` | 877,280 B | `static-pie`（musl），`ldd` = `statically linked` |
| Windows x86_64 | `bin/dota-tracks-windows-x64.exe` | 734,720 B | 仅依赖 `KERNEL32/msvcrt/ntdll`（系统自带） |

两个都是 `panic=abort + lto + strip`，没有任何第三方运行库。

已验证：

- Linux 版在 `alpine`（无 glibc）容器里可直接运行
- Windows 版在 Windows 上对真实 `.dem` 跑通（177,550 行 / 0.67 s）

## 用法

```bash
dota-tracks <demo> [stride_ticks=1]
```

`stride_ticks` 是最小采样间隔（tick）。实测录像的 tick 增量为 2，
所以 `stride=1` 得到 **1/15 秒**，`stride=3` 得到约 0.13 秒（Java Fine 是 0.1 秒）。

- stdout：CSV，`t,tick,pid,name,hp,maxHp,mp,maxMp,lvl,alive,x,y`
- stderr：诊断信息（耗时、tick 间隔分布、幻象数量）

退出码：0 成功，2 参数缺失，1 解析失败。

## 与 Java Fine 的差异（实测，同场 9079515339）

坐标、血量、蓝量与 Java 逐点一致（中位差 0.00，p95 0.10，来自 Java `%.1f` 截断）；
`dota_fight_html.build()` 同窗口统计逐项相同（heroes 10 / spells 252 / frames 3501）。

已知差异：

1. **`lvl` 是终局等级**（每个 tick 同一个值），比 Java 的逐时刻等级高 1~2 级。
   `read_fine` 取每个英雄最后出现的等级，所以显示会差 1~2 级；位置不受影响。
   逐时刻等级需要从 `CDOTA_PlayerResource.m_vecPlayerTeamData.N.m_iLevel` 读，尚未实现。
2. **幻象**：输出包含所有 handle（含幻象），数量比 Java 多。前端靠 `alive` 与
   `maxHp` 判据挑本体，多数点一致；`monkey_king` / `juggernaut` 这类分身多的英雄
   有少量帧选到不同分身。
3. `pid` 列是实体 handle（Java 是玩家 ID）。前端不读这一列。

## 重编

依赖 `gem-core`（gem 的 Rust 内核）。当前 `Cargo.toml` 用的是 path 依赖：

```toml
gem-core = { path = "../gem_dota-0.16.0/crates/gem-core" }
```

从 PyPI 下 sdist 解压即可得到 `crates/gem-core`：

```bash
curl -LO https://files.pythonhosted.org/packages/5a/d6/c431308f1f301523cf7f93cac08fb1c13d20f6c506c8b9ae9de1bc4905f1/gem_dota-0.16.0.tar.gz
tar xzf gem_dota-0.16.0.tar.gz
# 放到与 dota-tracks 同级，保持 Cargo.toml 里的相对路径
```

Linux（musl 静态）：

```bash
rustup target add x86_64-unknown-linux-musl
apt install -y musl-tools
CARGO_TARGET_X86_64_UNKNOWN_LINUX_MUSL_LINKER=musl-gcc \
  cargo build --release --target x86_64-unknown-linux-musl
```

Windows（在 Linux 上交叉编译）：

```bash
rustup target add x86_64-pc-windows-gnu
apt install -y gcc-mingw-w64-x86-64
RUSTFLAGS='-C target-feature=+crt-static' \
  cargo build --release --target x86_64-pc-windows-gnu
```

`RUSTFLAGS` 那行不能省，否则会依赖 `libgcc_s_seh-1.dll` 与 `libwinpthread-1.dll`。

版本要求：rustc 1.85+（gem-core 是 edition 2024）。实测 rustc 1.100.1 通过。
