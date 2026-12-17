"""Pure-Python parser and deterministic aggregation for dota-tracks econ.csv."""
from __future__ import annotations

import csv
import math
import os
from typing import Any

ECON_COLUMNS = (
    "t", "game_t", "tick", "pid", "team", "team_slot", "nw", "earned_gold",
    "earned_xp", "last_hits", "denies", "reliable", "unreliable",
    "gold_spent_buyback", "creep_gold", "hero_gold", "neutral_gold",
    "building_gold", "other_gold", "comeback_gold", "gold", "kills", "deaths",
    "assists", "streak",
)


def read_econ(path: str, *, duration: int | None = None) -> list[dict[str, Any]]:
    """Read econ.csv; ignore pre-game samples and retain nullable game_t."""
    rows: list[dict[str, Any]] = []
    if not os.path.exists(path):
        return rows
    with open(path, newline="", encoding="utf-8") as fh:
        for raw in csv.DictReader(fh):
            if not raw or not raw.get("pid"):
                continue
            try:
                row = {
                    k: (float(raw[k]) if k == "game_t" and raw.get(k)
                        else None if k == "game_t"
                        else float(raw[k]) if k == "t"
                        else int(raw[k]))
                    for k in ECON_COLUMNS
                }
            except (KeyError, TypeError, ValueError):
                continue
            # A blank game_t is retained as unknown, but negative time rows are
            # replay setup/initialization rather than in-match economy.
            if math.isfinite(row['t']) and (row['game_t'] is None or math.isfinite(row['game_t'])):
                rows.append(row)
    # The first part of the export contains draft/setup (negative game_t);
    # retain null-time records for diagnostics but never turn them into facts.
    return [r for r in rows if r['game_t'] is None or r['game_t'] >= 0]


def aggregate_econ(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Collapse raw snapshots into latest player facts and longitudinal curves."""
    latest: dict[int, dict[str, Any]] = {}
    curves: dict[str, dict[int, list[tuple[float, int | float]]]] = {
        k: {} for k in ("nw", "earned_gold", "earned_xp", "last_hits", "denies", "gold")
    }
    teams: dict[tuple[float, int], dict[int, int]] = {}
    rows = sorted(rows, key=lambda r: (
        r.get("game_t") is None,
        float(r.get("game_t") if r.get("game_t") is not None else r["t"]),
        float(r["t"]), int(r["pid"]),
    ))
    for row in rows:
        pid = int(row["pid"])
        latest[pid] = row
        game_t = row.get("game_t")
        if game_t is None or float(game_t) < 0:
            continue
        for field in curves:
            curves[field].setdefault(pid, []).append((float(game_t), row[field]))
        teams.setdefault((float(game_t), int(row["team"])), {})[pid] = int(row["nw"])

    players: dict[int, dict[str, Any]] = {}
    for pid, row in latest.items():
        game_t = row.get("game_t")
        minutes = float(game_t) / 60 if game_t is not None and float(game_t) > 0 else None
        out = dict(row)
        out.update({
            "gpm": round(row["earned_gold"] / minutes, 1) if minutes else None,
            "xpm": round(row["earned_xp"] / minutes, 1) if minutes else None,
            "xpm_quality": "capped_at_level_30" if row["earned_xp"] >= 64400 else "derived",
            "source": "dem.econ.csv",
        })
        players[pid] = out

    # 只接受十人齐全的同一时刻，绝不把缺席的玩家按零经济计算。
    frames: dict[float, dict[int, dict]] = {}
    for r in rows:
        if r['game_t'] is not None and r['game_t'] >= 0:
            frames.setdefault(r['game_t'], {})[r['pid']] = r
    fields = dict(gold_t='earned_gold', xp_t='earned_xp', lh_t='last_hits',
                  dn_t='denies', net_worth_t='nw')
    minute_curves: dict[int, dict[str, list[int]]] = {pid: {key: [] for key in fields} for pid in players}
    radiant_gold_adv: list[int] = []
    radiant_xp_adv: list[int] = []
    nearest: dict[int, float] = {}
    for t, frame in sorted(frames.items()):
        if set(frame) != set(range(10)) or any(
            (r['team'], r['team_slot']) != (2 + pid // 5, pid % 5)
            for pid, r in frame.items()
        ):
            continue
        # 取整分钟附近的快照，允许起点和整分边界有一个采样周期的误差。
        minute = round(t / 60)
        delta = abs(t - minute * 60)
        if delta <= 2.2 and (minute not in nearest or delta < abs(nearest[minute] - minute * 60)):
            nearest[minute] = t
    for minute in range(len(nearest)):
        if minute not in nearest:
            break
        frame = frames[nearest[minute]]
        for pid, r in frame.items():
            for key, source in fields.items():
                minute_curves[pid][key].append(r[source])
        for target, field in ((radiant_gold_adv, 'nw'), (radiant_xp_adv, 'earned_xp')):
            target.append(sum(r[field] if r['team'] == 2 else -r[field] for r in frame.values()))

    return {
        "players": players,
        "latest": latest,
        "curves": curves,
        "minute_curves": minute_curves,
        "radiant_gold_adv": radiant_gold_adv,
        "radiant_xp_adv": radiant_xp_adv,
        "team_net_worth_curve": [
            {"game_t": t, "team": team, "net_worth": sum(values.values())}
            for (t, team), values in sorted(teams.items())
        ],
        "sample_count": len(rows),
        "missing_game_t": sum(1 for row in rows if row.get("game_t") is None),
    }


def attach_econ(match: dict, rows: list[dict]) -> bool:
    """只合并与实际阵容、终局时刻匹配的十人快照，保留外源结算值。"""
    roster = match.get('players') or []
    if len(roster) != 10 or not rows:
        return False
    if (match.get('_stratz') or match.get('od_data', {}).get('has_parsed')
            or not match.get('duration')):
        return False
    facts = aggregate_econ(rows)
    players = facts['players']
    if set(players) != set(range(10)):
        return False
    mapped = {}
    for player in roster:
        slot = int(player['player_slot'])
        if slot not in (*range(5), *range(128, 133)):
            return False
        pid = slot if slot < 5 else slot - 123
        row = players[pid]
        if (row['team'], row['team_slot']) != (2 + pid // 5, pid % 5) or pid in mapped:
            return False
        if row['game_t'] is None:
            return False
        mapped[pid] = player
    n = len(facts['radiant_gold_adv'])
    first_times = [min((t for t, _ in facts['curves']['nw'].get(pid, [])), default=float('inf'))
                   for pid in range(10)]
    if max(first_times) > 5 or min(first_times) < 0:
        return False
    if any(
        len(curves['gold_t']) != n
        for curves in facts['minute_curves'].values()
    ):
        return False
    if len({(p['game_t'], p['tick']) for p in players.values()}) != 1:
        return False
    latest_game_t = max(p['game_t'] for p in players.values())
    if n < 2 or latest_game_t - 60 * (n - 1) > 63:
        return False
    if match.get('duration') and abs(latest_game_t - match['duration']) > 4:
        return False
    for pid, player in mapped.items():
        row = players[pid]
        for key, values in facts['minute_curves'][pid].items():
            player[key] = values
        player['dem_gold_t'] = facts['minute_curves'][pid]['gold_t']
        player['dem_xp_t'] = facts['minute_curves'][pid]['xp_t']
        player['dem_lh_t'] = facts['minute_curves'][pid]['lh_t']
        player['dem_dn_t'] = facts['minute_curves'][pid]['dn_t']
        player['dem_net_worth_t'] = facts['minute_curves'][pid]['net_worth_t']
        for key, source in (('net_worth', 'nw'), ('gold_per_min', 'gpm'), ('xp_per_min', 'xpm'),
                            ('gold', 'gold'), ('kills', 'kills'), ('deaths', 'deaths'),
                            ('assists', 'assists'), ('last_hits', 'last_hits'), ('denies', 'denies')):
            if player.get(key) is None:
                player[key] = row[source]
        player['dem_econ_source'] = 'econ.csv'
        player['dem_income'] = {k: row[k] for k in ('creep_gold', 'hero_gold', 'neutral_gold',
                                                    'building_gold', 'other_gold', 'comeback_gold',
                                                    'gold_spent_buyback')}
    for key in ('radiant_gold_adv', 'radiant_xp_adv'):
        match[key] = facts[key]
    match['_dem_econ'] = dict(sample_count=len(rows), minutes=n - 1,
                              adjusted=False,
                              xpm_limited_by_level_cap=any(p['earned_xp'] >= 64400 for p in players.values()))
    return True
