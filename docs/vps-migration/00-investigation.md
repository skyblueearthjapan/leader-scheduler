# 社長スケジュール VPS 移行 — 下調べ（段階 0）

- 作成: 2026-12-03（スキル `gas-to-vps-migration` の段階 0 として）
- 対象: `leader-scheduler`（GitHub `skyblueearthjapan/leader-scheduler`、GAS scriptId `16eHZ7rB0NOlLEdJILrs-SHFlHCOjiDCMhNv2QMXlAhD_1jPlslh0BlAT`）
- 根拠: リポジトリの `gas/` 全行（Code.gs 1229 行、app.html、index.html、autosave.html、appsscript.json）、`docs/`、git log。
- 書き方: 「確認済み」はコードで確かめた事実。「推測」は本番で未確認。本番（シート・トリガー・実行数）は、この時点ではまだ読めていない（6 節）。

## 1. 結論（予定がボードに出るまでの流れ）

予定の入口はスプレッドシートではなく、**社長の Google カレンダー**（`president@lineworks-local.info`。コミット b02a355 の説明文による）。スプレッドシートは、カレンダーから取り込んだ予定と、ボード上の書き足しを置く途中の置き場。

```
社長（または秘書）が Google カレンダーに予定を入れる
   │  ① 1 分おきの時間主導トリガー syncFromGcalToSheet（installGcalSyncTrigger で作る）
   │  ② 画面の「GCal同期」ボタン → manualSyncNow → 同じ関数
   ▼
Calendar API（Advanced Service, v3）Events.list で読む（カレンダーには書かない）
   ▼
スプレッドシート 03_Events の gcal_ 列（A〜K、U）だけを書く／新しい行を足す
   ▼
画面を開く・「再読込」 → getBootstrap → listBoardEvents_ がシートを読み、
board_ 列（書き足し）があればそれを優先して表示
```

- カレンダーへは一切書かない（読み取り専用。2026-01-22 の 2696e30 で双方向から 1 方向に作り直し）。`docs/gcal-sync-spec.md` は双方向の旧設計で、**今のコードとは違う**。
- 予定の作成・削除は画面ではできない（「Googleカレンダーで作成してください」と案内が出るだけ）。画面でできるのは、件名・場所・メモ・種別・表示順の**上書き**、月ごとの備考、出勤日・休日の設定。
- 画面は自動で更新しない。開いたとき・「再読込」・「GCal同期」のときだけ読む。

## 2. 同期の中身（syncFromGcalToSheet, Code.gs 474〜646 行）

| 項目 | 中身（確認済み） |
|---|---|
| 排他 | `LockService.getDocumentLock()` を 30 秒待つ。取れなければ `LOCK_TIMEOUT` で何もしない |
| 有効・無効 | 01_Settings の `gcal_sync_enabled` が TRUE、`gcal_calendar_id` が空でないときだけ動く |
| 設定の置き場 | 01_Settings の A2:B（最終行まで）をキーと値として読む。無いキーは最終行の下に足す（`setGcalSyncSetting_`） |
| 取る範囲 | 今月 1 日の 7 日前〜再来月 7 日（`gcal_range_margin_days`、既定 7）。基準月は「常に今月」（B5 は使わない） |
| 取り方 | `syncToken` が無ければ `singleEvents:true, showDeleted:true, timeMin, timeMax`。有れば `syncToken, showDeleted:true` だけ。失敗したら syncToken を消して範囲の全件を取り直す。`nextSyncToken` は毎回シートに書く |
| 行の突き合わせ | A 列 `gcal_event_id` で探す。あれば I 列 `gcal_updated` とカレンダーの `updated` を比べ、カレンダーが新しいときだけ A〜K 列と U 列を書き直す |
| 新しい行 | 最終行の下に 21 列を書く。L〜N（board_）は空、O（種別）はタイトルと説明から自動分類（`classifyEventType_`）、Q・R は FALSE |
| 削除 | カレンダーで消された予定は `status=cancelled` → K 列 `gcal_is_deleted`=TRUE。行は消さず、画面に出さない |
| 時刻 | `Utilities.formatDate(…, tz, …)`（tz は 01_Settings B7、既定 Asia/Tokyo）で `yyyy-MM-dd`・`HH:mm` にする。C・D 列は書式を文字（`@`）にしてから書く |
| 終日 | `start.date` があれば終日（E 列 TRUE、時刻は空）。複数日の予定も開始日の 1 行だけ |
| 最終同期 | `gcal_last_sync_at` に ISO 時刻を書き、画面の「最終同期: …」に出る |

### 03_Events の列（5 行目が見出し、6 行目から）

| 列 | 名前 | 書く人 |
|---|---|---|
| A | gcal_event_id（主キー） | 同期 |
| B | date（`yyyy-MM-dd`） | 同期 |
| C・D | start_time・end_time（文字の `HH:mm`） | 同期 |
| E | is_all_day | 同期 |
| F〜H | gcal_title・gcal_location・gcal_description | 同期 |
| I | gcal_updated（カレンダーの updated、ISO） | 同期 |
| J・K | gcal_status・gcal_is_deleted | 同期 |
| L〜N | board_title・board_location・board_memo | 画面（`saveBoardOverride`） |
| O | type（種別。新規のときだけ同期が自動分類、その後は画面） | 同期（新規）・画面 |
| P・Q | display_order・pin | 画面 |
| R | hidden（使っていない） | — |
| S・T | board_updated_at（`yyyy-MM-dd HH:mm:ss`）・board_updated_by | 画面 |
| U | gcal_imported_at | 同期 |

表示の決まり（`listBoardEvents_`）: 件名・場所は board_ が空でなければ board_、空なら gcal_。メモは board_memo と説明を「――――」でつないで両方出す。並びは 日付 → pin → 終日 → 表示順 → 開始時刻。

## 3. ほかのシートとサーバー関数

| シート | 中身 |
|---|---|
| 01_Settings | B5 基準月（今は使わない）、B6 編集できる月数（既定 2）、B7 時間帯、13 行目から種別マスタ（code・label・color・sort・enabled）、25 行目から状態マスタ、下のほうに gcal_ の設定キー |
| 02_Users | 6 行目から メール・権限（viewer/editor/admin）・有効。登録の無い人は viewer |
| 04_DaySettings | 日付・種別（WORKDAY/HOLIDAY）・メモ・更新日時・更新者。無ければ自動で作る |
| 05_Notes | 月キー・備考・更新日時・更新者。無ければ自動で作る |

画面から呼ぶ関数（確認済み）: `getBootstrap`、`saveBoardOverride`、`upsertNote`、`setDaySetting`、`manualSyncNow`。
画面からは呼ばないが、名前が `_` で終わらないので**ドメインの誰でも画面の裏から呼べてしまう**関数: `syncFromGcalToSheet`、`installGcalSyncTrigger`、`uninstallGcalSyncTrigger`、`setupGcalSync`、`clearAllEvents`、`resetAndResync`、`diagnoseGcalSync`。特に `clearAllEvents` は権限の確かめが無く、03_Events の全行（board_ の書き足しを含む）を消す。VPS 版では管理者だけにする。

入口: `doGet`（社内限定 `access: DOMAIN`、`executeAs: USER_DEPLOYING`）、時間主導トリガー（1 分おき、推測：本番にあるかは未確認）。`doPost`・`onEdit`・メニューは無い。メール・PDF は無い。

## 4. 移行で気をつけること（今の動きの癖）

| # | 癖 | 確かさ |
|---|---|---|
| 1 | 画面の編集で日付・開始・終了時刻・状態を変えられるように見えるが、`saveBoardOverride` は保存しない。画面上は変わって見え、再読込で元に戻る | 確認済み（コード） |
| 2 | 差分取得（syncToken）のときに `singleEvents` を付けていない。Google の決まりでは初回と同じ条件が要るため、毎回エラー → 全件の取り直しになっている見込み。仮に通ると、繰り返し予定が展開されずに入るおそれ | 推測（実行ログで確かめる） |
| 3 | 取る範囲の外へ動かした予定は取り込まれず、シートに古い日付のまま残る（範囲内なら古い日に出続ける） | 推測（コードの読み） |
| 4 | 複数日の予定・日付をまたぐ予定は開始日にだけ出る | 確認済み（コード） |
| 5 | 「過去一覧」は案内が出るだけで使えない | 確認済み |
| 6 | `autosave.html` は読み込まれているが使われていない（呼び先の `applyPatch` もサーバーに無い） | 確認済み |
| 7 | 1 分おきのトリガーは**公開版ではなく HEAD のコード**で動く（スキルの罠 61）。移行のために GAS を push すると、その瞬間に本番の同期が変わる | 確認済み（スキルの前例） |
| 8 | カレンダーを読めるのは「デプロイした人」と「トリガーの持ち主」の権限。VPS で読むには、そのアカウントの委任に Calendar の読み取りの許可を足す必要がある | 推測（持ち主は未確認） |

## 5. 外の読み手・書き手

- 手元のリポジトリ（`D:\projects` のうち関係しそうなもの）を scriptId・`president@lineworks`・「社長スケジュール」「社長予定」で探したが、このアプリのシートを読む・書くほかの仕組みは見つからなかった。シートの共有は持ち主だけが編集者で、社内は閲覧のみ（5-2 節）。ほかの仕組みが書く心配は無い。読む仕組みがシートの ID（`1yml6-ty7…`）で見ているかは、まだ全体を検索していない。
- 社内ポータル（APP_MASTER）からのリンクは `オフィスツールセット/docs/社内ポータル導線_共通設計指示書.md` では「8 社長予定 未実装」。今の行の有無は未確認。
- シートを人が直接書き換えているか（02_Users・種別マスタの手入力は確実にある）は未確認。

## 5-2. 本番で確かめたこと（2026-12-03 20:10〜20:30 JST、読むだけ）

clasp の認証を IMMB01 からの許可でよみがえらせ（Apps Script API・Drive のファイル情報）、シートは Edge で gviz（読むだけの集計画面）を開いて確かめた。

| 項目 | 値 |
|---|---|
| つながっているスプレッドシート | 「社長予定表」`1yml6-ty7NkD0AheNUwWAKwddt6Nhz-2KktJ8v3i38-I`（持ち主 imaizumi@lineworks-local.info）。同じ名前のシートはほかに無い |
| シートの共有 | 持ち主だけが編集者。社内ドメインは閲覧のみ。→ 書き手はこのアプリ（GAS）だけ |
| GAS プロジェクト | 名前「Untitled project」、作成・最終更新は imaizumi@ |
| 本番のデプロイ | `AKfycbxbDymC-1_yOk6hC-h23OWNuPOtDkxFOz-4R5_jZMtd_BPfIATbLOl0UzCv47fMHRSZ` @39（2026-03-17）。ほかに HEAD 用のデプロイ `AKfycbyuQYAT…` |
| コードの差 | 手元の `gas/`・GAS の HEAD・@39 の 3 つは同じ |
| 同期の設定 | `gcal_calendar_id`=president@lineworks-local.info、`gcal_sync_enabled`=TRUE、`gcal_range_margin_days`=7、`gcal_sync_token` あり |
| 同期は動いているか | `gcal_last_sync_at`=2026-12-03T11:15:44Z（20:15 JST）。シートの最終更新も同じ頃。**1 分おきの同期は本番で動いている** |
| 03_Events の行 | 258 行（表示 188・カレンダーで削除 70）。日付 2025-12-01〜2027-01-22。カレンダーの最終更新の取り込み 2026-12-02 18:14 JST |
| 種別（O 列） | 空 93、VISIT 92、MEETING 28、OTHER 22、OUT 21、MEET 2 |
| 画面での上書き | 件名の上書き 14 行、場所・メモの上書き 0 行。最後の上書きは 2026-07-09 |
| 02_Users | admin 2、editor 2、viewer 1（すべて有効） |
| 01_Settings の時間帯 | B7 = Asia/Tokyo（シート自体の時間帯は Sheets API で未確認） |

本番で分かった癖（4 節に足す）:

| # | 癖 |
|---|---|
| 9 | 03_Events の 5 行目の見出しは**旧設計の日本語のまま**（予定ID・日付・…・月キー（自動）・作成日時・作成者・更新日時・更新者）。中身は新設計の列（K 列の見出しは「月キー（自動）」だが中身は削除の印）。見出しで列を探す作りにすると取り違える |
| 10 | 自動分類が付ける MEETING・TRAVEL・HOLIDAY は 01_Settings の種別マスタに無い（マスタは OUT・VIP・VISIT・MEET・DINNER・OTHER）。MEETING の 28 行は色・名前がマスタから引けない |
| 11 | 種別が空の行が 93 行ある（自動分類を入れた 2026-03-17 より前に取り込んだ行の見込み） |

## 6. 本番でまだ確かめていないこと（次にやる）

| 項目 | 確かめ方 |
|---|---|
| シートの時間帯（`properties.timeZone`） | Sheets API（clasp のクライアントの GCP プロジェクトで Sheets API が無効のため、VPS の委任のトークンで読む） |
| トリガーの持ち主（＝カレンダーを読んでいるアカウント）と、失敗の有無 | GAS の「トリガー」「実行数」画面 |
| 差分取得（syncToken）が毎回失敗しているか（癖 2） | 実行数の画面のログ（「SyncToken expired」の有無） |
| 04_DaySettings・05_Notes の行数 | gviz（今回は途中で止めた） |
| 社内ポータル APP_MASTER に社長予定の行があるか | 社内ダッシュボードのシート |

clasp の認証は 2026-12-03 に更新済み（元のファイルは `~/.clasprc.json.bak-20261203`）。clasp の標準の権限だけで、スプレッドシートの読み取り・実行の記録の権限は Google に止められた。

## 7. 移行の型の見立て（オーナーに決めてもらう前の案）

- 前の 4 件と違い、承認・メール・PDF が無い。入力は Google カレンダーで、シートは途中の置き場。
- 案: VPS の worker が 1 分おきに Calendar API で読み、PostgreSQL に入れる（今の同期と同じ決まり、癖 2 は直す）。画面は今と同じ見た目で VPS から出す。**シートは今の列・形のまま、行単位で書き続ける**（スキルの決定 A の型）。これで、シートを開いて見る使い方も、GAS に戻すことも今のまま残る。
- 決めてもらうこと（候補）: シートを今後も「控え」として書き続けるか、正として使い続けるか／公開 URL の名前／社外から見るか／癖 1〜3 を直すか／切り替えの日時。
