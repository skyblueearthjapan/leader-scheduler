"""画面の RPC の登録（担当 C。仕様書 4 章）。土台（F）の段階では、呼べる形の最小の中身だけを置く。

- getBootstrap: user・settings・masters・range・syncStatus は土台の値で返す。events・notes・daySettings は空（C が作る）。
- 書く関数（saveBoardOverride・upsertNote・setDaySetting）: 権限だけ確かめ、保存はまだしない
  （{ok:false, error:'NOT_READY'}。成功のふりをしない）。
- manualSyncNow・resetAndResync: calendar_sync.sync_once を呼ぶ（土台では 0 件）。
- listArchive: {ok:true, events:[]}。
- diagnoseGcalSync: 設定の確かめだけ（カレンダーへの接続の確かめは C が足す）。
C はこのファイルを書き換えてよい（関数名・引数・戻り値の形は仕様書 4 章のとおり）。
"""
from __future__ import annotations

import re

from app import masters, timeutil
from app.constants import KEY_GCAL_CALENDAR_ID, KEY_GCAL_LAST_SYNC_AT, KEY_GCAL_SYNC_ENABLED
from app.rpc import RpcContext, RpcError
from app.services import calendar_sync

NOT_READY = "NOT_READY"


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


def getBootstrap(ctx: RpcContext):
    settings = settings_for(ctx)
    return {
        "ok": True,
        "user": {"email": ctx.user.email, "role": ctx.role},
        "settings": settings,
        "masters": masters.get_masters(ctx.db),
        "range": editable_range(settings),
        "events": [],
        "notes": {},
        "daySettings": {},
        "syncStatus": masters.sync_status(ctx.db),
    }


def _require_editor(ctx: RpcContext) -> None:
    if not ctx.can_edit:
        raise RpcError("FORBIDDEN")


def saveBoardOverride(ctx: RpcContext, payload=None):
    _require_editor(ctx)
    return {"ok": False, "error": NOT_READY}


def upsertNote(ctx: RpcContext, monthKey=None, text=None):
    _require_editor(ctx)
    return {"ok": False, "error": NOT_READY}


def setDaySetting(ctx: RpcContext, dateISO=None, type=None, memo=None):  # noqa: A002 - GAS と同じ引数名
    _require_editor(ctx)
    return {"ok": False, "error": NOT_READY}


def manualSyncNow(ctx: RpcContext):
    return calendar_sync.sync_once(ctx.db, reason="manual")


def listArchive(ctx: RpcContext, monthKey=None):
    if not isinstance(monthKey, str) or not re.fullmatch(r"\d{4}-\d{2}", monthKey):
        raise RpcError("INVALID_MONTH")
    return {"ok": True, "events": []}


def resetAndResync(ctx: RpcContext):
    result = calendar_sync.sync_once(ctx.db, reason="reset")
    return {"ok": True, "cleared": 0, "synced": int(result.get("created", 0)) + int(result.get("updated", 0))}


def diagnoseGcalSync(ctx: RpcContext):
    calendar_id = masters.setting_value(ctx.db, KEY_GCAL_CALENDAR_ID)
    enabled = masters.setting_value(ctx.db, KEY_GCAL_SYNC_ENABLED)
    issues = []
    if (enabled or "") not in ("TRUE", "true"):
        issues.append("同期が無効です（gcal_sync_enabledをTRUEに設定）")
    if not calendar_id:
        issues.append("カレンダーIDが未設定です（gcal_calendar_idを設定）")
    return {
        "settings": {"calendarId": calendar_id, "enabled": enabled,
                     "lastSyncAt": masters.sync_status(ctx.db)["lastSyncAt"]
                     or masters.setting_value(ctx.db, KEY_GCAL_LAST_SYNC_AT)},
        "issues": issues,
        "ok": not issues,
    }


def register_all(register) -> None:
    register("getBootstrap", getBootstrap)
    register("saveBoardOverride", saveBoardOverride, write=True, target_arg="first.gcal_event_id")
    register("upsertNote", upsertNote, write=True, target_arg="first")
    register("setDaySetting", setDaySetting, write=True, target_arg="first")
    register("manualSyncNow", manualSyncNow, write=True)
    register("listArchive", listArchive)
    register("resetAndResync", resetAndResync, write=True, admin=True)
    register("diagnoseGcalSync", diagnoseGcalSync, admin=True)
