"""切り替えのときのシートの手直し（癖 9・癖 10。担当 D）。既定は「案を見せるだけ」で、何も書かない。

癖 9: 03_Events の 5 行目の見出しは旧設計の日本語のまま（予定ID・日付・…・月キー（自動）…）。中身は今の列の意味なので、
      切り替えのときに A〜U を今の名前（gcal_event_id … gcal_imported_at）へ書き直す。GAS は見出しを読まない
      （列の位置で読み書きする）ので、戻しても困らない。
      → `plan` で今の見出しと書き直した後の見出しを見せる。人が確かめてから `apply-header` で書く
        （--confirm-spreadsheet-id にこの環境のシート ID を手で入れたときだけ。write_gate と safety を通す）。
癖 10: 自動分類が付ける TRAVEL（出張）・HOLIDAY（休み）が 01_Settings の種別マスタに無い。
      → `plan` で足す行（行番号・コード・名前・色・並び・有効）を見せる。01_Settings のマスタの行は VPS からは書かない
        （シートが正。安全装置も許さない）。切り替えの手順で、オーナーに見せてから人がシートに入れる（貼り付け用の TSV を出す）。

使い方（VPS。worker のコンテナ）:
  docker compose exec -T worker python -m tools.cutover_sheet_fixes plan
  docker compose exec -T worker python -m tools.cutover_sheet_fixes apply-header --confirm-spreadsheet-id <ID>
終了コード: 0＝成功（plan は案を出せた）、2＝止めた。
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Optional

from app.constants import EVENTS_HEADER_ROW, TAB_EVENTS, TAB_SETTINGS
from app.services import master_sync
from app.services import sheet_codec as codec
from app.services.sheets_api import SheetsError, a1, sheet_id_by_title


class CutoverStop(RuntimeError):
    """手直しを止める理由。"""


# ===== 癖 9: 03_Events の見出し =====


def header_plan(current_row: list) -> dict:
    """今の 5 行目（A〜U）と、書き直した後の見出し。"""
    current = [codec.js_string(codec.cell_at(current_row, i)) for i in range(codec.EVENTS.width)]
    desired = list(codec.EVENTS_HEADER_NAMES)
    changes = [{"column": chr(65 + i), "from": current[i], "to": desired[i]}
               for i in range(len(desired)) if current[i] != desired[i]]
    return {"row": EVENTS_HEADER_ROW, "current": current, "desired": desired, "changes": changes,
            "needed": bool(changes)}


def header_request(sheet_id: int) -> dict:
    """5 行目 A〜U を今の列の名前（文字）で書く updateCells。"""
    return {"updateCells": {
        "start": {"sheetId": sheet_id, "rowIndex": EVENTS_HEADER_ROW - 1, "columnIndex": 0},
        "rows": [{"values": [{"userEnteredValue": {"stringValue": name}} for name in codec.EVENTS_HEADER_NAMES]}],
        "fields": "userEnteredValue",
    }}


# ===== 癖 10: 種別マスタ =====


def master_plan(settings_unformatted: list, settings_formatted: list) -> dict:
    types = master_sync.parse_types(settings_unformatted, settings_formatted)
    occupied = {r for r in range(1, len(settings_unformatted) + 1)
                if not codec.row_is_blank(codec.grid_row(settings_unformatted, r)[:5])}
    plan = master_sync.missing_type_rows(types, occupied_rows=occupied)
    plan["paste"] = [{"range": f"{TAB_SETTINGS}!A{r['row']}:E{r['row']}",
                      "tsv": "\t".join("TRUE" if v is True else str(v) for v in r["values"])} for r in plan["rows"]]
    plan["existing"] = [{"row": t["sheet_row"], "code": t["code"], "label": t["label"], "color": t["color"],
                         "sort": t["sort_text"], "enabled": t["enabled_text"]} for t in types
                        if t["sheet_row"] < master_sync.SETTINGS_STATUSES_START_ROW]
    return plan


# ===== 実行 =====


def plan(api: Any, spreadsheet_id: str) -> dict:
    """読むだけ。見出しとマスタの案。"""
    header = api.get_values(spreadsheet_id, a1(TAB_EVENTS, f"A{EVENTS_HEADER_ROW}:U{EVENTS_HEADER_ROW}"),
                            "FORMATTED_VALUE")
    u, f = api.read_both(spreadsheet_id, [a1(TAB_SETTINGS, "A1:E")])
    return {"spreadsheetId": spreadsheet_id, "header": header_plan(header[0] if header else []),
            "typeMaster": master_plan(u[0], f[0])}


def apply_header(api: Any, spreadsheet_id: str, *, confirm_id: str, gate: tuple[bool, str]) -> dict:
    """見出しを書き直す（人が plan を見て、ID を手で入れたときだけ）。"""
    if (confirm_id or "").strip() != spreadsheet_id:
        raise CutoverStop("--confirm-spreadsheet-id がこの環境のスプレッドシートの ID と違います。書きません")
    allowed, reason = gate
    if not allowed:
        raise CutoverStop("書き込みの関所が閉じています。書きません: " + reason)
    before = plan(api, spreadsheet_id)["header"]
    if not before["needed"]:
        return {"ok": True, "written": False, "header": before}
    meta = api.get_spreadsheet(spreadsheet_id)
    sheet_id = sheet_id_by_title(meta, TAB_EVENTS)
    if sheet_id is None:
        raise CutoverStop(f"タブ「{TAB_EVENTS}」がありません")
    # 見出しの行は安全装置が止める。この道具だけ、明示の引数（allow_header_rewrite と手で入れた ID）で通す
    api.batch_update(spreadsheet_id, [header_request(sheet_id)], tab=TAB_EVENTS, purpose="row_sync",
                     allow_header_rewrite=True, header_confirm_id=confirm_id)
    after = plan(api, spreadsheet_id)["header"]
    return {"ok": not after["needed"], "written": True, "before": before["current"], "after": after["current"]}


def main(argv: Optional[list] = None) -> int:  # pragma: no cover - VPS で動かす
    parser = argparse.ArgumentParser(prog="python -m tools.cutover_sheet_fixes")
    parser.add_argument("op", choices=["plan", "apply-header"])
    parser.add_argument("--confirm-spreadsheet-id", default="")
    args = parser.parse_args(argv)
    try:
        from app.config import get_settings
        from app.db import get_sessionmaker
        from app.services import write_gate
        from app.services.sheets_api import SheetsApi

        settings = get_settings()
        sid = settings.db_spreadsheet_id
        with get_sessionmaker()() as db:
            api = SheetsApi.for_db(db, settings)
            gate = write_gate.check(db, settings)
        if args.op == "plan":
            result = plan(api, sid)
        else:
            result = apply_header(api, sid, confirm_id=args.confirm_spreadsheet_id, gate=gate)
    except (CutoverStop, SheetsError) as error:
        print(f"止めました: {error}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=1, default=str))
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
