# 画面の移植メモ（GAS → VPS）

GAS の `gas/index.html`・`gas/styles.html`・`gas/app.html` を、静的ファイル 3 つに移した。
見た目と使い勝手は GAS 版のままにし、変えたのは下の表のところだけ。

| VPS 版のファイル | GAS 版の元 |
|---|---|
| `static/index.html` | `gas/index.html` |
| `static/styles.css` | `gas/styles.html`（`<style>` の中身をそのまま。末尾に `.dateLockNote` だけ足した） |
| `static/app.js` | `gas/app.html`（`<script>` の中身） |
| （移さない） | `gas/autosave.html`（癖 6。読み込まれているが使われていない） |

## 変えたところと理由

### 動かす場所が変わったための変更

| 何を | どう変えたか | 理由 |
|---|---|---|
| サーバー呼び出し `gas(method, ...args)` | 中身だけを `fetch('/api/rpc/' + method, {method:'POST', body: JSON.stringify({args})})` に置き換えた。戻り値の JSON（`{ok:true,...}` など）はそのまま返す | `google.script.run` が無い。呼ぶ側のコードは変えずに済む |
| HTTP 401 | 書き込み（`saveBoardOverride`・`upsertNote`・`setDaySetting`）なら呼び出しを `sessionStorage`（キー `leader.pendingWrites`）に退避し、`/auth/login?next=<今の URL>` へ移る。ログインし直して画面を開くと、24 時間以内・同じメールの退避分を送り直してから読み直す。送る前に、サーバーの更新日時（getBootstrap の `board_updated_at`・`notesUpdatedAt`・`daySettingsUpdatedAt`）が退避した時刻より新しければ送らない（後の保存を古い値で上書きしない。件数をトーストで出す）。備考の自動保存の失敗もトーストで出す | ログイン切れで書いた内容を失わないため（スキル `07-pitfalls.md` 罠 20）。楽観的更新で閉じたモーダルや、備考の自動保存の分が対象 |
| 401 以外の HTTP エラー・通信エラー | エラーの文を持つ `Error` で reject（GAS の withFailureHandler と同じ）。呼ぶ側のトースト・alert・元に戻す処理はそのまま | 今の扱いと同じにするため |
| ログイン画面へ移る途中 | トーストと「読み込みエラー」の alert を出さず、読み込み中の表示を残す | 一瞬エラーが見えて移るのを避ける |
| `<?!= include_('styles') ?>` | `<link rel="stylesheet" href="styles.css">` | テンプレートが無い |
| `<?!= include_('app') ?>` | `<script src="app.js"></script>`（インラインの script・on 属性は無い） | nginx の CSP `script-src 'self'` |
| 社内ポータルへのリンク `<?= PORTAL_URL ?>` | 起動時に `GET /api/config` の `portalUrl` を入れる。読めないときに備え、GAS 版と同じ URL を初期値にしてある | テンプレート変数が無い |
| `<base target="_top">`・リンクの `target="_top"` | 外した（同じタブで移る） | iframe の中ではなくなったため。動きは同じ |

### 直す癖（`docs/vps-migration/01-decisions.md`）

| 癖 | 画面の変更 |
|---|---|
| 1 日時・状態を変えても保存されない | 編集モーダルの日付・開始・終了時刻は常に表示だけ（日付欄は disabled、時刻欄は `disabled` クラス）。下に小さく「日時の変更は Google カレンダーで行ってください。」を出す（複数日の予定は「期間: 開始日 〜 最終日。」を前に付ける）。状態（`f_status`）の欄を消した（表示順の欄は 2 列の左半分のまま）。保存で送るのは board_ の項目（`gcal_event_id, board_title, board_location, board_memo, type, display_order`。pin は癖 12 で送らない）。楽観的更新でも日付・時刻は触らない。日付欄の change の受け口は要らなくなったので外した |
| 4 複数日の予定が開始日にしか出ない | 予定の `end_date`（無い・`date` 以前なら単日）を見て、開始日〜最終日のボード内のすべての日に出す。2 日目以降は件名の前に「（続き）」。並びはサーバーの順（開始日順）のまま |
| 5 過去一覧が使えない | 「読み込み」で `listArchive(月キー)` を呼び、表（日付・時刻・種別・件名・場所・状態）に出す。時刻は終日なら「終日」、それ以外は「開始–終了」。種別はマスタの名前（無ければコード）。状態は `is_deleted` が真なら「削除」、ほかは空。`end_date` があれば日付欄を「開始 〜 最終」にする。0 件なら「この月の予定はありません」。失敗はトースト |
| 12 保存でカレンダーの値が書き足しに写る（レビューで追加） | 件名・場所がカレンダーの値（`gcal_title`・`gcal_location`）と同じなら空で送る（空＝カレンダーの値を使う）。メモの欄（`f_memo`）は `board_memo` だけを出して編集し、カレンダーの説明（`gcal_description`）はモーダル上部の `gcalSourceInfo`（「Googleカレンダーの元情報」）に読むだけで出す（GAS 版は `memo`＝書き足しと説明をつないだ文を欄に入れていたため、保存のたびに説明が書き足しへ写っていた）。`pin` は送らない（ピンの欄が無いのに `pin:false` を送り、ほかの人が付けたピンを外していた） |
| 6 autosave | 移さない（`styles.css` の `.save-status` と、モーダルの空の `#saveStatus` は見た目を変えないため残した） |
| 13 過去一覧の「読み込み」ボタンが見えない | `styles.css` で `.drawer__panel .btn` だけ濃い文字・薄い灰色の地にした（ヘッダーの `.btn` は白文字のまま） |

### 判断して決めたこと（ディレクターの確認がほしい）

- **予定の上の色の線は、マスタ（`masters.types`）の色にした。** GAS 版は CSS の固定色（`.type-MEET` など）で、`typeColor()` は使っていなかった。指示どおりマスタから引き、マスタに無いコード（空・`MEETING` など）は `#374151`。マスタの色が CSS の固定色と違う種別は、線の色が変わる。GAS 版の色に戻すなら `createEventText_` の `block.style.setProperty('--typeColor', ...)` の 1 行を消す。
- **複数日の予定の 2 日目以降を押したとき、出勤日／休日のボタンは押したセルの日付に効く。** 開始日の予定・単日の予定では今と同じ（予定の日付）。モーダルの日付欄は予定の開始日を出す。
- 時計型タイムピッカーのコードと見た目はそのまま残したが、日時が表示だけになったので、モーダルからは開かない。
- 編集できるかの判定（`applyEditability`）は、今と同じく予定の開始日で行う。

## サーバー（担当 F）に頼ること

- `getBootstrap` の `events` に `end_date`（終日は最終日、時刻ありは終了日、単日は `date` と同じ）を足す。足さなくても単日として動く。
- `listArchive(monthKey)` は `{ok:true, events:[{date,start_time,end_time,is_all_day,type,title,location,memo}]}`。削除済みも出すなら `is_deleted: true` を付けると「削除」と出る。任意で `end_date`。
- `GET /api/config` は `{portalUrl}`。ログイン前に 401 を返すなら、画面はログインへ移る。
- 401 の本文は何でもよい（画面は状態コードだけを見る）。401 以外のエラーは本文の `error` を文として使う。
- GAS 版は `XFrameOptionsMode.ALLOWALL`（どこからでも iframe に入れられた）。nginx の CSP は `frame-ancestors 'self'` の前例。社内ポータルが iframe で開いていないか、切り替えの前に確かめる。

## 確かめたこと

- `node --check vps-app/web/static/app.js`: 構文エラー無し。
- `python vps-app/web/dev/mock_server.py`（見本サーバー。nginx と同じ CSP を付ける）に対し、ヘッドレスの Edge で開いて確かめた（2026-12-03）。
  - ヘッダー（ログイン・基準月・編集範囲・権限・最終同期）、ポータルのリンクが `/api/config` の値になる。
  - 3 日間の終日予定が 3 つの日に出て、2 日目以降が「（続き）東京出張」。日をまたぐ時刻ありの予定、月をまたぐ予定（12/31〜1/2）も同じ。
  - マスタに無い `MEETING` と空の種別は `#374151` の線。
  - 予定を押すと「BOARD編集」が開き、日付・時刻は変えられず、注記が出て、状態の欄が無い。時刻を押しても時計は開かない。保存で送る項目は board_ の 7 つだけで、ボードの件名がすぐ変わる。
  - 複数日の 2 日目で「休日に設定」→ `setDaySetting(押した日, 'HOLIDAY', '')`。
  - 日付の見出しを押すと「日付設定」モーダル（保存ボタン無し）。
  - 過去一覧で 2026-10 を読み込み → 2 行（「会議」「終日・MEETING・削除」）。
  - GCal同期 → 「同期完了（新規:1 更新:2）」。500 → エラーのトースト。
  - 備考の自動保存が 401 → `/auth/login?next=%2F` へ移り、退避分を開き直したときに送り直し、退避を消す。
- 実機（スマホ）とステージングの本物の API ではまだ確かめていない。
