"""支払済みの月の記録なしだけを0にする。元のJSONは変えない。"""
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime
import math
import re

CODES = {"norow", "error", "unreadable", "division", "overlap", "unknown"}
LABELS = {"error": "打刻エラー", "unreadable": "時間が読めない", "division": "所属が分からない",
          "overlap": "勤務の重なり", "unknown": "理由の印がないため要確認"}


def policy_settings(config):
    if config is None:
        config = {}
    if not isinstance(config, dict):
        raise ValueError("設定の形が違います")
    def month(value):
        if not isinstance(value,str) or not re.fullmatch(r"\d{4}-\d{2}",value):
            raise ValueError("支払済みの月の設定を確かめてください")
        date.fromisoformat(value+"-01")
        return value
    paid = month(config["paid_through"]) if "paid_through" in config else None
    keep = config.get("keep_unknown_months",[])
    if not isinstance(keep,list):
        raise ValueError("不明を残す月の設定を確かめてください")
    return paid, {month(v) for v in keep}


def day_reasons(row, require_new=False):
    """理由のない古いJSONは、記録なしと推測しない。"""
    reasons = row.get("unknown_reasons")
    if reasons is None:
        if require_new:
            raise ValueError("不明の理由がある新しいJSONを使ってください")
        reasons = [[] for _ in range(28)]
    if (not isinstance(reasons,list) or len(reasons)!=28
            or any(not isinstance(day,list) or any(not isinstance(c,str) or c not in CODES for c in day) for day in reasons)):
        raise ValueError("不明の理由の形が違います")
    reasons = [set(day) for day in reasons]
    presence = row.get("day_has_row")
    if presence is not None and (not isinstance(presence,list) or len(presence)!=28 or any(type(v) is not bool for v in presence)):
        raise ValueError("日ごとの記録の印の形が違います")
    blocks = row.get("work_blocks")
    if blocks is not None and (not isinstance(blocks,list) or len(blocks)!=28):
        raise ValueError("勤務の時刻の形が違います")
    occupied = []
    for i in range(28):
        if row["hours"][i] is None or blocks is not None and blocks[i] is None:
            if not reasons[i]:
                reasons[i].add("unknown")
        if blocks is None or blocks[i] is None:
            continue
        if not isinstance(blocks[i],list):
            raise ValueError("勤務の時刻の形が違います")
        for block in blocks[i]:
            try:
                a,b = (datetime.fromisoformat(block[k]) for k in ("start","end"))
                if a.tzinfo is None or b.tzinfo is None or b<=a:
                    raise ValueError()
            except (ValueError,TypeError,KeyError):
                reasons[i].add("unreadable")
                continue
            for old_a,old_b,old_i in occupied:
                if a<old_b and old_a<b:
                    reasons[old_i].add("overlap")
                    reasons[i].add("overlap")
            occupied.append((a,b,i))
    return [sorted(v) for v in reasons]


def summary(row, table, converted, changed):
    if not changed:
        return
    row["partial"] = any(v is None for v in row["hours"])
    unresolved = row["partial"] or any(row["unknown_reasons"])
    # 日ごとの記録なしと別に残る、月報の不備や多すぎる値は消さない。
    independent = row.get("over",False) or any(flag in row.get("flags",[]) for flag in ("月報にいない（要確認）","月報の値が読めない")) or not table["month_ok"]
    if not converted:
        independent |= row["unknown"]
    row["unknown"] = unresolved or independent
    row["data_ok"] = not row["unknown"]
    row["fte_known"] = not row["unknown"]
    if row["unknown"]:
        row["total"] = row["weekly"] = row["fte"] = None
    else:
        total = sum(v for v in row["hours"] if type(v) in (int,float))
        row["total"], row["weekly"] = total,total/4
        row["fte"] = (1 if total>0 else 0) if row["fulltime"] else min(1,math.floor(total/160*10+1e-9)/10)
        row["flags"] = [v for v in row["flags"] if v not in ("判定できない","日ごとの行がない")]
        row["missing_days"] = False


def prepare_table(table, ym, config=None):
    paid, keep = policy_settings(config)
    t = deepcopy(table)
    notes = list(t.get("policy_notes",[]))
    count, people = 0,0
    changed_table = False
    for row in t["rows"]:
        reasons = day_reasons(row, require_new=paid is not None)
        presence = row.get("day_has_row")
        converted = []
        changed = False
        original_all_missing = all(day == ["norow"] for day in reasons)
        for i,causes in enumerate(reasons):
            if (paid is not None and ym<=paid and ym not in keep and causes==["norow"]
                    and (presence is None or not presence[i])):
                converted.append(i+1)
                reasons[i] = []
                row["hours"][i] = 0
                for key,value in (("minutes",0),("other",False),("night",False),("work_blocks",[]),
                                  ("break_estimated",False),("break_estimated_from",None)):
                    if key in row:
                        row[key][i] = deepcopy(value)
                if "day_divisions" in row:
                    row["day_divisions"][i] = dict(code="__勤務なし__",name="")
                changed = True
            elif causes:
                if row["hours"][i] != "他":
                    changed |= row["hours"][i] is not None
                    row["hours"][i] = None
                if "minutes" in row:
                    row["minutes"][i] = None
                if "work_blocks" in row:
                    row["work_blocks"][i] = None
        row["unknown_reasons"] = reasons
        overlap = [str(i+1) for i,causes in enumerate(reasons) if "overlap" in causes]
        if overlap:
            note = f"{row['name']}：勤務時刻の重なり。?の日 {','.join(overlap)}日（時間は当てていません）"
            if note not in notes:
                notes.append(note)
        if converted:
            count += len(converted)
            people += 1
            row["paid_zero_days"] = converted
        if original_all_missing and len(converted)==28:
            row["suppressed_no_rows"] = True
            row.update(unknown=False,partial=False,missing_days=False,data_ok=True,fte_known=True,total=0,weekly=0,fte=0)
            row["flags"] = [v for v in row["flags"] if v not in ("判定できない","日ごとの行がない")]
            notes.append(f"{row['name']}：この月は記録なし（0時間）")
        else:
            summary(row,t,converted,changed)
        changed_table |= changed
    if count:
        notes.insert(0,f"給料を払い終わった月なので、記録の無い日は0時間にしました（{people}人・{count}日）")
    if changed_table:
        t["partial"] = any(row["partial"] for row in t["rows"])
        t["fte_unknown"] = sum(not row["fte_known"] for row in t["rows"])
        if t["fte_unknown"] or not t["month_ok"]:
            t["fte_total"] = None
        else:
            full = sum(row["fte"] for row in t["rows"] if row["fulltime"])
            part = sum(min(sum(v for v in row["hours"] if type(v) in (int,float)),160) for row in t["rows"] if not row["fulltime"])
            t["fte_total"] = math.floor((full+part/160)*10+1e-9)/10
        t["night"] = []
        for i in range(28):
            uncertain, total = False,0
            for row in t["rows"]:
                value = row["hours"][i]
                if value in (0,"他"):
                    continue
                night = row.get("night",[None]*28)[i]
                if value is None:
                    uncertain |= night is not False
                elif night is None:
                    uncertain = True
                elif night:
                    total += 1
            t["night"].append(None if uncertain else total)
    t["policy_notes"] = notes
    return t


def prepare(data, config=None):
    result = deepcopy(data)
    policy_settings(config)
    for month in result["months"]:
        for kind in ("plan","actual"):
            month["kinds"][kind] = prepare_table(month["kinds"][kind],month["ym"],config)
    return result


def reason_label(code, kind, ym, keep):
    if code=="norow":
        if ym in keep:
            return "記録なし（KOTの外の夜勤の月）"
        return "予定が無い" if kind=="plan" else "記録なし"
    return LABELS[code]


def contact(codes,kind,ym,keep):
    targets = []
    for code in codes:
        target = "管理者〈シフト〉" if code=="overlap" or code=="norow" and kind=="plan" and ym not in keep else "本部〈給料・KOT〉"
        if target not in targets:
            targets.append(target)
    return "／".join(targets)
