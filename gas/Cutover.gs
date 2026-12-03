/**
 * 移転モード（VPS 版への切り替え・戻し）。
 *
 * - enterMigrationMode(url): 01_Settings の vps_migrated_to_url に移った先の URL を書き、syncFromGcalToSheet の
 *   1 分トリガーを消す。VPS の write_gate はこの印（とその URL が自分の PUBLIC_ORIGIN と同じこと）を見て、
 *   はじめてシートへ書き始める。
 * - exitMigrationMode(): 印を空にし、gcal_sync_token を空にして（戻した GAS が全件を取り直す）、1 分トリガーを作り直す。
 * - 印がある間: doGet は移転のお知らせ（新しい URL へのリンク。? の引数をそのまま渡す）を返し、
 *   syncFromGcalToSheet・saveBoardOverride・upsertNote・setDaySetting・clearAllEvents・resetAndResync は
 *   何もせず {ok:false, error:'MIGRATED'} を返す（Code.gs の各関数の先頭で migratedGuard_() を呼ぶ）。
 * - 運用関数（enterMigrationMode・exitMigrationMode・showMigrationMode）は持ち主（MIGRATION_OWNER）のときだけ動く。
 *   スクリプトエディタから持ち主が手で実行する。
 *
 * このファイルは切り替えの日まで本番の GAS へ push しない。
 */

const MIGRATION_KEY = 'vps_migrated_to_url';
const MIGRATION_OWNER = 'imaizumi@lineworks-local.info';
const MIGRATION_ERROR = 'MIGRATED';
const MIGRATION_TRIGGER_FN = 'syncFromGcalToSheet';

/** 01_Settings の印（移った先の URL）。無ければ ''。同じキーが 2 行あれば下の行（VPS の write_gate と同じ）。 */
function getMigratedToUrl_() {
  const sh = SpreadsheetApp.getActive().getSheetByName(SHEET_SETTINGS);
  if (!sh) return '';
  const lastRow = sh.getLastRow();
  if (lastRow < 2) return '';
  const values = sh.getRange(2, 1, lastRow - 1, 2).getDisplayValues();
  let url = '';
  values.forEach(([k, v]) => {
    if (String(k).trim() === MIGRATION_KEY) url = String(v || '').trim();
  });
  return url;
}

/** 印があれば、書く関数が返す値（{ok:false, error:'MIGRATED'}）。無ければ null。 */
function migratedGuard_() {
  try {
    return getMigratedToUrl_() ? { ok: false, error: MIGRATION_ERROR } : null;
  } catch (e) {
    console.error('migratedGuard_ error:', e);
    return { ok: false, error: MIGRATION_ERROR };  // 読めないときは書かない側に倒す
  }
}

/** 印があれば移転のお知らせのページ（doGet の先頭で呼ぶ）。無ければ null。 */
function migrationNoticePage_(e) {
  const url = getMigratedToUrl_();
  if (!url) return null;
  const target = url.replace(/\/+$/, '') + '/' + buildQueryString_(e);
  const safe = escapeHtml_(target);
  const html =
    '<!DOCTYPE html><html lang="ja"><head><meta charset="utf-8">' +
    '<meta name="viewport" content="width=device-width, initial-scale=1">' +
    '<title>社長スケジュール（移転しました）</title>' +
    '<style>body{font-family:sans-serif;max-width:560px;margin:48px auto;padding:0 16px;line-height:1.7;color:#1f2937}' +
    'a.btn{display:inline-block;margin-top:16px;padding:10px 18px;background:#2563eb;color:#fff;border-radius:6px;' +
    'text-decoration:none}</style></head><body>' +
    '<h1 style="font-size:20px">社長スケジュールは新しい場所に移りました</h1>' +
    '<p>使い方は今までと同じです。下のボタンから開いてください。ブックマークも新しい場所に変えてください。</p>' +
    '<p><a class="btn" href="' + safe + '" target="_top" rel="noopener">新しい社長スケジュールを開く</a></p>' +
    '<p style="font-size:13px;color:#6b7280">' + safe + '</p>' +
    '</body></html>';
  return HtmlService.createHtmlOutput(html)
    .setTitle('社長スケジュール（移転しました）')
    .setXFrameOptionsMode(HtmlService.XFrameOptionsMode.ALLOWALL)
    .addMetaTag('viewport', 'width=device-width, initial-scale=1');
}

/** doGet の e.parameters を ?a=1&b=2 の形にする（同じ名前の複数の値も渡す）。 */
function buildQueryString_(e) {
  const params = (e && e.parameters) || {};
  const parts = [];
  Object.keys(params).forEach((k) => {
    const values = Array.isArray(params[k]) ? params[k] : [params[k]];
    values.forEach((v) => parts.push(encodeURIComponent(k) + '=' + encodeURIComponent(String(v))));
  });
  return parts.length ? '?' + parts.join('&') : '';
}

function escapeHtml_(s) {
  return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

/** 運用関数は持ち主だけ。 */
function assertMigrationOwner_() {
  const email = String(Session.getActiveUser().getEmail() || '').toLowerCase();
  if (email !== MIGRATION_OWNER) {
    throw new Error('この操作は持ち主（' + MIGRATION_OWNER + '）だけが実行できます');
  }
}

/** 01_Settings の key の行すべてに value を書く。行が無ければ末尾に足す。 */
function writeSettingAllRows_(key, value) {
  const sh = SpreadsheetApp.getActive().getSheetByName(SHEET_SETTINGS);
  if (!sh) throw new Error('01_Settings がありません');
  const lastRow = sh.getLastRow();
  let written = 0;
  if (lastRow >= 2) {
    const keys = sh.getRange(2, 1, lastRow - 1, 1).getValues();
    keys.forEach(([k], i) => {
      if (String(k).trim() === key) {
        sh.getRange(2 + i, 2).setValue(value);
        written++;
      }
    });
  }
  if (written === 0) {
    sh.getRange(Math.max(lastRow, 1) + 1, 1, 1, 2).setValues([[key, value]]);
    written = 1;
  }
  return written;
}

function removeSyncTriggers_() {
  let removed = 0;
  ScriptApp.getProjectTriggers().forEach((t) => {
    if (t.getHandlerFunction() === MIGRATION_TRIGGER_FN) {
      ScriptApp.deleteTrigger(t);
      removed++;
    }
  });
  return removed;
}

/**
 * 移転モードに入る（持ち主がスクリプトエディタから実行）。
 * @param {string} url 移った先（例 https://leader.lineworks-local.net）。https で始めること。
 */
function enterMigrationMode(url) {
  assertMigrationOwner_();
  const target = String(url || '').trim().replace(/\/+$/, '');
  if (!/^https:\/\/[^\s"'<>]+$/.test(target)) {
    throw new Error('移った先の URL（https://…）を渡してください');
  }
  const lock = LockService.getDocumentLock();
  lock.waitLock(30000);
  try {
    // 先にトリガーを止め、走っている同期が終わるのを鍵で待ってから印を書く
    const removed = removeSyncTriggers_();
    const rows = writeSettingAllRows_(MIGRATION_KEY, target);
    SpreadsheetApp.flush();
    console.log('enterMigrationMode: url=%s rows=%s triggersRemoved=%s', target, rows, removed);
    return { ok: true, url: target, rows: rows, triggersRemoved: removed };
  } finally {
    lock.releaseLock();
  }
}

/** 移転モードを出る（GAS へ戻す）。印を空にし、gcal_sync_token を空にして、1 分トリガーを作り直す。 */
function exitMigrationMode() {
  assertMigrationOwner_();
  const lock = LockService.getDocumentLock();
  lock.waitLock(30000);
  try {
    const rows = writeSettingAllRows_(MIGRATION_KEY, '');
    // 戻した GAS が全件を取り直す（VPS の間のカレンダーの変更を取りこぼさない）
    setGcalSyncSetting_(GCAL_SETTINGS_KEYS.SYNC_TOKEN, '');
    SpreadsheetApp.flush();
    removeSyncTriggers_();
    ScriptApp.newTrigger(MIGRATION_TRIGGER_FN).timeBased().everyMinutes(1).create();
    console.log('exitMigrationMode: rows=%s trigger recreated', rows);
    return { ok: true, rows: rows, triggerInstalled: true };
  } finally {
    lock.releaseLock();
  }
}

/** 今の状態を見る（持ち主だけ）。 */
function showMigrationMode() {
  assertMigrationOwner_();
  const triggers = ScriptApp.getProjectTriggers().filter((t) => t.getHandlerFunction() === MIGRATION_TRIGGER_FN).length;
  const result = { migratedToUrl: getMigratedToUrl_(), syncTriggers: triggers };
  console.log(JSON.stringify(result));
  return result;
}

/** スクリプトエディタは引数を渡せないので、切り替えの日はこれを実行する（URL は固定）。 */
function enterMigrationModeForLeader() {
  return enterMigrationMode('https://leader.lineworks-local.net');
}
