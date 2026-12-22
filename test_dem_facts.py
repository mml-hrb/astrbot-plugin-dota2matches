import csv
import json
import os
import tempfile
import unittest

import dota_dem_facts
from dota_format import parsed_gaps, parsed_state


def _hp_row(t, alive, name):
    # 与 _read_hp 同形：(t, hp, maxHp, mana, maxMana, lvl, alive, x, y, respawn)
    del name  # 形态与 dota_replay_parse._read_hp 一致，行里不再带名字
    return (float(t), 100, 100, 0, 0, 1, int(alive), 0.0, 0.0, -1.0)


class DemFactsTests(unittest.TestCase):
    def setUp(self):
        self.heroes = {i + 1: {"name": f"npc_dota_hero_h{i + 1}"} for i in range(10)}
        slots = [0, 1, 2, 3, 4, 128, 129, 130, 131, 132]
        self.players = [
            {"player_slot": slot, "hero_id": i + 1, "account_id": i + 1}
            for i, slot in enumerate(slots)
        ]
        h = lambda n: f"npc_dota_hero_h{n}"
        self.b = 100.0
        e = []
        # 伤害：对英雄、自伤（血榴弹）、物品技能名去 item_ 前缀、小兵伤害
        e += [
            {"t": 110, "type": "DOTA_COMBATLOG_DAMAGE", "atk": h(1), "tgt": h(6), "inf": "", "val": 80, "src": h(1)},
            {"t": 115, "type": "DOTA_COMBATLOG_DAMAGE", "atk": h(1), "tgt": h(1), "inf": "item_blood_grenade", "val": 75, "src": h(1)},
            {"t": 120, "type": "DOTA_COMBATLOG_DAMAGE", "atk": h(1), "tgt": h(6), "inf": "item_spirit_vessel", "val": 20, "src": h(1)},
            {"t": 130, "type": "DOTA_COMBATLOG_DAMAGE", "atk": "npc_dota_creep_badguys_melee", "tgt": h(1), "inf": "", "val": 11, "src": ""},
        ]
        # 幻象窗口：窗口内对 h6 的伤害记 illusion_，不计入真实英雄伤害
        e += [
            {"t": 200, "type": "DOTA_COMBATLOG_MODIFIER_ADD", "atk": h(6), "tgt": h(6), "inf": "modifier_illusion", "val": 1, "mdur": 30},
            {"t": 200, "type": "DOTA_COMBATLOG_MODIFIER_ADD", "atk": h(6), "tgt": h(6), "inf": "modifier_illusion", "val": 1, "mdur": 30},
            {"t": 205, "type": "DOTA_COMBATLOG_DAMAGE", "atk": h(1), "tgt": h(6), "inf": "h1_nuke", "val": 50, "src": h(1)},
            {"t": 220, "type": "DOTA_COMBATLOG_MODIFIER_REMOVE", "atk": h(6), "tgt": h(6), "inf": "modifier_illusion", "val": 1},
            {"t": 230, "type": "DOTA_COMBATLOG_MODIFIER_REMOVE", "atk": h(6), "tgt": h(6), "inf": "modifier_illusion", "val": 1},
        ]
        # 建筑伤害 + 第 2 分钟的英雄伤害（测试逐分钟曲线）
        e += [
            {"t": 230, "type": "DOTA_COMBATLOG_DAMAGE", "atk": h(1), "tgt": "npc_dota_badguys_tower1_mid", "inf": "", "val": 40, "src": h(1)},
            {"t": 260, "type": "DOTA_COMBATLOG_DAMAGE", "atk": h(1), "tgt": h(6), "inf": "", "val": 100, "src": h(1)},
        ]
        # 治疗：给队友计、自疗不计
        e += [
            {"t": 270, "type": "DOTA_COMBATLOG_HEAL", "atk": h(6), "tgt": h(7), "inf": "", "val": 30, "src": h(6)},
            {"t": 271, "type": "DOTA_COMBATLOG_HEAL", "atk": h(6), "tgt": h(6), "inf": "", "val": 9, "src": h(6)},
        ]
        # 一血 + 伤金（两名敌方英雄拿到） + 被抓时掉金
        e += [
            {"t": 280, "type": "DOTA_COMBATLOG_GOLD", "atk": "", "tgt": h(1), "inf": "", "val": 300, "src": ""},
            {"t": 280, "type": "DOTA_COMBATLOG_GOLD", "atk": "", "tgt": h(2), "inf": "", "val": 100, "src": ""},
            {"t": 280, "type": "DOTA_COMBATLOG_GOLD", "atk": "", "tgt": h(6), "inf": "", "val": -20, "src": ""},
            {"t": 280, "type": "DOTA_COMBATLOG_DEATH", "atk": h(1), "tgt": h(6), "inf": "", "val": 61, "src": h(1)},
            {"t": 300, "type": "DOTA_COMBATLOG_DEATH", "atk": "npc_dota_creep_goodguys_melee", "tgt": h(6), "inf": "", "val": 1, "src": ""},
        ]
        # 目标资源与关键事件
        e += [
            {"t": 310, "type": "DOTA_COMBATLOG_DEATH", "atk": h(2), "tgt": "npc_dota_badguys_tower1_mid", "inf": "", "val": 12, "src": h(2)},
            {"t": 320, "type": "DOTA_COMBATLOG_DEATH", "atk": h(2), "tgt": "npc_dota_neutral_wolf", "inf": "", "val": 9, "src": h(2)},
            {"t": 330, "type": "DOTA_COMBATLOG_DEATH", "atk": h(2), "tgt": "npc_dota_roshan", "inf": "", "val": 9, "src": h(2), "at": 2},
            {"t": 340, "type": "DOTA_COMBATLOG_DEATH", "atk": h(2), "tgt": "npc_dota_courier", "inf": "", "val": 9, "src": h(2)},
            {"t": 350, "type": "DOTA_COMBATLOG_DEATH", "atk": h(1), "tgt": "npc_dota_observer_wards", "inf": "", "val": 50, "src": h(1)},
            {"t": 360, "type": "DOTA_COMBATLOG_DEATH", "atk": h(3), "tgt": "npc_dota_sentry_wards", "inf": "", "val": 50, "src": h(3)},
        ]
        # 连杀 / 多杀 / 技能与道具
        e += [
            {"t": 370, "type": "DOTA_COMBATLOG_KILLSTREAK", "atk": h(1), "tgt": h(1), "inf": "", "val": 3},
            {"t": 371, "type": "DOTA_COMBATLOG_KILLSTREAK", "atk": h(1), "tgt": h(1), "inf": "", "val": 4},
            {"t": 380, "type": "DOTA_COMBATLOG_MULTIKILL", "atk": h(2), "tgt": h(2), "inf": "", "val": 2},
            {"t": 390, "type": "DOTA_COMBATLOG_ABILITY", "atk": h(1), "tgt": h(6), "inf": "h1_nuke", "val": 2},
            {"t": 391, "type": "DOTA_COMBATLOG_ABILITY", "atk": h(1), "tgt": "npc_dota_creep_badguys_melee", "inf": "h1_nuke", "val": 0},
            {"t": 420, "type": "DOTA_COMBATLOG_ITEM", "atk": h(1), "tgt": "", "inf": "item_ward_observer", "val": 0},
            {"t": 430, "type": "DOTA_COMBATLOG_ITEM", "atk": h(3), "tgt": "", "inf": "item_ward_sentry", "val": 0},
            # 购买事件：val 是物品数字 ID（42=假眼 43=真眼），等渲染层用常量表翻译
            {"t": 440, "type": "DOTA_COMBATLOG_PURCHASE", "atk": "", "tgt": h(1), "inf": "", "val": 42},
            {"t": 450, "type": "DOTA_COMBATLOG_PURCHASE", "atk": "", "tgt": h(1), "inf": "", "val": 43},
            {"t": 460, "type": "DOTA_COMBATLOG_PURCHASE", "atk": "", "tgt": h(1), "inf": "", "val": 42},
        ]
        self.combat = sorted(e, key=lambda x: x["t"])
        # 血量序列：h6 在 280 阵亡、292 复活；300 再死、312 复活
        self.hp = {}
        for i in range(10):
            npc = dota_dem_facts._canon_npc(h(i + 1))
            seq = []
            for t in range(100, 800, 2):
                alive = 1
                if i + 1 == 6 and ((280 <= t <= 290) or (300 <= t <= 310)):
                    alive = 0
                if t <= 760:
                    seq.append(_hp_row(float(t), alive, h(i + 1)))
            self.hp[npc] = seq
        self.tmp = tempfile.TemporaryDirectory()
        with open(os.path.join(self.tmp.name, "ward.csv"), "w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["CDOTA_NPC_Observer_Ward", 555, 2, 401.0, 12800.0, 25600.0, 500.0, 1])
            w.writerow(["CDOTA_NPC_Observer_Ward_TrueSight", 556, 2, 411.0, 25600.0, 12800.0, 520.0, 1])
        with open(os.path.join(self.tmp.name, "econ.csv"), "w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["t", "game_t", "pid", "earned_gold", "earned_xp", "gold_spent_buyback"])
            for pid in range(10):
                w.writerow([700.2, 600.2, pid, 6000, 5000, 0])
                w.writerow([760.0, 660.0, pid, 7000, 9000, 250 if pid == 0 else 0])
        self.match = {"match_id": 1, "duration": 660, "game_mode": 23,
                      "players": [dict(p) for p in self.players],
                      "od_data": {"has_parsed": False}}
        # 分路：h6 在夜魇优势路(1)→lane=3；h1 天辉劣势路(3)→lane=3；h2 中路
        self.match["players"][0]["lane_role"] = 3
        self.match["players"][1]["lane_role"] = 2
        self.match["players"][5]["lane_role"] = 1

    def tearDown(self):
        self.tmp.cleanup()

    def _attach(self, match=None):
        match = match or self.match
        res = dota_dem_facts.attach_dem_facts(
            match, self.tmp.name, self.heroes,
            {"demo_to_combatlog": 0.0, "combatlog_to_match": self.b},
            combat=self.combat, hp_series=self.hp,
        )
        self.assertTrue(res)
        return match

    def test_damage_family(self):
        players = self._attach()["players"]
        p1 = players[0]
        self.assertEqual(p1["damage"], {"npc_dota_hero_h6": 200, "npc_dota_hero_h1": 75,
                                        "illusion_npc_dota_hero_h6": 50,
                                        "npc_dota_badguys_tower1_mid": 40})
        self.assertEqual(p1["damage_inflictor"], {"null": 180, "spirit_vessel": 20})
        self.assertEqual(p1["damage_targets"], {
            "null": {"npc_dota_hero_h6": 180},
            "spirit_vessel": {"npc_dota_hero_h6": 20},
            "blood_grenade": {"npc_dota_hero_h1": 75},
        })
        self.assertEqual(p1["hero_hits"], {"null": 2, "spirit_vessel": 1, "blood_grenade": 1})
        self.assertEqual(p1["damage_taken"], {"npc_dota_creep_badguys_melee": 11, "npc_dota_hero_h1": 75})
        self.assertEqual(p1["damage_inflictor_received"], {})
        # 曲线：[0] + 每分钟累计；duration 660 → 11 个完整分钟
        self.assertEqual(len(p1["hero_damage_t"]), 12)
        self.assertEqual(p1["hero_damage_t"][:4], [0, 100, 100, 200])
        self.assertEqual(p1["hero_damage_t"][-1], 200)
        self.assertEqual(p1["tower_damage_t"][1:4], [0, 0, 40])
        # h6 挨的伤害按「敌方英雄」进 received，按所有单位进 taken
        p6 = players[5]
        self.assertEqual(p6["damage_inflictor_received"], {"null": 180, "spirit_vessel": 20})
        self.assertIn("npc_dota_hero_h1", p6["damage_taken"])
        # 治疗曲线只算给队友的（第 2 分钟那 30 点落在索引 3）
        self.assertEqual(p6["hero_healing_t"][:4], [0, 0, 0, 30])
        self.assertEqual(p6["hero_healing_t"][-1], 30)
        self.assertEqual(p1["max_hero_hit"]["value"], 100)
        self.assertNotIn("inflictor", p1["max_hero_hit"])
        self.assertEqual(p1["max_hero_hit"]["time"], 160)

    def test_kills_and_objectives(self):
        match = self._attach()
        players = match["players"]
        p1, p2, p6 = players[0], players[1], players[5]
        self.assertEqual(p1["kills_log"], [{"time": 180, "key": "npc_dota_hero_h6"}])
        self.assertEqual(p1["killed"]["npc_dota_hero_h6"], 1)
        self.assertEqual(p1["killed"]["npc_dota_observer_wards"], 1)
        self.assertEqual(p6["killed_by"], {"npc_dota_hero_h1": 1, "npc_dota_creep_goodguys_melee": 1})
        self.assertEqual(p6["deaths_log"][0]["time"], 180)
        self.assertEqual(p6["deaths_log"][0]["key"], "npc_dota_hero_h1")
        self.assertEqual(p6["deaths_log"][0]["gold_fed"], 400)
        self.assertEqual(p6["deaths_log"][0]["gold_lost"], 20)
        self.assertEqual(p6["deaths_log"][0]["time_dead"], 12)
        self.assertEqual(p1["firstblood_claimed"], 1)
        self.assertEqual(p6["firstblood_claimed"], 0)
        self.assertEqual(p1["kill_streaks"], {"3": 1, "4": 1})
        self.assertEqual(p2["multi_kills"], {"2": 1})
        self.assertEqual(p2["towers_killed"], 1)
        self.assertEqual(p2["roshans_killed"], 1)
        self.assertEqual(p2["neutral_kills"], 1)
        self.assertEqual(p2["courier_kills"], 1)
        self.assertEqual(p1["observer_kills"], 1)
        self.assertEqual(players[2]["sentry_kills"], 1)
        objectives = match["objectives"]
        self.assertEqual([o["type"] for o in objectives],
                         ["CHAT_MESSAGE_FIRSTBLOOD", "building_kill", "CHAT_MESSAGE_ROSHAN_KILL"])
        self.assertEqual(objectives[1]["key"], "npc_dota_badguys_tower1_mid")
        self.assertEqual(objectives[1]["unit"], "npc_dota_hero_h2")
        self.assertEqual(objectives[2]["team"], 2)

    def test_abilities_items(self):
        players = self._attach()["players"]
        p1 = players[0]
        self.assertEqual(p1["ability_uses"], {"h1_nuke": 2})
        self.assertEqual(p1["ability_targets"], {"h1_nuke": {"npc_dota_hero_h6": 1}})
        self.assertEqual(p1["item_uses"], {"ward_observer": 1})
        # 原始购买事件先存数字 ID，不猜名字
        self.assertNotIn("purchase_log", p1)
        self.assertEqual([e["id"] for e in p1["_dem_purchases"]], [42, 43, 42])
        # 渲染层拿到常量表后再翻成 key，并统计买眼数量
        from dota_format import ItemIndex, apply_dem_purchases
        index = ItemIndex({
            "ward_observer": {"id": 42, "dname": "观察者眼", "cost": 50},
            "ward_sentry": {"id": 43, "dname": "岗哨守卫", "cost": 50},
        })
        apply_dem_purchases(players, index)
        self.assertEqual(p1["purchase_log"], [
            {"time": 340, "key": "ward_observer"},
            {"time": 350, "key": "ward_sentry"},
            {"time": 360, "key": "ward_observer"},
        ])
        self.assertEqual(p1["purchase_ward_observer"], 2)
        self.assertEqual(p1["purchase_ward_sentry"], 1)
        # 没有常量表时不翻译（保持缺失，由缺口清单报出来）
        p1.pop("purchase_log")
        p1.pop("purchase_ward_observer")
        p1.pop("purchase_ward_sentry")
        apply_dem_purchases(players, ItemIndex({}))
        self.assertNotIn("purchase_log", p1)

    def test_wards_lane_life_econ(self):
        match = self._attach()
        p1, p2, p3, p6 = (match["players"][0], match["players"][1],
                          match["players"][2], match["players"][5])
        self.assertEqual((p1["obs_placed"], p1["sen_placed"]), (1, 0))
        self.assertEqual((p3["obs_placed"], p3["sen_placed"]), (0, 1))
        self.assertEqual(p1["obs_log"][0]["time"], 320)
        self.assertEqual(p1["obs_log"][0]["x"], 100.0)   # 12800 / 128
        self.assertEqual(p3["sen_log"][0]["time"], 330)
        self.assertEqual(p6["obs_placed"], 0)
        self.assertEqual(p1["lane"], 3)   # 天辉劣势路 = 上路(3)
        self.assertEqual(p2["lane"], 2)   # 中路
        self.assertEqual(p6["lane"], 3)   # 夜魇优势路 = 上路(3)
        self.assertEqual(p1["life_state"], {"0": 660, "2": 0})
        self.assertGreater(p6["life_state"]["2"], 0)
        self.assertEqual(p1["total_gold"], 7000)
        self.assertEqual(p1["total_xp"], 9000)
        self.assertEqual(p1["lane_efficiency"], round(6000 / 4948.0, 6))
        self.assertEqual(p1["lane_efficiency_pct"], int(6000 / 4948.0 * 100))
        self.assertEqual(p1["buyback_log"], [{"time": 660}])
        self.assertEqual(p2["buyback_log"], [])

    def test_gaps_are_reported_and_track_presence(self):
        match = self._attach()
        for p in match["players"]:
            p.update({"net_worth_t": [0, 1], "gold_t": [0, 1], "xp_t": [0, 1],
                      "lh_t": [0, 1], "dn_t": [0, 1]})
        match["_dem_econ"] = {"minutes": 10}
        ok, note = parsed_state(match)
        self.assertTrue(ok)
        self.assertIn("本地 DEM", note)
        gaps = parsed_gaps(match)
        for expected in ("技能加点", "控制时长", "参团率", "操作频率(APM)", "经验来源分解",
                         "神符拾取", "堆野", "BP 顺序", "对局内聊天"):
            self.assertIn(expected, gaps)
        self.assertNotIn("逐分钟经济曲线", gaps)
        # 字段一旦有了就不该继续报缺
        match["players"][0]["stuns"] = 12.5
        match["players"][0]["teamfight_participation"] = 0.5
        match["players"][0]["is_roaming"] = False
        gaps = parsed_gaps(match)
        self.assertNotIn("控制时长", gaps)
        self.assertNotIn("参团率", gaps)
        self.assertNotIn("游走判定", gaps)


class DemFactsSecondBatchTests(unittest.TestCase):
    """第二批（导出器新增 meta.json / lane.csv / combat 新键）的派生字段。"""

    def setUp(self):
        self.heroes = {i + 1: {"name": f"npc_dota_hero_h{i + 1}"} for i in range(10)}
        slots = [0, 1, 2, 3, 4, 128, 129, 130, 131, 132]
        h = lambda n: f"npc_dota_hero_h{n}"
        self.players = [
            {"player_slot": slot, "hero_id": i + 1, "account_id": i + 1}
            for i, slot in enumerate(slots)
        ]
        # 带 tick/g 的 DAMAGE（新导出格式）：ti=True 的那条是打幻象
        self.combat = sorted([
            {"t": 110.0, "g": 10.0, "tick": 3300, "type": "DOTA_COMBATLOG_DAMAGE",
             "atk": h(1), "tgt": h(6), "inf": "", "val": 80, "src": h(1)},
            {"t": 120.0, "g": 20.0, "tick": 3600, "type": "DOTA_COMBATLOG_DAMAGE",
             "atk": h(1), "tgt": h(6), "inf": "h1_nuke", "val": 50, "src": h(1), "ti": True},
            {"t": 130.0, "g": 30.0, "tick": 3900, "type": "DOTA_COMBATLOG_DAMAGE",
             "atk": h(1), "tgt": h(6), "inf": "h1_nuke", "val": 70, "src": h(1)},
            {"t": 110.0, "g": 10.0, "tick": 3300, "type": "DOTA_COMBATLOG_GOLD",
             "atk": "", "tgt": h(1), "val": 600, "gr": 0},
            {"t": 111.0, "g": 11.0, "tick": 3330, "type": "DOTA_COMBATLOG_XP",
             "atk": "", "tgt": h(1), "val": 200, "xr": 1},
            {"t": 105.0, "g": -50.0, "tick": 3010, "type": "DOTA_COMBATLOG_PURCHASE",
             "atk": "", "tgt": h(1), "val": 1, "vn": "item_ward_observer"},
            {"t": 106.0, "g": -40.0, "tick": 3020, "type": "DOTA_COMBATLOG_PURCHASE",
             "atk": "", "tgt": h(1), "val": 2, "vn": "item_recipe_magic_wand"},
            {"t": 107.0, "g": -30.0, "tick": 3030, "type": "DOTA_COMBATLOG_PURCHASE",
             "atk": "", "tgt": h(1), "val": 3, "vn": "item_ward_dispenser"},
            {"t": 108.0, "g": -20.0, "tick": 3040, "type": "DOTA_COMBATLOG_PURCHASE",
             "atk": "", "tgt": h(1), "val": 4, "vn": "item_blink"},
            # 不朽盾/冥魂续命的假死：wl=True，不计击杀也不记阵亡
            {"t": 140.0, "g": 40.0, "tick": 4200, "type": "DOTA_COMBATLOG_DEATH",
             "atk": h(1), "tgt": h(6), "inf": "", "val": 61, "src": h(1), "wl": True},
        ], key=lambda e: e["t"])
        meta = {
            "clock": {"net_tick_offset": 30, "start_offset": 100.0, "opendota_start_s": 100},
            "players": [
                {"pid": i, "teamfight_participation": 0.5, "firstblood_claimed": 0,
                 "camps_stacked": 0, "creeps_stacked": 0, "obs_placed": 0, "sen_placed": 0,
                 "rune_pickups": 0, "tower_kills": 0}
                for i in range(10)
            ],
            "meta_players": [
                {"pid": i, "stun_duration": 0.0, "ability_upgrades": []} for i in range(10)
            ],
            "chat_events": [
                {"tick": 3000, "raw_s": 101, "type": 22, "value": 8, "p1": 0},
                {"tick": 3030, "raw_s": 104, "type": 24, "value": 0, "p1": 4},
            ],
            "buybacks": [{"tick": 3060, "team": 2, "team_slot": 0, "cost": 100}],
            "ward_events": [{
                "tick": 3000, "player_id": 0, "placer": h(1), "type": "observer",
                "team": 2, "x": 12800.0, "y": 25600.0, "expires_tick": None,
                "killed_tick": 3060, "killer": h(6), "left_attacker": h(6),
                "left_player_id": 5,
            }],
            "picks_bans": [{"order": 0, "is_pick": True, "team": 1, "hero_id": 91}],
            "chat_wheels": [{"tick": 3000, "raw_s": 103, "pid": 6, "key": 71}],
            "starting_items": [
                {"tick": 2990, "game_time_s": -59, "npc": h(1), "item": "item_tango", "pid": 0},
            ],
            "chat": [],
        }
        meta["players"][0].update({
            "teamfight_participation": 0.6, "firstblood_claimed": 1, "camps_stacked": 2,
            "creeps_stacked": 3, "rune_pickups": 1, "tower_kills": 2,
            "obs_placed": 1, "sen_placed": 0,
            "actions_per_min": 123, "actions": {"1": 100, "4": 23},
        })
        meta["meta_players"][0].update({"stun_duration": 12.5, "ability_upgrades": [1, 2, 3]})
        self.tmp = tempfile.TemporaryDirectory()
        with open(os.path.join(self.tmp.name, "meta.json"), "w", encoding="utf-8") as fh:
            json.dump(meta, fh)
        # lane.csv：pid0 7 个中路 + 3 个上路 → 中路 70%（不游走）；
        # pid3 4 中 + 3 上 + 3 下 → 最多 40%（游走）。
        with open(os.path.join(self.tmp.name, "lane.csv"), "w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["t", "pid", "x", "y"])
            for _ in range(7):
                w.writerow([0, 0, 128, 129])   # 中路
            for _ in range(3):
                w.writerow([0, 0, 70, 100])    # 上路
            for _ in range(4):
                w.writerow([0, 3, 128, 129])
            for _ in range(3):
                w.writerow([0, 3, 70, 100])
            for _ in range(3):
                w.writerow([0, 3, 190, 132])   # 下路
        self.match = {"match_id": 1, "duration": 660, "game_mode": 23,
                      "players": [dict(p) for p in self.players],
                      "od_data": {"has_parsed": False}}

    def tearDown(self):
        self.tmp.cleanup()

    def _attach(self):
        res = dota_dem_facts.attach_dem_facts(
            self.match, self.tmp.name, self.heroes,
            {"demo_to_combatlog": 0.0, "combatlog_to_match": 100.0},
            combat=self.combat, hp_series={},
        )
        self.assertTrue(res)
        return self.match

    def test_meta_counters_and_stuns(self):
        match = self._attach()
        p1, p6 = match["players"][0], match["players"][5]
        self.assertEqual(p1["stuns"], 12.5)
        self.assertEqual(p1["teamfight_participation"], 0.6)
        self.assertEqual(p1["firstblood_claimed"], 1)
        self.assertEqual(p1["camps_stacked"], 2)
        self.assertEqual(p1["creeps_stacked"], 3)
        self.assertEqual(p1["rune_pickups"], 1)
        self.assertEqual(p1["tower_kills"], 2)
        self.assertEqual(p1["ability_upgrades_arr"], [1, 2, 3])
        self.assertEqual(p6["teamfight_participation"], 0.5)
        self.assertEqual(p6["firstblood_claimed"], 0)
        self.assertEqual(p6["stuns"], 0.0)
        self.assertEqual(p1["actions_per_min"], 123)
        self.assertEqual(p1["actions"], {"1": 100, "4": 23})
        self.assertIsNone(p6.get("actions_per_min"))

    def test_runes_purchase_reasons_and_flags(self):
        match = self._attach()
        p1, p6 = match["players"][0], match["players"][5]
        self.assertEqual(p1["runes_log"], [{"time": 1, "key": "8"}])
        self.assertEqual(p6["runes_log"], [])
        self.assertEqual([e["key"] for e in p1["purchase_log"]],
                         ["tango", "ward_observer", "blink"])
        self.assertEqual([e["time"] for e in p1["purchase_log"]], [-59, -50, -20])
        self.assertEqual(p1["purchase_ward_observer"], 1)
        self.assertNotIn("purchase_ward_sentry", p1)
        self.assertEqual(p1["gold_reasons"], {"0": 600})
        self.assertEqual(p1["xp_reasons"], {"1": 200})
        # 逐事件幻象标志：ti=True 的伤害记 illusion_ 且不进真实英雄统计
        self.assertEqual(p1["damage"], {"npc_dota_hero_h6": 150, "illusion_npc_dota_hero_h6": 50})
        self.assertEqual(p1["hero_hits"], {"null": 1, "h1_nuke": 1})
        self.assertEqual(p1["damage_targets"], {
            "null": {"npc_dota_hero_h6": 80},
            "h1_nuke": {"npc_dota_hero_h6": 70},
        })
        self.assertEqual(p6["damage_taken"], {"npc_dota_hero_h1": 150})

    def test_reincarnate_death_is_skipped(self):
        # wl=True 的 DEATH（不朽盾/冥魂续命）不算击杀也不算阵亡（OD 口径）
        match = self._attach()
        p1, p6 = match["players"][0], match["players"][5]
        self.assertEqual(p1.get("kills_log"), [])
        self.assertEqual(p6.get("deaths_log"), [])
        self.assertNotIn("npc_dota_hero_h1", p6.get("killed_by") or {})
        self.assertFalse(p1.get("killed"))

    def test_ward_left_picks_bans_and_roaming(self):
        match = self._attach()
        p1, p4 = match["players"][0], match["players"][3]
        self.assertEqual(p1["obs_left_log"], [{
            "time": 3, "type": "obs_left_log", "key": "[100,200]", "slot": 0,
            "player_slot": 0, "attackername": "npc_dota_hero_h6",
            "x": 100.0, "y": 200.0, "entityleft": True,
        }])
        self.assertEqual(p4["sen_left_log"], [])
        self.assertEqual(match["picks_bans"], [{"is_pick": True, "hero_id": 91, "team": 1, "order": 0}])
        self.assertEqual(p1["lane"], 2)
        self.assertEqual(p1["lane_role"], 2)
        self.assertFalse(p1["is_roaming"])
        self.assertEqual(p4["lane"], 2)
        self.assertTrue(p4["is_roaming"])
        # 买活：tick 3060 → (3060+30)/30 − 100 = 3 秒
        self.assertEqual(p1["buyback_log"], [{"time": 3}])
        # 聊天轮盘：raw_s 103 − opendota_start 100 = 3 秒；pid 6 → player_slot 129
        self.assertEqual(match["chat"], [{
            "time": 3, "type": "chatwheel", "key": "71", "slot": 6, "player_slot": 129,
        }])
        self.assertTrue(match["_dem_facts"]["meta"])

    def test_gaps_shrink_after_second_batch(self):
        match = self._attach()
        for p in match["players"]:
            p.update({"net_worth_t": [0, 1], "gold_t": [0, 1], "xp_t": [0, 1],
                      "lh_t": [0, 1], "dn_t": [0, 1]})
        match["_dem_econ"] = {"minutes": 10}
        gaps = parsed_gaps(match)
        for gone in ("技能加点", "控制时长", "参团率", "操作频率(APM)", "经验来源分解", "神符拾取",
                     "堆野", "眼位被清除明细", "装备购买时间线", "游走判定", "BP 顺序", "对局内聊天"):
            self.assertNotIn(gone, gaps)
        for left in ("组队人数",):
            self.assertIn(left, gaps)


if __name__ == "__main__":
    unittest.main()
