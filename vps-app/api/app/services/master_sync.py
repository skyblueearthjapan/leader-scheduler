"""01_Settings・02_Users の取り込み（シート → DB。担当 D。仕様書 7-3。シートが正＝決定 D4）。

sync_masters(db) は、この環境のスプレッドシート（staging はコピー）の次を読み、DB の表を丸ごと置き換える。
  - 01_Settings の A2:B（最終行まで）→ sheet_settings（key は A を trim、value は B を JS の String() の形）
  - 01_Settings の 13 行目〜（A code・B label・C color・D sort・E enabled）→ event_types（A が空の行は入れない）
  - 01_Settings の 25 行目〜（A〜D）→ event_statuses
  - 02_Users の 6 行目〜（A メール・B 権限・C 有効）→ sheet_users（メールが空の行は入れない）
GAS の readMaster_ と同じく「開始の行から最終行まで」を読む（状態マスタや gcal_ のキーの行も種別の表に入るが、
E（有効）が空なので masters.get_masters が落とす）。

- 01_Settings が読めて行があるときだけ置き換え、sync_state の sheet_settings_read_at を今にする（write_gate が使う）。
  読めない・空なら置き換えない（read_at も進めない＝シートへの書き込みの関所はやがて閉じる）。
- 02_Users が空（6 行目より下に行が無い）なら、利用者の表は置き換えない（warnings に出す）。
- VPS はこのタブに書かない（安全装置も許さない）。commit は呼び出し側。

癖 10 の道具: missing_type_rows(...) は種別マスタに TRAVEL（出張）・HOLIDAY（休み）が無ければ、足す行の案（行番号・値）を
返す。書かない（シートが正。足すのは切り替えの手順で人か GAS。tools/cutover_sheet_fixes.py が案を表示する）。
"""
from __future__ import annotations

import logging
import math
from collections.abc import Callable
from datetime import datetime
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app import timeutil
from app.constants import (
    SETTINGS_KV_START_ROW,
    SETTINGS_STATUSES_START_ROW,
    SETTINGS_TYPES_START_ROW,
    STATE_SHEET_SETTINGS_READ_AT,
    TAB_SETTINGS,
    TAB_USERS,
    USERS_DATA_START_ROW,
)
from app.models import EventStatus, EventType, SheetSetting, SheetUser, SyncState
from app.services.sheets_api import SheetsApi, SheetsError, a1

log = logging.getLogger(__name__)

SETTINGS_RANGE = a1(TAB_SETTINGS, "A1:E")
USERS_RANGE = a1(TAB_USERS, "A1:C")

# 癖 10: 自動分類が付けるのにマスタに無いことがある種別（コード, 名前）。色は既存と重ならない落ち着いた色の候補から
REQUIRED_TYPE_CODES: tuple[tuple[str, str], ...] = (("TRAVEL", "出張"), ("HOLIDAY", "休み"))
TYPE_COLOR_CANDIDATES: dict[str, tuple[str, ...]] = {
    "TRAVEL": ("#0F766E", "#047857", "#155E75", "#3F6212"),
    "HOLIDAY": ("#9F1239", "#9A3412", "#6D28D9", "#7C2D12"),
}


def _default_api(db: Session, app_settings: Any) -> SheetsApi:
    return SheetsApi.for_db(db, app_settings)


# 試験で差し替える
api_factory: Callable[[Session, Any], SheetsApi] = _default_api


# ===== セルの値 → 文字 =====


def js_string(value: Any) -> str:
    """JS の String()（真偽は 'true'/'false'、整数の数は小数点なし、空は ''）。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        if math.isfinite(value) and value == int(value) and abs(value) < 1e21:
            return str(int(value))
        return repr(value)
    return str(value)


def value_kind(value: Any, formatted: Any) -> str:
    if value is None or value == "":
        return "empty"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        if isinstance(formatted, str) and formatted and _looks_like_date(formatted):
            return "date"
        return "number"
    return "string"


def _looks_like_date(text: str) -> bool:
    t = text.strip()
    return len(t) >= 6 and any(sep in t for sep in ("/", "-", "年")) and t[:1].isdigit() and not t.replace(
        "-", "").replace(".", "").isdigit()


def cell_text(value: Any, formatted: Any) -> str:
    """DB に入れる文字。日付のセルは表示の文字（JS の String(Date) の長い形にはしない）、ほかは JS の String()。"""
    if value_kind(value, formatted) == "date":
        return str(formatted)
    return js_string(value)


def _cell(row: list, i: int) -> Any:
    return row[i] if i < len(row) else ""


def _grid_row(grid: list, r: int) -> list:
    return grid[r - 1] if 0 < r <= len(grid) else []


# ===== 読んだ値 → 表の行 =====


def parse_settings(unformatted: list, formatted: list) -> list[dict]:
    """01_Settings の A2:B → sheet_settings の行（A・B のどちらかに値がある行）。"""
    out = []
    for r in range(SETTINGS_KV_START_ROW, len(unformatted) + 1):
        u, f = _grid_row(unformatted, r), _grid_row(formatted, r)
        key_raw, value_raw = _cell(u, 0), _cell(u, 1)
        if (key_raw is None or key_raw == "") and (value_raw is None or value_raw == ""):
            continue
        out.append({"sheet_row": r, "key": js_string(key_raw).strip(), "value": cell_text(value_raw, _cell(f, 1)),
                    "value_kind": value_kind(value_raw, _cell(f, 1))})
    return out


def parse_types(unformatted: list, formatted: list) -> list[dict]:
    out = []
    for r in range(SETTINGS_TYPES_START_ROW, len(unformatted) + 1):
        u, f = _grid_row(unformatted, r), _grid_row(formatted, r)
        code = _cell(u, 0)
        if code is None or code == "":
            continue
        out.append({"sheet_row": r, "code": js_string(code), "label": cell_text(_cell(u, 1), _cell(f, 1)),
                    "color": js_string(_cell(u, 2)), "sort_text": js_string(_cell(u, 3)),
                    "enabled_text": js_string(_cell(u, 4))})
    return out


def parse_statuses(unformatted: list, formatted: list) -> list[dict]:
    out = []
    for r in range(SETTINGS_STATUSES_START_ROW, len(unformatted) + 1):
        u, f = _grid_row(unformatted, r), _grid_row(formatted, r)
        code = _cell(u, 0)
        if code is None or code == "":
            continue
        out.append({"sheet_row": r, "code": js_string(code), "label": cell_text(_cell(u, 1), _cell(f, 1)),
                    "sort_text": js_string(_cell(u, 2)), "enabled_text": js_string(_cell(u, 3))})
    return out


def parse_users(unformatted: list) -> list[dict]:
    out = []
    for r in range(USERS_DATA_START_ROW, len(unformatted) + 1):
        u = _grid_row(unformatted, r)
        email = js_string(_cell(u, 0)).strip().lower()
        if not email:
            continue
        out.append({"sheet_row": r, "email": email, "role": js_string(_cell(u, 1)),
                    "enabled_text": js_string(_cell(u, 2))})
    return out


def parse_all(settings_grid: tuple[list, list], users_grid: tuple[list, list]) -> dict:
    su, sf = settings_grid
    uu, _uf = users_grid
    return {"sheet_settings": parse_settings(su, sf), "event_types": parse_types(su, sf),
            "event_statuses": parse_statuses(su, sf), "sheet_users": parse_users(uu)}


# ===== DB の置き換え =====

_MODELS = {"sheet_settings": SheetSetting, "event_types": EventType, "event_statuses": EventStatus,
           "sheet_users": SheetUser}


def _current(db: Session, name: str) -> list[dict]:
    model = _MODELS[name]
    cols = [c.name for c in model.__table__.columns]
    return [{c: getattr(r, c) for c in cols} for r in db.scalars(select(model).order_by(model.sheet_row))]


def replace_table(db: Session, name: str, rows: list[dict]) -> bool:
    """表を丸ごと置き換える。変わったか。"""
    model = _MODELS[name]
    if _current(db, name) == sorted(rows, key=lambda r: r["sheet_row"]):
        return False
    db.execute(delete(model))
    db.add_all(model(**r) for r in rows)
    db.flush()
    return True


def mark_read(db: Session, now: datetime) -> None:
    state = db.get(SyncState, STATE_SHEET_SETTINGS_READ_AT)
    value = now.astimezone(timeutil.UTC).isoformat()
    if state is None:
        db.add(SyncState(key=STATE_SHEET_SETTINGS_READ_AT, value=value, updated_at=now))
    else:
        state.value, state.updated_at = value, now
    db.flush()


def apply(db: Session, parsed: dict, now: datetime) -> dict:
    """読んだ値を DB に入れる（01_Settings が空なら何もしない）。"""
    counts = {k: len(v) for k, v in parsed.items()}
    warnings: list[str] = []
    if not parsed["sheet_settings"]:
        return {"ok": False, "counts": counts, "changed": False,
                "error": "01_Settings が空です。表を置き換えません（シートへの書き込みの関所は進めません）"}
    changed = False
    for name in ("sheet_settings", "event_types", "event_statuses"):
        changed = replace_table(db, name, parsed[name]) or changed
    if parsed["sheet_users"]:
        changed = replace_table(db, "sheet_users", parsed["sheet_users"]) or changed
    else:
        warnings.append("02_Users に行がありません。利用者の表は置き換えません")
    mark_read(db, now)
    result = {"ok": True, "counts": counts, "changed": changed}
    if warnings:
        result["warnings"] = warnings
    return result


def read_sheets(api: SheetsApi, spreadsheet_id: str) -> tuple[tuple[list, list], tuple[list, list]]:
    u, f = api.read_both(spreadsheet_id, [SETTINGS_RANGE, USERS_RANGE])
    return (u[0], f[0]), (u[1], f[1])


def sync_masters(db: Session, *, api: SheetsApi | None = None, app_settings: Any = None) -> dict:
    """01_Settings・02_Users を読んで DB を置き換える。戻り値 {ok, counts, changed}（失敗は {ok:false, error}）。"""
    from app.config import get_settings

    settings = app_settings or get_settings()
    now = timeutil.now_utc()
    if not getattr(settings, "sheets_enabled", True):
        log.warning("master_sync: ステージングのシートがまだありません（STAGING_SPREADSHEET_ID が仮の値）。読みません")
        return {"ok": False, "counts": {}, "changed": False, "error": "STAGING_SHEET_NOT_SET"}
    try:
        api = api or api_factory(db, settings)
        settings_grid, users_grid = read_sheets(api, settings.db_spreadsheet_id)
    except SheetsError as error:
        log.warning("master_sync: 読めませんでした: %s", error)
        return {"ok": False, "counts": {}, "changed": False, "error": str(error)[:500]}
    except Exception as error:  # noqa: BLE001 - 委任が無いなど。read_at を進めない
        log.exception("master_sync failed")
        return {"ok": False, "counts": {}, "changed": False, "error": f"{type(error).__name__}: {error}"[:500]}
    return apply(db, parse_all(settings_grid, users_grid), now)


def run_scheduled(session_factory: Callable[[], Session]) -> dict:
    with session_factory() as db:
        result = sync_masters(db)
        db.commit()
    return result


def register_worker() -> None:
    from app import worker
    from app.config import get_settings

    worker.register_schedule("master_sync", task=run_scheduled,
                             every_minutes=get_settings().master_sync_minutes, run_at_startup=True)


# ===== 癖 10: 種別マスタに TRAVEL・HOLIDAY を足す案（書かない） =====


def missing_type_rows(types: list[dict], statuses_start_row: int = SETTINGS_STATUSES_START_ROW,
                      occupied_rows: set[int] | None = None) -> dict:
    """種別マスタ（parse_types の形）に無い TRAVEL・HOLIDAY を足す行の案。

    足す場所は 13 行目〜状態マスタの前（24 行目）の、A〜E がすべて空の行（occupied_rows は値のある行）。
    色は既存の色と重ならない候補の最初、並びは既存の最大＋1 から。戻り値 {missing, rows:[{row, values}], problems}。
    """
    def _code(r: dict) -> str:
        return str(r.get("code") or "").strip().upper()

    master_types = [r for r in types if r["sheet_row"] < statuses_start_row]
    present = {_code(r) for r in master_types}
    missing = [(c, label) for c, label in REQUIRED_TYPE_CODES if c not in present]
    used_colors = {str(r.get("color") or "").strip().upper() for r in master_types}
    sorts = []
    for r in master_types:
        try:
            sorts.append(int(float(str(r.get("sort_text") or "").strip())))
        except ValueError:
            continue
    next_sort = (max(sorts) if sorts else 0) + 1
    taken = set(occupied_rows or set()) | {r["sheet_row"] for r in types}
    free = [r for r in range(SETTINGS_TYPES_START_ROW, statuses_start_row) if r not in taken]
    rows, problems = [], []
    for code, label in missing:
        color = next((c for c in TYPE_COLOR_CANDIDATES[code] if c.upper() not in used_colors), "")
        if not color:
            problems.append(f"{code}: 既存と重ならない色の候補がありません")
            continue
        if not free:
            problems.append(f"{code}: 13〜{statuses_start_row - 1} 行目に空いた行がありません（状態マスタの前）")
            continue
        row = free.pop(0)
        used_colors.add(color.upper())
        rows.append({"row": row, "values": [code, label, color, next_sort, True]})
        next_sort += 1
    return {"missing": [c for c, _ in missing], "rows": rows, "problems": problems}


__all__ = ["sync_masters", "run_scheduled", "register_worker", "parse_all", "apply", "missing_type_rows"]
