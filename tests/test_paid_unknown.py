"""支払済み月の記録なしと、不明日の確認一覧。名前・勤務・ひな形は全て作り物。"""
import calendar
import contextlib
import copy
from datetime import date, timedelta
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlparse

from openpyxl import load_workbook
from mac import unknown_policy as policy, unknown_list, kinmu_fill, betten1_fill
from server import kinmu_export as export
from test_betten1 import ROOT, data, config, name, template, block
from test_kinmu import client, transport, NOW

SETTINGS = {'paid_through':'2026-10','keep_unknown_months':['2026-09']}


def fixture(months=('2026-07',)):
    base=data()['months'][0]
    d=data();d['months']=[]
    for ym in months:
        m=copy.deepcopy(base);m['ym']=ym
        m['period']=[ym+'-01',f'{ym}-{calendar.monthrange(int(ym[:4]),int(ym[5:]))[1]}']
        for t in m['kinds'].values():
            t.update(month_ok=True,partial=False,fte_unknown=0,notes=[])
            for i,day in enumerate(t['days'],1):
                day.update(date=f'{ym}-{i:02d}',weekday='月火水木金土日'[date.fromisoformat(f'{ym}-{i:02d}').weekday()])
            t['rows']=t['rows'][:5]
            for r in t['rows']:
                r.update(hours=[8]+[0]*27,minutes=[480]+[0]*27,other=[False]*28,night=[False]*28,
                         work_blocks=[[block(ym+'-01T09:00:00+09:00',ym+'-01T17:00:00+09:00')]]+[[] for _ in range(27)],
                         unknown_reasons=[[] for _ in range(28)],day_has_row=[True]+[False]*27,no_daily_rows=False,
                         unknown=False,partial=False,over=False,missing_days=False,fte_known=True,data_ok=True,
                         total=8,weekly=2,fte=1 if r['fulltime'] else 0,flags=['職種・勤務形態は要確認'],role_month=None)
        d['months'].append(m)
    return d


def missing(r,day=2,codes=('norow',),present=False):
    i=day-1
    r['unknown_reasons'][i]=list(codes);r['day_has_row'][i]=present
    r['hours'][i]=r['minutes'][i]=None;r['work_blocks'][i]=None
    r.update(unknown=True,partial=True,data_ok=False,fte_known=False,total=None,weekly=None,fte=None)


def whole_missing(r):
    for i in range(1,29):missing(r,i)
    r.update(no_daily_rows=True,missing_days=True)
    r['flags'].extend(['日ごとの行がない','判定できない'])


class ServerReasonsTests(unittest.TestCase):
    def test_missing_whole_month_and_missing_actual_are_norow(self):
        def read(method,url,headers):
            status,body=transport(method,url,headers)
            if urlparse(url).path.endswith('/daily-workings'):
                rows=json.loads(body);body=json.dumps([r for r in rows if r['employeeKey']!='1']).encode()
            return status,body
        d=export.build(client(read),'2000',['2026-07'],NOW,{})
        for t in d['months'][0]['kinds'].values():
            r=next(r for r in t['rows'] if r['key']=='9')
            self.assertTrue(r['no_daily_rows'])
            self.assertEqual(r['day_has_row'],[False]*28)
            self.assertEqual(r['unknown_reasons'],[['norow'] for _ in range(28)])
        r=next(r for r in d['months'][0]['kinds']['actual']['rows'] if r['key']=='1')
        self.assertEqual(r['unknown_reasons'][0],['norow'])
        self.assertFalse(r['day_has_row'][0])

    def test_existing_errors_unreadable_and_division_have_distinct_causes(self):
        def read(method,url,headers):
            status,body=transport(method,url,headers)
            if urlparse(url).path.endswith('/daily-workings'):
                rows=json.loads(body)
                for r in rows:
                    if r['employeeKey']=='2':
                        ds=r['date'];r['timeRecord']=[dict(time=ds+'T09:00:00+09:00',code='1'),dict(time=ds+'T16:00:00+09:00',code='2')]
                    if r['employeeKey']=='10':r['totalWork']=0
                body=json.dumps(rows).encode()
            return status,body
        d=export.build(client(read),'2000',['2026-07'],NOW,{})
        rows={r['key']:r for r in d['months'][0]['kinds']['actual']['rows']}
        self.assertEqual(rows['2']['unknown_reasons'][0],['division'])
        self.assertIn('unreadable',rows['4']['unknown_reasons'][0])
        self.assertEqual(rows['10']['unknown_reasons'][0],['error'])
        for r in rows.values():
            self.assertEqual(len(r['unknown_reasons']),28)
            self.assertTrue(all(code in policy.CODES for day in r['unknown_reasons'] for code in day))

    def test_server_marks_both_days_of_overlap(self):
        def read(method,url,headers):
            status,body=transport(method,url,headers)
            if urlparse(url).path.endswith('/daily-schedules'):
                rows=json.loads(body);r=next(r for r in rows if r['employeeKey']=='1')
                r.update(clockInSchedule='2026-07-01T16:00:00+09:00',clockOutSchedule='2026-07-02T09:00:00+09:00',breakSchedule=0)
                rows.append({**r,'date':'2026-07-02','clockInSchedule':'2026-07-02T08:00:00+09:00','clockOutSchedule':'2026-07-02T10:00:00+09:00'})
                body=json.dumps(rows).encode()
            return status,body
        d=export.build(client(read),'2000',['2026-07'],NOW,{})
        r=next(r for r in d['months'][0]['kinds']['plan']['rows'] if r['key']=='1')
        self.assertIn('overlap',r['unknown_reasons'][0]);self.assertIn('overlap',r['unknown_reasons'][1])


class PaidPolicyTests(unittest.TestCase):
    def test_paid_months_keep_month_and_future_for_both_kinds(self):
        d=fixture(('2026-07','2026-08','2026-09','2026-10','2026-11'))
        for m in d['months']:
            for t in m['kinds'].values():missing(t['rows'][4])
        original=copy.deepcopy(d)
        result=policy.prepare(d,SETTINGS)
        self.assertEqual(d,original)
        for m in result['months']:
            for t in m['kinds'].values():
                r=t['rows'][4]
                if m['ym'] in ('2026-09','2026-11'):
                    self.assertIsNone(r['hours'][1]);self.assertEqual(r['unknown_reasons'][1],['norow'])
                else:
                    self.assertEqual(r['hours'][1],0);self.assertEqual(r['work_blocks'][1],[])
                    self.assertEqual(r['total'],8);self.assertEqual(r['weekly'],2)
                    self.assertFalse(r['unknown']);self.assertTrue(r['fte_known'])
                    self.assertIn('給料を払い終わった月なので、記録の無い日は0時間にしました（1人・1日）',t['policy_notes'])

    def test_existing_errors_and_mixed_reasons_are_not_zeroed(self):
        d=fixture();t=d['months'][0]['kinds']['actual']
        for r,codes in zip(t['rows'],(('error',),('unreadable',),('division',),('norow','error'),('norow',))):
            missing(r,codes=codes,present=True)
        result=policy.prepare(d,SETTINGS)['months'][0]['kinds']['actual']
        self.assertTrue(all(r['hours'][1] is None for r in result['rows']))
        self.assertFalse(any('0時間にしました' in v for v in result['policy_notes']))

    def test_error_with_known_total_still_remains_unknown(self):
        d=fixture();r=d['months'][0]['kinds']['actual']['rows'][0]
        r['unknown_reasons'][0]=['error']
        result=policy.prepare(d,SETTINGS)['months'][0]['kinds']['actual']['rows'][0]
        self.assertIsNone(result['hours'][0]);self.assertIsNone(result['total'])
        self.assertEqual(result['unknown_reasons'][0],['error'])

    def test_overlap_is_detected_before_zero_conversion(self):
        d=fixture();r=d['months'][0]['kinds']['plan']['rows'][0]
        r['work_blocks'][0]=[block(end='2026-07-01T13:00:00+09:00'),block('2026-07-01T12:00:00+09:00')]
        t=policy.prepare(d,SETTINGS)['months'][0]['kinds']['plan']
        self.assertEqual(t['rows'][0]['unknown_reasons'][0],['overlap'])
        self.assertIsNone(t['rows'][0]['hours'][0])
        self.assertTrue(any('勤務時刻の重なり' in v for v in t['policy_notes']))

    def test_whole_month_without_records_is_zero_and_suppressed(self):
        d=fixture();t=d['months'][0]['kinds']['actual'];whole_missing(t['rows'][0])
        result=policy.prepare(d,SETTINGS)['months'][0]['kinds']['actual'];r=result['rows'][0]
        self.assertTrue(r['suppressed_no_rows']);self.assertEqual(r['hours'],[0]*28)
        self.assertEqual(r['total'],0);self.assertEqual(r['fte'],0)
        self.assertIn(name(1)+'：この月は記録なし（0時間）',result['policy_notes'])
        self.assertIn('給料を払い終わった月なので、記録の無い日は0時間にしました（1人・28日）',result['policy_notes'])

    def test_whole_month_in_keep_and_future_is_not_suppressed(self):
        d=fixture(('2026-09','2026-11'))
        for m in d['months']:
            for t in m['kinds'].values():whole_missing(t['rows'][0])
        result=policy.prepare(d,SETTINGS)
        for m in result['months']:
            for t in m['kinds'].values():
                self.assertEqual(t['rows'][0]['hours'],[None]*28)
                self.assertFalse(t['rows'][0].get('suppressed_no_rows'))

    def test_counts_people_and_days_without_duplicate_conversion(self):
        d=fixture();t=d['months'][0]['kinds']['actual']
        missing(t['rows'][0]);missing(t['rows'][0],3);missing(t['rows'][1])
        first=policy.prepare(d,SETTINGS)
        self.assertEqual(first,policy.prepare(first,SETTINGS))
        notes=first['months'][0]['kinds']['actual']['policy_notes']
        self.assertIn('給料を払い終わった月なので、記録の無い日は0時間にしました（2人・3日）',notes)

    def test_no_settings_no_conversion_and_old_json_is_not_guessed(self):
        d=fixture();r=d['months'][0]['kinds']['actual']['rows'][0];missing(r)
        self.assertIsNone(policy.prepare(d,{})['months'][0]['kinds']['actual']['rows'][0]['hours'][1])
        r.pop('unknown_reasons')
        old=policy.prepare(d,{})['months'][0]['kinds']['actual']['rows'][0]
        self.assertEqual(old['unknown_reasons'][1],['unknown'])
        with self.assertRaisesRegex(ValueError,'新しいJSON'):policy.prepare(d,SETTINGS)

    def test_invalid_settings_or_reason_shapes_stop(self):
        for change in ({'paid_through':'2026-13'},{'paid_through':'202610'},{'paid_through':True},
                       {'keep_unknown_months':'2026-09'},{'keep_unknown_months':['読めない']}):
            with self.assertRaises(ValueError):policy.prepare(fixture(),{**SETTINGS,**change})
        for bad in (None,['norow']*28,[['自由な文']]*28,[[]]):
            d=fixture();d['months'][0]['kinds']['actual']['rows'][0]['unknown_reasons']=bad
            with self.assertRaises(ValueError):policy.prepare(d,SETTINGS)

    def test_recalculated_totals_fte_and_night_do_not_count_missing_work(self):
        d=fixture();t=d['months'][0]['kinds']['actual']
        missing(t['rows'][0]);t['rows'][0]['night'][1]=True;t['night'][1]=None
        missing(t['rows'][4])
        t=policy.prepare(d,SETTINGS)['months'][0]['kinds']['actual']
        self.assertEqual(t['rows'][0]['total'],8);self.assertEqual(t['rows'][0]['fte'],1)
        self.assertEqual(t['rows'][4]['weekly'],2);self.assertEqual(t['fte_total'],1.2)
        self.assertEqual(t['night'][1],0);self.assertFalse(t['partial'])

    def test_remaining_monthly_faults_are_not_erased_by_paid_rule(self):
        d=fixture();r=d['months'][0]['kinds']['actual']['rows'][0];missing(r)
        r['flags'].append('月報の値が読めない')
        r=policy.prepare(d,SETTINGS)['months'][0]['kinds']['actual']['rows'][0]
        self.assertEqual(r['hours'][1],0);self.assertTrue(r['unknown']);self.assertIsNone(r['total'])


class PaidOutputTests(unittest.TestCase):
    def test_both_forms_skip_whole_missing_people_and_show_notes(self):
        d=fixture()
        for t in d['months'][0]['kinds'].values():
            whole_missing(t['rows'][0]);whole_missing(t['rows'][1])
        settings={**config(),**SETTINGS}
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            folder=Path(folder);src=folder/'見本.xlsx';target=folder/'別添.xlsx';template(src)
            kinmu_paths=kinmu_fill.create(d,folder/'勤務',settings)
            prepared=policy.prepare(d,settings)
            for kind in ('plan','actual'):
                contents=kinmu_fill.content(prepared,prepared['months'][0],kind)
                self.assertEqual(len(contents[3]),3)
                self.assertNotIn(name(1),[r[2] for r in contents[3]])
            wb=load_workbook(kinmu_paths[0]);html=kinmu_paths[1].read_text()
            for ws in wb:
                values=[c.value for row in ws for c in row if c.value]
                self.assertIn(name(1)+'：この月は記録なし（0時間）',values)
                self.assertTrue(any('2人・56日' in str(v) for v in values))
            self.assertIn(name(1)+'：この月は記録なし（0時間）',html)
            wb.close()
            betten1_fill.create(d,settings,src,target)
            wb=load_workbook(target)
            for ws in (wb['2026-07予定'],wb['2026-07実績']):
                self.assertIsNone(ws['P37'].value);self.assertIsNone(ws['P38'].value)
                values=[c.value for row in ws for c in row if c.value]
                self.assertIn(name(1)+'：この月は記録なし（0時間）',values)
                self.assertTrue(any('2人・56日' in str(v) for v in values))
            wb.close()

    def test_kinmu_cli_accepts_same_settings_file(self):
        d=fixture();whole_missing(d['months'][0]['kinds']['actual']['rows'][0])
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            folder=Path(folder);input_path=folder/'見本.json';settings_path=folder/'設定.json'
            input_path.write_text(json.dumps(d));settings_path.write_text(json.dumps(SETTINGS))
            out=io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(kinmu_fill.main([str(input_path),str(folder/'勤務'),'--settings',str(settings_path)]),0)
            self.assertNotIn('職員',out.getvalue())
            self.assertTrue((folder/'勤務'/'kinmu_draft.xlsx').exists())


class UnknownListTests(unittest.TestCase):
    def fixture(self):
        d=fixture(('2026-07','2026-09','2026-11'))
        for m in d['months']:
            for t in m['kinds'].values():missing(t['rows'][4])
        t=d['months'][0]['kinds']['plan'];r=t['rows'][0]
        r['work_blocks'][0]=[block(end='2026-07-01T13:00:00+09:00'),block('2026-07-01T12:00:00+09:00')]
        missing(d['months'][0]['kinds']['actual']['rows'][1],3,('error',),True)
        missing(d['months'][0]['kinds']['actual']['rows'][2],4,('unreadable',),True)
        return d

    def test_one_row_per_person_day_kind_and_correct_contacts(self):
        rows=unknown_list.entries(self.fixture(),SETTINGS)
        self.assertEqual(len(rows),7)
        self.assertEqual(len(set((r[0],r[1],r[2],r[3]) for r in rows)),7)
        for r in rows:
            if r[0]=='2026-09':
                self.assertEqual(r[5],'記録なし（KOTの外の夜勤の月）');self.assertEqual(r[6],'本部〈給料・KOT〉')
            if r[5]=='予定が無い':self.assertEqual(r[6],'管理者〈シフト〉')
            if r[5]=='勤務の重なり':self.assertEqual(r[6],'管理者〈シフト〉')
            if r[5]=='打刻エラー':self.assertEqual(r[6],'本部〈給料・KOT〉')
        self.assertFalse(any(r[0]=='2026-07' and r[2]==name(5) for r in rows))
        self.assertEqual(sum(r[5]=='勤務の重なり' for r in rows),1)

    def test_workbook_fields_rows_and_no_overwrite(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            output=Path(folder)/'確認.xlsx';d=self.fixture()
            unknown_list.create(d,SETTINGS,output)
            wb=load_workbook(output);ws=wb.active
            self.assertEqual(ws['A3'].value,'確かめた時間');self.assertEqual(ws['D3'].value,'記録なし')
            self.assertIsNone(ws['B3'].value);self.assertIsNone(ws['E3'].value)
            self.assertEqual(ws['H6'].value,'確かめた時間');self.assertEqual(ws['I6'].value,'記録なし')
            self.assertEqual(ws.max_row,13);self.assertEqual(ws.freeze_panes,'D7')
            for row in range(7,14):
                self.assertIsNone(ws.cell(row,8).value);self.assertIsNone(ws.cell(row,9).value)
            self.assertEqual(ws.page_setup.orientation,'landscape')
            wb.close()
            with self.assertRaises(ValueError):unknown_list.create(d,SETTINGS,output)

    def test_empty_list_is_explicit_and_formula_names_stay_text(self):
        d=fixture()
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            folder=Path(folder);out=folder/'なし.xlsx'
            unknown_list.create(d,SETTINGS,out)
            wb=load_workbook(out);self.assertEqual(wb.active['A7'].value,'残る?の日はありません');wb.close()
            r=d['months'][0]['kinds']['actual']['rows'][0]
            r['name']='=見本 職員01';missing(r,codes=('error',),present=True)
            out=folder/'文字.xlsx';unknown_list.create(d,SETTINGS,out)
            wb=load_workbook(out);self.assertEqual(wb.active['C7'].data_type,'s');wb.close()

    def test_failure_cleans_temporary_file_and_error_does_not_echo_input(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            output=Path(folder)/'確認.xlsx'
            with patch('openpyxl.workbook.workbook.Workbook.save',side_effect=OSError(name(99))):
                with self.assertRaises(OSError):unknown_list.create(self.fixture(),SETTINGS,output)
            self.assertEqual(list(Path(folder).iterdir()),[])
        err=io.StringIO()
        with patch('builtins.open',side_effect=OSError(name(99))),contextlib.redirect_stderr(err):
            self.assertEqual(unknown_list.main(['見本.json','設定.json','確認.xlsx']),1)
        self.assertNotIn(name(99),err.getvalue())
