"""Calendar（読むだけ）と Sheets の口。Google には出ない（偽の session を入れる）。"""
from datetime import datetime, timezone

import pytest

from app.safety import UnsafeWriteError
from app.services.calendar_api import CalendarApi, CalendarError
from app.services.sheets_api import SheetsApi, SheetsError

T0 = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)
T1 = datetime(2027, 2, 6, 15, 0, tzinfo=timezone.utc)


class FakeResp:
    def __init__(self, status, body=None):
        self.status_code = status
        self._body = body or {}
        self.content = b"x" if body is not None else b""
        self.text = str(body)

    def json(self):
        return self._body


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, params=None, json=None, timeout=None):
        self.calls.append((method, url, params, json))
        return self.responses.pop(0)


def _cal(responses, settings):
    sess = FakeSession(responses)
    return CalendarApi(lambda: None, session_factory=lambda c: sess, app_settings=settings, sleep=lambda s: None), sess


def test_list_events_pages_and_uses_single_events(settings):
    api, sess = _cal([FakeResp(200, {"items": [{"id": "a"}], "nextPageToken": "p2"}),
                      FakeResp(200, {"items": [{"id": "b"}]})], settings)
    items = api.list_events("president@lineworks-local.info", time_min=T0, time_max=T1)
    assert [i["id"] for i in items] == ["a", "b"]
    method, url, params, _ = sess.calls[0]
    assert method == "GET" and "president%40lineworks-local.info/events" in url
    assert params["singleEvents"] == "true" and params["showDeleted"] == "true" and "syncToken" not in params
    assert sess.calls[1][2]["pageToken"] == "p2"


def test_get_event_missing_is_none_and_retry_on_5xx(settings):
    api, _ = _cal([FakeResp(503, {}), FakeResp(404, {})], settings)
    assert api.get_event("president@lineworks-local.info", "ev1") is None
    api, _ = _cal([FakeResp(403, {"error": "x"})], settings)
    with pytest.raises(CalendarError):
        api.get_event("president@lineworks-local.info", "ev1")


def test_other_calendar_is_refused(settings):
    api, sess = _cal([], settings)
    with pytest.raises(UnsafeWriteError):
        api.list_events("someone@lineworks-local.info", time_min=T0, time_max=T1)
    assert sess.calls == []


META = {"properties": {"timeZone": "Asia/Tokyo"}, "sheets": [{"properties": {"sheetId": 3, "title": "01_Settings"}},
                                                             {"properties": {"sheetId": 7, "title": "03_Events"}}]}


def _sheets(responses, settings):
    sess = FakeSession(responses)
    return SheetsApi(lambda: None, session_factory=lambda c: sess, app_settings=settings, sleep=lambda s: None), sess


def test_write_setting_value_checks_key_first(settings):
    api, sess = _sheets([FakeResp(200, {"valueRanges": [{"values": [["gcal_last_sync_at"]]}]}), FakeResp(200, META),
                         FakeResp(200, {})], settings)
    api.write_setting_value("staging-sheet-id", "gcal_last_sync_at", 31, "2026-12-03T11:15:44.000Z")
    method, url, _, body = sess.calls[-1]
    assert method == "POST" and url.endswith(":batchUpdate")
    start = body["requests"][0]["updateCells"]["start"]
    assert start == {"sheetId": 3, "rowIndex": 30, "columnIndex": 1}


def test_write_setting_value_refuses_wrong_key_or_production(settings):
    api, sess = _sheets([FakeResp(200, {"valueRanges": [{"values": [["gcal_sync_token"]]}]})], settings)
    with pytest.raises(SheetsError):
        api.write_setting_value("staging-sheet-id", "gcal_last_sync_at", 31, "x")
    assert all(c[0] == "GET" for c in sess.calls)
    api, _ = _sheets([], settings)
    from app import config

    with pytest.raises(UnsafeWriteError):
        api.write_setting_value(config.PROD_SPREADSHEET_ID_FIXED, "gcal_last_sync_at", 31, "x")
    with pytest.raises(UnsafeWriteError):
        api.write_setting_value("staging-sheet-id", "gcal_sync_token", 31, "x")


def test_append_rows_only_on_row_tabs(settings):
    api, _ = _sheets([FakeResp(200, META), FakeResp(200, {})], settings)
    api.append_rows("staging-sheet-id", "03_Events", 10)
    api, _ = _sheets([], settings)
    with pytest.raises(UnsafeWriteError):
        api.append_rows("staging-sheet-id", "01_Settings", 1)
