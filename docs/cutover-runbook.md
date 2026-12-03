# 社長スケジュール 本番切り替えの手順書（2026-12-03 夜）

- 依頼: 今泉オーナー「今晩のうちに本番との入れ替え、社内ポータルサイトに出すところまで」（2026-12-03 22:23）。
- 新 URL: `https://leader.lineworks-local.net`（VPS `srv1508169` の `/opt/leader`）。
- 本番シート: `1yml6-ty7NkD0AheNUwWAKwddt6Nhz-2KktJ8v3i38-I`（社長予定表）。GAS: `16eHZ7rB…`（コンテナ）。
- 本番の Web アプリのデプロイ: `AKfycbxbDymC-1_yOk6h…`（切り替え前は版 39）。戻すときはこの版に戻す。
- 戻せる期間: 前例どおり 5 営業日（〜2026-12-10）。シートは行単位でほぼ即時に書かれるので、戻した GAS はそのまま最新から動く。

| # | 手順 | 確かめ | 戻す範囲 |
|---|---|---|---|
| 0 | `ssh lineworks-vps-user hostname` | `srv1508169` | — |
| 1 | VPS の api・worker を止める（ステージングのデータに書かせない） | api・worker が exited | `docker compose start api worker` |
| 2 | GAS へ `Cutover.gs` と `Code.gs` の守りを送る（Apps Script API の updateContent）→ 版を作る → 本番デプロイを新しい版へ | 返事の versionNumber。印が無い間は今と同じ動き | デプロイを版 39 に戻す |
| 3 | GAS エディタで `showMigrationMode` → `enterMigrationModeForLeader` | 01_Settings に `vps_migrated_to_url`、同期トリガー 0 件、`/exec` が移転のお知らせ | `exitMigrationMode` |
| 4 | 本番シートの控え（Drive の files.copy、名前「【切替前の控え】社長予定表 2026-12-03」） | コピーの ID とタブの行数 | — |
| 5 | DB を `pg_dump -Fc` で `/opt/leader/cutover/` に控える | 1KB 超 | — |
| 6 | `.env` を `.env.before-cutover` に控え、`APP_ENV=production` | grep で値だけ | 控えを戻す |
| 7 | `migrate_from_sheets --source sheets --dry-run` → `--truncate` で本番実行。sessions・audit_log も空にする | `verifyProblems: []`、件数がステージングの移行と同じ、移行済みの印 | 5 のダンプを戻す |
| 8 | api だけ起動 | healthz が `production`、safety のログが本番シート | api を止めて C へ |
| 9 | worker を起動 | 行の反映が関所を通り、種別の書き直し（MEETING→MEET 28 行、空 93 行）が本番シートに入る。照合（check）が差 0 | worker を止めて C へ |
| 10 | 癖 9・10: `cutover_sheet_fixes plan` → `apply-header`、01_Settings の種別マスタに TRAVEL・HOLIDAY の行を足す | 5 行目が新しい見出し、マスタ同期の件数 +2 | 見出しは戻しても GAS は困らない |
| 11 | 画面で確認（オーナーのアカウント）。古い `/exec` → お知らせ → 新しいアプリ | 予定・書き足し・備考が今と同じ | — |
| 12 | 社内ポータルの行き先を新 URL に（上田さんと相談） | ポータルから新アプリが開く | 元の `/exec` に戻す |

## 戻し方（C）

1. VPS の worker の反映が済んでいる（`row_sync status` の pending 0）ことを見てから、api・worker を止める。
2. GAS エディタで `exitMigrationMode`（印を空にし、同期トークンを空にし、1 分トリガーを作り直す）。
3. 本番デプロイは新しい版のままでよい（印が無ければ今までと同じ動き）。気になるなら版 39 に戻す。
4. ポータルの行き先を元の `/exec` に戻す。
