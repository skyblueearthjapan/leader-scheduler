# 社長スケジュール VPS 版 実装仕様

- 2026-12-03 担当 F（土台）が作成。決定事項は `docs/vps-migration/01-decisions.md`、調べた事実は `00-investigation.md` が正。
- 担当: **F**＝土台（設定・DB・ログイン・委任・安全装置・RPC の口・worker の骨組み・nginx・compose）、**U**＝画面（`vps-app/web/static/`。完了）、**C**＝カレンダー同期と業務 RPC、**D**＝シート反映・マスタ同期・移行道具・照合。
- 形（関数名・引数・戻り値・表と列）を変えるときは、ディレクターに言ってからこの文書を直す。

## 1. 名前と置き場（確定値）

| もの | 値 |
|---|---|
| アプリ名 | `leader` |
| VPS の置き場 | `/opt/leader`（`vps-app/` の中身を直置き） |
| URL | `https://leader.lineworks-local.net` |
| Cloudflare Tunnel | `leader-vps`（→ `http://web:80`） |
| OAuth クライアント | `Leader Scheduler (VPS)`。リダイレクト URI は `/auth/callback` と `/auth/google-delegate/callback` |
| compose の名前 | `leader`。コンテナ `leader-db`・`leader-api`・`leader-worker`・`leader-web`・`leader-cloudflared`・`leader-backup`、ボリューム `leader-pgdata` |
| docker ネットワーク | `leader-net`、サブネット **`10.97.0.0/24`**、web の固定 IP **`10.97.0.10`**、`FORWARDED_ALLOW_IPS=10.97.0.10`（10.95 は日報、10.96 は外出記入板が使用・予約済み） |
| DB | PostgreSQL 16、DB 名・ユーザー `leader`。試験は SQLite（メモリー） |
| 本番スプレッドシート | `1yml6-ty7NkD0AheNUwWAKwddt6Nhz-2KktJ8v3i38-I`（`app/config.py` の定数だけに書く） |
| 読むカレンダー | `president@lineworks-local.info`（読むだけ） |
| 委任の持ち主 | `imaizumi@lineworks-local.info`（GAS の持ち主）。スコープ `openid email spreadsheets calendar.readonly` |
| 常に admin | `BOOTSTRAP_ADMINS`＝`imaizumi@lineworks-local.info` |
| GAS の scriptId | `16eHZ7rB0NOlLEdJILrs-SHFlHCOjiDCMhNv2QMXlAhD_1jPlslh0BlAT`（staging に使わせないための照合だけ） |

## 2. ファイルと担当

`vps-app/` の下。F が置いた「呼べる最小の形」のファイルは、担当が中身を書き換える（関数の形は 8 章の表のとおり）。

| ファイル | 担当 | 中身 |
|---|---|---|
| `docker-compose.yml`・`.env.example`・`.gitignore`・`.gitattributes` | F | 構成と環境変数の見本 |
| `api/Dockerfile`・`requirements*.txt`・`pytest.ini`・`alembic.ini` | F | イメージ（base／test／runtime） |
| `api/alembic/versions/0001_initial_schema.py` | F | 全表を create_all（一度出したら書き換えない。変更は 0002 以降） |
| `api/app/config.py`・`constants.py` | F | 設定（fail-closed）とシートの定数 |
| `api/app/db.py`・`models.py` | F | DB と表（5 章）。列を足すときは F に言う |
| `api/app/auth.py`・`google_delegate.py` | F | Google ログイン・セッション・委任 |
| `api/app/permissions.py`・`masters.py` | F | 権限（02_Users）とマスタ（01_Settings）の読み方 |
| `api/app/safety.py`・`services/write_gate.py` | F | 安全装置と書き込みの関所（9 章） |
| `api/app/rpc.py`・`audit.py`・`serialize.py`・`timeutil.py` | F | RPC の口（3 章）・監査・時刻 |
| `api/app/sheet_queue.py` | F | 行の反映の待ち行列（outbox）に積む口 |
| `api/app/services/sheets_api.py`・`calendar_api.py` | F | Google API の口（書き込みは安全装置を通す） |
| `api/app/main.py`・`worker.py` | F | 入口と worker（スレッド・予定の登録） |
| `api/app/domain/register.py` | **C** | 画面の RPC 8 本の中身（4 章） |
| `api/app/services/calendar_sync.py` | **C** | カレンダー → DB の同期（6 章） |
| `api/app/services/row_sync.py` | **D** | DB → シートの行の反映（7-1） |
| `api/app/services/master_sync.py` | **D** | 01_Settings・02_Users の取り込み（7-3） |
| `api/app/services/reconcile.py` | **D** | 毎晩の照合（7-4） |
| `api/tools/` | **D** | 移行・照合・切り替えの道具（`python -m tools.<名前>`） |
| `api/tests/` | 全員 | `conftest.py` は F。各担当は自分の試験を足す |
| `web/nginx.conf` | F | 画面は `web/static` を `/usr/share/nginx/html` に置いて nginx が返す |
| `web/static/`・`web/PORTING-NOTES.md` | U | 画面（vps-migration ブランチに取り込み済み） |
| `backup/`・`cloudflare/`・`docs/RUNBOOK.md` | F | バックアップ・Tunnel 登録・運用手順 |

## 3. RPC の口（担当 F。画面の `app.js` の gas() と確定済み）

- `POST /api/rpc/<name>`、本文 `{"args":[...]}`（配列だけも受ける）。引数は GAS と同じ並びの位置引数。足りない引数は None、余りは捨てる。
- **成功: 200、本文は GAS の戻り値そのもの（包まない）**。業務エラーは業務関数が `RpcError("文")` を raise → 200 `{"ok":false,"error":"文"}`、DB の書き込みは戻す（GAS の各関数が catch して `{ok:false,error:e.message}` を返していたのと同じ）。
- 401 `{"ok":false,"error":...,"login":"/auth/login"}`（未ログイン。画面は `/auth/login?next=` へ移る）、403 `{"ok":false,"error":"FORBIDDEN"}`（admin 関数を admin 以外が呼んだ、または別サイトの Origin）、404 知らない関数、415 JSON でない、413 256KB 超え、400 形の誤り、501 登録前、500 想定外（中身は出さない）。
- 書く関数（`write=True`）は `audit_log` に記録（戻り値が `ok:false` なら失敗として）。`X-Idempotency-Key` があれば同じ結果を返し直す。
- `GET /api/config`（ログイン必須）→ `{"ok":true,"portalUrl":PORTAL_URL,"env":"staging"|"production"}`。
- `GET /auth/me` → `{ok,email,name}`／401。`GET /healthz` → `{"ok":true,"env":...}`。`?detail=1` は admin だけ詳細（行の反映の待ち・関所・最後のカレンダー同期）。

## 4. 画面の RPC（担当 C）

閉じたリスト: 画面用 `getBootstrap`・`saveBoardOverride`・`upsertNote`・`setDaySetting`・`manualSyncNow`・`listArchive`、管理者だけ `resetAndResync`・`diagnoseGcalSync`。GAS の `clearAllEvents`・`syncFromGcalToSheet`・`setupGcalSync`・`installGcalSyncTrigger` などは出さない（癖 7）。

権限: `permissions.role_for`（02_Users の 6 行目から、メール一致の最初の行。C 列が `FALSE` なら viewer、ロールが viewer/editor/admin 以外も viewer、登録なしは viewer、`BOOTSTRAP_ADMINS` は常に admin）。編集は editor・admin。編集できる範囲は今月 1 日〜（今月＋編集できる月数−1）の末日（GAS の `assertCanEditDate_`）。基準月は常に今月（Asia/Tokyo。01_Settings の B5 は使わない）。編集できる月数は B6（空・0 は 2）。

| 関数 | 引数 | 戻り値（GAS と同じ。追加は太字） | 権限・誤り |
|---|---|---|---|
| `getBootstrap()` | なし | `{ok, user:{email,role}, settings:{tz,baseMonth,editableMonths}, masters:{types:[{code,label,color,sort}],statuses:[{code,label,sort}]}, range:{fromISO,toISO}, events:[...], notes:{monthKey:text}, daySettings:{iso:type}, syncStatus:{enabled,lastSyncAt,calendarId}}` | 誰でも |
| `saveBoardOverride(payload)` | `{gcal_event_id, board_title, board_location, board_memo, type, display_order, pin, hidden}` | `{ok:true, gcal_event_id}` | editor。`INVALID: gcal_event_id が必要です`、`NOT_FOUND: 対象イベントがありません`、`OUT_OF_EDITABLE_RANGE: 当月＋翌月のみ編集可能です`、`FORBIDDEN` |
| `upsertNote(monthKey, text)` | `'YYYY-MM'`, 文字 | `{ok:true}` | editor。`INVALID_MONTH`、`OUT_OF_EDITABLE_RANGE` |
| `setDaySetting(dateISO, type, memo)` | `'YYYY-MM-DD'`, `'WORKDAY'`/`'HOLIDAY'`/`''`, 文字 | `{ok:true, action:'removed'|'updated'|'created'}` | editor。`type=''` は解除（**VPS は行を消さず type と memo を空にする**） |
| `manualSyncNow()` | なし | `{ok:true, created, updated}`（0 件なら GAS は `{ok:true, imported:0}`）／`{ok:false, error:'SYNC_DISABLED'|'CALENDAR_ID_NOT_SET'|'LOCK_TIMEOUT'|'NOT_MIGRATED'}`。**ほかの失敗の詳細は editor 未満には `SYNC_FAILED` だけ** | 誰でも（読むだけで害がない）。**鍵を待たない。読み直しは 20 件まで。nginx で 1 分 6 回** |
| **`listArchive(monthKey)`** | `'YYYY-MM'` | `{ok:true, events:[{date,end_date,start_time,end_time,is_all_day,type,title,location,memo,is_deleted}]}`。**削除済みも返し is_deleted を付ける**。並びは getBootstrap と同じ | 誰でも（読むだけ）。`INVALID_MONTH`（癖 5） |
| `resetAndResync()` | なし | `{ok:true, cleared, synced}` | admin（403）。DB の events を消して全件取り直し、シートの行は row_sync が書き直す |
| `diagnoseGcalSync()` | なし | `{settings:{calendarId,enabled,lastSyncAt}, issues:[...], calendarAccess, ok}` | admin（403） |

`getBootstrap` の `events` の各要素（GAS と同じキー＋`end_date`）: `gcal_event_id, event_id, date, end_date, start_time, end_time, is_all_day, title, location, memo, gcal_title, gcal_location, gcal_description, board_title, board_location, board_memo, type, display_order, pin, gcal_status, _row`。

- `title`＝board_title が空でなければそれ、空なら gcal_title（location も同じ）。`memo`＝board_memo と gcal_description を `'\n――――\n'` でつなぐ（片方だけならそれだけ）。`event_id`＝gcal_event_id。`_row`＝sheet_row。
- **`end_date`**（U の依頼）: 終日は GCal の `end.date` の前日、時刻ありは終了の日付（Asia/Tokyo）、単日は `date` と同じ。`YYYY-MM-DD`。
- 範囲 `range` に入る予定: 削除・hidden でないもので、`date <= toISO` かつ `end_date >= fromISO`（癖 4: 画面が end_date を使って全日に出す）。
- 並び: date → pin（true が先）→ 終日が先 → display_order（空は後）→ start_time（空は `'99:99'`）。

## 5. DB の表（担当 F。`app/models.py`）

すべて `row_version`（書くたびに +1）を持つ表は、書いたら `sheet_queue.enqueue_*` で outbox に積む。`sheet_row` はシートの行番号（1 から。未反映の新しい行は NULL）。`cell_kinds` は取り込んだときのセルの型（JSON 文字。row_sync が同じ型で書き戻す）。

### 5-1 events（03_Events。見出し 5 行目、データ 6 行目から、A〜U の 21 列）

| 列 | シート | 中身 |
|---|---|---|
| `gcal_event_id` PK | A | GCal の id（singleEvents の展開後の id） |
| `date` | B | 開始日（Date） |
| `start_time`・`end_time` | C・D | `'HH:mm'`（文字の書式 `@`。終日は空） |
| `is_all_day` | E | |
| `gcal_title`・`gcal_location`・`gcal_description` | F・G・H | カレンダーの値（C だけが書く） |
| `gcal_updated` | I | GCal の updated（文字のまま） |
| `gcal_status` | J | confirmed／tentative／cancelled |
| `gcal_is_deleted` | K | |
| `board_title`・`board_location`・`board_memo` | L・M・N | ボードでの書き足し（saveBoardOverride だけが書く） |
| `type` | O | 種別コード |
| `display_order` | P | 整数／NULL |
| `pin`・`hidden` | Q・R | |
| `board_updated_at`（＋`_text`）・`board_updated_by` | S・T | |
| `gcal_imported_at`（＋`_text`） | U | |
| `end_date` | （DB だけ） | 4 章の end_date |
| `last_seen_at` | （DB だけ） | 範囲の全件取得で最後に見えた時刻（癖 3） |
| `created_at`・`updated_at`・`row_version`・`sheet_row`・`cell_kinds` | （DB だけ） | |

### 5-2 そのほかの業務の表

| 表 | シート | 列 |
|---|---|---|
| `notes` | 05_Notes（A 月キー・B 備考・C 更新日時・D 更新者、2 行目から） | `month_key` PK, `note`, `updated_at`(+`_text`), `updated_by`, `row_version`, `sheet_row`, `cell_kinds` |
| `day_settings` | 04_DaySettings（A 日付・B 種別・C メモ・D 更新日時・E 更新者、2 行目から） | `date` PK, `type`（`''` は解除済み）, `memo`, `updated_at`(+`_text`), `updated_by`, `row_version`, `sheet_row`, `cell_kinds` |
| `sync_state` | 01_Settings の B 列（`gcal_last_sync_at` だけ） | `key` PK, `value`, `updated_at`, `row_version`, `sheet_row`。`sheet_settings_read_at`・`calendar_last_error`・**`migration_completed_at`（移行の道具が成功したときだけ書く。無い間は calendar_sync・row_sync・reconcile・manualSyncNow・resetAndResync が動かない）** は DB だけ |
| `sheet_settings` | 01_Settings の A2:B（取り込み。シートが正） | `sheet_row` PK, `key`, `value`（JS の String() の形）, `value_kind` |
| `event_types` | 01_Settings の 13 行目〜（A コード・B 名前・C 色・D 並び・E 有効） | `sheet_row` PK, `code`, `label`, `color`, `sort_text`, `enabled_text` |
| `event_statuses` | 01_Settings の 25 行目〜（A〜D） | `sheet_row` PK, `code`, `label`, `sort_text`, `enabled_text` |
| `sheet_users` | 02_Users の 6 行目〜（A メール・B ロール・C 有効） | `sheet_row` PK, `email`（小文字）, `role`, `enabled_text` |

### 5-3 仕組みの表

| 表 | 中身 |
|---|---|
| `outbox` | 行の反映の待ち。PK (`table_name`, `pk`)。`desired_version`・`synced_version`・`synced_values`・`state`（ok／retry／blocked）・`attempts`・`next_try_at`・`last_error`・`first_dirty_at`・`last_synced_at`・`seq` |
| `sessions` | ログイン（クッキーの SHA-256） |
| `google_credentials` | 委任のリフレッシュトークン（Fernet で暗号化） |
| `idempotency_keys` | 冪等キー（24 時間） |
| `job_runs` | worker の予定の記録（kind=`schedule:<名前>`、30 日で消す） |
| `audit_log` | 書く RPC の記録（`user_email`・`fn`・`target_ids`・`ok`・`error`。消さない） |

## 6. カレンダー同期（担当 C。`services/calendar_sync.py`）

- `sync_once(db, *, reason)`: `reason` は `schedule`／`manual`／`reset`。同時に 2 本走らないよう `pg_advisory_xact_lock(SYNC_LOCK_KEY)`（取れなければ manual は `{ok:false,error:'LOCK_TIMEOUT'}`）。
- 01_Settings（`sheet_settings`）の `gcal_sync_enabled` が TRUE でなければ `SYNC_DISABLED`、`gcal_calendar_id` が空なら `CALENDAR_ID_NOT_SET`。読むカレンダーは `safety.assert_readable_calendar` を通る 1 つだけ。
- 範囲: 今月 1 日 − `gcal_range_margin_days`（既定 7）日 〜 再来月の margin 日（GAS の `new Date(y, m + 1, marginDays)` と同じ）。
- **癖 2**: `syncToken` を使わず、毎回範囲の全件（`showDeleted=true`、`singleEvents=true`）を `CalendarApi.list_events` で読む。
- **癖 3**: 範囲の全件に出てこなかった DB の予定（範囲内・削除でない）は `CalendarApi.get_event` で読み直し、日付・削除を直す（404/410 は削除）。`last_seen_at` で見分け、**30 分より古い行だけ**を読み直す（毎回同じ行を読まない）。404/410 以外の失敗は記録して残りを続ける（失敗した予定は次の回）。**カレンダーを読む間は DB を読むだけにし、書くのは読み終えた後。`last_seen_at` は確定の直前に 1 回の UPDATE。**
- **移行済みの印**（`sync_state.migration_completed_at`）が無ければ何もしない（`NOT_MIGRATED`。sync_state にも書かない）。
- 変換は GAS の `buildGcalPatch_` と同じ（終日は start.date、時刻ありは Asia/Tokyo の日付と `HH:mm`）。gcal_ 列と `end_date` だけを書き、board_ 列は触らない。新しい予定は `type`＝`classify_event_type`（**癖 10**: 会議系は `MEET`。GAS の正規表現の順は `calendar_sync._RULES`）。
- 変わった行は `sheet_queue.enqueue_event_row`。終わったら `sync_state` の `gcal_last_sync_at` を `timeutil.iso_utc_z(now)` にして `enqueue_setting_cell`。
- 戻り値は `{ok, created, updated}` に内訳（`deleted`・`refetched`・`skipped`）を足したもの。commit は呼び出し側（worker は `run_scheduled`、RPC は rpc.py）。

## 7. シート側（担当 D）

### 7-1 行の反映（`services/row_sync.run_once(session_factory, limit=50)`）

- outbox の `desired_version > synced_version` を `seq` 順に最大 limit 件。`write_gate.check` が通らなければ何も書かず、理由を返す。
- DB の今の値でシートの同じ行の、変わった列だけを `updateCells`（`start` を指定）で書く。新しい行は「どれかの列に値がある最後の行」の次（足りなければ `appendDimension`）。`sheet_row` を DB に書き戻す。
- 03_Events の C・D 列は文字の書式（`@`）、日付は日付の値（`DB_SHEET_TIMEZONE`）。01_Settings は `SheetsApi.write_setting_value`（A 列のキーを読んで照合してから B 列 1 セル）。
- 書き終えたら `synced_version` と `synced_values` を更新。失敗は `retry`（間をあけて）、安全装置に止められたら `blocked`。

### 7-2 day_settings の解除

GAS は `deleteRow` で行を消すが、VPS は行を消さない（`deleteDimension` は使えない）。B〜E を空にする。読むとき（GAS も VPS も）種別が空の行は無いものとして扱う。

### 7-3 マスタの取り込み（`services/master_sync.sync_masters(db)`。5 分ごと）

01_Settings の A2:B（`sheet_settings`）、13 行目〜の種別（`event_types`）、25 行目〜の状態（`event_statuses`）、02_Users の 6 行目〜（`sheet_users`）を丸ごと置き換える。読めた時だけ `sync_state.sheet_settings_read_at` を今にする（write_gate が使う）。読めない・空なら置き換えない。

### 7-4 照合（`services/reconcile.run(session_factory, *, check_only)`。毎日 2:10）

03・04・05 の全行と DB を比べ、違いを数える。`check_only=False` なら違う行を outbox に積み直す。切り替えの直後の「差 0」の確かめにも使う。

### 7-5 移行の道具（`tools/`）

- シートの今の行を DB に取り込む（`sheet_row` と `cell_kinds` を付ける）。
- **癖 10**: マスタに `TRAVEL`・`HOLIDAY` が無ければ、オーナーに見せてから 01_Settings に足す（シートが正なので、足すのは人か GAS 側の作業。VPS のコードからは書かない）。既存の `type='MEETING'` の 28 行を `MEET` に直す。
- **癖 11**: 種別が空の 93 行は自動分類で埋める。ただし board_ 列に値がある・`board_updated_at` がある行（画面で書き換えた行）は除く。
- **癖 9**: 切り替えのとき 03_Events の 5 行目の見出しを今の列の意味（A `gcal_event_id` 〜 U `gcal_imported_at`）に書き直す。見出し行は `safety` の行単位の書き込みでは書けないので、切り替えの手順（人が見て）で行う。
- 移行の道具は、差 0 で終えたときだけ移行済みの印（`sync_state.migration_completed_at`）を書く。05_Notes の同じ月キーの行は、更新日時が一番新しい行（同じなら下の行）を使う。
- `tools/backfill_calendar.py`: 移行の後に 1 回だけ、シートにある最も古い日付〜同期の範囲の前を取り直し、end_date と削除を直す（board_ 列は触らない。シートへは変わった行だけ積む）。
- GAS 側の移転モードは `gas/Cutover.gs`（`enterMigrationMode(url)`・`exitMigrationMode()`。持ち主だけ。切り替えの日まで本番へ push しない）。

## 8. 担当をまたぐ関数（形の約束）

| 関数 | 引数 | 戻り値 | 作る | 使う |
|---|---|---|---|---|
| `services.calendar_sync.sync_once(db, *, reason)` | Session、`'schedule'`/`'manual'`/`'reset'` | `{ok, created, updated, deleted, refetched, skipped}`／`{ok:false, error}` | C | C（RPC）、worker |
| `services.calendar_sync.classify_event_type(title, description)` | 文字、文字 | 種別コード | C（F が GAS どおりに置いた） | D（移行道具） |
| `services.calendar_sync.register_worker()` | なし | なし | C | worker |
| `services.row_sync.run_once(session_factory, limit=50)` | sessionmaker | `{ok, written, skipped, blocked, gate}` | D | worker（2 秒ごと） |
| `services.master_sync.sync_masters(db)` | Session | `{ok, counts, changed}` | D | worker、tools |
| `services.reconcile.run(session_factory, *, check_only=True)` | | `{ok, checkOnly, diffs, tabs}` | D | worker、tools |
| `sheet_queue.enqueue_event_row(db, event_id)` | Session、文字 | 新しい desired_version | F | C |
| `sheet_queue.enqueue_note_row(db, month_key)` | Session、`'YYYY-MM'` | 同上 | F | C |
| `sheet_queue.enqueue_day_setting_row(db, day)` | Session、date | 同上 | F | C |
| `sheet_queue.enqueue_setting_cell(db, key)` | Session、`'gcal_last_sync_at'` だけ | 同上 | F | C |
| `sheet_queue.pending_count(db)`・`is_synced(db, table, pk, version)` | | 整数／真偽 | F | D、main |
| `write_gate.check(db, settings, now)` | | `(通すか, 理由)` | F | D |
| `write_gate.status(db, settings, now)` | | `{allowed, reason, settingsReadAt, migratedToUrl}` | F | main、C（診断） |
| `masters.get_masters(db)`・`setting_value(db, key)`・`editable_months(db)`・`sync_status(db)` | | GAS と同じ形 | F | C |
| `permissions.role_for(db, email, settings)`・`can_edit`・`is_admin` | | | F | C、main |
| `timeutil.base_month(now)`・`add_months`・`month_first_day`・`month_last_day`・`iso_utc_z` | | | F | C、D |
| `CalendarApi.for_db(db).list_events(cid, *, time_min, time_max)`・`get_event(cid, eid)`・`probe(...)` | | 予定の dict の配列／dict／None | F | C |
| `SheetsApi.for_db(db)` の `batch_get_values`・`read_both`・`batch_update(..., tab, purpose)`・`append_rows`・`write_setting_value` | | | F | D |
| `rpc.register(name, handler, *, write, admin, target_arg)`・`RpcError(文)`・`RpcContext(db, user, settings, now, role, can_edit, is_admin)` | | | F | C |
| `worker.register_schedule(name, *, task, every_minutes=None, at=None, run_at_startup=False)` | task は `task(session_factory) -> dict` | | F | C、D |

## 9. 安全装置と書き込みの関所（担当 F）

- 設定は fail-closed（`app/config.py`）: 必須の値が欠けている、`PROD_SPREADSHEET_ID`・`GCAL_CALENDAR_ID` がコードの定数と違う、staging で `STAGING_SPREADSHEET_ID` が空か本番と同じ、`PUBLIC_ORIGIN` が https でない、`PORTAL_URL` が https でない、などは起動しない。
- 書けるスプレッドシートは環境に 1 つ（production は本番、staging はステージングのコピー）。**production 以外は本番のシート ID に書けない**（`safety.assert_writable`）。
- 書けるタブ: `03_Events`・`04_DaySettings`・`05_Notes`（行単位。見出しの行＝03 は 1〜5 行目、04・05 は 1 行目は不可。癖 9 の道具だけ `allow_header_rewrite=True` と ID の手入力で 03 の 5 行目を書ける）と `01_Settings` の B 列 1 セル（`gcal_last_sync_at` の行だけ。その行は DB に写したシート（`sheet_settings`）から決め、要求の行と違えば止める。B5〜B7 は不可。書く前に A 列のキーを読んで照合）。`02_Users` とマスタの行は読むだけ。
- 使える書き方: `batchUpdate` の `updateCells`（`start` 指定）と `appendDimension`（行）だけ。`values.update`・`append`・`clear`・`deleteDimension`・`insertDimension` は使わない。
- カレンダーは `GCAL_CALENDAR_ID` を GET で読むだけ。Gmail・Drive は使わない。
- **write_gate**（`services/write_gate.py`）: 01_Settings が `SHEET_WRITE_GATE_MAX_MINUTES`（10）分以内に読めていること。production は、さらに 01_Settings のキー `vps_migrated_to_url` の値（末尾の `/` は除く）が `PUBLIC_ORIGIN` と同じであること。GAS に doPost が無いので、移転モードの印をシートに置く。production は、行の反映の 1 回ごとの始め（書く直前）に本番シートの `vps_migrated_to_url` を Sheets API で読み直し（`write_gate.live_check`）、違えば書かない。
- **GAS 側の約束（切り替えの担当が GAS に足す）**: `enterMigrationMode(url)` で 01_Settings に `vps_migrated_to_url` の行（無ければ足す）と URL を書き、1 分トリガーを止める（トリガーの関数も移転モードなら何もしない）。`exitMigrationMode()` で空にする。VPS は 01_Settings にキーの行を足さない。

## 10. 切り替えと戻し（骨組み。詳しくは後の段階）

1. シートの控え（Sheets API の `spreadsheets.create`＋`copyTo`、または人が「コピーを作成」）と DB のダンプを `cutover/` に置く。
2. GAS を移転モードにする（`gas/Cutover.gs` の `enterMigrationMode(url)`。1 分トリガーが止まり、書く関数は `{ok:false,error:'MIGRATED'}`、doGet は移転のお知らせ）→ VPS の `.env` を `APP_ENV=production` → **api だけ起動**して安全装置を確かめる。
3. **`docker compose run --rm worker python -m tools.migrate_from_sheets --source sheets …`** で取り込み（癖 10・11。差 0 で終えたときだけ移行済みの印を書く）→ **worker を起動**（`SKIP_DAILY_ON_STARTUP=1`）→ 03_Events の見出しを書き直す（癖 9。`tools.cutover_sheet_fixes apply-header --confirm-spreadsheet-id <ID>`）→ 過去分の取り直し（`tools.backfill_calendar`。1 回だけ）→ 照合で差 0。
   ステージングの初回は、委任の許可 → `tools.make_staging_sheet`（ID を出力するだけ）→ `.env` の `STAGING_SPREADSHEET_ID` に ID → api 再起動 → migrate（`--source sheets` はステージングでも本番シートを読むだけ。DB へ入れる）→ worker 起動（`vps-app/docs/RUNBOOK.md`）。
4. 社内ポータルのリンクを `https://leader.lineworks-local.net` に替える。
5. 戻すとき: worker を止めて outbox を流しきる → `exitMigrationMode()`（印を空にし、`gcal_sync_token` を空にして戻した GAS が全件を取り直すようにし、1 分トリガーを作り直す）→ ポータルのリンクを戻す。

## 11. 環境変数（`.env.example`）

| 名前 | 中身 |
|---|---|
| `APP_ENV` | `staging`／`production` |
| `PUBLIC_ORIGIN` | `https://leader.lineworks-local.net` |
| `APP_IMAGE_TAG` | イメージのタグ |
| `POSTGRES_USER`・`POSTGRES_PASSWORD`・`POSTGRES_DB` | DB（compose が `DATABASE_URL` を作る） |
| `GOOGLE_OAUTH_CLIENT_ID`・`GOOGLE_OAUTH_CLIENT_SECRET`・`ALLOWED_DOMAIN` | ログイン（社内ドメイン `lineworks-local.info` だけ） |
| `SESSION_SECRET`・`SESSION_MAX_AGE_DAYS`(14)・`SESSION_IDLE_HOURS`(168) | セッション（2026-12-03 ディレクター判断で 90 日から縮めた） |
| `BOOTSTRAP_ADMINS` | 常に admin（委任の開始もこの人だけ） |
| `FERNET_KEY`・`DELEGATE_EMAIL` | 委任 |
| `PROD_SPREADSHEET_ID`・`STAGING_SPREADSHEET_ID` | シート（staging でシートを作る前は `staging-sheet-not-created-yet`。このときはシートを読まない・書かない） |
| `GCAL_CALENDAR_ID` | 読むカレンダー |
| `PORTAL_URL` | 社内ポータル（`/api/config`） |
| `DB_SHEET_TIMEZONE` | シートの時間帯（IANA） |
| `SHEET_WRITE_GATE_MAX_MINUTES`(10)・`MASTER_SYNC_MINUTES`(5)・`CALENDAR_SYNC_MINUTES`(1) | 間隔 |
| `SKIP_DAILY_ON_STARTUP` | 1 で起動時の毎日の予定をその回だけ飛ばす |
| `FORWARDED_ALLOW_IPS` | `10.97.0.10` |
| `TUNNEL_TOKEN` | Cloudflare Tunnel |
| `BACKUPS_HOST_PATH`・`BACKUP_KEEP_DAYS` | バックアップ |
| `LEADER_NET_SUBNET`・`LEADER_WEB_IP` | `10.97.0.0/24`・`10.97.0.10` |

## 12. 受け入れ試験（素案）

ステージング（本番シートのコピー、本物のカレンダーを読む）で確かめる。

- ログイン: 社内アカウントで入れる、社外の Google アカウントは 403、ログアウトで RPC が 401。
- 権限: 02_Users の editor が編集できる、viewer と未登録は編集の操作が `FORBIDDEN`、`imaizumi@` は管理の関数を呼べる、ほかの人は 403。
- 表示: 今月と来月の予定が GAS 版と同じ並び・同じ内容で出る（同じ日に GAS 版の画面と見比べる）。複数日の予定が全日に出る（癖 4）。
- 同期: カレンダーに足した・直した・消した予定が 1〜2 分でボードに出る。範囲の外へ動かした予定が古い日に残らない（癖 3）。「GCal同期」ボタンで即時に反映。
- 書き足し: タイトル・場所・メモ・種別・並び・ピン・非表示を保存でき、再読み込みで残る。ステージングのシートの同じ行に数秒で出る。カレンダー側の値は上書きされない。
- 備考・出勤日休日: 保存・解除ができ、シートの 04・05 に出る（解除は行が残り値が空）。
- 編集範囲: 先月と再来月は `OUT_OF_EDITABLE_RANGE`。
- 過去一覧: 過去の月を選ぶとその月の予定が読むだけで出る（削除済みは印付き）（癖 5）。
- 自動分類: 会議系の新しい予定が `MEET` になる（癖 10）。
- 安全: staging の設定で本番シート ID を書こうとすると止まる（自動試験）。`/healthz` の `env` が staging。照合で差 0。
- 社内ポータルへのリンクが `PORTAL_URL` に飛ぶ。iframe で埋め込めない（CSP `frame-ancestors 'self'`）。

## 13. 意図して残す固有の文字列

- `imaizumi@lineworks-local.info`（委任の持ち主・常に admin）、`president@lineworks-local.info`（読むカレンダー）、本番シート ID と GAS の scriptId（`config.py` の定数だけ）。
- `srv1508169`（VPS の名前。RUNBOOK の確かめ）、`lineworks-local.info`／`lineworks-local.net`（社内ドメイン）。
- 自動分類の正規表現の「休」「有給」「休暇」（GAS の `classifyEventType_` のまま。業務の言葉で、ほかのアプリの値ではない）。
