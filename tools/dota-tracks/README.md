# dota-tracks —— 录像解析器（替代 Java 的 Snap/Dump/Eco/Fine）

从 Dota 2 录像（`.dem`）一次导出全部解析产物：逐帧状态、血量/装备快照、眼位、
战斗日志、团队视野。产物与 Java 四个 class 的格式一致，因此
`dota_fight_html.read_fine()` / `dota_replay_parse.*` 不需要改动。

## 为什么有这个东西

原先团战复盘与战报都依赖 Java：

- 需要 JRE（`openjdk-21-jre-headless`，约 159 MB）
- 需要手动把 `classes/` 与 `lib/` 放进引擎目录，其中 `Fine.class` 还得自己找
- 插件市场安装的用户基本配不起来

本工具用 Rust 写（[gem](https://pypi.org/project/gem-dota/) 的 `gem-core` 解析内核），
编译成**静态单文件**，用户端零配置：不需要 JRE，不需要引擎目录，不需要 `classes/`。

## 二进制

| 平台 | 文件 | 大小 | 链接方式 |
|---|---|---|---|
| Linux x86_64 | `bin/dota-tracks-linux-x64` | 1,356,544 B | `static-pie`（musl），`ldd` = `statically linked` |
| Windows x86_64 | `bin/dota-tracks-windows-x64.exe` | 1,222,144 B | 仅依赖 `KERNEL32/msvcrt/ntdll`（系统自带） |

两个都是 `panic=abort + lto + strip`，没有任何第三方运行库。
（接视野之前是 877 KB / 735 KB；涨的是 gem 的 `EntityCollectors`，
它的 `visibility` 方法是 `pub(super)`，外部拿不到，只能挂整包再挑一个字段用。
再加 `econ.csv` 又长了约 24 KB；第二批（`meta.json`/`lane.csv`/combat 新键/
转发采集器回调/APM 与聊天轮盘）又长了约 65 KB / 66 KB。）

已验证：

- Linux 版在 `alpine`（无 glibc）容器里可直接运行
- Windows 版在 Windows 上对真实 `.dem` 跑通（38 MB dem，1.9 秒 / 6460 行经济快照）
- **两个平台的六个产物 md5 完全一致**（同一份 38 MB dem 交叉验证），可复现

代价：一次解析从 4.9 秒涨到 **9.1 秒**，峰值内存 149 → 167 MB
（60 MB dem、stride=2、五个产物全出）。团战复盘是离线任务，这个量级没问题。

## 用法

```bash
dota-tracks <demo> [stride_ticks=1] [--out 目录] [--no-fine]
```

`stride_ticks` 是最小采样间隔（tick）。实测录像的 tick 增量为 2，
所以 `stride=1` 得到 **1/15 秒**，`stride=3` 得到约 0.13 秒（Java Fine 是 0.1 秒）。

`--no-fine`：跳过逐帧导出，**不创建 `fine.csv`**。只看战报时用它省 80 MB
（实测 9.1 秒 → 7.3 秒、167 MB → 108 MB）。留一个空的 `fine.csv` 会让缓存逻辑
以为已有逐帧数据，之后要看回放时永远不会自动补，所以必须是「不创建」而不是「创建空文件」。

两种输出：

- **不给 `--out`**：stdout 出一份 `fine.csv`，`t,tick,pid,name,hp,maxHp,mp,maxMp,lvl,alive,x,y`。
  插件走的就是这条路（`run_tracks`），前端 `read_fine` 零改动。
- **给 `--out 目录`**：一次解析写出九个文件，替掉 Java 的 Snap / Dump / Eco / Fine：

  | 文件 | 内容 | 采样 |
  |---|---|---|
  | `fine.csv` | 逐帧状态 | 按 `stride` |
  | `hp.csv` | 状态快照（带实体句柄，含幻象） | 每 63 tick = 2.1 秒 |
  | `items.csv` | 装备栏快照（带实体句柄，含幻象） | 同上 |
  | `econ.csv` | 经济 / 补刀 / 净资产 / 买活 / K-D-A | 同上 |
  | `ward.csv` | 眼位 | 事件触发 |
  | `combat.jsonl` | 战斗日志 | 事件触发 |
  | `visibility.csv` | **团队视野掩码**：谁被对面看见了 | 状态变化时 |
  | `meta.json` | 整场/整人附加数据（时钟、PlayerResource 计数器、选人、符文、买活、眼位离场、聊天事件、赛后元数据、出门装） | 解析结束一次性写出 |
  | `lane.csv` | 前 10 分钟分路采样（每人每秒的 OpenDota 地图格子） | 每秒 |

- stderr：诊断信息（耗时、tick 间隔分布、幻象数量）

退出码：0 成功，2 参数缺失，1 解析失败。

## 一条硬约定：导出端不做取舍

导出器只负责**如实记录**，一个实体一行，一个事件一条，它看到什么写什么：

- `hp.csv` 里同一 tick 的本体、幻象、分身**各占一行**，靠 `pid`（实体句柄）区分。
  「哪条是本体」需要跨采样点才知道，单帧判断不了（满血幻象的 maxHp 与本体相同）。
  分析层 `_read_hp` 才按句柄分组、取「曾经达到的最大 maxHp」最高者为本体。
- `combat.jsonl` 里 `XP` / `GOLD` / `PURCHASE` 之类下游不分支的事件照写不误。
  过滤发生在 `build_fight_block`，那里只认阵亡/控制/技能/道具四类。

这么分的理由：导出端一过滤，分析层就再没有补救的余地；而导出端多写几行
只是文件大一点（用户明确接受），信息丢了就是永久丢了。

**降采样同理**：`hp.csv` 固定 2.1 秒一采，比这更稀就没法在分析层「抽一半」
而不失真。喂给模型的密度由 `build_fight_block(density=...)` 决定，导出器不管。

⚠️ 快照是**全局对齐**的：每 63 tick 把所有实体的当前状态一起拍一张。
若让每个实体按自己的相位采，汇出来各英雄的时刻互相对不上，LLM 块里
每行只剩三四个英雄（读起来像有人掉线）。间隔判据用「与上次相差」而不是
`net_tick % 63 == 0` —— 录像 tick 增量是 2，全是偶数的序列碰不到奇数模数，
采样率会莫名掉一半。

### `visibility.csv` 的两列是「观察方」，不是「他自己的队伍」

```
t,player_id,hero,entity_index,entity_serial,radiant,dire
86.33,3,npc_dota_hero_jakiro,1459,730,visible,hidden
```

`radiant` / `dire` 是这一位**在天辉 / 夜魇视野掩码里的状态**。上面这行
（`player_id=3`，天辉）表示：自己队伍看得见他，夜魇看不见。

**要回答「他有没有被敌方看见」，必须按他的队伍取对面那一列** ——
0–4 天辉看 `dire`，5–9 夜魇看 `radiant`。这个换算**故意不放在导出端**：
写死在汇出那一刻，遇到换边、非十人局、或某个玩家中途离座就整个反过来，
而且反了不会有任何报错。

这份数据还有一层噪声要处理：实测同一 `entity_serial`（实体没重建）里
**45% 的翻转间隔不到 1 秒**，成对出现（visible 0.2 秒又翻回 hidden）。
玩家卡树的视野变化没这么快，这是掩码逐包更新的抖动。分析层
`dota_replay_parse._VIS_MIN_HOLD`（1.5 秒）负责滤掉它 ——
不滤会把「暴露 3 次」写成「暴露 25 次」，一次绕后说成一直在明处。

### `items.csv` 写的是物品类名，不是 key

```
t,pid,handle,hero,item1,...,item9
106.6,1,1341,CDOTA_Unit_Hero_Rubick,CDOTA_Item_Tango,CDOTA_Item_Observer_Ward,...
```

导出端只给**实体类名**，不用 Java 那种 `blinkdagger` / `blade_mail` 混写的 key。
转换在分析层 `_item_key()` 做（去 `CDOTA_Item_` 前缀 + 转小写），
因为那边才有中文名表、`_normalize_item_key` 和旧名别名。
下划线**保留到 `_normalize_item_key` 才抹** —— 提前抹会让 `blade_mail` 和
`blademail` 的差别提前消失，别名表就查不到了。

`handle` 列与 `hp.csv` 同义：幻象也是 `CDOTA_Unit_Hero_*`，装备栏空或复制，
一场齐天大圣能刷出两万多行。分析层 `main_hero_handles()`（判据与血量表完全一致）
用它剔掉幻象，只留本体。

### `econ.csv`：经济数据全在 `CDOTA_DataRadiant` / `CDOTA_DataDire` 上

```
t,game_t,tick,pid,team,team_slot,nw,earned_gold,earned_xp,last_hits,denies,
reliable,unreliable,gold_spent_buyback,creep_gold,hero_gold,neutral_gold,
building_gold,other_gold,comeback_gold,gold,kills,deaths,assists,streak
```

英雄实体上**没有**金钱与补刀，`CDOTA_PlayerResource` 上只有等级与 K/D/A。
经济计数在 `m_vecDataTeam.{team_slot:04d}.*` 里，K/D/A 在
`m_vecPlayerTeamData.{pid:04d}.*` 里 —— 两套索引不是一回事，所以两个都要读：
`team_slot` 是「队内第几个」，`pid` 是全局玩家号。

**列的含义**

| 列 | 含义 |
|---|---|
| `nw` | 净资产（`m_iNetWorth`），已含装备价值 |
| `earned_gold` | 全局累计赚取，买装备不会让它掉 |
| `gold` | 手上的钱 = `reliable + unreliable`，买东西会掉 |
| `last_hits` / `denies` | 补刀 / 反补 |
| `gold_spent_buyback` | 累计买活花费，只在买活那一下跳变 |
| `creep_gold` … `comeback_gold` | 收入分项（小兵/英雄/野怪/建筑/其他/翻盘金） |
| `kills` / `deaths` / `assists` / `streak` | K/D/A 与当前连杀 |

**⚠ `game_t` 不是 `t`**。`t` 是录像里的绝对时间（net_tick / 30），`t=0` 时刻还在选人加载；
`game_t` 才是「比赛进行到第几秒」，等于 `t − start_offset`，`start_offset` 取游戏时钟的
`game_start_time_s`（`CDOTAGamerulesProxy.m_pGameRules.m_flGameStartTime`，落在 net_tick 轴，
本场 165.87 秒；`meta.json` 的 `clock.start_offset` 同值）。**旧算法**「最后一个
net_tick − duration_s」把录像结尾的赛后结算尾段（实测约 145 秒）也算成了比赛时间，
`game_t` 整体偏早 —— 已废弃，只在拿不到游戏时钟时才退回。

修正后对照 OpenDota（9073189779）：第 5/10/15/19 分钟的 `earned_gold` 与 `gold_t` 差 ≤2
（采样边界）、`last_hits` 与 `lh_t`、`earned_xp` 与 `xp_t` 逐点相等。

**GPM / XPM 没有直接给**，因为那是「取数的人」该定的口径，而这里有两个坑：

1. **`earned_xp` 在 30 级封顶 64400**，满级后不再增长 → 满级玩家的 XPM 必然偏低。
   同一场实测：没满级的 7 人 XPM 与 OpenDota 一个数不差，满级的 3 人偏低 5–10%。
2. 英雄实体上的 `m_iCurrentXP` **每次升级归零**，拿它算 XPM 会算出锯齿，别用。

**与 OpenDota 对过账**（match 9089983688，10 人全量）：
`nw` / `last_hits` / `denies` **一个数都不差**；`earned_gold ÷ game_t` 得到的
GPM 与 `gold_per_min` 一致（Axe 70284 ÷ 37.02 分 = 1898.9 vs 1898）。

买活另有 `combat.jsonl` 里的 `DOTA_COMBATLOG_BUYBACK` 事件，但 `atk` 是空的
—— 买活事件的攻击者是空实体，玩家只能从 `value` 取（值是 `pid`）。
两份数据可以互相校验：本场 2 条事件，对上 `gold_spent_buyback` 只有 2 个人非零。

## 第二批产物：`meta.json` 与 `lane.csv`（2026-12-21）

第一批补团战/分路时只用了老的五个产物；有一批 OpenDota 字段老产物里没有原料
（控制时长、参团率、技能加点、神符、堆野、买活、选人、眼位离场、金币/经验来源、
逐事件幻象标志……）。第二批把导出器扩了：**`EntityCollectors` 的回调补齐**
（原来只转发实体/包末，没转发 `on_combat_log` / `on_chat_event` / `on_game_end`，
所以 gem 采集到的 `players.total_stuns`、`runes`、`buybacks`、`draft`、`ward_events`、
`interval_players` 全是空/默认值），解析结束后把 `finish_for_match` 的整包记录
写进 `meta.json`；另外每秒采一次前 10 分钟的分路格子写 `lane.csv`。

### `meta.json` 段说明

| 段 | 内容 |
|---|---|
| `clock` | `duration_s` / `game_time_s` / `opendota_start_s` / `combat_log_start_s` / `game_start_time_s` / `net_tick_offset` / `game_start_tick` / `start_offset` / `last_tick` / `post_game_tick` / `pre_game_duration`（来自 `CMsgDotaMatch`） |
| `players[10]` | 按 pid（0-9）：`teamfight_participation` / `firstblood_claimed` / `camps_stacked` / `creeps_stacked` / `obs_placed` / `sen_placed` / `rune_pickups` / `tower_kills`（来自 `CDOTA_PlayerResource` 终局计数与 `m_flTeamFightParticipation`）；`actions` / `actions_per_min`（`CDOTAUserMsg_SpectatorPlayerUnitOrders` 按 `order_type` 计数；APM = `floor(指令总数 / (duration + pre_game_duration) × 60)`，与 OpenDota 的 `actions` 字典和 `actions_per_min` 逐人相等）；`stuns_log` / `total_hero_damage` / `total_hero_healing` / `total_deaths`（战斗日志累计，仅供对照） |
| `team_slots` | `[team, team_slot, pid]` 映射 |
| `draft` | gem `DraftCollector` 的原始选人/禁用事件（读 GameRules 的 Selected/Banned 槽位；本局 Turbo 只看到 ban 槽位初始值，**不是** OpenDota 的 picks_bans） |
| `runes` | 符文生成与去向（`spawn_tick` / `rune_type` / `outcome` / `player_id` / `used_tick`） |
| `buybacks` | 买活花费（`m_iGoldSpentOnBuybacks` 跳变） |
| `ward_events` | 眼位放置与离场：`player_id`（放置者）/ `type`（observer/sentry）/ `tick` / `x,y`（世界坐标）/ `expires_tick` / `killed_tick` / `killer`（拆眼者）/ `left_attacker` |
| `chat` | 文字聊天（`tick` / `player_slot`（0-9）/ `channel` / `text`） |
| `chat_events` | 结构化聊天事件（`tick` / `raw_s`（tick_start_raw_s）/ `type`（`DotaChatMessage` 枚举值）/ `value` / `p1..p5`）；**符文拾取是 `type == 22`**，`value` 是符文类型、`p1` 是 pid |
| `chat_wheels` | 聊天轮盘（`CDOTAUserMsg_ChatWheel`，gem 没解这条消息，导出器用 `wants_inner_message`/`on_inner_message` 自己解）：`tick` / `raw_s` / `pid` / `key`（`chat_message_id`）；OpenDota 的 chat 条目 `type="chatwheel"` |
| `meta_players[10]` | 赛后元数据 `CDotaMatchMetadata`：`ability_upgrades`（技能加点顺序，与 OpenDota 的 `ability_upgrades_arr` 逐人相等）、`stun_duration`（= OpenDota 的 `stuns`，逐人相等）、`observer_wards_placed` / `sentry_wards_placed` / `camps_stacked` / `wards_dewarded` / `level_up_times` |
| `picks_bans` | 赛后总结 `CMsgDotaMatch.picks_bans`（与 OpenDota 的 `picks_bans` 完全相等） |
| `starting_items` | 出门装（开局装备栏读到的初始物品，`game_time_s` 约 −59；OpenDota 的 `purchase_log` 把它们记在开赛前） |
| `pauses` | 暂停区间（回放 tick） |

### `lane.csv`

`t,pid,x,y` —— 前 10 分钟（`LANE_WINDOW_S = 600`）每人每秒一个 OpenDota 地图格子
（`LaneSample::cell()`，含 OpenDota 的 round 规则）。分析层据此复算
`lane` / `lane_role` / `is_roaming`（实测 9073189779 与 OpenDota 10/10 相等）。

### 时间轴统一（同一轮补的）

修了一个第一批之前就存在的轴偏差：`ward.csv` / `visibility.csv` / `fine.csv`
的 `t`（以及 fine 的 `tick` 列）原来按**回放 tick**写（`tick/30`），而 `hp.csv` /
`econ.csv` / `combat.jsonl` 按 **net tick（引擎时间轴）**写 —— 两者差
`net_tick_offset`（本场 590 tick = 19.67 秒）。现在三者的 `t` 都加上了这个偏移，
全部产物同轴：ward 首条 133.3 与 combat 的守卫 ITEM 施放 133.33 对齐；
visibility 首行 105.93 与 hp 首行 106.0 对齐；`dota_fight_html.calibrate(fine, combat)`
的 OFF 从约 19.6 变成 −0.1（34 票）。下游 `read_wards` / `read_visibility` 不用改。

`meta.json` 里的事件 tick 仍是回放 tick，由分析层用 `clock.net_tick_offset` /
`clock.start_offset` 换算。

### `combat.jsonl` 第二批新增键

老字段 `t/type/atk/tgt/inf/val/at/tt/mdur/src` 不变，行尾追加（缺省不写）：

| 键 | 含义 |
|---|---|
| `tick` | 回放 tick（**所有行都有**） |
| `g` | 比赛秒（`game_time_s`；没有的条目用回放时钟按 tick 换算） |
| `ai` / `ti` | `attacker_is_illusion` / `target_is_illusion`（只在为真时写） |
| `stun` | `stun_duration`（只在 >0 时写） |
| `wl` | `will_reincarnate`（只在为真时写） |
| `gr` / `xr` | GOLD / XP 事件的原因码（只在对应事件写，0 也写） |
| `rt` | `PICKUP_RUNE` 的符文类型（只在符文事件写） |
| `vn` | `PURCHASE` 的物品 key（`value_name`，只在购买事件写） |
| `dt` | 伤害类型（`physical`/`magical`/`pure`/`others`，只在有值时写） |
| `al` | 技能等级（只在 >0 时写） |

另外 `PICKUP_RUNE` 事件以前 `t=0`（聊天事件派生、没有时间戳），现在 `t` 用
`g + start_offset` 落到引擎时间轴，`g` 是比赛秒。

**对照 OpenDota 9073189779（已解析基准）**：`damage` / `damage_inflictor` /
`damage_targets` / `hero_hits` / `max_hero_hit` / `damage_taken` /
`damage_inflictor_received` / `ability_uses` / `item_uses` / `killed` / `killed_by` /
`kill_streaks` / `multi_kills` / `gold_reasons` / `xp_reasons` / `actions` 全部 10/10 相等
（逐事件幻象标志替代了第一批按 `modifier_illusion` 窗口的近似）；
`actions_per_min` 10/10 相等；`purchase_log` 序列 10/10 相等（时间差 ≤0.6 秒）；
`runes_log` 10/10 相等（用 `raw_s − opendota_start_s` 对齐 OpenDota 的整秒口径）；
`obs_left_log` / `sen_left_log` 10/10 相等（`attackername` 是拆眼者）；`picks_bans` 完全相等；
`chat` 2 条聊天轮盘（time/slot/key）完全相等。

**没解到的**：`party_size`（匹配分组信息只存在于平台侧，DEM 本身没有）。

## 与 Java Fine 的差异（实测，同场 9079515339）

坐标、血量、蓝量与 Java 逐点一致（中位差 0.00，p95 0.10，来自 Java `%.1f` 截断）；
`dota_fight_html.build()` 同窗口统计逐项相同（heroes 10 / spells 252 / frames 3501）。

已知差异：

1. **幻象比 Java 多**：`--out` 的 `hp.csv` / `fine.csv` 都含全部实体。前端
   `read_fine` / `_read_hp` 各自挑本体，多数点一致；`monkey_king` / `juggernaut`
   这类分身多的英雄有少量帧会选到不同分身（中位仍为 0）。
2. `pid` 列是实体 handle（Java 是玩家 ID）。前端不读这一列，但分析侧靠它认本体。
3. `combat.jsonl` 比 Java 少 `MODIFIER_STACK_EVENT` / `CRITICAL_DAMAGE` /
   `ABILITY_TRIGGER` 三类（gem 的事件枚举里没有），约占 4%；
   这三类在 `build_fight_block` 里本来就没有分支，不影响数据块。
4. `ward.csv` 比 Java 少约四分之一（48 vs 63）。原因未查明，不影响结论
   —— 视野段本来就只作地理参考。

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
