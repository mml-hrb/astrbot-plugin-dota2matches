import unittest

import dota_econ
from dota_format import build_match_data_text, parsed_state
from dota_jobs import JobRegistry


class DemReportStateTests(unittest.TestCase):
    def setUp(self):
        self.match = {'match_id': 9, 'duration': 600, 'od_data': {'has_parsed': False}, 'radiant_win': True,
                      'players': [{'player_slot': i if i < 5 else i + 123, 'hero_id': i+1,
                                   'account_id': i+1} for i in reversed(range(10))]}
        self.rows = []
        for t in range(0, 601, 2):
            for pid in range(10):
                row = dict.fromkeys(dota_econ.ECON_COLUMNS, 0)
                row.update(t=t+300, game_t=t, tick=t*30, pid=pid, team=2+pid//5,
                           team_slot=pid%5, nw=t+pid, earned_gold=2*t, earned_xp=t+2*pid,
                           last_hits=t//10+pid, denies=pid)
                self.rows.append(row)

    def test_report(self):
        for stratz in (True, False):
            match = {**self.match, 'duration': 600,
                     'players': [dict(p) for p in self.match['players']],
                     '_stratz': stratz}
            if stratz:
                self.assertFalse(dota_econ.attach_econ(match, self.rows))
                continue
            self.assertTrue(dota_econ.attach_econ(match, self.rows))
            self.assertFalse(match['od_data']['has_parsed'])
            self.assertTrue(parsed_state(match)[0])
            self.assertEqual(match['players'][3]['lh_t'][10], 66)
            self.assertEqual(match['radiant_gold_adv'], [-25]*11)
            self.assertEqual(match['radiant_xp_adv'], [-50]*11)
            text = build_match_data_text(match, {}, {}, focus_account_ids=[5])
            for token in ('数据完整度: 已解析（本地 DEM', 'DEM净资产', '10m 66', 'DEM 收入分项',
                          'DEM累计金钱', 'DEM累计经验', 'DEM累计补刀', '本地 DEM 经济数据已提供'):
                self.assertIn(token, text)
            self.assertNotIn('未解析', text)

    def test_unknown_axis_does_not_attach(self):
        rows = [dict(row, game_t=None) for row in self.rows]
        match = {**self.match, 'players': [dict(p) for p in self.match['players']]}
        self.assertFalse(dota_econ.attach_econ(match, rows))
        self.assertFalse(parsed_state(match)[0])

    def test_incomplete(self):
        for rows in ([], self.rows[:-1], self.rows[100:], self.rows[:40]+self.rows[-10:]):
            match = {**self.match, 'players': [dict(p) for p in self.match['players']]}
            self.assertFalse(dota_econ.attach_econ(match, rows))
            self.assertFalse(parsed_state(match)[0])

    def test_progress(self):
        jobs = JobRegistry()
        jobs.begin(key='job', kind='单场复盘', title='比赛 9', umo='demo')
        jobs.stage('正在本地解析 DEM')
        self.assertIn('正在本地解析 DEM', jobs.render('demo'))
        jobs.finish(note='本地 DEM 经济曲线已载入')
        self.assertIn('本地 DEM', jobs.render('demo'))
