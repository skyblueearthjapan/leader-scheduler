"""毎晩の照合（DB ⇔ シート。担当 D。仕様書 7-4。毎日 2:10 JST）。

- 03_Events・04_DaySettings・05_Notes を UNFORMATTED（SERIAL_NUMBER）と FORMATTED で全行読み、DB の行と 1 セルずつ比べる
  （列は位置。比べる形は sheet_codec.canonical: 真偽は TRUE/FALSE、日付は JST の日付、日時は秒、ほかは文字）。
  01_Settings の gcal_last_sync_at の値も比べる。
- 反映待ち（outbox の desired_version > synced_version）と blocked の行は比べない（row_sync の仕事の途中）。
- 結果: diffs（行・列・シートの値・DB の値）、idMismatch（DB の sheet_row の行のキーが違う）、notInDb（シートにあって
  DB に無いキーの行）、extraRows（キーが空なのに値がある行）、notInSheet（DB にあってシートの行が無い）。
- check_only=False（毎晩の予定）なら、差のある行を outbox に積み直す（差のある列を synced_values から外して
  mark_dirty。row_sync が write_gate と safety を通して、その列だけ DB の値で書き直す）。
  シートにだけある行は消さず書かず、報告だけ。
- 歯止め（罠 49）: DB の events が 0 行か、シートのキーのある行より DB の行が少なければ、積み直さずに止める。
  移行済みの印（write_gate.migration_completed）が無いとき、ステージングのシートがまだ無いときも何もしない。
- 戻り値 {ok, checkOnly, diffs（差の数の合計）, tabs:{タブ: {...}}, requeued}。check_only のとき ok は「差 0」。
  切り替え直後の「差 0」の確かめ: `python -m app.worker run reconcile --check`。

compare_tab は移行の道具（移した直後の照合）も使う。
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import sheet_queue
from app.constants import KEY_GCAL_LAST_SYNC_AT, TAB_SETTINGS
from app.models import SYNCED_TABLES, Event, Outbox, SyncState
from app.services import row_sync, write_gate
from app.services import sheet_codec as codec
from app.services.sheets_api import SheetsApi, SheetsError, a1, column_letter, quote_sheet, spreadsheet_timezone

log = logging.getLogger(__name__)

MAX_LISTED = 200


def _display(u: Any, f: Any) -> Any:
    if codec.is_blank(u):
        return ""
    return f if isinstance(f, str) and f != "" else u


def db_rows_for(db: Session, spec: codec.TabSpec) -> list[dict]:
    """比べる DB の行 [{pk, sheet_row, key, values(canonical), skip}]。"""
    model = SYNCED_TABLES[spec.table]
    states = {s.pk: s for s in db.scalars(select(Outbox).where(Outbox.table_name == spec.table))}
    out = []
    for row in db.scalars(select(model)):
        key_value = getattr(row, spec.key_attr)
        pk = sheet_queue.pk_text(spec.table, key_value)
        st = states.get(pk)
        dirty = bool(st and st.desired_version > st.synced_version)
        blocked = bool(st and st.state == "blocked")
        values = codec.db_values(spec, row)
        out.append({"pk": pk, "sheet_row": row.sheet_row, "key": codec.row_key(spec, key_value),
                    "values": codec.snapshot(spec, values), "skip": dirty or blocked,
                    "removed": spec is codec.DAY_SETTINGS and not (row.type or "")})
    return out


def compare_tab(spec: codec.TabSpec, unformatted: list, formatted: list, db_rows: list[dict], tz: Any) -> dict:
    """タブの全行（1 行目から読んだ grid）と DB の行を比べる（読むだけ）。"""
    diffs: list[dict] = []
    id_mismatch: list[dict] = []
    not_in_sheet: list[dict] = []
    claimed = {d["sheet_row"] for d in db_rows if d.get("sheet_row")}
    compared = 0
    for d in db_rows:
        r = d.get("sheet_row")
        if d.get("skip"):
            continue
        if not r:
            if not d.get("removed"):
                not_in_sheet.append({"pk": d["pk"]})
            continue
        urow, frow = codec.grid_row(unformatted, r), codec.grid_row(formatted, r)
        key_value, _ = codec.decode_cell(spec.columns[0], codec.cell_at(urow, 0), codec.cell_at(frow, 0), tz)
        key = codec.row_key(spec, key_value)
        if key != d["key"]:
            id_mismatch.append({"row": r, "pk": d["pk"], "sheet": key})
            continue
        compared += 1
        for i, col in enumerate(spec.columns):
            u, f = codec.cell_at(urow, i), codec.cell_at(frow, i)
            value, _kind = codec.decode_cell(col, u, f, tz)
            if col.kind == "date" and value is None and not codec.is_blank(u):
                value = codec.js_string(u)
            sheet = codec.canonical(col, value)
            expected = d["values"].get(col.attr, "")
            if sheet != expected:
                diffs.append({"row": r, "pk": d["pk"], "column": column_letter(i), "attr": col.attr,
                              "sheet": _display(u, f), "db": expected})
    db_keys = {d["key"] for d in db_rows}
    not_in_db, extra = [], []
    sheet_rows = 0
    for r in range(spec.start_row, len(unformatted) + 1):
        urow, frow = codec.grid_row(unformatted, r), codec.grid_row(formatted, r)
        key_value, _ = codec.decode_cell(spec.columns[0], codec.cell_at(urow, 0), codec.cell_at(frow, 0), tz)
        key = codec.row_key(spec, key_value)
        if key:
            sheet_rows += 1
            if key not in db_keys:
                not_in_db.append({"row": r, "key": key})
        elif not codec.row_is_blank(urow[: spec.width]) and r not in claimed:
            extra.append({"row": r, "cells": {column_letter(i): codec.js_string(v)
                                              for i, v in enumerate(urow[: spec.width]) if not codec.is_blank(v)}})
    return {"diffs": diffs, "idMismatch": id_mismatch, "notInDb": not_in_db, "extraRows": extra,
            "notInSheet": not_in_sheet, "sheetRows": sheet_rows, "dbRows": len(db_rows), "compared": compared,
            "skipped": sum(1 for d in db_rows if d.get("skip"))}


def compare_setting(unformatted: list, db: Session) -> dict:
    """01_Settings の gcal_last_sync_at（DB の sync_state に値と行があるときだけ）。"""
    state = db.get(SyncState, KEY_GCAL_LAST_SYNC_AT)
    st = db.get(Outbox, ("sync_state", KEY_GCAL_LAST_SYNC_AT))
    if state is None or not state.sheet_row or (st and (st.desired_version > st.synced_version
                                                        or st.state == "blocked")):
        return {"diffs": [], "compared": 0}
    row = codec.grid_row(unformatted, int(state.sheet_row))
    key = codec.js_string(codec.cell_at(row, 0)).strip()
    sheet_value = codec.js_string(codec.cell_at(row, 1))
    if key != KEY_GCAL_LAST_SYNC_AT:
        return {"diffs": [], "compared": 0,
                "idMismatch": [{"row": state.sheet_row, "pk": KEY_GCAL_LAST_SYNC_AT, "sheet": key}]}
    diffs = [] if sheet_value == (state.value or "") else [
        {"row": state.sheet_row, "pk": KEY_GCAL_LAST_SYNC_AT, "column": "B", "attr": "value",
         "sheet": sheet_value, "db": state.value or ""}]
    return {"diffs": diffs, "compared": 1}


def requeue(db: Session, table: str, entries: list[dict], whole_row: bool = False) -> int:
    """差のある行を outbox に積み直す（差のある列を synced_values から外す）。積んだ行の数。"""
    by_pk: dict[str, set[str]] = {}
    for e in entries:
        by_pk.setdefault(e["pk"], set()).add(e.get("attr", ""))
    n = 0
    for pk, attrs in by_pk.items():
        st = db.get(Outbox, (table, pk))
        if st is not None:
            if whole_row:
                st.synced_values = {}
            else:
                st.synced_values = {k: v for k, v in (st.synced_values or {}).items() if k not in attrs}
        sheet_queue.mark_dirty(db, table, pk)
        n += 1
    return n


def _default_api(session_factory, settings) -> SheetsApi:
    return row_sync.api_factory(session_factory, settings)


def run(session_factory: Callable[[], Session], *, check_only: bool = True, api: SheetsApi | None = None,
        app_settings: Any = None) -> dict:
    """照合を 1 回。戻り値 {ok, checkOnly, diffs, tabs, requeued}。"""
    from app.config import get_settings

    settings = app_settings or get_settings()
    result: dict = {"ok": False, "checkOnly": check_only, "diffs": 0, "tabs": {}, "requeued": 0}
    if not getattr(settings, "sheets_enabled", True):
        result["stopped"] = "ステージングのシートがまだありません（STAGING_SPREADSHEET_ID が仮の値）。"
        return result
    with session_factory() as db:
        if not write_gate.migration_completed(db):
            log.warning("reconcile: %s", write_gate.NOT_MIGRATED_REASON)
            result["stopped"] = write_gate.NOT_MIGRATED_REASON
            return result
        events = int(db.scalar(select(func.count()).select_from(Event)) or 0)
    if events == 0:
        result["stopped"] = "DB の events が 0 行のため、照合を止めました（積み直しません）。"
        return result
    sid = settings.db_spreadsheet_id
    tz = settings.db_sheet_tz
    try:
        api = api or _default_api(session_factory, settings)
        meta = api.get_spreadsheet(sid)
        sheet_tz = spreadsheet_timezone(meta)
        if sheet_tz != settings.db_sheet_timezone:
            result["stopped"] = (f"スプレッドシートの時間帯（{sheet_tz or '空'}）が DB_SHEET_TIMEZONE"
                                 f"（{settings.db_sheet_timezone}）と違います。")
            return result
        titles = {s["properties"]["title"] for s in meta.get("sheets", [])}
        specs = [s for s in codec.SPECS.values() if s.tab in titles]
        ranges = [quote_sheet(s.tab) for s in specs] + [a1(TAB_SETTINGS, "A1:B")]
        u, f = api.read_both(sid, ranges)
    except (SheetsError, row_sync.LaneHalt) as error:
        result["stopped"] = str(error)[:1000]
        return result
    except Exception as error:  # noqa: BLE001 - 委任が無いなど
        log.exception("reconcile failed")
        result["stopped"] = f"{type(error).__name__}: {error}"[:1000]
        return result
    total = 0
    problems = 0
    tab_results: dict[str, dict] = {}
    with session_factory() as db:
        for i, spec in enumerate(specs):
            res = compare_tab(spec, u[i], f[i], db_rows_for(db, spec), tz)
            tab_results[spec.tab] = res
            total += len(res["diffs"])
            problems += len(res["idMismatch"])
        res = compare_setting(u[len(specs)], db)
        tab_results[TAB_SETTINGS] = res
        total += len(res["diffs"])
        problems += len(res.get("idMismatch", []))
    missing_tabs = [s.tab for s in codec.SPECS.values() if s.tab not in titles]
    result["tabs"] = {tab: _brief(res) for tab, res in tab_results.items()}
    result["diffs"] = total
    result["idMismatch"] = problems
    if missing_tabs:
        result["missingTabs"] = missing_tabs
    ev = tab_results.get(codec.EVENTS.tab)
    if ev and ev["dbRows"] < ev["sheetRows"]:
        result["stopped"] = (f"DB の events（{ev['dbRows']}）がシートのキーのある行（{ev['sheetRows']}）より少ないため、"
                             "積み直しません。")
        return result
    if not check_only and (total or problems):
        requeued = 0
        with session_factory() as db:
            for spec in codec.SPECS.values():
                res = tab_results.get(spec.tab)
                if not res:
                    continue
                requeued += requeue(db, spec.table, res["diffs"])
                requeued += requeue(db, spec.table, res["idMismatch"], whole_row=True)
            requeued += requeue(db, "sync_state", tab_results[TAB_SETTINGS]["diffs"])
            db.commit()
        result["requeued"] = requeued
    result["ok"] = (total == 0 and problems == 0) if check_only else True
    return result


def _brief(res: dict) -> dict:
    out = {k: v for k, v in res.items() if not isinstance(v, list)}
    for k, v in res.items():
        if isinstance(v, list):
            out[k + "Count"] = len(v)
            out[k] = v[:MAX_LISTED]
    return out


def _scheduled(session_factory: Callable[[], Session], check_only: bool = False) -> dict:
    """毎晩の予定は直す（check_only=False）。`python -m app.worker run reconcile --check` は数えるだけ。"""
    return run(session_factory, check_only=check_only)


def register_worker() -> None:
    from app import worker

    worker.register_schedule("reconcile", task=_scheduled, at=(2, 10))


__all__ = ["compare_tab", "db_rows_for", "run", "requeue", "register_worker"]
