"""マスタ（01_Settings・02_Users をシートから取り込んだ表）を読む小道具。F の土台。C・D が使う。

表を埋めるのは D の master_sync（シートが正）。ここは GAS の読み方（getSettings_・getGcalSyncSettings_・getMasters_）を
そのまま写して、DB の表から同じ値を返す。
"""
from __future__ import annotations

import math

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.constants import (
    KEY_GCAL_CALENDAR_ID,
    KEY_GCAL_LAST_SYNC_AT,
    KEY_GCAL_SYNC_ENABLED,
    SETTINGS_EDITABLE_MONTHS_ROW,
)
from app.models import EventStatus, EventType, SheetSetting, SyncState

DEFAULT_TYPE_COLOR = "#374151"


def is_true(text: str | None) -> bool:
    """GAS の isTrue_（v === true || String(v).toUpperCase() === 'TRUE'）。DB には JS の String() で入っている。"""
    return (text or "").upper() == "TRUE"


def js_number(text: str | None) -> float:
    """JS の Number(文字)（空・空白は 0、読めなければ NaN）。"""
    t = (text or "").strip()
    if t == "":
        return 0.0
    try:
        return float(t)
    except ValueError:
        return math.nan


def setting_value(db: Session, key: str) -> str | None:
    """01_Settings の A2:B のキーの値（同じキーが 2 行あれば下の行。無ければ None）。"""
    rows = db.scalars(select(SheetSetting).where(SheetSetting.key == key)
                      .order_by(SheetSetting.sheet_row.desc()).limit(1)).all()
    return rows[0].value if rows else None


def setting_at_row(db: Session, row: int) -> str:
    """01_Settings の B 列の row 行目の値（無ければ ''）。"""
    found = db.get(SheetSetting, int(row))
    return found.value if found else ""


def editable_months(db: Session) -> int:
    """B6（編集できる月数）。GAS: Number(B6 || 2)。0・空・読めない値は 2。"""
    n = js_number(setting_at_row(db, SETTINGS_EDITABLE_MONTHS_ROW))
    if math.isnan(n) or n == 0:
        return 2
    return int(n)


def get_masters(db: Session) -> dict:
    """GAS の getMasters_ と同じ {types:[{code,label,color,sort}], statuses:[{code,label,sort}]}（sort の昇順）。"""
    types = []
    for r in db.scalars(select(EventType).order_by(EventType.sheet_row)):
        if not (r.code or "").strip() or not is_true(r.enabled_text):
            continue
        types.append({
            "code": r.code.strip(),
            "label": (r.label or r.code).strip(),
            "color": (r.color or DEFAULT_TYPE_COLOR).strip(),
            "sort": _sort_number(r.sort_text),
        })
    statuses = []
    for r in db.scalars(select(EventStatus).order_by(EventStatus.sheet_row)):
        if not (r.code or "").strip() or not is_true(r.enabled_text):
            continue
        statuses.append({"code": r.code.strip(), "label": (r.label or r.code).strip(), "sort": _sort_number(r.sort_text)})
    types.sort(key=lambda t: t["sort"])  # 安定な並べ替え（JS の Array.prototype.sort も安定）
    statuses.sort(key=lambda t: t["sort"])
    return {"types": types, "statuses": statuses}


def _sort_number(text: str | None) -> int | float:
    """GAS: Number(r[3] || 999)。空なら 999。"""
    if (text or "") == "":
        return 999
    n = js_number(text)
    if math.isnan(n) or n == 0:
        return 999
    return int(n) if n.is_integer() else n


def sync_status(db: Session) -> dict:
    """getBootstrap の syncStatus（GAS と同じ {enabled, lastSyncAt, calendarId}）。

    lastSyncAt は VPS の同期が sync_state に書いた値（JS の toISOString の形）。無ければ 01_Settings の値、それも無ければ None。
    """
    enabled_raw = setting_value(db, KEY_GCAL_SYNC_ENABLED)
    last = db.get(SyncState, KEY_GCAL_LAST_SYNC_AT)
    last_value = (last.value if last and last.value else None) or (setting_value(db, KEY_GCAL_LAST_SYNC_AT) or None)
    return {
        "enabled": (enabled_raw or "") in ("TRUE", "true"),
        "lastSyncAt": last_value,
        "calendarId": setting_value(db, KEY_GCAL_CALENDAR_ID) or None,
    }
