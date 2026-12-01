"""丸め差・重なり・行の追加を、作り物だけで試す。"""
from collections import Counter
import contextlib
import copy
from datetime import datetime, timedelta
import hashlib
import io
import json
from pathlib import Path
import re
import tempfile
import unittest
from urllib.parse import urlparse, parse_qs

from openpyxl import load_workbook
from mac import betten1_fill as fill
from server import kinmu_export as export
from test_betten1 import ROOT, data, config, template, name, block
from test_kinmu import client, transport, roles, NOW


def actual(minutes=480, records=None):
    return dict(totalWork=minutes,isError=False,timeRecord=records if records is not None else [
        dict(time=block()['start'],code='1'),dict(time=block()['end'],code='2')])


def duration(blocks):
    return sum((datetime.fromisoformat(b['end'])-datetime.fromisoformat(b['start'])).total_seconds()/60 for b in blocks)


def many_people(count):
    d=data()
    for t in d['months'][0]['kinds'].values():
        original=copy.deepcopy(t['rows'][4])
        for i in range(12,count+1):
            r=copy.deepcopy(original)
            r.update(name=name(i),key=str(i),code=f'見本{i:02d}')
            t['rows'].append(r)
    return d


class RoundingTests(unittest.TestCase):
    def test_shorten_first_start_and_extend_last_end(self):
        b=export.work_blocks(actual(465),'actual')
        self.assertEqual(b,[block('2026-07-01T09:15:00+09:00')])
        b=export.work_blocks(actual(495),'actual')
        self.assertEqual(b,[block(end='2026-07-01T17:15:00+09:00')])

    def test_inclusive_sixty_minutes_and_seconds(self):
        for target in (420,540,479.9,480.1):
            with self.subTest(target=target):
                b=export.work_blocks(actual(target),'actual')
                self.assertIsNotNone(b)
                self.assertAlmostEqual(duration(b),target)
        for target in (419.99,540.01):
            reasons=Counter()
            self.assertIsNone(export.work_blocks(actual(target),'actual',reasons))
            self.assertEqual(reasons,{'実績分数との差が60分超':1})

    def test_short_first_block_then_last_end_without_using_break(self):
        records=[dict(time=f'2026-07-01T{t}:00+09:00',code=c) for t,c in (
            ('09:00','1'),('09:10','3'),('10:00','4'),('11:00','2'))]
        # 70分から40分へ。最初の10分を除き、最後を20分縮める。
        b=export.work_blocks(actual(40,records),'actual')
        self.assertEqual(b,[block('2026-07-01T10:00:00+09:00','2026-07-01T10:40:00+09:00')])
        b=export.work_blocks(actual(100,records),'actual')
        self.assertEqual(b[0],block('2026-07-01T09:00:00+09:00','2026-07-01T09:10:00+09:00'))
        self.assertEqual(b[-1]['end'],'2026-07-01T11:30:00+09:00')

    def test_several_short_blocks_can_be_consumed(self):
        records=[dict(time=f'2026-07-01T{t}:00+09:00',code=c) for t,c in (
            ('09:00','1'),('09:10','2'),('10:00','1'),('10:20','2'),
            ('11:00','1'),('12:00','2'),('13:00','1'),('13:10','2'))]
        b=export.work_blocks(actual(40,records),'actual')
        self.assertEqual(duration(b),40)
        self.assertEqual(b,[block('2026-07-01T10:00:00+09:00','2026-07-01T10:20:00+09:00'),
                            block('2026-07-01T11:00:00+09:00','2026-07-01T11:20:00+09:00')])

    def test_cross_midnight_and_input_unchanged(self):
        a=actual(465,[dict(time='2026-07-01T21:52:00+09:00',code='1'),dict(time='2026-07-02T06:00:00+09:00',code='2')])
        before=copy.deepcopy(a)
        b=export.work_blocks(a,'actual')
        self.assertEqual(duration(b),465)
        self.assertEqual(a,before)
        self.assertEqual(b[0]['start'],'2026-07-01T22:15:00+09:00')

    def test_reasons_are_fixed_and_unsafe_input_is_not_echoed(self):
        cases=[(actual(480,[]),'打刻なし'),
               ({**actual(), 'isError':True},'打刻エラーあり'),
               (actual(None),'実績分数不明'),
               (actual(480,[dict(time=name(99),code=name(98))]),'時刻・打刻の形不明'),
               (actual(480,[dict(time=block()['start'],code='1')]),'出退勤・休憩の片方なし')]
        for item,reason in cases:
            counts=Counter()
            self.assertIsNone(export.work_blocks(item,'actual',counts))
            self.assertEqual(counts,{reason:1})

    def test_one_broken_date_does_not_poison_other_dates_and_empty_inline_uses_endpoint(self):
        works=[dict(employeeKey='1',date=f'2026-07-{i:02d}',timeRecord=[]) for i in (1,2,3)]
        events={'1':[]}
        for day in (1,3):
            ds=f'2026-07-{day:02d}'
            events['1'].extend((dict(time=ds+f'T{h}:00+09:00',code=c),ds) for h,c in (('09:00','1'),('17:00','2')))
        events['1'].append((dict(time='読めない',code='1'),'2026-07-02'))
        export.join_records(works,events)
        self.assertEqual([len(w['timeRecord']) if w['timeRecord'] is not None else None for w in works],[2,None,2])
        for i in (0,2):
            self.assertEqual(duration(export.work_blocks({**works[i], 'totalWork':465},'actual')),465)

    def test_export_uses_rounding_and_localizes_bad_endpoint_day(self):
        def read(method,url,headers):
            path=urlparse(url).path
            if path.endswith('/daily-workings/timerecord'):
                values=[]
                for day in (1,2,3):
                    ds=f'2026-07-{day:02d}'
                    records=actual()['timeRecord']
                    records=[{**r,'time':r['time'].replace('2026-07-01',ds)} for r in records]
                    if day==2:records[0]['time']='読めない'
                    values.append(dict(date=ds,dailyWorkings=[dict(employeeKey='1',timeRecord=records)]))
                return 200,json.dumps(values).encode()
            status,body=transport(method,url,headers)
            if path.endswith('/daily-workings'):
                values=json.loads(body)
                row=next(r for r in values if r['employeeKey']=='1')
                row.update(totalWork=465,timeRecord=[])
                for day in (2,3):values.append({**row,'date':f'2026-07-{day:02d}'})
                body=json.dumps(values).encode()
            return status,body
        counts=Counter()
        d=export.build(client(read),'2000',['2026-07'],NOW,{},counts)
        r=next(r for r in d['months'][0]['kinds']['actual']['rows'] if r['key']=='1')
        self.assertEqual(duration(r['work_blocks'][0]),465)
        self.assertIsNone(r['work_blocks'][1])
        self.assertEqual(duration(r['work_blocks'][2]),465)
        self.assertGreaterEqual(counts['実績_打刻の時刻不明'],1)

    def test_diagnostics_flag_only_prints_reason_counts(self):
        out,err=io.StringIO(),io.StringIO()
        with contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):
            self.assertEqual(export.main(['--diagnostics','2000','2026-07'],client(),roles,NOW),0)
        parsed=json.loads(out.getvalue())
        counts=Counter()
        for table in parsed['months'][0]['kinds'].values():
            for r in table['rows']:
                counts['unknown']+=sum(b is None for b in r['work_blocks'])
        lines=err.getvalue().splitlines()
        self.assertTrue(lines)
        self.assertTrue(all(re.fullmatch(r'種類：(予定|実績)_[^0-9\n]+(?:60分超)? 件数：[0-9]+',line) for line in lines))
        self.assertEqual(sum(int(line.rsplit('：',1)[1]) for line in lines),counts['unknown'])
        for word in ('見本','職員','2026','09:00'):
            self.assertNotIn(word,err.getvalue())


class OverlapAndZeroTests(unittest.TestCase):
    def test_both_overlapping_days_are_skipped_and_other_day_remains(self):
        t=data()['months'][0]['kinds']['plan'];r=t['rows'][0]
        r['work_blocks'][0]=[block('2026-07-01T16:00:00+09:00','2026-07-02T09:00:00+09:00')]
        r['work_blocks'][1]=[block('2026-07-02T08:45:00+09:00','2026-07-02T10:00:00+09:00')]
        r['work_blocks'][2]=[block('2026-07-03T09:00:00+09:00','2026-07-03T17:00:00+09:00')]
        result=fill.allocate(t,config())
        self.assertEqual(result[2][fill.norm(name(1))],[1,2])
        self.assertEqual(result[1]['管理者'][fill.norm(name(1))],[0,0,8]+[0]*25)
        self.assertFalse(any(x[0]==fill.norm(name(1)) and x[2] in (1,2) for x in result[-1]))

    def test_overlap_in_night_only_or_less_than_half_hour_is_not_missed(self):
        for a,b in (('2026-07-02T03:00:00+09:00','2026-07-02T04:00:00+09:00'),
                    ('2026-07-02T08:55:00+09:00','2026-07-02T09:05:00+09:00')):
            t=data()['months'][0]['kinds']['plan'];r=t['rows'][0]
            r['work_blocks'][0]=[block('2026-07-01T22:00:00+09:00','2026-07-02T09:00:00+09:00')]
            r['work_blocks'][1]=[block(a,b)]
            result=fill.allocate(t,config())
            self.assertEqual(result[2][fill.norm(name(1))],[1,2])
            self.assertFalse(result[1]['管理者'])

    def test_touching_blocks_are_allowed_and_within_day_overlap_is_unknown(self):
        t=data()['months'][0]['kinds']['plan'];r=t['rows'][0]
        r['work_blocks'][0]=[block(end='2026-07-01T12:00:00+09:00'),block('2026-07-01T12:00:00+09:00')]
        self.assertEqual(fill.allocate(t,config())[2][fill.norm(name(1))],[])
        r['work_blocks'][0][1]['start']='2026-07-01T11:59:00+09:00'
        self.assertEqual(fill.allocate(t,config())[2][fill.norm(name(1))],[1])

    def test_night_only_unknown_only_zero_manager_and_sabikan_use_no_rows(self):
        t=data()['months'][0]['kinds']['plan']
        for r in t['rows']:
            r['work_blocks']=[[] for _ in range(28)]
            r['hours']=[0]*28
        t['rows'][2]['work_blocks'][0]=[block('2026-07-01T22:00:00+09:00','2026-07-02T05:00:00+09:00')]
        t['rows'][4]['work_blocks']=[None]*28
        result=fill.allocate(t,config())
        self.assertTrue(all(not group for group in result[1].values()))
        for i in (1,2,3,4,5):
            self.assertTrue(any(name(i) in note for note in result[3]))
        self.assertIn(name(3)+'：日中の時間なし（夜勤だけ）',result[3])
        self.assertTrue(any(note.startswith(name(5)+'：?の日') for note in result[3]))


class InsertRowsTests(unittest.TestCase):
    def build(self,d,c):
        folder=tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(folder.cleanup)
        src=Path(folder.name)/'見本.xlsx';out=Path(folder.name)/'下書き.xlsx'
        template(src)
        before=hashlib.sha256(src.read_bytes()).hexdigest()
        fill.create(d,c,src,out)
        self.assertEqual(hashlib.sha256(src.read_bytes()).hexdigest(),before)
        wb=load_workbook(out);self.addCleanup(wb.close)
        return wb

    def test_seventeen_extra_staff_extend_sum_fte_merges_and_formulas(self):
        d=many_people(20);c=config();c['users']={f'kubun{i}':0 for i in range(1,7)}
        wb=self.build(d,c)
        for ws in (wb['2026-07予定'],wb['2026-07実績']):
            self.assertEqual(ws['AY82'].value,'=SUM(AY65:AY81)')
            self.assertEqual(ws['W82'].value,'=SUM(W65:W81)')
            self.assertEqual(ws['BE65'].value,'=SUM(BB65:BB81)/$AY$60')
            for row in (65,79,80,81):
                self.assertEqual(ws[f'AY{row}'].value,f'=SUM(W{row}:AX{row})')
                self.assertEqual(ws[f'BB{row}'].value,f'=AY{row}/4')
                self.assertEqual(ws[f'BH{row}'].value,f'=BB{row}/$AY$60')
                self.assertEqual(ws.cell(row,23).value,8)
            self.assertEqual(sum(ws.cell(row,23).value or 0 for row in range(65,82)),136)
            self.assertEqual(len([ws.cell(row,16).value for row in range(65,82) if ws.cell(row,16).value]),17)
            self.assertIn('BE65:BG81',str(ws.merged_cells))
            self.assertIn('P81:V81',str(ws.merged_cells))
            self.assertEqual(ws.row_dimensions[81].height,24)
            self.assertIn('$BM$',str(ws.print_area))
            self.assertEqual(ws.print_title_rows,'$34:$36')
            self.assertEqual(ws['AY60'].value,40)

    def test_all_three_sections_expand_and_every_reference_moves(self):
        d=many_people(55);c=config();c.update(full_hours=1,users={f'kubun{i}':108 if i==6 else 0 for i in range(1,7)})
        wb=self.build(d,c)
        for ws in (wb['2026-07予定'],wb['2026-07実績']):
            self.assertEqual(ws['BE43'].value,'=SUM(AY43:AY51)/AY76/4')
            self.assertEqual(ws['BE52'].value,'=SUM(AY52:AY73)/AY76/4')
            self.assertEqual(ws['AY74'].value,'=SUM(AY43:AY73)')
            self.assertEqual(ws['AY75'].value,'=SUM(AY37:AY73)')
            self.assertEqual(ws['AY76'].value,1)
            self.assertEqual(ws['BE81'].value,'=SUM(BB81:BB102)/$AY$76')
            self.assertEqual(ws['AY103'].value,'=SUM(AY81:AY102)')
            self.assertEqual(ws['W80'].value,'水')
            for row in (51,73,102):
                self.assertEqual(ws[f'AY{row}'].value,f'=SUM(W{row}:AX{row})')
                self.assertEqual(ws[f'BH{row}'].value,f'=BB{row}/$AY$76')
            sewa=sum(ws.cell(row,23).value or 0 for row in range(43,52))
            life=sum(ws.cell(row,23).value or 0 for row in range(52,74))
            addition=sum(ws.cell(row,23).value or 0 for row in range(81,103))
            self.assertEqual((sewa,life,addition),(72,173,171))
            self.assertEqual(sewa+life+addition+ws['W37'].value+ws['W38'].value,432)
            for merged in ('BE43:BG51','BE52:BG73','BE81:BG102'):
                self.assertIn(merged,str(ws.merged_cells))
            names=[cell.value for row in ws for cell in row if cell.column==16 and cell.value]
            self.assertEqual(len(set(names)),54)
            self.assertEqual(len(names),55)

    def test_only_sewa_or_life_expansion_moves_lower_sections(self):
        for users, group, sum_cell, expected, full_cell, extra_start in (
            ({f'kubun{i}':60 if i==1 else 0 for i in range(1,7)},'世話人','BE43','=SUM(AY43:AY59)/AY69/4','AY69',74),
            ({f'kubun{i}':60 if i==6 else 0 for i in range(1,7)},'生活支援員','BE51','=SUM(AY51:AY62)/AY65/4','AY65',70)):
            with self.subTest(group=group):
                c=config();c['users']=users
                if group=='生活支援員':c['full_hours']=1
                wb=self.build(many_people(20 if group=='世話人' else 30),c)
                ws=wb['2026-07予定']
                self.assertEqual(ws[sum_cell].value,expected)
                self.assertEqual(ws[full_cell].value,c['full_hours'])
                self.assertEqual(ws.cell(extra_start-1,23).value,'水')
                self.assertEqual(ws.cell(extra_start,16).value,name(3))

    def test_formula_tokens_preserve_strings_other_sheets_and_absolute_refs(self):
        f='=IF("AY80:AY90"="AY80:AY90",SUM($AY$65:$AY$79),\'見本参照\'!AY80)+$AY$80'
        shifted=fill.shift_formula(f,'見本',80,2)
        self.assertEqual(shifted,'=IF("AY80:AY90"="AY80:AY90",SUM($AY$65:$AY$81),\'見本参照\'!AY80)+$AY$82')
        self.assertEqual(fill.shift_range('W79:AX79',80,2),'W79:AX79')
        self.assertEqual(fill.shift_range('$65:$79',80,2),'$65:$81')
        self.assertEqual(fill.shift_range('AY80',80,2),'AY82')

    def test_zero_rows_do_not_trigger_insertion_and_unknown_notes_are_saved(self):
        d=many_people(30)
        for t in d['months'][0]['kinds'].values():
            for r in t['rows']:
                r.update(work_blocks=[None]*28,hours=[None]*28)
        wb=self.build(d,config());ws=wb['2026-07予定']
        self.assertEqual(ws['AY80'].value,'=SUM(AY65:AY79)')
        self.assertTrue(all(ws.cell(row,16).value is None for row in range(37,80)))
        text=[str(cell.value) for row in ws for cell in row if cell.value]
        for i in range(1,31):
            self.assertTrue(any(name(i) in value and '?の日' in value for value in text))

    def test_outputs_have_independent_row_layouts(self):
        d=many_people(20);c=config();c['users']={f'kubun{i}':0 for i in range(1,7)}
        for r in d['months'][0]['kinds']['actual']['rows'][11:]:
            r.update(work_blocks=[[] for _ in range(28)],hours=[0]*28)
        wb=self.build(d,c)
        self.assertEqual(wb['2026-07予定']['AY82'].value,'=SUM(AY65:AY81)')
        self.assertEqual(wb['2026-07実績']['AY80'].value,'=SUM(AY65:AY79)')
        self.assertEqual(wb[fill.SHEET]['AY80'].value,'=SUM(AY65:AY79)')
