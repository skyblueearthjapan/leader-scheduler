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
4. 下の「デプロイ」で起動する（staging）。
5. オーナーに、ログインしてから `https://leader.lineworks-local.net/auth/google-delegate/start` を開いてスプレッドシートとカレンダー（閲覧）を許可してもらう（未ログインで開くと 1 回目はログインだけで終わるので、もう一度開く）。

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
- 書いてよいもの: `03_Events`・`04_DaySettings`・`05_Notes`（行単位）と `01_Settings` の `gcal_last_sync_at` の B 列 1 セルだけ（`app/safety.py`）。

## ログインの取り消し

- 全員: `sg docker -c "docker compose exec -T db psql -U leader -d leader -c 'DELETE FROM sessions'"`。
- 1 人: `auth.revoke_sessions(db, email)`。

## バックアップ

- `leader-backup` が毎日 3:00 に `backups/leader_*.dump` を取り、`BACKUP_KEEP_DAYS` 日で消します。1KB 未満は `FAILED`（初回起動の直後は正常＝罠 52）。
- 切り替えの控えなど手で取ったダンプは `/opt/leader/cutover/` に置きます。

## 戻す（骨組み）

- アプリの版を戻す: `.env` の `APP_IMAGE_TAG` を控えたタグに書き戻して `docker compose up -d`。
- 本番の切り替えの戻し（GAS に戻す）は仕様書 10 章の手順で行います。
