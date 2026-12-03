"""DB の行 ⇔ シートのセル（03_Events・04_DaySettings・05_Notes。担当 D。仕様書 5・7 章）。

行の反映（row_sync）・毎晩の照合（reconcile）・移行の道具（tools/migrate_from_sheets）が同じ決まりを使う。

- 列は**位置**で決める（癖 9: 03_Events の 5 行目の見出しは旧設計の日本語のまま。GAS も列の位置で読み書きする）。
- 型は GAS の書き方に合わせる（gas/Code.gs）:
  - 03_Events の B（日付）: GAS は 'yyyy-MM-dd' の文字を setValues → シートが日付のセルにする。→ 日付のシリアル値＋表示形式 yyyy-mm-dd。
  - C・D（時刻）: GAS は書く前に表示形式を文字（'@'）にする。→ 文字＋表示形式 TEXT（空でも表示形式は付ける）。
  - E・K・Q・R（真偽）: 真偽のセル。
  - I（gcal_updated）・U（gcal_imported_at）: ISO の文字（JS の toISOString）。
  - P（表示順）: 数。
  - S（board_updated_at）と 04 の D・05 の C（更新日時）: GAS は 'yyyy-MM-dd HH:mm:ss' を setValue → 日時のセル。
    → 日時のシリアル値（DB_SHEET_TIMEZONE の壁時計）＋表示形式 yyyy-mm-dd hh:mm:ss。
  - 04 の A（日付）: GAS の appendRow('yyyy-MM-dd') → 日付のセル。05 の A（月キー）: 文字で書く（GAS は String(A) で読む）。
- 移行で読んだセルの型は行の cell_kinds[属性名] に持ち（'serial'＝日付・日時のセル、'string'＝文字のセル、'number'、'bool'）、
  書き直すときは同じ型で書く（文字の日付だった古い行は文字のまま）。型が無い行（VPS が作った行）は上の既定の型で書く。
- 比べる形（canonical）: 真偽は 'TRUE'/'FALSE'（空は FALSE）、日付は 'yyyy-MM-dd'、日時は UTC の秒までの ISO、ほかは文字。
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from app.constants import (
    DAY_SETTINGS_DATA_START_ROW,
    EVENTS_DATA_START_ROW,
    NOTES_DATA_START_ROW,
    TAB_DAY_SETTINGS,
    TAB_EVENTS,
    TAB_NOTES,
)

UTC = timezone.utc
JST = ZoneInfo("Asia/Tokyo")
EPOCH = datetime(1899, 12, 30)
MS_PER_DAY = 86_400_000

SERIAL = "serial"
STRING = "string"
NUMBER = "number"
BOOL = "bool"

KINDS_KEY = "__kinds__"  # synced_values の中の「シートにある型」

DATE_FORMAT = {"type": "DATE", "pattern": "yyyy-mm-dd"}
DATETIME_FORMAT = {"type": "DATE_TIME", "pattern": "yyyy-mm-dd hh:mm:ss"}
MONTH_FORMAT = {"type": "DATE", "pattern": "yyyy-mm"}
TEXT_FORMAT = {"type": "TEXT"}

VALUE_ONLY = "userEnteredValue"
WITH_FORMAT = "userEnteredValue,userEnteredFormat.numberFormat"

NUMBER_TEXT_RE = re.compile(r"^[+-]?([0-9]+\.?[0-9]*|\.[0-9]+)\Z")
INT_TEXT_RE = re.compile(r"^\s*[+-]?[0-9]+(\.0*)?\s*\Z")
MONTH_KEY_RE = re.compile(r"^\d{4}-\d{2}\Z")
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\Z")


class CodecError(ValueError):
    """セルの値が決まりの型として読めない。"""


# ===== 列の決まり =====


@dataclass(frozen=True)
class Column:
    attr: str  # DB の列の名前
    kind: str  # id・text・time・date・bool・int・datetime・isodt・isotext・monthkey
    text_attr: str = ""  # 日時が読めないときの元の文字を入れる DB の列（*_text）


@dataclass(frozen=True)
class TabSpec:
    table: str  # outbox.table_name
    tab: str
    start_row: int  # データの最初の行（1 始まり）
    columns: tuple[Column, ...]

    @property
    def width(self) -> int:
        return len(self.columns)

    def column(self, attr: str) -> Column:
        for c in self.columns:
            if c.attr == attr:
                return c
        raise KeyError(attr)

    def index(self, attr: str) -> int:
        for i, c in enumerate(self.columns):
            if c.attr == attr:
                return i
        raise KeyError(attr)

    @property
    def key_attr(self) -> str:
        return self.columns[0].attr


EVENTS = TabSpec("events", TAB_EVENTS, EVENTS_DATA_START_ROW, (
    Column("gcal_event_id", "id"),  # A
    Column("date", "date"),  # B
    Column("start_time", "time"),  # C
    Column("end_time", "time"),  # D
    Column("is_all_day", "bool"),  # E
    Column("gcal_title", "text"),  # F
    Column("gcal_location", "text"),  # G
    Column("gcal_description", "text"),  # H
    Column("gcal_updated", "isotext"),  # I
    Column("gcal_status", "text"),  # J
    Column("gcal_is_deleted", "bool"),  # K
    Column("board_title", "text"),  # L
    Column("board_location", "text"),  # M
    Column("board_memo", "text"),  # N
    Column("type", "text"),  # O
    Column("display_order", "int"),  # P
    Column("pin", "bool"),  # Q
    Column("hidden", "bool"),  # R
    Column("board_updated_at", "datetime", "board_updated_at_text"),  # S
    Column("board_updated_by", "text"),  # T
    Column("gcal_imported_at", "isodt", "gcal_imported_at_text"),  # U
))

DAY_SETTINGS = TabSpec("day_settings", TAB_DAY_SETTINGS, DAY_SETTINGS_DATA_START_ROW, (
    Column("date", "date"),  # A
    Column("type", "text"),  # B
    Column("memo", "text"),  # C
    Column("updated_at", "datetime", "updated_at_text"),  # D
    Column("updated_by", "text"),  # E
))

NOTES = TabSpec("notes", TAB_NOTES, NOTES_DATA_START_ROW, (
    Column("month_key", "monthkey"),  # A
    Column("note", "text"),  # B
    Column("updated_at", "datetime", "updated_at_text"),  # C
    Column("updated_by", "text"),  # D
))

SPECS: dict[str, TabSpec] = {s.table: s for s in (EVENTS, DAY_SETTINGS, NOTES)}
SPECS_BY_TAB: dict[str, TabSpec] = {s.tab: s for s in SPECS.values()}

# 03_Events の 5 行目の見出し（癖 9: 切り替えのときにこの名前へ書き直す。GAS は見出しを読まない）
EVENTS_HEADER_NAMES: tuple[str, ...] = tuple(c.attr for c in EVENTS.columns)


# ===== 小道具 =====


def is_blank(value: Any) -> bool:
    return value is None or value == ""


def js_string(value: Any) -> str:
    """JS の String() に近い形（数の 2.0 は '2'、真偽は 'true'/'false'、None は ''）。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        if math.isfinite(value) and value == int(value) and abs(value) < 1e21:
            return str(int(value))
        return repr(value)
    return str(value)


def is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def is_true(value: Any) -> bool:
    """GAS の isTrue_（v === true || String(v).toUpperCase() === 'TRUE'）。"""
    return value is True or js_string(value).upper() == "TRUE"


def as_tz(tz: Any) -> ZoneInfo:
    return tz if isinstance(tz, ZoneInfo) else ZoneInfo(str(tz))


def _aware(v: datetime) -> datetime:
    return v if v.tzinfo else v.replace(tzinfo=UTC)


# ===== シリアル値（シートの時間帯の壁時計） =====


def wall_to_serial(wall: datetime) -> float:
    delta = wall.replace(tzinfo=None) - EPOCH
    ms = delta.days * MS_PER_DAY + delta.seconds * 1000 + delta.microseconds // 1000
    return ms / MS_PER_DAY


def serial_to_wall(serial: float) -> datetime:
    ms = int(math.floor(float(serial) * MS_PER_DAY + 0.5))
    return EPOCH + timedelta(milliseconds=ms)


def datetime_to_serial(moment: datetime, tz: Any) -> float:
    return wall_to_serial(_aware(moment).astimezone(as_tz(tz)).replace(tzinfo=None))


def serial_to_datetime(serial: float, tz: Any) -> datetime:
    return serial_to_wall(serial).replace(tzinfo=as_tz(tz)).astimezone(UTC)


def date_to_serial(d: date) -> int:
    """日付のセルの値（時刻なし。壁時計の日付なので時間帯に依らない）。"""
    return (d - EPOCH.date()).days


def serial_to_date(serial: float, tz: Any) -> date:
    """日付のセル → 日付。整数ならそのまま、小数（時刻つき）ならその瞬間の JST の日付（GAS は B7＝Asia/Tokyo で読む）。"""
    if float(serial) == math.floor(float(serial)):
        return (EPOCH + timedelta(days=int(serial))).date()
    return serial_to_datetime(serial, tz).astimezone(JST).date()


def serial_to_hhmm(serial: float) -> str:
    wall = serial_to_wall(serial)
    return f"{wall.hour:02d}:{wall.minute:02d}"


# ===== 文字の日時 =====

_DT_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M")
_D_FORMATS = ("%Y-%m-%d", "%Y/%m/%d")


def parse_iso(text: str) -> datetime | None:
    """ISO（'2026-12-03T11:15:44.123Z' など。時差の無い値は UTC）→ UTC の日時。"""
    s = (text or "").strip()
    if not s or "T" not in s:
        return None
    try:
        return _aware(datetime.fromisoformat(s.replace("Z", "+00:00"))).astimezone(UTC)
    except ValueError:
        return None


def parse_jst_datetime(text: str) -> datetime | None:
    """'yyyy-MM-dd HH:mm:ss'（JST の壁時計）か ISO → UTC の日時。"""
    s = (text or "").strip()
    if not s:
        return None
    iso = parse_iso(s)
    if iso is not None:
        return iso
    for fmt in _DT_FORMATS + _D_FORMATS:
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=JST).astimezone(UTC)
        except ValueError:
            continue
    return None


def parse_date_text(text: str) -> date | None:
    s = (text or "").strip()
    for fmt in _D_FORMATS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def iso_z(moment: datetime) -> str:
    """JS の toISOString() と同じ形。"""
    v = _aware(moment).astimezone(UTC)
    return v.strftime("%Y-%m-%dT%H:%M:%S.") + f"{v.microsecond // 1000:03d}Z"


def jst_text(moment: datetime) -> str:
    return _aware(moment).astimezone(JST).strftime("%Y-%m-%d %H:%M:%S")


def _seconds_iso(moment: datetime) -> str:
    return _aware(moment).astimezone(UTC).replace(microsecond=0).isoformat()


# ===== 比べる形 =====


def canonical(col: Column, value: Any) -> str:
    """synced_values に入れる・シートと DB を比べる形（文字）。"""
    k = col.kind
    if k == "bool":
        return "TRUE" if is_true(value) else "FALSE"
    if is_blank(value):
        return ""
    if k == "date":
        if isinstance(value, datetime):
            return _aware(value).astimezone(JST).date().isoformat()
        if isinstance(value, date):
            return value.isoformat()
        parsed = parse_date_text(js_string(value))
        return parsed.isoformat() if parsed else js_string(value)
    if k in ("datetime", "isodt", "isotext"):
        if isinstance(value, datetime):
            return _seconds_iso(value)
        text = js_string(value)
        parsed = parse_iso(text) if k != "datetime" else parse_jst_datetime(text)
        return _seconds_iso(parsed) if parsed else text
    if k == "int":
        if is_number(value):
            return str(int(value))
        text = js_string(value).strip()
        return str(int(float(text))) if INT_TEXT_RE.match(text) else text
    return js_string(value)


# ===== DB の行 → 論理の値 =====


def _get(row: Any, name: str, default: Any = None) -> Any:
    if isinstance(row, dict):
        return row.get(name, default)
    return getattr(row, name, default)


def db_value(col: Column, row: Any) -> Any:
    """DB の行のその列の論理の値（書く・比べるもと）。日時は datetime か元の文字（文字のセルだった行）。"""
    value = _get(row, col.attr)
    if col.text_attr:
        kinds = dict(_get(row, "cell_kinds") or {})
        text = _get(row, col.text_attr) or ""
        if kinds.get(col.attr) == STRING and text:
            return text
        if value is not None:
            return value
        return text
    if value is None:
        return False if col.kind == "bool" else ""
    return value


def db_values(spec: TabSpec, row: Any) -> dict:
    """属性名 → 論理の値。04_DaySettings で外した日（type=''）は、B〜E を空にする（仕様書 7-2）。"""
    out = {c.attr: db_value(c, row) for c in spec.columns}
    if spec is DAY_SETTINGS and (_get(row, "type") or "") == "":
        for c in spec.columns[1:]:
            out[c.attr] = ""
    return out


def snapshot(spec: TabSpec, values: dict) -> dict:
    """論理の値 → canonical（属性名 → 文字）。"""
    return {c.attr: canonical(c, values.get(c.attr)) for c in spec.columns}


def row_key(spec: TabSpec, value: Any) -> str:
    """行を見分けるキー（A 列）の比べる形。"""
    return canonical(spec.columns[0], value).strip()


# ===== 書く（CellData） =====


def _string_cell(text: str) -> dict:
    return {"userEnteredValue": {"stringValue": text}}


def _number_cell(number: float) -> dict:
    return {"userEnteredValue": {"numberValue": number}}


def _number_value(text: str) -> int | float:
    n = float(text)
    return int(n) if n == int(n) and abs(n) < 1e15 else n


def _with_format(cell: dict, fmt: dict) -> dict:
    out = dict(cell)
    out["userEnteredFormat"] = {"numberFormat": dict(fmt)}
    return out


def encode_cell(col: Column, value: Any, kind: str | None, tz: Any) -> dict:
    """論理の値 → {"cell": CellData, "fields", "kind": 書いた型（空なら None）}。kind は行の cell_kinds の型。"""
    k = col.kind
    if k == "time":
        # GAS は C・D 列の表示形式を '@' にしてから書く（空でも）
        text = js_string(value)
        cell = _with_format(_string_cell(text) if text else {}, TEXT_FORMAT)
        return {"cell": cell, "fields": WITH_FORMAT, "kind": STRING if text else None}
    if k == "bool":
        if kind == STRING:
            return {"cell": _string_cell("TRUE" if is_true(value) else "FALSE"), "fields": VALUE_ONLY, "kind": STRING}
        return {"cell": {"userEnteredValue": {"boolValue": bool(is_true(value))}}, "fields": VALUE_ONLY, "kind": BOOL}
    if is_blank(value):
        return {"cell": {}, "fields": VALUE_ONLY, "kind": None}
    if k in ("id", "text"):
        text = js_string(value)
        if kind == NUMBER and NUMBER_TEXT_RE.match(text):
            return {"cell": _number_cell(_number_value(text)), "fields": VALUE_ONLY, "kind": NUMBER}
        return {"cell": _string_cell(text), "fields": VALUE_ONLY, "kind": STRING}
    if k == "int":
        if kind == STRING:
            return {"cell": _string_cell(js_string(value)), "fields": VALUE_ONLY, "kind": STRING}
        if is_number(value):
            return {"cell": _number_cell(int(value)), "fields": VALUE_ONLY, "kind": NUMBER}
        text = js_string(value).strip()
        if INT_TEXT_RE.match(text):
            return {"cell": _number_cell(int(float(text))), "fields": VALUE_ONLY, "kind": NUMBER}
        return {"cell": _string_cell(text), "fields": VALUE_ONLY, "kind": STRING}
    if k == "date":
        d = value if isinstance(value, date) and not isinstance(value, datetime) else parse_date_text(js_string(value))
        if kind == STRING or d is None:
            text = d.isoformat() if (d is not None and not isinstance(value, str)) else js_string(value)
            return {"cell": _string_cell(text), "fields": VALUE_ONLY, "kind": STRING}
        return {"cell": _with_format(_number_cell(date_to_serial(d)), DATE_FORMAT), "fields": WITH_FORMAT,
                "kind": SERIAL}
    if k == "monthkey":
        text = js_string(value).strip()
        if kind == SERIAL and MONTH_KEY_RE.match(text):
            d = date(int(text[:4]), int(text[5:7]), 1)
            return {"cell": _with_format(_number_cell(date_to_serial(d)), MONTH_FORMAT), "fields": WITH_FORMAT,
                    "kind": SERIAL}
        return {"cell": _string_cell(text), "fields": VALUE_ONLY, "kind": STRING}
    if k == "datetime":
        # 既定は日時のセル（GAS の setValue('yyyy-MM-dd HH:mm:ss') をシートが日時にする）
        if isinstance(value, datetime) and kind != STRING:
            return {"cell": _with_format(_number_cell(datetime_to_serial(value, tz)), DATETIME_FORMAT),
                    "fields": WITH_FORMAT, "kind": SERIAL}
        text = jst_text(value) if isinstance(value, datetime) else js_string(value)
        return {"cell": _string_cell(text), "fields": VALUE_ONLY, "kind": STRING}
    if k in ("isodt", "isotext"):
        # 既定は ISO の文字（GAS の toISOString）。移行で日時のセルだった行だけ日時のセルで書く
        moment = value if isinstance(value, datetime) else parse_iso(js_string(value))
        if kind == SERIAL and moment is not None:
            return {"cell": _with_format(_number_cell(datetime_to_serial(moment, tz)), DATETIME_FORMAT),
                    "fields": WITH_FORMAT, "kind": SERIAL}
        text = iso_z(value) if isinstance(value, datetime) else js_string(value)
        return {"cell": _string_cell(text), "fields": VALUE_ONLY, "kind": STRING}
    raise CodecError(f"知らない列の種類です: {k}")


# ===== 読む =====


def decode_cell(col: Column, unformatted: Any, formatted: Any, tz: Any) -> tuple[Any, str | None]:
    """UNFORMATTED（SERIAL_NUMBER）と FORMATTED の値 → (論理の値, 型)。空は (空の値, None)。"""
    k = col.kind
    v = unformatted
    if k == "bool":
        if is_blank(v):
            return False, None
        if isinstance(v, bool):
            return v, BOOL
        return is_true(v), STRING
    if is_blank(v):
        return ("" if k not in ("datetime", "isodt", "date", "int") else None), None
    if k in ("id", "text"):
        if isinstance(v, bool):
            return js_string(v), BOOL
        if is_number(v):
            if isinstance(formatted, str) and formatted and not NUMBER_TEXT_RE.match(formatted.replace(",", "")):
                return formatted, SERIAL  # 自由入力が日付などのセルになった行（表示の文字で持つ）
            return js_string(v), NUMBER
        return js_string(v), STRING
    if k == "time":
        if is_number(v):
            return serial_to_hhmm(v), SERIAL
        return js_string(v), STRING
    if k == "date":
        if is_number(v):
            return serial_to_date(v, tz), SERIAL
        text = js_string(v).strip()
        return parse_date_text(text), STRING
    if k == "int":
        if is_number(v):
            return int(v), NUMBER
        text = js_string(v).strip()
        return (int(float(text)) if INT_TEXT_RE.match(text) else None), STRING
    if k == "datetime":
        if is_number(v):
            return serial_to_datetime(v, tz), SERIAL
        return js_string(v), STRING
    if k in ("isodt", "isotext"):
        if is_number(v):
            moment = serial_to_datetime(v, tz)
            return (moment if k == "isodt" else iso_z(moment)), SERIAL
        return js_string(v), STRING
    if k == "monthkey":
        if is_number(v):
            d = serial_to_date(v, tz)
            return f"{d.year:04d}-{d.month:02d}", SERIAL
        return js_string(v).strip(), STRING
    raise CodecError(f"知らない列の種類です: {k}")


def cell_at(row: list, index: int) -> Any:
    return row[index] if 0 <= index < len(row) else ""


def decode_row(spec: TabSpec, urow: list, frow: list, tz: Any) -> tuple[dict, dict, dict]:
    """シートの 1 行 → (DB の列の dict, cell_kinds, 論理の値)。

    日時の列は、日時として読めれば datetime、文字のセルなら parse した値と元の文字（*_text）。
    """
    record: dict = {}
    kinds: dict = {}
    logical: dict = {}
    for i, col in enumerate(spec.columns):
        value, kind = decode_cell(col, cell_at(urow, i), cell_at(frow, i), tz)
        if kind:
            kinds[col.attr] = kind
        if col.text_attr:
            if isinstance(value, datetime):
                record[col.attr], record[col.text_attr] = value, ""
                logical[col.attr] = value
            else:
                text = js_string(value)
                parsed = parse_iso(text) if col.kind == "isodt" else parse_jst_datetime(text)
                record[col.attr], record[col.text_attr] = parsed, text
                logical[col.attr] = text
            continue
        if col.kind == "date" and kind == STRING and value is None:
            logical[col.attr] = js_string(cell_at(urow, i))
        else:
            logical[col.attr] = value
        record[col.attr] = value if value is not None or col.kind in ("date", "int") else ""
    return record, kinds, logical


def row_is_blank(row: list) -> bool:
    return all(is_blank(v) for v in row)


def grid_row(grid: list, sheet_row: int, start_row: int = 1) -> list:
    """読んだ範囲（start_row 行目から）の sheet_row 行目。"""
    i = sheet_row - start_row
    return grid[i] if 0 <= i < len(grid) else []


__all__ = [
    "Column", "TabSpec", "EVENTS", "DAY_SETTINGS", "NOTES", "SPECS", "SPECS_BY_TAB", "EVENTS_HEADER_NAMES",
    "canonical", "db_value", "db_values", "snapshot", "encode_cell", "decode_cell", "decode_row", "row_key",
]
