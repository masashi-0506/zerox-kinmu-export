"""下書きのJSONから、確認用のExcelと印刷用HTMLを作る。"""
from __future__ import annotations

import argparse
import html
import json
import math
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP

NOTES = ["下書きです。12月3日に管理者が紙で確かめてください。",
         "常勤換算は週40時間（4週160時間。2026-12-01 社長の決定）。正社員はアプリと同じ扱いです。",
         "?：分からない日　他：他の事業所の日（時間に数えません）　空欄：0時間。",
         "判定できない：合計などを確かめられない行。時間は表示だけ0.5時間刻み（四捨五入）。合計は丸める前の分から計算。",
         "職種と勤務形態は要確認。A 常勤で専従／B 常勤で兼務／C 非常勤で専従／D 非常勤で兼務。"]


def finite(x):
    return type(x) in (int, float) and math.isfinite(x) and x >= 0


def validate(data):
    """書き始める前に全表を確かめる。"""
    def need(ok):
        if not ok:
            raise ValueError("JSONの形が違います")
    need(isinstance(data, dict))
    need(isinstance(data.get("made_at"), str))
    datetime.fromisoformat(data["made_at"])
    need(data.get("division") == "2000")
    need(isinstance(data.get("months"), list) and bool(data["months"]))
    seen = set()
    for m in data["months"]:
        need(isinstance(m, dict) and isinstance(m.get("ym"), str) and bool(re.fullmatch(r"\d{4}-\d{2}", m["ym"])))
        ym = m["ym"]
        date.fromisoformat(ym + "-01")
        need(ym not in seen)
        seen.add(ym)
        need(isinstance(m.get("period"), list) and len(m["period"]) == 2)
        start, end = [date.fromisoformat(x) for x in m["period"]]
        need(start <= end)
        need(isinstance(m.get("notes"), list) and all(isinstance(x, str) for x in m["notes"]))
        need(isinstance(m.get("kinds"), dict) and set(m["kinds"]) == {"plan", "actual"})
        for t in m["kinds"].values():
            need(isinstance(t, dict) and isinstance(t.get("days"), list) and len(t["days"]) == 28)
            for i, d in enumerate(t["days"], 1):
                need(isinstance(d, dict) and d.get("date") == f"{ym}-{i:02d}")
                need(d.get("weekday") == "月火水木金土日"[date.fromisoformat(d["date"]).weekday()])
            need(isinstance(t.get("rows"), list))
            need(type(t.get("month_ok")) is bool and type(t.get("partial")) is bool)
            need(t.get("fte_total") is None or finite(t["fte_total"]))
            need(isinstance(t.get("night"), list) and len(t["night"]) == 28)
            need(all(x is None or type(x) is int and x >= 0 for x in t["night"]))
            need(isinstance(t.get("notes"), list) and all(isinstance(x, str) for x in t["notes"]))
            keys = set()
            for r in t["rows"]:
                need(isinstance(r, dict))
                for key in ("key", "name", "code", "role", "work_style", "review", "type_name"):
                    need(isinstance(r.get(key), str))
                need(r["key"] not in keys)
                keys.add(r["key"])
                need(r["work_style"] in ("", "A", "B", "C", "D") and r["review"] == "要確認")
                need(r.get("role_month") in (None, ym))
                need(r.get("role_copied_at") is None or isinstance(r["role_copied_at"], str))
                need(isinstance(r.get("hours"), list) and len(r["hours"]) == 28)
                need(all(x is None or x == "他" or finite(x) for x in r["hours"]))
                for flag in ("unknown", "partial", "over", "missing_days", "fte_known", "data_ok", "fulltime"):
                    need(type(r.get(flag)) is bool)
                for key in ("total", "weekly", "fte"):
                    need(r.get(key) is None or finite(r[key]))
                need(not r["unknown"] or r["total"] is None and r["weekly"] is None)
                need(r["fte_known"] or r["fte"] is None)
                need(isinstance(r.get("flags"), list) and all(isinstance(x, str) for x in r["flags"]))
    return data


def hours(x):
    if x is None:
        return "?"
    if x == "他":
        return "他"
    n = (Decimal(str(x)) * 2).quantize(Decimal("1"), rounding=ROUND_HALF_UP) / 2
    return "" if x == 0 else format(n, "f").rstrip("0").rstrip(".") if "." in format(n, "f") else str(n)


def summary_hours(x):
    if x is None:
        return "判定できない"
    return float((Decimal(str(x)) * 2).quantize(Decimal("1"), rounding=ROUND_HALF_UP) / 2)


def value(x):
    return "判定できない" if x is None else x


def content(data, m, kind):
    t = m["kinds"][kind]
    title = f"{int(m['ym'][:4])}年{int(m['ym'][5:])}月　{'予定' if kind == 'plan' else '実績'}"
    header = ["職種", "勤務形態", "氏名"] + [f"{i}日\n{d['weekday']}" for i, d in enumerate(t["days"], 1)] + ["4週の合計", "週平均の勤務時間", "常勤換算後の人数", "確認\n○・直し"]
    rows = []
    extra = []
    for i, r in enumerate((r for r in t["rows"] if not r.get("suppressed_no_rows")), 1):
        rows.append([r["role"], r["work_style"] + " 要確認", r["name"]] + [hours(x) for x in r["hours"]] +
                    [summary_hours(r["total"]), summary_hours(r["weekly"]), value(r["fte"]), ""])
        marks = list(r["flags"])
        for flag, label in (("over", "時間が多すぎるおそれ"), ("missing_days", "日ごとの行がない"), ("partial", "分からない日あり")):
            if r[flag]:
                marks.append(label)
        extra.append(f"{i}行目　職員番号：{r['code']}　職種の月：{r['role_month'] or 'なし'}　写し：{r['role_copied_at'] or 'なし'}　" + "／".join(dict.fromkeys(marks)))
    notes = NOTES + m["notes"] + t["notes"] + t.get("policy_notes",[])
    if not t["month_ok"]:
        notes = notes + ["月の期間や読み取りの確かめがそろわないため、判定できない箇所があります。"]
    return t, title, header, rows, notes + extra


def make_excel(data, path):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    wb = Workbook()
    wb.remove(wb.active)
    line = Side(style="thin", color="888888")
    for m in data["months"]:
        for kind in ("plan", "actual"):
            t, title, header, rows, notes = content(data, m, kind)
            ws = wb.create_sheet(m["ym"] + ("予定" if kind == "plan" else "実績"))
            for row, text in ((1, "従業者の勤務の体制及び勤務形態一覧表"),
                              (2, "サービス種類：共同生活援助　事業所名：ピアホーム坂下　" + title),
                              (3, "下書き　読んだ時刻：" + data["made_at"] + "　対象：1〜28日")):
                ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=35)
                ws.cell(row, 1, text)
            ws.append(header)
            for row in rows:
                ws.append(row)
            nrow = ws.max_row + 1
            ws.append(["夜勤の人数", "", ""] + ["?" if x is None else x for x in t["night"]] + ["", "", "", ""])
            ws.merge_cells(start_row=nrow, start_column=1, end_row=nrow, end_column=3)
            totalrow = ws.max_row + 1
            ws.merge_cells(start_row=totalrow, start_column=1, end_row=totalrow, end_column=35)
            ws.cell(totalrow, 1, "常勤換算の合計：" + str(value(t["fte_total"])))
            for text in notes:
                r = ws.max_row + 1
                ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=35)
                ws.cell(r, 1, text)
            for row in ws:
                for cell in row:
                    cell.font = Font(name="Yu Gothic", size=9)
                    cell.alignment = Alignment(vertical="center", wrap_text=True, horizontal="center" if 4 <= cell.row <= nrow else "left")
                    if 4 <= cell.row <= nrow:
                        cell.border = Border(left=line, right=line, top=line, bottom=line)
                    if cell.row == 4:
                        cell.fill = PatternFill("solid", fgColor="E5EDF4")
                    if cell.data_type == "f":
                        cell.data_type = "s"
                    if type(cell.value) in (int, float):
                        cell.number_format = "0.0#" if cell.column >= 32 else "0.#"
            ws["A1"].font = Font(name="Yu Gothic", size=16, bold=True)
            for c in range(1, 36):
                ws.column_dimensions[get_column_letter(c)].width = 3.6 if 4 <= c <= 31 else {1: 16, 2: 10, 3: 17, 32: 11, 33: 12, 34: 12, 35: 9}[c]
            ws.row_dimensions[4].height = 34
            for r in range(5, nrow + 1):
                ws.row_dimensions[r].height = 23
            for r in range(totalrow + 1, ws.max_row + 1):
                text = str(ws.cell(r, 1).value)
                ws.row_dimensions[r].height = 14 * max(1, math.ceil(len(text) / 115))
            ws.freeze_panes = "D5"
            ws.sheet_properties.pageSetUpPr.fitToPage = True
            ws.page_setup.orientation = "landscape"
            ws.page_setup.paperSize = ws.PAPERSIZE_A4
            ws.page_setup.fitToWidth = ws.page_setup.fitToHeight = 1
            ws.print_options.horizontalCentered = True
            ws.print_area = f"A1:AI{ws.max_row}"
            from openpyxl.worksheet.page import PageMargins
            ws.page_margins = PageMargins(left=.2, right=.2, top=.2, bottom=.2, header=0, footer=0)
    wb.save(path)


def make_html(data, path):
    esc = lambda s: html.escape(str(s), quote=True)
    pages = []
    for m in data["months"]:
        for kind in ("plan", "actual"):
            t, title, header, rows, notes = content(data, m, kind)
            # 行数に合わせて、印刷時の1ページの高さにおさめる。
            note_lines = sum(max(1, math.ceil(len(n) / 110)) for n in notes)
            size = min(7, 480 / max(1, len(rows) * 2.6 + note_lines * 1.35 + 10))
            tr = lambda cells, tag="td": "<tr>" + "".join(f"<{tag}>{esc(x).replace(chr(10), '<br>')}</{tag}>" for x in cells) + "</tr>"
            pages.append(f'<section style="font-size:{size:.2f}pt"><h1>従業者の勤務の体制及び勤務形態一覧表</h1>' +
                         f'<p>サービス種類：共同生活援助　事業所名：ピアホーム坂下　{esc(title)}<br>下書き　読んだ時刻：{esc(data["made_at"])}</p>' +
                         '<table><colgroup><col style="width:9%"><col style="width:6%"><col style="width:9%">' + '<col style="width:1.9%">' * 28 + '<col style="width:6%">' * 3 + '<col style="width:5%"></colgroup><thead>' + tr(header, "th") + '</thead><tbody>' +
                         "".join(tr([format(x, '.2f').rstrip('0').rstrip('.') if type(x) is float else x for x in row]) for row in rows) +
                         '<tr><th colspan="3">夜勤の人数</th>' + ''.join('<td>' + ('?' if x is None else str(x)) + '</td>' for x in t['night']) + '<td colspan="4"></td></tr></tbody></table>' +
                         '<p>常勤換算の合計：' + esc(value(t['fte_total'])) + '</p><div class="notes">' + ''.join('<div>' + esc(n) + '</div>' for n in notes) + '</div></section>')
    path.write_text('''<!doctype html><html lang="ja"><meta charset="utf-8"><title>ピアホーム坂下 勤務の下書き</title><style>
@page {size:A4 landscape;margin:7mm} *{box-sizing:border-box} body{font-family:"Yu Gothic","Hiragino Kaku Gothic ProN",sans-serif;margin:0;color:#111} section{width:283mm;page-break-after:always;padding:0;margin:0 0 10mm} section:last-child{page-break-after:auto} h1{font-size:14pt;margin:0 0 2mm} p{margin:1mm 0} table{border-collapse:collapse;width:100%;table-layout:fixed} th,td{border:0.2mm solid #666;padding:.7mm .2mm;text-align:center;overflow-wrap:anywhere} th{background:#e5edf4} td:first-child,td:nth-child(3){text-align:left}.notes{line-height:1.35;overflow-wrap:anywhere}@media print{section{margin:0;height:196mm;break-inside:avoid}body{margin:0}}
</style><body>''' + ''.join(pages) + '</body></html>', encoding="utf-8")


def create(data, outdir, config=None):
    validate(data)
    if config is not None:
        try:
            from mac.unknown_policy import prepare
        except ModuleNotFoundError:
            from unknown_policy import prepare
        data = prepare(data,config)
    outdir = Path(outdir)
    targets = [outdir / "kinmu_draft.xlsx", outdir / "kinmu_draft.html"]
    if any(p.exists() for p in targets):
        raise ValueError("同じ名前の出力があります。別のフォルダを使ってください")
    existed = outdir.exists()
    outdir.mkdir(parents=True, exist_ok=True)
    temp = Path(tempfile.mkdtemp(prefix=".kinmu-", dir=outdir))
    published = []
    try:
        make_excel(data, temp / targets[0].name)
        make_html(data, temp / targets[1].name)
        # 両方できてから名前を変える。途中の失敗では今回の出力を取り除く。
        for target in targets:
            os.replace(temp / target.name, target)
            published.append(target)
        return targets
    except BaseException:
        for target in published:
            target.unlink(missing_ok=True)
        raise
    finally:
        shutil.rmtree(temp)
        if not existed and not any(outdir.iterdir()):
            outdir.rmdir()


def main(argv=None):
    parser = argparse.ArgumentParser(description="参考様式10の下書きを作ります")
    parser.add_argument("json_file", help="サーバーから読んだJSON")
    parser.add_argument("output_dir", help="新しい出力先のフォルダ")
    parser.add_argument("--settings", help="支払済みの月を決める、Macだけの設定JSON")
    args = parser.parse_args(argv)
    try:
        with open(args.json_file, encoding="utf-8") as f:
            data = json.load(f, parse_constant=lambda _: (_ for _ in ()).throw(ValueError("数の形")))
        config = None
        if args.settings:
            with open(args.settings, encoding="utf-8") as f:
                config = json.load(f)
        create(data, args.output_dir, config)
    except Exception:
        print("種類：下書き作成失敗 件数：1", file=sys.stderr)
        return 1
    print(f"作った表：{len(data['months']) * 2}枚")
    return 0


if __name__ == "__main__":
    sys.exit(main())
