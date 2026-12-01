"""別添1のひな形の写しに、1〜28日の下書きを入れる。"""
from __future__ import annotations

import argparse
from copy import copy
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_DOWN, ROUND_CEILING
import json
import math
import os
import re
from pathlib import Path
import sys
import tempfile
import unicodedata

SHEET = "別添１（人員配置体制確認表）"
ROLES = {"管理者": [37], "サービス管理責任者": list(range(38, 43)),
         "世話人": list(range(43, 51)), "生活支援員": list(range(51, 58)),
         "加配する特定従業者": list(range(65, 80))}
TYPES = {"包括型": 5, "外部サービス利用型": 6, "日中サービス支援型": 7}


class DraftError(ValueError):
    """入力の値を含めない、画面に出せる文。"""


def norm(value):
    return "".join(unicodedata.normalize("NFKC", value).split())


def settings(config):
    try:
        c = dict(config)
        for field in ("manager", "sabikan"):
            if not isinstance(c[field], str) or not norm(c[field]):
                raise ValueError()
            c[field] = norm(c[field])
        for field in ("nurses", "exclude"):
            if not isinstance(c[field], list) or not all(isinstance(v, str) and norm(v) for v in c[field]):
                raise ValueError()
            c[field] = [norm(v) for v in c[field]]
        names = [c["manager"], c["sabikan"]] + c["nurses"] + c["exclude"]
        if len(set(names)) != len(names) or c["service_type"] not in TYPES:
            raise ValueError()
        def num(v):
            if type(v) not in (int, float) or not math.isfinite(v) or v < 0:
                raise ValueError()
            return Decimal(str(v))
        c["users"] = {f"kubun{i}": num(c["users"][f"kubun{i}"]) for i in range(1, 7)}
        c["full_hours"] = num(c["full_hours"])
        if c["full_hours"] <= 0:
            raise ValueError()
        return c
    except (KeyError, TypeError, ValueError):
        raise DraftError("設定の形を確かめてください。役割の名前は重ねず、人数と週の時間は数で入れてください") from None


def requirements(c):
    u = c["users"]
    def down(x):
        return x.quantize(Decimal("0.1"), rounding=ROUND_DOWN)
    sewa = down(sum(u.values()) / (5 if c["service_type"] == "日中サービス支援型" else 6))
    life = sum(down(u[f"kubun{i}"] / Decimal(d)) for i, d in ((3, "9"), (4, "6"), (5, "4"), (6, "2.5")))
    if c["service_type"] == "外部サービス利用型":
        life = Decimal(0)
    return {"世話人": sewa*c["full_hours"]*4, "生活支援員": life*c["full_hours"]*4}


def daytime(blocks, ds):
    """休憩を除いたかたまりから5〜22時だけを取り、30分未満の端は足さない。"""
    if blocks is None:
        return None, False
    pieces = []
    lost = False
    for block in blocks:
        a, b = (datetime.fromisoformat(block[k]) for k in ("start", "end"))
        if (a.utcoffset() != timedelta(hours=9) or b.utcoffset() != timedelta(hours=9)
                or a.date().isoformat() != ds and not (ds < a.date().isoformat() <= (datetime.fromisoformat(ds)+timedelta(days=1)).date().isoformat())
                or b <= a or b-a > timedelta(hours=48)):
            raise DraftError("勤務の時刻の形が違います")
        day = a.replace(hour=0, minute=0, second=0, microsecond=0)
        while day < b:
            s, e = max(a, day+timedelta(hours=5)), min(b, day+timedelta(hours=22))
            if s < e:
                units = int((e-s).total_seconds() // 1800)
                lost |= (e-s).total_seconds() % 1800 != 0
                if units:
                    pieces.append([s, s+timedelta(minutes=30*units)])
            day += timedelta(days=1)
    return pieces, lost


def allocate(table, config):
    try:
        from mac.unknown_policy import prepare_table
    except ModuleNotFoundError:
        from unknown_policy import prepare_table
    table = prepare_table(table,table["days"][0]["date"][:7],config)
    c = settings(config)
    rows = table["rows"]
    names = [norm(r["name"]) for r in rows]
    if len(set(names)) != len(names):
        raise DraftError("空白をそろえると同じ名前の人がいます。名前の設定を確かめてください")
    if any(n not in names for n in [c["manager"], c["sabikan"]] + c["nurses"] + c["exclude"]):
        raise DraftError("設定の名前が月のJSONに見つかりません。名前の設定を確かめてください")
    people = {}
    unknown, notes = {}, ["下書き。1〜28日。22〜翌5時は数えません。"] + table.get("policy_notes",[])
    assignments = defaultdict(lambda: defaultdict(lambda: [0]*28))
    for r in rows:
        n = norm(r["name"])
        if len(r.get("work_blocks", [])) != 28 or len(r.get("day_divisions", [])) != 28:
            raise DraftError("勤務の時刻がある新しいJSONを使ってください")
        estimated = r.get("break_estimated", [False]*28)
        if not isinstance(estimated, list) or len(estimated) != 28 or any(type(v) is not bool for v in estimated):
            raise DraftError("休憩の印の形が違います。新しいJSONを確かめてください")
        sources = r.get("break_estimated_from", [None]*28)
        if (not isinstance(sources, list) or len(sources) != 28
                or any(v not in (None,"night","day") for v in sources)
                or "break_estimated_from" in r and any(bool(s) != v for s,v in zip(sources,estimated))):
            raise DraftError("休憩の印の形が違います。新しいJSONを確かめてください")
        for source,label in (("night","（夜中から）"),("day","（日中から）"),(None,"")):
            days = [str(i+1) for i,(mark,where) in enumerate(zip(estimated,sources)) if mark and where == source]
            if days:
                notes.append(f"{r['name']}：休憩の場所を推し量った日{label} {','.join(days)}日")
        pools, bad, lost = [], set(), []
        # 丸める前・夜間を除く前の時刻で重なりを調べ、両方の日を不明にする。
        intervals, overlap = [], set()
        for i, blocks in enumerate(r["work_blocks"]):
            segments, remainder = daytime(blocks, table["days"][i]["date"])
            if blocks is not None:
                for block in blocks:
                    a,b = (datetime.fromisoformat(block[k]) for k in ("start", "end"))
                    for old_a,old_b,old_i in intervals:
                        if a < old_b and old_a < b:
                            overlap.update((i+1,old_i+1))
                    intervals.append((a,b,i))
            if segments is None or r["hours"][i] is None:
                bad.add(i+1)
                segments = []
            if r["hours"][i] == "他":
                segments = []
            if remainder:
                lost.append(i+1)
            pools.append(segments)
        bad.update(overlap)
        for day in bad:
            pools[day-1] = []
        if overlap:
            notes.append(f"{r['name']}：勤務時刻の重なり。?の日 {','.join(map(str, sorted(overlap)))}日（時間は当てていません）")
        people[n] = {"row": r, "pool": pools}
        unknown[n] = sorted(bad)
        if lost:
            notes.append(f"{r['name']}：30分未満の端は数えていません（{','.join(map(str, lost))}日）")
    need = requirements(c)
    # 30分単位で必要時間に届くまで当てる。端数を切り捨てて不足を隠さない。
    remaining = {role: int((v*2).to_integral_value(rounding=ROUND_CEILING)) for role,v in need.items()}
    audit = []
    def available(n):
        return sum(int((e-s).total_seconds()//1800) for day in people[n]["pool"] for s,e in day)
    def take(n, role, limit):
        for i, day in enumerate(people[n]["pool"]):
            while day and limit:
                s,e = day[0]
                count = min(limit, int((e-s).total_seconds()//1800))
                end = s+timedelta(minutes=count*30)
                audit.append((n, role, i+1, s, end))
                assignments[role][n][i] += count/2
                limit -= count
                if end == e:
                    day.pop(0)
                else:
                    day[0][0] = end
        return limit
    regular = [n for n in people if n not in [c["manager"], c["sabikan"]]+c["nurses"]+c["exclude"]]
    for role in ("世話人", "生活支援員"):
        for n in sorted(regular, key=lambda n: (-available(n), n)):
            if remaining[role]:
                remaining[role] = take(n, role, remaining[role])
    for role in ("世話人", "生活支援員"):
        remaining[role] = take(c["sabikan"], role, remaining[role])
        shortage = max(Decimal(0), need[role]-sum(Decimal(str(sum(v))) for v in assignments[role].values()))
        if shortage:
            notes.append(f"{role}が{shortage.normalize():f}時間足りない")
    for n in people:
        if n in c["exclude"]:
            continue
        role = "管理者" if n == c["manager"] else "サービス管理責任者" if n == c["sabikan"] else "加配する特定従業者"
        take(n, role, available(n))
        if unknown[n]:
            notes.append(f"{people[n]['row']['name']}：?の日 {','.join(map(str, unknown[n]))}日")
    for n, person in people.items():
        if n in c["exclude"]:
            notes.append(f"{person['row']['name']}：対象外" + (f"。?の日 {','.join(map(str, unknown[n]))}日" if unknown[n] else ""))
        elif person["row"].get("suppressed_no_rows"):
            continue
        elif not any(n in group for group in assignments.values()) and not unknown[n]:
            blocks = [b for day in person["row"]["work_blocks"] if day for b in day]
            if "他" in person["row"]["hours"]:
                label = "他の事業所のみ"
            elif blocks and all(not daytime([b], datetime.fromisoformat(b["start"]).date().isoformat())[0]
                                and not daytime([b], datetime.fromisoformat(b["start"]).date().isoformat())[1] for b in blocks):
                label = "夜勤だけ"
            elif blocks:
                label = "30分未満など"
            else:
                label = "勤務なし"
            notes.append(f"{person['row']['name']}：日中の時間なし（{label}）")
    return people, assignments, unknown, notes, audit


def shift_range(value, index, count):
    """挿入位置の参照を動かす。段の終わりまでの縦の範囲は広げる。"""
    cell = re.compile(r"(\$?[A-Za-z]{1,3})(\$?)([1-9][0-9]*)")
    parts = value.split(":")
    matches = [cell.fullmatch(p) for p in parts]
    row_only = all(re.fullmatch(r"\$?[1-9][0-9]*", p) for p in parts)
    if not all(matches) and not row_only:
        return value
    rows = [int(m[3]) for m in matches] if all(matches) else [int(p.lstrip("$")) for p in parts]
    moved = [r+count if r >= index else r for r in rows]
    if len(rows) == 2 and rows[0] < rows[1] and rows[1] == index-1:
        moved[1] += count
    if all(matches):
        return ":".join(f"{m[1]}{m[2]}{r}" for m,r in zip(matches,moved))
    return ":".join(("$" if p.startswith("$") else "")+str(r) for p,r in zip(parts,moved))


def shift_formula(formula, title, index, count):
    """文字列や別シートの参照を変えず、同じシートのセル参照だけ直す。"""
    from openpyxl.formula.tokenizer import Tokenizer
    tokens = Tokenizer(formula).items
    for token in tokens:
        if token.type == "OPERAND" and token.subtype == "RANGE":
            qualifier, sep, address = token.value.rpartition("!")
            if sep and qualifier.strip("'").replace("''", "'") != title:
                continue
            token.value = (qualifier+sep if sep else "") + shift_range(address, index, count)
        elif token.type == "FUNC" and token.subtype == "OPEN" and token.value.upper() in ("INDIRECT(", "OFFSET("):
            raise DraftError("行の追加に合わせられない式があります（INDIRECT・OFFSET）。ひな形の式を確かめてください")
    return "="+"".join(t.value for t in tokens)


def print_ranges(ws):
    # openpyxlの版によって文字列で返る場合にも合わせる。
    return re.findall(r"\$?[A-Za-z]+\$?[0-9]+:\$?[A-Za-z]+\$?[0-9]+", str(ws.print_area)) if ws.print_area else []


def insert_staff_rows(ws, index, count):
    """行・式・結合・高さ・印刷範囲を、まとめて移動して広げる。"""
    from openpyxl.formula.translate import Translator
    from openpyxl.utils import get_column_letter
    merges = list(ws.merged_cells.ranges)
    # 縦の結合は段の終わりまで広げ、横の結合は追加した行にも写す。
    new_merges = [shift_range(str(r), index, count) for r in merges]
    horizontal = [r for r in merges if r.min_row == r.max_row == index-1]
    for row in range(index,index+count):
        new_merges.extend(f"{get_column_letter(r.min_col)}{row}:{get_column_letter(r.max_col)}{row}" for r in horizontal)
    for r in merges:
        ws.unmerge_cells(str(r))
    heights = {r: copy(d) for r,d in ws.row_dimensions.items()}
    area = [shift_range(str(r),index,count) for r in print_ranges(ws)] if ws.print_area else []
    ws.insert_rows(index,count)
    # insert_rows は絶対参照もSUMの範囲も直さないので、全ての式の参照を直す。
    for row in ws:
        for cell in row:
            if cell.data_type == "f":
                cell.value = shift_formula(cell.value,ws.title,index,count)
    ws.row_dimensions.clear()
    for old, dimension in heights.items():
        new = old+count if old >= index else old
        dimension.index = new
        ws.row_dimensions[new] = dimension
    source = index-1
    for row in range(index,index+count):
        if source in ws.row_dimensions:
            dim = copy(ws.row_dimensions[source])
            dim.index = row
            ws.row_dimensions[row] = dim
        for col in range(1,ws.max_column+1):
            a,b = ws.cell(source,col),ws.cell(row,col)
            b._style = copy(a._style)
            b.value = Translator(a.value,origin=a.coordinate).translate_formula(b.coordinate) if a.data_type == "f" else a.value
            if a.comment:
                b.comment = copy(a.comment)
    for r in new_merges:
        ws.merge_cells(r)
    ws.print_area = area
    if ws.print_title_rows:
        ws.print_title_rows = shift_range(ws.print_title_rows,index,count)
    for brk in ws.row_breaks.brk:
        if brk.id >= index:
            brk.id += count


def expand_sections(ws, assigned):
    """世話人・生活支援員・加配の行を必要な数だけ増やす。"""
    slots = {role: list(rows) for role,rows in ROLES.items()}
    insertions = []
    def moved(original):
        return original + sum(count for at,count in insertions if original >= at)
    for role in ("世話人", "生活支援員", "加配する特定従業者"):
        extra = len(assigned[role]) - len(slots[role])
        if extra <= 0:
            continue
        original_index = ROLES[role][-1]+1
        index = moved(original_index)
        insert_staff_rows(ws,index,extra)
        for rows in slots.values():
            for i,row in enumerate(rows):
                if row >= index:
                    rows[i] = row+extra
        slots[role].extend(range(index,index+extra))
        insertions.append((original_index,extra))
    return slots,moved


def fill_sheet(ws, month, kind, config, result, concurrent):
    people, assigned, unknown, notes, _ = result
    c = settings(config)
    slots_by_role, moved = expand_sections(ws, assigned)
    def put(row, col, value):
        cell = ws.cell(row, col)
        if cell.data_type == "f":
            raise DraftError("値を入れる場所に式があります。ひな形を確かめてください")
        cell.value = value
        if isinstance(value, str):
            cell.data_type = "s"
    put(2,49,config.get("office_name", "ピアホーム坂下"))
    for service, row in TYPES.items():
        put(row,4,"○" if service == c["service_type"] else None)
    for i,col in enumerate((33,37,41,45,49,53),1):
        put(6,col,float(c["users"][f"kubun{i}"]))
    put(14,4,"○")
    put(34,2,f"従業者の勤務体制一覧表  {int(month['ym'][:4])}年{int(month['ym'][5:])}月")
    put(moved(60),51,float(c["full_hours"]))
    for i,d in enumerate(month["kinds"][kind]["days"]):
        for row in (moved(36),moved(64)):
            put(row,23+i,d["weekday"])
    for role, slots in slots_by_role.items():
        for row in slots:
            for col in [4,10,13,16,*range(23,51),63]:
                put(row,col,None)
        for row,(n,values) in zip(slots, sorted(assigned[role].items())):
            r = people[n]["row"]
            other = sorted({d["name"] or d["code"] for d,h in zip(r["day_divisions"],r["hours"]) if h == "他"})
            multi = n in concurrent or bool(other)
            label = ("看護師" if n in c["nurses"] else "世話人") if role == "加配する特定従業者" else role
            for col,v in ((4,label),(10,"常勤" if r["type_name"] == "正社員" else "非常勤"),
                          (13,"兼務" if multi else "専従"),(16,r["name"]),
                          (63,"／".join(other + (["?の日あり"] if unknown[n] else [])))):
                put(row,col,v)
            for i,v in enumerate(values):
                put(row,23+i,v or None)
    # 追加した行も含む表の下に、確認事項を置く。
    first = max(moved(83),ws.max_row+2)
    for i,note in enumerate(notes):
        put(first+i,2,note)
    if ws.print_area:
        from openpyxl.utils.cell import range_boundaries
        area = str(ws.print_area).split("!")[-1].replace("$", "").replace("'", "")
        try:
            _,top,right,bottom = range_boundaries(area)
            from openpyxl.utils import get_column_letter
            ws.print_area = f"A{top}:{get_column_letter(right)}{max(bottom,first+len(notes)-1)}"
        except ValueError:
            raise DraftError("印刷の範囲を確かめてください") from None


def create(data, config, template, output):
    from openpyxl import load_workbook
    try:
        from mac.kinmu_fill import validate
    except ModuleNotFoundError:
        from kinmu_fill import validate
    validate(data)
    settings(config)
    template, output = Path(template), Path(output)
    if template.resolve() == output.resolve() or output.exists():
        raise DraftError("元のひな形や、すでにあるファイルには書きません。別の出力先を指定してください")
    prepared = [(m,k,allocate(m["kinds"][k],config)) for m in data["months"] for k in ("plan","actual")]
    wb = load_workbook(template)
    tmp = None
    try:
        if SHEET not in wb.sheetnames:
            raise DraftError("ひな形に別添１（人員配置体制確認表）のシートがありません")
        source = wb[SHEET]
        # 元のシート名や名前付きの範囲を参照する式は、写した月の数字にならないおそれがある。
        # 式を勝手に直さず、この形のひな形は止める。
        if (any(SHEET in cell.value for sheet in wb for row in sheet for cell in row if cell.data_type == "f")
                or any(SHEET in (item.attr_text or "") for item in wb.defined_names.values())):
            raise DraftError("ひな形の式が元のシートを名前で参照しています。月ごとの参照を確かめてから作成してください")
        month_roles = defaultdict(lambda: defaultdict(set))
        month_other = defaultdict(set)
        for m,k,result in prepared:
            for role, group in result[1].items():
                for n in group:
                    month_roles[m["ym"]][n].add(role)
            for n, person in result[0].items():
                if "他" in person["row"]["hours"]:
                    month_other[m["ym"]].add(n)
        for m,k,result in prepared:
            ws = wb.copy_worksheet(source)
            ws.title = m["ym"]+("予定" if k == "plan" else "実績")
            ws.print_area = print_ranges(source)
            ws.print_title_rows = source.print_title_rows
            ws.print_title_cols = source.print_title_cols
            fill_sheet(ws,m,k,config,result,month_other[m["ym"]] | {n for n, roles in month_roles[m["ym"]].items() if len(roles)>1})
        # ほかのシートは式の参照先かもしれないので残す。ひな形シートも残して隠す。
        source.sheet_state = "hidden"
        wb.active = wb.sheetnames.index(prepared[0][0]["ym"]+"予定")
        from openpyxl.workbook.properties import CalcProperties
        wb.calculation = CalcProperties(calcId=0, fullCalcOnLoad=True)
        output.parent.mkdir(parents=True,exist_ok=True)
        fd,tmp = tempfile.mkstemp(dir=output.parent,suffix=".xlsx")
        os.close(fd)
        os.chmod(tmp,0o600)
        wb.save(tmp)
        # 同時に別の処理が作ったファイルにも上書きしない。
        os.link(tmp,output)
        return output
    finally:
        wb.close()
        if tmp and Path(tmp).exists():
            Path(tmp).unlink()


def main(argv=None):
    parser = argparse.ArgumentParser(description="別添1の下書きをひな形の写しに作ります")
    for arg in ("json", "settings", "template", "output"):
        parser.add_argument(arg)
    args = parser.parse_args(argv)
    try:
        with open(args.json,encoding="utf-8") as f:
            data = json.load(f)
        with open(args.settings,encoding="utf-8") as f:
            config = json.load(f)
        create(data,config,args.template,args.output)
        return 0
    except DraftError as e:
        print(str(e),file=sys.stderr)
        return 1
    except Exception:
        print("種類：別添1の作成失敗 件数：1",file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
