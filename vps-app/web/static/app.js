/**
 * 2ヶ月スケジュール（ホワイトボード形式）- フロントエンドJavaScript
 */

// =============================================================================
// 状態管理
// =============================================================================
const STATE = {
  user: null,
  settings: null,
  masters: null,
  range: null,
  events: [],
  eventById: new Map(),
  notes: {},  // 月ごとの備考 { 'YYYY-MM': 'text' }
  daySettings: {},  // 日付設定 { 'YYYY-MM-DD': 'WORKDAY' | 'HOLIDAY' }
  // VPS 版: ログインし直した後の送り直しの確かめ用（サーバーの更新日時。ISO）
  notesUpdatedAt: {},
  daySettingsUpdatedAt: {}
};

// モーダル状態
let MODAL_MODE = 'create'; // 'create' | 'edit'
let CURRENT_EVENT_ID = null;
let DAY_SETTING_CHANGED = false; // 日付設定が変更されたかどうか
let MODAL_DAY_ISO = null; // 出勤日/休日ボタンの対象日（押したセルの日付）

// 保存キュー（バックグラウンド保存用）
const SAVE_QUEUE = [];
let IS_SAVING = false;

// =============================================================================
// ユーティリティ
// =============================================================================

/** 要素取得 */
const el = (id) => document.getElementById(id);

/** 日付をYYYY-MM-DD形式に */
function ymd(d) {
  const year = d.getFullYear();
  const month = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${year}-${month}-${day}`;
}

/** 月を加算 */
function addMonths(dt, n) {
  const d = new Date(dt);
  d.setMonth(d.getMonth() + n);
  return d;
}

/** 月末日を取得 */
function endOfMonth(dt) {
  return new Date(dt.getFullYear(), dt.getMonth() + 1, 0);
}

/** 曜日（日本語） */
function wdayJa(dt) {
  return ['日', '月', '火', '水', '木', '金', '土'][dt.getDay()];
}

/** 今日かどうか */
function isToday(dt) {
  const now = new Date();
  return dt.getFullYear() === now.getFullYear() &&
         dt.getMonth() === now.getMonth() &&
         dt.getDate() === now.getDate();
}

/** HTMLエスケープ */
function esc(s) {
  return String(s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

/** 種別から色を取得 */
function typeColor(code) {
  const t = (STATE.masters?.types || []).find(x => x.code === code);
  return t ? t.color : '#374151';
}

/** 種別ラベルを取得 */
function typeLabel(code) {
  const t = (STATE.masters?.types || []).find(x => x.code === code);
  return t ? t.label : code;
}

/** ステータスラベルを取得 */
function statusLabel(code) {
  const s = (STATE.masters?.statuses || []).find(x => x.code === code);
  return s ? s.label : code;
}

/** 種別からCSSクラスを取得 */
function typeClass_(type) {
  const map = {
    MEET: 'type-MEET',
    MEETING: 'type-MEETING',
    VIP: 'type-VIP',
    VISIT: 'type-VISIT',
    OUT: 'type-OUT',
    TRAVEL: 'type-TRAVEL',
    DINNER: 'type-DINNER',
    HOLIDAY: 'type-HOLIDAY',
    OTHER: 'type-OTHER'
  };
  return map[type] || '';
}

/** 予定の最終日（複数日の予定は end_date、単日は date） */
function eventEndDate_(e) {
  return (e.end_date && e.end_date > e.date) ? e.end_date : e.date;
}

/** 指定日にその予定を出すか（開始日〜最終日の間） */
function eventCoversDate_(e, iso) {
  return e.date <= iso && iso <= eventEndDate_(e);
}

/** 1予定テキストを生成（セル直書き・縦書き・1本テキスト方式） */
function createEventText_(e, iso) {
  const block = document.createElement('div');
  block.className = `eventText ${typeClass_(e.type)}`;
  // 上の色の線は GAS 版と同じく CSS の種別クラスの固定色（ディレクター判断 2026-12-03）
  // 複数日の予定の 2 日目以降
  const isContinuation = !!iso && iso > e.date;

  // 全テキストを1本に結合（縦書きで改行なし＝1列表示）
  const inner = document.createElement('span');
  inner.className = 'eventTextInner';

  // パーツを配列で組み立て
  const parts = [];

  // 時間
  const timeStr = e.start_time
    ? (e.end_time ? `${e.start_time}–${e.end_time}` : e.start_time)
    : '';
  if (timeStr) {
    const sp = document.createElement('span');
    sp.className = 'evTime';
    sp.textContent = timeStr;
    parts.push(sp);
  }

  // 件名（必須・主役）
  const titleStr = (e.title || '').trim() || '(無題)';
  const spTitle = document.createElement('span');
  spTitle.className = 'evTitle';
  spTitle.textContent = (isContinuation ? '（続き）' : '') + titleStr;
  parts.push(spTitle);

  // 場所
  const locStr = (e.location || '').trim();
  if (locStr) {
    const sp = document.createElement('span');
    sp.className = 'evSub';
    sp.textContent = `@${locStr}`;
    parts.push(sp);
  }

  // メモ
  const memoStr = (e.memo || '').trim();
  if (memoStr) {
    const sp = document.createElement('span');
    sp.className = 'evSub';
    sp.textContent = memoStr;
    parts.push(sp);
  }

  // 区切り文字で結合してinnerに追加
  parts.forEach((sp, i) => {
    inner.appendChild(sp);
    if (i < parts.length - 1) {
      inner.appendChild(document.createTextNode('・'));
    }
  });

  block.appendChild(inner);

  // クリック → 編集
  block.addEventListener('click', (ev) => {
    ev.stopPropagation();
    openEditModal(e.event_id || e.gcal_event_id, iso || e.date);
  });

  return block;
}

// =============================================================================
// GAS通信
// =============================================================================

function showLoading(show) {
  el('loading').setAttribute('aria-hidden', show ? 'false' : 'true');
}

// VPS 版: google.script.run の代わりに POST /api/rpc/{関数名} を呼ぶ。本文は { args: [...] }。
// 戻り値の JSON は GAS 版と同じ（{ ok: true, ... } など）なので、そのまま resolve する。
// 401 はログイン切れ: 書き込みの呼び出しを退避してログイン画面へ移る。
// それ以外の HTTP エラーは GAS 版の withFailureHandler と同じく、エラーの文を持つ Error で reject する。
let GOING_TO_LOGIN = false;
const WRITE_METHODS = ['saveBoardOverride', 'upsertNote', 'setDaySetting'];
const PENDING_WRITES_KEY = 'leader.pendingWrites';
const PENDING_WRITES_TTL_MS = 24 * 60 * 60 * 1000;

function gas(method, ...args) {
  return fetch('/api/rpc/' + encodeURIComponent(method), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    credentials: 'same-origin',
    body: JSON.stringify({ args })
  }).then((res) => {
    if (res.status === 401) {
      if (WRITE_METHODS.includes(method)) savePendingWrite_(method, args);
      goToLogin();
      throw new Error('ログインの有効期限が切れました。ログイン画面へ移ります。');
    }
    return res.json().then((data) => {
      if (res.ok) return data;
      throw new Error((data && data.error) || ('サーバーでエラーが発生しました（' + res.status + '）'));
    }, () => {
      throw new Error('サーバーでエラーが発生しました（' + res.status + '）');
    });
  }, () => {
    throw new Error('通信できませんでした。ネットワークの状態を確かめて、もう一度お試しください。');
  });
}

/** ログイン画面へ移る（戻り先は今の URL） */
function goToLogin() {
  if (GOING_TO_LOGIN) return;
  GOING_TO_LOGIN = true;
  window.location.href = '/auth/login?next=' + encodeURIComponent(window.location.pathname + window.location.search);
}

/** ログイン切れで送れなかった書き込みを sessionStorage に退避 */
function savePendingWrite_(method, args) {
  try {
    const list = JSON.parse(sessionStorage.getItem(PENDING_WRITES_KEY) || '[]');
    list.push({ method, args, email: (STATE.user && STATE.user.email) || '', at: Date.now() });
    sessionStorage.setItem(PENDING_WRITES_KEY, JSON.stringify(list));
  } catch (e) {
    console.error('savePendingWrite_ error:', e);
  }
}

/**
 * 退避した書き込みの対象を、退避した後にほかの人（または別の画面）が保存していたか。
 * サーバーの更新日時（getBootstrap の board_updated_at・notesUpdatedAt・daySettingsUpdatedAt）が
 * 退避した時刻より新しければ true（送り直すと後の保存を古い値で上書きしてしまう）。
 */
function pendingWriteIsStale_(w) {
  const args = w.args || [];
  let serverAt = '';
  if (w.method === 'saveBoardOverride') {
    const id = args[0] && args[0].gcal_event_id;
    const ev = id ? STATE.eventById.get(id) : null;
    serverAt = (ev && ev.board_updated_at) || '';
  } else if (w.method === 'upsertNote') {
    serverAt = STATE.notesUpdatedAt[args[0]] || '';
  } else if (w.method === 'setDaySetting') {
    serverAt = STATE.daySettingsUpdatedAt[args[0]] || '';
  }
  const t = serverAt ? Date.parse(serverAt) : NaN;
  return !isNaN(t) && t > w.at;
}

/** ログインし直した後、退避した書き込みを送り直す（24 時間以内・同じメールのときだけ） */
async function replayPendingWrites_() {
  let list = [];
  try {
    list = JSON.parse(sessionStorage.getItem(PENDING_WRITES_KEY) || '[]');
    sessionStorage.removeItem(PENDING_WRITES_KEY);
  } catch (e) {
    return false;
  }
  const email = (STATE.user && STATE.user.email) || '';
  const now = Date.now();
  const targets = list.filter(w => w && WRITE_METHODS.includes(w.method) &&
    w.email && w.email === email && now - w.at < PENDING_WRITES_TTL_MS);
  if (targets.length === 0) return false;

  let failed = 0;
  let stale = 0;
  for (const w of targets) {
    if (pendingWriteIsStale_(w)) {
      stale++;  // 後からほかの保存があった（古い値で上書きしない）
      continue;
    }
    try {
      const res = await gas(w.method, ...(w.args || []));
      if (!res || !res.ok) failed++;
    } catch (e) {
      failed++;
    }
  }
  if (stale > 0) {
    showToast('ログイン前の変更のうち ' + stale + ' 件は、その後にほかの保存があったため送りませんでした。'
      + '内容を確かめて、必要なら入れ直してください', 'warning', 8000);
  }
  if (failed > 0) {
    showToast('ログイン前の変更のうち ' + failed + ' 件を保存できませんでした', 'error', 6000);
  } else if (stale < targets.length) {
    showToast('ログイン前の変更を保存しました', 'success', 3000);
  }
  return true;
}

/** 起動時の設定（社内ポータルの URL など）を読む */
async function loadConfig() {
  try {
    const res = await fetch('/api/config', { credentials: 'same-origin' });
    if (res.status === 401) {
      goToLogin();
      return;
    }
    if (!res.ok) return;
    const cfg = await res.json();
    const link = el('portalLink');
    if (link && cfg && cfg.portalUrl) link.href = cfg.portalUrl;
  } catch (e) {
    console.error('loadConfig error:', e);
  }
}

// =============================================================================
// トースト通知
// =============================================================================

function showToast(message, type = 'info', duration = 4000) {
  const container = el('toastContainer');
  if (!container) return;
  // ログイン画面へ移る途中は、取り消し・失敗のトーストを出さない
  if (GOING_TO_LOGIN) return;

  const icons = {
    success: '✓',
    error: '✗',
    warning: '⚠',
    info: 'ℹ'
  };

  const toast = document.createElement('div');
  toast.className = `toast toast--${type}`;
  toast.innerHTML = `
    <span class="toast__icon">${icons[type] || icons.info}</span>
    <span class="toast__message">${esc(message)}</span>
    <button class="toast__close" type="button">×</button>
  `;

  // 閉じるボタン
  toast.querySelector('.toast__close').addEventListener('click', () => {
    removeToast(toast);
  });

  container.appendChild(toast);

  // 自動削除
  if (duration > 0) {
    setTimeout(() => removeToast(toast), duration);
  }

  return toast;
}

function removeToast(toast) {
  if (!toast || !toast.parentNode) return;
  toast.classList.add('hiding');
  setTimeout(() => toast.remove(), 200);
}

// =============================================================================
// 仮ID生成
// =============================================================================

function generateTempId() {
  return 'tmp-' + crypto.randomUUID();
}

// =============================================================================
// 楽観的UI更新
// =============================================================================

function addEventToUI(event) {
  STATE.events.push(event);
  STATE.eventById.set(event.event_id || event.gcal_event_id, event);
  // 並び替え
  STATE.events.sort((a, b) => {
    if (a.date !== b.date) return a.date < b.date ? -1 : 1;
    if (a.pin !== b.pin) return a.pin ? -1 : 1;
    if (a.is_all_day !== b.is_all_day) return a.is_all_day ? -1 : 1;
    if ((a.display_order || 0) !== (b.display_order || 0)) {
      return (a.display_order || 0) - (b.display_order || 0);
    }
    const at = a.start_time || '99:99';
    const bt = b.start_time || '99:99';
    return at < bt ? -1 : 1;
  });
  renderBoards();
}

function updateEventInUI(eventId, updates) {
  const event = STATE.eventById.get(eventId);
  if (!event) return;
  Object.assign(event, updates);
  // 並び替え
  STATE.events.sort((a, b) => {
    if (a.date !== b.date) return a.date < b.date ? -1 : 1;
    if (a.pin !== b.pin) return a.pin ? -1 : 1;
    if (a.is_all_day !== b.is_all_day) return a.is_all_day ? -1 : 1;
    if ((a.display_order || 0) !== (b.display_order || 0)) {
      return (a.display_order || 0) - (b.display_order || 0);
    }
    const at = a.start_time || '99:99';
    const bt = b.start_time || '99:99';
    return at < bt ? -1 : 1;
  });
  renderBoards();
}

function removeEventFromUI(eventId) {
  STATE.events = STATE.events.filter(e => e.event_id !== eventId);
  STATE.eventById.delete(eventId);
  renderBoards();
}

function replaceEventId(oldId, newId) {
  const event = STATE.eventById.get(oldId);
  if (!event) return;
  STATE.eventById.delete(oldId);
  event.event_id = newId;
  STATE.eventById.set(newId, event);
}

// =============================================================================
// バックグラウンド保存キュー
// =============================================================================

function enqueueSave(task) {
  SAVE_QUEUE.push(task);
  processQueue();
}

async function processQueue() {
  if (IS_SAVING || SAVE_QUEUE.length === 0) return;

  IS_SAVING = true;
  const task = SAVE_QUEUE.shift();

  try {
    await task.execute();
  } catch (e) {
    console.error('Background save error:', e);
    if (task.onError) task.onError(e);
  }

  IS_SAVING = false;

  // 次のタスクがあれば処理
  if (SAVE_QUEUE.length > 0) {
    setTimeout(processQueue, 100);
  }
}

// =============================================================================
// 初期化
// =============================================================================

async function boot() {
  showLoading(true);
  try {
    const res = await gas('getBootstrap');

    if (!res.ok) {
      alert('読み込みに失敗しました: ' + (res.error || '不明なエラー'));
      return;
    }

    STATE.user = res.user;
    STATE.settings = res.settings;
    STATE.masters = res.masters;
    STATE.range = res.range;
    STATE.events = res.events || [];
    STATE.eventById = new Map(STATE.events.map(e => [e.event_id || e.gcal_event_id, e]));
    STATE.notes = res.notes || {};
    STATE.daySettings = res.daySettings || {};
    STATE.notesUpdatedAt = res.notesUpdatedAt || {};
    STATE.daySettingsUpdatedAt = res.daySettingsUpdatedAt || {};

    renderHeader();

    // Show sync status
    if (res.syncStatus) {
      const syncInfo = el('syncStatus_info');
      if (syncInfo) {
        if (res.syncStatus.lastSyncAt) {
          const lastSync = new Date(res.syncStatus.lastSyncAt);
          syncInfo.textContent = '最終同期: ' + lastSync.toLocaleString('ja-JP');
        } else {
          syncInfo.textContent = '未同期';
        }
      }
    }

    renderBoards();
    setupModalMasters();

    // ログイン切れの前に送れなかった書き込みがあれば送り直し、読み直す
    if (await replayPendingWrites_()) {
      await boot();
      return;
    }

  } catch (e) {
    console.error('Boot error:', e);
    // 起動時の 401（ログイン前を含む）はログイン画面へ移るだけにする
    if (!GOING_TO_LOGIN) alert('読み込みエラー: ' + e.message);
  } finally {
    // ログイン画面へ移る途中は「読み込み中」を出したままにする
    if (!GOING_TO_LOGIN) showLoading(false);
  }
}

// =============================================================================
// ヘッダー描画
// =============================================================================

function renderHeader() {
  el('userBadge').textContent = STATE.user.email
    ? `ログイン: ${STATE.user.email}`
    : '未ログイン（閲覧のみ）';

  el('baseMonth').textContent = STATE.settings.baseMonth;
  el('editableRange').textContent = `${STATE.range.fromISO} 〜 ${STATE.range.toISO}`;

  const roleLabels = {
    viewer: '閲覧のみ',
    editor: '編集可（直近2ヶ月）',
    admin: '管理者'
  };
  el('role').textContent = roleLabels[STATE.user.role] || STATE.user.role;
}

// =============================================================================
// ホワイトボード描画
// =============================================================================

function renderBoards() {
  const [y, m] = STATE.settings.baseMonth.split('-').map(Number);
  const base = new Date(y, m - 1, 1);

  renderMonthGrid(el('grid1'), base);
  renderMonthGrid(el('grid2'), addMonths(base, 1));
}

/**
 * 月グリッドを描画（CSS Grid ベース - 3行統合構造）
 * 構造: 月ラベル(span 3) | 日付(row1) | 備考ヘッダー(span 2)
 *                        | 曜日(row2) |
 *                        | 予定(row3) | 備考本体(row3)
 */
function renderMonthGrid(container, monthStart) {
  container.innerHTML = '';

  const daysInMonth = endOfMonth(monthStart).getDate();
  const monthLabelText = `${monthStart.getMonth() + 1}月`;

  // 1. 月ラベル（3行統合）
  const monthLabel = document.createElement('div');
  monthLabel.className = 'monthLabel';
  monthLabel.textContent = monthLabelText;
  container.appendChild(monthLabel);

  // 2. 日付ヘッダー（row 1）+ 曜日ヘッダー（row 2）
  for (let day = 1; day <= 31; day++) {
    const dayHead = document.createElement('div');
    dayHead.className = 'cell dayHead';

    const wdayHead = document.createElement('div');
    wdayHead.className = 'cell wdayHead';

    if (day <= daysInMonth) {
      const dt = new Date(monthStart.getFullYear(), monthStart.getMonth(), day);
      const iso = ymd(dt);
      const dayOfWeek = dt.getDay();

      dayHead.textContent = String(day);
      wdayHead.textContent = wdayJa(dt);

      // 日付設定を取得
      const daySetting = STATE.daySettings[iso];

      // 週末クラス（日付設定で上書きされる可能性あり）
      if (dayOfWeek === 0) {
        dayHead.classList.add('isWeekend', 'isSunday');
        wdayHead.classList.add('isWeekend', 'isSunday');
      } else if (dayOfWeek === 6) {
        dayHead.classList.add('isWeekend', 'isSaturday');
        wdayHead.classList.add('isWeekend', 'isSaturday');
      }

      // 日付設定による上書き
      if (daySetting === 'WORKDAY') {
        // 出勤日設定: 週末の黄色を消す
        dayHead.classList.add('isWorkday');
        wdayHead.classList.add('isWorkday');
      } else if (daySetting === 'HOLIDAY') {
        // 休日設定: ピンク色にする
        dayHead.classList.add('isHoliday');
        wdayHead.classList.add('isHoliday');
      }

      // 今日
      if (isToday(dt)) {
        dayHead.classList.add('isToday');
        wdayHead.classList.add('isToday');
      }

      // 編集可能かどうか
      const canEditDate = isDateEditable(iso);
      const canEditRole = STATE.user.role === 'editor' || STATE.user.role === 'admin';
      const canEdit = canEditDate && canEditRole;

      // 日付・曜日ヘッダークリック → 新規作成
      if (canEdit) {
        dayHead.classList.add('clickable');
        wdayHead.classList.add('clickable');
        dayHead.addEventListener('click', () => openCreateModal(iso));
        wdayHead.addEventListener('click', () => openCreateModal(iso));
      }
    }

    container.appendChild(dayHead);
    container.appendChild(wdayHead);
  }

  // 3. 備考ヘッダー（row 1-2 統合）
  const notesHead = document.createElement('div');
  notesHead.className = 'cell notesHead';
  notesHead.textContent = '備考';
  container.appendChild(notesHead);

  // 4. 予定セル（row 3）
  for (let day = 1; day <= 31; day++) {
    const cell = document.createElement('div');
    cell.className = 'cell eventsCell';

    if (day <= daysInMonth) {
      const dt = new Date(monthStart.getFullYear(), monthStart.getMonth(), day);
      const iso = ymd(dt);
      const dayOfWeek = dt.getDay();

      // 日付設定を取得
      const daySetting = STATE.daySettings[iso];

      // 週末・今日のスタイル
      if (dayOfWeek === 0 || dayOfWeek === 6) {
        cell.classList.add('isWeekend');
      }
      if (isToday(dt)) {
        cell.classList.add('isToday');
      }

      // 日付設定による上書き
      if (daySetting === 'WORKDAY') {
        cell.classList.add('isWorkday');
      } else if (daySetting === 'HOLIDAY') {
        cell.classList.add('isHoliday');
      }

      // 編集可能かどうか
      const canEditDate = isDateEditable(iso);
      const canEditRole = STATE.user.role === 'editor' || STATE.user.role === 'admin';
      const canEdit = canEditDate && canEditRole;

      if (!canEdit) {
        cell.classList.add('not-editable');
      }

      // セルクリック → 新規作成
      cell.addEventListener('click', (ev) => {
        if (ev.target.closest('.eventText')) return;
        if (canEdit) {
          openCreateModal(iso);
        }
      });

      // その日のイベントを表示（セル直書き・横並び）
      // 複数日の予定は、開始日〜最終日のすべての日に出す
      const dayEvents = STATE.events.filter(e => eventCoversDate_(e, iso));
      if (dayEvents.length > 0) {
        const dayEventsContainer = document.createElement('div');
        dayEventsContainer.className = 'dayEvents';

        // 予定を直接追加（横並びで左から右へ）
        dayEvents.forEach((e) => {
          const block = createEventText_(e, iso);
          dayEventsContainer.appendChild(block);
        });

        cell.appendChild(dayEventsContainer);
      }
    }

    container.appendChild(cell);
  }

  // 5. 備考セル（row 3、月単位のメモ）
  const notesBody = document.createElement('div');
  notesBody.className = 'cell notesBody';

  const mk = monthKey(monthStart);
  const canEditRole = STATE.user.role === 'editor' || STATE.user.role === 'admin';
  const canEditMonth = isMonthEditable(mk);
  const canEdit = canEditRole && canEditMonth;

  const ta = document.createElement('textarea');
  ta.className = 'notesText';
  ta.placeholder = '備考';
  ta.value = STATE.notes[mk] || '';
  ta.disabled = !canEdit;

  let debounceTimer = null;
  ta.addEventListener('input', () => {
    STATE.notes[mk] = ta.value;

    if (debounceTimer) clearTimeout(debounceTimer);
    debounceTimer = setTimeout(async () => {
      try {
        const res = await gas('upsertNote', mk, ta.value);
        if (!res || !res.ok) {
          showToast('備考を保存できませんでした: ' + getErrorMessage(res && res.error), 'error', 6000);
        }
      } catch (e) {
        console.error('Note save error:', e);
        // ログイン画面へ移る途中（401）はトーストを出さない（退避して、ログインし直した後に送り直す）
        if (!GOING_TO_LOGIN) showToast('備考を保存できませんでした: ' + e.message, 'error', 6000);
      }
    }, 600);
  });

  notesBody.appendChild(ta);
  container.appendChild(notesBody);
}

/** 日付が編集可能期間内かどうか */
function isDateEditable(isoDate) {
  if (!STATE.range) return false;
  return isoDate >= STATE.range.fromISO && isoDate <= STATE.range.toISO;
}

/** 月キーを取得（YYYY-MM形式） */
function monthKey(dt) {
  return `${dt.getFullYear()}-${String(dt.getMonth() + 1).padStart(2, '0')}`;
}

/** 翌月キーを取得 */
function nextMonthKey_(baseYYYYMM) {
  const [y, m] = baseYYYYMM.split('-').map(Number);
  const d = new Date(y, m - 1, 1);
  d.setMonth(d.getMonth() + 1);
  return monthKey(d);
}

/** 月キーが編集可能かどうか */
function isMonthEditable(mk) {
  if (!STATE.settings) return false;
  const base = STATE.settings.baseMonth;
  const next = nextMonthKey_(base);
  return mk === base || mk === next;
}

// =============================================================================
// モーダル
// =============================================================================

function setupModalMasters() {
  // 予定種別セレクト
  const typeSel = el('f_type');
  typeSel.innerHTML = '';
  for (const t of (STATE.masters.types || [])) {
    const o = document.createElement('option');
    o.value = t.code;
    o.textContent = `${t.label}（${t.code}）`;
    typeSel.appendChild(o);
  }
  // 状態の欄は出さない（Google カレンダーの値で、画面からは変えられないため）
}

function openModal(open) {
  el('modal').setAttribute('aria-hidden', open ? 'false' : 'true');
  if (open) {
    el('f_title').focus();
  }
}

function applyEditability(dateISO) {
  const canRole = STATE.user.role === 'editor' || STATE.user.role === 'admin';
  const canDate = isDateEditable(dateISO);
  const canEdit = canRole && canDate;

  const fields = ['f_type', 'f_title', 'f_location', 'f_memo', 'f_order'];
  fields.forEach(id => {
    el(id).disabled = !canEdit;
  });

  // 日付・開始・終了時刻は Google カレンダーの値の表示だけ（画面からは変えられない）
  el('f_date').disabled = true;
  el('f_start_display').classList.add('disabled');
  el('f_end_display').classList.add('disabled');

  el('saveBtn').disabled = !canEdit;
  el('deleteBtn').disabled = !canEdit;

  const hint = el('editHint');
  if (canEdit) {
    hint.textContent = 'この期間は編集できます。';
    hint.className = 'editHint';
  } else if (!canRole) {
    hint.textContent = '閲覧権限のため編集できません。';
    hint.className = 'editHint warning';
  } else {
    hint.textContent = '編集可能期間外のため編集できません。';
    hint.className = 'editHint warning';
  }
}

function fillForm(e) {
  el('f_date').value = e.date || '';
  el('f_start').value = e.start_time || '';
  el('f_end').value = e.end_time || '';
  el('f_type').value = e.type || (STATE.masters.types?.[0]?.code || '');
  // For board override: show board_title if exists, else gcal_title
  el('f_title').value = e.board_title || e.gcal_title || e.title || '';
  el('f_location').value = e.board_location || e.gcal_location || e.location || '';
  // メモはボードでの書き足し（board_memo）だけを編集する。カレンダーの説明は上の「GCal元情報」に読むだけで出す
  el('f_memo').value = e.board_memo || '';
  el('f_order').value = (e.display_order ?? '') === '' ? '' : e.display_order;

  // 時計表示を更新
  updateClockDisplay(el('f_start_display'), e.start_time || '');
  updateClockDisplay(el('f_end_display'), e.end_time || '');

  // 日時は表示だけ。複数日の予定は期間も添える
  const endDate = e.date ? eventEndDate_(e) : '';
  el('dateLockNote').textContent = (endDate && endDate !== e.date)
    ? `期間: ${e.date} 〜 ${endDate}。日時の変更は Google カレンダーで行ってください。`
    : '日時の変更は Google カレンダーで行ってください。';

  // Show GCal source info if available
  const gcalInfo = el('gcalSourceInfo');
  if (gcalInfo) {
    if (e.gcal_title || e.gcal_description) {
      gcalInfo.style.display = 'block';
      gcalInfo.innerHTML = '<div class="gcal-source-label">Googleカレンダーの元情報:</div>'
        + '<div class="gcal-source-text">' + esc(e.gcal_title || '')
        + (e.gcal_location ? ' @' + esc(e.gcal_location) : '')
        + '</div>'
        + (e.gcal_description
          ? '<div class="gcal-source-text gcal-source-desc">' + esc(e.gcal_description) + '</div>'
          : '');
    } else {
      gcalInfo.style.display = 'none';
    }
  }
}

function getPayload() {
  return {
    event_id: CURRENT_EVENT_ID || undefined,
    date: el('f_date').value,
    start_time: el('f_start').value,
    end_time: el('f_end').value,
    type: el('f_type').value,
    title: el('f_title').value,
    location: el('f_location').value,
    memo: el('f_memo').value,
    display_order: el('f_order').value !== '' ? Number(el('f_order').value) : ''
  };
}

function openCreateModal(dateISO) {
  // GCal sync mode: create from UI is disabled
  // Instead, open modal in a special "view" mode for day settings only
  MODAL_MODE = 'create';
  CURRENT_EVENT_ID = null;
  DAY_SETTING_CHANGED = false;
  MODAL_DAY_ISO = dateISO;

  el('modalTitle').textContent = '日付設定';
  el('deleteBtn').style.display = 'none';
  el('saveBtn').style.display = 'none';

  // Hide schedule input fields, show only day settings
  fillForm({
    date: dateISO,
    start_time: '',
    end_time: '',
    type: STATE.masters.types?.[0]?.code || '',
    title: '',
    location: '',
    memo: '',
    display_order: ''
  });

  applyEditability(dateISO);
  updateDaySettingButtons(dateISO);

  // Show hint that events should be created in Google Calendar
  el('editHint').textContent = '予定の追加はGoogleカレンダーで行い、同期ボタンで取り込んでください。';
  el('editHint').className = 'editHint warning';

  openModal(true);
}

function openEditModal(id, dayISO) {
  MODAL_MODE = 'edit';
  CURRENT_EVENT_ID = id;
  DAY_SETTING_CHANGED = false;

  const e = STATE.eventById.get(id);
  if (!e) return;
  // 複数日の予定の 2 日目以降を押したときは、その日を出勤日/休日ボタンの対象にする
  MODAL_DAY_ISO = dayISO || e.date;

  el('modalTitle').textContent = 'BOARD編集';
  el('saveBtn').style.display = '';
  el('deleteBtn').style.display = 'inline-block';

  fillForm(e);
  applyEditability(e.date);
  updateDaySettingButtons(MODAL_DAY_ISO);
  openModal(true);
}

// =============================================================================
// CRUD操作
// =============================================================================

async function refresh() {
  await boot();
}

function onSave() {
  const payload = getPayload();

  // クライアント側バリデーション（最低限）
  if (!payload.date) {
    alert('日付を入力してください');
    return;
  }

  // 日付設定のみ変更した場合（スケジュール入力なし）は、モーダルを閉じるだけ
  const hasScheduleInput = payload.title.trim() || payload.start_time || payload.end_time || payload.location || payload.memo;
  if (DAY_SETTING_CHANGED && !hasScheduleInput && MODAL_MODE === 'create') {
    openModal(false);
    return;
  }

  if (!payload.type) {
    alert('予定種別を選択してください');
    return;
  }
  if (!payload.title.trim()) {
    alert('件名を入力してください');
    return;
  }

  if (MODAL_MODE === 'create') {
    // Manual creation is not supported in GCal sync mode
    // Events should be created in Google Calendar
    showToast('予定はGoogleカレンダーで作成してください。同期ボタンで取り込めます。', 'warning', 5000);
    openModal(false);
    return;

  } else {
    // ========== 更新（saveBoardOverride） ==========
    const eventId = CURRENT_EVENT_ID;
    const originalEvent = { ...STATE.eventById.get(eventId) };
    // カレンダーの値と同じ件名・場所は書き足しにしない（空で送る＝カレンダーの値を使う。癖 12）
    const gcalTitle = (originalEvent.gcal_title || '').trim();
    const gcalLocation = (originalEvent.gcal_location || '').trim();
    const gcalDescription = (originalEvent.gcal_description || '').trim();
    const boardTitle = payload.title.trim() === gcalTitle ? '' : payload.title;
    const boardLocation = payload.location.trim() === gcalLocation ? '' : payload.location;
    const boardMemo = payload.memo;
    const shownMemo = (boardMemo.trim() && gcalDescription)
      ? boardMemo.trim() + '\n――――\n' + gcalDescription
      : (boardMemo.trim() || gcalDescription);

    // 楽観的UI更新（日付・時刻は画面から変えられないので触らない）
    updateEventInUI(eventId, {
      type: payload.type,
      title: boardTitle.trim() || gcalTitle,
      location: boardLocation.trim() || gcalLocation,
      memo: shownMemo,
      board_title: boardTitle.trim(),
      board_location: boardLocation.trim(),
      board_memo: boardMemo.trim(),
      display_order: payload.display_order,
      _pending: true
    });

    // モーダルを即座に閉じる
    openModal(false);
    showToast('予定を更新しました', 'success', 2000);

    // バックグラウンドで保存
    enqueueSave({
      execute: async () => {
        // pin は送らない（画面にピンの欄が無い。送るとほかの人が付けたピンを外してしまう）
        const res = await gas('saveBoardOverride', {
          gcal_event_id: eventId,
          board_title: boardTitle,
          board_location: boardLocation,
          board_memo: boardMemo,
          type: payload.type,
          display_order: payload.display_order !== '' ? payload.display_order : 0
        });
        if (res && res.ok) {
          const event = STATE.eventById.get(eventId);
          if (event) delete event._pending;
          console.log('Background update success:', eventId);
        } else {
          // 保存失敗: 元に戻してエラー表示
          updateEventInUI(eventId, originalEvent);
          const errorMsg = getErrorMessage(res?.error);
          showToast('更新に失敗しました: ' + errorMsg, 'error', 6000);
        }
      },
      onError: (e) => {
        updateEventInUI(eventId, originalEvent);
        showToast('更新エラー: ' + e.message, 'error', 6000);
      }
    });
  }
}

function getErrorMessage(errorCode) {
  const errorMessages = {
    'AUTH_REQUIRED': '認証が必要です',
    'FORBIDDEN': '編集権限がありません',
    'OUT_OF_EDITABLE_RANGE': '編集可能期間外です',
    'INVALID_DATE': '日付の形式が不正です',
    'TYPE_REQUIRED': '予定種別を選択してください',
    'TITLE_REQUIRED': '件名を入力してください',
    'NOT_FOUND': '予定が見つかりません',
    'LOCK_TIMEOUT': '同期中です。少し待ってからもう一度お試しください',
    'NOT_MIGRATED': '準備中のため、まだ同期できません',
    'SYNC_FAILED': 'カレンダーを読めませんでした。少し待ってからもう一度お試しください'
  };
  return errorMessages[errorCode] || errorCode || '不明なエラー';
}

function onDelete() {
  showToast('予定の削除はGoogleカレンダーから行ってください。次回同期時に反映されます。', 'warning', 5000);
  openModal(false);
}

// =============================================================================
// 日付設定（出勤日/休日）
// =============================================================================

function updateDaySettingButtons(dateISO) {
  const daySetting = STATE.daySettings[dateISO] || null;
  const btnWorkday = el('btnWorkday');
  const btnHoliday = el('btnHoliday');

  // アクティブ状態をリセット
  btnWorkday.classList.remove('active');
  btnHoliday.classList.remove('active');

  // 現在の設定に応じてアクティブ状態を設定
  if (daySetting === 'WORKDAY') {
    btnWorkday.classList.add('active');
  } else if (daySetting === 'HOLIDAY') {
    btnHoliday.classList.add('active');
  }

  // 編集可否に応じて無効化
  const canRole = STATE.user.role === 'editor' || STATE.user.role === 'admin';
  const canDate = isDateEditable(dateISO);
  const canEdit = canRole && canDate;

  btnWorkday.disabled = !canEdit;
  btnHoliday.disabled = !canEdit;
}

async function toggleDaySetting(type) {
  const dateISO = MODAL_DAY_ISO;
  if (!dateISO) return;

  // 日付設定が変更されたことを記録
  DAY_SETTING_CHANGED = true;

  const currentSetting = STATE.daySettings[dateISO];

  // 同じボタンを押したら設定解除、違うボタンなら切り替え
  let newSetting = null;
  if (currentSetting === type) {
    newSetting = null; // 解除
  } else {
    newSetting = type; // 設定
  }

  // 楽観的UI更新
  if (newSetting) {
    STATE.daySettings[dateISO] = newSetting;
  } else {
    delete STATE.daySettings[dateISO];
  }
  updateDaySettingButtons(dateISO);
  renderBoards();

  // バックグラウンドでサーバーに保存
  enqueueSave({
    execute: async () => {
      const res = await gas('setDaySetting', dateISO, newSetting, '');
      if (res && res.ok) {
        console.log('Day setting saved:', dateISO, newSetting);
        showToast(
          newSetting === 'WORKDAY' ? '出勤日に設定しました' :
          newSetting === 'HOLIDAY' ? '休日に設定しました' :
          '設定を解除しました',
          'success', 2000
        );
      } else {
        // 失敗したら元に戻す
        if (currentSetting) {
          STATE.daySettings[dateISO] = currentSetting;
        } else {
          delete STATE.daySettings[dateISO];
        }
        updateDaySettingButtons(dateISO);
        renderBoards();
        showToast('設定の保存に失敗しました', 'error', 4000);
      }
    },
    onError: (e) => {
      // 失敗したら元に戻す
      if (currentSetting) {
        STATE.daySettings[dateISO] = currentSetting;
      } else {
        delete STATE.daySettings[dateISO];
      }
      updateDaySettingButtons(dateISO);
      renderBoards();
      showToast('設定エラー: ' + e.message, 'error', 4000);
    }
  });
}

// =============================================================================
// 過去一覧（ドロワー）
// =============================================================================

function openDrawer(open) {
  el('drawer').setAttribute('aria-hidden', open ? 'false' : 'true');
}

async function loadArchive() {
  const m = el('archiveMonth').value;
  if (!m) {
    alert('月を選択してください');
    return;
  }

  showLoading(true);
  try {
    const res = await gas('listArchive', m);
    if (!res || !res.ok) {
      showToast('過去一覧の読み込みに失敗しました: ' + getErrorMessage(res?.error), 'error', 6000);
      return;
    }
    renderArchiveTable_(res.events || []);
  } catch (e) {
    showToast('過去一覧の読み込みエラー: ' + e.message, 'error', 6000);
  } finally {
    if (!GOING_TO_LOGIN) showLoading(false);
  }
}

/** 過去一覧の表を描く（日付・時刻・種別・件名・場所・状態） */
function renderArchiveTable_(events) {
  const tbody = el('archiveTable').querySelector('tbody');
  tbody.innerHTML = '';

  if (events.length === 0) {
    const tr = document.createElement('tr');
    const td = document.createElement('td');
    td.colSpan = 6;
    td.textContent = 'この月の予定はありません';
    tr.appendChild(td);
    tbody.appendChild(tr);
    return;
  }

  for (const e of events) {
    const endDate = eventEndDate_(e);
    const dateStr = endDate !== e.date ? `${e.date} 〜 ${endDate}` : (e.date || '');
    const timeStr = e.is_all_day
      ? '終日'
      : (e.start_time ? (e.end_time ? `${e.start_time}–${e.end_time}` : e.start_time) : '');
    const cells = [
      dateStr,
      timeStr,
      e.type ? typeLabel(e.type) : '',
      (e.title || '').trim() || '(無題)',
      e.location || '',
      e.is_deleted ? '削除' : ''
    ];
    const tr = document.createElement('tr');
    cells.forEach((text) => {
      const td = document.createElement('td');
      td.textContent = text;
      tr.appendChild(td);
    });
    tbody.appendChild(tr);
  }
}

// =============================================================================
// 時計型タイムピッカー
// =============================================================================

const ClockPicker = (function() {
  let overlay = null;
  let mode = 'hour';
  let selectedHour = 10;
  let selectedMinute = 0;
  let onConfirm = null;
  let onClear = null;

  function init() {
    if (overlay) return;

    overlay = document.createElement('div');
    overlay.className = 'clock-overlay hidden';
    overlay.innerHTML = [
      '<div class="clock-dialog">',
      '  <div class="clock-header">',
      '    <div class="clock-header-time">',
      '      <span class="clock-h is-active" id="clockH">10</span>',
      '      <span>:</span>',
      '      <span class="clock-m" id="clockM">00</span>',
      '    </div>',
      '    <div class="clock-header-label" id="clockLabel">時を選択</div>',
      '  </div>',
      '  <div class="clock-body">',
      '    <div class="clock-face" id="clockFace">',
      '      <div class="clock-hand" id="clockHand"></div>',
      '      <div class="clock-center-dot"></div>',
      '    </div>',
      '  </div>',
      '  <div class="clock-footer">',
      '    <button class="clock-footer-btn danger" id="clockClear">クリア</button>',
      '    <div>',
      '      <button class="clock-footer-btn" id="clockCancel">キャンセル</button>',
      '      <button class="clock-footer-btn primary" id="clockOk">OK</button>',
      '    </div>',
      '  </div>',
      '</div>'
    ].join('');

    document.body.appendChild(overlay);

    document.getElementById('clockH').addEventListener('click', function() { switchMode('hour'); });
    document.getElementById('clockM').addEventListener('click', function() { switchMode('minute'); });

    document.getElementById('clockCancel').addEventListener('click', close);
    document.getElementById('clockOk').addEventListener('click', function() {
      if (onConfirm) {
        var h = String(selectedHour).padStart(2, '0');
        var m = String(selectedMinute).padStart(2, '0');
        onConfirm(h + ':' + m);
      }
      close();
    });
    document.getElementById('clockClear').addEventListener('click', function() {
      if (onClear) { onClear(); }
      close();
    });

    overlay.addEventListener('click', function(e) {
      if (e.target === overlay) { close(); }
    });
  }

  function open(currentValue, confirmCb, clearCb) {
    init();
    onConfirm = confirmCb;
    onClear = clearCb;

    if (currentValue && currentValue.match(/^(\d{1,2}):(\d{2})$/)) {
      selectedHour = parseInt(RegExp.$1);
      selectedMinute = parseInt(RegExp.$2);
    } else {
      selectedHour = 10;
      selectedMinute = 0;
    }

    mode = 'hour';
    updateDisplay();
    renderFace();
    overlay.classList.remove('hidden');
  }

  function close() {
    if (overlay) { overlay.classList.add('hidden'); }
  }

  function switchMode(m) {
    mode = m;
    updateDisplay();
    renderFace();
  }

  function updateDisplay() {
    var hEl = document.getElementById('clockH');
    var mEl = document.getElementById('clockM');
    var label = document.getElementById('clockLabel');

    hEl.textContent = String(selectedHour).padStart(2, '0');
    mEl.textContent = String(selectedMinute).padStart(2, '0');

    hEl.classList.toggle('is-active', mode === 'hour');
    mEl.classList.toggle('is-active', mode === 'minute');
    label.textContent = mode === 'hour' ? '時を選択' : '分を選択';
  }

  function renderFace() {
    var face = document.getElementById('clockFace');
    var hand = document.getElementById('clockHand');

    face.querySelectorAll('.clock-number').forEach(function(el) { el.remove(); });

    if (mode === 'hour') {
      // 外周: 0-11
      for (var n = 0; n < 12; n++) {
        var angle = (n * 30 - 90) * Math.PI / 180;
        var r = 96;
        var x = 120 + r * Math.cos(angle) - 20;
        var y = 120 + r * Math.sin(angle) - 20;

        var numEl = document.createElement('div');
        numEl.className = 'clock-number' + (selectedHour === n ? ' is-selected' : '');
        numEl.textContent = n;
        numEl.style.left = x + 'px';
        numEl.style.top = y + 'px';
        numEl.dataset.val = n;
        numEl.addEventListener('click', onNumberClick);
        face.appendChild(numEl);
      }

      // 内周: 12-23
      for (var n2 = 12; n2 < 24; n2++) {
        var angle2 = ((n2 - 12) * 30 - 90) * Math.PI / 180;
        var r2 = 62;
        var x2 = 120 + r2 * Math.cos(angle2) - 20;
        var y2 = 120 + r2 * Math.sin(angle2) - 20;

        var numEl2 = document.createElement('div');
        numEl2.className = 'clock-number' + (selectedHour === n2 ? ' is-selected' : '');
        numEl2.textContent = n2;
        numEl2.style.left = x2 + 'px';
        numEl2.style.top = y2 + 'px';
        numEl2.style.fontSize = '13px';
        numEl2.dataset.val = n2;
        numEl2.addEventListener('click', onNumberClick);
        face.appendChild(numEl2);
      }

      var hAngle = (selectedHour % 12) * 30;
      var hLen = selectedHour >= 12 ? 50 : 84;
      hand.style.height = hLen + 'px';
      hand.style.transform = 'translateX(-50%) rotate(' + hAngle + 'deg)';

    } else {
      // 分: 0,5,10,...55
      for (var m = 0; m < 60; m += 5) {
        var angle3 = (m * 6 - 90) * Math.PI / 180;
        var r3 = 96;
        var x3 = 120 + r3 * Math.cos(angle3) - 20;
        var y3 = 120 + r3 * Math.sin(angle3) - 20;

        var numEl3 = document.createElement('div');
        numEl3.className = 'clock-number' + (selectedMinute === m ? ' is-selected' : '');
        numEl3.textContent = String(m).padStart(2, '0');
        numEl3.style.left = x3 + 'px';
        numEl3.style.top = y3 + 'px';
        numEl3.dataset.val = m;
        numEl3.addEventListener('click', onNumberClick);
        face.appendChild(numEl3);
      }

      var mAngle = selectedMinute * 6;
      hand.style.height = '84px';
      hand.style.transform = 'translateX(-50%) rotate(' + mAngle + 'deg)';
    }
  }

  function onNumberClick(e) {
    var val = parseInt(e.target.dataset.val);
    if (mode === 'hour') {
      selectedHour = val;
      updateDisplay();
      renderFace();
      setTimeout(function() { switchMode('minute'); }, 200);
    } else {
      selectedMinute = val;
      updateDisplay();
      renderFace();
    }
  }

  return { open: open };
})();

/** 時刻表示を更新 */
function updateClockDisplay(displayEl, value) {
  displayEl.textContent = value || '--:--';
}

/** 時計ピッカーを開く（開始時刻/終了時刻用） */
function openClockFor(inputId) {
  var input = el(inputId);
  var display = el(inputId + '_display');
  if (display.classList.contains('disabled')) return;

  ClockPicker.open(input.value, function(timeStr) {
    input.value = timeStr;
    updateClockDisplay(display, timeStr);
  }, function() {
    input.value = '';
    updateClockDisplay(display, '');
  });
}

// =============================================================================
// イベントハンドラ設定
// =============================================================================

document.addEventListener('DOMContentLoaded', () => {
  // ヘッダー
  el('reloadBtn').addEventListener('click', boot);
  el('archiveBtn').addEventListener('click', () => openDrawer(true));

  // GCal同期ボタン
  const syncBtn = el('syncBtn');
  if (syncBtn) {
    syncBtn.addEventListener('click', async () => {
      showLoading(true);
      try {
        const res = await gas('manualSyncNow');
        if (res && res.ok) {
          showToast('同期完了（新規:' + (res.created || 0) + ' 更新:' + (res.updated || 0) + '）', 'success');
          await boot();
        } else {
          showToast('同期失敗: ' + getErrorMessage(res?.error), 'error');
        }
      } catch (e) {
        showToast('同期エラー: ' + e.message, 'error');
      } finally {
        showLoading(false);
      }
    });
  }

  // モーダル
  el('modalClose').addEventListener('click', () => openModal(false));
  el('cancelBtn').addEventListener('click', () => openModal(false));
  el('modalBackdrop').addEventListener('click', () => openModal(false));
  el('saveBtn').addEventListener('click', onSave);
  el('deleteBtn').addEventListener('click', onDelete);

  // 時計ピッカー（日時は表示だけになったため、今は開かない。表示欄が disabled のまま）
  el('f_start_display').addEventListener('click', () => openClockFor('f_start'));
  el('f_end_display').addEventListener('click', () => openClockFor('f_end'));

  // 日付設定ボタン
  el('btnWorkday').addEventListener('click', () => toggleDaySetting('WORKDAY'));
  el('btnHoliday').addEventListener('click', () => toggleDaySetting('HOLIDAY'));

  // ドロワー
  el('drawerClose').addEventListener('click', () => openDrawer(false));
  el('drawerBackdrop').addEventListener('click', () => openDrawer(false));
  el('archiveLoad').addEventListener('click', loadArchive);

  // 初期化
  loadConfig();
  boot();
});
