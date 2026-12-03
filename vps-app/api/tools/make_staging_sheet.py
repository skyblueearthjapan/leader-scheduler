"""ステージング用のスプレッドシートを作る（本番は読むだけ。担当 D）。

本番「社長予定表」の全タブを、値（数式はそのまま）と表示形式（C・D 列の '@'＝TEXT、日付・日時の形）ごと読み、
Sheets API の spreadsheets.create で新しいスプレッドシートを作って同じタブ名・同じ行列の数・同じ見出しの固定で写す。
Drive の copy は使わない（委任のスコープに Drive が無い）。持ち主は委任のアカウント（DELEGATE_EMAIL）。

- 読む元は本番の ID（config.PROD_SPREADSHEET_ID_FIXED）だけ。本番には書かない（GET だけ）。
- 作った後に新しいシートを読み直し、タブごとに UNFORMATTED と FORMATTED の値が本番と同じか確かめる。
- 作った ID を出力するだけ（.env は書き換えない）。人が .env の STAGING_SPREADSHEET_ID に入れて api を起動し直す。
  config.STAGING_SPREADSHEET_ID_KNOWN にはディレクターが足す。
- .env の STAGING_SPREADSHEET_ID が仮の値（staging-sheet-not-created-yet）のままでも動く（本番を読むのと、新しい
  ファイルを作るだけ）。
- 時間帯（properties.timeZone）と地域（locale）も本番と同じにする（日付・日時のシリアル値の読み方が変わらないように）。

使い方（VPS。worker のコンテナ。APP_ENV=staging の .env で）:
  docker compose exec -T worker python -m tools.make_staging_sheet --dry-run
  docker compose exec -T worker python -m tools.make_staging_sheet --title "社長予定表（ステージング 2026-12-04）"
終了コード: 0＝作れて値も同じ、1＝作ったが値が違う、2＝止めた。
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Optional

from app import timeutil
from app.config import PROD_SPREADSHEET_ID_FIXED, PRODUCTION_IDS
from app.services.sheets_api import SheetsError, quote_sheet, sheet_titles

GRID_FIELDS = ("properties(title,timeZone,locale),"
               "sheets(properties(sheetId,title,index,gridProperties),"
               "data(startRow,startColumn,rowData(values(userEnteredValue,userEnteredFormat(numberFormat)))))")


class StagingStop(RuntimeError):
    """作るのを止める理由。"""


def read_source(api: Any, spreadsheet_id: str) -> dict:
    """本番を読む（GET だけ）。"""
    if spreadsheet_id != PROD_SPREADSHEET_ID_FIXED:
        raise StagingStop(f"写す元が本番スプレッドシートの ID ではありません: {spreadsheet_id}")
    meta = api.get_spreadsheet(spreadsheet_id)
    titles = sheet_titles(meta)
    grid = api.get_spreadsheet_row_metadata(spreadsheet_id, [quote_sheet(t) for t in titles], GRID_FIELDS)
    values = api.read_both(spreadsheet_id, [quote_sheet(t) for t in titles])
    return {"meta": meta, "grid": grid, "titles": titles, "values": values}


def _clean_cell(cell: dict) -> dict:
    out: dict = {}
    if "userEnteredValue" in cell:
        out["userEnteredValue"] = cell["userEnteredValue"]
    nf = (cell.get("userEnteredFormat") or {}).get("numberFormat")
    if nf:
        out["userEnteredFormat"] = {"numberFormat": nf}
    return out


def build_create_body(source: dict, title: str) -> dict:
    """spreadsheets.create の本文（タブ・行列の数・見出しの固定・値・表示形式）。"""
    props = source["grid"].get("properties") or source["meta"].get("properties") or {}
    sheets = []
    for s in source["grid"].get("sheets", []):
        p = s.get("properties") or {}
        gp = p.get("gridProperties") or {}
        rows = []
        for d in s.get("data", []):
            for r in d.get("rowData", []):
                rows.append({"values": [_clean_cell(c or {}) for c in r.get("values", [])]})
        grid_props = {k: gp[k] for k in ("rowCount", "columnCount", "frozenRowCount", "frozenColumnCount") if k in gp}
        sheet = {"properties": {"title": p.get("title"), "index": p.get("index", len(sheets)),
                                "gridProperties": grid_props}}
        if rows:
            sheet["data"] = [{"startRow": 0, "startColumn": 0, "rowData": rows}]
        sheets.append(sheet)
    body_props = {"title": title}
    for k in ("timeZone", "locale"):
        if props.get(k):
            body_props[k] = props[k]
    return {"properties": body_props, "sheets": sheets}


def compare_values(source_values: tuple[list, list], target_values: tuple[list, list], titles: list[str]) -> list[dict]:
    """タブごとに UNFORMATTED と FORMATTED が同じか。違うタブ・行の一覧。"""
    out = []
    for render, (src, dst) in (("UNFORMATTED", (source_values[0], target_values[0])),
                               ("FORMATTED", (source_values[1], target_values[1]))):
        for i, title in enumerate(titles):
            a = src[i] if i < len(src) else []
            b = dst[i] if i < len(dst) else []
            if a != b:
                rows = [r + 1 for r in range(max(len(a), len(b)))
                        if (a[r] if r < len(a) else []) != (b[r] if r < len(b) else [])]
                out.append({"tab": title, "render": render, "rows": rows[:50], "rowCount": len(rows)})
    return out


def create(api: Any, body: dict) -> str:
    """spreadsheets.create（新しいファイル。既存のシートには書かない）。作った ID。"""
    new_id = api.create_spreadsheet(body)
    if not new_id or new_id in PRODUCTION_IDS:
        raise StagingStop(f"作ったスプレッドシートの ID が正しくありません: {new_id}")
    return new_id


def run(api: Any, *, title: str, dry_run: bool) -> dict:
    source = read_source(api, PROD_SPREADSHEET_ID_FIXED)
    body = build_create_body(source, title)
    summary = {"title": title, "timeZone": body["properties"].get("timeZone"),
               "tabs": [{"title": s["properties"]["title"],
                         "rows": sum(len(d["rowData"]) for d in s.get("data", []))} for s in body["sheets"]]}
    if dry_run:
        return {"ok": True, "dryRun": True, **summary}
    new_id = create(api, body)
    target = api.read_both(new_id, [quote_sheet(t) for t in source["titles"]])
    mismatches = compare_values(source["values"], target, source["titles"])
    return {"ok": not mismatches, "dryRun": False, "spreadsheetId": new_id, "mismatches": mismatches, **summary,
            "next": ("この ID を .env の STAGING_SPREADSHEET_ID に入れ、api を起動し直してください"
                     "（config.STAGING_SPREADSHEET_ID_KNOWN にはディレクターが足します）")}


def main(argv: Optional[list] = None) -> int:  # pragma: no cover - VPS で動かす
    parser = argparse.ArgumentParser(prog="python -m tools.make_staging_sheet")
    parser.add_argument("--title", default="")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    title = args.title or f"社長予定表（ステージング {timeutil.today_jst().isoformat()}）"
    try:
        from app.config import get_settings
        from app.db import get_sessionmaker
        from app.services.sheets_api import SheetsApi

        settings = get_settings()
        with get_sessionmaker()() as db:
            api = SheetsApi.for_db(db, settings)
        result = run(api, title=title, dry_run=args.dry_run)
    except (StagingStop, SheetsError) as error:
        print(f"止めました: {error}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=1, default=str))
    return 0 if result["ok"] else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
