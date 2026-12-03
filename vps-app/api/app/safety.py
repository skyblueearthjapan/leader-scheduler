"""安全装置（最重要）。書き込み先を許可リストで決め、環境に合わない先へは書かせない。

- 書いてよいスプレッドシート: production は PROD_SPREADSHEET_ID（社長予定表）だけ、staging は STAGING_SPREADSHEET_ID だけ。
  ステージングから本番のシートへは、どの道を通っても書かない。
- 書いてよいタブと目的:
  - row_sync・reconcile: 03_Events・04_DaySettings・05_Notes（行単位）と、01_Settings の値の 1 セル（gcal_last_sync_at）。
  - 01_Settings は gcal_last_sync_at の行の B 列の 1 セルだけ。その行は DB に写したシートの内容（sheet_settings）から
    決め（settings_row_for）、書く要求の行がそれと違えば止める。B5〜B7（基準月・編集できる月数・時間帯）とマスタは書かない。
  - 03〜05 の見出しの行（03 は 1〜5 行目、04・05 は 1 行目）は書かない。ただし癖 9 の見出しの書き直しの道具
    （tools.cutover_sheet_fixes apply-header）だけは、allow_header_rewrite=True とシート ID の手入力で 03 の 5 行目を書ける。
  - 02_Users は書かない（シートが正。VPS は読むだけ）。
- 使ってよい書き方: updateCells と appendDimension（ROWS。03〜05 の末尾だけ）。values.append・行や列やタブの
  挿入・削除・並べ替え・作り直し・clear は使わない（GAS の deleteRow も使わない。日の設定を外すときは行を消さず値を空にする）。
- カレンダー: 読むだけ（委任のスコープは calendar.readonly。書く口を作らない）。読むのは GCAL_CALENDAR_ID だけ。
- Drive・Gmail: 使わない（委任のスコープに無い）。

確かめる時: 起動時（verify_startup。api と worker）と、書き込みの直前
（services/sheets_api.SheetsApi の書く関数の中で assert_writable と assert_write_requests）。
"""
from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping
from typing import Any

from app import config as _config
from app.config import Settings, get_settings
from app.constants import (
    DAY_SETTINGS_DATA_START_ROW,
    EVENTS_DATA_START_ROW,
    EVENTS_HEADER_ROW,
    KEY_GCAL_LAST_SYNC_AT,
    NOTES_DATA_START_ROW,
    SETTINGS_KV_START_ROW,
    WRITABLE_SETTING_KEYS,
    TAB_DAY_SETTINGS,
    TAB_EVENTS,
    TAB_NOTES,
    TAB_SETTINGS,
)

log = logging.getLogger(__name__)


class UnsafeWriteError(RuntimeError):
    """許可していない書き込み先・書き方。処理を止める（握りつぶさない。再試行しない）。"""


# 行単位で書くタブ
ROW_TABS = frozenset({TAB_EVENTS, TAB_DAY_SETTINGS, TAB_NOTES})
# 1 セルだけ書くタブ（01_Settings の gcal_last_sync_at の値）
CELL_TABS = frozenset({TAB_SETTINGS})

# 書く目的 → 書いてよいタブ
PURPOSE_TABS: dict[str, frozenset[str]] = {
    "row_sync": ROW_TABS | CELL_TABS,
    "reconcile": ROW_TABS | CELL_TABS,
}

# spreadsheets.batchUpdate で使ってよい要求の種類
ALLOWED_BATCH_REQUESTS = frozenset({"updateCells", "appendDimension"})
WRITE_METHODS = frozenset({"updateCells", "appendDimension"})
# 末尾に行を足してよいタブ
APPENDABLE_TABS = ROW_TABS
# 01_Settings で書いてはいけない行（B5 基準月・B6 編集できる月数・B7 時間帯）
SETTINGS_PROTECTED_ROWS = frozenset({5, 6, 7})
SETTINGS_VALUE_COLUMN_INDEX = 1  # B 列（0 始まり）
# 行単位で書くタブのデータの最初の行（これより上は見出し）
DATA_START_ROWS = {TAB_EVENTS: EVENTS_DATA_START_ROW, TAB_DAY_SETTINGS: DAY_SETTINGS_DATA_START_ROW,
                   TAB_NOTES: NOTES_DATA_START_ROW}


def _settings(settings: Settings | None) -> Settings:
    return settings or get_settings()


def writable_spreadsheet_id(settings: Settings | None = None) -> str:
    """この環境で書いてよいただ 1 つのスプレッドシート。"""
    return _settings(settings).db_spreadsheet_id


def assert_writable(spreadsheet_id: str, tab: str, purpose: str, settings: Settings | None = None) -> str:
    """書き込みの直前に呼ぶ。スプレッドシート・タブ・目的が許可リストに合わなければ UnsafeWriteError。"""
    s = _settings(settings)
    sid = (spreadsheet_id or "").strip()
    if not sid:
        raise UnsafeWriteError("書き込み先のスプレッドシート ID が空です")
    if not getattr(s, "sheets_enabled", True):
        raise UnsafeWriteError("ステージングのシートがまだありません（STAGING_SPREADSHEET_ID が仮の値）。書きません")
    if s.is_staging and sid in _config.PRODUCTION_IDS:
        raise UnsafeWriteError("ステージングから本番のスプレッドシートへは書き込めません")
    if not s.is_staging and sid in _config.KNOWN_STAGING_IDS:
        raise UnsafeWriteError("本番からステージングのスプレッドシートへは書き込めません")
    if sid != writable_spreadsheet_id(s):
        raise UnsafeWriteError("書き込みを許可していないスプレッドシートです")
    allowed_tabs = PURPOSE_TABS.get(purpose)
    if allowed_tabs is None:
        raise UnsafeWriteError(f"知らない書き込みの目的です: {purpose}")
    if tab not in allowed_tabs:
        raise UnsafeWriteError(f"タブ「{tab}」へは {purpose} から書き込めません")
    return sid


def assert_write_method(method: str, tab: str) -> None:
    """書き方の許可リスト。appendDimension は 03〜05 の末尾だけ。"""
    if method not in WRITE_METHODS:
        raise UnsafeWriteError(f"使わない書き方です: {method}")
    if method == "appendDimension" and tab not in APPENDABLE_TABS:
        raise UnsafeWriteError(f"タブ「{tab}」には行を足せません")


def assert_settings_cell(row_index: int, column_index: int, rows: int = 1, columns: int = 1, *,
                         allowed_row: int | None = None) -> None:
    """01_Settings へ書くのは gcal_last_sync_at の行の B 列の 1 セルだけ。

    row_index・column_index は 0 始まり（updateCells の start）。allowed_row（1 始まり）は DB に写したシートの内容
    （sheet_settings）から決めた gcal_last_sync_at の行（settings_row_for）。無い・違えば書かない。
    その行の A 列のキーは、SheetsApi.write_setting_value が書く直前にもう一度読んで確かめる。
    """
    row = int(row_index) + 1
    if rows != 1 or columns != 1:
        raise UnsafeWriteError("01_Settings へは 1 セルずつしか書けません")
    if int(column_index) != SETTINGS_VALUE_COLUMN_INDEX:
        raise UnsafeWriteError("01_Settings で書けるのは B 列（値）だけです")
    if row < SETTINGS_KV_START_ROW:
        raise UnsafeWriteError("01_Settings の見出しの行は書けません")
    if row in SETTINGS_PROTECTED_ROWS:
        raise UnsafeWriteError("01_Settings の B5〜B7（基準月・編集できる月数・時間帯）は書けません")
    if allowed_row is None:
        raise UnsafeWriteError("01_Settings の書いてよい行（gcal_last_sync_at の行）が決まっていません。書きません")
    if row != int(allowed_row):
        raise UnsafeWriteError(f"01_Settings で書けるのは gcal_last_sync_at の行（{allowed_row} 行目）だけです（{row} 行目）")


def settings_row_for(db: Any, key: str = KEY_GCAL_LAST_SYNC_AT) -> int | None:
    """DB に写した 01_Settings（sheet_settings）で key の行（上から最初。GAS の setGcalSyncSetting_ と同じ）。"""
    from sqlalchemy import func, select

    from app.models import SheetSetting

    assert_setting_key(key)
    return db.scalar(select(func.min(SheetSetting.sheet_row)).where(SheetSetting.key == key))


def assert_row_area(tab: str, row_index: int, n_rows: int, *, allow_header_rewrite: bool = False) -> None:
    """03〜05 の見出しの行への書き込みを止める（癖 9 の道具だけ 03 の 5 行目を 1 行書ける）。"""
    start = DATA_START_ROWS.get(tab)
    if start is None:
        return
    first = int(row_index) + 1
    if first >= start:
        return
    if (allow_header_rewrite and tab == TAB_EVENTS and first == EVENTS_HEADER_ROW and n_rows == 1):
        return
    raise UnsafeWriteError(f"タブ「{tab}」の見出しの行（{start - 1} 行目まで）は書けません（{first} 行目）")


def assert_setting_key(key: str) -> str:
    """01_Settings で値を書いてよいキーか（gcal_last_sync_at だけ）。"""
    k = (key or "").strip()
    if k not in WRITABLE_SETTING_KEYS:
        raise UnsafeWriteError(f"01_Settings のキー「{k}」の値は書けません")
    return k


def _cell_count(body: Mapping[str, Any]) -> tuple[int, int]:
    rows = body.get("rows") or []
    n_rows = len(rows)
    n_cols = max((len((r or {}).get("values") or []) for r in rows), default=0)
    return n_rows, n_cols


def assert_write_requests(requests: Iterable[Mapping[str, Any]], tab: str, sheet_id: int, *,
                          settings_row: int | None = None, allow_header_rewrite: bool = False) -> None:
    """spreadsheets.batchUpdate の要求を確かめる。updateCells と appendDimension（ROWS）だけ、すべて tab のシート。

    01_Settings は settings_row（gcal_last_sync_at の行）の B 列 1 セルだけ。03〜05 は見出しの行を書かない
    （allow_header_rewrite は癖 9 の見出しの書き直しの道具だけが渡す）。
    """
    items = list(requests)
    if not items:
        raise UnsafeWriteError("書き込みの要求が空です")
    for req in items:
        if not isinstance(req, Mapping) or len(req) != 1:
            raise UnsafeWriteError("書き込みの要求の形が正しくありません")
        kind, body = next(iter(req.items()))
        if kind not in ALLOWED_BATCH_REQUESTS:
            raise UnsafeWriteError(f"使わない書き方です: {kind}")
        assert_write_method(kind, tab)
        if not isinstance(body, Mapping):
            raise UnsafeWriteError("書き込みの要求の形が正しくありません")
        if kind == "appendDimension":
            if body.get("dimension") != "ROWS":
                raise UnsafeWriteError("列は足せません（行だけ）")
            target = body.get("sheetId")
        else:
            if "range" in body:
                raise UnsafeWriteError("updateCells は start で書いてください（range は使わない）")
            area = body.get("start") or {}
            target = area.get("sheetId") if isinstance(area, Mapping) else None
            n_rows, n_cols = _cell_count(body)
            if tab in CELL_TABS:
                assert_settings_cell(int(area.get("rowIndex", 0)), int(area.get("columnIndex", 0)), n_rows, n_cols,
                                     allowed_row=settings_row)
            else:
                assert_row_area(tab, int(area.get("rowIndex", 0)), max(n_rows, 1),
                                allow_header_rewrite=allow_header_rewrite)
        if target is None or int(target) != int(sheet_id):
            raise UnsafeWriteError(f"要求の sheetId がタブ「{tab}」と違います")


_CAL_ID_RE = re.compile(r"^[^\s/]+\Z")


def assert_readable_calendar(calendar_id: str, settings: Settings | None = None) -> str:
    """読むカレンダーの確かめ（GCAL_CALENDAR_ID だけ）。01_Settings の gcal_calendar_id と違えば読まない。"""
    s = _settings(settings)
    cid = (calendar_id or "").strip().lower()
    if not cid or not _CAL_ID_RE.match(cid):
        raise UnsafeWriteError("カレンダー ID が空か、形が正しくありません")
    if cid != s.gcal_calendar_id:
        raise UnsafeWriteError("GCAL_CALENDAR_ID と違うカレンダーは読みません")
    return cid


def verify_startup(settings: Settings | None = None) -> None:
    """起動時の確認（api と worker）。書き込み先が許可リストを通らなければ UnsafeWriteError で起動しない。"""
    s = _settings(settings)
    if not getattr(s, "sheets_enabled", True):
        assert_readable_calendar(s.gcal_calendar_id, s)
        log.warning("safety: STAGING_SPREADSHEET_ID が仮の値です。シートへは書かず、読みもしません（worker のシート系は止まる）")
        return
    target = writable_spreadsheet_id(s)
    for purpose, tabs in PURPOSE_TABS.items():
        for tab in tabs:
            assert_writable(target, tab, purpose, s)
    assert_readable_calendar(s.gcal_calendar_id, s)
    log.info("safety: APP_ENV=%s、書き込み先は %s のスプレッドシートの 03〜05 と 01_Settings の 1 セルだけ",
             s.app_env, "ステージング" if s.is_staging else "本番")
