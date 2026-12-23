"""``dota_clip_plan`` 的单测：合成一局五类高光都有的最小数据集。"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest

import dota_clip_plan as plan

HEROES = {
    1: {"name": "npc_dota_hero_lina", "localized_name": "莉娜"},
    2: {"name": "npc_dota_hero_axe", "localized_name": "斧王"},
    3: {"name": "npc_dota_hero_lich", "localized_name": "巫妖"},
    4: {"name": "npc_dota_hero_crystal_maiden", "localized_name": "水晶室女"},
    5: {"name": "npc_dota_hero_lion", "localized_name": "莱恩"},
    6: {"name": "npc_dota_hero_antimage", "localized_name": "敌法师"},
    7: {"name": "npc_dota_hero_huskar", "localized_name": "哈斯卡"},
    8: {"name": "npc_dota_hero_pudge", "localized_name": "帕吉"},
    9: {"name": "npc_dota_hero_invoker", "localized_name": "祈求者"},
    10: {"name": "npc_dota_hero_sven", "localized_name": "斯温"},
}
HERO_OF_PID = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
NAME_OF_PID = ["Lina", "Axe", "Lich", "CrystalMaiden", "Huskar",
               "Antimage", "Lion", "Pudge", "Invoker", "Sven"]
NPC = {
    "lina": "npc_dota_hero_lina", "axe": "npc_dota_hero_axe",
    "maiden": "npc_dota_hero_crystal_maiden",
    "antimage": "npc_dota_hero_antimage", "lion": "npc_dota_hero_lion",
    "pudge": "npc_dota_hero_pudge", "invoker": "npc_dota_hero_invoker",
    "sven": "npc_dota_hero_sven", "huskar": "npc_dota_hero_huskar",
}


def make_match() -> dict:
    players = []
    for pid in range(10):
        players.append({
            "player_slot": pid if pid < 5 else 128 + (pid - 5),
            "hero_id": HERO_OF_PID[pid],
        })
    row = [{"deaths": 0, "killed": {}} for _ in range(10)]
    row[0] = {"deaths": 0, "killed": {NPC["antimage"]: 1, NPC["invoker"]: 1}}
    for pid in (5, 7, 8, 9):        # 夜魇 4 人阵亡
        row[pid] = {"deaths": 1, "killed": {}}
    return {
        "match_id": 123456,
        "duration": 1200,
        "players": players,
        "teamfights": [{
            "start": 400, "end": 412, "deaths": 4, "players": row,
            "_events": [
                {"victim_hero": 6, "killer_hero": 1},
                {"victim_hero": 9, "killer_hero": 1},
                {"victim_hero": 8, "killer_hero": 2},
                {"victim_hero": 10, "killer_hero": 2},
            ],
        }],
    }


def write_world(root: str, *, with_fine: bool = True, with_winchance: bool = True) -> None:
    os.makedirs(root, exist_ok=True)
    combat = [
        # 焦点击杀（t=250，g=150 → 2:30）：243 起莉娜与敌法师互有伤害（间隔 ≤3s），
        # 窗口应从 242.2 开，而不是固定的 250-4=246
        {"t": 243.0, "type": "DOTA_COMBATLOG_DAMAGE", "atk": NPC["lina"], "tgt": NPC["antimage"], "val": 100},
        {"t": 246.0, "type": "DOTA_COMBATLOG_DAMAGE", "atk": NPC["antimage"], "tgt": NPC["lina"], "val": 100},
        {"t": 248.5, "type": "DOTA_COMBATLOG_DAMAGE", "atk": NPC["lina"], "tgt": NPC["antimage"], "val": 150},
        {"t": 250.0, "type": "DOTA_COMBATLOG_DEATH", "atk": NPC["lina"], "tgt": NPC["antimage"]},
        # 多杀：300 杀帕吉、305 杀祈求者 → MULTIKILL(val=2) 在 305
        {"t": 300.0, "type": "DOTA_COMBATLOG_DEATH", "atk": NPC["lina"], "tgt": NPC["pudge"]},
        {"t": 305.0, "type": "DOTA_COMBATLOG_DEATH", "atk": NPC["lina"], "tgt": NPC["invoker"]},
        {"t": 305.0, "type": "DOTA_COMBATLOG_MULTIKILL", "atk": NPC["lina"], "val": 2},
        # 逃生：699.5 挨了敌法师一记（300）
        {"t": 699.5, "type": "DOTA_COMBATLOG_DAMAGE", "atk": NPC["antimage"], "tgt": NPC["lina"], "val": 300},
        # 救人：898 莉娜挨打，900 水晶室女治疗 400
        {"t": 898.0, "type": "DOTA_COMBATLOG_DAMAGE", "atk": NPC["antimage"], "tgt": NPC["lina"], "val": 300},
        {"t": 900.0, "type": "DOTA_COMBATLOG_HEAL", "atk": NPC["maiden"], "tgt": NPC["lina"], "val": 400},
        # 残血反杀：1099.5 莉娜挨了斯温一记，1100 只剩 12% 血，1101 反杀斯温（之后没死）
        {"t": 1099.5, "type": "DOTA_COMBATLOG_DAMAGE", "atk": NPC["sven"], "tgt": NPC["lina"], "val": 300},
        {"t": 1101.0, "type": "DOTA_COMBATLOG_DEATH", "atk": NPC["lina"], "tgt": NPC["sven"]},
    ]
    with open(os.path.join(root, "combat.jsonl"), "w", encoding="utf-8") as fh:
        for e in combat:
            fh.write(json.dumps(e) + "\n")

    with open(os.path.join(root, "meta.json"), "w", encoding="utf-8") as fh:
        json.dump({"clock": {"net_tick_offset": 590, "start_offset": 100.0}}, fh)

    with open(os.path.join(root, "hp.csv"), "w", encoding="utf-8") as fh:
        fh.write("800.0,1,CDOTA_Unit_Hero_Antimage,1000,1400,0,0,20,1,0,0\n")
        fh.write("900.0,2,CDOTA_Unit_Hero_Lina,100,1000,0,0,20,1,0,0\n")

    if with_fine:
        lines = []
        for t, hp in ((698.0, 400), (699.0, 300), (699.5, 80), (700.0, 200), (700.5, 500),
                      (900.0, 100), (1100.0, 120)):
            lines.append(f"{t},1,1,CDOTA_Unit_Hero_Lina,{hp},1000,300,500,20,1,0.0,0.0")
        for t in (699.5, 700.0, 700.5):
            lines.append(f"{t},2,2,CDOTA_Unit_Hero_Antimage,800,1400,300,500,20,1,100.0,100.0")
        # 斯温在 1100 时贴在莉娜身边（追兵 1 人）
        lines.append("1100.0,3,3,CDOTA_Unit_Hero_Sven,1200,1400,300,500,20,1,100.0,100.0")
        with open(os.path.join(root, "fine.csv"), "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")

    if with_winchance:
        series = []
        for t in range(0, 1201, 30):
            v = 0.5 if t < 410 else 0.25
            series.append([t, v])
        with open(os.path.join(root, "winchance.json"), "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "curve": {"start": 0, "end": 1200,
                                               "series": series, "chance": []}}, fh)


class ClipPlanTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="clip_plan_")
        write_world(self.tmp)
        self.match = make_match()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_full_plan_five_kinds(self) -> None:
        task = plan.build_task(self.match, self.tmp, HEROES, focus_pids=[0],
                               dem_url="http://example/x.dem.bz2", dem_bytes=123)
        kinds = [c["kind"] for c in task["clips"]]
        self.assertEqual(kinds, ["focus_kill", "multi_kill", "teamfight",
                                 "escape", "rescue", "clutch_kill"])
        self.assertNotIn("control", kinds)
        self.assertEqual(task["focus"], {"pids": [0], "source": "explicit"})
        self.assertEqual(task["clock"]["start_offset"], 100.0)
        self.assertEqual(task["dem"]["url"], "http://example/x.dem.bz2")
        # 时间轴：t0/t1 与 net_tick 对得上
        for c in task["clips"]:
            self.assertEqual(c["net_tick0"], int(round(c["t0"] * 30)))
            self.assertEqual(c["net_tick1"], int(round(c["t1"] * 30)))
            self.assertLess(c["t0"], c["t1"])
        by_kind = {c["kind"]: c for c in task["clips"]}
        tf = by_kind["teamfight"]
        self.assertIn("胜率最大拐点", tf["label"])
        self.assertEqual(tf["why"]["win_delta"], -25.0)
        self.assertIn("50%", tf["narration"])
        self.assertIn("25%", tf["narration"])
        esc = by_kind["escape"]
        self.assertEqual(esc["why"]["hp_low_pct"], 8.0)
        self.assertEqual(esc["why"]["chasers"], 1)
        self.assertEqual(esc["why"]["escaped_by"], "hp")
        self.assertEqual(esc["camera"], {"pid": 0, "mode": 3})
        self.assertIn("极限逃生", esc["label"])
        self.assertNotIn("反杀", esc["narration"])
        ck = by_kind["clutch_kill"]
        self.assertEqual(ck["why"]["hp_low_pct"], 12.0)
        self.assertEqual(ck["why"]["victims"], ["斯温"])
        self.assertEqual(ck["why"]["chasers"], 1)
        self.assertEqual(ck["camera"], {"pid": 0, "mode": 3})
        self.assertIn("残血反杀", ck["label"])
        self.assertIn("反杀", ck["narration"])
        self.assertIn("斯温", ck["narration"])
        self.assertIn("12.0%", ck["narration"])
        # 莉娜 1101 反杀斯温同时也是焦点击杀，但重叠时被分更高的残血反杀顶掉
        self.assertEqual(
            len([c for c in task["clips"] if c["kind"] == "focus_kill"]), 1)
        res = by_kind["rescue"]
        self.assertEqual(res["camera"]["pid"], 3)
        self.assertIn("水晶室女", res["narration"])
        multi = by_kind["multi_kill"]
        self.assertEqual(multi["why"]["val"], 2)
        self.assertIn("双杀", multi["label"])

    def test_narration_uses_hero_names_not_slang(self) -> None:
        task = plan.build_task(self.match, self.tmp, HEROES, focus_pids=[0])
        for c in task["clips"]:
            for bad in ("焦点玩家", "敌方大哥", "对面大哥", "对面核心"):
                self.assertNotIn(bad, c["narration"])
                self.assertNotIn(bad, c["label"])

    def test_kill_window_follows_damage_events(self) -> None:
        task = plan.build_task(self.match, self.tmp, HEROES, focus_pids=[0])
        fk = next(c for c in task["clips"] if c["kind"] == "focus_kill")
        # 243 起双方交手 → 242.2 开窗（若还是固定前 4 秒会是 246）
        self.assertAlmostEqual(fk["t0"], 242.2, places=2)
        self.assertAlmostEqual(fk["t1"], 251.5, places=2)
        self.assertEqual(fk["why"]["engage_s"], 7.8)
        # 多杀的首杀（300 杀帕吉）前没有交手伤害 → 退回首杀 - 3.0
        mk = next(c for c in task["clips"] if c["kind"] == "multi_kill")
        self.assertAlmostEqual(mk["t0"], 297.0, places=2)
        self.assertAlmostEqual(mk["t1"], 306.5, places=2)

    def test_no_focus_falls_back_to_mvp(self) -> None:
        task = plan.build_task(self.match, self.tmp, HEROES, focus_pids=None)
        self.assertEqual(task["focus"]["source"], "mvp")
        # 莉娜 4 杀全场最高 → MVP
        self.assertEqual(task["focus"]["pids"], [0])
        self.assertTrue(task["clips"])

    def test_missing_fine_warns_and_skips_escape(self) -> None:
        root = tempfile.mkdtemp(prefix="clip_plan_nofine_")
        try:
            write_world(root, with_fine=False)
            task = plan.build_task(self.match, root, HEROES, focus_pids=[0])
            self.assertTrue(any("fine" in w for w in task["warnings"]))
            got = [c["kind"] for c in task["clips"]]
            self.assertNotIn("escape", got)
            self.assertNotIn("clutch_kill", got)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_missing_winchance_has_no_swing_claim(self) -> None:
        root = tempfile.mkdtemp(prefix="clip_plan_nowin_")
        try:
            write_world(root, with_winchance=False)
            task = plan.build_task(self.match, root, HEROES, focus_pids=[0])
            tf = [c for c in task["clips"] if c["kind"] == "teamfight"][0]
            self.assertNotIn("胜率", tf["label"])
            self.assertNotIn("胜率", tf["narration"])
            self.assertNotIn("win_delta", tf["why"])
        finally:
            shutil.rmtree(root, ignore_errors=True)


class SelectClipsTest(unittest.TestCase):
    @staticmethod
    def _c(kind: str, t0: float, t1: float, score: float) -> dict:
        return {"kind": kind, "t0": t0, "t1": t1, "score": score,
                "label": kind, "narration": "", "caption": "",
                "camera": {"pid": 0, "mode": 3}, "why": {}}

    def test_overlap_keeps_higher_score(self) -> None:
        cands = [self._c("focus_kill", 100, 106, 2.8),
                 self._c("clutch_kill", 98, 108, 5.6)]
        out = plan.select_clips(cands)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["kind"], "clutch_kill")

    def test_quota_limits_teamfights(self) -> None:
        cands = [self._c("teamfight", i * 100, i * 100 + 20, 10 - i) for i in range(5)]
        out = plan.select_clips(cands)
        self.assertEqual(len(out), 3)
        self.assertEqual([c["kind"] for c in out], ["teamfight"] * 3)

    def test_total_budget_and_clip_cap(self) -> None:
        cands = [self._c("focus_kill", i * 100, i * 100 + 60, 10 - i) for i in range(4)]
        out = plan.select_clips(cands, {"max_total_seconds": 100, "max_clip_seconds": 25})
        # 单段被截到 25 秒；100 秒预算 → 只能放 4 段 ×25 = 100
        self.assertEqual(len(out), 4)
        self.assertTrue(all(c["t1"] - c["t0"] == 25 for c in out))
        out2 = plan.select_clips(cands, {"max_total_seconds": 60, "max_clip_seconds": 25})
        self.assertEqual(len(out2), 2)

    def test_max_clips(self) -> None:
        cands = [self._c("focus_kill", i * 50, i * 50 + 5, 2.8) for i in range(5)]
        out = plan.select_clips(cands, {"max_clips": 2})
        self.assertEqual(len(out), 2)
        self.assertEqual([c["id"] for c in out], ["h01", "h02"])

    def test_output_sorted_by_time(self) -> None:
        cands = [self._c("teamfight", 500, 520, 9), self._c("focus_kill", 100, 106, 2.8)]
        out = plan.select_clips(cands)
        self.assertEqual([c["kind"] for c in out], ["focus_kill", "teamfight"])


if __name__ == "__main__":
    unittest.main()
