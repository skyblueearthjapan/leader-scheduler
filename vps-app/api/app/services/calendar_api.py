"""Google Calendar API v3 の読み取り（DELEGATE_EMAIL の委任トークン。スコープ calendar.readonly）。F の土台。C が使う。

- GET だけ。書く関数は作らない（カレンダーには一切書かない）。
- 読むカレンダーは safety.assert_readable_calendar を通ったもの（GCAL_CALENDAR_ID）だけ。
- 429・5xx は指数的に待って 4 回まで送り直す。404・410（無い・消えた予定）は get_event が None を返す。

使い方（C）:
    api = CalendarApi.for_db(db)
    items = api.list_events(calendar_id, time_min=..., time_max=...)   # singleEvents・showDeleted、全ページ
    ev = api.get_event(calendar_id, event_id)                          # 範囲の外へ動いた予定の読み直し（癖 3）
"""
from __future__ import annotations

import time
import urllib.parse
from collections.abc import Callable
from datetime import datetime
from typing import Any

from app import safety

API_BASE = "https://www.googleapis.com/calendar/v3/calendars"
RETRY_STATUS = (429, 500, 502, 503, 504)
MAX_PAGES = 50


class CalendarError(RuntimeError):
    """Calendar API の失敗（再試行が尽きた・4xx）。"""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def rfc3339(value: datetime) -> str:
    """timeMin・timeMax に渡す形（時差付き）。"""
    if value.tzinfo is None:
        raise ValueError("時差のない datetime は渡せません")
    return value.isoformat()


class CalendarApi:
    """credentials_provider は委任の Credentials を返す関数。session_factory・sleep は試験用。"""

    def __init__(self, credentials_provider: Callable[[], Any], *, timeout: float = 30.0, retries: int = 4,
                 session_factory: Callable[[Any], Any] | None = None, app_settings: Any = None,
                 sleep: Callable[[float], None] = time.sleep):
        self._credentials_provider = credentials_provider
        self._timeout = timeout
        self._retries = retries
        self._session_factory = session_factory
        self._sleep = sleep
        self.app_settings = app_settings

    @classmethod
    def for_db(cls, db, app_settings: Any = None) -> "CalendarApi":
        from app.google_delegate import get_delegate_credentials

        creds = get_delegate_credentials(db, app_settings)
        return cls(lambda: creds, app_settings=app_settings)

    def _session(self):
        creds = self._credentials_provider()
        if self._session_factory is not None:
            return self._session_factory(creds)
        from google.auth.transport.requests import AuthorizedSession

        return AuthorizedSession(creds)

    def _get(self, url: str, params: Any = None, *, allow_missing: bool = False) -> dict | None:
        session = self._session()
        for attempt in range(self._retries + 1):
            resp = session.request("GET", url, params=params, timeout=self._timeout)
            if resp.status_code in RETRY_STATUS and attempt < self._retries:
                self._sleep(min(2 ** attempt, 30))
                continue
            if allow_missing and resp.status_code in (404, 410):
                return None
            if resp.status_code >= 400:
                raise CalendarError(f"Calendar API が失敗しました（{resp.status_code}）: {resp.text[:500]}",
                                    resp.status_code)
            return resp.json() if resp.content else {}
        raise CalendarError("Calendar API の再試行が尽きました。")  # pragma: no cover

    def _events_url(self, calendar_id: str) -> str:
        cid = safety.assert_readable_calendar(calendar_id, self.app_settings)
        return f"{API_BASE}/{urllib.parse.quote(cid, safe='')}/events"

    def list_events(self, calendar_id: str, *, time_min: datetime, time_max: datetime,
                    show_deleted: bool = True, single_events: bool = True, max_results: int = 2500) -> list[dict]:
        """範囲の全件（全ページ）。GAS の Calendar.Events.list(calendarId, {singleEvents, showDeleted, timeMin, timeMax,
        maxResults: 2500}) と同じ条件。syncToken は使わない（癖 2）。"""
        url = self._events_url(calendar_id)
        items: list[dict] = []
        page_token = ""
        for _ in range(MAX_PAGES):
            params: dict[str, Any] = {
                "timeMin": rfc3339(time_min), "timeMax": rfc3339(time_max),
                "showDeleted": "true" if show_deleted else "false",
                "singleEvents": "true" if single_events else "false",
                "maxResults": str(int(max_results)),
            }
            if page_token:
                params["pageToken"] = page_token
            data = self._get(url, params) or {}
            items.extend(data.get("items") or [])
            page_token = data.get("nextPageToken") or ""
            if not page_token:
                return items
        raise CalendarError(f"Calendar API のページが {MAX_PAGES} を超えました（取り込みを止めます）")

    def get_event(self, calendar_id: str, event_id: str) -> dict | None:
        """1 件を読む（無い・消えた予定は None。消された予定は status=cancelled で返ることもある）。"""
        url = self._events_url(calendar_id) + "/" + urllib.parse.quote(str(event_id), safe="")
        return self._get(url, allow_missing=True)

    def probe(self, calendar_id: str, *, time_min: datetime, time_max: datetime) -> None:
        """読めるかだけを確かめる（diagnoseGcalSync。maxResults=1）。読めなければ CalendarError。"""
        self._get(self._events_url(calendar_id), {
            "timeMin": rfc3339(time_min), "timeMax": rfc3339(time_max), "maxResults": "1"})
