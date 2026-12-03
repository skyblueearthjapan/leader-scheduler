"""行の反映（row_sync）。Sheets API は偽物（HTTP の口ごと。本物の SheetsApi と safety を通す）。"""
from datetime import date, datetime, timedelta, timezone

import pytest

from app import config, sheet_queue, timeutil
from app.models import DaySetting, Event, JobRun, Note, Outbox, SheetSetting, SyncState
from app.services import row_sync
from app.services import sheet_codec as codec
from fake_sheets import FakeSheetsSession, make_api
from sheet_fixture import make_book

NOW = datetime(2026, 12, 3, 3, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _reset_lane():
    row_sync.reset_lane()
    yield
    row_sync.reset_lane()


def _setup(settings, book=None):
    book = book or make_book()
    sess = FakeSheetsSession(book)
    return book, sess, make_api(sess, settings)


def _new_event(db, eid="ev-new", **kw):
    values = dict(gcal_event_id=eid, date=date(2026, 12, 9), start_time="10:00", end_time="11:30",
                  gcal_title="会議", gcal_updated="2026-12-03T01:00:00.000Z", gcal_status="confirmed", type="MEET",
                  gcal_imported_at=NOW, created_at=NOW, updated_at=NOW)
    values.update(kw)
    db.add(Event(**values))
    db.flush()
    sheet_queue.enqueue_event_row(db, eid)
    db.commit()


def _migrated_event(db, book, eid, row):
    """シートの row 行目を移行した状態（反映済み）で DB に入れる。"""
    tab = book.tab("03_Events")
    urow = book.read(f"'03_Events'!A{row}:U{row}", "UNFORMATTED_VALUE")[0]
    record, kinds, logical = codec.decode_row(codec.EVENTS, urow, urow, "Asia/Tokyo")
    record.update(sheet_row=row, cell_kinds=kinds, created_at=NOW, updated_at=NOW, end_date=record["date"])
    db.add(Event(**record))
    synced = codec.snapshot(codec.EVENTS, logical)
    synced[codec.KINDS_KEY] = kinds
    db.add(Outbox(table_name="events", pk=eid, desired_version=1, synced_version=1, synced_values=synced,
                  state="ok", attempts=0, seq=row))
    db.commit()
    assert tab is not None


def test_new_row_goes_after_last_used_row_and_records_row(db, session_factory, settings):
    book, sess, api = _setup(settings)
    _new_event(db)
    result = row_sync.run_once(session_factory, api=api, app_settings=settings)
    assert result["ok"] and result["written"] == 1
    # 最後に値がある行は 13 行目、表は 14 行 → 14 行目に書く（行を足さない）
    db.expire_all()
    assert db.get(Event, "ev-new").sheet_row == 14
    st = db.get(Outbox, ("events", "ev-new"))
    assert st.synced_version == st.desired_version and st.state == "ok"
    tab = book.tab("03_Events")
    assert tab.cell(14, 0) == {"userEnteredValue": {"stringValue": "ev-new"}}
    b = tab.cell(14, 1)
    assert b["userEnteredValue"]["numberValue"] == codec.date_to_serial(date(2026, 12, 9))
    assert b["userEnteredFormat"]["numberFormat"]["type"] == "DATE"
    assert tab.cell(14, 2) == {"userEnteredValue": {"stringValue": "10:00"},
                               "userEnteredFormat": {"numberFormat": {"type": "TEXT"}}}
    assert tab.cell(14, 4) == {"userEnteredValue": {"boolValue": False}}
    assert tab.cell(14, 20) == {"userEnteredValue": {"stringValue": timeutil.iso_utc_z(NOW)}}
    assert tab.cell(14, 18) == {}  # S（board_updated_at）は空
    assert not any("appendDimension" in r for r in sess.batch_requests())


def test_rows_are_appended_with_append_dimension_when_sheet_is_full(db, session_factory, settings):
    book, sess, api = _setup(settings)
    _new_event(db, "ev-a")
    _new_event(db, "ev-b")
    row_sync.run_once(session_factory, api=api, app_settings=settings)
    db.expire_all()
    assert (db.get(Event, "ev-a").sheet_row, db.get(Event, "ev-b").sheet_row) == (14, 15)
    appends = [r for r in sess.batch_requests() if "appendDimension" in r]
    assert appends == [{"appendDimension": {"sheetId": book.tab("03_Events").sheet_id, "dimension": "ROWS",
                                            "length": 1}}]
    assert book.tab("03_Events").row_count == 15
    # values.append・values.update は使わない
    assert all(":batchUpdate" in c[1] for c in sess.writes)


def test_existing_row_writes_only_changed_columns_at_same_row(db, session_factory, settings):
    book, sess, api = _setup(settings)
    _migrated_event(db, book, "ev-strdate", 9)
    ev = db.get(Event, "ev-strdate")
    ev.board_title = "B社 面談"
    ev.display_order = 5
    sheet_queue.enqueue_event_row(db, "ev-strdate")
    db.commit()
    before = {k: dict(v) for k, v in book.tab("03_Events").cells.items()}
    result = row_sync.run_once(session_factory, api=api, app_settings=settings)
    assert result["written"] == 1
    reqs = sess.batch_requests()
    starts = sorted((r["updateCells"]["start"]["rowIndex"], r["updateCells"]["start"]["columnIndex"]) for r in reqs)
    assert starts == [(8, 11), (8, 15)]  # 9 行目の L と P だけ
    after = book.tab("03_Events").cells
    changed = {k for k in set(before) | set(after) if before.get(k) != after.get(k)}
    assert changed == {(8, 11), (8, 15)}
    # 文字の日付・文字の TRUE の行の型は変えない
    assert after[(8, 1)] == {"userEnteredValue": {"stringValue": "2026-12-06"}}
    assert after[(8, 16)] == {"userEnteredValue": {"stringValue": "TRUE"}}
    db.expire_all()
    assert db.get(Event, "ev-strdate").sheet_row == 9


def test_row_moved_by_hand_is_found_by_key(db, session_factory, settings):
    book, sess, api = _setup(settings)
    _migrated_event(db, book, "ev-visit", 13)
    tab = book.tab("03_Events")
    # 人が 13 行目を 14 行目に動かした
    for c in range(21):
        if (12, c) in tab.cells:
            tab.cells[(13, c)] = tab.cells.pop((12, c))
    ev = db.get(Event, "ev-visit")
    ev.board_memo = "メモ"
    sheet_queue.enqueue_event_row(db, "ev-visit")
    db.commit()
    row_sync.run_once(session_factory, api=api, app_settings=settings)
    db.expire_all()
    assert db.get(Event, "ev-visit").sheet_row == 14
    assert tab.cell(14, 13) == {"userEnteredValue": {"stringValue": "メモ"}}


def test_missing_row_is_blocked_not_written(db, session_factory, settings):
    book, sess, api = _setup(settings)
    _migrated_event(db, book, "ev-visit", 13)
    for c in range(21):
        book.tab("03_Events").cells.pop((12, c), None)
    db.get(Event, "ev-visit").board_memo = "x"
    sheet_queue.enqueue_event_row(db, "ev-visit")
    db.commit()
    result = row_sync.run_once(session_factory, api=api, app_settings=settings)
    assert result["blocked"] == 1 and sess.writes == []
    st = db.get(Outbox, ("events", "ev-visit"))
    db.refresh(st)
    assert st.state == "blocked" and "見つかりません" in st.last_error
    assert row_sync.status(db)["blocked"][0]["pk"] == "ev-visit"


@pytest.mark.real_write_gate
def test_closed_write_gate_writes_nothing(db, session_factory, settings):
    book, sess, api = _setup(settings)
    _new_event(db)
    result = row_sync.run_once(session_factory, api=api, app_settings=settings)
    assert result["ok"] is False and "01_Settings" in result["gate"] and result["skipped"] == 1
    assert sess.calls == []
    halts = db.query(JobRun).filter(JobRun.kind == "row_sync").all()
    assert len(halts) == 1 and halts[0].summary_json["halted"]
    row_sync.run_once(session_factory, api=api, app_settings=settings)
    assert db.query(JobRun).filter(JobRun.kind == "row_sync").count() == 1  # 同じ理由は 1 回だけ記録
    assert db.get(Outbox, ("events", "ev-new")).synced_version == 0


class _ProdFromStaging:
    """staging なのに書き込み先が本番の ID になってしまった設定（設定の確かめをすり抜けた想定）。"""

    def __init__(self, base):
        self._base = base

    def __getattr__(self, name):
        return getattr(self._base, name)

    @property
    def db_spreadsheet_id(self):
        return config.PROD_SPREADSHEET_ID_FIXED


def test_safety_refuses_production_sheet_from_staging(db, session_factory, settings):
    shim = _ProdFromStaging(settings)
    book = make_book(config.PROD_SPREADSHEET_ID_FIXED)
    sess = FakeSheetsSession(book)
    api = make_api(sess, shim)
    _new_event(db)
    result = row_sync.run_once(session_factory, api=api, app_settings=shim)
    assert result["ok"] is False and "安全装置" in result["halted"]
    assert sess.writes == []
    st = db.get(Outbox, ("events", "ev-new"))
    db.refresh(st)
    assert st.state == "blocked"


def test_sheets_failure_is_retried_later(db, session_factory, settings):
    book, sess, api = _setup(settings)
    sess.fail_batch_update = 2  # まとめ書きも行ごとの書き直しも失敗
    _new_event(db)
    result = row_sync.run_once(session_factory, api=api, app_settings=settings)
    assert result["failed"] == 1
    st = db.get(Outbox, ("events", "ev-new"))
    db.refresh(st)
    assert st.state == "retry" and st.attempts == 1 and "400" in st.last_error
    assert st.next_try_at > timeutil.now_utc() + timedelta(seconds=5)
    # 待ちの間は選ばない
    again = row_sync.run_once(session_factory, api=api, app_settings=settings)
    assert again["written"] == 0
    assert row_sync.status(db)["retry"] == 1


def test_timezone_mismatch_halts(db, session_factory, settings):
    book, sess, api = _setup(settings, make_book(tz="Etc/GMT"))
    _new_event(db)
    result = row_sync.run_once(session_factory, api=api, app_settings=settings)
    assert "時間帯" in result["halted"] and sess.writes == []


def test_day_setting_removed_clears_values_and_new_rows(db, session_factory, settings):
    book, sess, api = _setup(settings)
    db.add(DaySetting(date=date(2026, 12, 12), type="WORKDAY", memo="棚卸", updated_at=NOW, updated_by="x",
                      sheet_row=2, cell_kinds={"date": "serial", "updated_at": "serial"}))
    db.add(Outbox(table_name="day_settings", pk="2026-12-12", desired_version=1, synced_version=1,
                  synced_values=codec.snapshot(codec.DAY_SETTINGS, {"date": date(2026, 12, 12), "type": "WORKDAY",
                                                                    "memo": "棚卸", "updated_at": NOW,
                                                                    "updated_by": "x"}), seq=1))
    db.commit()
    ds = db.get(DaySetting, date(2026, 12, 12))
    ds.type, ds.memo = "", ""
    sheet_queue.enqueue_day_setting_row(db, date(2026, 12, 12))
    db.add(DaySetting(date=date(2026, 12, 19), type="HOLIDAY", memo="", updated_at=NOW, updated_by="sec@x"))
    db.flush()
    sheet_queue.enqueue_day_setting_row(db, date(2026, 12, 19))
    db.add(DaySetting(date=date(2026, 12, 20), type="", memo="", updated_at=NOW, updated_by="sec@x"))
    db.flush()
    sheet_queue.enqueue_day_setting_row(db, date(2026, 12, 20))
    db.add(Note(month_key="2027-01", note="新年", updated_at=NOW, updated_by="sec@x"))
    db.flush()
    sheet_queue.enqueue_note_row(db, "2027-01")
    db.commit()
    result = row_sync.run_once(session_factory, api=api, app_settings=settings)
    assert result["written"] == 4 and result["blocked"] == 0
    tab = book.tab("04_DaySettings")
    assert tab.cell(2, 0)["userEnteredValue"]["numberValue"] == codec.date_to_serial(date(2026, 12, 12))
    # 行は残し、B〜E の値を空に（表示形式は残る）
    assert [tab.cell(2, c).get("userEnteredValue") for c in range(1, 5)] == [None, None, None, None]
    assert tab.cell(4, 1) == {"userEnteredValue": {"stringValue": "HOLIDAY"}}  # 3 行目の次（appendDimension）
    assert tab.row_count == 5
    db.expire_all()
    assert db.get(DaySetting, date(2026, 12, 20)).sheet_row is None  # 外した日で行が無い → 書かない
    assert db.get(Outbox, ("day_settings", "2026-12-20")).synced_version == 2
    notes = book.tab("05_Notes")
    assert notes.cell(3, 0) == {"userEnteredValue": {"stringValue": "2027-01"}}
    assert notes.cell(3, 2)["userEnteredFormat"]["numberFormat"]["type"] == "DATE_TIME"


def test_last_sync_cell_is_written_to_settings_key_row(db, session_factory, settings):
    book, sess, api = _setup(settings)
    db.add(SheetSetting(sheet_row=9, key="gcal_last_sync_at", value="old", value_kind="string"))
    db.add(SyncState(key="gcal_last_sync_at", value="2026-12-03T12:00:00.000Z", updated_at=NOW))
    db.flush()
    sheet_queue.enqueue_setting_cell(db, "gcal_last_sync_at")
    db.commit()
    result = row_sync.run_once(session_factory, api=api, app_settings=settings)
    assert result["written"] == 1
    tab = book.tab("01_Settings")
    assert tab.cell(9, 1) == {"userEnteredValue": {"stringValue": "2026-12-03T12:00:00.000Z"}}
    assert tab.cell(8, 1) == {"userEnteredValue": {"stringValue": "token-abc"}}  # gcal_sync_token は触らない
    db.expire_all()
    assert db.get(SyncState, "gcal_last_sync_at").sheet_row == 9


def test_last_sync_without_key_row_is_blocked(db, session_factory, settings):
    book, sess, api = _setup(settings)
    db.add(SyncState(key="gcal_last_sync_at", value="x", updated_at=NOW))
    db.flush()
    sheet_queue.enqueue_setting_cell(db, "gcal_last_sync_at")
    db.commit()
    result = row_sync.run_once(session_factory, api=api, app_settings=settings)
    assert result["blocked"] == 1 and sess.writes == []


def test_worker_lane_uses_run_once():
    from app import worker

    assert worker._resolve_row_sync() is row_sync.run_once
