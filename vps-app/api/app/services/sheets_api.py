"""Google Sheets API v4 の読み書き（DELEGATE_EMAIL の委任トークン）。F の土台。D が使う。

- 書く関数はすべて、直前に safety.assert_writable(spreadsheet_id, tab, purpose) を通す
  （staging は STAGING_SPREADSHEET_ID だけ、production は PROD_SPREADSHEET_ID だけ）。
  spreadsheets.batchUpdate の要求は updateCells（start で書く）と appendDimension（ROWS）だけで、すべて tab のシート
  （safety.assert_write_requests）。values.append・values.update・clear・行の削除は使わない。
- 01_Settings へは write_setting_value だけで書く（A 列のキーを読んで確かめてから B 列の 1 セル）。
- 読む関数は照合しない（本番のシートを読むのは許す。移行の道具が使う）。
- 新しいスプレッドシートを作るのは create_spreadsheet だけ（ステージングのシートを作る道具が使う）。
  _call はこのファイルの外から使わない（tests/test_config_safety.py が確かめる）。
- 429・5xx は指数的に待って 4 回まで送り直す。

使い方（D）:
    api = SheetsApi.for_db(db)
    meta = api.get_spreadsheet(sid)                                    # properties.timeZone・シートの一覧
    unformatted, formatted = api.read_both(sid, ["'03_Events'!A6:U"])
    api.batch_update(sid, [{"updateCells": {...}}], tab="03_Events", purpose="row_sync")
    api.append_rows(sid, "03_Events", 10)                               # 末尾に行を足す（appendDimension）
    api.write_setting_value(sid, "gcal_last_sync_at", 31, "2026-12-03T11:15:44.123Z")
"""
from __future__ import annotations

import logging
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from app import safety

log = logging.getLogger(__name__)

API_BASE = "https://sheets.googleapis.com/v4/spreadsheets"
RETRY_STATUS = (429, 500, 502, 503, 504)
RENDER_OPTIONS = ("UNFORMATTED_VALUE", "FORMATTED_VALUE", "FORMULA")
META_FIELDS = "properties(title,timeZone,locale),sheets(properties(sheetId,title,index,gridProperties))"


class SheetsError(RuntimeError):
    """Sheets API の失敗（再試行が尽きた・4xx）。"""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class SheetsApi:
    """credentials_provider は委任の Credentials を返す関数。session_factory・sleep は試験用。"""

    def __init__(self, credentials_provider: Callable[[], Any], *, timeout: float = 60.0, retries: int = 4,
                 session_factory: Callable[[Any], Any] | None = None, app_settings: Any = None,
                 sleep: Callable[[float], None] = time.sleep):
        self._credentials_provider = credentials_provider
        self._timeout = timeout
        self._retries = retries
        self._session_factory = session_factory
        self._sleep = sleep
        self._meta_cache: dict[str, dict] = {}
        self.app_settings = app_settings

    @classmethod
    def for_db(cls, db, app_settings: Any = None) -> "SheetsApi":
        from app.google_delegate import get_delegate_credentials

        creds = get_delegate_credentials(db, app_settings)
        return cls(lambda: creds, app_settings=app_settings)

    # ----- 呼び出し -----

    def _session(self):
        creds = self._credentials_provider()
        if self._session_factory is not None:
            return self._session_factory(creds)
        from google.auth.transport.requests import AuthorizedSession

        return AuthorizedSession(creds)

    def _call(self, method: str, url: str, *, params: Any = None, body: Mapping | None = None) -> dict:
        session = self._session()
        for attempt in range(self._retries + 1):
            resp = session.request(method, url, params=params, json=body, timeout=self._timeout)
            if resp.status_code in RETRY_STATUS and attempt < self._retries:
                self._sleep(min(2 ** attempt, 30))
                continue
            if resp.status_code >= 400:
                raise SheetsError(f"Sheets API {method} が失敗しました（{resp.status_code}）: {resp.text[:500]}",
                                  resp.status_code)
            return resp.json() if resp.content else {}
        raise SheetsError("Sheets API の再試行が尽きました。")  # pragma: no cover

    # ----- 読む -----

    def get_spreadsheet(self, spreadsheet_id: str, fields: str = META_FIELDS) -> dict:
        """スプレッドシートの情報（properties.timeZone・シートの sheetId と名前）。"""
        meta = self._call("GET", f"{API_BASE}/{spreadsheet_id}", params={"fields": fields})
        if fields == META_FIELDS:
            self._meta_cache[spreadsheet_id] = meta
        return meta

    def get_spreadsheet_row_metadata(self, spreadsheet_id: str, ranges: Sequence[str], fields: str) -> dict:
        """includeGridData の読み取り（表示形式 numberFormat などを読むとき。担当 D）。"""
        params = [("ranges", r) for r in ranges] + [("includeGridData", "true"), ("fields", fields)]
        return self._call("GET", f"{API_BASE}/{spreadsheet_id}", params=params)

    def batch_get_values(self, spreadsheet_id: str, ranges: Sequence[str], render: str = "UNFORMATTED_VALUE") -> list[list]:
        """範囲ごとの値（行の 2 次元配列）のリスト。render は UNFORMATTED_VALUE（日時はシリアル値）か FORMATTED_VALUE。"""
        if render not in RENDER_OPTIONS:
            raise ValueError(f"render は {RENDER_OPTIONS} のどれか: {render}")
        params = [("ranges", r) for r in ranges] + [
            ("valueRenderOption", render), ("dateTimeRenderOption", "SERIAL_NUMBER"), ("majorDimension", "ROWS")]
        data = self._call("GET", f"{API_BASE}/{spreadsheet_id}/values:batchGet", params=params)
        value_ranges = data.get("valueRanges", [])
        return [vr.get("values", []) for vr in value_ranges] + [[] for _ in range(len(ranges) - len(value_ranges))]

    def get_values(self, spreadsheet_id: str, a1: str, render: str = "UNFORMATTED_VALUE") -> list:
        return self.batch_get_values(spreadsheet_id, [a1], render)[0]

    def read_both(self, spreadsheet_id: str, ranges: Sequence[str]) -> tuple[list[list], list[list]]:
        """UNFORMATTED と FORMATTED を一緒に読む（罠 11）。"""
        return (self.batch_get_values(spreadsheet_id, ranges, "UNFORMATTED_VALUE"),
                self.batch_get_values(spreadsheet_id, ranges, "FORMATTED_VALUE"))

    def sheet_id(self, spreadsheet_id: str, tab: str) -> int:
        """タブの sheetId（メタデータは 1 回読んで覚える）。無ければ SheetsError（タブを作らない）。"""
        meta = self._meta_cache.get(spreadsheet_id) or self.get_spreadsheet(spreadsheet_id)
        sid = sheet_id_by_title(meta, tab)
        if sid is None:
            raise SheetsError(f"タブ「{tab}」がありません（タブは作りません）。")
        return sid

    # ----- 書く（安全装置を通す） -----

    def _guard(self, spreadsheet_id: str, tab: str, purpose: str, method: str) -> None:
        safety.assert_writable(spreadsheet_id, tab, purpose, self.app_settings)
        safety.assert_write_method(method, tab)

    def batch_update(self, spreadsheet_id: str, requests: Sequence[Mapping], *, tab: str, purpose: str,
                     settings_row: int | None = None, allow_header_rewrite: bool = False,
                     header_confirm_id: str = "") -> dict:
        """spreadsheets.batchUpdate（updateCells と appendDimension だけ。すべて tab のシート）。

        settings_row: 01_Settings へ書くとき、書いてよい行（safety.settings_row_for。write_setting_value が渡す）。
        allow_header_rewrite・header_confirm_id: 癖 9 の見出しの書き直しの道具だけ。ID を手で入れ、それがこの
        スプレッドシートと同じときだけ 03_Events の 5 行目を書ける。
        """
        safety.assert_writable(spreadsheet_id, tab, purpose, self.app_settings)
        if allow_header_rewrite and (header_confirm_id or "").strip() != spreadsheet_id:
            raise safety.UnsafeWriteError("見出しの書き直しには、シートの ID を手で入れてください（違う ID です）")
        safety.assert_write_requests(requests, tab, self.sheet_id(spreadsheet_id, tab), settings_row=settings_row,
                                     allow_header_rewrite=allow_header_rewrite)
        return self._call("POST", f"{API_BASE}/{spreadsheet_id}:batchUpdate", body={"requests": list(requests)})

    def append_rows(self, spreadsheet_id: str, tab: str, n: int, *, purpose: str = "row_sync") -> dict:
        """タブの末尾に n 行を足す（appendDimension ROWS。行の数が足りないときだけ）。"""
        if n <= 0:
            raise ValueError("足す行の数は 1 以上")
        self._guard(spreadsheet_id, tab, purpose, "appendDimension")
        request = {"appendDimension": {"sheetId": self.sheet_id(spreadsheet_id, tab), "dimension": "ROWS",
                                       "length": int(n)}}
        return self.batch_update(spreadsheet_id, [request], tab=tab, purpose=purpose)

    def write_setting_value(self, spreadsheet_id: str, key: str, row: int, value: str, *,
                            allowed_row: int | None, purpose: str = "row_sync") -> dict:
        """01_Settings の row 行目（1 始まり）の B 列へ value（文字）を書く。

        allowed_row は DB に写したシートの内容から決めた key の行（safety.settings_row_for）。row と違えば書かない。
        書く前に A{row} を読み、key と同じでなければ書かない（SheetsError）。key は gcal_last_sync_at だけ
        （safety.assert_setting_key）。B5〜B7・見出しの行は safety.assert_settings_cell が拒む。
        """
        from app.constants import TAB_SETTINGS

        safety.assert_setting_key(key)
        safety.assert_writable(spreadsheet_id, TAB_SETTINGS, purpose, self.app_settings)
        safety.assert_settings_cell(int(row) - 1, 1, allowed_row=allowed_row)
        found = self.get_values(spreadsheet_id, a1(TAB_SETTINGS, f"A{int(row)}"), "FORMATTED_VALUE")
        actual = str(found[0][0]).strip() if found and found[0] else ""
        if actual != key:
            raise SheetsError(f"01_Settings の A{row} が「{key}」ではありません（「{actual}」）。書きません。")
        request = {"updateCells": {
            "start": {"sheetId": self.sheet_id(spreadsheet_id, TAB_SETTINGS), "rowIndex": int(row) - 1,
                      "columnIndex": 1},
            "rows": [{"values": [{"userEnteredValue": {"stringValue": str(value)}}]}],
            "fields": "userEnteredValue",
        }}
        return self.batch_update(spreadsheet_id, [request], tab=TAB_SETTINGS, purpose=purpose,
                                 settings_row=allowed_row)

    # ----- 作る（ステージングのシートを作る道具だけ） -----

    def create_spreadsheet(self, body: Mapping) -> str:
        """spreadsheets.create で新しいスプレッドシートを作り、その ID を返す（既存のシートには書かない）。

        作った ID が本番の ID（config.PRODUCTION_IDS）や空なら SheetsError。
        """
        from app.config import PRODUCTION_IDS

        created = self._call("POST", API_BASE, body=dict(body))
        new_id = str(created.get("spreadsheetId") or "")
        if not new_id or new_id in PRODUCTION_IDS:
            raise SheetsError(f"作ったスプレッドシートの ID が正しくありません: {new_id}")
        return new_id


# ===== 小道具 =====


def quote_sheet(title: str) -> str:
    return "'" + title.replace("'", "''") + "'"


def a1(tab: str, cells: str = "") -> str:
    """'タブ'!A1:B2 の形。cells が空ならタブ全体。"""
    return quote_sheet(tab) + (f"!{cells}" if cells else "")


def column_letter(index: int) -> str:
    """0 始まりの列番号 → A, B, ..., Z, AA。"""
    letters = ""
    n = index + 1
    while n:
        n, rest = divmod(n - 1, 26)
        letters = chr(65 + rest) + letters
    return letters


def sheet_titles(meta: dict) -> list[str]:
    return [s["properties"]["title"] for s in meta.get("sheets", [])]


def sheet_id_by_title(meta: dict, title: str) -> int | None:
    for s in meta.get("sheets", []):
        if s["properties"]["title"] == title:
            return int(s["properties"]["sheetId"])
    return None


def spreadsheet_timezone(meta: dict) -> str:
    """properties.timeZone（DB_SHEET_TIMEZONE と照合する）。"""
    return str((meta.get("properties") or {}).get("timeZone") or "")


def quote_a1(a1_range: str) -> str:
    """URL のパスに入れる A1 表記。"""
    return urllib.parse.quote(a1_range, safe="")
