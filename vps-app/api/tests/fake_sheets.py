"""試験用の偽の Google Sheets（HTTP の口ごと差し替える。本物の SheetsApi と safety を通す）。

FakeBook はスプレッドシート 1 つ分（タブ・セル（CellData）・行の数・時間帯）。FakeSheetsSession を
SheetsApi(session_factory=lambda c: sess) に渡すと、次の要求に答える:
  GET  {sid}（メタデータ、includeGridData）・GET {sid}/values:batchGet・POST {sid}:batchUpdate・POST（spreadsheets.create）
"""
from __future__ import annotations

import re
import urllib.parse
from datetime import datetime, timedelta

from app.services.sheets_api import API_BASE, SheetsApi

EPOCH = datetime(1899, 12, 30)


def to_cell(value) -> dict:
    """Python の値 → CellData（dict はそのまま）。"""
    if isinstance(value, dict):
        return value
    if value is None or value == "":
        return {}
    if isinstance(value, bool):
        return {"userEnteredValue": {"boolValue": value}}
    if isinstance(value, (int, float)):
        return {"userEnteredValue": {"numberValue": value}}
    return {"userEnteredValue": {"stringValue": str(value)}}


def date_cell(serial: float, pattern: str = "yyyy-mm-dd", kind: str = "DATE") -> dict:
    return {"userEnteredValue": {"numberValue": serial},
            "userEnteredFormat": {"numberFormat": {"type": kind, "pattern": pattern}}}


def _unformatted(cell: dict):
    uv = (cell or {}).get("userEnteredValue") or {}
    if "stringValue" in uv:
        return uv["stringValue"]
    if "numberValue" in uv:
        return uv["numberValue"]
    if "boolValue" in uv:
        return uv["boolValue"]
    if "formulaValue" in uv:
        return uv["formulaValue"]
    return ""


def _formatted(cell: dict):
    v = _unformatted(cell)
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, (int, float)):
        nf = ((cell or {}).get("userEnteredFormat") or {}).get("numberFormat") or {}
        wall = EPOCH + timedelta(milliseconds=round(v * 86_400_000))
        if nf.get("type") == "DATE":
            return wall.strftime("%Y-%m" if nf.get("pattern") == "yyyy-mm" else "%Y-%m-%d")
        if nf.get("type") == "DATE_TIME":
            return wall.strftime("%Y-%m-%d %H:%M:%S")
        if nf.get("type") == "TIME":
            return wall.strftime("%H:%M")
        return str(int(v)) if float(v).is_integer() else str(v)
    return v


def _col_index(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch) - 64)
    return n - 1


_RANGE_RE = re.compile(r"^(?:'((?:[^']|'')*)'|([^!]+))(?:!([A-Z]*)(\d*)(?::([A-Z]*)(\d*))?)?$")


class FakeTab:
    def __init__(self, title: str, sheet_id: int, rows: int = 1000, cols: int = 26):
        self.title = title
        self.sheet_id = sheet_id
        self.row_count = rows
        self.col_count = cols
        self.cells: dict[tuple[int, int], dict] = {}  # (row0, col0) → CellData

    def set_row(self, row: int, values: list) -> None:
        for c, v in enumerate(values):
            cell = to_cell(v)
            if cell:
                self.cells[(row - 1, c)] = cell
            else:
                self.cells.pop((row - 1, c), None)

    def cell(self, row: int, col: int) -> dict:
        return self.cells.get((row - 1, col), {})

    def last_row(self) -> int:
        return max((r + 1 for (r, _c), cell in self.cells.items() if _unformatted(cell) != ""), default=0)


class FakeBook:
    def __init__(self, spreadsheet_id: str = "staging-sheet-id", tz: str = "Asia/Tokyo"):
        self.id = spreadsheet_id
        self.tz = tz
        self.locale = "ja_JP"
        self.tabs: dict[str, FakeTab] = {}

    def add_tab(self, title: str, rows: int = 1000, cols: int = 26) -> FakeTab:
        tab = FakeTab(title, len(self.tabs) + 1, rows, cols)
        self.tabs[title] = tab
        return tab

    def tab(self, title: str) -> FakeTab:
        return self.tabs[title]

    def meta(self) -> dict:
        return {"spreadsheetId": self.id, "properties": {"title": "社長予定表", "timeZone": self.tz, "locale": self.locale},
                "sheets": [{"properties": {"sheetId": t.sheet_id, "title": t.title, "index": i,
                                           "gridProperties": {"rowCount": t.row_count, "columnCount": t.col_count}}}
                           for i, t in enumerate(self.tabs.values())]}

    def read(self, a1: str, render: str) -> list:
        m = _RANGE_RE.match(a1)
        if not m:
            raise ValueError(a1)
        title = (m.group(1) or "").replace("''", "'") if m.group(1) is not None else m.group(2)
        tab = self.tabs[title]
        c1 = _col_index(m.group(3)) if m.group(3) else 0
        r1 = int(m.group(4)) if m.group(4) else 1
        single = bool(m.group(3)) and m.group(5) is None  # 'A31' のような 1 セル
        if single:
            c2, r2 = c1, r1
        else:
            c2 = _col_index(m.group(5)) if m.group(5) else tab.col_count - 1
            r2 = int(m.group(6)) if m.group(6) else tab.row_count
        fn = _unformatted if render == "UNFORMATTED_VALUE" else _formatted
        rows = []
        for r in range(r1, r2 + 1):
            row = [fn(tab.cell(r, c)) for c in range(c1, c2 + 1)]
            while row and row[-1] == "":
                row.pop()
            rows.append(row)
        while rows and not rows[-1]:
            rows.pop()
        return rows

    def grid(self, titles: list[str]) -> dict:
        sheets = []
        for meta_sheet in self.meta()["sheets"]:
            title = meta_sheet["properties"]["title"]
            if title not in titles:
                continue
            tab = self.tabs[title]
            last = max((r + 1 for (r, _c) in tab.cells), default=0)
            row_data = []
            for r in range(1, last + 1):
                width = max((c + 1 for (rr, c) in tab.cells if rr == r - 1), default=0)
                row_data.append({"values": [dict(tab.cell(r, c)) for c in range(width)]})
            sheets.append({"properties": meta_sheet["properties"],
                           "data": [{"startRow": 0, "startColumn": 0, "rowData": row_data}]})
        return {"properties": self.meta()["properties"], "sheets": sheets}

    def apply(self, requests: list[dict]) -> None:
        by_id = {t.sheet_id: t for t in self.tabs.values()}
        for req in requests:
            kind, body = next(iter(req.items()))
            if kind == "appendDimension":
                by_id[body["sheetId"]].row_count += int(body["length"])
                continue
            if kind != "updateCells":
                raise ValueError(kind)
            start = body["start"]
            tab = by_id[start["sheetId"]]
            fields = body["fields"].split(",")
            for i, row in enumerate(body.get("rows", [])):
                r0 = start.get("rowIndex", 0) + i
                if r0 >= tab.row_count:
                    raise IndexError(f"行 {r0 + 1} は表の外です（{tab.row_count} 行）")
                for j, cell in enumerate(row.get("values", [])):
                    key = (r0, start.get("columnIndex", 0) + j)
                    cur = dict(tab.cells.get(key, {}))
                    if "userEnteredValue" in fields:
                        if "userEnteredValue" in cell:
                            cur["userEnteredValue"] = cell["userEnteredValue"]
                        else:
                            cur.pop("userEnteredValue", None)
                    if "userEnteredFormat.numberFormat" in fields:
                        nf = (cell.get("userEnteredFormat") or {}).get("numberFormat")
                        if nf:
                            cur["userEnteredFormat"] = {"numberFormat": nf}
                        else:
                            cur.pop("userEnteredFormat", None)
                    if cur:
                        tab.cells[key] = cur
                    else:
                        tab.cells.pop(key, None)


class FakeResp:
    def __init__(self, status: int, body=None):
        self.status_code = status
        self._body = body if body is not None else {}
        self.content = b"x"
        self.text = str(self._body)

    def json(self):
        return self._body


class FakeSheetsSession:
    """HTTP の口。fail_batch_update=n で batchUpdate を n 回 400 にする。"""

    def __init__(self, *books: FakeBook):
        self.books = {b.id: b for b in books}
        self.calls: list[tuple[str, str, object, object]] = []
        self.fail_batch_update = 0
        self.created: list[FakeBook] = []

    @property
    def writes(self) -> list:
        return [c for c in self.calls if c[0] == "POST"]

    def batch_requests(self) -> list[dict]:
        return [r for c in self.writes if c[1].endswith(":batchUpdate") for r in c[3]["requests"]]

    def request(self, method, url, params=None, json=None, timeout=None):
        self.calls.append((method, url, params, json))
        path = url[len(API_BASE):]
        if method == "POST" and path == "":
            return self._create(json)
        sid = urllib.parse.unquote(path.lstrip("/").split("/")[0].split(":")[0])
        book = self.books.get(sid)
        if book is None:
            return FakeResp(404, {"error": "not found"})
        plist = list(params.items()) if isinstance(params, dict) else list(params or [])
        if method == "GET" and path.endswith("/values:batchGet"):
            ranges = [v for k, v in plist if k == "ranges"]
            render = dict(plist).get("valueRenderOption", "UNFORMATTED_VALUE")
            return FakeResp(200, {"valueRanges": [{"range": r, "values": book.read(r, render)} for r in ranges]})
        if method == "GET":
            if dict(plist).get("includeGridData") == "true":
                titles = [re.match(r"^'((?:[^']|'')*)'", v).group(1).replace("''", "'")
                          for k, v in plist if k == "ranges"]
                return FakeResp(200, book.grid(titles))
            return FakeResp(200, book.meta())
        if method == "POST" and path.endswith(":batchUpdate"):
            if self.fail_batch_update > 0:
                self.fail_batch_update -= 1
                return FakeResp(400, {"error": "bad request"})
            try:
                book.apply(json["requests"])
            except IndexError as error:
                return FakeResp(400, {"error": str(error)})
            return FakeResp(200, {"replies": []})
        return FakeResp(400, {"error": f"unknown {method} {url}"})

    def _create(self, body: dict) -> FakeResp:
        new = FakeBook(f"created-{len(self.created) + 1}", body["properties"].get("timeZone", "Etc/GMT"))
        for s in body["sheets"]:
            p = s["properties"]
            gp = p.get("gridProperties") or {}
            tab = new.add_tab(p["title"], gp.get("rowCount", 1000), gp.get("columnCount", 26))
            for d in s.get("data", []):
                for i, r in enumerate(d.get("rowData", [])):
                    for j, cell in enumerate(r.get("values", [])):
                        if cell:
                            tab.cells[(d.get("startRow", 0) + i, d.get("startColumn", 0) + j)] = dict(cell)
        self.books[new.id] = new
        self.created.append(new)
        return FakeResp(200, {"spreadsheetId": new.id})


def make_api(session: FakeSheetsSession, settings) -> SheetsApi:
    return SheetsApi(lambda: None, session_factory=lambda c: session, app_settings=settings, sleep=lambda s: None)
