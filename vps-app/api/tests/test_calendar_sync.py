"""カレンダー同期（担当 C。仕様書 6 章）。Calendar API は偽物（Google には出ない）。"""
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import worker
from app.constants import KEY_GCAL_LAST_SYNC_AT, STATE_CALENDAR_LAST_ERROR
from app.models import Event, Outbox, SheetSetting, SyncState
from app.services import calendar_sync
from app.services.calendar_api import CalendarError
from conftest import freeze_now

CAL = "president@lineworks-local.info"
NOW = datetime(2026, 12, 3, 3, 0, tzinfo=timezone.utc)  # JST 2026-12-03 12:00


class FakeCalendar:
    """list_events・get_event・probe だけを持つ偽物。書く関数は無い（あれば試験で気づく）。"""

    def __init__(self, items=None, singles=None, list_error=None):
        self.items = list(items or [])
        self.singles = dict(singles or {})
        self.list_error = list_error
        self.list_calls = []
        self.get_calls = []

    def list_events(self, calendar_id, *, time_min, time_max):
        self.list_calls.append((calendar_id, time_min, time_max))
        if self.list_error:
            raise self.list_error
        return list(self.items)

    def get_event(self, calendar_id, event_id):
        self.get_calls.append(event_id)
        value = self.singles.get(event_id)
        if isinstance(value, Exception):
            raise value
        return value

    def probe(self, calendar_id, *, time_min, time_max):
        if self.list_error:
            raise self.list_error


def settings_rows(db, enabled="TRUE", calendar_id=CAL, margin="7"):
    rows = [(2, "gcal_calendar_id", calendar_id), (3, "gcal_sync_enabled", enabled),
            (4, "gcal_range_margin_days", margin), (6, "", "2"), (7, "", "Asia/Tokyo")]
    for row, key, value in rows:
        db.add(SheetSetting(sheet_row=row, key=key, value=value, value_kind="string"))
    db.commit()


def timed(eid, start, end, updated="2026-12-01T00:00:00.000Z", summary="予定", **extra):
    ev = {"id": eid, "status": "confirmed", "summary": summary, "updated": updated,
          "start": {"dateTime": start}, "end": {"dateTime": end}}
    ev.update(extra)
    return ev


def allday(eid, start, end, updated="2026-12-01T00:00:00.000Z", summary="終日", **extra):
    ev = {"id": eid, "status": "confirmed", "summary": summary, "updated": updated,
          "start": {"date": start}, "end": {"date": end}}
    ev.update(extra)
    return ev


@pytest.fixture
def fake(monkeypatch):
    cal = FakeCalendar()
    monkeypatch.setattr(calendar_sync, "api_factory", lambda db: cal)
    monkeypatch.setattr(calendar_sync, "LOCK_WAIT_SECONDS", 0)
    return cal


@pytest.fixture
def ready(db, fake, monkeypatch):
    freeze_now(monkeypatch, NOW)
    settings_rows(db)
    return fake


def run(db):
    result = calendar_sync.sync_once(db, reason="schedule")
    db.commit()
    return result


def outbox_versions(db, table="events"):
    return {o.pk: o.desired_version for o in db.scalars(select(Outbox).where(Outbox.table_name == table))}


# ===== 範囲 =====


def test_range_is_this_month_minus_margin_to_month_after_next_plus_margin(ready, db):
    run(db)
    _, tmin, tmax = ready.list_calls[0]
    assert tmin == datetime(2026, 11, 24, tzinfo=calendar_sync.timeutil.JST)
    assert tmax == datetime(2027, 2, 7, tzinfo=calendar_sync.timeutil.JST)
    assert tmin.astimezone(timezone.utc) == datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)


def test_range_uses_jst_month_at_month_boundary(fake, db, monkeypatch):
    settings_rows(db, margin="")
    # UTC では 11/30 15:00 だが JST は 12/1 0:00 → 今月は 12 月。margin 空は 7
    freeze_now(monkeypatch, datetime(2026, 11, 30, 15, 0, tzinfo=timezone.utc))
    run(db)
    _, tmin, tmax = fake.list_calls[0]
    assert (tmin.date(), tmax.date()) == (date(2026, 11, 24), date(2027, 2, 7))


def test_range_margin_setting(fake, db, monkeypatch):
    settings_rows(db, margin="3")
    freeze_now(monkeypatch, NOW)
    run(db)
    _, tmin, tmax = fake.list_calls[0]
    assert (tmin.date(), tmax.date()) == (date(2026, 11, 28), date(2027, 2, 3))


# ===== 変換 =====


def test_timed_event_is_converted_to_jst(ready, db):
    ready.items = [timed("t1", "2026-12-05T01:00:00Z", "2026-12-05T02:30:00Z", summary="A社 会議",
                         location="本社", description="  議題あり \n")]
    result = run(db)
    assert result["ok"] is True and result["created"] == 1 and result["updated"] == 0
    row = db.get(Event, "t1")
    assert row.date == date(2026, 12, 5) and row.end_date == date(2026, 12, 5)
    assert (row.start_time, row.end_time, row.is_all_day) == ("10:00", "11:30", False)
    assert (row.gcal_title, row.gcal_location, row.gcal_description) == ("A社 会議", "本社", "議題あり")
    assert row.gcal_status == "confirmed" and row.gcal_is_deleted is False
    assert row.type == "MEET"  # 自動分類（癖 10）
    assert row.board_title == "" and row.pin is False and row.display_order is None
    assert row.gcal_imported_at == NOW
    assert outbox_versions(db) == {"t1": row.row_version}


def test_timed_event_late_night_utc_moves_to_next_jst_day(ready, db):
    # UTC 12/5 15:30 = JST 12/6 0:30。JST の 0 時をまたぐと日付は翌日
    ready.items = [timed("t2", "2026-12-05T15:30:00Z", "2026-12-05T16:00:00Z")]
    run(db)
    row = db.get(Event, "t2")
    assert row.date == date(2026, 12, 6) and row.start_time == "00:30" and row.end_time == "01:00"


def test_timed_event_with_offset(ready, db):
    ready.items = [timed("t3", "2026-12-05T23:59:00+09:00", "2026-12-06T00:00:00+09:00")]
    run(db)
    row = db.get(Event, "t3")
    # 23:59〜24:00 は開始日だけ（0 時ちょうどに終わる予定は翌日に出さない）
    assert row.date == date(2026, 12, 5) and row.end_date == date(2026, 12, 5)
    assert (row.start_time, row.end_time) == ("23:59", "00:00")


def test_all_day_single_and_multi_day(ready, db):
    ready.items = [allday("a1", "2026-12-10", "2026-12-11"),
                   allday("a3", "2026-12-14", "2026-12-17", summary="大阪出張")]
    run(db)
    one = db.get(Event, "a1")
    assert one.is_all_day is True and one.date == date(2026, 12, 10) and one.end_date == date(2026, 12, 10)
    assert (one.start_time, one.end_time) == ("", "")
    three = db.get(Event, "a3")
    assert three.date == date(2026, 12, 14) and three.end_date == date(2026, 12, 16)  # end.date は含まない
    assert three.type == "TRAVEL"


def test_timed_event_across_days(ready, db):
    ready.items = [timed("x1", "2026-12-20T20:00:00+09:00", "2026-12-22T09:00:00+09:00")]
    run(db)
    row = db.get(Event, "x1")
    assert row.date == date(2026, 12, 20) and row.end_date == date(2026, 12, 22)
    assert (row.start_time, row.end_time) == ("20:00", "09:00")


def test_auto_classification_for_new_events(ready, db):
    ready.items = [timed("m", "2026-12-05T01:00:00Z", "2026-12-05T02:00:00Z", summary="定例MTG"),
                   timed("v", "2026-12-05T01:00:00Z", "2026-12-05T02:00:00Z", summary="B社ご来社"),
                   allday("h", "2026-12-07", "2026-12-08", summary="有給"),
                   allday("s", "2026-12-08", "2026-12-09", summary="★福岡"),
                   timed("o", "2026-12-05T01:00:00Z", "2026-12-05T02:00:00Z", summary="銀行",
                         description="会食あり")]
    run(db)
    got = {e.gcal_event_id: e.type for e in db.scalars(select(Event))}
    assert got == {"m": "MEET", "v": "VISIT", "h": "HOLIDAY", "s": "TRAVEL", "o": "DINNER"}


# ===== 更新・削除 =====


def test_update_only_when_calendar_is_newer_and_board_is_kept(ready, db):
    ready.items = [timed("e1", "2026-12-05T01:00:00Z", "2026-12-05T02:00:00Z", summary="元",
                         updated="2026-12-01T00:00:00.000Z")]
    run(db)
    row = db.get(Event, "e1")
    row.board_title, row.board_memo, row.type, row.display_order, row.pin = "上書き", "メモ", "VIP", 3, True
    db.commit()
    version = row.row_version

    # updated が同じ → 書き直さない（件名が違っても）
    ready.items = [timed("e1", "2026-12-05T01:00:00Z", "2026-12-05T02:00:00Z", summary="無視される",
                         updated="2026-12-01T00:00:00.000Z")]
    result = run(db)
    assert (result["updated"], result["skipped"]) == (0, 1)
    assert db.get(Event, "e1").gcal_title == "元" and db.get(Event, "e1").row_version == version

    # updated が古い → 書き直さない
    ready.items = [timed("e1", "2026-12-05T01:00:00Z", "2026-12-05T02:00:00Z", summary="古い",
                         updated="2026-11-01T00:00:00Z")]
    assert run(db)["updated"] == 0

    # 新しい → gcal_ 列だけ書き直す。board_・type・display_order・pin は残る
    ready.items = [timed("e1", "2026-12-06T05:00:00Z", "2026-12-06T06:00:00Z", summary="新しい会議",
                         updated="2026-12-02T00:00:00.5Z")]
    result = run(db)
    assert (result["created"], result["updated"]) == (0, 1)
    row = db.get(Event, "e1")
    assert row.gcal_title == "新しい会議" and row.date == date(2026, 12, 6) and row.start_time == "14:00"
    assert (row.board_title, row.board_memo, row.type, row.display_order, row.pin) == ("上書き", "メモ", "VIP", 3, True)
    assert row.row_version == version + 1 and outbox_versions(db)["e1"] == version + 1


def test_cancelled_event_is_marked_deleted_and_row_kept(ready, db):
    ready.items = [timed("d1", "2026-12-05T01:00:00Z", "2026-12-05T02:00:00Z")]
    run(db)
    # singleEvents の消された 1 回は start が無いことがある。日付は残す
    ready.items = [{"id": "d1", "status": "cancelled", "updated": "2026-12-02T00:00:00Z"}]
    result = run(db)
    assert (result["updated"], result["deleted"]) == (1, 1)
    row = db.get(Event, "d1")
    assert row.gcal_is_deleted is True and row.gcal_status == "cancelled" and row.date == date(2026, 12, 5)


def test_new_cancelled_instance_uses_original_start(ready, db):
    ready.items = [{"id": "r1_20261210", "status": "cancelled", "updated": "2026-12-02T00:00:00Z",
                    "originalStartTime": {"dateTime": "2026-12-10T10:00:00+09:00"}}]
    run(db)
    row = db.get(Event, "r1_20261210")
    assert row.gcal_is_deleted is True and row.date == date(2026, 12, 10)


def test_event_moved_out_of_range_is_refetched(ready, db, monkeypatch):
    ready.items = [timed("mv", "2026-12-05T01:00:00Z", "2026-12-05T02:00:00Z", summary="移す")]
    run(db)
    # 範囲の外（3 月）へ動かした → 範囲の取得に出てこない。最後に見えてから 30 分を過ぎたら
    # events.get で読み直して日付を直す（癖 3）
    freeze_now(monkeypatch, NOW + timedelta(minutes=31))
    ready.items = []
    ready.singles["mv"] = timed("mv", "2027-03-10T01:00:00Z", "2027-03-10T02:00:00Z", summary="移す",
                                updated="2026-12-02T00:00:00Z")
    result = run(db)
    assert ready.get_calls == ["mv"]
    assert (result["refetched"], result["updated"], result["deleted"]) == (1, 1, 0)
    assert db.get(Event, "mv").date == date(2027, 3, 10)
    # 次の回は範囲の外なので読み直さない
    ready.get_calls.clear()
    run(db)
    assert ready.get_calls == []


def test_missing_event_404_is_deleted(ready, db, monkeypatch):
    ready.items = [timed("gone", "2026-12-05T01:00:00Z", "2026-12-05T02:00:00Z")]
    run(db)
    freeze_now(monkeypatch, NOW + timedelta(minutes=31))
    ready.items = []
    ready.singles["gone"] = None  # 404・410 は CalendarApi.get_event が None を返す
    result = run(db)
    assert (result["refetched"], result["deleted"]) == (1, 1)
    row = db.get(Event, "gone")
    assert row.gcal_is_deleted is True and row.gcal_status == "cancelled"


def test_out_of_range_rows_and_deleted_rows_are_not_refetched(ready, db):
    db.add_all([
        Event(gcal_event_id="old", date=date(2026, 10, 1), created_at=NOW, updated_at=NOW),
        Event(gcal_event_id="del", date=date(2026, 12, 5), gcal_is_deleted=True, created_at=NOW, updated_at=NOW),
        Event(gcal_event_id="edge", date=date(2027, 2, 7), created_at=NOW, updated_at=NOW),  # timeMax の日（含まない）
        Event(gcal_event_id="long", date=date(2026, 11, 20), end_date=date(2026, 11, 25), created_at=NOW,
              updated_at=NOW),  # 範囲の前に始まり範囲に入る
    ])
    db.commit()
    ready.singles["long"] = None
    run(db)
    assert ready.get_calls == ["long"]


def test_unlisted_row_is_refetched_only_after_stale_minutes(ready, db, monkeypatch):
    """一覧に出ない範囲内の行（招待の非表示など）を毎回読み直さない。読み直した後 30 分は読み直さない。"""
    db.add(Event(gcal_event_id="master-1", date=date(2026, 12, 10), end_date=date(2026, 12, 10),
                 gcal_updated="2026-12-01T00:00:00.000Z", created_at=NOW, updated_at=NOW))
    db.commit()
    ready.singles["master-1"] = timed("master-1", "2026-12-10T10:00:00+09:00", "2026-12-10T11:00:00+09:00")
    for _ in range(3):
        run(db)
    assert ready.get_calls == ["master-1"]
    freeze_now(monkeypatch, NOW + timedelta(minutes=31))
    run(db)
    assert ready.get_calls == ["master-1", "master-1"]


def test_refetch_failure_continues_with_the_rest(ready, db, monkeypatch):
    """404・410 以外の失敗が 1 件あっても、残りは読み直す。失敗した予定は次の回にもう一度読む。"""
    for gid in ("a-fail", "b-gone", "c-ok"):
        db.add(Event(gcal_event_id=gid, date=date(2026, 12, 5), gcal_updated="2026-12-01T00:00:00.000Z",
                     created_at=NOW, updated_at=NOW))
    db.commit()
    ready.singles.update({"a-fail": CalendarError("boom", 500), "b-gone": None,
                          "c-ok": timed("c-ok", "2026-12-06T01:00:00Z", "2026-12-06T02:00:00Z",
                                        updated="2026-12-02T00:00:00Z")})
    result = run(db)
    assert sorted(ready.get_calls) == ["a-fail", "b-gone", "c-ok"]
    assert result["refetchFailed"] == 1 and result["refetchError"] == "boom"
    assert db.get(Event, "b-gone").gcal_is_deleted is True
    assert db.get(Event, "c-ok").date == date(2026, 12, 6)
    assert db.get(Event, "a-fail").last_seen_at is None  # 次の回へ
    ready.get_calls.clear()
    ready.singles["a-fail"] = None
    run(db)
    assert ready.get_calls == ["a-fail"]
    assert db.get(Event, "a-fail").gcal_is_deleted is True


def test_no_row_write_before_calendar_reads_finish(ready, db):
    """読み直し（events.get）の間は、予定の行に UPDATE を出さない（行ロックを持たない）。"""
    from sqlalchemy import event as sa_event

    db.add(Event(gcal_event_id="old-1", date=date(2026, 12, 5), gcal_updated="2026-12-01T00:00:00.000Z",
                 created_at=NOW, updated_at=NOW))
    db.commit()
    ready.items = [timed("n1", "2026-12-05T01:00:00Z", "2026-12-05T02:00:00Z")]
    writes_before_get = []
    statements = []
    engine = db.get_bind()

    def on_exec(conn, cursor, statement, params, context, executemany):
        statements.append(statement.split()[0].upper())

    sa_event.listen(engine, "before_cursor_execute", on_exec)
    original = ready.get_event

    def get_event(cid, gid):
        writes_before_get.extend(s for s in statements if s in ("UPDATE", "INSERT", "DELETE"))
        return original(cid, gid)

    ready.get_event = get_event
    ready.singles["old-1"] = None
    try:
        run(db)
    finally:
        sa_event.remove(engine, "before_cursor_execute", on_exec)
    assert ready.get_calls == ["old-1"]
    assert writes_before_get == []
    # last_seen_at は 1 回の UPDATE でまとめて書く
    assert statements.count("UPDATE") >= 1


def test_refetch_error_keeps_listing_results(ready, db):
    db.add(Event(gcal_event_id="x", date=date(2026, 12, 5), created_at=NOW, updated_at=NOW))
    db.commit()
    ready.items = [timed("n", "2026-12-05T01:00:00Z", "2026-12-05T02:00:00Z")]
    ready.singles["x"] = CalendarError("boom", 500)
    result = run(db)
    assert result["ok"] is True and result["created"] == 1 and result["refetchError"] == "boom"
    assert db.get(Event, "x").gcal_is_deleted is False


def test_migrated_row_gets_end_date_without_sheet_write(ready, db):
    db.add(Event(gcal_event_id="mig", date=date(2026, 12, 14), is_all_day=True, gcal_updated="2026-12-01T00:00:00.000Z",
                 created_at=NOW, updated_at=NOW, sheet_row=40))
    db.commit()
    ready.items = [allday("mig", "2026-12-14", "2026-12-17")]
    result = run(db)
    assert result["skipped"] == 1
    assert db.get(Event, "mig").end_date == date(2026, 12, 16)
    assert "mig" not in outbox_versions(db)


def test_reset_rewrites_gcal_columns_and_keeps_board(ready, db):
    ready.items = [timed("r", "2026-12-05T01:00:00Z", "2026-12-05T02:00:00Z", summary="元")]
    run(db)
    row = db.get(Event, "r")
    row.gcal_title, row.board_title = "壊れた値", "書き足し"
    db.commit()
    result = calendar_sync.sync_once(db, reason="reset")
    db.commit()
    assert result["updated"] == 1
    row = db.get(Event, "r")
    assert row.gcal_title == "元" and row.board_title == "書き足し"


# ===== 状態・設定・失敗 =====


def test_last_sync_at_is_recorded_and_queued(ready, db):
    run(db)
    last = db.get(SyncState, KEY_GCAL_LAST_SYNC_AT)
    assert last.value == "2026-12-03T03:00:00.000Z"
    assert "gcal_last_sync_at" in outbox_versions(db, "sync_state")
    summary = calendar_sync.last_result(db)
    assert summary["ok"] is True and summary["reason"] == "schedule" and summary["at"] == last.value
    assert db.get(SyncState, STATE_CALENDAR_LAST_ERROR).value == ""


def test_empty_listing_returns_imported_zero(ready, db):
    result = run(db)
    assert result["ok"] is True and result["imported"] == 0 and result["created"] == 0


@pytest.mark.parametrize("enabled,cid,error", [("FALSE", CAL, "SYNC_DISABLED"), ("", CAL, "SYNC_DISABLED"),
                                               ("TRUE", "", "CALENDAR_ID_NOT_SET")])
def test_disabled_or_unset(fake, db, monkeypatch, enabled, cid, error):
    freeze_now(monkeypatch, NOW)
    settings_rows(db, enabled=enabled, calendar_id=cid)
    assert run(db) == {"ok": False, "error": error}
    assert fake.list_calls == []
    assert db.get(SyncState, KEY_GCAL_LAST_SYNC_AT) is None


def test_list_failure_is_recorded(ready, db):
    ready.list_error = CalendarError("Calendar API が失敗しました（403）", 403)
    result = run(db)
    assert result == {"ok": False, "error": "Calendar API が失敗しました（403）"}
    assert "403" in db.get(SyncState, STATE_CALENDAR_LAST_ERROR).value
    assert db.get(SyncState, KEY_GCAL_LAST_SYNC_AT) is None


def test_other_calendar_is_not_read(db, monkeypatch):
    """01_Settings のカレンダーが GCAL_CALENDAR_ID と違えば、本物の CalendarApi の安全装置で止まる。"""
    from app.services.calendar_api import CalendarApi

    freeze_now(monkeypatch, NOW)
    settings_rows(db, calendar_id="someone@lineworks-local.info")
    monkeypatch.setattr(calendar_sync, "api_factory",
                        lambda d: CalendarApi(lambda: None, session_factory=lambda c: pytest.fail("呼ばない")))
    result = run(db)
    assert result["ok"] is False and "GCAL_CALENDAR_ID" in result["error"]


# ===== 排他 =====


def test_two_syncs_do_not_run_at_once(ready, session_factory):
    first = session_factory()
    second = session_factory()
    try:
        assert calendar_sync.sync_once(first, reason="schedule")["ok"] is True
        # first のトランザクションが終わるまで鍵を持つ
        assert calendar_sync.sync_once(second, reason="manual") == {"ok": False, "error": "LOCK_TIMEOUT"}
        second.rollback()
        first.commit()
        assert calendar_sync.sync_once(second, reason="manual")["ok"] is True
        second.commit()
        # 取り消しでも外れる
        assert calendar_sync.sync_once(first, reason="schedule")["ok"] is True
        first.rollback()
        assert calendar_sync.sync_once(second, reason="schedule")["ok"] is True
        second.close()  # close でも外れる
        assert calendar_sync.sync_once(first, reason="schedule")["ok"] is True
        first.commit()
    finally:
        first.close()
        second.close()


def test_postgres_uses_advisory_xact_lock(monkeypatch):
    statements = []

    class Result:
        def __init__(self, value):
            self.value = value

        def scalar(self):
            return self.value

    class FakeDb:
        info = {}

        def get_bind(self):
            class Bind:
                class dialect:
                    name = "postgresql"
            return Bind()

        def execute(self, stmt, params):
            statements.append((str(stmt), params))
            return Result(len(statements) >= 2)

    monkeypatch.setattr(calendar_sync, "LOCK_POLL_SECONDS", 0)
    assert calendar_sync._try_lock(FakeDb(), 0) is False
    assert calendar_sync._try_lock(FakeDb(), 5) is True
    assert statements[0] == ("SELECT pg_try_advisory_xact_lock(:k)", {"k": calendar_sync.SYNC_LOCK_KEY})


# ===== worker =====


def test_worker_registration_every_minute():
    calendar_sync.register_worker()
    sched = worker.schedules()["calendar_sync"]
    assert sched.every_minutes == 1 and sched.run_at_startup is True and sched.task is calendar_sync.run_scheduled


def test_run_scheduled_commits(ready, session_factory):
    ready.items = [timed("w", "2026-12-05T01:00:00Z", "2026-12-05T02:00:00Z")]
    result = calendar_sync.run_scheduled(session_factory)
    assert result["created"] == 1
    with session_factory() as other:
        assert other.get(Event, "w") is not None


def test_scheduler_runs_calendar_sync(ready, session_factory):
    calendar_sync.register_worker()
    sched = worker.Scheduler(session_factory)
    assert "calendar_sync" in sched.tick(NOW)
    assert sched.tick(NOW + timedelta(seconds=10)) == []
