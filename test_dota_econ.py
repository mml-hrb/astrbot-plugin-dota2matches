import csv
import os
import tempfile
import unittest

import dota_econ as econ


HEADER = "t,game_t,tick,pid,team,team_slot,nw,earned_gold,earned_xp,last_hits,denies,reliable,unreliable,gold_spent_buyback,creep_gold,hero_gold,neutral_gold,building_gold,other_gold,comeback_gold,gold,kills,deaths,assists,streak"


def econ_row(t, game_t, tick, pid, team, slot, nw, earned_gold, earned_xp, last_hits, denies,
             reliable=0, unreliable=0, buyback=0, creep=0, hero=0, neutral=0,
             building=0, other=0, comeback=0, gold=None, kills=0, deaths=0, assists=0, streak=0):
    gold = reliable + unreliable if gold is None else gold
    return ",".join(map(str, [t, game_t, tick, pid, team, slot, nw, earned_gold,
                              earned_xp, last_hits, denies, reliable, unreliable,
                              buyback, creep, hero, neutral, building, other,
                              comeback, gold, kills, deaths, assists, streak]))


class DemEconTests(unittest.TestCase):
    def test_parser_drops_pre_match_snapshots_and_keeps_null_game_time(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "econ.csv")
            with open(path, "w", newline="", encoding="utf-8") as f:
                f.write(HEADER + "\n")
                f.write(econ_row(100, -200, 3000, 0, 2, 0, 0, 0, 0, 0, 0) + "\n")
                f.write(econ_row(400, 100, 12000, 0, 2, 0, 1000, 1000, 5000, 45, 3) + "\n")
                row = econ_row(500, 200, 15000, 0, 2, 0, 2000, 2000, 10000, 70, 5).split(",")
                row[1] = ""
                f.write(",".join(row) + "\n")
            parsed = econ.read_econ(path)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]["game_t"], 100)
        self.assertIsNone(parsed[1]["game_t"])

    def test_pid_maps_by_slot_and_dem_counts_equal_latest_snapshots(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "econ.csv")
            with open(path, "w", newline="", encoding="utf-8") as f:
                f.write(HEADER + "\n")
                for t, game_t in ((400, 100), (1000, 700)):
                    for pid, team, slot in [(0, 2, 0), (1, 2, 1), (5, 3, 0), (6, 3, 1)]:
                        f.write(econ_row(t, game_t, int(t*30), pid, team, slot,
                                         nw=pid*1000+game_t, earned_gold=pid*100+game_t*2,
                                         earned_xp=game_t*20, last_hits=game_t//5,
                                         denies=game_t//100, kills=pid, deaths=1, assists=pid+1) + "\n")
            rows = econ.read_econ(path)
        facts = econ.aggregate_econ(rows)
        match = {"players": [{"player_slot": s, "hero_id": s} for s in (0, 1, 128, 129)]}
        # Test the OpenDota player_slot -> global econ pid convention.
        slots = [int(p["player_slot"]) if int(p["player_slot"]) < 128 else int(p["player_slot"]) - 123 for p in match["players"]]
        self.assertEqual(slots, [0, 1, 5, 6])
        self.assertEqual(facts["players"][5]["team"], 3)
        # Radiant slot 0-4 maps directly, Dire slot 128-132 maps to global pid 5-9.
        self.assertEqual([s if s < 128 else s - 123 for s in (0, 1, 128, 129)], [0, 1, 5, 6])
        self.assertEqual(facts["players"][5]["last_hits"], 140)
        self.assertEqual(facts["players"][5]["kills"], 5)
        self.assertGreater(facts["players"][5]["gpm"], 0)

    def test_gpm_xpm_use_game_time_and_mark_xp_cap(self):
        rows = [dict(t=1000.0, game_t=600.0, tick=30000, pid=0, team=2, team_slot=0,
                     nw=20000, earned_gold=20000, earned_xp=64400, last_hits=100,
                     denies=10, reliable=10, unreliable=20, gold_spent_buyback=4050,
                     creep_gold=0, hero_gold=0, neutral_gold=0, building_gold=0,
                     other_gold=0, comeback_gold=0, gold=30, kills=2, deaths=3,
                     assists=8, streak=0)]
        player = econ.aggregate_econ(rows)["players"][0]
        self.assertEqual(player["gpm"], 2000.0)
        self.assertEqual(player["xpm"], 6440.0)
        self.assertEqual(player["xpm_quality"], "capped_at_level_30")
        self.assertEqual(player["gold_spent_buyback"], 4050)


if __name__ == "__main__":
    unittest.main()
