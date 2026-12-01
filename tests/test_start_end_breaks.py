"""予定の休憩時刻と、2026-12-01の夜中を先に引く決定を作り物で試す。"""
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
from server import kinmu_export as export
from mac import betten1_fill as fill
from test_auto_breaks import shift, pause, day_minutes
from test_betten1 import ROOT, block, config, data, name, template
from test_betten1_fixes import duration
from test_kinmu import client, transport, roles, NOW

NIGHT = '休憩の場所を推し量った（夜中から）'
DAY = '休憩の場所を推し量った（日中から）'


def schedule(rest, start='2026-07-01T09:00:00+09:00', end='2026-07-01T18:00:00+09:00', **extra):
    return dict(clockInSchedule=start,clockOutSchedule=end,startEndBreakSchedule=rest,**extra)


def endpoint(method,url,headers):
    assert method=='GET'
    path=urlparse(url).path
    stamps={1:('2026-07-01T16:00:00+09:00','2026-07-02T09:00:00+09:00'),
            2:('2026-07-01T16:00:00+09:00','2026-07-02T09:00:00+09:00'),
            3:('2026-07-01T09:00:00+09:00','2026-07-01T18:00:00+09:00')}
    if path.endswith('/daily-workings/timerecord'):
        # 休憩の打刻はなし。出退勤だけを日付ごとの答えに分ける。
        by={}
        for key,(a,b) in stamps.items():
            for stamp,code in ((a,'1'),(b,'2')):
                by.setdefault(stamp[:10],[]).append(dict(employeeKey=str(key),timeRecord=[dict(time=stamp,code=code)]))
        return 200,json.dumps([dict(date=ds,dailyWorkings=rows) for ds,rows in by.items()]).encode()
    status,body=transport(method,url,headers)
    if path.endswith(('/daily-schedules','/daily-workings')):
        rows=json.loads(body)
        for key,(a,b) in stamps.items():
            r=next(r for r in rows if r['employeeKey']==str(key))
            r['workPlaceDivisionCode']='2000'
            if path.endswith('/daily-schedules'):
                r.pop('breakSchedule',None)
                r.update(clockInSchedule=a,clockOutSchedule=b,startEndBreakSchedule=[])
                if key==1:
                    r['startEndBreakSchedule']=[pause('2026-07-01T22:00:00+09:00','2026-07-02T01:00:00+09:00'),
                                                pause('2026-07-02T01:00:00+09:00','2026-07-02T03:00:00+09:00')]
                    r['breakSchedule']=60  # 古い項目より、新しい時刻を優先する。
            else:
                r.update(totalWork=720 if key in (1,2) else 420,breakTime=300 if key in (1,2) else 120,isError=False)
        body=json.dumps(rows).encode()
    return status,body


class StartEndBreakTests(unittest.TestCase):
    def test_plan_one_or_two_rest_periods(self):
        for rests,expected in (([pause()],420),([pause(end='2026-07-01T13:00:00+09:00'),
                                                pause('2026-07-01T15:00:00+09:00','2026-07-01T15:30:00+09:00')],450)):
            item=schedule(rests)
            original=copy.deepcopy(item)
            b=export.work_blocks(item,'plan')
            self.assertEqual(duration(b),expected)
            self.assertEqual(len(b),len(rests)+1)
            self.assertEqual(item,original)

    def test_new_field_wins_over_numeric_or_located_legacy_break(self):
        for legacy in (120,[pause('2026-07-01T15:00:00+09:00','2026-07-01T17:00:00+09:00')]):
            item=schedule([pause()],breakSchedule=legacy)
            b=export.work_blocks(item,'plan')
            self.assertEqual(b[0]['end'],'2026-07-01T12:00:00+09:00')
            self.assertEqual(b[-1]['start'],'2026-07-01T14:00:00+09:00')
            reasons=Counter()
            self.assertEqual(export.work_blocks(shift(420),'actual',reasons,item),b)
            self.assertFalse(reasons)

    def test_empty_new_field_is_authoritative_and_absent_new_field_uses_legacy(self):
        self.assertEqual(duration(export.work_blocks(schedule([],breakSchedule=120),'plan')),540)
        item=schedule(None,breakSchedule=[pause()])
        self.assertEqual(duration(export.work_blocks(item,'plan')),420)
        item.pop('startEndBreakSchedule')
        self.assertEqual(duration(export.work_blocks(item,'plan')),420)

    def test_bad_new_field_does_not_use_incompatible_legacy_period(self):
        item=schedule('読めない',breakSchedule=[pause()])
        self.assertIsNone(export.work_blocks(item,'plan'))
        reasons=Counter()
        b=export.work_blocks(shift(420),'actual',reasons,item)
        self.assertEqual(duration(b),420)
        self.assertEqual(reasons,{DAY:1})

    def test_overnight_scheduled_rest_does_not_get_estimation_reason(self):
        a,b='2026-07-01T16:00:00+09:00','2026-07-02T09:00:00+09:00'
        item=schedule([pause('2026-07-01T22:00:00+09:00','2026-07-02T03:00:00+09:00')],a,b)
        reasons=Counter()
        actual=export.work_blocks(shift(720,a,b),'actual',reasons,item)
        self.assertEqual(actual,export.work_blocks(item,'plan'))
        self.assertEqual(duration(actual),720)
        self.assertEqual(day_minutes(actual),600)
        self.assertFalse(reasons)

    def test_scheduled_night_rest_then_residual_is_taken_from_remaining_night(self):
        reasons=Counter()
        a,b='2026-07-01T16:00:00+09:00','2026-07-02T09:00:00+09:00'
        blocks=export.work_blocks(shift(720,a,b),'actual',reasons,
                                  schedule([pause('2026-07-01T22:00:00+09:00','2026-07-02T01:00:00+09:00')],a,b))
        self.assertEqual(duration(blocks),720)
        self.assertEqual(day_minutes(blocks),600)
        self.assertEqual(reasons,{NIGHT:1})
        self.assertEqual(blocks[-1],block('2026-07-02T05:00:00+09:00','2026-07-02T09:00:00+09:00'))

    def test_when_night_is_not_enough_daytime_end_is_used_next(self):
        reasons=Counter()
        b=export.work_blocks(shift(480,'2026-07-01T16:00:00+09:00','2026-07-02T09:00:00+09:00'),'actual',reasons)
        self.assertEqual(duration(b),480)
        self.assertEqual(day_minutes(b),480)
        self.assertEqual(b,[block('2026-07-01T16:00:00+09:00','2026-07-01T22:00:00+09:00'),
                            block('2026-07-02T05:00:00+09:00','2026-07-02T07:00:00+09:00')])
        self.assertEqual(reasons,{NIGHT:1})

    def test_after_scheduled_rest_uses_all_night_remaining_difference_is_daytime(self):
        reasons=Counter()
        a,b='2026-07-01T16:00:00+09:00','2026-07-02T09:00:00+09:00'
        result=export.work_blocks(shift(480,a,b),'actual',reasons,
                                  schedule([pause('2026-07-01T22:00:00+09:00','2026-07-02T05:00:00+09:00')],a,b))
        self.assertEqual(duration(result),480)
        self.assertEqual(reasons,{DAY:1})

    def test_exact_5_and_22_boundaries(self):
        for start,end,target,reason in (('2026-07-01T05:00:00+09:00','2026-07-01T22:00:00+09:00',900,DAY),
                                        ('2026-07-01T22:00:00+09:00','2026-07-02T05:00:00+09:00',300,NIGHT)):
            reasons=Counter()
            result=export.work_blocks(shift(target,start,end),'actual',reasons)
            self.assertEqual(duration(result),target)
            self.assertEqual(reasons,{reason:1})

    def test_small_adjustment_after_known_rest_has_no_estimation_marker(self):
        reasons=Counter()
        result=export.work_blocks(shift(360),'actual',reasons,schedule([pause()]))
        self.assertEqual(duration(result),360)
        self.assertEqual(result[0]['start'],'2026-07-01T10:00:00+09:00')
        self.assertFalse(reasons)


class StartEndOutputTests(unittest.TestCase):
    def test_export_and_excel_distinguish_known_night_and_day_breaks(self):
        out,err=io.StringIO(),io.StringIO()
        with contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):
            self.assertEqual(export.main(['2000','2026-07','--diagnostics'],client(endpoint),roles,NOW),0)
        d=json.loads(out.getvalue());m=d['months'][0]
        planned=next(r for r in m['kinds']['plan']['rows'] if r['key']=='1')
        self.assertEqual(planned['hours'][0],12)
        self.assertEqual(duration(planned['work_blocks'][0]),720)
        for key,expected in (('1',None),('2','night'),('3','day')):
            r=next(r for r in m['kinds']['actual']['rows'] if r['key']==key)
            self.assertEqual(r['break_estimated_from'],[expected]+[None]*27)
            self.assertEqual(r['break_estimated'],[expected is not None]+[False]*27)
        self.assertIn('種類：実績_'+NIGHT+' 件数：1\n',err.getvalue())
        self.assertIn('種類：実績_'+DAY+' 件数：1\n',err.getvalue())
        for word in ('見本','職員','2026','16:00'):
            self.assertNotIn(word,err.getvalue())
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            source=Path(folder)/'見本.xlsx';target=Path(folder)/'下書き.xlsx';template(source)
            fill.create(d,config(),source,target)
            wb=load_workbook(target)
            for kind in ('予定','実績'):
                text=[c.value for row in wb['2026-07'+kind] for c in row if c.value]
                self.assertFalse(any(str(v).startswith(name(1)+'：休憩の場所を推し量った日') for v in text))
                if kind=='実績':
                    self.assertIn(name(2)+'：休憩の場所を推し量った日（夜中から） 1日',text)
                    self.assertIn(name(3)+'：休憩の場所を推し量った日（日中から） 1日',text)
                else:
                    self.assertFalse(any('推し量った日' in str(v) for v in text))
            self.assertEqual(wb['2026-07実績']['W37'].value,10)
            self.assertEqual(wb['2026-07予定']['W37'].value,10)
            wb.close()

    def test_source_shape_and_consistency_are_checked(self):
        t=data()['months'][0]['kinds']['actual']
        for marker in ([None], ['読めない']*28,[True]*28,['night']+[None]*27):
            t['rows'][0]['break_estimated_from']=marker
            with self.assertRaisesRegex(ValueError,'休憩の印'):
                fill.allocate(t,config())

    def test_legacy_boolean_marker_still_produces_generic_notice(self):
        t=data()['months'][0]['kinds']['actual']
        for r in t['rows']:r.pop('break_estimated_from',None)
        t['rows'][0]['break_estimated']=[True]+[False]*27
        result=fill.allocate(t,config())
        self.assertIn(name(1)+'：休憩の場所を推し量った日 1日',result[3])

    def test_typed_notice_is_retained_without_a_staff_row(self):
        t=data()['months'][0]['kinds']['actual']
        r=t['rows'][0]
        r.update(work_blocks=[[] for _ in range(28)],hours=[0]*28,
                 break_estimated=[True,True]+[False]*26,break_estimated_from=['night','day']+[None]*26)
        result=fill.allocate(t,config())
        self.assertNotIn(fill.norm(name(1)),result[1]['管理者'])
        self.assertIn(name(1)+'：休憩の場所を推し量った日（夜中から） 1日',result[3])
        self.assertIn(name(1)+'：休憩の場所を推し量った日（日中から） 2日',result[3])
