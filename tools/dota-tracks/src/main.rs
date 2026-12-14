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

use gem_core::replay::{Replay, ReplayObserver, parse_replay_file};
use gem_core::schema::{FieldPath, FieldValue, SendTableSchema};
use gem_core::state::entities::{Entity, EntityOp, resolve_field};

const TICKS_PER_SECOND: f64 = 30.0;
const CELL_SIZE: f64 = 128.0;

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
    /// 玩家槽位 -> 最新等级
    pid_level: [i64; 16],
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
        }
    }
}

impl ReplayObserver for Tracks {
    fn on_tick_start(&mut self, _replay: &Replay, net_tick: u32) {
        self.tick_seen.push(net_tick);
    }

    fn on_entity(&mut self, tick: u32, schema: &SendTableSchema, entity: &Entity, op: EntityOp) {
        let name = &*entity.class_name;
        if !name.starts_with("CDOTA_Unit_Hero_") || op.has(EntityOp::DELETED) {
            return;
        }
        self.hero_hits += 1;

        let key = entity.serializer.map(|s| s.index() as u32);
        let paths = self.paths.entry(key).or_insert_with(|| HeroPaths::build(schema, entity));

        if let Some(prev) = self.last_sample.get(&entity.index) {
            if tick.saturating_sub(*prev) < self.stride {
                return;
            }
        }

        let Some((x, y)) = paths.pos(entity) else { return };

        let hp = e_get(entity, &paths.hp).and_then(as_f64).unwrap_or(0.0) as i64;
        let max_hp = e_get(entity, &paths.max_hp).and_then(as_f64).unwrap_or(1.0) as i64;
        let mana = e_get(entity, &paths.mana).and_then(as_f64).unwrap_or(0.0);
        let max_mana = e_get(entity, &paths.max_mana).and_then(as_f64).unwrap_or(0.0);
        let level = e_get(entity, &paths.level).and_then(as_f64).unwrap_or(0.0) as i64;
        let life = e_get(entity, &paths.life_state).and_then(as_u32).unwrap_or(0) as i64;

        self.last_sample.insert(entity.index, tick);
        self.names
            .entry(entity.index)
            .or_insert_with(|| name.trim_start_matches("CDOTA_Unit_Hero_").to_string());
        self.rows.push(Row { tick, handle: entity.index, x, y, hp, max_hp, mana, max_mana, level, life });
    }
}

fn main() -> ExitCode {
    let mut args = std::env::args().skip(1);
    let Some(path) = args.next().map(PathBuf::from) else {
        eprintln!("usage: dota-tracks <demo> [stride_ticks=1]");
        return ExitCode::from(2);
    };
    let stride: u32 = args.next().and_then(|s| s.parse().ok()).unwrap_or(1);

    let mut obs = Tracks::new(stride);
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

    let stdout = std::io::stdout();
    let mut w = BufWriter::new(stdout.lock());
    // 直接输出与 Java Fine 的 fine.csv 同格式，前端 dota_fight_html.read_fine 零改动
    let _ = writeln!(w, "t,tick,pid,name,hp,maxHp,mp,maxMp,lvl,alive,x,y");
    for r in &obs.rows {
        let short = obs.names.get(&r.handle).map(String::as_str).unwrap_or("?");
        let full = if short.starts_with("CDOTA_Unit_Hero_") {
            short.to_string()
        } else {
            format!("CDOTA_Unit_Hero_{short}")
        };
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
    ExitCode::SUCCESS
}