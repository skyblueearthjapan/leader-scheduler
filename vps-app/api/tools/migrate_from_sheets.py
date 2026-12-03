"""本番スプレッドシート「社長予定表」→ VPS の DB の移行（シートは読むだけ。仕様書 7-5。担当 D）。

移すタブ（列は位置で読む。見出しで探さない＝癖 9: 03_Events の 5 行目は旧設計の日本語のまま）:
  03_Events（6 行目から A〜U）→ events（sheet_row＝その行、cell_kinds＝読んだセルの型）
  04_DaySettings（2 行目から A〜E）→ day_settings、05_Notes（2 行目から A〜D）→ notes
  01_Settings・02_Users → sheet_settings・event_types・event_statuses・sheet_users（master_sync と同じ読み方）
  01_Settings の gcal_last_sync_at → sync_state（行番号つき）。gcal_sync_token は移さない（VPS は使わない）。

直すもの（オーナーの決定 O3）:
  癖 10: type が MEETING の行を MEET にする（GAS の自動分類が付けた、マスタに無いコード）。
  癖 11: type が空の行を自動分類（services.calendar_sync.classify_event_type。GAS と同じ順）で埋める。
         ただし画面で書き換えた行（board_title・board_location・board_memo のどれかに値がある、か board_updated_at がある）は除く。
  直した行は row_version=2（outbox の synced_version=1）で入れる。シートの O 列は row_sync が write_gate を通して書き直す
  （本番は GAS が移転モードになってから）。直さなかった行は反映済み（synced_values＝今シートにある値）。

安全の決まり:
  - --source sheets: 読む元は本番の ID（config.PROD_SPREADSHEET_ID_FIXED、.env の PROD_SPREADSHEET_ID と同じ）だけ。
    ほかの ID は拒む（ステージングへの移行も本番を読む。読むだけ）。--source snapshot は --snapshot-out で保存した JSON から
    （リハーサル・試験用。中の spreadsheetId も本番の ID でなければ拒む）。
  - Sheets API で UNFORMATTED（SERIAL_NUMBER）と FORMATTED を一緒に読む（罠 11）。日付・日時のシリアル値はシートの時間帯
    （properties.timeZone）の壁時計として読む。時間帯が DB_SHEET_TIMEZONE と違えば止める。
  - B 列の日付は日付のセルと文字の両方を受ける（文字の行は cell_kinds に 'string' を残し、書き直すときも文字で書く）。
  - A 列（gcal_event_id）が空の行は飛ばし、行番号と値のあるセルを skippedBlankIdRows に出す。同じ ID の行があれば止める。
  - 03_Events か 01_Settings が 0 行なら止める（罠 49）。移行先の表に行があれば止める（--truncate のときだけ空にしてから入れる）。
  - 1 トランザクションで入れる。入れた後に DB から読み直して、件数・状態別・種別・board_ の上書き件数をシートと比べ、
    reconcile.compare_tab で 1 セルずつ比べる（直した行は反映待ちなので比べない）。差 0 でなければ終了コード 1。
  - 差 0 で終えたときだけ、移行済みの印（sync_state の migration_completed_at）を書く。印が無い間、worker の
    カレンダー同期・行の反映・照合と、画面の GCal同期・管理者の再同期は動かない（空の DB でシートを上書きしないため）。
  - 05_Notes で同じ月キーの行が重なったら、更新日時（C 列）が一番新しい行（同じなら下の行）を使う。row_sync もその行へ書く。
  - ステージングでも読む元は本番のシート（読むだけ。書かない）。DB に入れた行の sheet_row は、本番のコピーである
    ステージングのシートの同じ行を指す。

使い方（VPS。worker のコンテナ。tools はイメージに入っている）:
  docker compose exec -T worker python -m tools.migrate_from_sheets --source sheets --dry-run --report-out /tmp/r.json
  docker compose exec -T worker python -m tools.migrate_from_sheets --source sheets --snapshot-out /tmp/snap.json
  docker compose exec -T worker python -m tools.migrate_from_sheets --source snapshot --snapshot-in /tmp/snap.json --dry-run
終了コード: 0＝成功、2＝止めた、1＝入れた後の照合が合わない。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional

from app import timeutil
from app.config import PROD_SPREADSHEET_ID_FIXED
from app.constants import (
    EVENTS_HEADER_ROW,
    KEY_GCAL_LAST_SYNC_AT,
    SETTINGS_STATUSES_START_ROW,
    TAB_DAY_SETTINGS,
    TAB_EVENTS,
    TAB_NOTES,
    TAB_SETTINGS,
    TAB_USERS,
)
from app.services import master_sync, reconcile
from app.services import sheet_codec as codec
from app.services.sheets_api import SheetsError, quote_sheet, sheet_titles, spreadsheet_timezone

REQUIRED_TABS = (TAB_SETTINGS, TAB_USERS, TAB_EVENTS)
OPTIONAL_TABS = (TAB_DAY_SETTINGS, TAB_NOTES)  # GAS は無ければ作る（ensure*Sheet_）
ROW_TABLES = ("events", "day_settings", "notes")
MASTER_TABLES = ("sheet_settings", "event_types", "event_statuses", "sheet_users")
TARGET_TABLES = ROW_TABLES + MASTER_TABLES + ("sync_state", "outbox")
TRUNCATE_TABLES = TARGET_TABLES + ("idempotency_keys", "job_runs")


class MigrationStop(RuntimeError):
    """移行を止める理由（安全装置）。"""


# ===== 読み込み元 =====


def check_source_id(spreadsheet_id: str, env_prod_id: str | None = None) -> None:
    sid = (spreadsheet_id or "").strip()
    if sid != PROD_SPREADSHEET_ID_FIXED:
        raise MigrationStop(f"移行元が本番スプレッドシート（社長予定表）の ID ではありません: {sid}")
    if env_prod_id is not None and env_prod_id.strip() != PROD_SPREADSHEET_ID_FIXED:
        raise MigrationStop(".env の PROD_SPREADSHEET_ID が本番の ID と違います")


def read_sheets(api: Any, spreadsheet_id: str) -> dict:
    """本番を読む（読むだけ）。{"spreadsheetId", "tz", "tabs": {タブ: [UNFORMATTED, FORMATTED]}, "absentTabs"}。"""
    check_source_id(spreadsheet_id)
    meta = api.get_spreadsheet(spreadsheet_id)
    titles = set(sheet_titles(meta))
    for required in REQUIRED_TABS:
        if required not in titles:
            raise MigrationStop(f"タブがありません: {required}")
    wanted = list(REQUIRED_TABS) + [t for t in OPTIONAL_TABS if t in titles]
    u, f = api.read_both(spreadsheet_id, [quote_sheet(t) for t in wanted])
    return {"spreadsheetId": spreadsheet_id, "tz": spreadsheet_timezone(meta),
            "tabs": {t: [u[i], f[i]] for i, t in enumerate(wanted)},
            "absentTabs": [t for t in OPTIONAL_TABS if t not in titles]}


# ===== 読んだ値 → 表の行 =====


def _cells(spec: codec.TabSpec, urow: list) -> dict:
    return {codec.EVENTS_HEADER_NAMES[i] if spec is codec.EVENTS else spec.columns[i].attr: codec.js_string(v)
            for i, v in enumerate(urow[: spec.width]) if not codec.is_blank(v)}


def decode_tab(spec: codec.TabSpec, unformatted: list, formatted: list, tz: Any) -> dict:
    """タブのデータ行 → {"rows": [(sheet_row, record, kinds, logical)], "blankKeyRows", "emptyRows", "badKeyRows"}。"""
    rows, blank_key, bad_key = [], [], []
    empty = 0
    for r in range(spec.start_row, len(unformatted) + 1):
        urow, frow = codec.grid_row(unformatted, r), codec.grid_row(formatted, r)
        if codec.row_is_blank(urow[: spec.width]):
            empty += 1
            continue
        record, kinds, logical = codec.decode_row(spec, urow, frow, tz)
        key = codec.row_key(spec, logical.get(spec.key_attr))
        if not key:
            blank_key.append({"row": r, "cells": _cells(spec, urow)})
            continue
        if spec is codec.DAY_SETTINGS and not isinstance(record.get("date"), date):
            bad_key.append({"row": r, "cells": _cells(spec, urow)})
            continue
        if spec is codec.NOTES and not codec.MONTH_KEY_RE.match(key):
            bad_key.append({"row": r, "cells": _cells(spec, urow)})
            continue
        rows.append((r, record, kinds, logical))
    return {"rows": rows, "blankKeyRows": blank_key, "emptyRows": empty, "badKeyRows": bad_key}


def board_edited(record: dict) -> bool:
    """画面で書き換えた行か（癖 11 の除外）。"""
    for attr in ("board_title", "board_location", "board_memo"):
        if codec.js_string(record.get(attr)).strip():
            return True
    return record.get("board_updated_at") is not None or bool(codec.js_string(record.get("board_updated_at_text")))


def fix_type(record: dict, classify) -> tuple[str, str]:
    """(新しい type, 直した理由 '' / 'meeting' / 'classified' / 'skippedBoardEdited')。"""
    current = codec.js_string(record.get("type"))
    if current.strip().upper() == "MEETING":
        return "MEET", "meeting"
    if current.strip() == "":
        if board_edited(record):
            return current, "skippedBoardEdited"
        return classify(record.get("gcal_title") or "", record.get("gcal_description") or ""), "classified"
    return current, ""


def _note_time(record: dict) -> float:
    value = record.get("updated_at")
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=timeutil.UTC)).timestamp()
    return float("-inf")


def _pick_latest_notes(rows: list) -> list:
    """05_Notes の同じ月キーの行から、更新日時が一番新しい行（同じなら下の行）を先頭に並べ直す。

    GAS の upsertNote が同じ月の行を 2 つ作った場合（月キーが日付のセルになった行など）、新しい備考を使う。
    使わない行は後ろに回り、_plain が「重なり」として報告する。
    """
    best: dict[str, tuple] = {}
    for item in rows:
        r, record, _kinds, logical = item
        key = codec.row_key(codec.NOTES, logical.get("month_key"))
        rank = (_note_time(record), r)
        if key not in best or rank > best[key][0]:
            best[key] = (rank, item)
    chosen = {id(v[1]) for v in best.values()}
    return [i for i in rows if id(i) in chosen] + [i for i in rows if id(i) not in chosen]


def _classifier():
    from app.services.calendar_sync import classify_event_type

    return classify_event_type


def prepare(reads: dict, now: datetime, classify=None) -> dict:
    """読んだタブを確かめ、入れる行と報告の材料を作る。止める理由があれば MigrationStop。"""
    classify = classify or _classifier()
    tz = codec.as_tz(reads.get("wallTz") or "Asia/Tokyo")
    tabs = reads["tabs"]
    eu, ef = tabs[TAB_EVENTS]
    ev = decode_tab(codec.EVENTS, eu, ef, tz)
    ids = Counter(codec.row_key(codec.EVENTS, rec["gcal_event_id"]) for _r, rec, _k, _l in ev["rows"])
    dup = sorted(k for k, n in ids.items() if n > 1)
    if dup:
        raise MigrationStop(f"{TAB_EVENTS}: 同じ gcal_event_id の行が重なっています: {dup[:20]}")
    if not ev["rows"]:
        raise MigrationStop(f"{TAB_EVENTS} が 0 行です（空のシートを移しません。罠 49）")
    su, sf = tabs[TAB_SETTINGS]
    uu, uf = tabs[TAB_USERS]
    masters = master_sync.parse_all((su, sf), (uu, uf))
    if not masters["sheet_settings"]:
        raise MigrationStop(f"{TAB_SETTINGS} が 0 行です（罠 49）")

    warnings: list[str] = []
    events, fixes = [], Counter()
    classified_types: Counter = Counter()
    type_before: Counter = Counter()
    unparsed_dates = []
    for r, record, kinds, logical in ev["rows"]:
        record = dict(record)
        record["gcal_event_id"] = codec.row_key(codec.EVENTS, record["gcal_event_id"])
        type_before[codec.js_string(record.get("type")).strip()] += 1
        if record.get("date") is None:
            unparsed_dates.append({"row": r, "value": codec.js_string(logical.get("date"))})
        new_type, reason = fix_type(record, classify)
        synced = codec.snapshot(codec.EVENTS, logical)
        synced[codec.KINDS_KEY] = dict(kinds)
        version = 1
        if reason:
            fixes[reason] += 1
        if reason in ("meeting", "classified"):
            record["type"] = new_type
            version = 2
            if reason == "classified":
                classified_types[new_type] += 1
        record.update({"sheet_row": r, "cell_kinds": dict(kinds), "row_version": version, "end_date": record.get("date"),
                       "created_at": now, "updated_at": now})
        events.append({"record": record, "synced": synced, "version": version})
    if unparsed_dates:
        warnings.append(f"{TAB_EVENTS}: 日付（B 列）が読めない行があります（GAS も表示しません）: {unparsed_dates[:20]}")

    def _plain(spec: codec.TabSpec) -> tuple[list[dict], dict]:
        if spec.tab not in tabs:
            return [], {"blankKeyRows": [], "badKeyRows": [], "emptyRows": 0, "duplicates": []}
        u, f = tabs[spec.tab]
        d = decode_tab(spec, u, f, tz)
        rows = d["rows"]
        if spec is codec.NOTES:
            rows = _pick_latest_notes(rows)
        out, seen, dups = [], set(), []
        for r, record, kinds, logical in rows:
            key = codec.row_key(spec, logical.get(spec.key_attr))
            if key in seen:
                dups.append({"row": r, "key": key})
                continue
            seen.add(key)
            record = dict(record)
            if spec is codec.NOTES:
                record["month_key"] = key
            synced = codec.snapshot(spec, logical)
            synced[codec.KINDS_KEY] = dict(kinds)
            record.update({"sheet_row": r, "cell_kinds": dict(kinds), "row_version": 1})
            for attr in ("type", "memo", "note", "updated_by"):
                if attr in record and record[attr] is None:
                    record[attr] = ""
            out.append({"record": record, "synced": synced, "version": 1})
        if dups:
            which = ("更新日時が一番新しい行（同じなら下の行）を使います" if spec is codec.NOTES
                     else "上の行を使います")
            warnings.append(f"{spec.tab}: 同じキーの行があります（{which}。使わない行: {dups[:20]}）")
        return out, {"blankKeyRows": d["blankKeyRows"], "badKeyRows": d["badKeyRows"], "emptyRows": d["emptyRows"],
                     "duplicates": dups}

    day_settings, day_info = _plain(codec.DAY_SETTINGS)
    notes, note_info = _plain(codec.NOTES)

    last_sync = None
    for row in masters["sheet_settings"]:
        if row["key"] == KEY_GCAL_LAST_SYNC_AT:
            last_sync = {"key": KEY_GCAL_LAST_SYNC_AT, "value": row["value"], "sheet_row": row["sheet_row"]}
            break
    if last_sync is None:
        warnings.append(f"{TAB_SETTINGS}: キー {KEY_GCAL_LAST_SYNC_AT} の行がありません（VPS は足しません。"
                        "最終同期の時刻はシートへ書けません）")

    header = codec.grid_row(eu, EVENTS_HEADER_ROW)
    header_now = [codec.js_string(codec.cell_at(header, i)) for i in range(codec.EVENTS.width)]
    master_codes = {codec.js_string(t["code"]).strip() for t in masters["event_types"]
                    if t["sheet_row"] < SETTINGS_STATUSES_START_ROW and codec.is_true(t["enabled_text"])}
    used_after = Counter(codec.js_string(e["record"].get("type")).strip() for e in events)
    type_plan = master_sync.missing_type_rows(masters["event_types"])
    return {
        "tz": reads["tz"], "events": events, "daySettings": day_settings, "notes": notes, "masters": masters,
        "lastSync": last_sync, "warnings": warnings,
        "eventsInfo": {"blankKeyRows": ev["blankKeyRows"], "emptyRows": ev["emptyRows"]},
        "daySettingsInfo": day_info, "notesInfo": note_info,
        "fixes": {"meetingToMeet": fixes["meeting"], "classified": fixes["classified"],
                  "classifiedByType": dict(sorted(classified_types.items())),
                  "classifySkippedBoardEdited": fixes["skippedBoardEdited"]},
        "typeBefore": dict(sorted(type_before.items())),
        "header": {"current": header_now, "desired": list(codec.EVENTS_HEADER_NAMES),
                   "isLegacy": header_now != list(codec.EVENTS_HEADER_NAMES)},
        "masterCheck": {"enabledTypeCodes": sorted(master_codes),
                        "usedTypeCodesNotInMaster": sorted(c for c in used_after if c and c not in master_codes),
                        "addTypeRowsPlan": type_plan},
    }


# ===== 照合の数（シートから読んだ行と DB から読み直した行の両方に同じ関数を使う） =====


def summarize_events(records: list[dict]) -> dict:
    dates = sorted(r["date"].isoformat() for r in records if isinstance(r.get("date"), date))
    deleted = sum(1 for r in records if codec.is_true(r.get("gcal_is_deleted")))
    return {
        "count": len(records),
        "deleted": deleted,
        "visible": len(records) - deleted,
        "statusCounts": dict(sorted(Counter(codec.js_string(r.get("gcal_status")) for r in records).items())),
        "typeCounts": dict(sorted(Counter(codec.js_string(r.get("type")).strip() for r in records).items())),
        "boardOverrides": {
            "title": sum(1 for r in records if codec.js_string(r.get("board_title")).strip()),
            "location": sum(1 for r in records if codec.js_string(r.get("board_location")).strip()),
            "memo": sum(1 for r in records if codec.js_string(r.get("board_memo")).strip()),
            "updatedAt": sum(1 for r in records if r.get("board_updated_at") is not None
                             or codec.js_string(r.get("board_updated_at_text"))),
        },
        "pinned": sum(1 for r in records if codec.is_true(r.get("pin"))),
        "dateRange": [dates[0], dates[-1]] if dates else [],
        "sheetRows": {codec.js_string(r["gcal_event_id"]): r.get("sheet_row") for r in records},
    }


def summarize_plain(records: list[dict], key_attr: str) -> dict:
    return {"count": len(records),
            "typeCounts": dict(sorted(Counter(codec.js_string(r.get("type")) for r in records).items()))
            if records and "type" in records[0] else {},
            "sheetRows": {codec.js_string(r[key_attr]): r.get("sheet_row") for r in records}}


def _brief(s: dict) -> dict:
    return {k: v for k, v in s.items() if k != "sheetRows"}


# ===== DB への書き込み =====


def _tables() -> dict:
    from app import models  # noqa: F401 - すべての表を読み込む
    from app.db import Base

    return {t: Base.metadata.tables[t] for t in TRUNCATE_TABLES}


def insert_all(engine: Any, prepared: dict, *, truncate: bool) -> None:
    """1 つのトランザクションで入れる。表に行があれば止める（--truncate なら先に空にする）。"""
    from sqlalchemy import delete, func, select, text
    from sqlalchemy.orm import Session

    from app.models import (
        DaySetting,
        Event,
        EventStatus,
        EventType,
        Note,
        Outbox,
        SheetSetting,
        SheetUser,
        SyncState,
    )

    targets = _tables()
    now = timeutil.now_utc()
    with Session(engine) as db, db.begin():
        counts = {t: db.execute(select(func.count()).select_from(targets[t])).scalar_one() for t in TARGET_TABLES}
        not_empty = {t: n for t, n in counts.items() if n}
        if not_empty and not truncate:
            raise MigrationStop("移行先の DB が空ではありません（--truncate を付けると、移行先の表と idempotency_keys・"
                                "job_runs を空にしてから入れます）: "
                                + ", ".join(f"{t}={n}" for t, n in not_empty.items()))
        if truncate:
            for t in TRUNCATE_TABLES:
                db.execute(delete(targets[t]))
        seq = 0
        for table, model, items in (("events", Event, prepared["events"]),
                                    ("day_settings", DaySetting, prepared["daySettings"]),
                                    ("notes", Note, prepared["notes"])):
            spec = codec.SPECS[table]
            for item in items:
                rec = item["record"]
                db.add(model(**rec))
                seq += 1
                db.add(Outbox(table_name=table, pk=codec.row_key(spec, rec[spec.key_attr]),
                              desired_version=item["version"], synced_version=1, synced_values=item["synced"],
                              state="ok", attempts=0, next_try_at=now if item["version"] > 1 else None,
                              last_error="", first_dirty_at=now if item["version"] > 1 else None,
                              last_synced_at=None, seq=seq))
        last = prepared.get("lastSync")
        if last:
            db.add(SyncState(key=last["key"], value=last["value"], updated_at=now, row_version=1,
                             sheet_row=last["sheet_row"]))
            seq += 1
            db.add(Outbox(table_name="sync_state", pk=last["key"], desired_version=1, synced_version=1,
                          synced_values={"value": last["value"], codec.KINDS_KEY: {}}, state="ok", attempts=0,
                          next_try_at=None, last_error="", first_dirty_at=None, last_synced_at=None, seq=seq))
        m = prepared["masters"]
        db.add_all(SheetSetting(**r) for r in m["sheet_settings"])
        db.add_all(EventType(**r) for r in m["event_types"])
        db.add_all(EventStatus(**r) for r in m["event_statuses"])
        db.add_all(SheetUser(**r) for r in m["sheet_users"])
        db.flush()
        if db.get_bind().dialect.name == "postgresql":
            db.execute(text("SELECT setval('outbox_seq', COALESCE((SELECT max(seq) FROM outbox), 0) + 1, false)"))


def verify_in_db(engine: Any, prepared: dict, reads: dict) -> tuple[list[str], dict]:
    """入れた後に DB から読み直し、件数・状態別・種別・board_ の上書きと、1 セルずつの照合（差 0）を確かめる。"""
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    from app.models import DaySetting, Event, Note

    problems: list[str] = []
    detail: dict = {}
    tz = codec.as_tz(reads.get("wallTz") or "Asia/Tokyo")

    def rows_of(db, model) -> list[dict]:
        cols = [c.name for c in model.__table__.columns]
        return [{c: getattr(r, c) for c in cols} for r in db.scalars(select(model))]

    with Session(engine) as db:
        db_events = rows_of(db, Event)
        expected = summarize_events([e["record"] for e in prepared["events"]])
        actual = summarize_events(db_events)
        for key in expected:
            if expected[key] != actual[key]:
                problems.append(f"events.{key}: シートと DB が違います（{_short(expected[key])} / {_short(actual[key])}）")
        for name, model, items, key_attr in (("daySettings", DaySetting, prepared["daySettings"], "date"),
                                             ("notes", Note, prepared["notes"], "month_key")):
            exp = summarize_plain([i["record"] for i in items], key_attr)
            act = summarize_plain(rows_of(db, model), key_attr)
            if exp != act:
                problems.append(f"{name}: シートと DB が違います（{_short(_brief(exp))} / {_short(_brief(act))}）")
        detail["dbSummary"] = {"events": _brief(actual)}
        post = {}
        for spec in codec.SPECS.values():
            if spec.tab not in reads["tabs"]:
                continue
            u, f = reads["tabs"][spec.tab]
            res = reconcile.compare_tab(spec, u, f, reconcile.db_rows_for(db, spec), tz)
            n = len(res["diffs"]) + len(res["idMismatch"]) + len(res["notInSheet"])
            post[spec.tab] = {"diffs": len(res["diffs"]), "idMismatch": len(res["idMismatch"]),
                              "notInSheet": len(res["notInSheet"]), "notInDb": len(res["notInDb"]),
                              "extraRows": len(res["extraRows"]), "compared": res["compared"],
                              "pendingRewrite": res["skipped"]}
            if n:
                problems.append(f"{spec.tab}: 移した直後の照合で差があります: {res['diffs'][:5]} {res['idMismatch'][:5]}")
        detail["postMigrationReconcile"] = post
    return problems, detail


def _short(v: Any) -> str:
    text = json.dumps(v, ensure_ascii=False, default=str)
    return text if len(text) < 400 else text[:400] + "…"


# ===== 実行 =====


def run(reads: dict, engine: Optional[Any], *, dry_run: bool, truncate: bool = False,
        expected_tz: str | None = None, app_env: str = "production", classify=None) -> dict:
    check_source_id(reads.get("spreadsheetId", ""))
    if expected_tz and reads["tz"] != expected_tz:
        raise MigrationStop(f"スプレッドシートの時間帯（{reads['tz'] or '空'}）が DB_SHEET_TIMEZONE（{expected_tz}）と違います")
    now = timeutil.now_utc()
    prepared = prepare(reads, now, classify)
    sheet_events = summarize_events([e["record"] for e in prepared["events"]])
    kinds = Counter(f"{k}:{v}" for e in prepared["events"] for k, v in (e["record"].get("cell_kinds") or {}).items()
                    if k in ("date", "start_time", "end_time", "board_updated_at", "gcal_imported_at", "gcal_updated",
                             "display_order", "is_all_day"))
    report = {
        "dryRun": dry_run,
        "appEnv": app_env,
        "sheetTimeZone": reads["tz"],
        "absentTabs": reads.get("absentTabs", []),
        "reconciliation": {
            "events": {**_brief(sheet_events), "typeCountsBeforeFix": prepared["typeBefore"]},
            "daySettings": {"count": len(prepared["daySettings"]), **{k: v for k, v in
                                                                       prepared["daySettingsInfo"].items()}},
            "notes": {"count": len(prepared["notes"]), **{k: v for k, v in prepared["notesInfo"].items()}},
            "masters": {k: len(v) for k, v in prepared["masters"].items()},
        },
        "fixes": prepared["fixes"],
        "rowsToRewriteTypeColumn": prepared["fixes"]["meetingToMeet"] + prepared["fixes"]["classified"],
        "eventsSkippedBlankIdRows": prepared["eventsInfo"]["blankKeyRows"],
        "eventsEmptyRows": prepared["eventsInfo"]["emptyRows"],
        "cellKinds": dict(sorted(kinds.items())),
        "eventsHeaderRow5": prepared["header"],
        "masterCheck": prepared["masterCheck"],
        "lastSync": prepared["lastSync"],
        "warnings": prepared["warnings"],
    }
    if not dry_run:
        if engine is None:
            raise MigrationStop("移行先の DB（--database-url か DATABASE_URL）が未設定です。")
        insert_all(engine, prepared, truncate=truncate)
        report["verifyProblems"], detail = verify_in_db(engine, prepared, reads)
        report.update(detail)
        if not report["verifyProblems"]:
            report["migrationCompletedAt"] = mark_completed(engine)
    return report


def mark_completed(engine: Any) -> str:
    """移行済みの印を書く（差 0 で終えたときだけ）。これで worker のカレンダー同期・行の反映・照合が動き出す。"""
    from sqlalchemy.orm import Session

    from app.services import write_gate

    with Session(engine) as db, db.begin():
        return write_gate.mark_migration_completed(db)


def _json_default(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


def _sheets_api(engine: Any, settings: Any) -> Any:
    from sqlalchemy.orm import Session

    from app.services.sheets_api import SheetsApi

    with Session(engine) as db:
        return SheetsApi.for_db(db, settings)


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tools.migrate_from_sheets",
                                     description="本番スプレッドシート → DB の移行（シートは読むだけ）")
    parser.add_argument("--source", choices=["sheets", "snapshot"], required=True)
    parser.add_argument("--spreadsheet-id", default=PROD_SPREADSHEET_ID_FIXED)
    parser.add_argument("--snapshot-in", help="--source snapshot のとき読む JSON（--snapshot-out で保存したもの）")
    parser.add_argument("--database-url", default=os.environ.get("DATABASE_URL", ""))
    parser.add_argument("--dry-run", action="store_true", help="確かめと照合の報告だけ。DB に書かない")
    parser.add_argument("--truncate", action="store_true", help="移行先の表と idempotency_keys・job_runs を空にしてから入れる")
    parser.add_argument("--report-out", help="報告の JSON の書き出し先")
    parser.add_argument("--snapshot-out", help="読んだシートの値（UNFORMATTED・FORMATTED）の JSON の書き出し先")
    args = parser.parse_args(argv)
    try:
        from app.config import get_settings
        from app.db import make_engine

        settings = get_settings()
        engine = make_engine(args.database_url) if args.database_url else None
        if args.source == "sheets":
            check_source_id(args.spreadsheet_id, settings.prod_spreadsheet_id)  # トークンを取る前に止める
            if engine is None:
                raise MigrationStop("DB（--database-url か DATABASE_URL）が未設定です（委任トークンを DB から読むので "
                                    "--dry-run でも要ります）。")
            reads = read_sheets(_sheets_api(engine, settings), args.spreadsheet_id)
        else:
            if not args.snapshot_in:
                raise MigrationStop("--source snapshot には --snapshot-in が要ります")
            reads = json.loads(Path(args.snapshot_in).read_text(encoding="utf-8"))
        if args.snapshot_out:
            Path(args.snapshot_out).write_text(json.dumps(reads, ensure_ascii=False, default=_json_default),
                                               encoding="utf-8")
        reads["wallTz"] = settings.sheet_wall_timezone
        report = run(reads, None if args.dry_run else engine, dry_run=args.dry_run, truncate=args.truncate,
                     expected_tz=settings.db_sheet_timezone, app_env=settings.app_env)
    except (MigrationStop, SheetsError) as error:
        print(f"止めました: {error}", file=sys.stderr)
        return 2
    except Exception as error:  # noqa: BLE001 - 委任が無いなど
        print(f"止めました: {type(error).__name__}: {error}", file=sys.stderr)
        return 2
    text = json.dumps(report, ensure_ascii=False, indent=1, default=_json_default)
    if args.report_out:
        Path(args.report_out).write_text(text, encoding="utf-8")
    print(text)
    return 1 if report.get("verifyProblems") else 0


if __name__ == "__main__":
    sys.exit(main())
