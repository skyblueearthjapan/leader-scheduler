"""試験用の「社長予定表」（本番の形を小さくしたもの）。fake_sheets の FakeBook を作る。

- 01_Settings: A2:B にキーと値（B5 基準月・B6 編集できる月数・B7 時間帯・gcal_ のキー）、13 行目から種別マスタ、25 行目から状態マスタ。
- 02_Users: 5 行目が見出し、6 行目から。
- 03_Events: 5 行目は旧設計の日本語の見出し（癖 9）。6 行目から 8 行（MEETING・空の type・画面で書き換えた行・文字の日付・
  'TRUE' の文字・削除済み）。途中に空の行と A 列が空の行。
- 04_DaySettings・05_Notes: 1 行目が見出し、2 行目から。
"""
from __future__ import annotations

from datetime import date

from app.services import sheet_codec as codec
from fake_sheets import FakeBook, date_cell

LEGACY_HEADER = ["予定ID", "日付", "開始", "終了", "終日", "件名", "場所", "メモ", "更新", "状態", "月キー（自動）",
                 "ボード件名", "ボード場所", "ボードメモ", "種別", "表示順", "ピン", "非表示", "作成日時", "作成者", "更新日時"]
TEXT = {"type": "TEXT"}


def d(y: int, m: int, day: int) -> dict:
    return date_cell(codec.date_to_serial(date(y, m, day)))


def t(text: str) -> dict:
    cell = {"userEnteredFormat": {"numberFormat": TEXT}}
    if text:
        cell["userEnteredValue"] = {"stringValue": text}
    return cell


def dt(y, m, day, hh, mm, ss=0) -> dict:
    from datetime import datetime

    return date_cell(codec.wall_to_serial(datetime(y, m, day, hh, mm, ss)), "yyyy-mm-dd hh:mm:ss", "DATE_TIME")


def event_row(eid, day, start="", end="", all_day=False, title="", location="", desc="", status="confirmed",
              deleted=False, b_title="", b_loc="", b_memo="", typ="", order="", pin=False, hidden=False,
              b_at="", b_by="", updated="2026-12-01T00:00:00.000Z", imported="2026-12-02T09:14:00.000Z"):
    return [eid, day, t(start), t(end), all_day, title, location, desc, updated, status, deleted,
            b_title, b_loc, b_memo, typ, order, pin, hidden, b_at, b_by, imported]


EVENT_ROWS = {
    6: event_row("ev-meeting", d(2026, 12, 3), "10:00", "11:00", title="定例会議", typ="MEETING"),
    7: event_row("ev-empty", d(2026, 12, 4), "13:00", "14:00", title="東京出張", typ=""),
    8: event_row("ev-board", d(2026, 12, 5), all_day=True, title="来客", typ="", b_title="A社 来社",
                 b_at=dt(2026, 7, 9, 10, 0, 0), b_by="sec@lineworks-local.info"),
    9: event_row("ev-strdate", "2026-12-06", "09:00", "09:30", title="面談", typ="MEET", order=2, pin="TRUE"),
    11: event_row("ev-deleted", d(2026, 12, 7), "15:00", "16:00", title="外出", status="cancelled", deleted=True,
                  typ="OUT"),
    13: event_row("ev-visit", d(2026, 12, 8), "11:00", "12:00", title="訪問", typ="VISIT", all_day=False),
}
# 10 行目は空の行、12 行目は A 列が空の半端な行


def make_book(spreadsheet_id: str = "staging-sheet-id", tz: str = "Asia/Tokyo",
              with_travel_holiday: bool = False) -> FakeBook:
    book = FakeBook(spreadsheet_id, tz)
    s = book.add_tab("01_Settings", rows=60)
    s.set_row(1, ["設定"])
    s.set_row(2, ["gcal_calendar_id", "president@lineworks-local.info"])
    s.set_row(3, ["gcal_sync_enabled", "TRUE"])
    s.set_row(4, ["gcal_range_margin_days", 7])
    s.set_row(5, ["基準月", "2026-12"])
    s.set_row(6, ["編集可能月数", 2])
    s.set_row(7, ["タイムゾーン", "Asia/Tokyo"])
    s.set_row(8, ["gcal_sync_token", "token-abc"])
    s.set_row(9, ["gcal_last_sync_at", "2026-12-03T11:15:44.000Z"])
    s.set_row(12, ["code", "label", "color", "sort", "enabled"])
    types = [("OUT", "外出", "#10B981", 1), ("VIP", "VIP", "#F59E0B", 2), ("VISIT", "来客", "#F97316", 3),
             ("MEET", "面会", "#7C3AED", 4), ("DINNER", "会食", "#EC4899", 5), ("OTHER", "その他", "#64748B", 6)]
    if with_travel_holiday:
        types += [("TRAVEL", "出張", "#0F766E", 7), ("HOLIDAY", "休み", "#9F1239", 8)]
    for i, (code, label, color, sort) in enumerate(types):
        s.set_row(13 + i, [code, label, color, sort, True])
    s.set_row(24, ["code", "label", "sort", "enabled"])
    s.set_row(25, ["CONFIRMED", "確定", 1, True])
    s.set_row(26, ["TENTATIVE", "仮", 2, "TRUE"])
    u = book.add_tab("02_Users", rows=30)
    u.set_row(5, ["email", "role", "enabled"])
    u.set_row(6, ["Boss@lineworks-local.info", "admin", True])
    u.set_row(7, ["sec@lineworks-local.info", "editor", "TRUE"])
    u.set_row(8, ["view@lineworks-local.info", "viewer", False])
    e = book.add_tab("03_Events", rows=14)
    e.set_row(5, LEGACY_HEADER)
    for r, values in EVENT_ROWS.items():
        e.set_row(r, values)
    e.set_row(12, ["", "", t(""), t(""), "", "メモだけの行"])
    ds = book.add_tab("04_DaySettings", rows=5)
    ds.set_row(1, ["日付", "種別", "メモ", "更新日時", "更新者"])
    ds.set_row(2, [d(2026, 12, 12), "WORKDAY", "棚卸", dt(2026, 12, 1, 9, 0, 0), "sec@lineworks-local.info"])
    ds.set_row(3, ["2026-12-26", "HOLIDAY", "", dt(2026, 12, 1, 9, 5, 0), "sec@lineworks-local.info"])
    n = book.add_tab("05_Notes", rows=4)
    n.set_row(1, ["月キー", "備考", "更新日時", "更新者"])
    n.set_row(2, ["2026-12", "年末は 28 日まで", dt(2026, 12, 1, 9, 10, 0), "sec@lineworks-local.info"])
    return book
