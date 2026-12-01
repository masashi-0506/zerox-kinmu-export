"""別添1のひな形の写しに、1〜28日の下書きを入れる。"""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_DOWN, ROUND_CEILING
import json
import math
import os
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
    previous = None
    lost = False
    for block in blocks:
        a, b = (datetime.fromisoformat(block[k]) for k in ("start", "end"))
        if (a.utcoffset() != timedelta(hours=9) or b.utcoffset() != timedelta(hours=9)
                or a.date().isoformat() != ds and not (ds < a.date().isoformat() <= (datetime.fromisoformat(ds)+timedelta(days=1)).date().isoformat())
                or b <= a or b-a > timedelta(hours=48) or previous is not None and a < previous):
            raise DraftError("勤務の時刻の形が違います")
        previous = b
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
    c = settings(config)
    rows = table["rows"]
    names = [norm(r["name"]) for r in rows]
    if len(set(names)) != len(names):
        raise DraftError("空白をそろえると同じ名前の人がいます。名前の設定を確かめてください")
    if any(n not in names for n in [c["manager"], c["sabikan"]] + c["nurses"] + c["exclude"]):
        raise DraftError("設定の名前が月のJSONに見つかりません。名前の設定を確かめてください")
    people = {}
    unknown, notes = {}, ["下書き。1〜28日。22〜翌5時は数えません。"]
    assignments = defaultdict(lambda: defaultdict(lambda: [0]*28))
    for r in rows:
        n = norm(r["name"])
        if len(r.get("work_blocks", [])) != 28 or len(r.get("day_divisions", [])) != 28:
            raise DraftError("勤務の時刻がある新しいJSONを使ってください")
        pools, bad, lost = [], [], []
        occupied = []
        for i, blocks in enumerate(r["work_blocks"]):
            if r["hours"][i] == "他":
                if blocks is None:
                    bad.append(i+1)
                pools.append([])
                continue
            segments, remainder = daytime(blocks, table["days"][i]["date"])
            if segments is None or r["hours"][i] is None:
                bad.append(i+1)
                segments = []
            for s,e in segments:
                if any(s < old_e and old_s < e for old_s,old_e in occupied):
                    raise DraftError("同じ人の勤務時刻が日をまたいで重なっています。時刻を確かめてください")
                occupied.append((s,e))
            if remainder:
                lost.append(i+1)
            pools.append(segments)
        people[n] = {"row": r, "pool": pools}
        unknown[n] = bad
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
        # 不明だけの人も表から落とさない。
        if unknown[n] or n in (c["manager"], c["sabikan"]):
            if not any(n in group for group in assignments.values()):
                assignments[role][n]
        if unknown[n]:
            notes.append(f"{people[n]['row']['name']}：?の日 {','.join(map(str, unknown[n]))}日")
    for n in c["exclude"]:
        if unknown[n]:
            notes.append(f"{people[n]['row']['name']}：対象外。?の日 {','.join(map(str, unknown[n]))}日")
    for role, group in assignments.items():
        if len(group) > len(ROLES[role]):
            raise DraftError(f"{role}の行が足りません（必要{len(group)}行・用意{len(ROLES[role])}行）。人を落とさず作成を止めました")
    return people, assignments, unknown, notes, audit


def fill_sheet(ws, month, kind, config, result, concurrent):
    people, assigned, unknown, notes, _ = result
    c = settings(config)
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
    put(60,51,float(c["full_hours"]))
    for i,d in enumerate(month["kinds"][kind]["days"]):
        for row in (36,64):
            put(row,23+i,d["weekday"])
    for role, slots in ROLES.items():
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
    # ひな形の既存の行と式には触れず、その下に確認事項を置く。
    first = max(83,ws.max_row+2)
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
