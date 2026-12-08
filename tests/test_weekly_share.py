"""One normalized weekly pool, source contracts and accounting boundaries."""
from copy import deepcopy
from datetime import datetime,timezone
import json
from pathlib import Path
import sys
import unittest
from unittest import mock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import pult_budget as b

NOW=datetime(2026,11,13,tzinfo=timezone.utc).timestamp()


def sample(provider,used,minutes=10080,ident='main',account=None):
    return {'provider':provider,'account':account or provider+'/login','label':ident,'used':used,
            'reset':NOW+minutes*60,'window_minutes':minutes,'duration_basis':'source_window'}


class WeeklyShare(unittest.TestCase):
    def test_five_percent_is_one_pool_across_week_and_month(self):
        values={'c':sample('codex',20),'k':sample('kimi',3,43200)}
        baseline=b.observe_share(None,values,5,80,NOW)
        values['c']['used']=21
        values['k']['used']=3+7/30
        second=b.observe_share(baseline,values,5,80,NOW+60)
        self.assertAlmostEqual(second['spent'],2)
        self.assertAlmostEqual(second['windows']['k']['native_budget'],5*7/30)
        values['c']['used']=22
        values['k']['used']=3.7
        with self.assertRaises(b.BudgetError) as error:b.observe_share(second,values,5,80,NOW+120)
        self.assertAlmostEqual(error.exception.observation['spent'],5)
        self.assertIn('общий бюджет',str(error.exception))

    def test_nested_monthly_windows_do_not_double_count(self):
        values={'k1':sample('kimi',3,43200,'total'),'k2':sample('kimi',3,43200,'code')}
        base=b.observe_share(None,values,5,80,NOW)
        for x in values.values():x['used']+=7/30
        state=b.observe_share(base,values,5,80,NOW+60)
        self.assertAlmostEqual(state['spent'],1)

    def test_new_provider_keeps_old_baseline_and_restart_keeps_both(self):
        values={'c':sample('codex',20)}
        base=b.observe_share(None,values,5,80,NOW)
        values['c']['used']=21
        values['q']=sample('qwen',17)
        state=b.observe_share(base,values,5,80,NOW+60)
        self.assertEqual(state['spent'],1)
        restored=json.loads(json.dumps(state))
        values['q']['used']=18
        self.assertEqual(b.observe_share(restored,values,5,80,NOW+120)['spent'],2)

    def test_reset_drop_and_account_change_are_not_free_new_budget(self):
        original={'c':sample('codex',20)}
        base=b.observe_share(None,original,5,80,NOW)
        for field,value in [('used',19),('reset',NOW+999999),('window_minutes',20160)]:
            values=deepcopy(original);values['c'][field]=value
            with self.assertRaises(b.BudgetError):b.observe_share(base,values,5,80,NOW+60)
        with self.assertRaises(b.BudgetError):b.observe_share(base,{'new-c':sample('codex',21)},5,80,NOW+60)

    def test_short_window_recovers_without_spending_weekly_pool(self):
        values={'c':sample('codex',20),'short':sample('codex',90,300,'5h')}
        base=b.observe_share(None,values,5,80,NOW)
        values['short']['used']=0
        values['short']['reset']+=300*60
        self.assertEqual(b.observe_share(base,values,5,80,NOW+60)['spent'],0)
        values['short']['used']=100
        with self.assertRaises(b.BudgetError):b.observe_share(base,values,5,80,NOW+60)

    def test_codex_adjacent_reset_seconds_keep_anchor_and_account_growth(self):
        values={'c':sample('codex',20)}
        state=b.observe_share(None,values,5,80,NOW)
        anchor=values['c']['reset']
        values['c']['used']=21
        for index,delta in enumerate((1,-1,0,1),1):
            values['c']['reset']=anchor+delta
            state=b.observe_share(state,values,5,80,NOW+index*60)
            self.assertEqual(state['windows']['c']['reset'],anchor)
            self.assertEqual(state['windows']['c']['start'],20)
            self.assertEqual(state['spent'],1)
            if delta:self.assertEqual(state['windows']['c']['source_reset'],anchor+delta)
        restored=json.loads(json.dumps(state))
        values['c']['reset']=anchor+2
        with self.assertRaises(b.BudgetError):b.observe_share(restored,values,5,80,NOW+360)

    def test_codex_reset_quantization_keeps_other_guards(self):
        values={'c':sample('codex',20)}
        base=b.observe_share(None,values,5,80,NOW)
        values['c']['reset']+=1
        values['c']['used']=19
        with self.assertRaises(b.BudgetError):b.observe_share(base,values,5,80,NOW+60)
        values['c']['used']=25
        with self.assertRaisesRegex(b.BudgetError,'общий бюджет'):
            b.observe_share(base,values,5,80,NOW+60)
        values={'k':sample('kimi',20)}
        base=b.observe_share(None,values,5,80,NOW)
        values['k']['reset']+=1
        with self.assertRaises(b.BudgetError):b.observe_share(base,values,5,80,NOW+60)

    def test_kimi_official_contract_converts_month_and_keeps_missing_week_unknown(self):
        import pult_usage
        raw={'code':0,'data':{'kind':'ok','quota':{'usages':{
            'limit5h':{'usedRatio':.2,'resetAt':'2026-11-13T19:00:00Z'},
            'monthTotal':{'usedRatio':.03,'resetAt':'2026-12-13T00:00:00Z'},
            'monthCode':{'usedRatio':.03,'resetAt':'2026-12-13T00:00:00Z'}}}}}
        with mock.patch.object(pult_usage,'read_kimi',return_value=pult_usage.normalize_kimi(raw)):
            meters=b.read_share({},'kimi')
        self.assertEqual(len(meters),3)
        month=next(x for x in meters.values() if x['label']=='Месяц · всего')
        self.assertEqual((month['used'],month['window_minutes']),(3,43200))
        self.assertEqual(month['duration_basis'],'calendar_month_before_reset')

    def test_calendar_month_duration_varies_and_has_timezone(self):
        for reset,days in [('2026-03-13',28),('2028-03-13',29),('2026-12-13',30),('2026-02-13',31)]:
            end=datetime.fromisoformat(reset).replace(tzinfo=timezone.utc).timestamp()
            self.assertEqual(b.calendar_month_minutes(end),days*1440)

    def test_unknown_and_stale_sources_are_not_zero(self):
        import pult_usage
        with self.assertRaises(b.BudgetError):b.share_from_record('qwen','fixture',pult_usage.unknown('qwen'))
        with self.assertRaises(b.BudgetError):b.read_share({},'factory')
        for value in (None,False,float('nan')):
            values={'c':sample('codex',value)}
            with self.assertRaises(b.BudgetError):b.observe_share(None,values,5,80,NOW)

    def test_visible_reset_intervals_intersect_without_inventing_exact_reset(self):
        import pult_qwen_bridge as bridge
        def read(lo,hi,remaining):
            item=bridge.normalize_visible({'status':'ok','source_url':bridge.PAGE,'remaining_percent':remaining,
                'fetched_at':bridge.stamp(NOW),'reset_range':{'earliest':bridge.stamp(lo),'latest':bridge.stamp(hi)}},NOW)
            return b.share_from_record('qwen','visible',item)
        base=b.observe_share(None,read(NOW+500000,NOW+507200,83),5,80,NOW)
        current=b.observe_share(base,read(NOW+500060,NOW+507260,82),5,80,NOW+60)
        self.assertEqual(current['spent'],1)
        window=next(iter(current['windows'].values()))
        self.assertEqual(window['reset_range'],{'earliest':NOW+500060,'latest':NOW+507200})
        with self.assertRaises(b.BudgetError):
            b.observe_share(current,read(NOW+600000,NOW+607200,82),5,80,NOW+120)


if __name__=='__main__':unittest.main()
