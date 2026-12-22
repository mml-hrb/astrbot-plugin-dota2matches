//! 验证：gem-core 能否按任意 tick 粒度采样英雄位置（替代 Java Fine 的 0.1 秒）。
//!
//! 用法:
//!   dota-tracks <demo> [stride_ticks=1]
//!
//! stride_ticks 是最小采样间隔（tick）。实测本机 dem 的 tick 增量为 2，
//! 所以 stride=1 得到 1/15 秒，stride=3 得到约 0.13 秒。

use std::collections::HashMap;
use std::io::{BufWriter, Write};
use std::path::PathBuf;
use std::process::ExitCode;
use std::time::Instant;

use gem_core::binary::InnerMessage;
use gem_core::collectors::{EntityCollectors, MatchCollectorRecords};
use gem_core::proto::{
    CdotaUserMsgChatWheel, CdotaUserMsgSpectatorPlayerUnitOrders, EDotaUserMessages,
};
use gem_core::replay::{ChatEvent, EntityReplayState, Replay, ReplayObserver, parse_replay_file};
use gem_core::schema::{FieldPath, FieldValue, SendTableSchema};
use gem_core::state::combat_log::CombatLogEntry;
use gem_core::state::entities::{Entity, EntityOp, resolve_field};
use prost::Message;

const TICKS_PER_SECOND: f64 = 30.0;
const CELL_SIZE: f64 = 128.0;
/// hp/items 这类「状态快照」的采样间隔，取 Java Snap 的 2.1 秒 —— 团队里
/// 所有降采样（`build_fight_block` 的 brief 模式抽稀一半）都以它为基准，
/// 比它更稀就没法在分析层「抽一半」而不失真了。导出端只保证够细，
/// 至于喂给模型多少，是分析层的事。
/// Dota 2 是 30 tick/秒，63 / 30 = 2.1 秒。
const SNAPSHOT_TICKS: u32 = 63;

/// `CDOTA_DataRadiant` / `CDOTA_DataDire` 上按人存的计数器，
/// 路径是 `m_vecDataTeam.{team_slot:04d}.{field}`。
///
/// 这些字段**只在这个实体上有**：英雄实体上没有金钱与补刀，`CDOTA_PlayerResource`
/// 上只有等级和 K/D/A。顺序与 `EconRow::v` 一一对应，改这里必须同步改写入端。
const ECON_FIELDS: [&str; 14] = [
    "m_iNetWorth",
    "m_iTotalEarnedGold",
    "m_iTotalEarnedXP",
    "m_iLastHitCount",
    "m_iDenyCount",
    "m_iReliableGold",
    "m_iUnreliableGold",
    "m_iGoldSpentOnBuybacks",
    "m_iCreepKillGold",
    "m_iHeroKillGold",
    "m_iNeutralKillGold",
    "m_iBuildingGold",
    "m_iOtherGold",
    "m_iComebackGold",
];

/// `CDOTA_PlayerResource` 上按人存的 K/D/A 与连杀，路径是
/// `m_vecPlayerTeamData.{pid:04d}.{field}`。
const KDA_FIELDS: [&str; 4] = ["m_iKills", "m_iDeaths", "m_iAssists", "m_iStreak"];

/// 队伍数据的槽位数上限。正常 5 人，自定义模式可能更多，建宽一点省得越界。
const MAX_TEAM_SLOTS: usize = 16;

fn as_f64(v: &FieldValue) -> Option<f64> {
    match v {
        FieldValue::Float(f) => f.is_finite().then_some(f64::from(*f)),
        FieldValue::Signed(i) => Some(*i as f64),
        FieldValue::Unsigned(u) => Some(*u as f64),
        _ => None,
    }
}

fn as_u32(v: &FieldValue) -> Option<u32> {
    // FieldValue::Unsigned 在 gem-core 里是 u64。
    match v {
        FieldValue::Unsigned(u) => Some(*u as u32),
        FieldValue::Signed(i) => Some(*i as u32),
        FieldValue::Bool(b) => Some(u32::from(*b)),
        _ => None,
    }
}

#[derive(Default, Clone)]
struct HeroPaths {
    cell_x: Option<FieldPath>,
    cell_y: Option<FieldPath>,
    vec_x: Option<FieldPath>,
    vec_y: Option<FieldPath>,
    hp: Option<FieldPath>,
    max_hp: Option<FieldPath>,
    mana: Option<FieldPath>,
    max_mana: Option<FieldPath>,
    level: Option<FieldPath>,
    life_state: Option<FieldPath>,
    /// 装备格：`m_hItems.0000` ~ `m_hItems.0008`（6 主格 + 3 后备），与 Java Snap 的列数一致。
    /// 存的是**实体句柄**，要再经 `EntityManager::find_by_handle` 换成物品实体。
    items: [Option<FieldPath>; 9],
}

impl HeroPaths {
    fn build(schema: &SendTableSchema, entity: &Entity) -> Self {
        let Some(sid) = entity.serializer else {
            return Self::default();
        };
        let f = |name: &str| resolve_field(schema, sid, name);
        Self {
            cell_x: f("CBodyComponent.m_cellX"),
            cell_y: f("CBodyComponent.m_cellY"),
            vec_x: f("CBodyComponent.m_vecX"),
            vec_y: f("CBodyComponent.m_vecY"),
            hp: f("m_iHealth"),
            max_hp: f("m_iMaxHealth"),
            mana: f("m_flMana"),
            max_mana: f("m_flMaxMana"),
            level: f("m_nCurrentLevel"),
            life_state: f("m_lifeState"),
            items: std::array::from_fn(|i| f(&format!("m_hItems.{i:04}"))),
        }
    }

    fn pos(&self, e: &Entity) -> Option<(f64, f64)> {
        let cx = self.cell_x.as_ref().and_then(|p| e.state.get(p)).and_then(as_u32)?;
        let cy = self.cell_y.as_ref().and_then(|p| e.state.get(p)).and_then(as_u32)?;
        let vx = self.vec_x.as_ref().and_then(|p| e.state.get(p)).and_then(as_f64)?;
        let vy = self.vec_y.as_ref().and_then(|p| e.state.get(p)).and_then(as_f64)?;
        Some((f64::from(cx) * CELL_SIZE + vx, f64::from(cy) * CELL_SIZE + vy))
    }
}

fn e_get<'a>(e: &'a Entity, p: &Option<FieldPath>) -> Option<&'a FieldValue> {
    p.as_ref().and_then(|p| e.state.get(p))
}

/// 眼位实体（Observer/Sentry Ward）的位置与队伍。
/// 和英雄分开一份路径缓存：它们的 send table 不同，混用会读空。
#[derive(Default, Clone)]
struct WardPaths {
    cell_x: Option<FieldPath>,
    cell_y: Option<FieldPath>,
    vec_x: Option<FieldPath>,
    vec_y: Option<FieldPath>,
    team: Option<FieldPath>,
}

impl WardPaths {
    fn build(schema: &SendTableSchema, entity: &Entity) -> Self {
        let Some(sid) = entity.serializer else {
            return Self::default();
        };
        let f = |name: &str| resolve_field(schema, sid, name);
        Self {
            cell_x: f("CBodyComponent.m_cellX"),
            cell_y: f("CBodyComponent.m_cellY"),
            vec_x: f("CBodyComponent.m_vecX"),
            vec_y: f("CBodyComponent.m_vecY"),
            team: f("m_iTeamNum"),
        }
    }

    fn pos(&self, e: &Entity) -> Option<(f64, f64)> {
        let cx = self.cell_x.as_ref().and_then(|p| e.state.get(p)).and_then(as_u32)?;
        let cy = self.cell_y.as_ref().and_then(|p| e.state.get(p)).and_then(as_u32)?;
        let vx = self.vec_x.as_ref().and_then(|p| e.state.get(p)).and_then(as_f64)?;
        let vy = self.vec_y.as_ref().and_then(|p| e.state.get(p)).and_then(as_f64)?;
        Some((f64::from(cx) * CELL_SIZE + vx, f64::from(cy) * CELL_SIZE + vy))
    }
}

/// `CDOTA_DataRadiant` / `CDOTA_DataDire` 的字段路径缓存：`[team_slot][field]`。
///
/// 两个实体共用一套结构，但 send table 不同 serializer，缓存键要带上 serializer id。
struct EconPaths {
    slots: Vec<Vec<Option<FieldPath>>>,
}

impl EconPaths {
    fn build(schema: &SendTableSchema, entity: &Entity) -> Self {
        let Some(sid) = entity.serializer else {
            return Self { slots: Vec::new() };
        };
        let slots = (0..MAX_TEAM_SLOTS)
            .map(|slot| {
                ECON_FIELDS
                    .iter()
                    .map(|f| resolve_field(schema, sid, &format!("m_vecDataTeam.{slot:04}.{f}")))
                    .collect()
            })
            .collect();
        Self { slots }
    }

    fn read(&self, e: &Entity, slot: usize, field: usize) -> Option<i64> {
        let p = self.slots.get(slot)?.get(field)?.as_ref()?;
        e.state.get(p).and_then(as_f64).map(|v| v as i64)
    }
}

/// `CDOTA_PlayerResource` 的路径缓存：队伍、队内槽位、K/D/A。
/// pid 就是 `m_vecPlayerTeamData` 的索引 —— 这个实体上没有 `m_iPlayerID`，
/// 所以「第几个玩家」只能靠数组下标，和 gem 的 `scan_player_resource` 一致。
struct PrPaths {
    team: Vec<Option<FieldPath>>,
    slot: Vec<Option<FieldPath>>,
    kda: Vec<[Option<FieldPath>; 4]>,
}

impl PrPaths {
    fn build(schema: &SendTableSchema, entity: &Entity) -> Self {
        let Some(sid) = entity.serializer else {
            return Self {
                team: Vec::new(),
                slot: Vec::new(),
                kda: Vec::new(),
            };
        };
        let team = (0..MAX_TEAM_SLOTS)
            .map(|i| resolve_field(schema, sid, &format!("m_vecPlayerData.{i:04}.m_iPlayerTeam")))
            .collect();
        let slot = (0..MAX_TEAM_SLOTS)
            .map(|i| resolve_field(schema, sid, &format!("m_vecPlayerTeamData.{i:04}.m_iTeamSlot")))
            .collect();
        let kda = (0..MAX_TEAM_SLOTS)
            .map(|i| {
                std::array::from_fn(|k| {
                    resolve_field(
                        schema,
                        sid,
                        &format!("m_vecPlayerTeamData.{i:04}.{}", KDA_FIELDS[k]),
                    )
                })
            })
            .collect();
        Self { team, slot, kda }
    }
}

/// econ.csv 的一行：`t,tick,pid,team,team_slot,<ECON_FIELDS>,gold,kills,deaths,assists,streak`。
///
/// 经济值一律取原始整数，不在这里做任何派生 —— GPM/XPM 要除的是**游戏时长**
/// 而不是录像长度（本机实测差 292 秒），而且满级后 `m_iTotalEarnedXP` 会封顶
/// 在 64400，怎么处理是取数的人该决定的事。
struct EconRow {
    tick: u32,
    pid: usize,
    team: i64,
    slot: i64,
    v: [i64; ECON_FIELDS.len()],
    kda: [i64; 4],
}

struct Tracks {
    stride: u32,
    /// 必须按 serializer 分开缓存：不同英雄是不同 send table，
    /// 拿 A 的 FieldPath 读 B 会全部读空。
    paths: HashMap<Option<u32>, HeroPaths>,
    last_sample: HashMap<u32, u32>,
    rows: Vec<Row>,
    names: HashMap<u32, String>,
    tick_seen: Vec<u32>,
    hero_hits: u64,
    /// 英雄实体 -> 玩家槽位（从 CDOTAPlayerController.m_nPlayerID 拿）
    /// 等级在英雄实体上是 0，必须从 CDOTA_PlayerResource 兜底。
    hero_pid: HashMap<u32, usize>,
    /// 玩家槽位 -> 最新等级（逐 tick 刷新，不是终局值）
    pid_level: [i64; 16],
    /// `CDOTA_PlayerResource.m_vecPlayerTeamData.N.m_iLevel` 的字段路径，建一次复用。
    level_paths: Option<Vec<Option<FieldPath>>>,
    /// hp.csv 的原始行：key = (tick, handle)。**本体与幻象各占一行**，不做取舍。
    hp_rows: HashMap<(u32, u32), HpRow>,
    /// 每个实体的最新状态（本体 + 全部幻象），每 tick 刷新，到点整体落盘。
    latest: HashMap<u32, HpRow>,
    /// 英雄句柄 -> 9 个装备格句柄（每 tick 刷新，快照时再换成物品名）。
    latest_items: HashMap<u32, [u32; 9]>,
    /// items.csv 的行。
    items_rows: Vec<ItemsRow>,
    /// econ.csv 的行。
    econ_rows: Vec<EconRow>,
    /// `CDOTA_DataRadiant`/`Dire` 的字段路径，按 (serializer, 无) 缓存。
    econ_paths: HashMap<Option<u32>, EconPaths>,
    /// `CDOTA_PlayerResource` 的字段路径，建一次复用。
    pr_paths: Option<PrPaths>,
    /// 只看战报时跳过逐帧导出：`fine.csv` 是全部产物里最大的一份（实测 80 MB），
    /// 而战报、数据块都用不到它。跳过时**不创建这个文件** —— 留一个空文件会让
    /// 缓存逻辑以为「已有逐帧数据」，之后要看回放时永远不会自动补。
    skip_fine: bool,
    /// 上次 dump 快照的 tick，用来做全局对齐的间隔控制。
    last_snapshot_tick: u32,
    /// 眼位实体 -> 记录（同一实体逐 tick 更新 last）。
    wards: HashMap<u32, WardRow>,
    ward_paths: HashMap<Option<u32>, WardPaths>,
    combat: Vec<CombatRow>,
    /// 玩家操作指令计数（`CDOTAUserMsg_SpectatorPlayerUnitOrders`）：
    /// `[pid][order_type] → 次数`。APM 的原料（OpenDota 的 `actions` 字典）。
    actions: [HashMap<i32, u32>; 10],
    /// 聊天轮盘（`CDOTAUserMsg_ChatWheel`）：(tick, tick_start_raw_s, pid, chat_message_id)。
    /// gem 只解了文字聊天与结构化 ChatEvent，这条用户消息没处理。
    chat_wheels: Vec<(u32, Option<i64>, i32, u32)>,
    /// 回放 tick → net tick 的差（`on_tick_start` 里每次刷新，实测恒定 590）。
    /// ward / visibility / fine 的 `t` 列都加上它，与 hp/econ/combat 同轴。
    net_offset: i64,
    /// gem 自带的采集器，只为了 `visibility`（团队视野掩码）。
    /// 它的方法是 `pub(super)`，外部拿不到，只能挂整包再挑一个字段用。
    collectors: Option<EntityCollectors>,
}

/// 解析结束后补等级：英雄实体上 m_nCurrentLevel 读出来是 0，
/// 与 gem 官方一致，要从 CDOTA_PlayerResource 的 m_vecPlayerTeamData.N.m_iLevel 取。
/// 先由 PlayerController.m_hAssignedHero 建「英雄句柄 → 玩家槽位」，再逐槽位读等级。
fn fill_levels(replay: &Replay, obs: &mut Tracks) {
    let Some(manager) = replay.entity_manager.as_ref() else { return };
    let schema = manager.schema();

    // 1) 英雄句柄 → 玩家ID
    // ⚠ 不要走 CDOTAPlayerController.m_hAssignedHero：实战 demo 里控制器常常
    // 已经释放（handle = NULL_HANDLE 16777215），映射会全空。gem 官方也是直接
    // 从**英雄实体自身**读 m_nPlayerID / m_iPlayerID。
    let mut hero_pid: HashMap<u32, usize> = HashMap::new();
    for e in manager.entities() {
        let name = &*e.class_name;
        if !name.starts_with("CDOTA_Unit_Hero_") {
            continue;
        }
        let Some(sid) = e.serializer else { continue };
        let pid = ["m_nPlayerID", "m_iPlayerID"]
            .iter()
            .filter_map(|n| resolve_field(schema, sid, n))
            .find_map(|p| e.state.get(&p).and_then(as_f64))
            .filter(|v| *v >= 0.0);
        if let Some(pid) = pid {
            if pid < 16.0 {
                hero_pid.insert(e.index, pid as usize);
            }
        }
    }

    // 2) 玩家槽位 → 等级
    let mut levels = [0i64; 16];
    for e in manager.entities() {
        if &*e.class_name != "CDOTA_PlayerResource" {
            continue;
        }
        let Some(sid) = e.serializer else { continue };
        for pid in 0..16usize {
            let name = format!("m_vecPlayerTeamData.{pid:04}.m_iLevel");
            let Some(path) = resolve_field(schema, sid, &name) else { continue };
            if let Some(v) = e.state.get(&path).and_then(as_f64) {
                if v > 0.0 {
                    levels[pid] = v as i64;
                }
            }
        }
    }

    // 3) 回填
    for row in obs.rows.iter_mut() {
        if row.level > 0 {
            continue;
        }
        if let Some(pid) = hero_pid.get(&row.handle) {
            if let Some(&lv) = levels.get(*pid) {
                row.level = lv;
            }
        }
    }
    obs.hero_pid = hero_pid;
    obs.pid_level = levels;
}

struct Row {
    tick: u32,
    handle: u32,
    x: f64,
    y: f64,
    hp: i64,
    max_hp: i64,
    mana: f64,
    max_mana: f64,
    level: i64,
    life: i64,
}

/// hp.csv 的一行：``t, idx, name, hp, maxHp, mana, maxMana, lvl, alive, x, y, respawn``。
/// 与 Java Snap 同格式；``respawn`` 恒为 -1（引擎那个值是错的，下游本来就只看血量序列）。
#[derive(Clone)]
struct HpRow {
    tick: u32,
    handle: u32,
    short: String,
    hp: i64,
    max_hp: i64,
    mana: f64,
    max_mana: f64,
    level: i64,
    alive: i64,
    x: f64,
    y: f64,
}

/// items.csv 的一行：``t,pid,handle,hero,item1..item9``。装备栏快照，与 hp 同节奏。
///
/// 带 ``handle`` 是为了让分析层能像 hp 那样把本体与幻象分开 ——
/// 幻象也是 ``CDOTA_Unit_Hero_*`` 实体，装备栏还往往是空的或复制的，
/// 混进来会让「开打前他手里有什么」随机取到一个幻象身上。
struct ItemsRow {
    tick: u32,
    pid: usize,
    handle: u32,
    hero: String,
    items: [String; 9],
}

/// ward.csv 的一行：``name, entity_id, team, born, x, y, last, level``。
struct WardRow {
    class: String,
    index: u32,
    team: i64,
    born: f64,
    x: f64,
    y: f64,
    last: f64,
}

/// combat.jsonl 的一行。字段名沿用 Dump 的输出（``atk/tgt/inf/val/at/tt/mdur/src``），
/// 下游 ``build_fight_block`` 只读 ``at/tt/inf/mdur/val`` 与事件类型。
struct CombatRow {
    t: f64,
    ty: String,
    atk: String,
    tgt: String,
    inf: String,
    val: i64,
    at: i64,
    tt: i64,
    mdur: f64,
    src: String,
    /// CombatLogEntry.getLocationX/Y：ABILITY 是施法点，DAMAGE 是命中点（Dump.java 同名字段）。
    /// 没带坐标的事件写 null（下游按「有没有坐标」决定要不要用）。
    x: Option<f32>,
    y: Option<f32>,
    /// 回放 tick（PICKUP_RUNE 之类只有 tick 没有时间戳的事件靠它换算时间）。
    tick: u32,
    /// 比赛第几秒：优先 gem 按 OpenDota 口径算好的 `game_time_s`（整数秒），
    /// 没有就用回放时钟按 tick 精确换算（PICKUP_RUNE 这种聊天事件派生条目）。
    g: Option<f64>,
    /// 攻击方 / 目标是不是幻象（CombatLogEntry 自带的逐事件标志，替代分析层按
    /// modifier_illusion 时间窗猜的那套近似）。
    ai: bool,
    ti: bool,
    /// 控制时长（秒）。DAMAGE/ABILITY 等条目上带，0 表示没控。
    stun: f32,
    /// 目标会复活（不朽盾 / 冥魂续命）：这类 DEATH 不算击杀，OpenDota 也不计。
    wl: bool,
    /// GOLD 事件的收入原因码 / XP 事件的经验原因码（只有对应事件才有值）。
    gr: Option<i64>,
    xr: Option<i64>,
    /// PICKUP_RUNE 的符文类型（`rune_type` 原始值）。
    rt: Option<u32>,
    /// PURCHASE 的物品 key（`value_name`，OpenDota 的 purchase_log 就用它）。
    vn: String,
    /// 伤害类型：""/"physical"/"magical"/"pure"/"others"。
    dt: &'static str,
    /// 技能等级（ABILITY 事件）。
    al: i64,
}

impl Tracks {
    fn new(stride: u32) -> Self {
        Self {
            stride,
            paths: HashMap::new(),
            last_sample: HashMap::new(),
            rows: Vec::new(),
            names: HashMap::new(),
            tick_seen: Vec::new(),
            hero_hits: 0,
            hero_pid: HashMap::new(),
            pid_level: [0; 16],
            level_paths: None,
            hp_rows: HashMap::new(),
            latest: HashMap::new(),
            latest_items: HashMap::new(),
            items_rows: Vec::new(),
            econ_rows: Vec::new(),
            econ_paths: HashMap::new(),
            pr_paths: None,
            last_snapshot_tick: 0,
            skip_fine: false,
            wards: HashMap::new(),
            ward_paths: HashMap::new(),
            combat: Vec::new(),
            actions: std::array::from_fn(|_| HashMap::new()),
            chat_wheels: Vec::new(),
            net_offset: 0,
            // catalog 只影响 draft 段的英雄名，我们不用；换 60 tick 的信使采样间隔。
            collectors: Some(EntityCollectors::new(std::iter::empty(), 60)),
        }
    }
}

impl ReplayObserver for Tracks {
    fn on_schema(&mut self, schema: &SendTableSchema) {
        if let Some(c) = self.collectors.as_mut() {
            c.on_schema(schema);
        }
    }

    /// 框架只走 `on_entity_in_replay`（它不会自己再调 `on_entity`），所以这里
    /// 必须把实体同时喂给两个消费方：gem 的采集器（视野靠它）和我们自己。
    fn on_entity_in_replay(
        &mut self,
        state: EntityReplayState<'_>,
        entity: &Entity,
        op: EntityOp,
        displaced: Option<Box<Entity>>,
    ) {
        if let Some(c) = self.collectors.as_mut() {
            c.on_entity_in_replay(
                EntityReplayState {
                    tick: state.tick,
                    clock: state.clock,
                    manager: state.manager,
                    string_tables: state.string_tables,
                },
                entity,
                op,
                displaced,
            );
        }
        self.on_entity(state.tick, state.manager.schema(), entity, op);
    }

    /// 视野掩码是逐包的，采集器在包末才结算（`Timeline::flush`）。
    fn on_packet_end(&mut self, replay: &Replay) {
        if let Some(c) = self.collectors.as_mut() {
            c.on_packet_end(replay);
        }
    }

    fn on_tick_start(&mut self, replay: &Replay, net_tick: u32) {
        self.tick_seen.push(net_tick);
        // 回放 tick ↔ net tick（引擎时间轴）的固定差。实体回调（ward/fine）拿到的
        // tick 是回放 tick，而 hp/econ/combat 的时间戳是 net tick 轴 —— 差
        // `net_offset`（本场 590 tick ≈ 19.67 秒）。不统一的话 ward.csv /
        // visibility.csv / fine.csv 会比其它产物整体早 19.67 秒。
        self.net_offset = i64::from(net_tick) - i64::from(replay.tick);
        if let Some(c) = self.collectors.as_mut() {
            c.on_tick_start(replay, net_tick);
        }

        // hp 快照：**全局对齐**，每 SNAPSHOT_TICKS 个 tick 把所有实体
        // （本体 + 幻象）的当前状态整体落盘一次。Java Snap 就是同一时刻
        // 一行一个英雄；若让每个实体各按自己的相位采，下游按时刻读血量时
        // 每行只剩三四个英雄，读起来像是有人掉线。
        //
        // 用「与上次相差」而不是 `net_tick % N == 0`：录像里 tick 增量实测为 2，
        // 全是偶数的序列永远碰不到奇数模数，会让采样率莫名其妙掉一半。
        let snapshot_now = net_tick.saturating_sub(self.last_snapshot_tick) >= SNAPSHOT_TICKS
            && !self.latest.is_empty();
        if snapshot_now {
            self.last_snapshot_tick = net_tick;
            let snapshot: Vec<HpRow> = self.latest.values().cloned().collect();
            for mut row in snapshot {
                row.tick = net_tick;
                self.hp_rows.insert((net_tick, row.handle), row);
            }
        }

        // 等级不在英雄实体上（m_nCurrentLevel 读出来是 0），必须从
        // CDOTA_PlayerResource 取。每 tick 刷一遍才是「逐时刻等级」，
        // 只在解析结束后读一次拿到的是终局值，早期团战会显示满级。
        let Some(manager) = replay.entity_manager.as_ref() else { return };
        let Some(pr) = manager.find_by_class_name("CDOTA_PlayerResource") else { return };
        let Some(sid) = pr.serializer else { return };
        if self.level_paths.is_none() {
            let schema = manager.schema();
            let mut v: Vec<Option<FieldPath>> = Vec::with_capacity(16);
            for pid in 0..16usize {
                v.push(resolve_field(
                    schema,
                    sid,
                    &format!("m_vecPlayerTeamData.{pid:04}.m_iLevel"),
                ));
            }
            self.level_paths = Some(v);
        }
        if let Some(paths) = self.level_paths.as_ref() {
            for (pid, p) in paths.iter().enumerate() {
                if let Some(p) = p {
                    if let Some(v) = pr.state.get(p).and_then(as_f64) {
                        if v > 0.0 {
                            self.pid_level[pid] = v as i64;
                        }
                    }
                }
            }
        }

        // 装备快照：与 hp 同一个节奏。格子句柄 → 物品实体 → 类名。
        // 先收进局部再写回，避免同时借 `latest_items` 和 `items_rows`。
        if snapshot_now {
            let mut rows = Vec::new();
            for (hero, handles) in &self.latest_items {
                let Some(hero_entity) = manager.find(*hero) else { continue };
                let mut items: [String; 9] = Default::default();
                for (i, h) in handles.iter().enumerate() {
                    if *h == 0 {
                        continue;
                    }
                    if let Some(item) = manager.find_by_handle(*h) {
                        items[i] = item.class_name.to_string();
                    }
                }
                rows.push(ItemsRow {
                    tick: net_tick,
                    pid: self.hero_pid.get(hero).copied().unwrap_or(usize::MAX),
                    handle: *hero,
                    hero: hero_entity.class_name.to_string(),
                    items,
                });
            }
            self.items_rows.extend(rows);
        }

        // ---- 经济快照：与 hp/items 同一个节奏 ----
        // 数据来自 CDOTA_DataRadiant / CDOTA_DataDire（按 team_slot 存），
        // K/D/A 来自 CDOTA_PlayerResource（按 pid 存）。两边都要，
        // 因为净资产的槽位是「队内第几个」，不是全局 pid。
        if snapshot_now {
            if self.pr_paths.is_none() {
                self.pr_paths = Some(PrPaths::build(manager.schema(), pr));
            }
            if let Some(prp) = self.pr_paths.as_ref() {
                let mut players: Vec<(usize, i64, i64, [i64; 4])> = Vec::new();
                for idx in 0..MAX_TEAM_SLOTS {
                    let team = prp
                        .team
                        .get(idx)
                        .and_then(|p| p.as_ref())
                        .and_then(|p| pr.state.get(p))
                        .and_then(as_f64);
                    let slot = prp
                        .slot
                        .get(idx)
                        .and_then(|p| p.as_ref())
                        .and_then(|p| pr.state.get(p))
                        .and_then(as_f64);
                    let (Some(team), Some(slot)) = (team, slot) else { continue };
                    // 只认天辉(2)与夜魇(3)：教练位是 1/14，空位是 0。
                    if team != 2.0 && team != 3.0 {
                        continue;
                    }
                    if slot < 0.0 || slot as usize >= MAX_TEAM_SLOTS {
                        continue;
                    }
                    let kda: [i64; 4] = std::array::from_fn(|k| {
                        prp.kda
                            .get(idx)
                            .and_then(|a| a[k].as_ref())
                            .and_then(|p| pr.state.get(p))
                            .and_then(as_f64)
                            .unwrap_or(0.0) as i64
                    });
                    players.push((idx, team as i64, slot as i64, kda));
                }

                let mut rows = Vec::with_capacity(players.len());
                for (pid, team, slot, kda) in players {
                    let class = if team == 2.0 as i64 {
                        "CDOTA_DataRadiant"
                    } else {
                        "CDOTA_DataDire"
                    };
                    let Some(de) = manager.find_by_class_name(class) else { continue };
                    let key = de.serializer.map(|s| s.index() as u32);
                    let paths = self
                        .econ_paths
                        .entry(key)
                        .or_insert_with(|| EconPaths::build(manager.schema(), de));
                    let mut v = [0i64; ECON_FIELDS.len()];
                    for (i, out) in v.iter_mut().enumerate() {
                        *out = paths.read(de, slot as usize, i).unwrap_or(0);
                    }
                    rows.push(EconRow {
                        tick: net_tick,
                        pid,
                        team,
                        slot,
                        v,
                        kda,
                    });
                }
                self.econ_rows.extend(rows);
            }
        }
    }

    fn on_entity(&mut self, tick: u32, schema: &SendTableSchema, entity: &Entity, op: EntityOp) {
        let name = &*entity.class_name;

        // ---- 眼位：只记出生位置与最后可见时刻，不进逐帧轨迹 ----
        if name.starts_with("CDOTA_NPC_Observer_Ward") {
            if op.has(EntityOp::DELETED) {
                return;
            }
            let key = entity.serializer.map(|s| s.index() as u32);
            let paths = self
                .ward_paths
                .entry(key)
                .or_insert_with(|| WardPaths::build(schema, entity));
            let Some((x, y)) = paths.pos(entity) else { return };
            let team = e_get(entity, &paths.team).and_then(as_f64).unwrap_or(0.0) as i64;
            let t = (i64::from(tick) + self.net_offset) as f64 / TICKS_PER_SECOND;
            let row = self.wards.entry(entity.index).or_insert_with(|| WardRow {
                class: name.to_string(),
                index: entity.index,
                team,
                born: t,
                x,
                y,
                last: t,
            });
            if t >= row.born {
                row.last = t;
            }
            return;
        }

        if !name.starts_with("CDOTA_Unit_Hero_") {
            return;
        }
        // 实体消失（幻象到点、分身回收）就把快照撤掉，否则它会一直停在
        // 消失前那一刻被反复写进 hp.csv，看起来像个不动的英雄。
        if op.has(EntityOp::DELETED) {
            self.latest.remove(&entity.index);
            self.latest_items.remove(&entity.index);
            return;
        }
        self.hero_hits += 1;

        // 英雄实体 -> 玩家槽位。等级只能按槽位去 CDOTA_PlayerResource 查，
        // 而槽位映射要先在英雄实体自己身上读 m_nPlayerID 才拿得到。
        if let Some(sid) = entity.serializer {
            if !self.hero_pid.contains_key(&entity.index) {
                let pid = ["m_nPlayerID", "m_iPlayerID"]
                    .iter()
                    .filter_map(|n| resolve_field(schema, sid, n))
                    .find_map(|p| entity.state.get(&p).and_then(as_f64))
                    .filter(|v| (0.0..16.0).contains(v));
                if let Some(pid) = pid {
                    self.hero_pid.insert(entity.index, pid as usize);
                }
            }
        }

        let key = entity.serializer.map(|s| s.index() as u32);
        let paths = self
            .paths
            .entry(key)
            .or_insert_with(|| HeroPaths::build(schema, entity));

        // fine 是「逐实体按 stride 记轨迹」；hp 是「全局每 2.1 秒给所有实体拍一张」，
        // 两者节奏不同，只有 fine 在这里判到期。hp 快照每 tick 都刷新，
        // 由 on_tick_start 统一落盘 —— 否则各实体的采样相位会错开，
        // 下游按时刻行看血量时，每行只剩三四个英雄。
        let due_fine = !self.skip_fine
            && match self.last_sample.get(&entity.index) {
                Some(prev) => tick.saturating_sub(*prev) >= self.stride,
                None => true,
            };

        let Some((x, y)) = paths.pos(entity) else { return };

        let hp = e_get(entity, &paths.hp).and_then(as_f64).unwrap_or(0.0) as i64;
        let max_hp = e_get(entity, &paths.max_hp).and_then(as_f64).unwrap_or(1.0) as i64;
        let mana = e_get(entity, &paths.mana).and_then(as_f64).unwrap_or(0.0);
        let max_mana = e_get(entity, &paths.max_mana).and_then(as_f64).unwrap_or(0.0);
        let raw_level = e_get(entity, &paths.level).and_then(as_f64).unwrap_or(0.0) as i64;
        let life = e_get(entity, &paths.life_state).and_then(as_u32).unwrap_or(0) as i64;
        let alive = if life == 0 { 1 } else { 0 };
        // 英雄实体上的等级字段恒为 0，回落到本 tick 刚从 PlayerResource 刷出来的槽位等级。
        let level = if raw_level > 0 {
            raw_level
        } else {
            self.hero_pid
                .get(&entity.index)
                .and_then(|pid| self.pid_level.get(*pid))
                .copied()
                .unwrap_or(0)
        };

        let short = self
            .names
            .entry(entity.index)
            .or_insert_with(|| name.trim_start_matches("CDOTA_Unit_Hero_").to_string())
            .clone();

        // 每个实体每 tick 都刷新自己的「当前状态」，等 on_tick_start 到点统一落盘。
        // 本体与幻象各占一份，导出端不做任何取舍 ——「哪条是本体」需要跨采样点
        // 才能判断，是分析侧的事（下游 _read_hp 按最大 maxHp 的句柄认）。
        // 导出端一过滤，满血幻象这种情形就再也没法在分析层补救了。
        // 装备格只存句柄；换物品实体要 manager，放到 on_tick_start 的快照里做，
        // 那里才有 `replay.entity_manager`。
        let mut item_handles = [0u32; 9];
        for (i, slot) in paths.items.iter().enumerate() {
            item_handles[i] = e_get(entity, slot).and_then(as_u32).unwrap_or(0);
        }

        self.latest.insert(entity.index, HpRow {
            tick,
            handle: entity.index,
            short,
            hp,
            max_hp,
            mana,
            max_mana,
            level,
            alive,
            x,
            y,
        });
        self.latest_items.insert(entity.index, item_handles);

        if due_fine {
            self.last_sample.insert(entity.index, tick);
            self.rows.push(Row { tick, handle: entity.index, x, y, hp, max_hp, mana, max_mana, level, life });
        }
    }

    fn on_combat_log(&mut self, entry: &CombatLogEntry) {
        // 采集器也要看战斗日志：控制时长（players.total_stuns）、目标物（objectives）
        // 和眼位都靠 on_combat_log。之前没转发，它们拿到的全是空。
        if let Some(c) = self.collectors.as_mut() {
            c.on_combat_log(entry);
        }
        let kind = entry.log_type.as_str();
        let t = entry
            .timestamp_s
            .map(f64::from)
            .or(entry.game_time_s.map(|v| v as f64))
            // PICKUP_RUNE 由聊天事件派生，没有时间戳；按 tick 落到录像时间轴。
            .unwrap_or_else(|| f64::from(entry.tick) / TICKS_PER_SECOND);
        self.combat.push(CombatRow {
            t,
            ty: format!("DOTA_COMBATLOG_{kind}"),
            atk: entry.attacker_name.to_string(),
            tgt: entry.target_name.to_string(),
            inf: entry.inflictor_name.to_string(),
            val: i64::from(entry.value),
            at: entry.attacker_team.unwrap_or(0) as i64,
            tt: entry.target_team.unwrap_or(0) as i64,
            mdur: entry.modifier_duration_s.unwrap_or(0.0) as f64,
            src: entry.damage_source_name.to_string(),
            x: entry.location_x.filter(|v| v.is_finite()),
            y: entry.location_y.filter(|v| v.is_finite()),
            tick: entry.tick,
            g: entry.game_time_s.map(|v| v as f64),
            ai: entry.attacker_is_illusion,
            ti: entry.target_is_illusion,
            stun: entry.stun_duration,
            wl: entry.will_reincarnate,
            gr: (kind == "GOLD").then_some(entry.gold_reason),
            xr: (kind == "XP").then_some(entry.xp_reason),
            rt: entry.rune_type,
            vn: entry.value_name.to_string(),
            dt: entry.damage_type,
            al: entry.ability_level,
        });
    }

    fn on_chat_event(&mut self, event: &ChatEvent) {
        if let Some(c) = self.collectors.as_mut() {
            c.on_chat_event(event);
        }
    }

    fn on_game_end(&mut self, replay: &Replay) {
        if let Some(c) = self.collectors.as_mut() {
            c.on_game_end(replay);
        }
    }

    /// 除 gem 自己处理的消息外，还要看两类用户消息：
    /// `CDOTAUserMsg_SpectatorPlayerUnitOrders`（APM 的原料）与
    /// `CDOTAUserMsg_ChatWheel`（聊天轮盘；gem 只解了文字聊天与 ChatEvent）。
    fn wants_inner_message(&self, type_id: u32) -> bool {
        type_id == EDotaUserMessages::DotaUmSpectatorPlayerUnitOrders as u32
            || type_id == EDotaUserMessages::DotaUmChatWheel as u32
    }

    fn on_inner_message(&mut self, replay: &Replay, message: &InnerMessage) {
        let tid = message.type_id;
        if tid == EDotaUserMessages::DotaUmSpectatorPlayerUnitOrders as u32 {
            let Ok(msg) = CdotaUserMsgSpectatorPlayerUnitOrders::decode(message.data.as_slice())
            else {
                return;
            };
            let Some(entindex) = msg.entindex.filter(|v| *v >= 0) else {
                return;
            };
            let Some(manager) = replay.entity_manager.as_ref() else {
                return;
            };
            let Some(entity) = manager.find(entindex as u32) else {
                return;
            };
            let Some(sid) = entity.serializer else {
                return;
            };
            let schema = manager.schema();
            // 与 OpenDota 的 getPlayerSlotFromEntity 同口径：entindex 指向
            // CDOTAPlayer 实体，按 m_nPlayerID → m_iPlayerID → m_iPlayerOwnerID
            // 回退。实测本版 gem 读到的值就是 0-9 的玩家号（不再除 2：
            // 除 2 会把 0/1、2/3… 并到同一人，且夜魇 5-9 全落进 2-4）。
            let slot = ["m_nPlayerID", "m_iPlayerID", "m_iPlayerOwnerID"]
                .iter()
                .filter_map(|n| resolve_field(schema, sid, n))
                .find_map(|p| entity.state.get(&p).and_then(as_f64))
                .map(|v| v as i64)
                .filter(|v| (0..10).contains(v));
            let Some(slot) = slot else { return };
            let order = msg.order_type.unwrap_or(0);
            *self.actions[slot as usize].entry(order).or_insert(0) += 1;
        } else if tid == EDotaUserMessages::DotaUmChatWheel as u32 {
            let Ok(msg) = CdotaUserMsgChatWheel::decode(message.data.as_slice()) else {
                return;
            };
            let pid = msg.player_id.unwrap_or(-1);
            let key = msg.chat_message_id.unwrap_or(u32::MAX);
            if (0..10).contains(&pid) {
                // 记 tick_start_raw_s（整秒，与 chat_events 同口径）：
                // OpenDota 的 chat 时间是 raw_s − opendota_start_s。
                self.chat_wheels
                    .push((replay.tick, replay.clock.tick_start_raw_s, pid, key));
            }
        }
    }
}

fn main() -> ExitCode {
    let mut args = std::env::args().skip(1);
    let Some(first) = args.next() else {
        eprintln!("usage: dota-tracks <demo> [stride_ticks=1] [--out DIR] [--no-fine]");
        return ExitCode::from(2);
    };
    let path = PathBuf::from(first);
    let mut stride: u32 = 1;
    let mut out_dir: Option<PathBuf> = None;
    let mut skip_fine = false;
    while let Some(a) = args.next() {
        if a == "--out" {
            out_dir = args.next().map(PathBuf::from);
        } else if a == "--no-fine" {
            skip_fine = true;
        } else if let Ok(v) = a.parse() {
            stride = v;
        }
    }

    let mut obs = Tracks::new(stride);
    obs.skip_fine = skip_fine;
    let t0 = Instant::now();
    let replay = match parse_replay_file(&path, &mut obs) {
        Ok(r) => r,
        Err(e) => {
            eprintln!("open failed: {e}");
            return ExitCode::FAILURE;
        }
    };
    fill_levels(&replay, &mut obs);
    let elapsed = t0.elapsed();

    eprintln!(
        "游戏时钟 duration_s={:?} game_time_s={:?} opendota_start_s={:?} combat_log_start_s={:?}",
        replay.clock.duration_s, replay.clock.game_time_s, replay.clock.opendota_start_s,
        replay.clock.combat_log_start_s
    );

    // 录像里 t=0 不等于开赛：选人、加载、结算都算进了 tick。用总时长反推开赛点，
    // econ.csv 的 game_t 才是「比赛第几秒」，算 GPM 才不会低一成多。
    //
    // ⚠ 终点要用**最后一个 net_tick**（`on_tick_start` 看到的），不能用 `replay.tick`：
    // 后者是最后一个完整数据包的 tick，实测比 net_tick 小 496 tick（16.5 秒），
    // 拿它当终点会让 game_t 整体偏移。
    let last_tick = obs.tick_seen.iter().copied().max().unwrap_or(replay.tick);
    let t_end = f64::from(last_tick) / TICKS_PER_SECOND;
    // 开赛点：`game_start_time_s` 是引擎时间轴（= net_tick/30）上的开赛秒数，
    // 而 hp/econ/ward 的 t 列就是 net_tick/30 —— 两条轴一致，直接用，不加减
    // `net_tick_offset`（那个偏移只用来把回放 tick 换算成 net_tick）。
    // 旧算法 `t_end − duration_s` 把录像结尾的赛后结算尾段（实测约 145 秒）也
    // 算成了比赛时间，game_t 整体偏早；只有拿不到游戏时钟时才退回旧算法。
    let clock = &replay.clock.clock;
    let start_offset = clock
        .game_start_time_s
        .or(replay.clock.opendota_start_s.map(|s| s as f64))
        .or_else(|| replay.clock.duration_s.map(|d| t_end - d as f64));
    match start_offset {
        Some(off) => eprintln!(
            "开赛点 t={off:.2}s（game_start_time_s={:?}, net_tick_offset={}, game_start_tick={:?}, duration_s={:?}）",
            clock.game_start_time_s,
            clock.net_tick_offset,
            clock.game_start_tick,
            replay.clock.duration_s
        ),
        None => eprintln!("⚠ 拿不到开赛点，econ.csv 的 game_t 列留空"),
    }

    // 没有 game_time_s 的条目（PICKUP_RUNE 由聊天事件派生，没有时间戳）
    // 用回放时钟按 tick 补上精确的比赛秒。
    for r in obs.combat.iter_mut() {
        if r.g.is_none() {
            r.g = clock.game_time_at(i64::from(r.tick));
            // 这类条目原来只有 tick，`t` 落在回放 tick 轴（比引擎时间轴小
            // net_tick_offset/30 ≈ 19.6 秒）。把 `t` 也统一到引擎时间轴，
            // 否则同一份文件混两条时间轴，下游按 t 排序/对齐会错开。
            if let (Some(g), Some(off)) = (r.g, start_offset) {
                r.t = g + off;
            }
        }
    }

    eprintln!("hero→pid 映射 {:?}", obs.hero_pid);
    eprintln!("各玩家等级 {:?}", &obs.pid_level[..10]);

    let mut gaps: HashMap<u32, u32> = HashMap::new();
    for w in obs.tick_seen.windows(2) {
        *gaps.entry(w[1].saturating_sub(w[0])).or_default() += 1;
    }
    let mut gap_list: Vec<_> = gaps.into_iter().collect();
    gap_list.sort_by_key(|(g, _)| *g);

    eprintln!("=== 解析结果 ===");
    eprintln!("耗时 {:.2} 秒, 最终 tick {}", elapsed.as_secs_f64(), replay.tick);
    eprintln!("on_tick_start 触发 {} 次", obs.tick_seen.len());
    eprintln!("tick 间隔分布(间隔→次数): {:?}", &gap_list[..gap_list.len().min(6)]);
    eprintln!("英雄句柄数(含幻象) {}", obs.names.len());
    eprintln!("采样行数 {} (stride={} tick)", obs.rows.len(), stride);

    let mut per_handle: HashMap<u32, Vec<u32>> = HashMap::new();
    for r in &obs.rows {
        per_handle.entry(r.handle).or_default().push(r.tick);
    }
    let mut interval_stats: HashMap<u32, u32> = HashMap::new();
    for ticks in per_handle.values() {
        for w in ticks.windows(2) {
            *interval_stats.entry(w[1] - w[0]).or_default() += 1;
        }
    }
    let mut iv: Vec<_> = interval_stats.into_iter().collect();
    iv.sort_by_key(|(g, _)| *g);
    eprintln!("实际采样间隔分布(前6): {:?}", &iv[..iv.len().min(6)]);

    eprintln!("眼位实体 {}", obs.wards.len());
    eprintln!("战斗日志事件 {}", obs.combat.len());
    eprintln!("hp 采样行 {}", obs.hp_rows.len());
    eprintln!("装备快照行 {}", obs.items_rows.len());
    eprintln!("经济快照行 {}", obs.econ_rows.len());

    match out_dir {
        Some(dir) => {
            // 采集器统一收口：`finish_for_match` 给出视野 + 每人计数器 + 符文/买活/
            // 选人/眼位事件/选手快照，落到 visibility.csv、meta.json 与 lane.csv。
            let records = obs.collectors.take().map(|c| c.finish_for_match(&replay));
            if let Some(rec) = &records {
                eprintln!(
                    "视野事件 {} 条（英雄），实体事件 {} 条；draft {} / runes {} / buybacks {} / ward_events {} / snapshots {}",
                    rec.visibility.hero_events.len(),
                    rec.visibility.entity_events.len(),
                    rec.draft.len(),
                    rec.runes.len(),
                    rec.buybacks.len(),
                    rec.ward_events.len(),
                    rec.players.snapshots.len()
                );
            }
            if let Err(e) = write_all(&dir, &obs, records.as_ref(), start_offset, &replay) {
                eprintln!("写入 {} 失败：{e}", dir.display());
                return ExitCode::FAILURE;
            }
            eprintln!(
                "已写出 {} 下的 fine/hp/ward/items/econ/combat/visibility/meta/lane",
                dir.display()
            );
        }
        None => {
            // 不带 --out 时保持老行为：fine.csv 打到 stdout。
            let stdout = std::io::stdout();
            let mut w = BufWriter::new(stdout.lock());
            write_fine(&mut w, &obs);
        }
    }
    ExitCode::SUCCESS
}

/// 一次遍历写全部产物。列契约与 Java 的 Snap/Dump 一致，
/// 下游 `dota_replay_parse` / `dota_fight_html` 不需要区分来源。
fn write_all(
    dir: &std::path::Path,
    obs: &Tracks,
    records: Option<&MatchCollectorRecords>,
    start_offset: Option<f64>,
    replay: &Replay,
) -> std::io::Result<()> {
    std::fs::create_dir_all(dir)?;
    if !obs.skip_fine {
        let mut f = BufWriter::new(std::fs::File::create(dir.join("fine.csv"))?);
        write_fine(&mut f, obs);
        f.flush()?;
    }
    let mut f = BufWriter::new(std::fs::File::create(dir.join("hp.csv"))?);
    write_hp(&mut f, obs);
    f.flush()?;
    let mut f = BufWriter::new(std::fs::File::create(dir.join("ward.csv"))?);
    write_wards(&mut f, obs);
    f.flush()?;
    let mut f = BufWriter::new(std::fs::File::create(dir.join("items.csv"))?);
    write_items(&mut f, obs);
    f.flush()?;
    let mut f = BufWriter::new(std::fs::File::create(dir.join("econ.csv"))?);
    write_econ(&mut f, obs, start_offset);
    f.flush()?;
    let mut f = BufWriter::new(std::fs::File::create(dir.join("combat.jsonl"))?);
    write_combat(&mut f, obs);
    f.flush()?;
    if let Some(rec) = records {
        let mut f = BufWriter::new(std::fs::File::create(dir.join("visibility.csv"))?);
        write_visibility(&mut f, &rec.visibility, obs.net_offset);
        f.flush()?;
        let mut f = BufWriter::new(std::fs::File::create(dir.join("lane.csv"))?);
        write_lane(&mut f, rec);
        f.flush()?;
        let mut f = BufWriter::new(std::fs::File::create(dir.join("meta.json"))?);
        write_meta(&mut f, obs, rec, replay, start_offset);
        f.flush()?;
    }
    Ok(())
}

/// `lane.csv`：`t,pid,x,y` —— 每人每秒一个地图格子（OpenDota 的 lane_pos 原料）。
///
/// 只采比赛前 10 分钟（gem 的 `LANE_WINDOW_S = 600`），格子编号用
/// `LaneSample::cell()`（OpenDota 的 128 网格，含它那套 round 规则），
/// 分析层据此复算 `lane` / `lane_role` / `is_roaming`。
fn write_lane(w: &mut impl Write, rec: &MatchCollectorRecords) {
    let _ = writeln!(w, "t,pid,x,y");
    for s in &rec.players.lane_samples {
        let (cx, cy) = s.cell();
        let _ = writeln!(w, "{},{},{},{}", s.game_time_s, s.player_id, cx, cy);
    }
}

/// 可选数值的 JSON 文本：`None` / 非有限值写 `null`。
fn jnum(v: Option<f64>, digits: usize) -> String {
    match v {
        Some(x) if x.is_finite() => format!("{:.*}", digits, x),
        _ => "null".to_owned(),
    }
}

fn jint<T: std::fmt::Display>(v: Option<T>) -> String {
    match v {
        Some(x) => x.to_string(),
        None => "null".to_owned(),
    }
}

/// `meta.json`：现有产物放不下的那批「整场/整人」数据，全部原样导出，不做取舍。
///
/// 段说明：
/// - `clock`：游戏时钟（开赛点、总时长、暂停区间），分析层做时间轴换算用；
/// - `players[pid]`：PlayerResource 终局计数器（参团率、首杀、堆野、神符、插眼）
///   + 战斗日志累计（控制时长、英雄伤害/治疗/阵亡数）；
/// - `draft`：选人/禁用事件（CDOTAGamerulesProxy 的 Selected/Banned 变化）；
/// - `runes`：符文生成与去向（实体 + 聊天事件配对）；
/// - `buybacks`：买活花费（`m_iGoldSpentOnBuybacks` 跳变）；
/// - `ward_events`：眼位放置与离场（含被谁排掉、自然到期）；
/// - `chat`：文字聊天；`chat_events`：聊天轮盘/信号等结构化聊天事件（含符文拾取）；
/// - `meta_players`：赛后元数据（`CDotaMatchMetadata`）里的技能加点顺序、
///   服务端控制时长、插眼数、升级时间点；
/// - `pauses`：暂停区间（回放 tick）。
fn write_meta(
    w: &mut impl Write,
    obs: &Tracks,
    rec: &MatchCollectorRecords,
    replay: &Replay,
    start_offset: Option<f64>,
) {
    let clock = &replay.clock.clock;

    // 每人最后一条玩家快照里的累计量（快照按 tick 递增，直接取最大 tick 那条）。
    let mut tot_stuns = [0.0f64; 10];
    let mut tot_dmg = [0i64; 10];
    let mut tot_heal = [0i64; 10];
    let mut tot_deaths = [0i64; 10];
    let mut snap_tick = [0u32; 10];
    for s in &rec.players.snapshots {
        if s.player_id < 10 && s.tick >= snap_tick[s.player_id] {
            snap_tick[s.player_id] = s.tick;
            tot_stuns[s.player_id] = s.total_stuns;
            tot_dmg[s.player_id] = s.total_hero_damage;
            tot_heal[s.player_id] = s.total_hero_healing;
            tot_deaths[s.player_id] = s.total_deaths;
        }
    }

    // APM 口径（odota/core computeMatchData）：floor(指令总数 / (时长 + 赛前时长) × 60)，
    // 赛前时长取赛后总结 CMsgDotaMatch.pre_game_duration（选人/加载期也有指令）。
    let pre_game: Option<u32> = replay
        .messages
        .match_details
        .as_ref()
        .and_then(|d| d.decoded.pre_game_duration);
    let duration_s = replay.clock.duration_s;

    let players: Vec<String> = (0..10)
        .map(|pid| {
            let st = &rec.interval_players[pid];
            let acts = &obs.actions[pid];
            let act_sum: u32 = acts.values().sum();
            let apm = match duration_s {
                Some(d) if d > 0 => {
                    let total = d as f64 + f64::from(pre_game.unwrap_or(0));
                    Some(((f64::from(act_sum) / total) * 60.0).floor() as i64)
                }
                _ => None,
            };
            let mut orders: Vec<i32> = acts.keys().copied().collect();
            orders.sort_unstable();
            let acts_json: Vec<String> = orders
                .iter()
                .map(|k| format!("\"{k}\":{}", acts[k]))
                .collect();
            format!(
                "{{\"pid\":{pid},\"teamfight_participation\":{:.8},\"firstblood_claimed\":{},\"camps_stacked\":{},\"creeps_stacked\":{},\"obs_placed\":{},\"sen_placed\":{},\"rune_pickups\":{},\"tower_kills\":{},\"stuns_log\":{:.3},\"total_hero_damage\":{},\"total_hero_healing\":{},\"total_deaths\":{},\"snap_tick\":{},\"actions_per_min\":{},\"actions\":{{{}}}}}",
                st.teamfight_participation,
                st.firstblood_claimed,
                st.camps_stacked,
                st.creeps_stacked,
                st.obs_placed,
                st.sen_placed,
                st.rune_pickups,
                st.tower_kills,
                tot_stuns[pid],
                tot_dmg[pid],
                tot_heal[pid],
                tot_deaths[pid],
                snap_tick[pid],
                jint(apm),
                acts_json.join(","),
            )
        })
        .collect();

    let team_slots: Vec<String> = rec
        .interval_team_slots
        .iter()
        .map(|(t, s, p)| format!("[{t},{s},{p}]"))
        .collect();

    let draft: Vec<String> = rec
        .draft
        .iter()
        .map(|d| {
            format!(
                "{{\"tick\":{},\"slot_index\":{},\"hero_id\":{},\"hero_name\":\"{}\",\"is_pick\":{},\"team\":{}}}",
                d.tick,
                d.slot_index,
                d.hero_id,
                esc(&d.hero_name),
                d.is_pick,
                d.team
            )
        })
        .collect();

    let runes: Vec<String> = rec
        .runes
        .iter()
        .map(|r| {
            format!(
                "{{\"spawn_tick\":{},\"rune_type\":{},\"x\":{},\"y\":{},\"end_tick\":{},\"outcome\":\"{}\",\"player_id\":{},\"used_tick\":{}}}",
                r.spawn_tick,
                r.rune_type,
                jnum(r.x, 1),
                jnum(r.y, 1),
                jint(r.end_tick),
                r.outcome.as_str(),
                jint(r.player_id),
                jint(r.used_tick),
            )
        })
        .collect();

    let buybacks: Vec<String> = rec
        .buybacks
        .iter()
        .map(|b| {
            format!(
                "{{\"tick\":{},\"team\":{},\"team_slot\":{},\"cost\":{},\"reliable_gold\":{},\"unreliable_gold\":{}}}",
                b.tick,
                b.team,
                b.team_slot,
                b.cost,
                jint(b.reliable_gold),
                jint(b.unreliable_gold),
            )
        })
        .collect();

    let ward_events: Vec<String> = rec
        .ward_events
        .iter()
        .map(|e| {
            format!(
                "{{\"tick\":{},\"player_id\":{},\"placer\":\"{}\",\"type\":\"{}\",\"team\":{},\"x\":{},\"y\":{},\"expires_tick\":{},\"killed_tick\":{},\"killer\":\"{}\",\"left_attacker\":\"{}\",\"left_player_id\":{}}}",
                e.tick,
                e.player_id,
                esc(&e.placer),
                e.ward_type.as_str(),
                e.team,
                jnum(e.x, 1),
                jnum(e.y, 1),
                jint(e.expires_tick),
                jint(e.killed_tick),
                esc(&e.killer),
                esc(e.left_attacker.as_deref().unwrap_or("")),
                jint(e.left_player_id),
            )
        })
        .collect();

    let chat: Vec<String> = replay
        .messages
        .chat
        .iter()
        .map(|c| {
            format!(
                "{{\"tick\":{},\"player_slot\":{},\"channel\":\"{}\",\"text\":\"{}\"}}",
                c.tick,
                c.player_slot,
                esc(&c.channel),
                esc(&c.text)
            )
        })
        .collect();

    let chat_events: Vec<String> = replay
        .messages
        .chat_events
        .iter()
        .map(|e| {
            let m = &e.message.decoded;
            format!(
                "{{\"tick\":{},\"raw_s\":{},\"type\":{},\"value\":{},\"p1\":{},\"p2\":{},\"p3\":{},\"p4\":{},\"p5\":{}}}",
                e.tick,
                jint(e.tick_start_raw_s),
                m.r#type() as i32,
                m.value(),
                m.playerid_1(),
                m.playerid_2(),
                m.playerid_3(),
                m.playerid_4(),
                m.playerid_5(),
            )
        })
        .collect();

    // 赛后元数据（`CDotaMatchMetadata`）：技能加点、服务端控制时长、插眼数、升级时间。
    // player_slot 的编码与 OpenDota 一致：天辉 0-4、夜魇 128-132。
    let mut meta_players: Vec<String> = Vec::new();
    if let Some(file) = replay.messages.match_metadata.as_ref() {
        if let Some(md) = file.decoded.metadata.as_ref() {
            for team in &md.teams {
                for p in &team.players {
                    let Some(slot) = p.player_slot else { continue };
                    let pid = match slot {
                        0..=4 => slot as usize,
                        128..=132 => 5 + (slot - 128) as usize,
                        _ => continue,
                    };
                    let ups: Vec<String> =
                        p.ability_upgrades.iter().map(|v| v.to_string()).collect();
                    let lv: Vec<String> = p.level_up_times.iter().map(|v| v.to_string()).collect();
                    meta_players.push(format!(
                        "{{\"pid\":{pid},\"player_slot\":{slot},\"ability_upgrades\":[{}],\"stun_duration\":{},\"observer_wards_placed\":{},\"sentry_wards_placed\":{},\"camps_stacked\":{},\"wards_dewarded\":{},\"level_up_times\":[{}]}}",
                        ups.join(","),
                        jnum(p.stun_duration.map(f64::from), 4),
                        jint(p.observer_wards_placed),
                        jint(p.sentry_wards_placed),
                        jint(p.camps_stacked),
                        jint(p.wards_dewarded),
                        lv.join(","),
                    ));
                }
            }
        }
    }

    // 聊天轮盘（`CDOTAUserMsg_ChatWheel`）：OpenDota 的 chat 条目 type="chatwheel"，
    // key 是 chat_message_id、slot 是 player_id（0-9）。gem 没解这条消息。
    let chat_wheels: Vec<String> = obs
        .chat_wheels
        .iter()
        .map(|(tick, raw_s, pid, key)| {
            format!(
                "{{\"tick\":{tick},\"raw_s\":{},\"pid\":{pid},\"key\":{key}}}",
                jint(*raw_s)
            )
        })
        .collect();

    let pauses: Vec<String> = clock
        .pauses
        .iter()
        .map(|p| format!("[{},{}]", p.start_tick, jint(p.end_tick)))
        .collect();

    // 赛后总结（`CMsgDotaMatch`）：picks_bans 就是 OpenDota 同名字段的来源。
    // gem 的 draft 采集器读的是 GameRules 的 Selected/Banned 槽位，本局（Turbo）
    // 只看到 ban 槽位的初始值，不是真正的选人顺序；两者都导出，别混。
    let mut picks_bans: Vec<String> = Vec::new();
    if let Some(details) = replay.messages.match_details.as_ref() {
        for (order, pb) in details.decoded.picks_bans.iter().enumerate() {
            picks_bans.push(format!(
                "{{\"order\":{order},\"is_pick\":{},\"team\":{},\"hero_id\":{}}}",
                pb.is_pick.unwrap_or(false),
                jint(pb.team),
                jint(pb.hero_id),
            ));
        }
    }

    // 出门装（开局装备栏里读到的初始物品）：OpenDota 的 purchase_log 把它们
    // 记在开赛前（本场约 −59 秒），而 combat log 里没有这些 PURCHASE 事件。
    let starting_items: Vec<String> = rec
        .players
        .starting_items
        .iter()
        .map(|s| {
            format!(
                "{{\"tick\":{},\"game_time_s\":{},\"npc\":\"{}\",\"item\":\"{}\",\"pid\":{}}}",
                s.tick,
                jint(s.game_time_s),
                esc(&s.npc_name),
                esc(&s.item_name),
                jint(s.target_player_id),
            )
        })
        .collect();

    let last_tick = obs.tick_seen.iter().copied().max().unwrap_or(replay.tick);
    let clock_json = format!(
        "{{\"duration_s\":{},\"game_time_s\":{},\"opendota_start_s\":{},\"combat_log_start_s\":{},\"combat_log_time_s\":{},\"game_start_time_s\":{},\"net_tick_offset\":{},\"game_start_tick\":{},\"start_offset\":{},\"last_tick\":{},\"post_game_tick\":{},\"pre_game_duration\":{}}}",
        jint(replay.clock.duration_s),
        jint(replay.clock.game_time_s),
        jint(replay.clock.opendota_start_s),
        jint(replay.clock.combat_log_start_s),
        jint(replay.clock.combat_log_time_s),
        jnum(clock.game_start_time_s, 2),
        clock.net_tick_offset,
        jint(clock.game_start_tick),
        jnum(start_offset, 2),
        last_tick,
        jint(replay.messages.post_game_tick),
        jint(pre_game),
    );

    let _ = writeln!(w, "{{");
    let _ = writeln!(w, "\"clock\":{clock_json},");
    let _ = writeln!(w, "\"team_slots\":[{}],", team_slots.join(","));
    let _ = writeln!(w, "\"players\":[{}],", players.join(","));
    let _ = writeln!(w, "\"draft\":[{}],", draft.join(","));
    let _ = writeln!(w, "\"runes\":[{}],", runes.join(","));
    let _ = writeln!(w, "\"buybacks\":[{}],", buybacks.join(","));
    let _ = writeln!(w, "\"ward_events\":[{}],", ward_events.join(","));
    let _ = writeln!(w, "\"chat\":[{}],", chat.join(","));
    let _ = writeln!(w, "\"chat_events\":[{}],", chat_events.join(","));
    let _ = writeln!(w, "\"chat_wheels\":[{}],", chat_wheels.join(","));
    let _ = writeln!(w, "\"meta_players\":[{}],", meta_players.join(","));
    let _ = writeln!(w, "\"picks_bans\":[{}],", picks_bans.join(","));
    let _ = writeln!(w, "\"starting_items\":[{}],", starting_items.join(","));
    let _ = writeln!(w, "\"pauses\":[{}]", pauses.join(","));
    let _ = writeln!(w, "}}");
}

/// `t,tick,pid,name,hp,maxHp,mp,maxMp,lvl,alive,x,y` —— 与 Java Fine 同格式。
fn write_fine(w: &mut impl Write, obs: &Tracks) {
    let _ = writeln!(w, "t,tick,pid,name,hp,maxHp,mp,maxMp,lvl,alive,x,y");
    for r in &obs.rows {
        let short = obs.names.get(&r.handle).map(String::as_str).unwrap_or("?");
        let full = format!("CDOTA_Unit_Hero_{short}");
        // alive 翻转：m_lifeState 0 = 存活，前端判据是 alive == 1。
        let alive = if r.life == 0 { 1 } else { 0 };
        // t 与 tick 都换算到 net tick（引擎）轴，与 hp.csv / combat 同轴。
        let tick = i64::from(r.tick) + obs.net_offset;
        let _ = writeln!(
            w,
            "{:.2},{},{},{},{},{},{:.0},{:.0},{},{},{:.1},{:.1}",
            tick as f64 / TICKS_PER_SECOND,
            tick,
            r.handle,
            full,
            r.hp,
            r.max_hp,
            r.mana,
            r.max_mana,
            r.level,
            alive,
            r.x,
            r.y
        );
    }
}

/// `t,idx,name,hp,maxHp,mp,maxMp,lvl,alive,x,y,respawn` —— 与 Java Snap 的 hp.csv 同格式。
/// respawn 恒为 -1：引擎那个值实测系统性偏大约 18 秒，下游本来就只用血量序列推复活。
fn write_hp(w: &mut impl Write, obs: &Tracks) {
    let mut rows: Vec<&HpRow> = obs.hp_rows.values().collect();
    rows.sort_by(|a, b| (a.tick, a.handle).cmp(&(b.tick, b.handle)));
    for r in rows {
        let _ = writeln!(
            w,
            "{:.1},{},CDOTA_Unit_Hero_{},{},{},{:.0},{:.0},{},{},{:.0},{:.0},-1",
            f64::from(r.tick) / TICKS_PER_SECOND,
            r.handle,
            r.short,
            r.hp,
            r.max_hp,
            r.mana,
            r.max_mana,
            r.level,
            r.alive,
            r.x,
            r.y
        );
    }
}

/// `name,entity_id,team,born,x,y,last,level` —— 与 Java Snap 的 ward.csv 同格式。
fn write_wards(w: &mut impl Write, obs: &Tracks) {
    let mut rows: Vec<&WardRow> = obs.wards.values().collect();
    rows.sort_by(|a, b| a.born.partial_cmp(&b.born).unwrap_or(std::cmp::Ordering::Equal));
    for r in rows {
        let _ = writeln!(
            w,
            "{},{},{},{:.1},{:.0},{:.0},{:.1},1",
            r.class, r.index, r.team, r.born, r.x, r.y, r.last
        );
    }
}

/// `items.csv`：`t,pid,hero,item1,...,item9`，与 Java Snap 的列结构一致。
///
/// 但格子里写的是**物品实体类名**（`CDOTA_Item_BlinkDagger`），不是 Java 那种
/// `blinkdagger` / `blade_mail` 混写的 key —— 导出一份原始名，转换留给分析层：
/// 那边本来就有中文名表、`_normalize_item_key` 和旧名别名，
/// 在 Rust 里再塞一张 id→key 表只会多一处要同步的东西。
fn write_items(w: &mut impl Write, obs: &Tracks) {
    // 行序必须锁死：`latest_items` 是 HashMap，遍历顺序每次运行都变，
    // 直接落盘会让同样的输入产出内容相同、行序随机的 items.csv
    // （实测同机连跑两次 md5 就不同）。hp.csv 早就排过序，这里补齐。
    let mut rows: Vec<&ItemsRow> = obs.items_rows.iter().collect();
    rows.sort_by_key(|r| (r.tick, r.handle));
    for r in rows {
        let pid = if r.pid == usize::MAX { -1i64 } else { r.pid as i64 };
        let _ = write!(
            w,
            "{:.1},{},{},{}",
            f64::from(r.tick) / TICKS_PER_SECOND,
            pid,
            r.handle,
            r.hero
        );
        for item in &r.items {
            let _ = write!(w, ",{item}");
        }
        let _ = writeln!(w);
    }
}

/// `econ.csv`：`t,tick,pid,team,team_slot,<ECON_FIELDS 顺序的 14 列>,gold,kills,deaths,assists,streak`。
///
/// `gold` 是 `m_iReliableGold + m_iUnreliableGold`（当前手上能花的钱），
/// 与 `earned_gold`（全局累计赚取）不是一回事，买装备会让前者掉、后者不动。
///
/// 一行 = 一个玩家在一个采样时刻。数值全是原始整数，不做 GPM/XPM 之类的派生。
fn write_econ(w: &mut impl Write, obs: &Tracks, start_offset: Option<f64>) {
    let _ = writeln!(
        w,
        "t,game_t,tick,pid,team,team_slot,nw,earned_gold,earned_xp,last_hits,denies,reliable,unreliable,gold_spent_buyback,creep_gold,hero_gold,neutral_gold,building_gold,other_gold,comeback_gold,gold,kills,deaths,assists,streak"
    );

    for r in &obs.econ_rows {
        let t = f64::from(r.tick) / TICKS_PER_SECOND;
        let _ = write!(w, "{t:.1},");
        // game_t 才是「比赛进行到第几秒」。t 是录像里的绝对时间，两者相差开场前的
        // 选人/加载期（本机实测 307 秒）。算 GPM/XPM 要用 game_t，用 t 会低一成多。
        // 拿不到总时长时留空，宁可显式缺一列，也不要给一个看起来合理的错数。
        match start_offset {
            Some(off) => {
                let _ = write!(w, "{:.1}", t - off);
            }
            None => {}
        }
        let _ = write!(
            w,
            ",{},{},{},{},{}",
            r.tick, r.pid, r.team, r.slot, r.v[0]
        );
        // earned_gold, earned_xp, last_hits, denies, reliable, unreliable, buyback
        for i in 1..8 {
            let _ = write!(w, ",{}", r.v[i]);
        }
        // 金币分项（creep/hero/neutral/building/other/comeback）
        for i in 8..ECON_FIELDS.len() {
            let _ = write!(w, ",{}", r.v[i]);
        }
        let _ = writeln!(
            w,
            ",{},{},{},{},{}",
            r.v[5] + r.v[6],
            r.kda[0],
            r.kda[1],
            r.kda[2],
            r.kda[3]
        );
    }
}

fn esc(s: &str) -> String {
    s.replace('\\', "\\\\").replace('"', "\\\"")
}

/// `visibility.csv`：`t,player_id,hero,entity_index,entity_serial,radiant,dire`。
///
/// 一行 = 某个英雄的可见状态**发生了变化**，不是逐 tick 采样：gem 的
/// `Timeline::flush` 只在 `before != after` 时才记一条，所以整场只有几千行。
///
/// `radiant` / `dire` 分别是「这一位在天辉视野掩码里」和「在夜魇视野掩码里」的
/// 状态（`visible` / `hidden` / `unknown`）。**要判断「他有没有被敌方看见」，
/// 必须按他的队伍取对面那一列**：天辉英雄看 `dire`，夜魇英雄看 `radiant`。
/// 导出端不做这个换算 —— 换算写死了，遇到非 10 人局或换边就全反。
fn write_visibility(
    w: &mut impl Write,
    v: &gem_core::collectors::VisibilityRecords,
    offset: i64,
) {
    let _ = writeln!(w, "t,player_id,hero,entity_index,entity_serial,radiant,dire");
    for e in &v.hero_events {
        let _ = writeln!(
            w,
            "{:.2},{},{},{},{},{},{}",
            (i64::from(e.tick) + offset) as f64 / TICKS_PER_SECOND,
            e.player_id,
            &*e.hero_name,
            e.entity_index,
            e.entity_serial,
            e.radiant_state.as_str(),
            e.dire_state.as_str(),
        );
    }
}

/// 与 Dump.class 的 combat.jsonl 同字段。只写下游真正读的那几个，少写少错。
fn write_combat(w: &mut impl Write, obs: &Tracks) {
    for r in &obs.combat {
        // 坐标只在两个字段都拿到时才写（Dump.java 的 ABILITY/DAMAGE 事件带顶层 x/y，
        // 下游 dota_fight_html._combat_event_location 读它；缺了就不写，别写 0）。
        let mut extra = String::new();
        if let (Some(x), Some(y)) = (r.x, r.y) {
            extra.push_str(&format!(",\"x\":{:.1},\"y\":{:.1}", x, y));
        }
        // 第二批新增键：老解析器不认识就跳过，不影响它读前面的老字段。
        // tick/g 是时间轴的两种口径（回放 tick 与比赛秒）；ai/ti 是逐事件幻象标志；
        // stun 只写非零；gr/xr 只在 GOLD/XP 事件写（0 也是有效原因码）；
        // rt 只在符文事件写；vn 只在 PURCHASE 写；dt 只在有伤害类型时写；al 只写非零。
        extra.push_str(&format!(",\"tick\":{}", r.tick));
        if let Some(g) = r.g {
            extra.push_str(&format!(",\"g\":{g:.2}"));
        }
        if r.ai {
            extra.push_str(",\"ai\":true");
        }
        if r.ti {
            extra.push_str(",\"ti\":true");
        }
        if r.stun > 0.0 {
            extra.push_str(&format!(",\"stun\":{:.2}", r.stun));
        }
        if r.wl {
            extra.push_str(",\"wl\":true");
        }
        if let Some(v) = r.gr {
            extra.push_str(&format!(",\"gr\":{v}"));
        }
        if let Some(v) = r.xr {
            extra.push_str(&format!(",\"xr\":{v}"));
        }
        if let Some(v) = r.rt {
            extra.push_str(&format!(",\"rt\":{v}"));
        }
        if !r.vn.is_empty() {
            extra.push_str(&format!(",\"vn\":\"{}\"", esc(&r.vn)));
        }
        if !r.dt.is_empty() {
            extra.push_str(&format!(",\"dt\":\"{}\"", r.dt));
        }
        if r.al > 0 {
            extra.push_str(&format!(",\"al\":{}", r.al));
        }
        let _ = writeln!(
            w,
            "{{\"t\":{:.2},\"type\":\"{}\",\"atk\":\"{}\",\"tgt\":\"{}\",\"inf\":\"{}\",\"val\":{},\"at\":{},\"tt\":{},\"mdur\":{:.1},\"src\":\"{}\"{}}}",
            r.t,
            r.ty,
            esc(&r.atk),
            esc(&r.tgt),
            esc(&r.inf),
            r.val,
            r.at,
            r.tt,
            r.mdur,
            esc(&r.src),
            extra
        );
    }
}