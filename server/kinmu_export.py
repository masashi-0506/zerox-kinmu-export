"""参考様式10の下書き。外の記録は読むだけ、計算はメモリだけ。"""
from __future__ import annotations

from collections import Counter
import contextlib
import importlib.util
import json
import logging
import math
import re
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone

# -I では PYTHONPATH が無効になるため、指定されたサーバーのコードだけを加える。
if __name__ == "__main__" and sys.flags.isolated:
    sys.path.insert(0, "/opt/zerox-kintai/app")

SEPTEMBER = "キングオブタイムの外で働いた夜勤がある。シフト表（オプラス）では毎晩4人の予定。この行と照らして確かめる"
UNKNOWN_DIV = "__所属不明__"
NO_WORK_DIV = "__勤務なし__"
ESTIMATED_REASONS = {"night": "休憩の場所を推し量った（夜中から）",
                     "day": "休憩の場所を推し量った（日中から）"}


class QuietSink:
    """部品が出した文を保存せず捨てる。"""
    def write(self, value):
        return len(value)

    def flush(self):
        pass


def number(value):
    if isinstance(value, bool):
        return None
    try:
        n = float(value)
        return n if math.isfinite(n) and n >= 0 else None
    except (ValueError, TypeError):
        return None


def role_snapshot(months, path="/var/lib/zerox-kintai/kintai.sqlite3"):
    """職種と写しの時刻だけを、読むだけで写す。試験ではこの関数を置き換える。"""
    result = {}
    try:
        with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            for ym in months:
                rows = list(conn.execute(
                    "SELECT employee_key, role, weekly_minutes FROM staff_role WHERE ym=? ORDER BY employee_key, role", (ym,)))
                at = conn.execute("SELECT value FROM meta WHERE key=?", (f"haichi_role_ok_{ym}",)).fetchone()
                result[ym] = {"copied_at": at[0] if at else None, "rows": rows}
    except sqlite3.Error:
        return {}
    return result


def subtract_breaks(blocks, pauses):
    """勤務に重なる部分だけを抜く。休憩同士の重なりは二重に引かない。"""
    for start, end in sorted(pauses):
        revised = []
        for a,b in blocks:
            s,e = max(a,start), min(b,end)
            if s < e:
                revised.extend((x,y) for x,y in ((a,s),(e,b)) if x < y)
            else:
                revised.append((a,b))
        blocks = revised
    return blocks


def schedule_breaks(item):
    """休憩時刻は新しい項目を優先し、ない場合だけ以前の項目を使う。"""
    return item["startEndBreakSchedule"] if item.get("startEndBreakSchedule") is not None else item.get("breakSchedule")


def subtract_estimated_breaks(blocks, difference):
    """夜中の終わり側を先に抜き、足りない分だけ日中の終わり側から抜く。"""
    pauses = []
    source = "day"
    for windows, label in ((((22,24),(0,5)), "night"), (((5,22),), "day")):
        before = difference
        for a,b in reversed(blocks):
            day = b.replace(hour=0,minute=0,second=0,microsecond=0)
            while day+timedelta(days=1) > a and difference > timedelta():
                for start,end in windows:
                    s,e = max(a,day+timedelta(hours=start)), min(b,day+timedelta(hours=end))
                    if s < e and difference > timedelta():
                        cut = min(difference,e-s)
                        pauses.append((e-cut,e))
                        difference -= cut
                day -= timedelta(days=1)
        if label == "night" and difference < before:
            source = "night"
    return subtract_breaks(blocks,pauses),source


def work_blocks(item, kind, reasons=None, schedule=None):
    """日付つきの勤務と休憩を写す。理由には決まった文だけを使う。"""
    def unknown(reason):
        if reasons is not None:
            reasons[reason] += 1
        return None
    if item is None:
        return unknown("行なし")
    try:
        def at(value):
            t = datetime.fromisoformat(value)
            if t.tzinfo is None:
                raise ValueError()
            return t.astimezone(timezone(timedelta(hours=9)))
        if kind == "plan":
            a, b = item.get("clockInSchedule"), item.get("clockOutSchedule")
            if not a and not b:
                return []
            start, end = at(a), at(b)
            breaks = schedule_breaks(item) or []
            if not isinstance(breaks, list):
                return unknown("休憩の場所不明")
            pauses = [(at(x["start"]), at(x["end"])) for x in breaks]
            blocks = [(start, end)]
        else:
            total = number(item.get("totalWork"))
            if total is None:
                return unknown("実績分数不明")
            if total == 0:
                return []
            if item.get("isError"):
                return unknown("打刻エラーあり")
            records = item.get("timeRecord")
            if "timeRecord" not in item or records == []:
                return unknown("打刻なし")
            if records is None:
                return unknown("打刻の時刻不明")
            if not isinstance(records, list):
                return unknown("打刻の形不明")
            blocks, pauses = [], []
            start = pause = None
            for r in sorted(records, key=lambda r: at(r["time"])):
                t, code = at(r["time"]), str(r["code"])
                if code == "1" and start is None:
                    start = t
                elif code == "2" and start is not None and pause is None:
                    blocks.append((start, t))
                    start = None
                elif code == "3" and start is not None and pause is None:
                    pause = t
                elif code == "4" and pause is not None:
                    pauses.append((pause, t))
                    pause = None
                else:
                    return unknown("打刻の順序・種類不明")
            if start is not None or pause is not None or not blocks:
                return unknown("出退勤・休憩の片方なし")
        for a, b in blocks:
            if b <= a or b - a > timedelta(hours=48):
                return unknown("勤務の長さ不正")
        for a, b in sorted(pauses):
            if b <= a or not any(s <= a < b <= e for s, e in blocks):
                return unknown("休憩の範囲不正")
            revised = []
            for s, e in blocks:
                if s <= a < b <= e:
                    revised.extend((x, y) for x, y in ((s, a), (b, e)) if x < y)
                else:
                    revised.append((s, e))
            blocks = revised
        if kind == "actual":
            difference = sum((b-a for a,b in blocks), timedelta()) - timedelta(minutes=total)
            if difference > timedelta() and isinstance(schedule, dict):
                # 打刻済みの休憩を引いた後の勤務に、同じ日の予定の休憩を重ねる。
                planned = schedule_breaks(schedule)
                located = []
                for pause in (planned if isinstance(planned, list) else []):
                    try:
                        a,b = at(pause["start"]),at(pause["end"])
                        if a < b:
                            located.append((a,b))
                    except (ValueError, TypeError, KeyError, OverflowError):
                        continue
                blocks = subtract_breaks(blocks,located)
                difference = sum((b-a for a,b in blocks),timedelta()) - timedelta(minutes=total)
            if difference < -timedelta(minutes=60):
                return unknown("実績分数との差が60分超")
            if difference > timedelta(minutes=60):
                blocks,source = subtract_estimated_breaks(blocks,difference)
                difference = sum((b-a for a,b in blocks),timedelta()) - timedelta(minutes=total)
                if reasons is not None:
                    reasons[ESTIMATED_REASONS[source]] += 1
            if not blocks:
                return unknown("休憩以外の勤務なし")
            if difference > timedelta():
                # まず最初の始まり、残りは後ろの終わりから縮める。休憩には広げない。
                a,b = blocks[0]
                cut = min(difference, b-a)
                blocks[0] = (a+cut,b)
                difference -= cut
                for i in range(len(blocks)-1, 0, -1):
                    a,b = blocks[i]
                    cut = min(difference,b-a)
                    blocks[i] = (a,b-cut)
                    difference -= cut
            elif difference < timedelta():
                a,b = blocks[-1]
                blocks[-1] = (a,b-difference)
            blocks = [(a,b) for a,b in blocks if a < b]
        return [{"start": a.isoformat(), "end": b.isoformat()} for a, b in blocks]
    except (ValueError, TypeError, KeyError, OverflowError):
        return unknown("時刻・打刻の形不明")


def join_records(works, events):
    """読めない打刻の影響をその日と、その日をまたぐ勤務だけにとどめる。"""
    by_day = {}
    for key, records in events.items():
        valid, bad = [], set()
        for record, ds in records:
            try:
                t = datetime.fromisoformat(record["time"])
                if t.tzinfo is None:
                    raise ValueError()
                valid.append((t, record))
            except (ValueError, TypeError, KeyError):
                bad.add(ds)
        groups, current = [], []
        for _, record in sorted(valid, key=lambda x: x[0]):
            code = str(record.get("code"))
            if code == "1":
                if current:
                    groups.append(current)
                current = [record]
            elif current:
                current.append(record)
                if code == "2":
                    groups.append(current)
                    current = []
            else:
                # その日の出勤がない打刻も、黙って捨てない。
                bad.add(record["time"][:10])
        if current:
            groups.append(current)
        for group in groups:
            ds = group[0]["time"][:10]
            end = group[-1]["time"][:10]
            if any(ds <= d <= end for d in bad):
                by_day[key, ds] = None
            elif by_day.get((key, ds), []) is not None:
                by_day.setdefault((key, ds), []).extend(group)
        for ds in bad:
            by_day[key, ds] = None
    for work in works:
        # 空の打刻欄があっても、別に読んだ打刻を使う。
        if not work.get("timeRecord"):
            work["timeRecord"] = by_day.get((work["employeeKey"], work["date"]), [])


def read_month(client, ym, employees, divisions, today, division="2000"):
    """許された5つの道だけを読む。読めない時間は別に印を残す。"""
    from kintai import fetch, report, rest
    monthly = client.get(f"/monthly-workings/{ym}")
    cost = client.get(f"/monthly-workings/cost/{ym}")
    if not isinstance(monthly, list) or not isinstance(cost, list) or not all(isinstance(x, dict) for x in monthly + cost):
        raise ValueError("月報の形")
    keys = [x.get("employeeKey") for x in monthly]
    if any(not isinstance(k, str) or not k for k in keys) or len(keys) != len(set(keys)):
        raise ValueError("月報の番号")
    persons, period = report.build_month(employees, monthly, cost, [], [])
    if not period["start_date"] or not period["end_date"]:
        raise ValueError("月報の期間")
    start, end = period["start_date"], period["end_date"]
    date.fromisoformat(start)
    date.fromisoformat(end)
    if end < start:
        raise ValueError("月報の期間")
    daily = client.get("/daily-workings", {"start": start, "end": end})
    schedules = client.get("/daily-schedules", {"start": start, "end": end})
    # 日付をまたぐ打刻を結ぶため、翌日まで読む。GET以外は使わない。
    punches = client.get("/daily-workings/timerecord", {"start": start, "end": (date.fromisoformat(end)+timedelta(days=1)).isoformat()})
    if not isinstance(punches, list):
        raise ValueError("打刻の形")
    events = {}
    for outer in punches:
        if not isinstance(outer, dict) or not isinstance(outer.get("dailyWorkings"), list):
            raise ValueError("打刻の形")
        for person in outer["dailyWorkings"]:
            if not isinstance(person, dict) or not isinstance(person.get("timeRecord"), list):
                raise ValueError("打刻の形")
            for record in person["timeRecord"]:
                if not isinstance(record, dict):
                    raise ValueError("打刻の形")
                events.setdefault(person.get("employeeKey"), []).append((record, outer.get("date", "")))
    bad = {"plan": set(), "actual": set()}
    for response, inner, kind in ((daily, "dailyWorkings", "actual"), (schedules, "dailySchedules", "plan")):
        # まず構造だけを確かめる。値の不明は0とせず後で戻す。
        if not isinstance(response, list):
            raise ValueError("日ごとの形")
        for outer in response:
            if not isinstance(outer, dict):
                raise ValueError("日ごとの形")
            items = outer.get(inner, []) if "employeeKey" not in outer else [outer]
            if not isinstance(items, list):
                raise ValueError("日ごとの形")
            for item in items:
                if not isinstance(item, dict):
                    raise ValueError("日ごとの形")
                key = (item.get("employeeKey"), item.get("date") or outer.get("date"))
                # 既存の分数計算の部品にも、優先した休憩時刻を渡す。
                if kind == "plan" and item.get("startEndBreakSchedule") is not None:
                    item["breakSchedule"] = item["startEndBreakSchedule"]
                if kind == "actual" and number(item.get("totalWork")) is None:
                    bad[kind].add(key)
                    item["totalWork"] = 0
                for f in ("clockInSchedule", "clockOutSchedule"):
                    if item.get(f) not in (None, "") and report._parse_time(item[f]) is None:
                        bad["plan"].add(key)
                        item[f] = None
        if not fetch._daily_shape_ok(response, inner) or not fetch._daily_rows_ok(response, inner, start, end):
            raise ValueError("日ごとの確かめ")
    plans = report.flatten_days(schedules)
    works = report.flatten_days(daily)
    join_records(works, events)
    seen = set()
    for p in plans:
        k = (p["employeeKey"], p["date"])
        if k in seen:
            raise ValueError("予定の重なり")
        seen.add(k)
        s, e = report._parse_time(p.get("clockInSchedule")), report._parse_time(p.get("clockOutSchedule"))
        if bool(s) != bool(e) or (s and e and e <= s):
            bad["plan"].add(k)
        b = schedule_breaks(p)
        if b is not None and not isinstance(b, list) and number(b) is None:
            bad["plan"].add(k)
    persons, period = report.build_month(employees, monthly, cost, daily, schedules)
    found = {p["employee_key"] for p in persons}
    all_keys = set(keys) | {p["employeeKey"] for p in works + plans}
    # 月報にいない人、月報で活動が0の人も、名前と雇用区分を失わない。
    for k in sorted(all_keys - found):
        source = next((r for r in monthly if r["employeeKey"] == k), {})
        ps, _ = report.build_month(employees, [{**source, "employeeKey": k, "workingdayCount": 1}], cost, [], [])
        p = ps[0]
        p["working_days"] = report._num(report._first(source, "workingdayCount", "workingDayCount", "workingCount"))
        persons.append(p)
    days = report.build_days(persons, daily, schedules, today)
    by = {(d["employee_key"], d["date"]): d for d in days}
    # 0時間の行や読めない予定も消さず、所属を月報から補わない。
    for item in works + plans:
        k = (item["employeeKey"], item["date"])
        if k not in by:
            by[k] = dict(employee_key=k[0], date=k[1], scheduled_minutes=0, actual_minutes=0,
                         sched_in=None, sched_out=None, diff_minutes=None, flag="", has_row=0)
    plan_by = {(r["employeeKey"], r["date"]): r for r in plans}
    work_by = {(r["employeeKey"], r["date"]): r for r in works}
    for k, d in by.items():
        plan, actual = plan_by.get(k), work_by.get(k)
        # 予定の行がない日は休み。行があるのに所属が空なら不明のまま。
        d["plan_division"] = str(plan.get("workPlaceDivisionCode") or UNKNOWN_DIV) if plan else NO_WORK_DIV
        d["scheduled_minutes"] = report.scheduled_minutes(plan) if plan else 0
        d["sched_in"] = report._hhmm(plan.get("clockInSchedule")) if plan else None
        d["sched_out"] = report._hhmm(plan.get("clockOutSchedule")) if plan else None
        if k in bad["plan"] and plan:
            d["scheduled_minutes"] = None
        if actual:
            d["actual_division"] = str(actual.get("workPlaceDivisionCode") or UNKNOWN_DIV)
            if k in bad["actual"]:
                d["actual_minutes"] = None
            elif number(actual.get("totalWork")) == 0 and not actual.get("workPlaceDivisionCode"):
                # 実績0分は、所属が空でも勤務なしと分かる。
                d["actual_division"], d["actual_minutes"] = NO_WORK_DIV, 0
        elif d["plan_division"] == division and (d["scheduled_minutes"] is None or d["scheduled_minutes"] > 0):
            # 対象の事業所の予定があるのに実績がない。過去の日は記録の不足。
            d["actual_division"] = UNKNOWN_DIV if not today or k[1] < today else division
            d["actual_minutes"] = None
        else:
            d["actual_division"], d["actual_minutes"] = NO_WORK_DIV, 0
        actual_zero = (d["actual_minutes"] == 0 or
                       (actual is not None and k not in bad["actual"] and number(actual.get("totalWork")) == 0))
        if d["scheduled_minutes"] == 0 and actual_zero:
            d["actual_minutes"] = 0
            # 両方0分なら、所属が付いているだけで「他」にしない。
            for field in ("plan_division", "actual_division"):
                if d[field] != UNKNOWN_DIV:
                    d[field] = NO_WORK_DIV
    invalid_month = set()
    for r in monthly:
        if any(f in r and number(r[f]) is None for f in ("assigned", "unassigned", "workingdayCount", "workingDayCount", "workingCount")):
            invalid_month.add(r["employeeKey"])
    blocks, block_reasons = {}, {}
    for kind, rows in (("plan", plan_by), ("actual", work_by)):
        blocks[kind], block_reasons[kind] = {}, {}
        for key, value in rows.items():
            reasons = Counter()
            blocks[kind][key] = work_blocks(value, kind, reasons, schedule=plan_by.get(key) if kind == "actual" else None)
            block_reasons[kind][key] = next(iter(reasons), None)
    return dict(persons=persons, period=period, days=list(by.values()), monthly_keys=set(keys),
                uniform=rest.period_uniform(monthly), bad=bad, invalid_month=invalid_month,
                blocks=blocks, block_reasons=block_reasons,
                sources={kind: {k: {"error": bool(v.get("isError")) if kind == "actual" else False}
                                for k,v in rows.items()}
                         for kind,rows in (("plan",plan_by),("actual",work_by))})




def outside_employment(employee, start, end):
    """両方の日付を確かめられたときだけ、対象期間の外と決める。"""
    from kintai.teichaku import parse_day
    hired = parse_day(employee.get("hiredDate"))
    raw_resigned = employee.get("resignationDate")
    resigned = parse_day(raw_resigned)
    if hired is None or (raw_resigned not in (None, "") and resigned is None):
        return False
    if resigned is not None and resigned < hired:
        return False
    return hired > end or (resigned is not None and resigned < start)


def build(client, division, months, now, roles, diagnostics=None):
    from kintai import config, haichi, kinmu, rest, store
    if not re.fullmatch(r"\d+", division) or not months or len(set(months)) != len(months):
        raise ValueError("引数")
    for ym in months:
        date.fromisoformat(ym + "-01")
        if not re.fullmatch(r"\d{4}-\d{2}", ym):
            raise ValueError("月")
    divisions = client.get("/divisions")
    employees = client.get("/employees", {"includeResigner": "true", "additionalFields": "hiredDate,resignationDate"})
    if not isinstance(divisions, list) or not isinstance(employees, list):
        raise ValueError("名簿の形")
    employee_by_key = {str(e["key"]): e for e in employees if isinstance(e, dict) and e.get("key") is not None}
    at = now.isoformat(timespec="seconds")
    got = {ym: read_month(client, ym, employees, divisions, now.date().isoformat(), division) for ym in months}
    # 締め日が月末でないときは、1〜28日を受け持つ隣の月も読む。
    for ym in months:
        dates = [f"{ym}-{i:02d}" for i in range(1, 29)]
        if any(not any(v["period"]["start_date"] <= d <= v["period"]["end_date"] for v in got.values()) for d in dates):
            for adjacent in (config.ym_add(ym, -1), config.ym_add(ym, 1)):
                if adjacent not in got:
                    got[adjacent] = read_month(client, adjacent, employees, divisions, now.date().isoformat(), division)
    with contextlib.closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript(store.SCHEMA)
        conn.execute("ALTER TABLE person_day ADD COLUMN plan_division TEXT")
        conn.execute("ALTER TABLE person_day ADD COLUMN actual_division TEXT")
        for ym, v in got.items():
            store.save_month(conn, ym, v["persons"], [], v["period"], at, "kot")
            store.save_days(conn, ym, v["days"])
            # アプリ 0.38.1 から、予定の数え方の印の無い月は判定に使わない。ここで読んだ月は新しい数え方なので印を付ける。
            if importlib.util.find_spec("kintai.sched_calc"):
                from kintai import sched_calc
                sched_calc.mark(conn, ym)
        # 最も古い月を基準にしても、読んだ印を捨てない。
        for key, marks in ((rest.PERIOD_META, {m: v["uniform"] for m, v in got.items()}),
                           (kinmu.DAILY_META, {m: 1 for m in got})):
            store.set_meta(conn, key, rest.merge_period_marks(None, marks, min(got), at))
        result = {"made_at": at, "division": division, "months": []}
        for ym in months:
            # 月ごとに基準を選ぶので、今から5か月以上前でも切られない。
            supplying = {m for m, v in got.items() if v["period"]["start_date"] <= ym + "-28" and v["period"]["end_date"] >= ym + "-01"}
            candidates = {p["employee_key"] for m in supplying | {ym} for p in got[m]["persons"] if p["division_code"] == division}
            candidates |= {d["employee_key"] for m in supplying for d in got[m]["days"] if ym + "-01" <= d["date"] <= ym + "-28" and division in (d["plan_division"], d["actual_division"])}
            # 0分や他事業所の行も含め、1〜28日に行が1つでもある人は外さない。
            keys_with_days = {d["employee_key"] for m in supplying for d in got[m]["days"]
                              if ym + "-01" <= d["date"] <= ym + "-28"}
            excluded = {key for key in candidates if key not in keys_with_days and
                        outside_employment(employee_by_key.get(key, {}),
                                           date.fromisoformat(ym + "-01"), date.fromisoformat(ym + "-28"))}
            candidates -= excluded
            # 両方の表に同じ候補を出す。日ごとの所属は別に確かめる。
            original = list(conn.execute("SELECT ym, employee_key, division_code FROM person_month"))
            for r in original:
                if r["employee_key"] in candidates:
                    conn.execute("UPDATE person_month SET division_code=? WHERE ym=? AND employee_key=?", (division, r["ym"], r["employee_key"]))
            tables = {}
            by = rest.rows_by_date(conn, list(candidates), ym) or {}
            for kind in ("plan", "actual"):
                t = kinmu.table(conn, ym, division, ym, kind, now, manager=False)
                t["rows"] = [r for r in t["rows"] if r["key"] in candidates]
                t["days"] = [{"date": d.isoformat(), "weekday": w} for d, w in t["days"]]
                t["notes"] = ["職種と勤務形態は要確認"]
                full, part, unknown_fte = 0, 0, 0
                for r in t["rows"]:
                    key = r["key"]
                    raw = {d["date"]: d for d in by.get(key, [])}
                    flags = []
                    missing_month = any(key not in got[m]["monthly_keys"] for m in supplying if any(d["ym"] == m for d in raw.values()))
                    if key not in got[ym]["monthly_keys"]:
                        missing_month = True
                    if missing_month:
                        flags.append("月報にいない（要確認）")
                    field = "plan_division" if kind == "plan" else "actual_division"
                    for i, d in enumerate(t["days"]):
                        item = raw.get(d["date"])
                        if item and item.get(field) == NO_WORK_DIV:
                            r["minutes"][i], r["other"][i] = 0, False
                        if item and (item["plan_division"] == NO_WORK_DIV or item["scheduled_minutes"] == 0):
                            r["night"][i] = False
                        if item and item.get(field) == UNKNOWN_DIV:
                            r["minutes"][i], r["other"][i] = None, False
                            flags.append("所属が分からない")
                        if item and (key, d["date"]) in got[item["ym"]]["bad"][kind] and item.get(field) == division:
                            r["minutes"][i] = None
                            flags.append("時間が読めない")
                    missing_days = not any(ym + "-01" <= d <= ym + "-28" for d in raw)
                    if missing_days:
                        r["minutes"] = [None] * 28
                        flags.append("日ごとの行がない")
                    invalid_month = any(key in got[m]["invalid_month"] for m in supplying)
                    if invalid_month:
                        flags.append("月報の値が読めない")
                    r["missing_days"] = missing_days
                    r["partial"] = any(x is None for x in r["minutes"])
                    extra_bad = bool(flags)
                    r["data_ok"] = r["data_ok"] and not extra_bad
                    r["unknown"] = r["unknown"] or extra_bad or r["partial"]
                    r["fte_known"] = r["fte_known"] and not extra_bad
                    r["hours"] = ["他" if o else None if x is None else x / 60 for x, o in zip(r["minutes"], r["other"])]
                    if r["unknown"]:
                        r["total"] = r["weekly"] = None
                        flags.append("判定できない")
                    if not r["fte_known"]:
                        r["fte"] = None
                        unknown_fte += 1
                    elif r["fulltime"] and r["fte"]:
                        full += 1
                    elif not r["fulltime"]:
                        part += min(sum(x or 0 for x in r["minutes"]), kinmu.PART_CAP_MINUTES)
                    role = roles.get(ym, {})
                    rr = [(x[1], x[2]) for x in role.get("rows", []) if x[0] == key]
                    r["roles"] = [{"role": a, "weekly_minutes": b} for a, b in rr]
                    r["role"] = "・".join("職員でない" if a == haichi.NON_STAFF else "" if a == haichi.UNKNOWN else a for a, _ in rr)
                    r["role_month"] = ym if rr else None
                    r["role_copied_at"] = role.get("copied_at") if rr else None
                    valid_roles = rr and all(a not in (haichi.UNKNOWN, haichi.NON_STAFF) for a, _ in rr)
                    r["work_style"] = ("B" if len(rr) > 1 else "A") if r["fulltime"] else ("D" if len(rr) > 1 else "C")
                    if not valid_roles or not r["type_name"]:
                        r["work_style"] = ""
                    r["review"] = "要確認"
                    r["flags"] = sorted(set(flags + ["職種・勤務形態は要確認"]))
                    p = next(p for m in [ym] + sorted(supplying - {ym}) for p in got[m]["persons"] if p["employee_key"] == key)
                    r["code"] = p["code"]
                    r["work_blocks"] = []
                    r["unknown_reasons"] = []
                    r["day_has_row"] = []
                    r["break_estimated"] = []
                    r["break_estimated_from"] = []
                    r["day_divisions"] = []
                    for i, day in enumerate(t["days"]):
                        item = raw.get(day["date"])
                        dv = item.get(field) if item else UNKNOWN_DIV
                        r["day_divisions"].append(dict(code=dv, name=next(
                            (str(x.get("name") or "") for x in divisions if str(x.get("code")) == dv), "")))
                        blocks = got[item["ym"]]["blocks"][kind].get((key, day["date"])) if item else None
                        raw_blocks = blocks
                        if r["hours"][i] == 0:
                            blocks = []
                        elif r["hours"][i] is None:
                            blocks = None
                        source = got[item["ym"]]["sources"][kind].get((key,day["date"])) if item else None
                        r["day_has_row"].append(source is not None)
                        causes = []
                        if source is None:
                            if blocks is None or r["hours"][i] is None:
                                causes.append("norow")
                        else:
                            if source["error"]:
                                causes.append("error")
                            if dv == UNKNOWN_DIV:
                                causes.append("division")
                            if (key,day["date"]) in got[item["ym"]]["bad"][kind] or raw_blocks is None and not source["error"]:
                                causes.append("unreadable")
                            if r["hours"][i] is None and not causes:
                                causes.append("unreadable")
                        r["unknown_reasons"].append(sorted(set(causes)))
                        r["work_blocks"].append(blocks)
                        block_reason = got[item["ym"]]["block_reasons"][kind].get((key, day["date"])) if item else None
                        estimated = blocks is not None and block_reason in ESTIMATED_REASONS.values()
                        r["break_estimated"].append(estimated)
                        r["break_estimated_from"].append(next((key for key,value in ESTIMATED_REASONS.items() if estimated and block_reason == value), None))
                        if diagnostics is not None and estimated:
                            diagnostics["実績_" + block_reason] += 1
                        if diagnostics is not None and blocks is None:
                            reason = got[item["ym"]]["block_reasons"][kind].get((key, day["date"])) if item else "行なし"
                            if item and (key, day["date"]) in got[item["ym"]]["bad"][kind]:
                                reason = "実績分数不明" if kind == "actual" else "予定の時刻不明"
                            diagnostics[("予定" if kind == "plan" else "実績") + "_" + (reason or "所属・時間不明")] += 1
                    # 日付をまたぐ重なりも、両方の日の理由に残す。既存の時間は変えない。
                    occupied = []
                    for i,blocks in enumerate(r["work_blocks"]):
                        for block in blocks or []:
                            a,b = (datetime.fromisoformat(block[k]) for k in ("start","end"))
                            for old_a,old_b,old_i in occupied:
                                if a < old_b and old_a < b:
                                    for day_index in (old_i,i):
                                        r["unknown_reasons"][day_index] = sorted(set(r["unknown_reasons"][day_index]+["overlap"]))
                            occupied.append((a,b,i))
                    r["no_daily_rows"] = not any(r["day_has_row"])
                    if r["no_daily_rows"]:
                        r["unknown_reasons"] = [["norow"] for _ in range(28)]
                t["night"] = []
                for d in t["days"]:
                    n, uncertain = 0, False
                    for key in candidates:
                        item = next((r for r in by.get(key, []) if r["date"] == d["date"]), None)
                        if not item or item["plan_division"] == NO_WORK_DIV or item["scheduled_minutes"] == 0:
                            continue
                        if item["plan_division"] != division:
                            if item["plan_division"] == UNKNOWN_DIV:
                                uncertain = True
                            continue
                        if not item["sched_in"] or not item["sched_out"]:
                            uncertain |= item["scheduled_minutes"] != 0
                            continue
                        if rest.is_night(item["sched_in"], item["sched_out"]):
                            if kind == "plan":
                                n += 1
                            elif item["actual_division"] == division and item["actual_minutes"] is not None and item["actual_minutes"] > 0 and item["date"] < now.date().isoformat():
                                n += 1
                            elif item["actual_division"] == UNKNOWN_DIV or (item["actual_division"] == division and item["actual_minutes"] is None):
                                uncertain = True
                    t["night"].append(None if uncertain else n)
                t["fte_unknown"] = unknown_fte
                t["fte_total"] = None if unknown_fte or not t["month_ok"] else kinmu.fte_sum(full, part)
                t["partial"] = any(r["partial"] for r in t["rows"])
                tables[kind] = t
            for m, k, dv in original:
                conn.execute("UPDATE person_month SET division_code=? WHERE ym=? AND employee_key=?", (dv, m, k))
            result["months"].append(dict(ym=ym, period=[got[ym]["period"]["start_date"], got[ym]["period"]["end_date"]], kinds=tables,
                                                 notes=[f"入社前・退職後で外した人：{len(excluded)}人"] + ([SEPTEMBER] if ym == "2026-09" else [])))
        return result


def main(argv=None, client=None, roles_reader=None, now=None):
    """全部できてからJSONを1回だけ出す。失敗の中身は出さない。"""
    output = sys.stdout
    previous = logging.root.manager.disable
    try:
        with contextlib.redirect_stdout(QuietSink()), contextlib.redirect_stderr(QuietSink()):
            logging.disable(logging.CRITICAL)
            from kintai import config
            from kintai.kot import KotClient
            args = list(sys.argv[1:] if argv is None else argv)
            show_diagnostics = "--diagnostics" in args
            args = [a for a in args if a != "--diagnostics"]
            diagnostics = Counter() if show_diagnostics else None
            if len(args) < 2:
                raise ValueError("引数")
            division, months = args[0], args[1:]
            if client is None:
                client = KotClient(config.read_cred("kot_token"))
            now = now or config.now_jst()
            roles = (roles_reader or role_snapshot)(months)
            result = build(client, division, months, now, roles, diagnostics)
            encoded = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n"
        if diagnostics is not None:
            for reason, count in sorted(diagnostics.items()):
                sys.stderr.write(f"種類：{reason} 件数：{count}\n")
        output.write(encoded)
        output.flush()
        return 0
    except BaseException:
        sys.stderr.write("種類：読み出し失敗 件数：1\n")
        return 1
    finally:
        logging.disable(previous)


if __name__ == "__main__":
    sys.exit(main())
