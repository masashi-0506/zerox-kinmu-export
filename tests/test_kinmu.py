"""試験の名前・番号・時間はすべて作り物。本物にはつながない。"""
import contextlib
import copy
from datetime import datetime
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlparse, parse_qs

from kintai import config, haichi, kinmu
from kintai.kot import KotClient
from server import kinmu_export as export
from mac import kinmu_fill as fill

ROOT = Path(__file__).resolve().parents[1]
MONTHS = [f"2026-{i:02d}" for i in range(7, 12)]
NOW = datetime(2026, 12, 2, 12, tzinfo=config.JST)


def transport(method, url, headers):
    assert method == "GET"
    u = urlparse(url)
    path = u.path.removeprefix("/v1.0")
    if path == "/divisions":
        value = [{"code": "2000", "name": "見本の事業所"}]
    elif path == "/employees":
        assert parse_qs(u.query)["includeResigner"] == ["true"]
        assert parse_qs(u.query)["additionalFields"] == ["hiredDate,resignationDate"]
        value = [dict(key=str(i), code=f"見本{i:02d}", lastName="見本", firstName=f"職員{i:02d}", divisionCode="2000",
                      typeName="正社員" if i in (1, 10) else "パート") for i in range(1, 13)]
    elif path.startswith("/monthly-workings/cost/"):
        value = []
    elif path.startswith("/monthly-workings/"):
        ym = path.rsplit("/", 1)[1]
        import calendar
        end = calendar.monthrange(int(ym[:4]), int(ym[5:]))[1]
        value = [dict(employeeKey=str(i), startDate=ym + "-01", endDate=f"{ym}-{end:02d}",
                      assigned=420, unassigned=0, workingdayCount=1) for i in range(1, 13) if i != 3]
    elif path == "/daily-workings/timerecord":
        value = []
    elif path in ("/daily-workings", "/daily-schedules"):
        day = parse_qs(u.query)["start"][0]
        value = []
        for i in range(1, 13):
            if i == 9:
                continue
            r = dict(employeeKey=str(i), date=day, workPlaceDivisionCode=None if i == 2 else "3000" if i == 6 else "2000")
            if path == "/daily-workings":
                r.update(totalWork=None if i == 4 else "読めない" if i == 5 else 1500 if i == 8 else 420,
                         isError=i == 10)
            else:
                from datetime import date, timedelta
                nextday = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
                r.update(clockInSchedule=day + "T22:00:00+09:00", clockOutSchedule=nextday + "T06:00:00+09:00", breakSchedule=60)
            value.append(r)
    else:
        raise AssertionError("許していない道")
    return 200, json.dumps(value, ensure_ascii=False).encode()


def client(transport_fn=transport):
    return KotClient("見本の鍵", transport=transport_fn, interval=0)


def roles(months):
    return {m: dict(copied_at="2026-12-01T12:00:00+09:00", rows=[
        ("1", "生活支援員", None), ("1", "世話人", None), ("7", "世話人", None),
        ("11", haichi.NON_STAFF, None)]) for m in months}


def sample():
    return export.build(client(), "2000", MONTHS, NOW, roles(MONTHS))


class ExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = sample()

    def row(self, key, kind="actual", month=0):
        return next(r for r in self.data["months"][month]["kinds"][kind]["rows"] if r["key"] == str(key))

    def test_a_no_division_fallback(self):
        for kind in ("plan", "actual"):
            r = self.row(2, kind)
            self.assertIsNone(r["hours"][0])
            self.assertIn("所属が分からない", r["flags"])
            self.assertTrue(r["unknown"])
            self.assertFalse(r["fte_known"])

    def test_b_missing_monthly_kept(self):
        for kind in ("plan", "actual"):
            r = self.row(3, kind)
            self.assertEqual(r["name"], "見本 職員03")
            self.assertIn("月報にいない（要確認）", r["flags"])
            self.assertIsNone(r["total"])

    def test_c_bad_time_is_unknown(self):
        for key in (4, 5):
            r = self.row(key)
            self.assertIsNone(r["hours"][0])
            self.assertTrue(r["partial"])
            self.assertFalse(r["fte_known"])
            self.assertIn("時間が読めない", r["flags"])

    def test_d_other(self):
        for kind in ("plan", "actual"):
            r = self.row(6, kind)
            self.assertEqual(r["hours"][0], "他")
            self.assertEqual(r["total"], 0)

    def test_e_flags(self):
        r = self.row(8)
        self.assertTrue(r["over"])
        self.assertIsNone(r["total"])
        for kind in ("plan", "actual"):
            r = self.row(9, kind)
            self.assertTrue(r["missing_days"])
            self.assertTrue(r["unknown"])
            self.assertTrue(r["partial"])
            self.assertFalse(r["fte_known"])
        r = self.row(10)
        self.assertTrue(r["unknown"])
        self.assertTrue(r["fte_known"])
        self.assertEqual(r["fte"], 1)
        self.assertIsNone(r["total"])

    def test_old_month_not_empty(self):
        self.assertLess("2026-07", config.person_cutoff("2026-12"))
        for m in self.data["months"]:
            for t in m["kinds"].values():
                self.assertEqual(len(t["days"]), 28)
                self.assertEqual(len(t["rows"]), 12)
                self.assertTrue(t["month_ok"])

    def test_night(self):
        # 所属が不明の人がいるため、確定人数ではなく?にする。
        self.assertIsNone(self.data["months"][0]["kinds"]["plan"]["night"][0])
        def clear(method, url, headers):
            status, body = transport(method, url, headers)
            v = json.loads(body)
            if urlparse(url).path.endswith(("daily-workings", "daily-schedules")):
                v = [x for x in v if x["employeeKey"] not in ("2", "4", "5")]
            return status, json.dumps(v).encode()
        d = export.build(client(clear), "2000", ["2026-09"], NOW, {})
        self.assertEqual(d["months"][0]["kinds"]["plan"]["night"][0], 7)
        self.assertEqual(d["months"][0]["kinds"]["actual"]["night"][0], 7)
        self.assertIn(export.SEPTEMBER, d["months"][0]["notes"])
        self.assertEqual(d["months"][0]["kinds"]["plan"]["night"][1:], [0] * 27)

    def test_night_actual_zero_not_counted(self):
        def zero(method, url, headers):
            status, body = transport(method, url, headers)
            v = json.loads(body)
            path = urlparse(url).path
            if path.endswith(("daily-workings", "daily-schedules")):
                v = [x for x in v if x["employeeKey"] not in ("2", "4", "5")]
            if path.endswith("daily-workings"):
                next(x for x in v if x["employeeKey"] == "7")["totalWork"] = 0
            return status, json.dumps(v).encode()
        d = export.build(client(zero), "2000", ["2026-07"], NOW, {})["months"][0]
        self.assertEqual(d["kinds"]["plan"]["night"][0], 7)
        self.assertEqual(d["kinds"]["actual"]["night"][0], 6)

    def test_middle_of_month_period(self):
        def middle(method, url, headers):
            status, body = transport(method, url, headers)
            v = json.loads(body)
            path = urlparse(url).path
            if "/monthly-workings/" in path and "/cost/" not in path:
                ym = path.rsplit("/", 1)[1]
                for r in v:
                    r["startDate"] = config.ym_add(ym, -1) + "-16"
                    r["endDate"] = ym + "-15"
            return status, json.dumps(v).encode()
        d = export.build(client(middle), "2000", ["2026-07"], NOW, {})["months"][0]
        self.assertTrue(d["kinds"]["plan"]["month_ok"])
        r = next(r for r in d["kinds"]["plan"]["rows"] if r["key"] == "1")
        self.assertEqual(r["hours"][15], 7)
        self.assertEqual(r["total"], 7)

    def test_role_snapshot_only_reads_role_and_time(self):
        conn = sqlite3.connect(":memory:")
        conn.executescript("CREATE TABLE staff_role(ym, employee_key, role, weekly_minutes); CREATE TABLE meta(key, value);")
        conn.execute("INSERT INTO staff_role VALUES(?,?,?,?)", ("2026-07", "1", haichi.NON_STAFF, None))
        conn.execute("INSERT INTO meta VALUES(?,?)", ("haichi_role_ok_2026-07", NOW.isoformat()))
        conn.commit()
        statements = []
        conn.set_trace_callback(statements.append)
        with patch.object(export.sqlite3, "connect", return_value=conn) as mocked:
            result = export.role_snapshot(["2026-07"], "/見本の職種")
        mocked.assert_called_once_with("file:/見本の職種?mode=ro", uri=True)
        self.assertEqual(result["2026-07"]["rows"][0][1], haichi.NON_STAFF)
        self.assertTrue(all(s.startswith(("PRAGMA query_only", "BEGIN", "SELECT")) for s in statements))
        with patch.object(export.sqlite3, "connect", side_effect=sqlite3.OperationalError("見本の失敗")):
            self.assertEqual(export.role_snapshot(["2026-07"], "/見本"), {})

    def test_roles_and_fulltime(self):
        self.assertEqual(self.row(1)["work_style"], "B")
        self.assertEqual(self.row(7)["work_style"], "C")
        self.assertEqual(self.row(1)["fte"], 1)
        self.assertEqual(self.row(7)["fte"], 0)
        self.assertEqual(self.row(11)["role"], "職員でない")
        self.assertEqual(self.row(1)["role_month"], "2026-07")
        self.assertEqual(self.row(2)["role"], "")
        self.assertEqual(kinmu.fte_sum(1, 960), 1.1)   # 960分÷4÷（40時間×60）＝0.1

    def test_success_and_failure_stdout(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = export.main(["2000"] + MONTHS, client(), roles, NOW)
        self.assertEqual(code, 0)
        self.assertEqual(len(json.loads(out.getvalue())["months"]), 5)
        self.assertEqual(err.getvalue(), "")
        count = 0
        def broken(method, url, headers):
            nonlocal count
            count += 1
            if count > 10:
                print("見本 職員99 勤務999")
                raise RuntimeError("見本 職員99 勤務999")
            return transport(method, url, headers)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = export.main(["2000"] + MONTHS, client(broken), roles, NOW)
        self.assertNotEqual(code, 0)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(err.getvalue(), "種類：読み出し失敗 件数：1\n")

    def test_only_memory_database(self):
        original = sqlite3.connect
        calls = []
        def connect(path, *args, **kwargs):
            calls.append(path)
            self.assertEqual(path, ":memory:")
            return original(path, *args, **kwargs)
        with patch.object(export.sqlite3, "connect", connect), patch.object(export, "role_snapshot", roles):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(export.main(["2000", "2026-07"], client(), now=NOW), 0)
        self.assertEqual(calls, [":memory:"])

    def test_bad_structure_and_duplicate_stop(self):
        for mode in ("duplicate", "outside", "shape"):
            def odd(method, url, headers):
                s, b = transport(method, url, headers)
                v = json.loads(b)
                if urlparse(url).path.endswith("/daily-workings"):
                    if mode == "duplicate":
                        v.append(v[0])
                    elif mode == "outside":
                        v[0]["date"] = "2025-01-01"
                    else:
                        v = {"違う": []}
                return s, json.dumps(v).encode()
            with self.assertRaises(ValueError):
                export.build(client(odd), "2000", ["2026-07"], NOW, {})


class DailyRestTests(unittest.TestCase):
    """実績は毎日、予定は働く日だけ返す見本。"""
    def month(self, change=None):
        def daily_transport(method, url, headers):
            status, body = transport(method, url, headers)
            value = json.loads(body)
            path = urlparse(url).path.removeprefix("/v1.0")
            if path == "/employees":
                value = value[:2]
            elif path.startswith("/monthly-workings/") and "/cost/" not in path:
                value = [{**r, "assigned": 840, "workingdayCount": 2} for r in value if r["employeeKey"] in ("1", "2")]
            elif path in ("/daily-workings", "/daily-schedules"):
                value = []
                from datetime import date, timedelta
                for day in range(1, 32):
                    ds = f"2026-07-{day:02d}"
                    working = day in (1, 8)
                    if path == "/daily-schedules" and not working:
                        continue
                    for key in ("1", "2"):
                        r = dict(employeeKey=key, date=ds, workPlaceDivisionCode="2000" if working else ("2000", None, "3000")[day % 3])
                        if path == "/daily-workings":
                            r.update(totalWork=420 if working else 0, isError=False)
                        else:
                            tomorrow = (date.fromisoformat(ds) + timedelta(days=1)).isoformat()
                            r.update(clockInSchedule=ds + "T22:00:00+09:00", clockOutSchedule=tomorrow + "T06:00:00+09:00", breakSchedule=60)
                        value.append(r)
            if change:
                value = change(path, value)
            return status, json.dumps(value).encode()
        return export.build(client(daily_transport), "2000", ["2026-07"], NOW, {})["months"][0]

    def test_everyday_actual_rows_do_not_make_plan_unknown(self):
        m = self.month()
        for kind in ("plan", "actual"):
            for r in m["kinds"][kind]["rows"]:
                self.assertEqual(r["hours"], [7 if i in (0, 7) else 0 for i in range(28)])
                self.assertFalse(r["unknown"])
                self.assertFalse(r["partial"])
                self.assertTrue(r["fte_known"])
                self.assertEqual(r["total"], 14)
                self.assertNotIn("判定できない", r["flags"])
                self.assertNotIn("?", [fill.hours(x) for x in r["hours"]])
                self.assertNotIn("他", r["hours"])
                self.assertFalse(any(r["other"]))

    def test_missing_actual_only_on_planned_past_day_is_unknown(self):
        def change(path, rows):
            if path == "/daily-workings":
                return [r for r in rows if not (r["employeeKey"] == "1" and r["date"] in ("2026-07-08", "2026-07-10"))]
            return rows
        m = self.month(change)
        r = next(r for r in m["kinds"]["actual"]["rows"] if r["key"] == "1")
        self.assertEqual([i + 1 for i, h in enumerate(r["hours"]) if h is None], [8])
        self.assertEqual(r["hours"][9], 0)
        self.assertTrue(r["unknown"])
        self.assertIsNone(r["total"])
        self.assertEqual(m["kinds"]["actual"]["night"][7], None)
        self.assertEqual(m["kinds"]["plan"]["night"][7], 2)
        self.assertEqual(m["kinds"]["actual"]["night"][9], 0)

    def test_other_division_only_shown_on_work_days(self):
        def change(path, rows):
            if path in ("/daily-workings", "/daily-schedules"):
                for r in rows:
                    if r["date"] == "2026-07-08":
                        r["workPlaceDivisionCode"] = "3000"
            return rows
        m = self.month(change)
        for kind in ("plan", "actual"):
            for r in m["kinds"][kind]["rows"]:
                self.assertEqual([i + 1 for i, h in enumerate(r["hours"]) if h == "他"], [8])
                self.assertFalse(r["unknown"])
                self.assertEqual(r["total"], 7)

    def test_zero_actual_without_division_is_blank_even_with_plan(self):
        def change(path, rows):
            if path == "/daily-workings":
                for r in rows:
                    if r["date"] == "2026-07-08":
                        r.update(totalWork=0, workPlaceDivisionCode=None)
            elif path.startswith("/monthly-workings/") and "/cost/" not in path:
                for r in rows:
                    r.update(assigned=420, workingdayCount=1)
            return rows
        m = self.month(change)
        for r in m["kinds"]["actual"]["rows"]:
            self.assertEqual(r["hours"][7], 0)
            self.assertFalse(r["unknown"])
            self.assertEqual(r["total"], 7)
        self.assertEqual(m["kinds"]["actual"]["night"][7], 0)

    def test_rest_days_have_zero_night_count(self):
        m = self.month()
        for kind in ("plan", "actual"):
            self.assertEqual(m["kinds"][kind]["night"], [2 if i in (0, 7) else 0 for i in range(28)])

    def test_zero_plan_and_actual_with_other_division_are_blank(self):
        def change(path, rows):
            if path == "/daily-schedules":
                rows.append(dict(employeeKey="1", date="2026-07-03", workPlaceDivisionCode="3000"))
            return rows
        m = self.month(change)
        for kind in ("plan", "actual"):
            r = next(r for r in m["kinds"][kind]["rows"] if r["key"] == "1")
            self.assertEqual(r["hours"][2], 0)
            self.assertFalse(r["other"][2])
            self.assertFalse(r["unknown"])
            self.assertEqual(m["kinds"][kind]["night"][2], 0)


class EmploymentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        def employment_transport(method, url, headers):
            status, body = transport(method, url, headers)
            rows = json.loads(body)
            path = urlparse(url).path.removeprefix("/v1.0")
            if path == "/employees":
                for r in rows:
                    r.update(hiredDate="2020-01-01", resignationDate=None)
                    if r["key"] in ("1", "10"):
                        r["hiredDate"] = "2026-07-29"
                    elif r["key"] in ("2", "11"):
                        r["resignationDate"] = "2026-06-30"
                    elif r["key"] == "5":
                        r["hiredDate"] = "20260729"
                    elif r["key"] == "6":
                        r.update(hiredDate="2026-07-29", resignationDate="読めない")
                    elif r["key"] == "7":
                        r.update(hiredDate="2026-07-29", resignationDate="2026-06-30")
                    elif r["key"] == "8":
                        r["hiredDate"] = "2026-07-28"
                    elif r["key"] == "9":
                        r["resignationDate"] = "2026-07-01"
            elif path == "/daily-schedules":
                rows = [r for r in rows if r["employeeKey"] in ("10", "12")]
            elif path == "/daily-workings":
                rows = [r for r in rows if r["employeeKey"] in ("11", "12")]
                for r in rows:
                    if r["employeeKey"] == "11":
                        r.update(totalWork=0, workPlaceDivisionCode=None)
            return status, json.dumps(rows).encode()
        cls.month = export.build(client(employment_transport), "2000", ["2026-07"], NOW, {})["months"][0]

    def test_before_hiring_is_excluded(self):
        for t in self.month["kinds"].values():
            self.assertNotIn("1", {r["key"] for r in t["rows"]})

    def test_after_resignation_is_excluded(self):
        for t in self.month["kinds"].values():
            self.assertNotIn("2", {r["key"] for r in t["rows"]})

    def test_employed_without_daily_rows_stays_unknown(self):
        for t in self.month["kinds"].values():
            r = next(r for r in t["rows"] if r["key"] == "4")
            self.assertEqual(r["hours"], [None] * 28)
            self.assertTrue(r["missing_days"])
            self.assertIn("判定できない", r["flags"])

    def test_unreadable_hiring_date_stays_unknown(self):
        for t in self.month["kinds"].values():
            r = next(r for r in t["rows"] if r["key"] == "5")
            self.assertEqual(r["hours"], [None] * 28)
            self.assertTrue(r["unknown"])

    def test_invalid_resignation_or_reversed_dates_stay(self):
        for t in self.month["kinds"].values():
            self.assertTrue({"6", "7"} <= {r["key"] for r in t["rows"]})

    def test_daily_rows_keep_person_even_outside_employment(self):
        for t in self.month["kinds"].values():
            # 予定だけでも、0分の実績だけでも外さない。
            self.assertTrue({"10", "11"} <= {r["key"] for r in t["rows"]})

    def test_first_and_28th_are_included(self):
        for t in self.month["kinds"].values():
            self.assertTrue({"8", "9"} <= {r["key"] for r in t["rows"]})

    def test_excluded_count_without_names_in_notes(self):
        self.assertIn("入社前・退職後で外した人：2人", self.month["notes"])
        self.assertNotIn("見本", " ".join(self.month["notes"]))


class FillTests(unittest.TestCase):
    def test_files_and_text(self):
        from openpyxl import load_workbook
        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as folder:
            paths = fill.create(sample(), Path(folder) / "out")
            wb = load_workbook(paths[0])
            self.assertEqual(len(wb.sheetnames), 10)
            text = " ".join(str(c.value) for ws in wb for row in ws for c in row if c.value is not None)
            h = paths[1].read_text()
            for word in ("?", "他", "判定できない", "要確認", "見本 職員01", "夜勤の人数", "職員でない"):
                self.assertIn(word, text)
                self.assertIn(word, h)
            self.assertEqual(h.count("<section "), 10)
            self.assertIn("size:A4 landscape", h)
            for ws in wb:
                self.assertEqual(ws.page_setup.fitToHeight, 1)
                self.assertEqual(ws.page_setup.orientation, "landscape")
            wb.close()

    def test_bad_json_leaves_nothing(self):
        for mutate in (lambda d: d.pop("months"), lambda d: d["months"][0]["kinds"]["actual"]["rows"][0].update(hours=[0]),
                       lambda d: d["months"][0]["kinds"]["plan"]["days"][0].update(weekday="違う")):
            d = sample()
            mutate(d)
            with tempfile.TemporaryDirectory(dir=ROOT / "tests") as folder:
                with self.assertRaises((ValueError, KeyError)):
                    fill.create(d, Path(folder) / "out")
                self.assertEqual(list(Path(folder).iterdir()), [])

    def test_output_failure_cleans_temporary_files(self):
        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as folder:
            with patch.object(fill, "make_html", side_effect=RuntimeError("見本の失敗")):
                with self.assertRaises(RuntimeError):
                    fill.create(sample(), Path(folder) / "out")
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_second_rename_failure_rolls_back(self):
        original = fill.os.replace
        calls = 0
        def fail(source, target):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("見本の失敗")
            return original(source, target)
        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as folder:
            with patch.object(fill.os, "replace", fail):
                with self.assertRaises(OSError):
                    fill.create(sample(), Path(folder) / "out")
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_rounding(self):
        self.assertEqual(fill.summary_hours(1.75), 2)
        self.assertEqual(fill.summary_hours(None), "判定できない")
        self.assertEqual([fill.hours(x) for x in (None, "他", 0, .25, 7.24, 7.25)], ["?", "他", "", "0.5", "7", "7.5"])


if __name__ == "__main__":
    unittest.main()
