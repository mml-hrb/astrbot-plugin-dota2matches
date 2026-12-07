"""离线验证解说证据、时间协议与 HTML 数据安全边界。"""
import json
import pathlib
import tempfile
import unittest

import dota_fight_commentary as commentary
import dota_fight_html as renderer


class CommentaryTests(unittest.TestCase):
    def test_full_window_keeps_late_events_without_aura_noise(self):
        data = {'heroes': [{'slug': 'axe', 'n': '斧王', 't': 1}]}
        events = [(1, {'type': 'DOTA_COMBATLOG_MODIFIER_ADD', 'tgt': 'npc_dota_hero_axe', 'inf': 'aura'})] * 1000
        events += [(49, {'type': 'DOTA_COMBATLOG_DEATH', 'tgt': 'npc_dota_hero_axe'})]
        pack = commentary.evidence(data, events, 0, 50, renderer.norm_npc, renderer.spell_cn)
        self.assertEqual(len(pack['events']), 1)
        # 第 0 列是稳定下标，第 1 列是相对秒 —— 解说靠这个下标指动作。
        self.assertEqual(pack['events'][0][:2], [0, 49])
        self.assertEqual(pack['events'][0][2], '死亡')
        self.assertEqual(pack['event_count'], 1)

    def test_summon_damage_and_protection_lifecycle(self):
        data = {'heroes': [{'slug': 'warlock', 'n': '术士', 't': 0}, {'slug': 'axe', 'n': '斧王', 't': 1}]}
        events = [
            (1, {'type': 'DOTA_COMBATLOG_MODIFIER_ADD', 'tgt': 'npc_dota_hero_axe', 'inf': 'modifier_black_king_bar', 'mdur': 8}),
            (4, {'type': 'DOTA_COMBATLOG_DAMAGE', 'atk': 'npc_dota_warlock_golem', 'src': 'npc_dota_hero_warlock', 'tgt': 'npc_dota_hero_axe', 'val': 200}),
            (5, {'type': 'DOTA_COMBATLOG_MODIFIER_REMOVE', 'tgt': 'npc_dota_hero_axe', 'inf': 'modifier_black_king_bar'}),
        ]
        pack = commentary.evidence(data, events, 3, 10, renderer.norm_npc, renderer.spell_cn)
        self.assertEqual(pack['damage_3s'][0][1:], ['术士', '斧王', 200])
        self.assertEqual(pack['initial_protection'][0]['hero'], '斧王')
        self.assertEqual(pack['events'][0][2], '状态结束')

    def test_schema_rejects_absolute_or_nonfinite_clock(self):
        obj = {'title': '测试', 'cues': [{'t': 2, 'title': '关键', 'text': '动作'}],
               'conclusion': {k: '评价' for k in ('verdict', 'reason', 'focus', 'improvement')}}
        self.assertIsNotNone(commentary.parse(json.dumps(obj), 30))
        for invalid in (1500, -1, float('nan')):
            obj['cues'][0]['t'] = invalid
            self.assertIsNone(commentary.parse(json.dumps(obj), 30))

    def test_ev_indices_are_bounded_and_typed(self):
        obj = {'title': '测试',
               'cues': [{'t': 2, 'ev': [0, 2, 9, -1, 'a', 2], 'title': '关键', 'text': '动作'}],
               'conclusion': {k: '评价' for k in ('verdict', 'reason', 'focus', 'improvement')}}
        parsed = commentary.parse(json.dumps(obj), 30, 3)
        # 越界（9 / -1）、非数字（'a'）丢掉，重复的 2 只留一份。
        self.assertEqual(parsed['cues'][0]['ev'], [0, 2])
        # 不给 event_count 时一律不认 ev —— 没有可校验的范围就宁可不高亮。
        self.assertEqual(commentary.parse(json.dumps(obj), 30)['cues'][0]['ev'], [])

    def test_ev_overflow_keeps_cue_text(self):
        obj = {'title': '测试',
               'cues': [{'t': 2, 'ev': [1, 2, 3, 4, 5, 6], 'title': '关键', 'text': '动作'}],
               'conclusion': {k: '评价' for k in ('verdict', 'reason', 'focus', 'improvement')}}
        parsed = commentary.parse(json.dumps(obj), 30, 99)
        self.assertEqual(len(parsed['cues'][0]['ev']), 3)   # 上限三条
        self.assertEqual(parsed['cues'][0]['text'], '动作')

    def test_highlights_resolve_to_action_identity(self):
        pack = {
            'event_columns': ['id', 't', 'kind', 'actor_or_killer',
                              'target_or_victim', 'ability', 'control_details'],
            'events': [[0, 4.5, '施法', '斧王', '术士', '狂战士之吼'],
                       [1, 6.0, '死亡', '斧王', '术士', '']],
        }
        doc = {'cues': [{'t': 4, 'ev': [0, 1]}, {'t': 6, 'ev': [1, 0]}]}
        out = commentary.attach_highlights(doc, pack)
        # 同一动作被两条解说引用只留一份。
        self.assertEqual([h['id'] for h in out['highlights']], [0, 1])
        first = out['highlights'][0]
        self.assertEqual((first['t'], first['a'], first['n']), (4.5, '斧王', '狂战士之吼'))
        self.assertEqual(out['highlights'][1]['v'], '术士')

    def test_highlights_empty_without_ev(self):
        pack = {'event_columns': ['id', 't', 'kind', 'actor_or_killer',
                                  'target_or_victim', 'ability'],
                'events': [[0, 1.0, '施法', '斧王', '术士', '吼']]}
        out = commentary.attach_highlights({'cues': [{'t': 1, 'ev': []}]}, pack)
        self.assertEqual(out['highlights'], [])

    def test_highlights_refuse_unknown_schema(self):
        # 列名对不上就宁可不高亮：指错动作比不高亮更糟。
        out = commentary.attach_highlights({'cues': [{'t': 1, 'ev': [0]}]},
                                           {'event_columns': ['foo'], 'events': [[0]]})
        self.assertEqual(out['highlights'], [])

    def test_fallback_marks_deaths_for_highlight(self):
        pack = {'event_columns': ['id', 't', 'kind', 'actor_or_killer',
                                  'target_or_victim', 'ability'],
                'events': [[0, 3.0, '死亡', '斧王', '术士', '']],
                'heroes': [{'name': '斧王', 'team': 1}, {'name': '术士', 'team': 0}]}
        fb = commentary.fallback(pack)
        self.assertEqual(fb['cues'][0]['ev'], [0])
        out = commentary.attach_highlights(commentary.fallback(pack), pack)
        self.assertEqual(out['highlights'][0]['k'], '死亡')

    def test_attach_does_not_allow_script_escape(self):
        with tempfile.TemporaryDirectory() as folder:
            p = pathlib.Path(folder) / 'sample.html'
            p.write_text('<script>const DATA = {"meta":{}};</script>', encoding='utf8')
            renderer.attach_commentary(p, {'title': '</script><script>alert(1)</script>'})
            html = p.read_text(encoding='utf8')
            self.assertEqual(html.count('</script>'), 1)
            data, _ = json.JSONDecoder().raw_decode(html.split('const DATA = ', 1)[1])
            self.assertEqual(data['commentary']['title'], '</script><script>alert(1)</script>')

    def test_recent_item_names_are_localized_in_html(self):
        from dota_fight_html import spell_cn

        self.assertEqual(spell_cn("item_bloodslinger"), "血腥投带")
        self.assertEqual(spell_cn("item_royale_with_cheese"), "奶酪块")
        self.assertEqual(spell_cn("item_angels_demise"), "绝刃")
        self.assertEqual(spell_cn("item_devastator"), "圣斧")

    def test_fine_entities_match_combat_names(self):
        self.assertEqual(renderer.hero_slug('CDOTA_Unit_Hero_Void_Spirit'), renderer.norm_npc('npc_dota_hero_void_spirit'))
        self.assertEqual(renderer.hero_slug('CDOTA_Unit_Hero_QueenOfPain'), renderer.norm_npc('npc_dota_hero_queenofpain'))


if __name__ == '__main__':
    unittest.main()
