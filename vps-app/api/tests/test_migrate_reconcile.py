"""移行の道具（本番シート → DB）と、毎晩の照合（reconcile）。本番の形を小さくした偽のシートで通しで確かめる。

移行 → 行の反映（直した O 列だけ書く）→ 照合で差 0 → シートを人が直す → 照合で差を見つけて積み直す → 行の反映 → 差 0。
"""
from datetime import date

import pytest

from app import config
from app.models import DaySetting, Event, Note, Outbox, SheetUser, SyncState
from app.services import reconcile, row_sync
from fake_sheets import FakeSheetsSession, make_api
from sheet_fixture import make_book
from tools import cutover_sheet_fixes, make_staging_sheet, migrate_from_sheets as mig

PROD = config.PROD_SPREADSHEET_ID_FIXED


@pytest.fixture(autouse=True)
def _reset_lane():
    row_sync.reset_lane()
    yield
    row_sync.reset_lane()


def _reads(settings, book=None):
    book = book or make_book(PROD)
    return mig.read_sheets(make_api(FakeSheetsSession(book), settings), PROD)


def _migrate(engine, settings, **kw):
    return mig.run(_reads(settings), engine, dry_run=False, expected_tz="Asia/Tokyo", app_env="staging", **kw)


def test_migration_report_and_fixes(engine, db, settings):
    report = _migrate(engine, settings)
    assert report["verifyProblems"] == []
    ev = report["reconciliation"]["events"]
    assert ev["count"] == 6 and ev["deleted"] == 1 and ev["visible"] == 5
    assert ev["statusCounts"] == {"cancelled": 1, "confirmed": 5}
    assert ev["typeCountsBeforeFix"] == {"": 2, "MEET": 1, "MEETING": 1, "OUT": 1, "VISIT": 1}
    assert ev["typeCounts"] == {"": 1, "MEET": 2, "OUT": 1, "TRAVEL": 1, "VISIT": 1}
    assert ev["boardOverrides"] == {"title": 1, "location": 0, "memo": 0, "updatedAt": 1}
    assert report["fixes"] == {"meetingToMeet": 1, "classified": 1, "classifiedByType": {"TRAVEL": 1},
                               "classifySkippedBoardEdited": 1}
    assert report["eventsSkippedBlankIdRows"] == [{"row": 12, "cells": {"gcal_title": "メモだけの行"}}]
    assert report["eventsEmptyRows"] == 1
    assert report["eventsHeaderRow5"]["isLegacy"] is True
    assert report["masterCheck"]["usedTypeCodesNotInMaster"] == ["TRAVEL"]
    assert report["masterCheck"]["addTypeRowsPlan"]["missing"] == ["TRAVEL", "HOLIDAY"]
    assert report["postMigrationReconcile"]["03_Events"] == {
        "diffs": 0, "idMismatch": 0, "notInSheet": 0, "notInDb": 0, "extraRows": 1, "compared": 4,
        "pendingRewrite": 2}
    assert report["reconciliation"]["daySettings"]["count"] == 2 and report["reconciliation"]["notes"]["count"] == 1

    # DB の中身（行番号つき・型の控えつき）
    assert db.get(Event, "ev-meeting").type == "MEET" and db.get(Event, "ev-meeting").row_version == 2
    assert db.get(Event, "ev-empty").type == "TRAVEL"
    assert db.get(Event, "ev-board").type == ""  # 画面で書き換えた行は自動分類しない
    s = db.get(Event, "ev-strdate")
    assert (s.sheet_row, s.date, s.pin, s.display_order) == (9, date(2026, 12, 6), True, 2)
    assert s.cell_kinds["date"] == "string" and s.cell_kinds["pin"] == "string"
    b = db.get(Event, "ev-board")
    assert b.board_updated_at is not None and b.board_updated_at.hour == 1  # JST 10:00 = UTC 1:00
    assert db.get(Event, "ev-deleted").gcal_is_deleted is True
    assert db.get(DaySetting, date(2026, 12, 26)).cell_kinds["date"] == "string"
    assert db.get(Note, "2026-12").sheet_row == 2
    assert db.get(SyncState, "gcal_last_sync_at").sheet_row == 9
    assert db.query(SheetUser).count() == 3
    pending = {(o.table_name, o.pk) for o in db.query(Outbox) if o.desired_version > o.synced_version}
    assert pending == {("events", "ev-meeting"), ("events", "ev-empty")}


def test_after_migration_row_sync_writes_only_fixed_type_column_then_reconcile_is_zero(
        engine, db, session_factory, settings):
    _migrate(engine, settings)
    staging = make_book("staging-sheet-id")
    sess = FakeSheetsSession(staging)
    api = make_api(sess, settings)
    before = {k: dict(v) for k, v in staging.tab("03_Events").cells.items()}
    result = row_sync.run_once(session_factory, api=api, app_settings=settings)
    assert result["written"] == 2
    after = staging.tab("03_Events").cells
    changed = {k for k in set(before) | set(after) if before.get(k) != after.get(k)}
    assert changed == {(5, 14), (6, 14)}  # 6・7 行目の O 列だけ
    assert after[(5, 14)] == {"userEnteredValue": {"stringValue": "MEET"}}
    assert after[(6, 14)] == {"userEnteredValue": {"stringValue": "TRAVEL"}}

    check = reconcile.run(session_factory, check_only=True, api=api, app_settings=settings)
    assert check["ok"] and check["diffs"] == 0 and check["idMismatch"] == 0
    assert check["tabs"]["03_Events"]["compared"] == 6
    assert check["tabs"]["03_Events"]["extraRowsCount"] == 1  # A 列が空の半端な行は報告だけ


def test_reconcile_detects_and_repairs_diffs(engine, db, session_factory, settings):
    _migrate(engine, settings)
    staging = make_book("staging-sheet-id")
    sess = FakeSheetsSession(staging)
    api = make_api(sess, settings)
    row_sync.run_once(session_factory, api=api, app_settings=settings)
    # 人がシートを書き換えた（件名・日付・備考）、知らない行を足した
    staging.tab("03_Events").set_row(13, ["ev-visit", "2026-12-09"])
    staging.tab("03_Events").cells[(12, 5)] = {"userEnteredValue": {"stringValue": "訪問（変更）"}}
    staging.tab("05_Notes").set_row(2, ["2026-12", "書き換えた備考"])
    staging.tab("03_Events").set_row(14, ["ev-unknown", "2026-12-10"])
    check = reconcile.run(session_factory, check_only=True, api=api, app_settings=settings)
    assert check["ok"] is False
    diffs = {(d["pk"], d["column"]) for d in check["tabs"]["03_Events"]["diffs"]}
    assert diffs == {("ev-visit", "B"), ("ev-visit", "F")}
    assert check["tabs"]["03_Events"]["notInDb"] == [{"row": 14, "key": "ev-unknown"}]
    assert check["tabs"]["05_Notes"]["diffsCount"] >= 1
    assert sess.writes == [] or all(":batchUpdate" in c[1] for c in sess.writes)
    writes_before = len(sess.writes)
    # 歯止め: DB の行（6）がシートのキーのある行（7）より少ないので、積み直さない
    stopped = reconcile.run(session_factory, check_only=False, api=api, app_settings=settings)
    assert stopped["ok"] is False and "積み直しません" in stopped["stopped"] and stopped["requeued"] == 0
    # 知らない行は消さない（人が確かめて片付けた想定）
    staging.tab("03_Events").set_row(14, [""] * 21)
    fix = reconcile.run(session_factory, check_only=False, api=api, app_settings=settings)
    assert fix["requeued"] == 2 and len(sess.writes) == writes_before  # 照合は書かずに積み直すだけ
    row_sync.run_once(session_factory, api=api, app_settings=settings)
    tab = staging.tab("03_Events")
    assert tab.cell(13, 5) == {"userEnteredValue": {"stringValue": "訪問"}}
    assert tab.cell(13, 1)["userEnteredValue"]["numberValue"] > 40000
    assert staging.tab("05_Notes").cell(2, 1) == {"userEnteredValue": {"stringValue": "年末は 28 日まで"}}
    again = reconcile.run(session_factory, check_only=True, api=api, app_settings=settings)
    assert again["ok"] and again["diffs"] == 0


def test_reconcile_stops_when_db_is_empty(session_factory, settings):
    result = reconcile.run(session_factory, check_only=False, api=None, app_settings=settings)
    assert result["ok"] is False and "0 行" in result["stopped"]


def test_migration_refuses_non_production_source(settings):
    with pytest.raises(mig.MigrationStop):
        mig.read_sheets(make_api(FakeSheetsSession(make_book("staging-sheet-id")), settings), "staging-sheet-id")
    reads = _reads(settings)
    reads["spreadsheetId"] = "something-else"
    with pytest.raises(mig.MigrationStop):
        mig.run(reads, None, dry_run=True)
    with pytest.raises(mig.MigrationStop):
        mig.check_source_id(PROD, env_prod_id="other")


def test_migration_stops_on_timezone_duplicate_ids_and_non_empty_db(engine, settings):
    with pytest.raises(mig.MigrationStop, match="時間帯"):
        mig.run(_reads(settings, make_book(PROD, tz="Etc/GMT")), None, dry_run=True, expected_tz="Asia/Tokyo")
    dup = make_book(PROD)
    dup.tab("03_Events").set_row(14, ["ev-visit", "2026-12-08"])
    with pytest.raises(mig.MigrationStop, match="重なって"):
        mig.run(_reads(settings, dup), None, dry_run=True)
    empty = make_book(PROD)
    for r in range(6, 15):
        empty.tab("03_Events").set_row(r, [""] * 21)
    with pytest.raises(mig.MigrationStop, match="0 行"):
        mig.run(_reads(settings, empty), None, dry_run=True)
    _migrate(engine, settings)
    with pytest.raises(mig.MigrationStop, match="空ではありません"):
        _migrate(engine, settings)
    report = _migrate(engine, settings, truncate=True)
    assert report["verifyProblems"] == []


def test_dry_run_writes_nothing_and_snapshot_round_trip(engine, db, settings, tmp_path):
    import json

    reads = _reads(settings)
    report = mig.run(reads, None, dry_run=True)
    assert report["dryRun"] and "verifyProblems" not in report
    assert db.query(Event).count() == 0
    snap = tmp_path / "snap.json"
    snap.write_text(json.dumps(reads, ensure_ascii=False), encoding="utf-8")
    again = mig.run(json.loads(snap.read_text(encoding="utf-8")), None, dry_run=True)
    assert again["reconciliation"] == report["reconciliation"]


# ===== 切り替えの道具（癖 9・10）とステージングのシート =====


def test_header_plan_and_apply_requires_confirmation_and_gate(settings):
    book = make_book("staging-sheet-id")
    sess = FakeSheetsSession(book)
    api = make_api(sess, settings)
    plan = cutover_sheet_fixes.plan(api, "staging-sheet-id")
    assert plan["header"]["needed"] and plan["header"]["current"][0] == "予定ID"
    assert plan["header"]["desired"][0] == "gcal_event_id" and plan["header"]["desired"][-1] == "gcal_imported_at"
    assert [r["values"][0] for r in plan["typeMaster"]["rows"]] == ["TRAVEL", "HOLIDAY"]
    assert plan["typeMaster"]["paste"][0]["range"].startswith("01_Settings!A")
    assert sess.writes == []
    with pytest.raises(cutover_sheet_fixes.CutoverStop):
        cutover_sheet_fixes.apply_header(api, "staging-sheet-id", confirm_id="", gate=(True, ""))
    with pytest.raises(cutover_sheet_fixes.CutoverStop):
        cutover_sheet_fixes.apply_header(api, "staging-sheet-id", confirm_id="staging-sheet-id", gate=(False, "x"))
    assert sess.writes == []
    done = cutover_sheet_fixes.apply_header(api, "staging-sheet-id", confirm_id="staging-sheet-id", gate=(True, ""))
    assert done["ok"] and done["written"]
    assert book.read("'03_Events'!A5:U5", "UNFORMATTED_VALUE")[0][14] == "type"
    assert book.tab("03_Events").cell(6, 0) == {"userEnteredValue": {"stringValue": "ev-meeting"}}  # データは触らない


def test_make_staging_sheet_copies_values_and_text_format(settings):
    prod = make_book(PROD)
    sess = FakeSheetsSession(prod)
    api = make_api(sess, settings)
    dry = make_staging_sheet.run(api, title="t", dry_run=True)
    assert dry["ok"] and sess.created == []
    result = make_staging_sheet.run(api, title="社長予定表（ステージング）", dry_run=False)
    assert result["ok"] and result["mismatches"] == []
    new = sess.created[0]
    assert new.tz == "Asia/Tokyo" and list(new.tabs) == list(prod.tabs)
    assert new.tab("03_Events").cell(6, 2) == {"userEnteredValue": {"stringValue": "10:00"},
                                               "userEnteredFormat": {"numberFormat": {"type": "TEXT"}}}
    assert new.tab("03_Events").row_count == prod.tab("03_Events").row_count
    # 本番へは書かない（作る要求のほかは GET だけ）
    assert [c for c in sess.calls if c[0] == "POST" and PROD in c[1]] == []
    with pytest.raises(make_staging_sheet.StagingStop):
        make_staging_sheet.read_source(api, "staging-sheet-id")
