"""01_Settings・02_Users の取り込み（master_sync）と、種別マスタに TRAVEL・HOLIDAY を足す案（癖 10）。"""
from datetime import datetime, timezone

import pytest

from app import masters, permissions
from app.models import EventType, SheetSetting, SheetUser, SyncState
from app.services import master_sync, write_gate
from conftest import freeze_now
from fake_sheets import FakeSheetsSession, make_api
from sheet_fixture import make_book

NOW = datetime(2026, 12, 3, 3, 0, tzinfo=timezone.utc)


def test_sync_masters_fills_tables_and_read_at(db, settings, monkeypatch):
    freeze_now(monkeypatch, NOW)
    sess = FakeSheetsSession(make_book())
    result = master_sync.sync_masters(db, api=make_api(sess, settings), app_settings=settings)
    db.commit()
    assert result["ok"] and result["changed"]
    assert result["counts"]["event_types"] >= 6 and result["counts"]["sheet_users"] == 3
    assert masters.setting_value(db, "gcal_sync_enabled") == "TRUE"
    assert masters.editable_months(db) == 2
    codes = [t["code"] for t in masters.get_masters(db)["types"]]
    assert codes == ["OUT", "VIP", "VISIT", "MEET", "DINNER", "OTHER"]
    assert [s["code"] for s in masters.get_masters(db)["statuses"]] == ["CONFIRMED", "TENTATIVE"]
    assert db.get(EventType, 13).enabled_text == "true"  # 真偽のセルは JS の String()
    assert permissions.role_for(db, "boss@lineworks-local.info", settings) == "admin"
    assert permissions.role_for(db, "view@lineworks-local.info", settings) == "viewer"
    assert db.get(SyncState, "sheet_settings_read_at").value == NOW.isoformat()
    # 読み直しても変わらなければ changed=False
    again = master_sync.sync_masters(db, api=make_api(FakeSheetsSession(make_book()), settings), app_settings=settings)
    assert again["ok"] and again["changed"] is False
    # 読むだけ（書く要求を出さない）
    assert all(c[0] == "GET" for c in sess.calls)


def test_sheet_change_replaces_rows(db, settings):
    book = make_book()
    master_sync.sync_masters(db, api=make_api(FakeSheetsSession(book), settings), app_settings=settings)
    book.tab("02_Users").set_row(8, ["view@lineworks-local.info", "editor", True])
    book.tab("02_Users").set_row(9, ["new@lineworks-local.info", "viewer", True])
    result = master_sync.sync_masters(db, api=make_api(FakeSheetsSession(book), settings), app_settings=settings)
    db.commit()
    assert result["changed"]
    assert db.get(SheetUser, 8).role == "editor" and db.get(SheetUser, 9).email == "new@lineworks-local.info"


def test_empty_or_unreadable_sheet_does_not_replace(db, settings):
    master_sync.sync_masters(db, api=make_api(FakeSheetsSession(make_book()), settings), app_settings=settings)
    db.commit()
    read_at = db.get(SyncState, "sheet_settings_read_at").value
    empty = make_book()
    empty.tab("01_Settings").cells.clear()
    result = master_sync.sync_masters(db, api=make_api(FakeSheetsSession(empty), settings), app_settings=settings)
    assert result["ok"] is False
    assert db.query(SheetSetting).count() > 0
    assert db.get(SyncState, "sheet_settings_read_at").value == read_at
    other = make_book("other-id")
    result = master_sync.sync_masters(db, api=make_api(FakeSheetsSession(other), settings), app_settings=settings)
    assert result["ok"] is False and "404" in result["error"]


@pytest.mark.real_write_gate
def test_master_sync_opens_the_staging_write_gate(db, settings, monkeypatch):
    freeze_now(monkeypatch, NOW)
    assert write_gate.check(db, settings, NOW)[0] is False
    master_sync.sync_masters(db, api=make_api(FakeSheetsSession(make_book()), settings), app_settings=settings)
    db.commit()
    assert write_gate.check(db, settings, NOW) == (True, "")


def test_missing_type_rows_plan_for_travel_and_holiday():
    book = make_book()
    u = book.read("'01_Settings'!A1:E", "UNFORMATTED_VALUE")
    f = book.read("'01_Settings'!A1:E", "FORMATTED_VALUE")
    types = master_sync.parse_types(u, f)
    plan = master_sync.missing_type_rows(types)
    assert plan["missing"] == ["TRAVEL", "HOLIDAY"] and plan["problems"] == []
    rows = plan["rows"]
    assert [r["values"][0] for r in rows] == ["TRAVEL", "HOLIDAY"]
    assert [r["values"][1] for r in rows] == ["出張", "休み"]
    assert [r["values"][3] for r in rows] == [7, 8] and all(r["values"][4] is True for r in rows)
    used = {t["color"].upper() for t in types}
    assert all(r["values"][2].upper() not in used for r in rows)
    assert len({r["values"][2] for r in rows}) == 2
    assert all(19 <= r["row"] <= 23 for r in rows)  # 種別マスタの空いた行（状態マスタの前）
    done = master_sync.parse_types(*(lambda b: (b.read("'01_Settings'!A1:E", "UNFORMATTED_VALUE"),
                                                b.read("'01_Settings'!A1:E", "FORMATTED_VALUE")))(
        make_book(with_travel_holiday=True)))
    assert master_sync.missing_type_rows(done)["rows"] == []


def test_worker_registration_intervals():
    from app import worker

    master_sync.register_worker()
    from app.services import reconcile

    reconcile.register_worker()
    s = worker.schedules()
    assert s["master_sync"].every_minutes == 5 and s["master_sync"].run_at_startup
    assert s["reconcile"].at == (2, 10)
