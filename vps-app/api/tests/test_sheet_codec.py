"""セルの型の決まり（sheet_codec）。移行の型の化け: 日付の Date／文字、TRUE/FALSE の文字、空の行、時刻のセル。"""
from datetime import date, datetime, timezone

from app.services import sheet_codec as codec

TZ = "Asia/Tokyo"
B = codec.EVENTS.column("date")
C = codec.EVENTS.column("start_time")
E = codec.EVENTS.column("is_all_day")
P = codec.EVENTS.column("display_order")
S = codec.EVENTS.column("board_updated_at")
U = codec.EVENTS.column("gcal_imported_at")


def test_date_cell_and_string_date_read_the_same_day():
    serial = codec.date_to_serial(date(2026, 12, 3))
    assert codec.decode_cell(B, serial, "2026-12-03", TZ) == (date(2026, 12, 3), codec.SERIAL)
    assert codec.decode_cell(B, "2026-12-03", "2026-12-03", TZ) == (date(2026, 12, 3), codec.STRING)
    assert codec.canonical(B, date(2026, 12, 3)) == codec.canonical(B, "2026-12-03") == "2026-12-03"


def test_date_with_time_fraction_is_read_as_jst_date():
    # GMT のシートで JST 0 時（前日の 15:00）に書かれた値
    serial = codec.datetime_to_serial(datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc), "Etc/GMT")
    assert codec.decode_cell(B, serial, "", "Etc/GMT")[0] == date(2026, 12, 3)


def test_true_false_strings_and_booleans():
    assert codec.decode_cell(E, True, "TRUE", TZ) == (True, codec.BOOL)
    assert codec.decode_cell(E, "TRUE", "TRUE", TZ) == (True, codec.STRING)
    assert codec.decode_cell(E, "false", "false", TZ) == (False, codec.STRING)
    assert codec.decode_cell(E, "", "", TZ) == (False, None)
    assert codec.canonical(E, "") == codec.canonical(E, False) == "FALSE"
    # 文字の TRUE だった行は文字で書き直す、ほかは真偽のセル
    assert codec.encode_cell(E, True, codec.STRING, TZ)["cell"] == {"userEnteredValue": {"stringValue": "TRUE"}}
    assert codec.encode_cell(E, False, None, TZ)["cell"] == {"userEnteredValue": {"boolValue": False}}


def test_time_columns_are_text_with_at_format():
    enc = codec.encode_cell(C, "09:30", None, TZ)
    assert enc["cell"] == {"userEnteredValue": {"stringValue": "09:30"},
                           "userEnteredFormat": {"numberFormat": {"type": "TEXT"}}}
    assert "numberFormat" in enc["fields"]
    empty = codec.encode_cell(C, "", None, TZ)
    assert empty["cell"] == {"userEnteredFormat": {"numberFormat": {"type": "TEXT"}}}
    # '@' を付ける前の古い行で時刻のセルになっていた値
    assert codec.decode_cell(C, 0.375, "9:00", TZ) == ("09:00", codec.SERIAL)


def test_board_updated_at_is_a_datetime_cell_in_sheet_timezone():
    moment = datetime(2026, 7, 9, 1, 0, tzinfo=timezone.utc)  # JST 10:00
    enc = codec.encode_cell(S, moment, None, TZ)
    serial = enc["cell"]["userEnteredValue"]["numberValue"]
    assert codec.serial_to_wall(serial) == datetime(2026, 7, 9, 10, 0)
    assert enc["cell"]["userEnteredFormat"]["numberFormat"]["type"] == "DATE_TIME"
    assert codec.decode_cell(S, serial, "", TZ)[0] == moment
    # 文字のセルだった行は JST の文字で書く
    assert codec.encode_cell(S, moment, codec.STRING, TZ)["cell"] == {
        "userEnteredValue": {"stringValue": "2026-07-09 10:00:00"}}
    assert codec.canonical(S, "2026-07-09 10:00:00") == codec.canonical(S, moment)


def test_imported_at_is_iso_text_and_display_order_number():
    moment = datetime(2026, 12, 2, 9, 14, tzinfo=timezone.utc)
    assert codec.encode_cell(U, moment, None, TZ)["cell"] == {
        "userEnteredValue": {"stringValue": "2026-12-02T09:14:00.000Z"}}
    assert codec.encode_cell(P, 3, None, TZ)["cell"] == {"userEnteredValue": {"numberValue": 3}}
    assert codec.decode_cell(P, "2", "2", TZ) == (2, codec.STRING)
    assert codec.decode_cell(P, 2.0, "2", TZ) == (2, codec.NUMBER)
    assert codec.canonical(P, "2") == codec.canonical(P, 2) == "2"


def test_blank_row_and_day_setting_removed_values():
    assert codec.row_is_blank(["", None, ""])
    row = {"date": date(2026, 12, 5), "type": "", "memo": "x", "updated_at": None, "updated_at_text": "",
           "updated_by": "a@b", "cell_kinds": {}}
    values = codec.db_values(codec.DAY_SETTINGS, row)
    assert values == {"date": date(2026, 12, 5), "type": "", "memo": "", "updated_at": "", "updated_by": ""}


def test_number_text_keeps_number_kind_only_when_it_was_a_number():
    title = codec.EVENTS.column("gcal_title")
    assert codec.encode_cell(title, "0123", None, TZ)["cell"] == {"userEnteredValue": {"stringValue": "0123"}}
    assert codec.encode_cell(title, "123", codec.NUMBER, TZ)["cell"] == {"userEnteredValue": {"numberValue": 123}}
