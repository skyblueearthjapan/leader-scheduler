# 社長スケジュール VPS 版 運用手順（骨組み）

デプロイ・戻し・秘密の置き場の手順です。値の正は `docs/vps-migration/` と実装仕様（リポジトリ直下の `docs/vps-implementation-spec.md`）です。切り替えの手順（移転モード・流しきり・戻し）は後の段階で足します。

## 最初に確かめること（毎回）

- `ssh lineworks-vps-user "hostname"` が `srv1508169` を返すこと。違えばすぐ中止します。
- `srv1300618` には絶対に触れません（別会社の本番が同居しています）。
- 置き場は `/opt/leader`。リポジトリの `vps-app/` の**中身**をここに直置きします（`.env` も直下、権限 600）。ほかの `/opt/*` とコンテナには触れません。
- docker は `sg docker -c '...'` で動かします。
- コンテナ・ボリューム・ネットワークは `leader-` で始まるものだけを扱います（`leader-db`・`leader-api`・`leader-worker`・`leader-web`・`leader-cloudflared`・`leader-backup`、`leader-pgdata`、`leader-net` 10.97.0.0/24、web の固定 IP 10.97.0.10）。10.95 は日報アプリ、10.96 は外出記入板が使います。

## 秘密の置き場

| もの | 置き場 | 備考 |
|---|---|---|
| `.env`（DB のパスワード、OAuth の secret、SESSION_SECRET、FERNET_KEY、TUNNEL_TOKEN） | VPS の `/opt/leader/.env`（`chmod 600`） | git に入れない。見本は `.env.example`。確かめるときは秘密でない値だけを出す |
| 手元の控え | `C:\Users\imaizumi.LINEWORKS-NET\.secrets\leader\` | git の外 |
| 委任トークン（`imaizumi@lineworks-local.info` のスプレッドシート・カレンダーの閲覧） | DB の `google_credentials` 表（FERNET_KEY で暗号化） | FERNET_KEY を変えたら `/auth/google-delegate/start` から許可し直す |

## 初回の準備（ディレクターが行う。実行前にオーナーへ値を見せて一声かける）

1. `/opt/leader` を作る。Cloudflare Tunnel `leader-vps`（`leader.lineworks-local.net` → `http://web:80`）を `cloudflare/setup_tunnel.py` で作る（`--dry-run` で先に確かめる）。
2. 手元の `.env`（`.env.example` から作る）を送る: `ssh lineworks-vps-user 'umask 077; cat > /opt/leader/.env && chmod 600 /opt/leader/.env' < vps.env`
3. OAuth クライアント「Leader Scheduler (VPS)」のリダイレクト URI を登録する。
   - `https://leader.lineworks-local.net/auth/callback`
   - `https://leader.lineworks-local.net/auth/google-delegate/callback`
4. 下の「ステージングの初回の流れ」で起動する。

## ステージングの初回の流れ

移行（シート → DB）が終わるまで worker は起動しません。移行済みの印（`sync_state` の `migration_completed_at`）が無い間は、worker を起動してもカレンダー同期・行の反映・照合は何もしません（空の DB でシートの既存行を上書きしないため）が、順番でも防ぎます。

1. `.env` の `STAGING_SPREADSHEET_ID` は仮の値 `staging-sheet-not-created-yet` のままにする（このときは api だけ動き、シートを読まない・書かない）。
2. **api だけ起動**する: `sg docker -c 'docker compose up -d db api web cloudflared backup'`（`docker compose up -d api` と同じく worker は起動しない）。`/healthz` が `{"ok":true,"env":"staging"}`。
3. **委任の許可**: オーナーに、ログインしてから `https://leader.lineworks-local.net/auth/google-delegate/start` を開いてスプレッドシートとカレンダー（閲覧）を許可してもらう（未ログインで開くと 1 回目はログインだけで終わるので、もう一度開く）。
4. **ステージングのシートを作る**: `sg docker -c 'docker compose run --rm worker python -m tools.make_staging_sheet --dry-run'` の後、`--dry-run` を外して動かす。本番は読むだけで、新しいファイルを作るだけ。作ったシートの ID が出力される（`.env` は書き換えない）。
5. **.env に ID を入れる**: 出力された ID を `/opt/leader/.env` の `STAGING_SPREADSHEET_ID` に人が書く。ディレクターは同じ ID を `config.STAGING_SPREADSHEET_ID_KNOWN` に足す（本番がステージングに書かないための照合）。
6. **api を起動し直す**: `sg docker -c 'docker compose up -d api'`（設定を読み直す）。
7. **移行する**: `sg docker -c 'docker compose run --rm worker python -m tools.migrate_from_sheets --source sheets --dry-run --report-out /tmp/r.json'` で報告を見てから、`docker compose run --rm worker python -m tools.migrate_from_sheets --source sheets` を動かす。`--source sheets` はステージングでも**本番シートから読むだけ**（書かない。自動試験 `test_20_staging_migration_reads_production_without_writing` が確かめる）で、DB に入れる。差 0 で終えたときだけ移行済みの印を書く（終了コード 0）。1 か 2 なら印は無く、worker を起動しても同期は動かない。
8. **worker を起動**する: `sg docker -c 'docker compose up -d worker'`。起動ログの `schedules=` を確かめる（罠 73）。最初の `master_sync` が 01_Settings を読むと、行の反映が始まる（直した種別の O 列だけが書かれる）。
9. 必要なら過去分を 1 回だけ取り直す: `docker compose exec -T worker python -m tools.backfill_calendar --dry-run` の後、`--dry-run` を外す（end_date と削除を直す。board_ 列は触らない）。
10. 照合で差 0 を確かめる: `docker compose exec -T worker python -m app.worker run reconcile --check`。

本番の切り替えも同じ順です（api だけ起動 → `docker compose run --rm worker python -m tools.migrate_from_sheets …`（印を書く）→ worker を起動）。GAS の移転モード（`gas/Cutover.gs` の `enterMigrationMode`）に入ってから移行します。

## デプロイ（git archive 方式）

手元のリポジトリで、**コミット済みの** `vps-app/` を送ります。`vps-app/web/static`（画面）も一緒に送られ、nginx が `/usr/share/nginx/html` として返します。

```sh
cd "/d/projects/lw-format-app-management/オフィスツールセット/leader-scheduler"
git archive --format=tar HEAD vps-app | ssh lineworks-vps-user 'test "$(hostname)" = srv1508169 || exit 9; rm -rf /tmp/leader-sync && mkdir -p /tmp/leader-sync && tar -x -C /tmp/leader-sync && cp -a /tmp/leader-sync/vps-app/. /opt/leader/ && rm -rf /tmp/leader-sync && echo synced'
```

イメージのタグは `.env` の `APP_IMAGE_TAG` に書きます（罠 24e）。

```sh
TAG=$(git rev-parse --short HEAD)
ssh lineworks-vps-user "test \"\$(hostname)\" = srv1508169 || exit 9; cd /opt/leader && sed -i 's/^APP_IMAGE_TAG=.*/APP_IMAGE_TAG=$TAG/' .env && sg docker -c 'docker compose build api' && sg docker -c 'docker compose up -d' && sg docker -c 'docker compose ps'"
```

- build と起動は時間がかかります。`timeout 590 ssh ...` を裏で流します（罠 2）。
- api は起動のたびに `alembic upgrade head` を流してから立ち上がります。
- 設定の値が欠けている・危ない組み合わせ（staging なのに本番のシート、別のカレンダーなど）のときは、api と worker は起動しません。
- worker の起動ログの `schedules=` に `calendar_sync`・`master_sync`・`purge`・`reconcile` が並んでいることを目で確かめます（罠 73）。
- 確かめ: `curl -s https://leader.lineworks-local.net/healthz` が `{"ok":true,"env":"staging"}`。ログインなしの RPC 401、`GET /api/config` 401、JSON でない本文 415、別サイトの Origin 403、知らない関数 404、CSP の `frame-ancestors 'self'`。
- 初めて出すとき・`LEADER_NET_SUBNET` を変えたときは `docker compose down` → `up -d` でネットワークを作り直します。

## 試験

- 手元: `cd vps-app/api && python -m pytest -q`（SQLite。最後の行の passed/failed まで読む＝罠 44）。
- VPS の結合試験（PostgreSQL）: `docker build --target test -t leader-test ./api` の後、DB `leader_test` を作り `TEST_DATABASE_URL` を渡して `python -m pytest`（罠 51）。

## worker と定期処理

`python -m app.worker run <名前>` で手で動かせます。結果は `job_runs`（kind=`schedule:<名前>`）に残ります。

| 名前 | いつ（日本時間） | 持ち主 |
|---|---|---|
| `calendar_sync` | 1 分ごと（`CALENDAR_SYNC_MINUTES`） | C |
| `master_sync` | 5 分ごと（`MASTER_SYNC_MINUTES`） | D |
| `reconcile` | 毎日 2:10 | D |
| `purge` | 毎日 3:30（冪等キー 24 時間・期限切れのセッション・30 日より古い job_runs。audit_log は消さない） | F |

行の反映（`services/row_sync.run_once`）は予定ではなく、worker の専用のスレッドが 2 秒ごとに回します。

- シートへ書く前の関所（`services/write_gate`）: 01_Settings の取り込みが `SHEET_WRITE_GATE_MAX_MINUTES` 分以内であること。本番は、さらに 01_Settings の `vps_migrated_to_url` が `PUBLIC_ORIGIN` と同じであること（GAS が移転モードのとき）。
- 本番は、さらに書く直前（行の反映の 1 回ごと）に本番シートの `vps_migrated_to_url` を Sheets API で読み直し、`PUBLIC_ORIGIN` と違えば書きません。
- 書いてよいもの: `03_Events`・`04_DaySettings`・`05_Notes`（行単位。見出しの行は書かない）と `01_Settings` の `gcal_last_sync_at` の行の B 列 1 セルだけ（その行は DB に写したシートから決める。`app/safety.py`）。
- 移行済みの印が無い間、`calendar_sync`・行の反映・`reconcile` は何もせず、画面の「GCal同期」と管理者の再同期は `NOT_MIGRATED` を返します。
- 画面の「GCal同期」（`manualSyncNow`）は鍵を待たず（使用中なら `LOCK_TIMEOUT`）、読み直しは 20 件までです。nginx は 1 分に 6 回までに絞ります。

## ログインの取り消し

- 全員: `sg docker -c "docker compose exec -T db psql -U leader -d leader -c 'DELETE FROM sessions'"`。
- 1 人: `auth.revoke_sessions(db, email)`。

## バックアップ

- `leader-backup` が毎日 3:00 に `backups/leader_*.dump` を取り、`BACKUP_KEEP_DAYS` 日で消します。1KB 未満は `FAILED`（初回起動の直後は正常＝罠 52）。
- 切り替えの控えなど手で取ったダンプは `/opt/leader/cutover/` に置きます。

## 戻す（骨組み）

- アプリの版を戻す: `.env` の `APP_IMAGE_TAG` を控えたタグに書き戻して `docker compose up -d`。
- 本番の切り替えの戻し（GAS に戻す）は仕様書 10 章の手順で行います。
