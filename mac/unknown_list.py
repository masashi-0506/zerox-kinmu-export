"""残る?の日を、1人・1日・予定か実績ごとの確認用Excelにする。"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
from datetime import date

try:
    from mac.kinmu_fill import validate
    from mac.unknown_policy import prepare, policy_settings, reason_label, contact
except ModuleNotFoundError:
    from kinmu_fill import validate
    from unknown_policy import prepare, policy_settings, reason_label, contact


def entries(data,config):
    validate(data)
    _,keep = policy_settings(config)
    data = prepare(data,config)
    result = []
    for month in data["months"]:
        for kind in ("plan","actual"):
            t = month["kinds"][kind]
            for row in t["rows"]:
                for i,codes in enumerate(row["unknown_reasons"]):
                    if codes:
                        result.append([month["ym"],"予定" if kind=="plan" else "実績",row["name"],
                                       date.fromisoformat(t["days"][i]["date"]),t["days"][i]["weekday"],
                                       "／".join(reason_label(code,kind,month["ym"],keep) for code in codes),
                                       contact(codes,kind,month["ym"],keep),None,None,None])
    return result


def create(data,config,output):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    rows = entries(data,config)
    output = Path(output)
    if output.exists():
        raise ValueError("すでにあるファイルには書きません。別の出力先を指定してください")
    wb = Workbook()
    ws = wb.active
    ws.title = "不明日の確認"
    ws.merge_cells("A1:J1")
    ws["A1"] = "?の日の確認一覧"
    ws.merge_cells("A2:J2")
    ws["A2"] = "1行1日。聞いて分かった時間か、記録なしの印を、各行に書いてください。"
    ws["A3"],ws["D3"] = "確かめた時間","記録なし"
    ws.merge_cells("A4:J4")
    ws["A4"] = "JSONを読んだ時刻："+data["made_at"]
    headers = ["月","予定／実績","氏名","日","曜日","種類","だれに聞くか","確かめた時間","記録なし","確認メモ"]
    for col,value in enumerate(headers,1):
        ws.cell(6,col,value)
    for i,row in enumerate(rows,7):
        for j,value in enumerate(row,1):
            cell = ws.cell(i,j,value)
            if isinstance(value,str):
                cell.data_type = "s"
        ws.cell(i,4).number_format = "yyyy-mm-dd"
        ws.cell(i,8).number_format = "0.0#"
        ws.row_dimensions[i].height = 42
    if not rows:
        ws.merge_cells("A7:J7")
        ws["A7"] = "残る?の日はありません"
    edge = Side(style="thin",color="888888")
    for row in ws:
        for cell in row:
            cell.font = Font(name="Yu Gothic",size=10)
            cell.alignment = Alignment(vertical="center",wrap_text=True)
            if cell.row>=6 or cell.coordinate in ("B3","E3"):
                cell.border = Border(left=edge,right=edge,top=edge,bottom=edge)
            if cell.row==6:
                cell.fill = PatternFill("solid",fgColor="E5EDF4")
                cell.font = Font(name="Yu Gothic",size=10,bold=True)
    ws["A1"].font = Font(name="Yu Gothic",size=16,bold=True)
    for i,width in enumerate((11,10,20,13,6,37,25,15,13,22),1):
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.row_dimensions[2].height = 28
    ws.row_dimensions[3].height = 30
    ws.row_dimensions[6].height = 30
    ws.freeze_panes = "D7"
    if rows:
        ws.auto_filter.ref = f"A6:J{ws.max_row}"
    ws.print_title_rows = "1:6"
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth,ws.page_setup.fitToHeight = 1,0
    ws.print_area = f"A1:J{ws.max_row}"
    tmp = None
    try:
        output.parent.mkdir(parents=True,exist_ok=True)
        fd,tmp = tempfile.mkstemp(dir=output.parent,suffix=".xlsx")
        os.close(fd)
        os.chmod(tmp,0o600)
        wb.save(tmp)
        os.link(tmp,output)
        return output
    finally:
        wb.close()
        if tmp and Path(tmp).exists():
            Path(tmp).unlink()


def main(argv=None):
    parser = argparse.ArgumentParser(description="残る?の日の確認一覧を作ります")
    parser.add_argument("json")
    parser.add_argument("settings")
    parser.add_argument("output")
    args = parser.parse_args(argv)
    try:
        with open(args.json,encoding="utf-8") as f:
            data = json.load(f)
        with open(args.settings,encoding="utf-8") as f:
            config = json.load(f)
        create(data,config,args.output)
        return 0
    except Exception:
        print("種類：不明日の一覧作成失敗 件数：1",file=sys.stderr)
        return 1


if __name__=="__main__":
    sys.exit(main())
