"""権限（02_Users）とマスタ（01_Settings）の読み方が GAS と同じか。"""
import pytest

from app import masters, permissions
from app.models import EventStatus, EventType, SheetSetting, SyncState
from app import timeutil
from conftest import set_role

EMAIL = "tanaka@lineworks-local.info"


@pytest.mark.parametrize("role,enabled,expected", [
    ("editor", "TRUE", "editor"), ("Admin ", "true", "admin"), ("viewer", "TRUE", "viewer"),
    ("owner", "TRUE", "viewer"), ("", "TRUE", "viewer"), ("editor", "FALSE", "viewer"), ("editor", "false", "viewer"),
    ("editor", "", "editor"),
])
def test_role_from_users_sheet(db, settings, role, enabled, expected):
    set_role(db, EMAIL, role, enabled)
    assert permissions.role_for(db, "Tanaka@LINEWORKS-local.info", settings) == expected


def test_first_matching_row_wins_and_unknown_is_viewer(db, settings):
    set_role(db, EMAIL, "viewer", row=6)
    set_role(db, EMAIL, "admin", row=7)
    assert permissions.role_for(db, EMAIL, settings) == "viewer"
    assert permissions.role_for(db, "nobody@lineworks-local.info", settings) == "viewer"
    assert permissions.role_for(db, "", settings) == "viewer"


def test_owner_is_always_admin(db, settings):
    set_role(db, "owner@lineworks-local.info", "viewer", "FALSE")
    assert permissions.role_for(db, "owner@lineworks-local.info", settings) == "admin"
    assert permissions.can_edit(db, "owner@lineworks-local.info", settings)


def test_get_masters_like_gas(db):
    db.add_all([
        EventType(sheet_row=13, code="VISIT", label="来客", color="#111", sort_text="2", enabled_text="true"),
        EventType(sheet_row=14, code="OUT", label="", color="", sort_text="1", enabled_text="TRUE"),
        EventType(sheet_row=15, code="OFF", label="x", color="#222", sort_text="3", enabled_text="FALSE"),
        EventType(sheet_row=16, code="OTHER", label="その他", color="#333", sort_text="", enabled_text="true"),
        EventStatus(sheet_row=25, code="DONE", label="済", sort_text="1", enabled_text="true"),
    ])
    db.commit()
    m = masters.get_masters(db)
    assert m["types"] == [
        {"code": "OUT", "label": "OUT", "color": "#374151", "sort": 1},
        {"code": "VISIT", "label": "来客", "color": "#111", "sort": 2},
        {"code": "OTHER", "label": "その他", "color": "#333", "sort": 999},
    ]
    assert m["statuses"] == [{"code": "DONE", "label": "済", "sort": 1}]


def test_settings_values_last_row_wins_and_editable_months(db):
    db.add_all([
        SheetSetting(sheet_row=6, key="編集可能月数", value="3", value_kind="number"),
        SheetSetting(sheet_row=30, key="gcal_calendar_id", value="old@lineworks-local.info", value_kind="string"),
        SheetSetting(sheet_row=31, key="gcal_calendar_id", value="president@lineworks-local.info", value_kind="string"),
        SheetSetting(sheet_row=32, key="gcal_sync_enabled", value="true", value_kind="bool"),
        SheetSetting(sheet_row=33, key="gcal_last_sync_at", value="2026-12-03T11:15:44.000Z", value_kind="string"),
    ])
    db.commit()
    assert masters.setting_value(db, "gcal_calendar_id") == "president@lineworks-local.info"
    assert masters.editable_months(db) == 3
    assert masters.sync_status(db) == {"enabled": True, "lastSyncAt": "2026-12-03T11:15:44.000Z",
                                       "calendarId": "president@lineworks-local.info"}
    db.add(SyncState(key="gcal_last_sync_at", value="2026-12-03T12:00:00.000Z", updated_at=timeutil.now_utc()))
    db.commit()
    assert masters.sync_status(db)["lastSyncAt"] == "2026-12-03T12:00:00.000Z"


def test_editable_months_defaults_to_2(db):
    assert masters.editable_months(db) == 2
