"""画面の RPC（担当 C。仕様書 4 章）。画面と同じ形（POST /api/rpc/<name>、{"args": [...]}）で呼ぶ。"""
from datetime import date, datetime, timezone

import pytest
from sqlalchemy import select

from app.models import AuditLog, DaySetting, Event, Note, Outbox, SheetSetting
from app.services import calendar_sync
from app.services.calendar_api import CalendarError
from conftest import freeze_now, rpc_call, set_role
from test_calendar_sync import CAL, FakeCalendar, settings_rows, timed

OWNER = "owner@lineworks-local.info"  # conftest の BOOTSTRAP_ADMINS
EDITOR = "editor@lineworks-local.info"
VIEWER = "viewer@lineworks-local.info"
ADMIN = "admin@lineworks-local.info"
STRANGER = "stranger@lineworks-local.info"
NOW = datetime(2026, 12, 3, 3, 0, tzinfo=timezone.utc)  # JST 2026-12-03 12:00


def jst(y, m, d, hh=0, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=calendar_sync.timeutil.JST)


@pytest.fixture
def setup(db, register_domain, monkeypatch):
    freeze_now(monkeypatch, NOW)
    settings_rows(db)
    set_role(db, EDITOR, "editor")
    set_role(db, VIEWER, "viewer")
    set_role(db, ADMIN, "admin")
    cal = FakeCalendar()
    monkeypatch.setattr(calendar_sync, "api_factory", lambda d: cal)
    monkeypatch.setattr(calendar_sync, "LOCK_WAIT_SECONDS", 0)
    return cal


def add_event(db, eid, day, **kw):
    values = dict(gcal_event_id=eid, date=day, gcal_title=eid, created_at=NOW, updated_at=NOW)
    values.update(kw)
    db.add(Event(**values))
    db.commit()


def outbox(db, table):
    return {o.pk: o.desired_version for o in db.scalars(select(Outbox).where(Outbox.table_name == table))}


# ===== 権限 =====


@pytest.mark.parametrize("email,role", [(VIEWER, "viewer"), (EDITOR, "editor"), (ADMIN, "admin"),
                                        (STRANGER, "viewer"), (OWNER, "admin")])
def test_roles_in_bootstrap(client, db, login_as, setup, email, role):
    login_as(email)
    body = rpc_call(client, "getBootstrap").json()
    assert body["ok"] is True and body["user"] == {"email": email, "role": role}


def test_disabled_user_is_viewer(client, db, login_as, setup):
    set_role(db, "off@lineworks-local.info", "admin", enabled="FALSE")
    login_as("off@lineworks-local.info")
    assert rpc_call(client, "getBootstrap").json()["user"]["role"] == "viewer"
    assert rpc_call(client, "upsertNote", "2026-12", "x").json() == {"ok": False, "error": "FORBIDDEN"}


@pytest.mark.parametrize("email", [VIEWER, STRANGER])
def test_viewers_cannot_write(client, db, login_as, setup, email):
    add_event(db, "e1", date(2026, 12, 5))
    login_as(email)
    forbidden = {"ok": False, "error": "FORBIDDEN"}
    assert rpc_call(client, "saveBoardOverride", {"gcal_event_id": "e1", "board_title": "x"}).json() == forbidden
    assert rpc_call(client, "upsertNote", "2026-12", "x").json() == forbidden
    assert rpc_call(client, "setDaySetting", "2026-12-05", "HOLIDAY", "").json() == forbidden
    assert rpc_call(client, "resetAndResync").status_code == 403
    assert rpc_call(client, "diagnoseGcalSync").status_code == 403
    assert db.get(Event, "e1").board_title == ""
    assert outbox(db, "events") == {}


@pytest.mark.parametrize("email", [EDITOR, ADMIN, OWNER])
def test_editors_can_write(client, db, login_as, setup, email):
    add_event(db, "e1", date(2026, 12, 5))
    login_as(email)
    assert rpc_call(client, "saveBoardOverride", {"gcal_event_id": "e1", "board_title": "x"}).json() == {
        "ok": True, "gcal_event_id": "e1"}


def test_admin_functions_for_editor_are_403(client, db, login_as, setup):
    login_as(EDITOR)
    assert rpc_call(client, "resetAndResync").json() == {"ok": False, "error": "FORBIDDEN"}
    assert rpc_call(client, "diagnoseGcalSync").status_code == 403


# ===== saveBoardOverride =====


def test_save_board_override_writes_board_columns_only(client, db, login_as, setup):
    add_event(db, "e1", date(2026, 12, 5), gcal_title="元", gcal_description="説明", gcal_updated="u",
              type="OTHER", sheet_row=9)
    login_as(EDITOR)
    body = rpc_call(client, "saveBoardOverride", {
        "gcal_event_id": " e1 ", "board_title": "新件名", "board_location": "本社", "board_memo": "持ち物",
        "type": "VIP", "display_order": 2, "pin": "TRUE", "hidden": True,
        "date": "2026-12-25", "start_time": "09:00"}).json()
    assert body == {"ok": True, "gcal_event_id": "e1"}
    db.expire_all()
    row = db.get(Event, "e1")
    assert (row.board_title, row.board_location, row.board_memo, row.type, row.display_order, row.pin) == (
        "新件名", "本社", "持ち物", "VIP", 2, True)
    assert row.hidden is False  # GAS と同じく hidden は使わない
    assert row.date == date(2026, 12, 5) and row.start_time == ""  # 日付・時刻は保存しない（癖 1）
    assert (row.gcal_title, row.gcal_description, row.gcal_updated) == ("元", "説明", "u")
    assert row.board_updated_at == NOW and row.board_updated_by == EDITOR
    assert outbox(db, "events") == {"e1": row.row_version}
    audit = db.scalars(select(AuditLog)).one()
    assert audit.fn == "saveBoardOverride" and audit.ok is True and "e1" in audit.target_ids


def test_save_board_override_only_given_fields(client, db, login_as, setup):
    add_event(db, "e1", date(2026, 12, 5), board_title="残す", board_memo="残すメモ", display_order=5, pin=True)
    login_as(EDITOR)
    rpc_call(client, "saveBoardOverride", {"gcal_event_id": "e1", "board_location": "会議室", "display_order": ""})
    db.expire_all()
    row = db.get(Event, "e1")
    assert (row.board_title, row.board_memo, row.board_location, row.display_order, row.pin) == (
        "残す", "残すメモ", "会議室", None, True)


@pytest.mark.parametrize("payload,error", [
    (None, "INVALID: gcal_event_id が必要です"),
    ({}, "INVALID: gcal_event_id が必要です"),
    ({"gcal_event_id": ""}, "INVALID: gcal_event_id が必要です"),
    ({"gcal_event_id": "nope"}, "NOT_FOUND: 対象イベントがありません"),
])
def test_save_board_override_errors(client, db, login_as, setup, payload, error):
    add_event(db, "e1", date(2026, 12, 5))
    login_as(EDITOR)
    assert rpc_call(client, "saveBoardOverride", payload).json() == {"ok": False, "error": error}


def test_save_board_override_on_empty_events(client, db, login_as, setup):
    login_as(EDITOR)
    assert rpc_call(client, "saveBoardOverride", {"gcal_event_id": "x"}).json() == {
        "ok": False, "error": "NOT_FOUND: Eventsが空です"}


OUT = {"ok": False, "error": "OUT_OF_EDITABLE_RANGE: 当月＋翌月のみ編集可能です"}


@pytest.mark.parametrize("now,day,ok", [
    # JST 12/1 0:00（UTC は 11/30 15:00）→ 今月は 12 月。編集できるのは 12/1〜1/31
    (jst(2026, 12, 1, 0, 0), date(2026, 11, 30), False),
    (jst(2026, 12, 1, 0, 0), date(2026, 12, 1), True),
    (jst(2026, 12, 1, 0, 0), date(2027, 1, 31), True),
    (jst(2026, 12, 1, 0, 0), date(2027, 2, 1), False),
    # JST 11/30 23:59 → 今月はまだ 11 月。編集できるのは 11/1〜12/31
    (jst(2026, 11, 30, 23, 59), date(2026, 11, 30), True),
    (jst(2026, 11, 30, 23, 59), date(2026, 12, 31), True),
    (jst(2026, 11, 30, 23, 59), date(2027, 1, 1), False),
    (jst(2026, 11, 30, 23, 59), date(2026, 10, 31), False),
    # JST 1/31 23:59 → 1 月。1/1〜2/28
    (jst(2027, 1, 31, 23, 59), date(2027, 2, 28), True),
    (jst(2027, 1, 31, 23, 59), date(2027, 3, 1), False),
])
def test_editable_range_boundaries(client, db, login_as, setup, monkeypatch, now, day, ok):
    freeze_now(monkeypatch, now)
    add_event(db, "e", day)
    login_as(EDITOR)
    expected = {"ok": True, "gcal_event_id": "e"} if ok else OUT
    assert rpc_call(client, "saveBoardOverride", {"gcal_event_id": "e", "board_title": "x"}).json() == expected
    expected_day = {"ok": True, "action": "created"} if ok else OUT
    assert rpc_call(client, "setDaySetting", day.isoformat(), "HOLIDAY", "").json() == expected_day


def test_editable_months_setting(client, db, login_as, setup):
    db.get(SheetSetting, 6).value = "3"
    db.commit()
    add_event(db, "e", date(2027, 2, 28))
    login_as(EDITOR)
    assert rpc_call(client, "saveBoardOverride", {"gcal_event_id": "e"}).json()["ok"] is True
    body = rpc_call(client, "getBootstrap").json()
    assert body["range"] == {"fromISO": "2026-12-01", "toISO": "2027-02-28"}
    assert body["settings"]["editableMonths"] == 3


def test_event_without_date_cannot_be_edited(client, db, login_as, setup):
    add_event(db, "nodate", None)
    login_as(EDITOR)
    assert rpc_call(client, "saveBoardOverride", {"gcal_event_id": "nodate"}).json() == OUT


# ===== upsertNote =====


def test_upsert_note(client, db, login_as, setup):
    login_as(EDITOR)
    assert rpc_call(client, "upsertNote", "2026-12", "今月の備考").json() == {"ok": True}
    assert rpc_call(client, "upsertNote", "2027-01", None).json() == {"ok": True}
    assert rpc_call(client, "upsertNote", "2026-12", "直した").json() == {"ok": True}
    db.expire_all()
    note = db.get(Note, "2026-12")
    assert note.note == "直した" and note.updated_by == EDITOR and note.updated_at == NOW
    assert db.get(Note, "2027-01").note == ""
    assert set(outbox(db, "notes")) == {"2026-12", "2027-01"}
    assert rpc_call(client, "getBootstrap").json()["notes"] == {"2026-12": "直した", "2027-01": ""}


@pytest.mark.parametrize("month,error", [("2026-11", "OUT_OF_EDITABLE_RANGE"), ("2027-02", "OUT_OF_EDITABLE_RANGE"),
                                         ("2026-1", "INVALID_MONTH"), ("2026-12-01", "INVALID_MONTH"),
                                         (None, "INVALID_MONTH"), (202612, "INVALID_MONTH")])
def test_upsert_note_errors(client, db, login_as, setup, month, error):
    login_as(EDITOR)
    assert rpc_call(client, "upsertNote", month, "x").json() == {"ok": False, "error": error}
    assert outbox(db, "notes") == {}


# ===== setDaySetting =====


def test_set_day_setting_create_update_remove(client, db, login_as, setup):
    login_as(EDITOR)
    assert rpc_call(client, "setDaySetting", "2026-12-12", "WORKDAY", "出勤").json() == {"ok": True, "action": "created"}
    assert rpc_call(client, "setDaySetting", "2026-12-12", "HOLIDAY", None).json() == {"ok": True, "action": "updated"}
    db.expire_all()
    row = db.get(DaySetting, date(2026, 12, 12))
    assert (row.type, row.memo, row.updated_by) == ("HOLIDAY", "", EDITOR)
    assert rpc_call(client, "getBootstrap").json()["daySettings"] == {"2026-12-12": "HOLIDAY"}

    # 解除: 行は残し、B〜E を空にする（仕様書 7-2）
    assert rpc_call(client, "setDaySetting", "2026-12-12", "", "").json() == {"ok": True, "action": "removed"}
    db.expire_all()
    row = db.get(DaySetting, date(2026, 12, 12))
    assert (row.type, row.memo, row.updated_at, row.updated_by) == ("", "", None, "")
    version = row.row_version
    assert outbox(db, "day_settings") == {"2026-12-12": version}
    assert rpc_call(client, "getBootstrap").json()["daySettings"] == {}

    # もう一度解除しても行は変わらない。入れ直すと created（GAS では行が無い状態から足すのと同じ）
    assert rpc_call(client, "setDaySetting", "2026-12-12", None, "").json() == {"ok": True, "action": "removed"}
    db.expire_all()
    assert db.get(DaySetting, date(2026, 12, 12)).row_version == version
    assert rpc_call(client, "setDaySetting", "2026-12-12", "WORKDAY", "").json() == {"ok": True, "action": "created"}


def test_remove_day_setting_that_does_not_exist(client, db, login_as, setup):
    login_as(EDITOR)
    assert rpc_call(client, "setDaySetting", "2026-12-13", "", "").json() == {"ok": True, "action": "removed"}
    assert db.get(DaySetting, date(2026, 12, 13)) is None


@pytest.mark.parametrize("value", ["2026-12-32", "bad", "", None, "2026/12/05"])
def test_set_day_setting_invalid_date(client, db, login_as, setup, value):
    login_as(EDITOR)
    assert rpc_call(client, "setDaySetting", value, "HOLIDAY", "").json() == OUT


# ===== getBootstrap =====


def test_bootstrap_events_view_and_order(client, db, login_as, setup):
    add_event(db, "t-late", date(2026, 12, 5), start_time="15:00", end_time="16:00", sheet_row=6)
    add_event(db, "t-early", date(2026, 12, 5), start_time="09:00", end_time="10:00", sheet_row=7)
    add_event(db, "allday", date(2026, 12, 5), is_all_day=True, sheet_row=8)
    add_event(db, "pinned", date(2026, 12, 5), start_time="18:00", pin=True, sheet_row=9)
    add_event(db, "ordered", date(2026, 12, 5), start_time="08:00", display_order=1, sheet_row=10)
    add_event(db, "notime", date(2026, 12, 5), start_time="", sheet_row=11)
    add_event(db, "day4", date(2026, 12, 4), start_time="23:00", sheet_row=12)
    add_event(db, "deleted", date(2026, 12, 5), gcal_is_deleted=True)
    add_event(db, "before", date(2026, 11, 30))
    add_event(db, "after", date(2027, 2, 1))
    add_event(db, "spans", date(2026, 11, 29), end_date=date(2026, 12, 2), is_all_day=True)  # 範囲の前に始まる
    add_event(db, "hidden", date(2026, 12, 6), hidden=True)  # GAS と同じく hidden でも出す
    login_as(VIEWER)
    events = rpc_call(client, "getBootstrap").json()["events"]
    assert [e["gcal_event_id"] for e in events] == [
        "spans", "day4", "pinned", "allday", "t-early", "t-late", "notime", "ordered", "hidden"]


def test_bootstrap_event_fields(client, db, login_as, setup):
    add_event(db, "e", date(2026, 12, 14), end_date=date(2026, 12, 16), is_all_day=True,
              gcal_title=" 元 ", gcal_location="大阪", gcal_description="説明", board_title=" 上書き ",
              board_memo="メモ", type="TRAVEL", gcal_status="confirmed", sheet_row=20)
    add_event(db, "f", date(2026, 12, 15), gcal_title="件名", gcal_description="", board_memo="")
    login_as(VIEWER)
    events = {e["gcal_event_id"]: e for e in rpc_call(client, "getBootstrap").json()["events"]}
    assert events["e"] == {
        "gcal_event_id": "e", "event_id": "e", "date": "2026-12-14", "end_date": "2026-12-16",
        "start_time": "", "end_time": "", "is_all_day": True, "title": "上書き", "location": "大阪",
        "memo": "メモ\n――――\n説明", "gcal_title": "元", "gcal_location": "大阪", "gcal_description": "説明",
        "board_title": "上書き", "board_location": "", "board_memo": "メモ", "type": "TRAVEL",
        "display_order": 0, "pin": False, "gcal_status": "confirmed", "_row": 20, "board_updated_at": ""}
    assert events["f"]["title"] == "件名" and events["f"]["memo"] == "" and events["f"]["end_date"] == "2026-12-15"
    assert events["f"]["_row"] is None


def test_bootstrap_shape_with_sync_status(client, db, login_as, setup):
    login_as(VIEWER)
    body = rpc_call(client, "getBootstrap").json()
    assert set(body) == {"ok", "user", "settings", "masters", "range", "events", "notes", "daySettings", "syncStatus",
                         "notesUpdatedAt", "daySettingsUpdatedAt"}
    assert body["settings"] == {"tz": "Asia/Tokyo", "baseMonth": "2026-12", "editableMonths": 2}
    assert body["syncStatus"] == {"enabled": True, "lastSyncAt": None, "calendarId": CAL}


# ===== manualSyncNow =====


def test_manual_sync_by_anyone(client, db, login_as, setup):
    setup.items = [timed("g1", "2026-12-05T01:00:00Z", "2026-12-05T02:00:00Z", summary="来客")]
    login_as(STRANGER)
    body = rpc_call(client, "manualSyncNow").json()
    assert body["ok"] is True and body["created"] == 1 and body["updated"] == 0
    boot = rpc_call(client, "getBootstrap").json()
    assert [e["gcal_event_id"] for e in boot["events"]] == ["g1"]
    assert boot["syncStatus"]["lastSyncAt"] == "2026-12-03T03:00:00.000Z"
    assert rpc_call(client, "manualSyncNow").json()["skipped"] == 1


def test_manual_sync_error_is_returned(client, db, login_as, setup):
    setup.list_error = CalendarError("Calendar API が失敗しました（403）", 403)
    login_as(EDITOR)
    assert rpc_call(client, "manualSyncNow").json() == {"ok": False, "error": "Calendar API が失敗しました（403）"}


# ===== listArchive =====


def test_list_archive(client, db, login_as, setup):
    add_event(db, "a", date(2026, 10, 5), start_time="10:00", end_time="11:00", type="MEET",
              gcal_title="会議", gcal_description="説明")
    add_event(db, "b", date(2026, 10, 2), is_all_day=True, gcal_is_deleted=True, gcal_title="消えた")
    add_event(db, "c", date(2026, 9, 29), end_date=date(2026, 10, 1), is_all_day=True, gcal_title="またぐ")
    add_event(db, "d", date(2026, 11, 1), gcal_title="翌月")
    login_as(VIEWER)
    body = rpc_call(client, "listArchive", "2026-10").json()
    assert body["ok"] is True
    assert [(e["title"], e["is_deleted"]) for e in body["events"]] == [("またぐ", False), ("消えた", True), ("会議", False)]
    assert body["events"][2] == {"date": "2026-10-05", "end_date": "2026-10-05", "start_time": "10:00",
                                 "end_time": "11:00", "is_all_day": False, "type": "MEET", "title": "会議",
                                 "location": "", "memo": "説明", "is_deleted": False}
    assert body["events"][0]["end_date"] == "2026-10-01"


@pytest.mark.parametrize("month", ["2026-13", "bad", None, "2026-1"])
def test_list_archive_invalid_month(client, db, login_as, setup, month):
    login_as(VIEWER)
    assert rpc_call(client, "listArchive", month).json() == {"ok": False, "error": "INVALID_MONTH"}


# ===== 管理者 =====


def test_reset_and_resync_keeps_board(client, db, login_as, setup):
    add_event(db, "r", date(2026, 12, 5), gcal_title="古い", gcal_updated="2026-12-09T00:00:00Z",
              board_title="書き足し", type="VIP")
    setup.items = [timed("r", "2026-12-05T01:00:00Z", "2026-12-05T02:00:00Z", summary="正しい",
                         updated="2026-12-01T00:00:00Z"),
                   timed("n", "2026-12-06T01:00:00Z", "2026-12-06T02:00:00Z")]
    login_as(OWNER)
    assert rpc_call(client, "resetAndResync").json() == {"ok": True, "cleared": 0, "synced": 2}
    db.expire_all()
    row = db.get(Event, "r")
    assert (row.gcal_title, row.board_title, row.type) == ("正しい", "書き足し", "VIP")


def test_reset_and_resync_failure(client, db, login_as, setup):
    db.get(SheetSetting, 3).value = "FALSE"
    db.commit()
    login_as(ADMIN)
    assert rpc_call(client, "resetAndResync").json() == {"ok": False, "error": "SYNC_DISABLED", "cleared": 0,
                                                         "synced": 0}


def test_diagnose(client, db, login_as, setup):
    login_as(OWNER)
    body = rpc_call(client, "diagnoseGcalSync").json()
    assert body["ok"] is True and body["issues"] == [] and body["calendarAccess"] is True
    assert body["settings"] == {"calendarId": CAL, "enabled": "TRUE", "lastSyncAt": None}
    assert "sheetWriteGate" in body and body["pendingRows"] == 0

    setup.list_error = CalendarError("no access", 403)
    db.get(SheetSetting, 3).value = "FALSE"
    db.commit()
    body = rpc_call(client, "diagnoseGcalSync").json()
    assert body["ok"] is False and body["calendarAccess"] is False
    assert body["issues"] == ["同期が無効です（gcal_sync_enabledをTRUEに設定）", "カレンダーにアクセスできません: no access"]


def test_diagnose_without_calendar_id(client, db, login_as, setup):
    db.get(SheetSetting, 2).value = ""
    db.commit()
    login_as(OWNER)
    body = rpc_call(client, "diagnoseGcalSync").json()
    assert body["issues"] == ["カレンダーIDが未設定です（gcal_calendar_idを設定）"] and "calendarAccess" not in body
