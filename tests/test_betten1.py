"""別添1の試験。本物の資料・通信・名前は使わない。"""
import copy
from datetime import datetime, timedelta
import hashlib
import io
import contextlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlparse, parse_qs
import json

from openpyxl import Workbook, load_workbook
from mac import betten1_fill as fill
from server import kinmu_export as export
from test_kinmu import sample, client, transport, NOW

ROOT = Path(__file__).resolve().parent


def name(i):
    return f"見本 職員{i:02d}"


def config():
    return dict(manager=name(1), sabikan=name(2), nurses=[name(3)], exclude=[name(4)],
                users={f"kubun{i}": v for i,v in enumerate((0,7.7,5.6,1.6,0,0),1)},
                full_hours=40, service_type="包括型", office_name="見本の法人・見本の事業所")


def block(start="2026-07-01T09:00:00+09:00", end="2026-07-01T17:00:00+09:00"):
    return dict(start=start,end=end)


def data():
    d = sample()
    d["months"] = d["months"][:1]
    for t in d["months"][0]["kinds"].values():
        t["rows"] = t["rows"][:11]
        for i,r in enumerate(t["rows"],1):
            # サーバーの見本とは別の勤務に作り直すので、日ごとの理由の印も外す。
            for key in ("unknown_reasons","day_has_row","no_daily_rows"):
                r.pop(key,None)
            r.update(name=name(i), hours=[8]+[0]*27, work_blocks=[[block()]]+[[] for _ in range(27)],
                     day_divisions=[dict(code="2000",name="見本の事業所") for _ in range(28)])
    return d


def template(path):
    wb=Workbook()
    ws=wb.active
    ws.title=fill.SHEET
    for cell,value in {"B34":"従業者の勤務体制一覧表", "AY60":40, "D37":"管理者", "BE43":"=SUM(AY43:AY50)/AY60/4", "BE51":"=SUM(AY51:AY57)/AY60/4", "BE65":"=SUM(BB65:BB79)/$AY$60"}.items():
        ws[cell]=value
    for row in [37,*range(38,58),*range(65,80)]:
        for col,formula in (("AY",f"=SUM(W{row}:AX{row})"),("BB",f"=AY{row}/4"),("BH",f"=BB{row}/$AY$60")):
            ws[f"{col}{row}"]=formula
        if row not in (43,51,65):
            ws[f"BE{row}"]=f"=BB{row}/$AY$60"
    for row in (58,59,80):
        for col in ("W","AY","BB","BE","BH"):
            ws[f"{col}{row}"]=f"=SUM({col}{43 if row==58 else 37 if row==59 else 65}:{col}{57 if row in (58,59) else 79})"
    ws.merge_cells("P37:V37")
    for row in list(range(43,58))+list(range(65,80)):
        ws.merge_cells(f"P{row}:V{row}")
    for start,end in ((43,50),(51,57),(65,79)):
        ws.merge_cells(f"BE{start}:BG{end}")
    ws.row_dimensions[79].height=24
    ws.print_title_rows="34:36"
    ws.print_area="A1:BM80"
    ws.column_dimensions['P'].width=18
    wb.save(path)
    wb.close()


class TimeTests(unittest.TestCase):
    def test_plan_overnight_kept_as_one_block(self):
        item=dict(clockInSchedule="2026-07-01T16:00:00+09:00", clockOutSchedule="2026-07-02T09:00:00+09:00",breakSchedule=0)
        b=export.work_blocks(item,"plan")
        self.assertEqual(len(b),1)
        p,lost=fill.daytime(b,"2026-07-01")
        self.assertEqual(sum((e-s).total_seconds()/3600 for s,e in p),10)
        self.assertFalse(lost)

    def test_night_boundaries(self):
        for start,end,h in (("22:00","05:00",0),("21:30","05:30",1),("05:00","22:00",17)):
            a=f"2026-07-01T{start}:00+09:00"
            b=f"2026-07-{'02' if end<start else '01'}T{end}:00+09:00"
            p,_=fill.daytime([block(a,b)],"2026-07-01")
            self.assertEqual(sum((e-s).total_seconds()/3600 for s,e in p),h)

    def test_unlocated_break_is_unknown(self):
        self.assertIsNone(export.work_blocks(dict(clockInSchedule=block()['start'],clockOutSchedule=block()['end'],breakSchedule=60),"plan"))

    def test_located_break_subtracted(self):
        b=export.work_blocks(dict(clockInSchedule=block()['start'],clockOutSchedule=block()['end'],breakSchedule=[dict(start="2026-07-01T12:00:00+09:00",end="2026-07-01T13:00:00+09:00")]),"plan")
        p,_=fill.daytime(b,"2026-07-01")
        self.assertEqual(sum((e-s).total_seconds()/3600 for s,e in p),7)

    def test_actual_breaks_and_bad_records(self):
        rec=[dict(time=f"2026-07-01T{h}:00+09:00",code=c) for h,c in (("09:00","1"),("12:00","3"),("13:00","4"),("17:00","2"))]
        item=dict(totalWork=420,isError=False,timeRecord=rec)
        self.assertEqual(len(export.work_blocks(item,"actual")),2)
        for change in (dict(totalWork=481),dict(isError=True),dict(timeRecord=rec[:-1]),dict(timeRecord=[])):
            self.assertIsNone(export.work_blocks({**item,**change},"actual"))

    def test_unknown_or_zero_and_bad_times(self):
        self.assertIsNone(export.work_blocks(None,"actual"))
        self.assertEqual(export.work_blocks(dict(totalWork=0),"actual"),[])
        self.assertIsNone(export.work_blocks(dict(clockInSchedule="読めない",clockOutSchedule="読めない"),"plan"))
        self.assertIsNone(export.work_blocks(dict(clockInSchedule=block()['end'],clockOutSchedule=block()['start']),"plan"))

    def test_export_pairs_next_day_and_uses_allowed_get(self):
        calls=[]
        def read(method,url,headers):
            calls.append((method,urlparse(url).path))
            if urlparse(url).path.endswith("/daily-workings/timerecord"):
                start=parse_qs(urlparse(url).query)['start'][0]
                nxt=(datetime.fromisoformat(start)+timedelta(days=1)).date().isoformat()
                return 200,json.dumps([dict(date=start,dailyWorkings=[dict(employeeKey="1",timeRecord=[dict(time=start+"T22:00:00+09:00",code="1")])]),dict(date=nxt,dailyWorkings=[dict(employeeKey="1",timeRecord=[dict(time=nxt+"T05:00:00+09:00",code="2")])])]).encode()
            return transport(method,url,headers)
        d=export.build(client(read),"2000",["2026-07"],NOW,{})
        r=next(r for r in d['months'][0]['kinds']['actual']['rows'] if r['key']=="1")
        self.assertEqual(r['work_blocks'][0],[block("2026-07-01T22:00:00+09:00","2026-07-02T05:00:00+09:00")])
        from kintai.kot import PATHS
        self.assertTrue(all(method=="GET" and any(p.fullmatch(path.removeprefix('/v1.0')) for p in PATHS) for method,path in calls))


class AllocationTests(unittest.TestCase):
    def table(self):
        return data()['months'][0]['kinds']['plan']

    def test_required_hours_and_service_types(self):
        c=config()
        self.assertEqual(fill.requirements(fill.settings(c)),{'世話人':384,'生活支援員':128})
        c['service_type']='外部サービス利用型'
        self.assertEqual(fill.requirements(fill.settings(c))['生活支援員'],0)
        c['service_type']='日中サービス支援型'
        self.assertEqual(fill.requirements(fill.settings(c))['世話人'],464)
        c['users']={f'kubun{i}':v for i,v in enumerate((0,0,9,6,4,2.5),1)}
        self.assertEqual(fill.requirements(fill.settings(c))['生活支援員'],640)

    def test_priority_manager_nurse_excluded_and_shortage(self):
        p,a,u,notes,audit=fill.allocate(self.table(),config())
        self.assertEqual(sum(a['管理者'][fill.norm(name(1))]),8)
        self.assertEqual(sum(a['加配する特定従業者'][fill.norm(name(3))]),8)
        self.assertFalse(any(fill.norm(name(4)) in group for group in a.values()))
        self.assertEqual(sum(a['世話人'][fill.norm(name(2))]),8)
        self.assertTrue(any('世話人が320時間足りない' in n for n in notes))
        self.assertTrue(any('生活支援員が128時間足りない' in n for n in notes))

    def test_split_disjoint_half_hour_and_deterministic(self):
        c=config();c.update(full_hours=1,users={f'kubun{i}':v for i,v in enumerate((0,0,9,0,0,0),1)})
        t=self.table();t["rows"]=t["rows"][:5]
        first=fill.allocate(t,c)
        self.assertEqual(first,fill.allocate(t,c))
        audit=first[-1]
        regular=[x for x in audit if x[0]==fill.norm(name(5))]
        self.assertEqual([x[1] for x in regular],['世話人','生活支援員'])
        self.assertEqual(regular[0][-1],regular[1][-2])
        for i,x in enumerate(audit):
            self.assertEqual((x[-1]-x[-2]).total_seconds()%1800,0)
            for y in audit[i+1:]:
                if x[0]==y[0]:
                    self.assertTrue(x[-1]<=y[-2] or y[-1]<=x[-2])
        self.assertEqual(sum((x[-1]-x[-2]).total_seconds()/3600 for x in audit),32)

    def test_sabikan_only_after_regular_and_keeps_rest(self):
        c=config();c['full_hours']=1;c['users']={f'kubun{i}':0 for i in range(1,7)}
        a=fill.allocate(self.table(),c)[1]
        self.assertEqual(sum(a['サービス管理責任者'][fill.norm(name(2))]),8)
        self.assertFalse(a['世話人'])

    def test_name_normalization_and_ambiguous_names(self):
        c=config();c['manager']='見本　職員０１'
        fill.allocate(self.table(),c)
        t=self.table();t['rows'][1]['name']='見本　職員０１'
        with self.assertRaisesRegex(ValueError,'同じ名前'):
            fill.allocate(t,c)
        c['sabikan']=c['manager']
        with self.assertRaises(ValueError):
            fill.settings(c)

    def test_missing_settings_name_stops(self):
        c=config();c['manager']=name(99)
        with self.assertRaisesRegex(ValueError,'見つかりません'):
            fill.allocate(self.table(),c)

    def test_half_hour_remainder_not_invented(self):
        t=self.table();t['rows'][0]['work_blocks'][0]=[block(end="2026-07-01T09:29:00+09:00")]
        result=fill.allocate(t,config())
        self.assertFalse(result[1]['管理者'][fill.norm(name(1))][0])
        self.assertTrue(any('30分未満' in x for x in result[3]))

    def test_unknown_kept_without_hours(self):
        t=self.table();r=t['rows'][4];r['work_blocks'][0]=None
        result=fill.allocate(t,config())
        self.assertEqual(result[2][fill.norm(name(5))],[1])
        self.assertTrue(any('?の日 1日' in x for x in result[3]))
        self.assertFalse(any(x[0]==fill.norm(name(5)) for x in result[-1]))

    def test_missing_old_json_stops(self):
        t=self.table();t['rows'][0].pop('work_blocks')
        with self.assertRaisesRegex(ValueError,'新しいJSON'):
            fill.allocate(t,config())

    def test_largest_first_reduces_required_rows(self):
        t=self.table();r=t['rows'][4]
        for i in range(1,28):
            ds=t['days'][i]['date'];r['work_blocks'][i]=[block(ds+'T05:00:00+09:00',ds+'T22:00:00+09:00')];r['hours'][i]=17
        result=fill.allocate(t,config())
        self.assertEqual(len(result[1]['世話人']),1)

    def test_overflow_keeps_every_assignment(self):
        t=self.table()
        for i in range(13,32):
            r=copy.deepcopy(t['rows'][4]);r.update(key=str(i),name=name(i));t['rows'].append(r)
        self.assertGreater(len(fill.allocate(t,config())[1]['世話人']),8)
        c=config();c['users']={f'kubun{i}':0 for i in range(1,7)}
        self.assertGreater(len(fill.allocate(t,c)[1]['加配する特定従業者']),15)

    def test_sabikan_fills_both_shortages_then_keeps_rest(self):
        t=self.table();t['rows']=t['rows'][:5]
        # 世話人6時間・生活支援員4時間。一般の人は2時間だけ。
        t['rows'][4]['work_blocks'][0]=[block(end="2026-07-01T11:00:00+09:00")]
        c=config();c.update(full_hours=1,users={f'kubun{i}':v for i,v in enumerate((0,0,9,0,0,0),1)})
        result=fill.allocate(t,c);a=result[1];n=fill.norm(name(2))
        self.assertEqual(sum(a['世話人'][n]),4)
        self.assertEqual(sum(a['生活支援員'][n]),4)
        self.assertFalse(any('足りない' in note for note in result[3]))

    def test_nurse_overnight_and_other_work_not_added(self):
        t=self.table();r=t['rows'][2]
        r['work_blocks'][0]=[block("2026-07-01T16:00:00+09:00","2026-07-02T09:00:00+09:00")]
        t['rows'][4]['hours'][0]='他'
        result=fill.allocate(t,config())
        self.assertEqual(sum(result[1]['加配する特定従業者'][fill.norm(name(3))]),10)
        self.assertFalse(any(x[0]==fill.norm(name(5)) for x in result[-1]))

    def test_overlapping_days_are_unknown_and_continue(self):
        t=self.table();r=t['rows'][0]
        r['work_blocks'][0]=[block("2026-07-01T16:00:00+09:00","2026-07-02T09:00:00+09:00")]
        r['work_blocks'][1]=[block("2026-07-02T08:00:00+09:00","2026-07-02T10:00:00+09:00")]
        result=fill.allocate(t,config())
        self.assertEqual(result[2][fill.norm(name(1))],[1,2])
        self.assertFalse(any(x[0]==fill.norm(name(1)) for x in result[-1]))
        self.assertTrue(any('勤務時刻の重なり' in note for note in result[3]))

    def test_invalid_settings(self):
        for change in (dict(full_hours=0),dict(full_hours=float('nan')),dict(service_type='不明'),dict(nurses='見本')):
            with self.assertRaises(ValueError):
                fill.settings({**config(),**change})


class WorkbookTests(unittest.TestCase):
    def test_copy_cells_formulas_unknown_other_and_employment(self):
        d=data();c=config()
        for t in d['months'][0]['kinds'].values():
            r=t['rows'][4];r['work_blocks'][0]=None
            t['rows'][5]['work_blocks'][1]=None
            r=t['rows'][0];r['type_name']='正社員';r['hours'][1]='他';r['day_divisions'][1]=dict(code='3000',name='見本の別事業所')
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            folder=Path(folder);src=folder/'見本.xlsx';out=folder/'下書き.xlsx';template(src)
            before=hashlib.sha256(src.read_bytes()).hexdigest()
            fill.create(d,c,src,out)
            self.assertEqual(hashlib.sha256(src.read_bytes()).hexdigest(),before)
            wb=load_workbook(out);original=load_workbook(src)
            self.assertEqual([w.title for w in wb if w.sheet_state=='visible'],['2026-07予定','2026-07実績'])
            for ws in (wb['2026-07予定'],wb['2026-07実績']):
                for row in original.active:
                    for cell in row:
                        if cell.data_type=='f':self.assertEqual(ws[cell.coordinate].value,cell.value)
                self.assertEqual(ws['AW2'].value,c['office_name'])
                self.assertEqual(ws['D5'].value,'○');self.assertEqual(ws['D14'].value,'○')
                self.assertEqual(ws['AK6'].value,7.7);self.assertEqual(ws['AY60'].value,40)
                self.assertEqual(ws['W36'].value,'水');self.assertEqual(ws['W64'].value,'水')
                self.assertEqual(ws['J37'].value,'常勤');self.assertEqual(ws['M37'].value,'兼務')
                self.assertEqual(ws['BK37'].value,'見本の別事業所')
                self.assertTrue(any(cell.value and '?の日あり' in str(cell.value) for row in ws for cell in row))
                self.assertTrue(any(cell.value=='看護師' for row in ws for cell in row))
                self.assertTrue(any(cell.value=='世話人が328時間足りない' for row in ws for cell in row))
            wb.close();original.close()
            with self.assertRaises(ValueError):fill.create(d,c,src,out)
            with self.assertRaises(ValueError):fill.create(d,c,src,src)

    def test_multiple_months_and_unknown_role_rows(self):
        d=data();m=copy.deepcopy(d['months'][0]);m['ym']='2026-08'
        for t in m['kinds'].values():
            for i,day in enumerate(t['days'],1):
                day.update(date=f'2026-08-{i:02d}',weekday='月火水木金土日'[datetime(2026,8,i).weekday()])
            for r in t['rows']:r.update(hours=[None]*28,work_blocks=[None]*28,role_month=None)
        d['months'].append(m)
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            src=Path(folder)/'見本.xlsx';out=Path(folder)/'出力.xlsx';template(src)
            fill.create(d,config(),src,out)
            wb=load_workbook(out)
            self.assertEqual(len([w for w in wb if w.sheet_state=='visible']),4)
            ws=wb['2026-08予定'];self.assertIsNone(ws['P37'].value);self.assertIsNone(ws['W37'].value)
            wb.close()

    def test_failure_cleans_and_bad_template_stops(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            src=Path(folder)/'見本.xlsx';out=Path(folder)/'出力.xlsx';template(src)
            with patch('openpyxl.workbook.workbook.Workbook.save',side_effect=OSError('見本の失敗')):
                with self.assertRaises(OSError):fill.create(data(),config(),src,out)
            self.assertEqual(list(Path(folder).iterdir()),[src])
            wb=load_workbook(src);wb.active['W37']='=1+1';wb.save(src);wb.close()
            with self.assertRaisesRegex(ValueError,'式があります'):fill.create(data(),config(),src,out)
            self.assertFalse(out.exists())

    def test_service_marks_multi_role_and_formula_reference_guard(self):
        d=data();c=config();c.update(full_hours=1,users={f'kubun{i}':v for i,v in enumerate((0,0,9,0,0,0),1)})
        for t in d['months'][0]['kinds'].values():t['rows']=t['rows'][:5]
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            src=Path(folder)/'見本.xlsx';out=Path(folder)/'出力.xlsx';template(src)
            fill.create(d,c,src,out)
            wb=load_workbook(out);ws=wb['2026-07予定']
            self.assertEqual(ws['M43'].value,'兼務')
            self.assertEqual(ws['M51'].value,'兼務')
            self.assertEqual(ws['M37'].value,'専従')
            self.assertEqual(ws['J43'].value,'非常勤')
            wb.close();out.unlink()
            for service,cell in (('外部サービス利用型','D6'),('日中サービス支援型','D7')):
                c['service_type']=service
                fill.create(d,c,src,out)
                wb=load_workbook(out);self.assertEqual(wb['2026-07予定'][cell].value,'○');wb.close();out.unlink()
            wb=load_workbook(src);wb.active['BB37']="='"+fill.SHEET+"'!AY37/4";wb.save(src);wb.close()
            with self.assertRaisesRegex(ValueError,'名前で参照'):
                fill.create(d,c,src,out)
            self.assertFalse(out.exists())

    def test_month_work_style_uses_both_plan_and_actual(self):
        d=data();c=config();c.update(full_hours=1,users={f'kubun{i}':v for i,v in enumerate((0,6,0,0,0,0),1)})
        # 予定は職員05、実績は職員06が世話人。ほかの表で加配なら月の兼務にする。
        t=d['months'][0]['kinds']['actual']
        t['rows'][5]['work_blocks'][0]=[block(end="2026-07-01T18:00:00+09:00")]
        t['rows'][5]['hours'][0]=9
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            src=Path(folder)/'見本.xlsx';out=Path(folder)/'出力.xlsx';template(src)
            fill.create(d,c,src,out)
            wb=load_workbook(out)
            for ws in (wb['2026-07予定'],wb['2026-07実績']):
                for row in range(37,80):
                    if ws.cell(row,16).value in (name(5),name(6)):
                        self.assertEqual(ws.cell(row,13).value,'兼務')
            wb.close()

    def test_main_error_does_not_show_names(self):
        err=io.StringIO()
        with patch.object(fill,'create',side_effect=ValueError(name(99))),patch('builtins.open',unittest.mock.mock_open(read_data='{}')),contextlib.redirect_stderr(err):
            self.assertEqual(fill.main(['見本.json','設定.json','見本.xlsx','出力.xlsx']),1)
        self.assertNotIn(name(99),err.getvalue())
