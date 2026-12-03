"""行の反映の待ち行列（outbox）とシートへ書く前の関所（write_gate）。"""
from datetime import date, datetime, timedelta, timezone

import pytest

from app import sheet_queue, timeutil
from app.models import DaySetting, Event, Note, Outbox, SheetSetting, SyncState
from app.services import write_gate
from conftest import make_settings

NOW = datetime(2026, 12, 3, 3, 0, tzinfo=timezone.utc)


def _event(db, eid="ev1"):
    db.add(Event(gcal_event_id=eid, date=date(2026, 12, 3), created_at=NOW, updated_at=NOW))
    db.flush()


def test_enqueue_creates_and_updates_outbox(db):
    _event(db)
    assert sheet_queue.enqueue_event_row(db, "ev1") == 2
    state = db.get(Outbox, ("events", "ev1"))
    assert state.desired_version == 2 and state.synced_version == 0 and state.seq == 1
    sheet_queue.enqueue_event_row(db, "ev1")
    assert db.get(Outbox, ("events", "ev1")).desired_version == 3
    assert sheet_queue.pending_count(db) == 1
    assert not sheet_queue.is_synced(db, "events", "ev1", 3)


def test_all_row_tables_can_be_enqueued(db):
    db.add_all([Note(month_key="2026-12", note="a"), DaySetting(date=date(2026, 12, 5), type="HOLIDAY"),
                SyncState(key="gcal_last_sync_at", value="x", updated_at=NOW)])
    db.flush()
    sheet_queue.enqueue_note_row(db, "2026-12")
    sheet_queue.enqueue_day_setting_row(db, date(2026, 12, 5))
    sheet_queue.enqueue_setting_cell(db, "gcal_last_sync_at")
    assert {(o.table_name, o.pk) for o in db.query(Outbox)} == {
        ("notes", "2026-12"), ("day_settings", "2026-12-05"), ("sync_state", "gcal_last_sync_at")}
    assert sheet_queue.pk_value("day_settings", "2026-12-05") == date(2026, 12, 5)


def test_other_sync_state_keys_are_never_written(db):
    db.add(SyncState(key="sheet_settings_read_at", value="x", updated_at=NOW))
    db.flush()
    with pytest.raises(ValueError):
        sheet_queue.mark_dirty(db, "sync_state", "sheet_settings_read_at")
    with pytest.raises(ValueError):
        sheet_queue.mark_dirty(db, "sheet_users", "6")
    with pytest.raises(ValueError):
        sheet_queue.enqueue_event_row(db, "missing")


def _read_at(db, when, migrated=None):
    db.merge(SyncState(key="sheet_settings_read_at", value=when.isoformat(), updated_at=when))
    if migrated is not None:
        db.merge(SheetSetting(sheet_row=40, key="vps_migrated_to_url", value=migrated, value_kind="string"))
    db.commit()


@pytest.mark.real_write_gate
def test_gate_closed_until_settings_are_read(db, settings):
    ok, reason = write_gate.check(db, settings, NOW)
    assert not ok and "01_Settings" in reason


@pytest.mark.real_write_gate
def test_gate_staging_needs_fresh_read_only(db, settings):
    _read_at(db, NOW - timedelta(minutes=3))
    assert write_gate.check(db, settings, NOW) == (True, "")
    assert not write_gate.check(db, settings, NOW + timedelta(minutes=20))[0]


@pytest.mark.real_write_gate
def test_gate_production_needs_migration_mode(db):
    prod = make_settings(app_env="production", staging_spreadsheet_id="")
    _read_at(db, NOW)
    assert not write_gate.check(db, prod, NOW)[0]
    _read_at(db, NOW, migrated="https://elsewhere.example.com")
    assert not write_gate.check(db, prod, NOW)[0]
    _read_at(db, NOW, migrated="https://leader.lineworks-local.net/")
    assert write_gate.check(db, prod, NOW) == (True, "")
    status = write_gate.status(db, prod, NOW)
    assert status["allowed"] and status["migratedToUrl"] == "https://leader.lineworks-local.net/"


def test_timeutil_month_helpers():
    assert timeutil.base_month(datetime(2026, 11, 30, 15, 30, tzinfo=timezone.utc)) == "2026-12"  # JST では 12/1
    assert timeutil.add_months("2026-12", 1) == "2027-01" and timeutil.add_months("2026-01", -1) == "2025-12"
    assert timeutil.month_last_day("2027-02") == date(2027, 2, 28)
    assert timeutil.iso_utc_z(datetime(2026, 12, 3, 11, 15, 44, 123456, tzinfo=timezone.utc)) == "2026-12-03T11:15:44.123Z"
