"""2 人のレビュー（正しさ・安全）の指摘を直したことの確かめ。番号はディレクターの指示の番号。

どの試験も、直す前のコードでは失敗する場面を再現している。
"""
from __future__ import annotations

import importlib.util
import re
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import config, sheet_queue
from app.models import DaySetting, Event, JobRun, Note, Outbox, SheetSetting, SyncState
from app.services import calendar_sync, master_sync, reconcile, row_sync, write_gate
from app.services import sheet_codec as codec
from conftest import freeze_now, make_settings, rpc_call, set_role
from fake_sheets import FakeSheetsSession, make_api
from sheet_fixture import dt, make_book
from test_calendar_sync import CAL, FakeCalendar, allday, settings_rows, timed
from tools import backfill_calendar
from tools import migrate_from_sheets as mig

NOW = datetime(2026, 12, 3, 3, 0, tzinfo=timezone.utc)  # JST 2026-12-03 12:00
PROD = config.PROD_SPREADSHEET_ID_FIXED
EDITOR = "editor@lineworks-local.info"
STRANGER = "stranger@lineworks-local.info"
OWNER = "owner@lineworks-local.info"
API_DIR = Path(__file__).resolve().parents[1]
VPS_DIR = API_DIR.parent
REPO_DIR = VPS_DIR.parent


@pytest.fixture(autouse=True)
def _reset_lane():
    row_sync.reset_lane()
    yield
    row_sync.reset_lane()


@pytest.fixture
def cal(db, monkeypatch):
    freeze_now(monkeypatch, NOW)
    settings_rows(db)
    fake = FakeCalendar()
    monkeypatch.setattr(calendar_sync, "api_factory", lambda d: fake)
    monkeypatch.setattr(calendar_sync, "LOCK_WAIT_SECONDS", 0)
    return fake


def _migrate(engine, settings, book=None, **kw):
    reads = mig.read_sheets(make_api(FakeSheetsSession(book or make_book(PROD)), settings), PROD)
    return mig.run(reads, engine, dry_run=False, expected_tz="Asia/Tokyo", app_env="staging", **kw)


# ===== 1a 移行の前に worker が動いても何もしない =====


@pytest.mark.real_migration_gate
def test_1a_worker_before_migration_does_nothing(db, session_factory, settings, cal):
    """移行の印が無い間は、カレンダー同期・行の反映・照合のどれもシートにも DB にも触らない。"""
    cal.items = [allday("ev-board", "2026-12-05", "2026-12-06", summary="来客")]
    book = make_book()
    sess = FakeSheetsSession(book)
    api = make_api(sess, settings)
    before = {k: dict(v) for k, v in book.tab("03_Events").cells.items()}

    assert calendar_sync.run_scheduled(session_factory) == {"ok": False, "error": "NOT_MIGRATED"}
    assert cal.list_calls == []
    assert db.scalars(select(Event)).all() == [] and db.scalars(select(SyncState)).all() == []

    res = row_sync.run_once(session_factory, api=api, app_settings=settings)
    assert res["ok"] is False and "移行がまだ" in res["halted"]
    rec = reconcile.run(session_factory, check_only=False, api=api, app_settings=settings)
    assert rec["ok"] is False and "移行がまだ" in rec["stopped"]
    assert sess.calls == []
    assert book.tab("03_Events").cells == before
    halted = db.scalars(select(JobRun).where(JobRun.kind == "row_sync")).all()
    assert halted and "移行がまだ" in halted[-1].summary_json["reason"]


@pytest.mark.real_migration_gate
def test_1a_screen_and_admin_sync_say_not_migrated(client, db, login_as, register_domain, cal):
    login_as(STRANGER)
    assert rpc_call(client, "manualSyncNow").json() == {"ok": False, "error": "NOT_MIGRATED"}
    login_as(OWNER)
    body = rpc_call(client, "resetAndResync").json()
    assert body["ok"] is False and body["error"] == "NOT_MIGRATED"
    assert cal.list_calls == []


@pytest.mark.real_migration_gate
def test_1a_migration_writes_the_mark_only_on_success(engine, db, settings, monkeypatch):
    dry = mig.run(mig.read_sheets(make_api(FakeSheetsSession(make_book(PROD)), settings), PROD), None,
                  dry_run=True, expected_tz="Asia/Tokyo")
    assert "migrationCompletedAt" not in dry
    assert write_gate.migration_completed(db) is False

    # 入れた後の照合が合わなければ印を書かない
    monkeypatch.setattr(mig, "verify_in_db", lambda *a, **k: (["差があります"], {}))
    bad = _migrate(engine, settings)
    assert bad["verifyProblems"] and "migrationCompletedAt" not in bad
    db.expire_all()
    assert write_gate.migration_completed(db) is False
    monkeypatch.undo()

    good = _migrate(engine, settings, truncate=True)
    assert good["verifyProblems"] == [] and good["migrationCompletedAt"]
    db.expire_all()
    assert write_gate.migration_completed(db) is True
    assert db.get(SyncState, "migration_completed_at").value == good["migrationCompletedAt"]


@pytest.mark.real_migration_gate
def test_1a_after_migration_calendar_sync_runs(engine, db, session_factory, settings, monkeypatch):
    freeze_now(monkeypatch, NOW)
    _migrate(engine, settings)  # 01_Settings（同期を有効・カレンダー ID）も移る
    cal = FakeCalendar(items=[timed("n1", "2026-12-05T01:00:00Z", "2026-12-05T02:00:00Z")])
    monkeypatch.setattr(calendar_sync, "api_factory", lambda d: cal)
    monkeypatch.setattr(calendar_sync, "LOCK_WAIT_SECONDS", 0)
    result = calendar_sync.run_scheduled(session_factory)
    assert result["ok"] is True and result["created"] == 1


# ===== 1b 拾った行は DB に無い列を空で上書きしない =====


def test_1b_adopted_row_keeps_board_columns(db, session_factory, settings, cal):
    """DB が空のまま同じ ID の予定を取り込み、シートの既存行を拾っても、L・S・T 列を空にしない。"""
    cal.items = [allday("ev-board", "2026-12-05", "2026-12-06", updated="2026-12-01T00:00:00.000Z", summary="来客")]
    assert calendar_sync.run_scheduled(session_factory)["created"] == 1
    book = make_book()
    tab = book.tab("03_Events")
    s8, t8 = dict(tab.cell(8, 18)), dict(tab.cell(8, 19))
    sess = FakeSheetsSession(book)
    api = make_api(sess, settings)
    res = row_sync.run_once(session_factory, api=api, app_settings=settings)
    # （01_Settings の gcal_last_sync_at は、この試験の 01_Settings にキーの行が無いので blocked）
    assert res["written"] == 1 and res["preserved"] == 3
    assert db.get(Outbox, ("events", "ev-board")).state == "ok"
    assert tab.cell(8, 11)["userEnteredValue"]["stringValue"] == "A社 来社"  # L8
    assert tab.cell(8, 18) == s8 and tab.cell(8, 19) == t8  # S8・T8
    # 違う列（O 種別・U 取り込み時刻）だけを書いた。同じ列（A〜K）は書いていない
    written_cols = sorted({req["updateCells"]["start"]["columnIndex"] + i
                           for req in sess.batch_requests() if "updateCells" in req
                           for i in range(len(req["updateCells"]["rows"][0]["values"]))})
    assert written_cols == [14, 20]
    db.expire_all()
    assert db.get(Event, "ev-board").sheet_row == 8
    rec = db.scalars(select(JobRun).where(JobRun.kind == "row_sync")).all()[-1].summary_json
    assert {p["attr"] for p in rec["preserved"]} == {"board_title", "board_updated_at", "board_updated_by"}

    # 次の回も空で書き直さない（反映済みとして持つ）。DB を変えた列だけ書く
    db.get(Event, "ev-board").type = "VIP"
    db.flush()
    sheet_queue.enqueue_event_row(db, "ev-board")
    db.commit()
    sess.calls.clear()
    assert row_sync.run_once(session_factory, api=api, app_settings=settings)["written"] == 1
    assert [req["updateCells"]["start"]["columnIndex"] for req in sess.batch_requests()] == [14]
    assert tab.cell(8, 11)["userEnteredValue"]["stringValue"] == "A社 来社"


# ===== 2 row_version は SQL の式で上げる =====


def test_2_row_version_increment_is_not_lost(session_factory):
    """同期と保存が同じ行を同時に書いても、+1 が抜けない（古い値に +1 して書き戻さない）。"""
    with session_factory() as setup:
        setup.add(Event(gcal_event_id="e1", date=date(2026, 12, 5), created_at=NOW, updated_at=NOW, cell_kinds={}))
        setup.commit()
    a = session_factory()
    b = session_factory()
    try:
        row_a = a.get(Event, "e1")  # a は row_version=1 を読んだ
        assert row_a.row_version == 1
        assert sheet_queue.mark_dirty(b, "events", "e1") == 2
        b.commit()
        row_a.board_title = "保存"  # a の業務の変更
        assert sheet_queue.mark_dirty(a, "events", "e1") == 3
        a.commit()
    finally:
        a.close()
        b.close()
    with session_factory() as check:
        assert check.get(Event, "e1").row_version == 3
        assert check.get(Outbox, ("events", "e1")).desired_version == 3


# ===== 4 カレンダーの値と同じ件名・場所は書き足しにしない／pin は送らない =====


@pytest.fixture
def rpc_setup(db, register_domain, cal):
    set_role(db, EDITOR, "editor")
    return cal


def test_4_same_title_and_location_as_calendar_are_saved_empty(client, db, login_as, rpc_setup):
    db.add(Event(gcal_event_id="e1", date=date(2026, 12, 5), gcal_title="定例会議", gcal_location="本社",
                 pin=True, created_at=NOW, updated_at=NOW, cell_kinds={}))
    db.commit()
    login_as(EDITOR)
    body = rpc_call(client, "saveBoardOverride", {"gcal_event_id": "e1", "board_title": "定例会議 ",
                                                  "board_location": "本社", "board_memo": "資料を持参",
                                                  "type": "MEET", "display_order": 0}).json()
    assert body == {"ok": True, "gcal_event_id": "e1"}
    db.expire_all()
    row = db.get(Event, "e1")
    assert (row.board_title, row.board_location, row.board_memo) == ("", "", "資料を持参")
    assert row.pin is True  # pin を送らなければ変えない
    rpc_call(client, "saveBoardOverride", {"gcal_event_id": "e1", "board_title": "役員会"})
    db.expire_all()
    assert db.get(Event, "e1").board_title == "役員会"


def test_4_screen_edits_only_board_memo_and_does_not_send_pin():
    js = (VPS_DIR / "web" / "static" / "app.js").read_text(encoding="utf-8")
    call = re.search(r"gas\('saveBoardOverride', \{(.*?)\}\);", js, re.S).group(1)
    assert "pin" not in call
    assert "board_title: boardTitle" in call and "board_memo: boardMemo" in call
    assert "el('f_memo').value = e.board_memo || '';" in js
    assert "e.gcal_description" in js[js.index("function fillForm"):js.index("function getPayload")]


def test_4_quirk_12_is_written_down():
    notes = (VPS_DIR / "web" / "PORTING-NOTES.md").read_text(encoding="utf-8")
    decisions = (REPO_DIR / "docs" / "vps-migration" / "01-decisions.md").read_text(encoding="utf-8")
    assert "12" in notes and "gcalSourceInfo" in notes
    assert re.search(r"^\| 12 ", decisions, re.M)


# ===== 5 05_Notes の同じ月キーは更新日時が一番新しい行 =====


def _note_book(second_updated):
    book = make_book(PROD)
    n = book.tab("05_Notes")
    n.set_row(3, [{"userEnteredValue": {"numberValue": codec.date_to_serial(date(2026, 12, 1))},
                   "userEnteredFormat": {"numberFormat": {"type": "DATE", "pattern": "yyyy-mm"}}},
                  "新しい備考", second_updated, "sec@lineworks-local.info"])
    return book


def test_5_duplicate_month_uses_latest_row(engine, db, session_factory, settings):
    report = _migrate(engine, settings, book=_note_book(dt(2026, 12, 2, 9, 0, 0)))
    assert report["verifyProblems"] == []
    note = db.get(Note, "2026-12")
    assert (note.note, note.sheet_row) == ("新しい備考", 3)
    assert any("05_Notes" in w and "一番新しい" in w for w in report["warnings"])
    # row_sync もその行（3 行目）へ書く
    staging = _note_book(dt(2026, 12, 2, 9, 0, 0))
    staging.id = "staging-sheet-id"
    note.note = "直した備考"
    db.flush()
    sheet_queue.enqueue_note_row(db, "2026-12")
    db.commit()
    api = make_api(FakeSheetsSession(staging), settings)
    assert row_sync.run_once(session_factory, api=api, app_settings=settings)["ok"]
    db.expire_all()
    assert db.get(Outbox, ("notes", "2026-12")).synced_version == db.get(Note, "2026-12").row_version
    assert staging.tab("05_Notes").cell(3, 1)["userEnteredValue"]["stringValue"] == "直した備考"
    assert staging.tab("05_Notes").cell(2, 1)["userEnteredValue"]["stringValue"] == "年末は 28 日まで"


def test_5_duplicate_month_same_time_uses_lower_row(settings):
    reads = mig.read_sheets(make_api(FakeSheetsSession(_note_book(dt(2026, 12, 1, 9, 10, 0))), settings), PROD)
    prep = mig.prepare(reads, NOW)
    assert [(n["record"]["note"], n["record"]["sheet_row"]) for n in prep["notes"]] == [("新しい備考", 3)]


# ===== 6 過去分の取り直し =====


def test_6_backfill_fixes_end_date_and_deletions_without_board_columns(db, cal):
    db.add_all([
        Event(gcal_event_id="multi", date=date(2026, 10, 10), end_date=date(2026, 10, 10), is_all_day=True,
              gcal_title="出張", gcal_updated="2026-10-01T00:00:00.000Z", board_title="大阪出張", sheet_row=6,
              created_at=NOW, updated_at=NOW, cell_kinds={}),
        Event(gcal_event_id="moved", date=date(2026, 11, 2), end_date=date(2026, 11, 2), start_time="10:00",
              end_time="11:00", gcal_updated="2026-10-01T00:00:00.000Z", board_memo="メモ", sheet_row=7,
              created_at=NOW, updated_at=NOW, cell_kinds={}),
        Event(gcal_event_id="gone", date=date(2026, 11, 5), end_date=date(2026, 11, 5), sheet_row=8,
              gcal_updated="2026-10-01T00:00:00.000Z", created_at=NOW, updated_at=NOW, cell_kinds={}),
        Event(gcal_event_id="current", date=date(2026, 12, 5), end_date=date(2026, 12, 5), sheet_row=9,
              created_at=NOW, updated_at=NOW, cell_kinds={}),
    ])
    db.commit()
    cal.items = [
        allday("multi", "2026-10-10", "2026-10-13", updated="2026-10-01T00:00:00.000Z", summary="出張"),
        timed("moved", "2026-11-03T01:00:00Z", "2026-11-03T02:00:00Z", updated="2026-10-20T00:00:00.000Z"),
        timed("not-in-db", "2026-11-04T01:00:00Z", "2026-11-04T02:00:00Z"),
    ]
    cal.singles["gone"] = None

    dry = backfill_calendar.run(db, dry_run=True)
    assert dry["range"] == ["2026-10-10", "2026-11-23"] and dry["endDateFixed"] == 1
    db.expire_all()
    assert db.get(Event, "multi").end_date == date(2026, 10, 10)  # 取り消した

    report = backfill_calendar.run(db)
    db.commit()
    assert (report["endDateFixed"], report["updated"], report["deleted"], report["notInDb"]) == (1, 2, 1, 1)
    assert cal.get_calls[-1:] == ["gone"]
    db.expire_all()
    multi = db.get(Event, "multi")
    assert multi.end_date == date(2026, 10, 12) and multi.board_title == "大阪出張"
    moved = db.get(Event, "moved")
    assert moved.date == date(2026, 11, 3) and moved.board_memo == "メモ"
    assert db.get(Event, "gone").gcal_is_deleted is True
    assert db.get(Event, "not-in-db") is None
    # シートへは変わった行だけ積む（end_date だけの行・今の範囲の行は積まない）
    dirty = {o.pk for o in db.scalars(select(Outbox)) if o.desired_version > o.synced_version}
    assert dirty == {"moved", "gone"}
    # 今の範囲は読まない（worker の同期の仕事）
    _, time_max = cal.list_calls[-1][1], cal.list_calls[-1][2]
    assert time_max == calendar_sync.sync_range(NOW, 7)[0]


@pytest.mark.real_migration_gate
def test_6_backfill_needs_migration(db, cal):
    with pytest.raises(backfill_calendar.BackfillStop):
        backfill_calendar.run(db)
    assert cal.list_calls == []


# ===== 7 GAS 側の移転モード =====


GUARDED = ("syncFromGcalToSheet", "saveBoardOverride", "upsertNote", "setDaySetting", "clearAllEvents",
           "resetAndResync")


def test_7_gas_cutover_file_and_guards():
    code = (REPO_DIR / "gas" / "Code.gs").read_text(encoding="utf-8")
    cut = (REPO_DIR / "gas" / "Cutover.gs").read_text(encoding="utf-8")
    for fn in ("enterMigrationMode", "exitMigrationMode", "migratedGuard_", "migrationNoticePage_"):
        assert re.search(rf"^function {fn}\(", cut, re.M), fn
    assert "vps_migrated_to_url" in cut and "imaizumi@lineworks-local.info" in cut
    assert cut.count("assertMigrationOwner_();") >= 3
    assert "ScriptApp.deleteTrigger" in cut and "everyMinutes(1)" in cut
    assert "e.parameters" in cut and "error: MIGRATION_ERROR" in cut and "const MIGRATION_ERROR = 'MIGRATED';" in cut
    for fn in GUARDED:
        body = re.search(rf"^function {fn}\([^)]*\) \{{\n(.*?)\n", code, re.M).group(1)
        assert "migratedGuard_()" in body, fn
    first = re.search(r"^function doGet\(e\) \{\n(.*?)\n", code, re.M).group(1)
    assert "migrationNoticePage_(e)" in first


# ===== 8 1 つのタブが無くても、ほかのタブは続ける =====


def test_8_missing_tab_blocks_only_its_rows(db, session_factory, settings):
    book = make_book()
    book.tabs.pop("05_Notes")
    db.add(Event(gcal_event_id="ev-x", date=date(2026, 12, 9), start_time="10:00", end_time="11:00",
                 gcal_title="x", created_at=NOW, updated_at=NOW, cell_kinds={}))
    db.flush()
    sheet_queue.enqueue_event_row(db, "ev-x")
    db.add(Note(month_key="2026-12", note="memo", cell_kinds={}))
    db.flush()
    sheet_queue.enqueue_note_row(db, "2026-12")
    db.commit()
    api = make_api(FakeSheetsSession(book), settings)
    res = row_sync.run_once(session_factory, api=api, app_settings=settings)
    assert res["written"] == 1 and res["blocked"] == 1
    db.expire_all()
    assert db.get(Event, "ev-x").sheet_row == 14
    st = db.get(Outbox, ("notes", "2026-12"))
    assert st.state == "blocked" and "05_Notes" in st.last_error


# ===== 9 同じ月・日を 2 人が同時に保存しても 500 にしない =====


def test_9_concurrent_insert_of_same_key_is_upserted(client, db, session_factory, login_as, rpc_setup, monkeypatch):
    login_as(EDITOR)
    with session_factory() as other:  # もう 1 人が先に同じ月・日の行を入れて確定した
        other.add(Note(month_key="2026-12", note="先の人", cell_kinds={}))
        other.add(DaySetting(date=date(2026, 12, 12), type="WORKDAY", cell_kinds={}))
        other.commit()
    original = Session.get

    def stale_get(self, entity, ident, **kw):
        # 業務の関数が「まだ無い」と読んだ直後に、ほかの人が入れて確定した場面（業務の関数の get だけ古い値を返す）
        caller = sys._getframe(1).f_globals.get("__name__", "")
        if entity in (Note, DaySetting) and caller == "app.domain.register":
            return None
        return original(self, entity, ident, **kw)

    monkeypatch.setattr(Session, "get", stale_get)
    note = rpc_call(client, "upsertNote", "2026-12", "後の人")
    day = rpc_call(client, "setDaySetting", "2026-12-12", "HOLIDAY", "")
    monkeypatch.setattr(Session, "get", original)
    assert note.status_code == 200 and note.json() == {"ok": True}
    assert day.status_code == 200 and day.json() == {"ok": True, "action": "updated"}
    db.expire_all()
    assert db.get(Note, "2026-12").note == "後の人"
    assert db.get(DaySetting, date(2026, 12, 12)).type == "HOLIDAY"


# ===== 10 ログインし直した後の送り直しの確かめ用の更新日時 =====


def test_10_bootstrap_has_update_times_for_resend_check(client, db, login_as, rpc_setup):
    db.add(Event(gcal_event_id="e1", date=date(2026, 12, 5), gcal_title="x", created_at=NOW, updated_at=NOW,
                 cell_kinds={}))
    db.commit()
    login_as(EDITOR)
    rpc_call(client, "saveBoardOverride", {"gcal_event_id": "e1", "board_memo": "m"})
    rpc_call(client, "upsertNote", "2026-12", "備考")
    rpc_call(client, "setDaySetting", "2026-12-12", "HOLIDAY", "")
    body = rpc_call(client, "getBootstrap").json()
    assert body["events"][0]["board_updated_at"] == "2026-12-03T03:00:00.000Z"
    assert body["notesUpdatedAt"] == {"2026-12": "2026-12-03T03:00:00.000Z"}
    assert body["daySettingsUpdatedAt"] == {"2026-12-12": "2026-12-03T03:00:00.000Z"}


def test_10_screen_skips_stale_resend_and_toasts_note_failure():
    js = (VPS_DIR / "web" / "static" / "app.js").read_text(encoding="utf-8")
    replay = js[js.index("async function replayPendingWrites_"):js.index("async function loadConfig")]
    assert "pendingWriteIsStale_(w)" in replay and "continue;" in replay
    stale = js[js.index("function pendingWriteIsStale_"):js.index("async function replayPendingWrites_")]
    for key in ("board_updated_at", "STATE.notesUpdatedAt", "STATE.daySettingsUpdatedAt", "t > w.at"):
        assert key in stale
    notes = js[js.index("await gas('upsertNote'") - 200:js.index("await gas('upsertNote'") + 600]
    assert notes.count("showToast('備考を保存できませんでした") == 2


# ===== 11 manualSyncNow は鍵を待たない・読み直しは少なめ・回数制限 =====


def test_11_manual_sync_does_not_wait_for_lock(db, cal, monkeypatch):
    monkeypatch.setattr(calendar_sync, "LOCK_WAIT_SECONDS", 5.0)
    held = threading.Event()
    done = threading.Event()

    def holder():
        with calendar_sync._local_lock:
            held.set()
            done.wait(10)

    t = threading.Thread(target=holder)
    t.start()
    held.wait(5)
    try:
        started = time.monotonic()
        assert calendar_sync.sync_once(db, reason="manual") == {"ok": False, "error": "LOCK_TIMEOUT"}
        assert time.monotonic() - started < 1.0
    finally:
        done.set()
        t.join()
        db.rollback()


def test_11_manual_sync_refetches_fewer_rows(db, cal):
    for i in range(30):
        db.add(Event(gcal_event_id=f"u{i:02d}", date=date(2026, 12, 5), created_at=NOW, updated_at=NOW,
                     cell_kinds={}))
    db.commit()
    for i in range(30):
        cal.singles[f"u{i:02d}"] = None
    calendar_sync.sync_once(db, reason="manual")
    db.commit()
    assert len(cal.get_calls) == calendar_sync.MANUAL_REFETCH_LIMIT == 20


def test_11_nginx_limits_manual_sync():
    conf = (VPS_DIR / "web" / "nginx.conf").read_text(encoding="utf-8")
    assert re.search(r"limit_req_zone \S+ zone=leader_manual_sync:\S+ rate=6r/m;", conf)
    block = conf[conf.index("location = /api/rpc/manualSyncNow"):]
    block = block[:block.index("}")]
    assert "limit_req zone=leader_manual_sync" in block and "proxy_pass http://leader_api;" in block


# ===== 13 production は書く直前に本番シートの印を読み直す =====


def _prod_book(url):
    book = make_book(PROD)
    book.tab("01_Settings").set_row(10, ["vps_migrated_to_url", url])
    return book


@pytest.mark.parametrize("url", ["", "https://other.example.invalid"])
def test_13_production_rereads_migration_mark_before_writing(db, session_factory, url):
    prod = make_settings(app_env="production", staging_spreadsheet_id="")
    book = _prod_book(url)
    sess = FakeSheetsSession(book)
    db.add(Event(gcal_event_id="ev-new", date=date(2026, 12, 9), gcal_title="x", created_at=NOW, updated_at=NOW,
                 cell_kinds={}))
    db.flush()
    sheet_queue.enqueue_event_row(db, "ev-new")
    db.commit()
    res = row_sync.run_once(session_factory, api=make_api(sess, prod), app_settings=prod)
    assert res["ok"] is False and "vps_migrated_to_url" in res["halted"]
    assert sess.writes == []


def test_13_production_writes_when_mark_matches(db, session_factory):
    prod = make_settings(app_env="production", staging_spreadsheet_id="")
    book = _prod_book(prod.public_origin + "/")
    sess = FakeSheetsSession(book)
    db.add(Event(gcal_event_id="ev-new", date=date(2026, 12, 9), gcal_title="x", created_at=NOW, updated_at=NOW,
                 cell_kinds={}))
    db.flush()
    sheet_queue.enqueue_event_row(db, "ev-new")
    db.commit()
    res = row_sync.run_once(session_factory, api=make_api(sess, prod), app_settings=prod)
    assert res["ok"] and res["written"] == 1


# ===== 14 01_Settings は gcal_last_sync_at の行だけ（row_sync の通り道） =====


def test_14_row_sync_writes_settings_only_on_db_copy_row(db, session_factory, settings, monkeypatch):
    book = make_book()
    db.add(SheetSetting(sheet_row=9, key="gcal_last_sync_at", value="", value_kind="string"))
    db.add(SyncState(key="gcal_last_sync_at", value="2026-12-03T03:00:00.000Z", updated_at=NOW))
    db.flush()
    sheet_queue.enqueue_setting_cell(db, "gcal_last_sync_at")
    db.commit()
    sess = FakeSheetsSession(book)
    assert row_sync.run_once(session_factory, api=make_api(sess, settings), app_settings=settings)["written"] == 1
    starts = [r["updateCells"]["start"] for r in sess.batch_requests()]
    assert starts == [{"sheetId": book.tab("01_Settings").sheet_id, "rowIndex": 8, "columnIndex": 1}]
    # 呼ぶ側が違う行を渡しても、DB に写した行と違えば安全装置が止める
    from app.safety import UnsafeWriteError

    with pytest.raises(UnsafeWriteError):
        make_api(sess, settings).write_setting_value("staging-sheet-id", "gcal_last_sync_at", 2, "x",
                                                     allowed_row=9)


# ===== 15 アクセスログに /auth/callback の問い合わせ文字列を残さない =====


def test_15_uvicorn_access_log_is_off():
    dockerfile = (API_DIR / "Dockerfile").read_text(encoding="utf-8")
    cmd = [line for line in dockerfile.splitlines() if "exec uvicorn" in line]
    assert cmd and all("--no-access-log" in line for line in cmd)


# ===== 16 manualSyncNow の失敗の詳細は editor 未満に出さない =====


def test_16_sync_failure_detail_only_for_editors(client, db, login_as, rpc_setup):
    from app.services.calendar_api import CalendarError

    rpc_setup.list_error = CalendarError("Calendar API が失敗しました（403）: secret detail", 403)
    login_as(STRANGER)
    assert rpc_call(client, "manualSyncNow").json() == {"ok": False, "error": "SYNC_FAILED"}
    login_as(EDITOR)
    assert "secret detail" in rpc_call(client, "manualSyncNow").json()["error"]


def test_16_refetch_error_detail_hidden_for_viewers(client, db, login_as, rpc_setup):
    from app.services.calendar_api import CalendarError

    db.add(Event(gcal_event_id="x", date=date(2026, 12, 5), created_at=NOW, updated_at=NOW, cell_kinds={}))
    db.commit()
    rpc_setup.singles["x"] = CalendarError("internal detail", 500)
    login_as(STRANGER)
    body = rpc_call(client, "manualSyncNow").json()
    assert body["ok"] is True and "refetchError" not in body


# ===== 17 ステージングのシートがまだ無いときは、シートを読まない・書かない =====


def test_17_placeholder_stops_sheet_jobs(db, session_factory):
    s = make_settings(staging_spreadsheet_id=config.STAGING_SPREADSHEET_ID_PLACEHOLDER)
    sess = FakeSheetsSession(make_book())
    api = make_api(sess, s)
    db.add(Event(gcal_event_id="e", date=date(2026, 12, 5), created_at=NOW, updated_at=NOW, cell_kinds={}))
    db.flush()
    sheet_queue.enqueue_event_row(db, "e")
    db.commit()
    assert row_sync.run_once(session_factory, api=api, app_settings=s)["halted"] == "STAGING_SHEET_NOT_SET"
    assert master_sync.sync_masters(db, api=api, app_settings=s)["error"] == "STAGING_SHEET_NOT_SET"
    assert "ステージングのシート" in reconcile.run(session_factory, api=api, app_settings=s)["stopped"]
    assert sess.calls == []


def test_17_api_starts_with_placeholder(session_factory):
    from fastapi.testclient import TestClient

    from app.config import get_settings
    from app.db import get_db
    from app.main import create_app

    s = make_settings(staging_spreadsheet_id=config.STAGING_SPREADSHEET_ID_PLACEHOLDER)
    application = create_app(load_handlers=False)
    application.dependency_overrides[get_settings] = lambda: s
    application.dependency_overrides[get_db] = lambda: session_factory()
    resp = TestClient(application, base_url="https://testserver").get("/healthz")
    assert resp.status_code == 200 and resp.json()["ok"] is True


def test_17_make_staging_sheet_only_prints_id():
    text = (API_DIR / "tools" / "make_staging_sheet.py").read_text(encoding="utf-8")
    assert ".env" in text and "書き換えない" in text
    assert "open(" not in text and "write_text" not in text


# ===== 19 コンテナの権限と、トークンのファイルの権限 =====


def _service_block(compose: str, name: str) -> str:
    start = compose.index(f"\n  {name}:\n")
    rest = compose[start + 1:]
    nxt = re.search(r"\n  [a-z]+:\n", rest[len(name) + 4:])
    return rest[: nxt.start() + len(name) + 4] if nxt else rest


@pytest.mark.parametrize("service", ["db", "api", "worker", "web", "cloudflared", "backup"])
def test_19_compose_drops_privileges(service):
    compose = (VPS_DIR / "docker-compose.yml").read_text(encoding="utf-8")
    block = _service_block(compose, service)
    assert 'security_opt: ["no-new-privileges:true"]' in block
    assert 'cap_drop: ["ALL"]' in block


def test_19_tunnel_token_file_is_private(tmp_path):
    import os

    spec = importlib.util.spec_from_file_location("setup_tunnel", VPS_DIR / "cloudflare" / "setup_tunnel.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    out = tmp_path / "tunnel.env"
    out.write_text("old", encoding="utf-8")
    module.write_secret(out, "TUNNEL_TOKEN=abc\n")
    assert out.read_text(encoding="utf-8") == "TUNNEL_TOKEN=abc\n"
    if os.name == "posix":
        assert out.stat().st_mode & 0o777 == 0o600
    text = (VPS_DIR / "cloudflare" / "setup_tunnel.py").read_text(encoding="utf-8")
    assert "out.write_text(" not in text


# ===== 20 ステージングの移行は本番を読むだけ・手順書の順 =====


def test_20_staging_migration_reads_production_without_writing(engine, db, settings):
    assert settings.is_staging
    sess = FakeSheetsSession(make_book(PROD))
    reads = mig.read_sheets(make_api(sess, settings), PROD)
    report = mig.run(reads, engine, dry_run=False, expected_tz="Asia/Tokyo", app_env="staging")
    assert report["verifyProblems"] == []
    assert sess.calls and all(c[0] == "GET" for c in sess.calls)


def test_20_runbook_order():
    runbook = (VPS_DIR / "docs" / "RUNBOOK.md").read_text(encoding="utf-8")
    spec = (REPO_DIR / "docs" / "vps-implementation-spec.md").read_text(encoding="utf-8")
    for text in (runbook, spec):
        assert "docker compose run --rm worker python -m tools.migrate_from_sheets" in text
    i_api = runbook.index("docker compose up -d api")
    i_mig = runbook.index("docker compose run --rm worker python -m tools.migrate_from_sheets")
    i_worker = runbook.index("docker compose up -d worker")
    assert i_api < i_mig < i_worker
    for step in ("make_staging_sheet", "STAGING_SPREADSHEET_ID", "google-delegate"):
        assert step in runbook


def test_sheet_wall_timezone_is_separate_from_sheet_property_timezone(monkeypatch):
    """本番シートの properties.timeZone は Etc/GMT。GAS は JST の壁時計の文字を書くので、値は JST の壁時計で読む。"""
    from app.config import Settings
    from app.services import sheet_codec as codec

    fields = Settings.model_fields
    assert "sheet_wall_timezone" in fields
    assert fields["sheet_wall_timezone"].default == "Asia/Tokyo"
    # 2026-12-03 20:15:00（JST の壁時計）を表すセルは、JST の 20:15 として読む（9 時間ずれない）
    serial = codec.wall_to_serial(__import__("datetime").datetime(2026, 12, 3, 20, 15, 0))
    moment = codec.serial_to_datetime(serial, "Asia/Tokyo")
    assert moment.isoformat() == "2026-12-03T11:15:00+00:00"
