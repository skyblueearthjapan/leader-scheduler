"""画面の RPC（担当 C。仕様書 4 章）。GAS の Code.gs の同じ名前の関数を写す。

戻り値・エラーの文は GAS と同じ。業務エラーは RpcError（rpc.py が 200 {ok:false, error} にして書き込みを戻す）。
commit しない（rpc.py が冪等キー・監査と一緒に確定する）。書いた行は sheet_queue で積む（シートへは row_sync が書く）。

GAS と変えたところ（仕様書・01-decisions.md の決定による）:
- getBootstrap の events に end_date を足し、複数日の予定は範囲に重なれば出す（癖 4）。
- setDaySetting の解除は行を消さず、種別・メモ・更新日時・更新者を空にする（仕様書 7-2）。
- listArchive は月の予定を読むだけで返す（癖 5。削除済みも is_deleted 付きで）。
- resetAndResync は events を消さず、カレンダーの値（gcal_ 列）だけを取り直す（board_ 列の書き足しを残す）。
- 日付として読めない日付（setDaySetting の dateISO・日付の無い予定）は OUT_OF_EDITABLE_RANGE で止める
  （GAS は Invalid Date の比べ方で通してしまい、壊れた行を足していた）。
- saveBoardOverride: board_title・board_location がカレンダーの値（gcal_title・gcal_location）と同じなら空で保存する
  （空＝カレンダーの値を使う。癖 12）。pin は送られたときだけ変える（画面は送らない）。
- getBootstrap に、ログインし直した後の送り直しの確かめ用の更新日時を足す（events の board_updated_at、
  notesUpdatedAt・daySettingsUpdatedAt）。
- upsertNote・setDaySetting は、同じ月・日を 2 人が同時に保存しても主キーが重ならない（INSERT … ON CONFLICT DO NOTHING
  の後に行ロックで読み直す）。
- manualSyncNow: 移行の前は {ok:false, error:'NOT_MIGRATED'}。失敗の詳細は editor 未満には SYNC_FAILED だけを返す。
"""
from __future__ import annotations

import math
import re
from datetime import date
from typing import Any

from sqlalchemy import and_, func, or_, select

from app import masters, sheet_queue, timeutil
from app.constants import ERR_NOT_MIGRATED, KEY_GCAL_CALENDAR_ID, KEY_GCAL_LAST_SYNC_AT, KEY_GCAL_SYNC_ENABLED
from app.models import DaySetting, Event, Note, SheetSetting
from app.rpc import RpcContext, RpcError
from app.services import calendar_sync, write_gate

ERR_FORBIDDEN = "FORBIDDEN"
ERR_OUT_OF_RANGE = "OUT_OF_EDITABLE_RANGE: 当月＋翌月のみ編集可能です"
ERR_INVALID_MONTH = "INVALID_MONTH"
ERR_SYNC_FAILED = "SYNC_FAILED"
# manualSyncNow で editor 未満にもそのまま返す誤り（ほかの誤りの詳細は SYNC_FAILED にまとめる）
PUBLIC_SYNC_ERRORS = frozenset({"SYNC_DISABLED", "CALENDAR_ID_NOT_SET", "LOCK_TIMEOUT", ERR_NOT_MIGRATED})
_MONTH_RE = re.compile(r"\d{4}-\d{2}")


# ===== 小道具 =====


def _js_truthy(value: Any) -> bool:
    if value is None or value is False:
        return False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value != 0 and not (isinstance(value, float) and math.isnan(value))
    if isinstance(value, str):
        return value != ""
    return True


def _js_string(value: Any) -> str:
    """JS の String(value)（null・undefined は '' にする＝シートの空のセル）。"""
    if value is None:
        return ""
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _or_empty(value: Any) -> str:
    """GAS の String(value || '')。"""
    return _js_string(value) if _js_truthy(value) else ""


def _is_true(value: Any) -> bool:
    """GAS の isTrue_。"""
    return value is True or _js_string(value).upper() == "TRUE"


def _require_editor(ctx: RpcContext) -> None:
    if not ctx.can_edit:
        raise RpcError(ERR_FORBIDDEN)


def _iso(value) -> str:
    return timeutil.iso_utc_z(value) if value is not None else ""


def _insert_ignore(db, model, values: dict, key_column: str) -> None:
    """INSERT … ON CONFLICT DO NOTHING（同じ主キーを同時に入れても 500 にしない）。"""
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    db.execute(insert(model).values(**values).on_conflict_do_nothing(index_elements=[key_column]))


def _locked_row(db, model, key_attr: str, key):
    """行ロックを取って DB の今の値で読み直す（無ければ None）。"""
    return db.execute(select(model).where(getattr(model, key_attr) == key).with_for_update()
                      .execution_options(populate_existing=True)).scalar_one_or_none()


def _upsert_locked(db, model, key_attr: str, key, defaults: dict):
    """無ければ足し（重なれば何もしない）、行ロックを取って読み直した行を返す。"""
    db.flush()
    _insert_ignore(db, model, {key_attr: key, **defaults}, key_attr)
    return _locked_row(db, model, key_attr, key)


# ===== 設定・範囲 =====


def settings_for(ctx: RpcContext) -> dict:
    """GAS の getSettings_ と同じ {tz, baseMonth, editableMonths}。基準月は常に今月（Asia/Tokyo）。"""
    return {"tz": "Asia/Tokyo", "baseMonth": timeutil.base_month(ctx.now),
            "editableMonths": masters.editable_months(ctx.db)}


def editable_range(settings: dict) -> dict:
    """GAS の getEditableRange_: 基準月の 1 日 〜 (基準月 + 編集できる月数 − 1) の末日。"""
    base = settings["baseMonth"]
    last = timeutil.add_months(base, int(settings["editableMonths"]) - 1)
    return {"fromISO": timeutil.month_first_day(base).isoformat(),
            "toISO": timeutil.month_last_day(last).isoformat()}


def _parse_iso_date(value: Any) -> date | None:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def assert_can_edit_date(settings: dict, day: date | None) -> None:
    """GAS の assertCanEditDate_（編集できる範囲の外は OUT_OF_EDITABLE_RANGE）。"""
    r = editable_range(settings)
    if day is None or not (date.fromisoformat(r["fromISO"]) <= day <= date.fromisoformat(r["toISO"])):
        raise RpcError(ERR_OUT_OF_RANGE)


# ===== 予定の形（GAS の listBoardEvents_） =====


def _memo(board_memo: str, description: str) -> str:
    if board_memo and description:
        return board_memo + "\n――――\n" + description
    return board_memo or description


def _event_view(row: Event) -> dict:
    board_title = (row.board_title or "").strip()
    board_location = (row.board_location or "").strip()
    board_memo = (row.board_memo or "").strip()
    gcal_title = (row.gcal_title or "").strip()
    gcal_location = (row.gcal_location or "").strip()
    gcal_description = (row.gcal_description or "").strip()
    end_date = row.end_date if row.end_date and row.end_date >= row.date else row.date
    return {
        "gcal_event_id": row.gcal_event_id,
        "event_id": row.gcal_event_id,
        "date": row.date.isoformat(),
        "end_date": end_date.isoformat(),
        "start_time": row.start_time or "",
        "end_time": row.end_time or "",
        "is_all_day": bool(row.is_all_day),
        "title": board_title or gcal_title,
        "location": board_location or gcal_location,
        "memo": _memo(board_memo, gcal_description),
        "gcal_title": gcal_title,
        "gcal_location": gcal_location,
        "gcal_description": gcal_description,
        "board_title": board_title,
        "board_location": board_location,
        "board_memo": board_memo,
        "type": (row.type or "").strip(),
        "display_order": int(row.display_order or 0),  # GAS: Number(r[15] || 0)（空は 0）
        "pin": bool(row.pin),
        "gcal_status": (row.gcal_status or "").strip(),
        "_row": row.sheet_row,
        # ログインし直した後の送り直しの確かめ用（VPS で足した。空は ''）
        "board_updated_at": _iso(row.board_updated_at),
    }


def _sort_key(view: dict, row: Event) -> tuple:
    """date → pin（true が先）→ 終日が先 → display_order → start_time（空は '99:99'）。同じならシートの行の順。"""
    return (view["date"], 0 if view["pin"] else 1, 0 if view["is_all_day"] else 1, view["display_order"],
            view["start_time"] or "99:99",
            row.sheet_row if row.sheet_row is not None else math.inf, row.gcal_event_id)


def _events_overlapping(db, first: date, last: date, *, include_deleted: bool) -> list[tuple[dict, Event]]:
    """first〜last に重なる予定（開始日 <= last かつ 最終日 >= first）。並びは GAS と同じ。"""
    conditions = [
        Event.date.is_not(None),
        Event.date <= last,
        or_(and_(Event.end_date.is_not(None), Event.end_date >= first), Event.date >= first),
    ]
    if not include_deleted:
        conditions.append(Event.gcal_is_deleted.is_(False))
    out = []
    for row in db.scalars(select(Event).where(*conditions)):
        if not row.gcal_event_id:
            continue
        out.append((_event_view(row), row))
    out.sort(key=lambda pair: _sort_key(*pair))
    return out


def list_board_events(db, from_iso: str, to_iso: str) -> list[dict]:
    """GAS の listBoardEvents_（削除済みは出さない。hidden では除かない＝GAS と同じ全件表示）。"""
    pairs = _events_overlapping(db, date.fromisoformat(from_iso), date.fromisoformat(to_iso), include_deleted=False)
    return [view for view, _ in pairs]


# ===== getBootstrap =====


def _notes_rows(db, from_month: str, to_month: str) -> list[Note]:
    out = []
    for row in db.scalars(select(Note).order_by(Note.sheet_row.is_(None), Note.sheet_row, Note.month_key)):
        key = (row.month_key or "").strip()
        if key and from_month <= key <= to_month:
            out.append(row)
    return out


def _notes_map(db, from_month: str, to_month: str) -> dict:
    return {row.month_key.strip(): row.note or "" for row in _notes_rows(db, from_month, to_month)}


def _day_settings_rows(db) -> list[DaySetting]:
    """GAS の getDaySettingsMap_（範囲で絞らず、種別が空でない行をすべて）。"""
    return [row for row in db.scalars(select(DaySetting).order_by(DaySetting.date)) if (row.type or "").strip()]


def _day_settings_map(db) -> dict:
    return {row.date.isoformat(): row.type.strip() for row in _day_settings_rows(db)}


def getBootstrap(ctx: RpcContext):
    settings = settings_for(ctx)
    rng = editable_range(settings)
    base = settings["baseMonth"]
    return {
        "ok": True,
        "user": {"email": ctx.user.email, "role": ctx.role},
        "settings": settings,
        "masters": masters.get_masters(ctx.db),
        "range": rng,
        "events": list_board_events(ctx.db, rng["fromISO"], rng["toISO"]),
        "notes": _notes_map(ctx.db, base, timeutil.add_months(base, 1)),
        "daySettings": _day_settings_map(ctx.db),
        "syncStatus": masters.sync_status(ctx.db),
        # ログインし直した後の送り直しの確かめ用（VPS で足した）
        "notesUpdatedAt": {row.month_key.strip(): _iso(row.updated_at)
                           for row in _notes_rows(ctx.db, base, timeutil.add_months(base, 1))},
        "daySettingsUpdatedAt": {row.date.isoformat(): _iso(row.updated_at) for row in _day_settings_rows(ctx.db)},
    }


# ===== saveBoardOverride =====


def _display_order(value: Any) -> int | None:
    """P 列（整数／空）。'' と null は空、数でない値も空にする。"""
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return int(number)


def saveBoardOverride(ctx: RpcContext, payload=None):
    _require_editor(ctx)
    if not isinstance(payload, dict) or not _js_truthy(payload.get("gcal_event_id")):
        raise RpcError("INVALID: gcal_event_id が必要です")
    gid = _js_string(payload["gcal_event_id"]).strip()
    row = ctx.db.get(Event, gid)
    if row is None:
        if not ctx.db.scalar(select(func.count()).select_from(Event)):
            raise RpcError("NOT_FOUND: Eventsが空です")
        raise RpcError("NOT_FOUND: 対象イベントがありません")
    assert_can_edit_date(settings_for(ctx), row.date)

    # board_ 列だけ（L〜Q と S・T）。送られた項目だけを書く（GAS の !== undefined）。hidden は使わない（GAS と同じ）
    # 件名・場所がカレンダーの値と同じなら空で保存する（空＝カレンダーの値を使う。後でカレンダーを直したら追う。癖 12）
    if "board_title" in payload:
        title = _js_string(payload["board_title"])
        row.board_title = "" if title.strip() == (row.gcal_title or "").strip() else title
    if "board_location" in payload:
        location = _js_string(payload["board_location"])
        row.board_location = "" if location.strip() == (row.gcal_location or "").strip() else location
    if "board_memo" in payload:
        row.board_memo = _js_string(payload["board_memo"])
    if "type" in payload:
        row.type = _js_string(payload["type"])
    if "display_order" in payload:
        row.display_order = _display_order(payload["display_order"])
    if "pin" in payload:
        row.pin = _is_true(payload["pin"])
    row.board_updated_at = ctx.now
    row.board_updated_at_text = ""
    row.board_updated_by = ctx.user.email
    row.updated_at = ctx.now
    ctx.db.flush()
    sheet_queue.enqueue_event_row(ctx.db, gid)
    return {"ok": True, "gcal_event_id": gid}


# ===== upsertNote =====


def upsertNote(ctx: RpcContext, monthKey=None, text=None):
    _require_editor(ctx)
    if not isinstance(monthKey, str) or not _MONTH_RE.fullmatch(monthKey):
        raise RpcError(ERR_INVALID_MONTH)
    base = timeutil.base_month(ctx.now)
    if monthKey not in (base, timeutil.add_months(base, 1)):
        raise RpcError("OUT_OF_EDITABLE_RANGE")
    row = _upsert_locked(ctx.db, Note, "month_key", monthKey, {"cell_kinds": {}})
    row.note = _or_empty(text)
    row.updated_at = ctx.now
    row.updated_at_text = ""
    row.updated_by = ctx.user.email
    ctx.db.flush()
    sheet_queue.enqueue_note_row(ctx.db, monthKey)
    return {"ok": True}


# ===== setDaySetting =====


def setDaySetting(ctx: RpcContext, dateISO=None, type=None, memo=None):  # noqa: A002 - GAS と同じ引数名
    _require_editor(ctx)
    day = _parse_iso_date(dateISO)
    assert_can_edit_date(settings_for(ctx), day)
    removing = type is None or type == ""
    if removing:
        row = _locked_row(ctx.db, DaySetting, "date", day)
    else:
        row = _upsert_locked(ctx.db, DaySetting, "date", day, {"cell_kinds": {}})
    exists = row is not None and bool((row.type or "").strip())

    if removing:
        # 解除: GAS は行を消す。VPS は行を残して B〜E を空にする（仕様書 7-2）
        if exists:
            row.type = ""
            row.memo = ""
            row.updated_at = None
            row.updated_at_text = ""
            row.updated_by = ""
            ctx.db.flush()
            sheet_queue.enqueue_day_setting_row(ctx.db, day)
        return {"ok": True, "action": "removed"}

    row.type = _js_string(type)
    row.memo = _or_empty(memo)
    row.updated_at = ctx.now
    row.updated_at_text = ""
    row.updated_by = ctx.user.email
    ctx.db.flush()
    sheet_queue.enqueue_day_setting_row(ctx.db, day)
    # 解除して空になった行に入れ直すのは、GAS では行を足す（created）のと同じ
    return {"ok": True, "action": "updated" if exists else "created"}


# ===== 同期 =====


def manualSyncNow(ctx: RpcContext):
    """誰でも押せる（読むだけ）。鍵を待たない・読み直しは少なめ（calendar_sync の manual）。

    失敗の詳細（Calendar API の文など）は editor・admin にだけ返し、ほかの人には SYNC_FAILED だけを返す。
    """
    result = dict(calendar_sync.sync_once(ctx.db, reason="manual"))
    if ctx.can_edit:
        return result
    result.pop("refetchError", None)
    if result.get("ok") is False and result.get("error") not in PUBLIC_SYNC_ERRORS:
        return {"ok": False, "error": ERR_SYNC_FAILED}
    return result


def resetAndResync(ctx: RpcContext):
    """管理者だけ。events を消さず、範囲の予定のカレンダーの値（gcal_ 列）を updated に関係なく取り直す。"""
    result = calendar_sync.sync_once(ctx.db, reason="reset")
    synced = int(result.get("created", 0)) + int(result.get("updated", 0))
    if result.get("ok") is False:
        return {"ok": False, "error": result.get("error", ""), "cleared": 0, "synced": 0}
    return {"ok": True, "cleared": 0, "synced": synced}


# ===== listArchive =====


def listArchive(ctx: RpcContext, monthKey=None):
    """月の予定を読むだけで返す（癖 5）。削除済みも is_deleted を付けて返す。並びは getBootstrap と同じ。"""
    if not isinstance(monthKey, str) or not _MONTH_RE.fullmatch(monthKey) or not 1 <= int(monthKey[5:]) <= 12:
        raise RpcError(ERR_INVALID_MONTH)
    pairs = _events_overlapping(ctx.db, timeutil.month_first_day(monthKey), timeutil.month_last_day(monthKey),
                                include_deleted=True)
    events = []
    for view, row in pairs:
        events.append({
            "date": view["date"], "end_date": view["end_date"], "start_time": view["start_time"],
            "end_time": view["end_time"], "is_all_day": view["is_all_day"], "type": view["type"],
            "title": view["title"], "location": view["location"], "memo": view["memo"],
            "is_deleted": bool(row.gcal_is_deleted),
        })
    return {"ok": True, "events": events}


# ===== diagnoseGcalSync =====


def _raw_setting(db, key: str) -> Any:
    """GAS が返していた生の値に近い形（真偽のセルは真偽）。"""
    row = db.scalars(select(SheetSetting).where(SheetSetting.key == key)
                     .order_by(SheetSetting.sheet_row.desc()).limit(1)).first()
    if row is None:
        return None
    if row.value_kind == "bool":
        return row.value.upper() == "TRUE"
    return row.value if row.value != "" else None


def diagnoseGcalSync(ctx: RpcContext):
    calendar_id = masters.setting_value(ctx.db, KEY_GCAL_CALENDAR_ID)
    enabled = _raw_setting(ctx.db, KEY_GCAL_SYNC_ENABLED)
    result: dict[str, Any] = {
        "settings": {"calendarId": calendar_id, "enabled": enabled,
                     "lastSyncAt": masters.sync_status(ctx.db)["lastSyncAt"]
                     or masters.setting_value(ctx.db, KEY_GCAL_LAST_SYNC_AT)},
        "issues": [],
    }
    if enabled is not True and (masters.setting_value(ctx.db, KEY_GCAL_SYNC_ENABLED) or "") not in ("TRUE", "true"):
        result["issues"].append("同期が無効です（gcal_sync_enabledをTRUEに設定）")
    if not calendar_id:
        result["issues"].append("カレンダーIDが未設定です（gcal_calendar_idを設定）")
    else:
        base = timeutil.base_month(ctx.now)
        time_min = timeutil.jst_midnight(timeutil.month_first_day(base))
        time_max = timeutil.jst_midnight(timeutil.month_last_day(base))  # GAS: new Date(y, m, 0)
        try:
            calendar_sync.api_factory(ctx.db).probe(calendar_id, time_min=time_min, time_max=time_max)
            result["calendarAccess"] = True
        except Exception as exc:  # noqa: BLE001 - 診断なので理由をそのまま見せる
            result["calendarAccess"] = False
            result["issues"].append("カレンダーにアクセスできません: " + (str(exc) or type(exc).__name__))
    # VPS で足した内訳（管理者の確かめ用）
    result["lastResult"] = calendar_sync.last_result(ctx.db)
    result["sheetWriteGate"] = write_gate.status(ctx.db, ctx.settings, ctx.now)
    result["pendingRows"] = sheet_queue.pending_count(ctx.db)
    result["ok"] = len(result["issues"]) == 0
    return result


def register_all(register) -> None:
    register("getBootstrap", getBootstrap)
    register("saveBoardOverride", saveBoardOverride, write=True, target_arg="first.gcal_event_id")
    register("upsertNote", upsertNote, write=True, target_arg="first")
    register("setDaySetting", setDaySetting, write=True, target_arg="first")
    register("manualSyncNow", manualSyncNow, write=True)
    register("listArchive", listArchive)
    register("resetAndResync", resetAndResync, write=True, admin=True)
    register("diagnoseGcalSync", diagnoseGcalSync, admin=True)

