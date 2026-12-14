"""Pure-Python parser and deterministic aggregation for dota-tracks econ.csv."""
from __future__ import annotations

import csv
import os
from typing import Any

ECON_COLUMNS = (
    "t", "game_t", "tick", "pid", "team", "team_slot", "nw", "earned_gold",
    "earned_xp", "last_hits", "denies", "reliable", "unreliable",
    "gold_spent_buyback", "creep_gold", "hero_gold", "neutral_gold",
    "building_gold", "other_gold", "comeback_gold", "gold", "kills", "deaths",
    "assists", "streak",
)


def read_econ(path: str) -> list[dict[str, Any]]:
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
            if row["game_t"] is None or row["game_t"] >= 0:
                rows.append(row)
    rows.sort(key=lambda r: (float(r["t"]), int(r["pid"])))
    return rows


def aggregate_econ(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Collapse raw snapshots into latest player facts and longitudinal curves."""
    latest: dict[int, dict[str, Any]] = {}
    curves: dict[str, dict[int, list[tuple[float, int | float]]]] = {
        k: {} for k in ("nw", "earned_gold", "earned_xp", "last_hits", "denies", "gold")
    }
    teams: dict[tuple[float, int], dict[int, int]] = {}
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

    return {
        "players": players,
        "latest": latest,
        "curves": curves,
        "team_net_worth_curve": [
            {"game_t": t, "team": team, "net_worth": sum(values.values())}
            for (t, team), values in sorted(teams.items())
        ],
        "sample_count": len(rows),
        "missing_game_t": sum(1 for row in rows if row.get("game_t") is None),
    }
