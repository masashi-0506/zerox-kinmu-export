# ピアホーム坂下・参考様式10の下書き

2026年7月〜11月の予定と実績、合計10表を作る使い捨ての道具です。
12月3日に管理者が紙で確かめるための下書きです。県の元のExcelそのものではなく、指定された項目の並びで作り直しています。

- `server/kinmu_export.py`：KOTをGETで読み、JSONを標準出力に1つだけ出します。
- `mac/kinmu_fill.py`：JSONからExcel（10シート）とHTML（A4横・10ページ）を作ります。
- `tests/test_kinmu.py`：見本の名前と数字だけで試験します。本物の鍵・DB・KOTは使いません。

## サーバーで読むとき（管理者が後で実行する手順）

この作成・試験では、以下の本番用の命令は実行していません。
サーバーのアプリが、このフォルダから確認した版と同じ部品を持っている前提です。
台本を標準入力で渡すため、サーバーに台本やJSONを保存する必要はありません。

サーバーでの実行の形は次のとおりです。

```sh
sudo systemd-run --quiet --wait --pipe --collect -p User=zerox-kintai -p LoadCredential=kot_token:/etc/zerox-kintai/kot_token -p WorkingDirectory=/opt/zerox-kintai/app -E PYTHONPATH=/opt/zerox-kintai/app /opt/zerox-kintai/venv/bin/python -I - 2000 2026-07 2026-08 2026-09 2026-10 2026-11 < kinmu_export.py
```

`-I` は `PYTHONPATH` を無効にするため、台本の先頭で `/opt/zerox-kintai/app` だけを読み込み先に加えています。
鍵は `kintai.config.read_cred("kot_token")` で読みます。
KOTの道は `/divisions`、`/employees`（退職者を含み、`additionalFields=hiredDate,resignationDate` で入社日・退職日も読む）、各月の `/monthly-workings`、`/monthly-workings/cost`、`/daily-workings`、`/daily-schedules` だけです。
締め日が月末でない場合は、1〜28日を受け持つ隣の月も読みます。

DBは職種の写しだけを読みます。`/var/lib/zerox-kintai/kintai.sqlite3` を `mode=ro` で開き、`staff_role` と、`meta` のその月の `haichi_role_ok_年月` だけを読みます。開けない・表がない場合は職種を空にして続けます。前月の職種を代用しません。
計算のDBは `:memory:` だけです。月報の取り込みと同じ確認の印を付け、月ごとに表示の基準月を選びます。元のDBには書きません。

名前と時間はJSONだけに出します。部品の記録や画面出力は捨てます。失敗時はJSONを出さず、標準エラーに種類と件数だけを出し、終わりの番号を1にします。成功は0です。

## SSHでMacの決まったフォルダへ直接受け取る

以下はMacで実行する例です。`サーバーの接続先` は管理者が実際のSSHの接続先に置き換えます。
出力先はこの作業フォルダの `output/2026-07_11` です。Googleドライブやデスクトップへは書きません。
JSONの中身を端末に表示せず、SSH成功とJSON全体の形を確かめてから名前を変えます。

```sh
cd /Users/masashi/クロードコード/zerox-kinmu-export
(
  set -eu
  umask 077
  mkdir -p output/2026-07_11
  draft_tmp=$(mktemp output/2026-07_11/.受信中.XXXXXX)
  trap 'rm -f "$draft_tmp"' EXIT
  test ! -e output/2026-07_11/kinmu.json
  ssh サーバーの接続先 'sudo systemd-run --quiet --wait --pipe --collect -p User=zerox-kintai -p LoadCredential=kot_token:/etc/zerox-kintai/kot_token -p WorkingDirectory=/opt/zerox-kintai/app -E PYTHONPATH=/opt/zerox-kintai/app /opt/zerox-kintai/venv/bin/python -I - 2000 2026-07 2026-08 2026-09 2026-10 2026-11' < server/kinmu_export.py > "$draft_tmp"
  /Users/masashi/クロードコード/zerox-kintai/.venv/bin/python - "$draft_tmp" <<'PY'
import json
import sys
from mac.kinmu_fill import validate
try:
    with open(sys.argv[1], encoding="utf-8") as f:
        data = validate(json.load(f))
    assert [m["ym"] for m in data["months"]] == [f"2026-{i:02d}" for i in range(7, 12)]
except Exception:
    print("種類：受信の確かめ失敗 件数：1", file=sys.stderr)
    sys.exit(1)
PY
  mv "$draft_tmp" output/2026-07_11/kinmu.json
)
```

接続先やsudoの設定は、作り物の試験では確かめられません。上の手順は、管理者のSSHとsudoが使える環境で実行してください。

## MacでExcelとHTMLを作る

指定のPythonとopenpyxlを使います。この環境ではopenpyxlが入っていなかったため、試験にはキャッシュのopenpyxl 3.1.5とet_xmlfile 2.0.0を `.test-deps/` に配置しました。アプリ本体の環境は変更していません。
このフォルダに `.test-deps/` があれば次の形で使えます。

```sh
cd /Users/masashi/クロードコード/zerox-kinmu-export
PYTHONPATH=.test-deps /Users/masashi/クロードコード/zerox-kintai/.venv/bin/python mac/kinmu_fill.py output/2026-07_11/kinmu.json output/2026-07_11/印刷
```

別の環境でopenpyxlが無い場合は、ネットにつながる環境で、このフォルダ内だけに入れます。

```sh
/Users/masashi/クロードコード/zerox-kintai/.venv/bin/python -m pip install --target .test-deps -r requirements.txt
```

`印刷/kinmu_draft.xlsx` と `印刷/kinmu_draft.html` ができます。同じ名前の出力がある場合は止まります。作り直すときは別の出力先を指定してください。
形の違うJSONでは作りません。両方を一時の名前で作ってから名前を変え、途中で失敗すれば今回の出力を取り除きます。強制終了や停電まで含む2ファイル同時の切り替えは保証しません。

HTMLはブラウザで開き、A4・横向き・倍率100%・ヘッダーとフッターなしで印刷します。Excelも各シートが横1ページ・縦1ページの設定です。人数が多いと文字が小さくなるため、管理者が印刷プレビューで読める大きさか確かめてください。

## 数字と印の見方

1〜28日の4週間を使います。29〜31日は表の対象外ですが、月全体のデータの不足を確かめる計算には使います。

- 予定の行がない日は予定0分で空欄です。予定の行があるのに所属が空の場合や、読めない時間は `?`。月報の所属で埋めません。
- 2000の予定がある過去の日に実績の行がなければ、実績は `?`。予定がなければ0分です。実績の行があり0分なら、所属が空でも空欄にします。予定も実績も0分の日は、ほかの所属が付いていても「他」にしません。
- 他の事業所の日は `他`。ここでの勤務時間には数えません。
- 0時間は空欄。日別・合計・週平均の表示を0.5時間刻みで四捨五入します。合計や常勤換算の計算は丸める前の分から出すため、表示した日別時間の足し算とずれることがあります。
- 月報にいない職員も、対象事業所の予定か実績があれば両方の表に残し、要確認にします。
- 日付はアプリの `teichaku.parse_day` で厳しく読みます。入社日が28日より後、または退職日が1日より前で、対象の1〜28日に予定・実績の行が1つもない人だけを外します。月の注意に外した人数だけを残します。日付が読めない・前後が逆の場合や、在籍しているのに行がない人は残して `?` にします。0分でも行がある人は外しません。
- 合計・週平均が不明な行は `判定できない`。常勤換算も不明なら同じ表示です。正社員で打刻エラーがあるなど、アプリが常勤換算だけ確かとする場合は、その扱いを引き継ぎます。
- 常勤換算は週40時間・4週160時間（2026-12-01 社長の決定。アプリの kinmu.FULL_H と同じ）。非常勤は1人1.0を上限にし、合計はアプリの `kinmu.fte_sum` と同じく最後に1回だけ小数第2位以下を切り捨てます。表全体が不明なら合計も `判定できない` です。
- 職種はその月の写しだけです。「職員でない」も消しません。職種の月・写した時刻・職員番号・行の印は表の下に出します。
- 勤務形態は正社員かどうかと職種の数から仮に出します。職種や雇用区分が不明なら空欄です。職種と勤務形態は必ず要確認です。
- 夜勤の人数は、予定の所属が2000で、予定の始まりと終わりが夜をまたぐ人を日ごとに1人と数えます。実績はその人の実績の所属も2000で、実績が0より大きい場合だけ数えます。所属や時間が不明で人数を確定できない日は `?` です。
- 9月にはKOT外の夜勤と、オプラスの毎晩4人の予定を照らす注意を出します。KOT外の時間や人数を足してはいません。

JSONには行ごとに `unknown`・`partial`・`over`・`missing_days`・`fte_known`・`data_ok`、日本語の `flags` を残します。不明の合計はnull、他事業所はhoursの「他」です。`minutes` は計算用で、他事業所の日は0です。`month_ok` は月全体の読み取りの確認であり、職種や各行まで正しいという印ではありません。

## 作り物の試験

```sh
cd /Users/masashi/クロードコード/zerox-kinmu-export
PYTHONPATH=.test-deps:/Users/masashi/クロードコード/zerox-kintai-manager:. /Users/masashi/クロードコード/zerox-kintai/.venv/bin/python -m unittest discover -s tests -v
```

試験はKOTの通信を作り物に置き換え、職種も作り物を渡します。DBを開く処理が `:memory:` だけであることも確かめます。ファイルを作る試験はこのフォルダの `tests/` 内で行い、終わったら取り除きます。

県の原本との細かな見た目の一致、実際の職種・専従／兼務、9月のKOT外夜勤、実際の印刷機での読みやすさは、管理者による確認が残ります。本物の資料はこの作業では開いていません。コミット・pushも行いません。
