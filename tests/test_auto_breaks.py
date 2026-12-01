"""自動休憩の場所を、作り物の勤務だけで確かめる。"""
from collections import Counter
import contextlib
import copy
import io
import json
from pathlib import Path
import tempfile
import unittest
from urllib.parse import urlparse

from openpyxl import load_workbook
from mac import betten1_fill as fill
from server import kinmu_export as export
from test_betten1 import ROOT, block, config, data, name, template
from test_betten1_fixes import actual, duration
from test_kinmu import client, transport, roles, NOW


REASON = '休憩の場所を推し量った（日中から）'
NIGHT_REASON = '休憩の場所を推し量った（夜中から）'


def pause(start='2026-07-01T12:00:00+09:00', end='2026-07-01T14:00:00+09:00'):
    return dict(start=start,end=end)


def shift(minutes, start='2026-07-01T09:00:00+09:00', end='2026-07-01T18:00:00+09:00'):
    return actual(minutes,[dict(time=start,code='1'),dict(time=end,code='2')])


def day_minutes(blocks):
    parts,_=fill.daytime(blocks,'2026-07-01')
    return sum((end-start).total_seconds()/60 for start,end in parts)


def endpoint(method,url,headers):
    """1人の夜勤に自動休憩。他の人も含め、通信の答えは作り物。"""
    path=urlparse(url).path
    if path.endswith('/daily-workings/timerecord'):
        return 200,json.dumps([
            dict(date='2026-07-01',dailyWorkings=[dict(employeeKey='1',timeRecord=[dict(time='2026-07-01T16:00:00+09:00',code='1')])]),
            dict(date='2026-07-02',dailyWorkings=[dict(employeeKey='1',timeRecord=[dict(time='2026-07-02T09:00:00+09:00',code='2')])])]).encode()
    status,body=transport(method,url,headers)
    if path.endswith(('/daily-workings','/daily-schedules')):
        rows=json.loads(body)
        r=next(r for r in rows if r['employeeKey']=='1')
        if path.endswith('/daily-workings'):
            r.update(totalWork=720,isError=False)
        else:
            r.update(clockInSchedule='2026-07-01T16:00:00+09:00',clockOutSchedule='2026-07-02T09:00:00+09:00',
                     breakSchedule=[pause('2026-07-01T22:00:00+09:00','2026-07-02T01:00:00+09:00')])
        body=json.dumps(rows).encode()
    return status,body


class AutoBreakTests(unittest.TestCase):
    def test_scheduled_break_fills_automatic_deduction(self):
        counts=Counter();item=shift(420);schedule=dict(breakSchedule=[pause()])
        before=copy.deepcopy((item,schedule))
        b=export.work_blocks(item,'actual',counts,schedule)
        self.assertEqual(b,[block(end='2026-07-01T12:00:00+09:00'),block('2026-07-01T14:00:00+09:00','2026-07-01T18:00:00+09:00')])
        self.assertEqual(duration(b),420)
        self.assertEqual(counts,{})
        self.assertEqual((item,schedule),before)

    def test_scheduled_break_is_clipped_to_actual_work(self):
        b=export.work_blocks(shift(240,'2026-07-01T12:00:00+09:00'), 'actual',
                             schedule=dict(breakSchedule=[pause('2026-07-01T11:00:00+09:00','2026-07-01T13:00:00+09:00')]))
        self.assertEqual(b,[block('2026-07-01T14:00:00+09:00','2026-07-01T18:00:00+09:00')])
        self.assertEqual(duration(b),240)

    def test_scheduled_and_punched_break_are_not_subtracted_twice(self):
        records=[dict(time=f'2026-07-01T{time}:00+09:00',code=code) for time,code in (
            ('09:00','1'),('12:00','3'),('13:00','4'),('18:00','2'))]
        counts=Counter()
        b=export.work_blocks(actual(420,records),'actual',counts,dict(breakSchedule=[pause()]))
        self.assertEqual(duration(b),420)
        self.assertEqual(b,[block(end='2026-07-01T12:00:00+09:00'),block('2026-07-01T14:00:00+09:00','2026-07-01T18:00:00+09:00')])
        self.assertFalse(counts)

    def test_overlapping_scheduled_breaks_only_subtract_union(self):
        b=export.work_blocks(shift(420),'actual',schedule=dict(breakSchedule=[pause(),pause('2026-07-01T12:30:00+09:00','2026-07-01T13:30:00+09:00')]))
        self.assertEqual(duration(b),420)
        self.assertEqual(b[1]['start'],'2026-07-01T14:00:00+09:00')

    def test_equal_punched_total_does_not_use_scheduled_break(self):
        counts=Counter()
        b=export.work_blocks(shift(540),'actual',counts,dict(breakSchedule=[pause()]))
        self.assertEqual(b,[block(end='2026-07-01T18:00:00+09:00')])
        self.assertEqual(duration(b),540)
        self.assertFalse(counts)

    def test_remaining_sixty_minutes_use_previous_adjustment(self):
        counts=Counter()
        b=export.work_blocks(shift(360),'actual',counts,dict(breakSchedule=[pause()]))
        self.assertEqual(b[0]['start'],'2026-07-01T10:00:00+09:00')
        self.assertEqual(b[-1]['end'],'2026-07-01T18:00:00+09:00')
        self.assertEqual(duration(b),360)
        self.assertFalse(counts)

    def test_no_scheduled_break_estimates_from_daytime_end(self):
        counts=Counter()
        b=export.work_blocks(shift(420),'actual',counts)
        self.assertEqual(b,[block(end='2026-07-01T16:00:00+09:00')])
        self.assertEqual(duration(b),420)
        self.assertEqual(counts,{REASON:1})

    def test_scheduled_break_then_large_residual_is_estimated(self):
        counts=Counter()
        b=export.work_blocks(shift(300),'actual',counts,dict(breakSchedule=[pause()]))
        self.assertEqual(duration(b),300)
        self.assertEqual(b,[block(end='2026-07-01T12:00:00+09:00'),block('2026-07-01T14:00:00+09:00','2026-07-01T16:00:00+09:00')])
        self.assertEqual(counts,{REASON:1})

    def test_numeric_missing_bad_or_outside_schedule_breaks_allow_inference(self):
        for rest in (None,120,[],[dict(start='読めない',end='読めない')],
                     [pause('2026-07-02T12:00:00+09:00','2026-07-02T14:00:00+09:00')]):
            with self.subTest(rest=rest):
                counts=Counter()
                b=export.work_blocks(shift(420),'actual',counts,dict(breakSchedule=rest))
                self.assertEqual(duration(b),420)
                self.assertEqual(counts,{REASON:1})

    def test_overnight_with_scheduled_break_needs_no_inference(self):
        counts=Counter()
        b=export.work_blocks(shift(720,'2026-07-01T16:00:00+09:00','2026-07-02T09:00:00+09:00'),'actual',counts,
                             dict(breakSchedule=[pause('2026-07-01T22:00:00+09:00','2026-07-02T03:00:00+09:00')]))
        self.assertEqual(duration(b),720)
        self.assertEqual(day_minutes(b),600)
        self.assertEqual(b,[block('2026-07-01T16:00:00+09:00','2026-07-01T22:00:00+09:00'),
                            block('2026-07-02T03:00:00+09:00','2026-07-02T09:00:00+09:00')])
        self.assertFalse(counts)

    def test_overnight_without_schedule_keeps_daytime_and_cuts_night_first(self):
        counts=Counter()
        b=export.work_blocks(shift(720,'2026-07-01T16:00:00+09:00','2026-07-02T09:00:00+09:00'),'actual',counts)
        self.assertEqual(b,[block('2026-07-01T16:00:00+09:00','2026-07-02T00:00:00+09:00'),
                            block('2026-07-02T05:00:00+09:00','2026-07-02T09:00:00+09:00')])
        self.assertEqual(day_minutes(b),600)
        self.assertEqual(duration(b),720)
        self.assertEqual(counts,{NIGHT_REASON:1})

    def test_night_only_or_short_daytime_uses_night_first(self):
        for start,end in (('2026-07-01T22:00:00+09:00','2026-07-02T05:00:00+09:00'),
                          ('2026-07-01T21:00:00+09:00','2026-07-02T05:00:00+09:00')):
            counts=Counter()
            b=export.work_blocks(shift(300,start,end),'actual',counts)
            self.assertEqual(duration(b),300)
            self.assertEqual(day_minutes(b),0 if start[11:16]=="22:00" else 60)
            self.assertEqual(counts,{NIGHT_REASON:1})

    def test_short_punched_work_still_obeys_sixty_minute_limit(self):
        for target,known in ((600,True),(601,False)):
            counts=Counter()
            b=export.work_blocks(shift(target),'actual',counts,dict(breakSchedule=[pause()]))
            if known:
                self.assertEqual(duration(b),target)
                self.assertEqual(b[0]['end'],'2026-07-01T19:00:00+09:00')
            else:
                self.assertIsNone(b)
                self.assertEqual(counts,{'実績分数との差が60分超':1})

    def test_scheduled_break_exceeding_total_does_not_silently_fill_big_gap(self):
        counts=Counter()
        b=export.work_blocks(shift(480),'actual',counts,dict(breakSchedule=[pause('2026-07-01T12:00:00+09:00','2026-07-01T15:00:00+09:00')]))
        self.assertIsNone(b)
        self.assertEqual(counts,{'実績分数との差が60分超':1})


class AutoBreakOutputTests(unittest.TestCase):
    def test_export_marks_correct_day_and_diagnostics_count_successful_estimation(self):
        out,err=io.StringIO(),io.StringIO()
        with contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):
            self.assertEqual(export.main(['2000','2026-07','--diagnostics'],client(endpoint),roles,NOW),0)
        d=json.loads(out.getvalue())
        t=d['months'][0]['kinds']['actual'];r=next(r for r in t['rows'] if r['key']=='1')
        self.assertEqual(r['break_estimated'],[True]+[False]*27)
        self.assertEqual(duration(r['work_blocks'][0]),720)
        self.assertEqual(day_minutes(r['work_blocks'][0]),600)
        self.assertIn('種類：実績_'+NIGHT_REASON+' 件数：1\n',err.getvalue())
        self.assertNotIn('見本',err.getvalue());self.assertNotIn('2026',err.getvalue())
        for r in d['months'][0]['kinds']['plan']['rows']:
            self.assertEqual(r['break_estimated'],[False]*28)
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            src=Path(folder)/'見本.xlsx';target=Path(folder)/'下書き.xlsx';template(src)
            fill.create(d,config(),src,target)
            wb=load_workbook(target)
            text=[cell.value for row in wb['2026-07実績'] for cell in row if cell.value]
            self.assertIn(name(1)+'：休憩の場所を推し量った日（夜中から） 1日',text)
            self.assertEqual(wb['2026-07実績']['W37'].value,10)
            wb.close()

    def test_old_json_without_estimation_marker_still_works_and_bad_shape_stops(self):
        t=data()['months'][0]['kinds']['actual']
        for r in t['rows']:r.pop('break_estimated',None)
        fill.allocate(t,config())
        for marker in ([True], [1]*28, '読めない', None):
            t['rows'][0]['break_estimated']=marker
            with self.assertRaisesRegex(ValueError,'休憩の印'):
                fill.allocate(t,config())

    def test_estimation_notes_include_people_with_no_rows_or_excluded_people(self):
        t=data()['months'][0]['kinds']['actual']
        for r in t['rows']:
            r.update(work_blocks=[[] for _ in range(28)],hours=[0]*28,break_estimated=[False]*28)
        for r in t['rows']:r.pop('break_estimated_from',None)
        for i in (0,3):t['rows'][i]['break_estimated'][2]=True
        result=fill.allocate(t,config())
        self.assertTrue(all(not group for group in result[1].values()))
        self.assertIn(name(1)+'：休憩の場所を推し量った日 3日',result[3])
        self.assertIn(name(4)+'：休憩の場所を推し量った日 3日',result[3])
