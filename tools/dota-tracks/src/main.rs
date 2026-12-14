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

use gem_core::collectors::EntityCollectors;
use gem_core::replay::{EntityReplayState, Replay, ReplayObserver, parse_replay_file};
use gem_core::schema::{FieldPath, FieldValue, SendTableSchema};
use gem_core::state::combat_log::CombatLogEntry;
use gem_core::state::entities::{Entity, EntityOp, resolve_field};

const TICKS_PER_SECOND: f64 = 30.0;
const CELL_SIZE: f64 = 128.0;
/// hp/items 这类「状态快照」的采样间隔，取 Java Snap 的 2.1 秒 —— 团队里
/// 所有降采样（`build_fight_block` 的 brief 模式抽稀一半）都以它为基准，
/// 比它更稀就没法在分析层「抽一半」而不失真了。导出端只保证够细，
/// 至于喂给模型多少，是分析层的事。
/// Dota 2 是 30 tick/秒，63 / 30 = 2.1 秒。
const SNAPSHOT_TICKS: u32 = 63;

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
            last_snapshot_tick: 0,
            skip_fine: false,
            wards: HashMap::new(),
            ward_paths: HashMap::new(),
            combat: Vec::new(),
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
            let t = f64::from(tick) / TICKS_PER_SECOND;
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
        let t = entry
            .timestamp_s
            .map(f64::from)
            .or(entry.game_time_s.map(|v| v as f64))
            .unwrap_or(0.0);
        self.combat.push(CombatRow {
            t,
            ty: format!("DOTA_COMBATLOG_{}", entry.log_type.as_str()),
            atk: entry.attacker_name.to_string(),
            tgt: entry.target_name.to_string(),
            inf: entry.inflictor_name.to_string(),
            val: i64::from(entry.value),
            at: entry.attacker_team.unwrap_or(0) as i64,
            tt: entry.target_team.unwrap_or(0) as i64,
            mdur: entry.modifier_duration_s.unwrap_or(0.0) as f64,
            src: entry.damage_source_name.to_string(),
        });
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

    match out_dir {
        Some(dir) => {
            // 视野：gem 的采集器在包末才结算，解析完一次性取出。
            // 它的方法是 pub(super)，外部只能这样拿。
            let visibility = obs
                .collectors
                .take()
                .map(|c| c.finish_for_match(&replay).visibility);
            if let Some(v) = &visibility {
                eprintln!(
                    "视野事件 {} 条（英雄），实体事件 {} 条",
                    v.hero_events.len(),
                    v.entity_events.len()
                );
            }
            if let Err(e) = write_all(&dir, &obs, visibility.as_ref()) {
                eprintln!("写入 {} 失败：{e}", dir.display());
                return ExitCode::FAILURE;
            }
            eprintln!("已写出 {} 下的 fine/hp/ward/items/combat/visibility", dir.display());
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
    vis: Option<&gem_core::collectors::VisibilityRecords>,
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
    let mut f = BufWriter::new(std::fs::File::create(dir.join("combat.jsonl"))?);
    write_combat(&mut f, obs);
    f.flush()?;
    if let Some(v) = vis {
        let mut f = BufWriter::new(std::fs::File::create(dir.join("visibility.csv"))?);
        write_visibility(&mut f, v);
        f.flush()?;
    }
    Ok(())
}

/// `t,tick,pid,name,hp,maxHp,mp,maxMp,lvl,alive,x,y` —— 与 Java Fine 同格式。
fn write_fine(w: &mut impl Write, obs: &Tracks) {
    let _ = writeln!(w, "t,tick,pid,name,hp,maxHp,mp,maxMp,lvl,alive,x,y");
    for r in &obs.rows {
        let short = obs.names.get(&r.handle).map(String::as_str).unwrap_or("?");
        let full = format!("CDOTA_Unit_Hero_{short}");
        // alive 翻转：m_lifeState 0 = 存活，前端判据是 alive == 1。
        let alive = if r.life == 0 { 1 } else { 0 };
        let _ = writeln!(
            w,
            "{:.2},{},{},{},{},{},{:.0},{:.0},{},{},{:.1},{:.1}",
            f64::from(r.tick) / TICKS_PER_SECOND,
            r.tick,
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
    for r in &obs.items_rows {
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
fn write_visibility(w: &mut impl Write, v: &gem_core::collectors::VisibilityRecords) {
    let _ = writeln!(w, "t,player_id,hero,entity_index,entity_serial,radiant,dire");
    for e in &v.hero_events {
        let _ = writeln!(
            w,
            "{:.2},{},{},{},{},{},{}",
            f64::from(e.tick) / TICKS_PER_SECOND,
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
        let _ = writeln!(
            w,
            "{{\"t\":{:.2},\"type\":\"{}\",\"atk\":\"{}\",\"tgt\":\"{}\",\"inf\":\"{}\",\"val\":{},\"at\":{},\"tt\":{},\"mdur\":{:.1},\"src\":\"{}\"}}",
            r.t,
            r.ty,
            esc(&r.atk),
            esc(&r.tgt),
            esc(&r.inf),
            r.val,
            r.at,
            r.tt,
            r.mdur,
            esc(&r.src)
        );
    }
}