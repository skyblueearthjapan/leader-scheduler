"""アプリ全体の決まった値（タブの名前・行の位置・状態の値）。GAS の Code.gs の定数の写し。"""
from __future__ import annotations

# ===== スプレッドシートのタブ（GAS の SHEET_* と同じ名前） =====
TAB_SETTINGS = "01_Settings"
TAB_USERS = "02_Users"
TAB_EVENTS = "03_Events"
TAB_DAY_SETTINGS = "04_DaySettings"
TAB_NOTES = "05_Notes"

# 03_Events: 5 行目が見出し（本番は旧設計の日本語のまま＝癖 9。見出しで列を探さない）、6 行目からデータ、A〜U の 21 列
EVENTS_HEADER_ROW = 5
EVENTS_DATA_START_ROW = 6
EVENTS_COLUMNS = 21
# 02_Users: 5 行目が見出し、6 行目から（A メール・B 権限・C 有効）
USERS_DATA_START_ROW = 6
# 04_DaySettings・05_Notes: 1 行目が見出し、2 行目から
DAY_SETTINGS_DATA_START_ROW = 2
NOTES_DATA_START_ROW = 2
# 01_Settings: A2:B（最終行まで）がキーと値。B5 基準月（使わない）、B6 編集できる月数、B7 時間帯。
# 13 行目から種別マスタ（A code・B label・C color・D sort・E enabled）、25 行目から状態マスタ（A〜D）
SETTINGS_KV_START_ROW = 2
SETTINGS_BASE_MONTH_ROW = 5
SETTINGS_EDITABLE_MONTHS_ROW = 6
SETTINGS_TZ_ROW = 7
SETTINGS_TYPES_START_ROW = 13
SETTINGS_STATUSES_START_ROW = 25

# 01_Settings のキー（GAS の GCAL_SETTINGS_KEYS）
KEY_GCAL_CALENDAR_ID = "gcal_calendar_id"
KEY_GCAL_SYNC_ENABLED = "gcal_sync_enabled"
KEY_GCAL_SYNC_TOKEN = "gcal_sync_token"
KEY_GCAL_LAST_SYNC_AT = "gcal_last_sync_at"
KEY_GCAL_RANGE_MARGIN_DAYS = "gcal_range_margin_days"
# GAS が移転モードに入ると 01_Settings に書くキー（値は移った先の URL。write_gate が読む。VPS は書かない）
KEY_VPS_MIGRATED_TO_URL = "vps_migrated_to_url"
# VPS が 01_Settings に書いてよいキー（値の 1 セルだけ。キーの行が無ければ足さずに止める）
WRITABLE_SETTING_KEYS = frozenset({KEY_GCAL_LAST_SYNC_AT})

# ===== 値 =====
ROLES = ("viewer", "editor", "admin")
EDITOR_ROLES = frozenset({"editor", "admin"})
DAY_SETTING_TYPES = ("WORKDAY", "HOLIDAY")

# 行の反映（outbox）の状態
OUTBOX_STATES = ("ok", "retry", "blocked")
IDEMPOTENCY_STATES = ("running", "done")

# sync_state のキー（DB だけの状態）
STATE_SHEET_SETTINGS_READ_AT = "sheet_settings_read_at"  # 01_Settings を最後に読めた時刻（ISO、UTC）
STATE_CALENDAR_LAST_ERROR = "calendar_last_error"
# 移行（tools.migrate_from_sheets）が成功した時刻（ISO、UTC）。これが無い間は worker の calendar_sync・row_sync・
# reconcile と、画面の manualSyncNow・管理者の resetAndResync は何もしない（シートの既存行を空の DB で上書きしないため）
STATE_MIGRATION_COMPLETED_AT = "migration_completed_at"
ERR_NOT_MIGRATED = "NOT_MIGRATED"
