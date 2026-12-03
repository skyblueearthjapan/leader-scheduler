"""行の反映（DB → シート。担当 D。仕様書 7-1・7-2）。

worker の行の反映のレーン（全体で 1 本。2 秒ごと）が run_once(session_factory, limit=50) を呼ぶ。

0. 移行済みの印（sync_state の migration_completed_at。tools.migrate_from_sheets が成功したときだけ書く）が無ければ
   何もしない（空の DB でシートの既存行を上書きしないため。理由は job_runs とログに出す）。staging で
   STAGING_SPREADSHEET_ID が仮の値のときも何もしない。

1. outbox の desired_version > synced_version の行を選ぶ（blocked と再試行の待ちは除く）。新しい行（sheet_row が NULL）は
   seq 順（前の新しい行が待ちなら後ろも待つ＝作った順を守る）、ほかは first_dirty_at 順。
2. write_gate.check が通らなければ何も書かず、理由を返す（止めたことは job_runs の kind='row_sync' に 1 回だけ残す）。
   スプレッドシートの時間帯（properties.timeZone）が DB_SHEET_TIMEZONE と違うときも書かない。
   production は、さらに書く直前に本番シートの 01_Settings を読み直し（write_gate.live_check）、
   vps_migrated_to_url が PUBLIC_ORIGIN と違えば書かない。
3. 03_Events・04_DaySettings・05_Notes: タブを読み、DB の sheet_row の行の A 列（キー）が DB と同じか確かめる。
   違えば A 列から探し直し（ほかの DB の行のものでない行）、見つからなければ書かずに blocked。
   新しい行は「どれかの列に値がある最後の行」（GAS の getLastRow）の次へ、作った順に書く。行の数が足りなければ
   appendDimension（末尾だけ）。values.append は使わない（罠 86。安全装置も許さない）。書いた位置を sheet_row に入れる。
   書きかけで落ちた新しい行（同じキーで、どの DB の行のものでもない行）があれば、その行を使う（拾う）。
   タブが無いときは、そのタブの仕事だけ blocked にして、ほかのタブは続ける。
4. 書くのは synced_values（最後にシートへ書いた値）と違う列だけ。新しい行は全列。型は sheet_codec（GAS と同じ形）。
   拾った行は、まずシートの値を読み、DB と違う列だけを書く。DB が持っていない列（board_ 列 L〜N・P・Q・S・T）で、
   DB が空・シートに値がある列は書かずに残し、job_runs（kind='row_sync'、preserved）とログに記録する。
   04_DaySettings で外した日（type=''）は B〜E を空にする（行は消さない。7-2）。まだ行の無い外した日は書かない。
5. 01_Settings: gcal_last_sync_at の値の 1 セルだけ（SheetsApi.write_setting_value が A 列のキーを確かめてから書く）。
   行は sheet_settings（master_sync が読んだ 01_Settings）の同じキーの最初の行（GAS の setGcalSyncSetting_ と同じ）。
   キーの行が無ければ足さずに blocked。gcal_sync_token は書かない（キーの行も残す）。
6. タブごとにまとめて 1 回の spreadsheets.batchUpdate（updateCells だけ）。失敗したら行ごとに書き直し、失敗した行だけ
   10 秒・30 秒・1 分・2 分・5 分、以後 5 分ごとに再試行（state='retry'・attempts・last_error）。
   安全装置（UnsafeWriteError）に止められた行は state='blocked'（再試行しない。管理者が unblock する）。
7. 書けたら synced_version＝読んだ時点の row_version、synced_values を書いた列だけ更新する。

管理者が見る形: status(db)（待ち・再試行・blocked の一覧・最後の停止の理由）。手で直す:
`python -m app.services.row_sync status|unblock <table> <pk>|reappend <table> <pk>`。
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import safety, sheet_queue, timeutil
from app.constants import KEY_GCAL_LAST_SYNC_AT
from app.models import SYNCED_TABLES, JobRun, Outbox
from app.safety import UnsafeWriteError
from app.services import sheet_codec as codec
from app.services import write_gate
from app.services.sheets_api import SheetsApi, SheetsError, a1, sheet_id_by_title, spreadsheet_timezone

log = logging.getLogger(__name__)

RETRY_DELAYS = (10, 30, 60, 120, 300)  # 秒。以後は 300 秒ごと
BACKOFF_SECONDS = 30  # Sheets API そのものが失敗したとき、レーン全体で待つ
RUN_KIND = "row_sync"  # job_runs の kind（止めた・再開した記録）
ROW_TABLES = ("events", "day_settings", "notes")
READ_LAST_COLUMN = "Z"  # 「どれかの列に値がある最後の行」を見る右端
# 拾った行で、DB が空ならシートの値を空で上書きしない列（DB が持っていないかもしれない画面の書き足し）
PRESERVE_ON_ADOPT = {"events": frozenset({"board_title", "board_location", "board_memo", "display_order", "pin",
                                          "board_updated_at", "board_updated_by"})}


class LaneHalt(RuntimeError):
    """レーンを止める理由（時間帯の違い・関所が閉じている）。行ごとの再試行はしない。"""


class TabMissing(LaneHalt):
    """タブが無い（そのタブの仕事だけ blocked にして、ほかのタブは続ける）。"""


@dataclass
class _Lane:
    halted: str = ""
    backoff_until: datetime | None = None


_lane = _Lane()


def reset_lane() -> None:
    """試験用・手での再開用。"""
    global _lane
    _lane = _Lane()


def _default_api(session_factory: Callable[[], Session], app_settings: Any) -> SheetsApi:
    with session_factory() as db:
        return SheetsApi.for_db(db, app_settings)


# 試験で差し替える（偽の Sheets API を返す関数）
api_factory: Callable[[Callable[[], Session], Any], SheetsApi] = _default_api


def _settings(app_settings: Any):
    if app_settings is not None:
        return app_settings
    from app.config import get_settings

    return get_settings()


# ===== 仕事 =====


@dataclass
class Work:
    table: str
    pk: str
    version: int
    values: dict  # 属性名 → 論理の値（DB の今）
    kinds: dict  # 行の cell_kinds
    synced: dict  # outbox.synced_values（KINDS_KEY を含む）
    sheet_row: int | None
    seq: int
    first_dirty_at: datetime | None
    target_row: int | None = None
    adopted: bool = False
    attrs: list[str] | None = None  # 書く列（属性名）
    written: dict | None = None  # 書いた列の canonical（＋KINDS_KEY）
    skip_write: bool = False  # 書く物が無い（外した日でまだ行が無い など）
    error: str = ""
    blocked: str = ""
    assume_synced: list[str] = field(default_factory=list)  # 拾った行で書かずに「反映済み」とする列
    preserved: list[dict] = field(default_factory=list)  # 拾った行で空で上書きしなかった列（記録）

    @property
    def spec(self) -> codec.TabSpec | None:
        return codec.SPECS.get(self.table)

    @property
    def is_new(self) -> bool:
        return self.sheet_row is None and not self.adopted

    @property
    def key(self) -> str:
        spec = self.spec
        return codec.row_key(spec, self.values.get(spec.key_attr)) if spec else self.pk


def _work_for(db: Session, st: Outbox) -> Work | None:
    model = SYNCED_TABLES.get(st.table_name)
    if model is None:
        return None
    row = db.get(model, sheet_queue.pk_value(st.table_name, st.pk))
    if row is None:
        return None
    spec = codec.SPECS.get(st.table_name)
    if spec is not None:
        values = codec.db_values(spec, row)
        kinds = dict(row.cell_kinds or {})
    else:  # sync_state（01_Settings の 1 セル）
        values = {"value": row.value or ""}
        kinds = {}
    return Work(table=st.table_name, pk=st.pk, version=int(row.row_version), values=values, kinds=kinds,
                synced=dict(st.synced_values or {}), sheet_row=row.sheet_row, seq=int(st.seq or 0),
                first_dirty_at=st.first_dirty_at)


def select_work(db: Session, limit: int, now: datetime) -> tuple[list[Work], list[tuple[str, str, str]]]:
    """書く仕事（limit 件まで）と、DB に行が無い outbox（table, pk, 理由）。"""
    states = list(db.scalars(select(Outbox).where(Outbox.desired_version > Outbox.synced_version,
                                                  Outbox.state != "blocked")))
    missing: list[tuple[str, str, str]] = []
    new: list[tuple[Work, bool]] = []
    existing: list[Work] = []
    for st in states:
        work = _work_for(db, st)
        if work is None:
            missing.append((st.table_name, st.pk, "DB に行がありません"))
            continue
        ready = st.next_try_at is None or _aware(st.next_try_at) <= now
        if work.table in ROW_TABLES and work.sheet_row is None:
            new.append((work, ready))
        elif ready:
            existing.append(work)
    chosen: list[Work] = []
    for work, ready in sorted(new, key=lambda p: p[0].seq):
        if not ready:
            break  # 前の新しい行が待ちなら、後ろも待つ（作った順を守る）
        chosen.append(work)
    far = datetime.max.replace(tzinfo=timeutil.UTC)
    existing.sort(key=lambda w: (_aware(w.first_dirty_at) if w.first_dirty_at else far, w.seq))
    chosen.extend(existing)
    return chosen[:limit], missing


def _aware(v: datetime) -> datetime:
    return v if v.tzinfo else v.replace(tzinfo=timeutil.UTC)


# ===== タブ =====


@dataclass
class TabState:
    spec: codec.TabSpec
    sheet_id: int
    row_count: int
    keys: dict[int, str]  # 行 → キー（比べる形）
    last_data_row: int
    grid: list = field(default_factory=list)

    def rows_with_key(self, key: str) -> list[int]:
        return sorted(r for r, k in self.keys.items() if k == key)


def _grid_props(meta: dict, tab: str) -> dict:
    for s in meta.get("sheets", []):
        if s["properties"]["title"] == tab:
            return s["properties"].get("gridProperties") or {}
    return {}


def load_tab(api: SheetsApi, sid: str, meta: dict, spec: codec.TabSpec, tz: Any) -> TabState:
    """タブのデータ行を読み、キーと「どれかの列に値がある最後の行」を求める。タブが無ければ LaneHalt。"""
    sheet_id = sheet_id_by_title(meta, spec.tab)
    if sheet_id is None:
        raise TabMissing(f"タブ「{spec.tab}」がありません（タブは作りません）。このタブの行の反映を止めました。")
    row_count = int(_grid_props(meta, spec.tab).get("rowCount") or 0)
    grid = api.get_values(sid, a1(spec.tab, f"A{spec.start_row}:{READ_LAST_COLUMN}"), "UNFORMATTED_VALUE")
    keys: dict[int, str] = {}
    last = spec.start_row - 1
    for i, row in enumerate(grid):
        r = spec.start_row + i
        if not codec.row_is_blank(row):
            last = r
        value, _kind = codec.decode_cell(spec.columns[0], codec.cell_at(row, 0), "", tz)
        key = codec.row_key(spec, value)
        if key:
            keys[r] = key
    return TabState(spec=spec, sheet_id=sheet_id, row_count=row_count, keys=keys, last_data_row=last, grid=grid)


def claimed_rows(db: Session, spec: codec.TabSpec) -> dict[int, tuple[str, str]]:
    """DB で sheet_row を持つ行（行番号 → (outbox の pk, キー)）。"""
    model = SYNCED_TABLES[spec.table]
    out: dict[int, tuple[str, str]] = {}
    for row in db.scalars(select(model).where(model.sheet_row.is_not(None))):
        key_value = getattr(row, spec.key_attr)
        out[int(row.sheet_row)] = (sheet_queue.pk_text(spec.table, key_value), codec.row_key(spec, key_value))
    return out


def place_rows(tab: TabState, works: list[Work], claimed: dict[int, tuple[str, str]]) -> None:
    """今ある行の位置をキーで確かめ（違えば探し直す）、新しい行の位置を決める。"""
    next_row = max(tab.last_data_row, tab.spec.start_row - 1) + 1
    taken = dict(claimed)

    def owned_by_other(r: int, pk: str) -> bool:
        owner = taken.get(r)
        return owner is not None and owner[0] != pk and tab.keys.get(r, "") == owner[1]

    for w in works:
        key = w.key
        if not key:
            w.blocked = f"{tab.spec.tab}: キー（A 列）が空の行は書きません"
            continue
        if w.sheet_row is not None:
            if tab.keys.get(w.sheet_row) == key:
                w.target_row = w.sheet_row
                continue
            found = [r for r in tab.rows_with_key(key) if not owned_by_other(r, w.pk)]
            if not found:
                w.blocked = (f"{tab.spec.tab} の {w.sheet_row} 行目のキーが DB と違い、A 列にも見つかりません"
                             f"（{key}）。書きません")
                continue
            w.target_row = found[0]
            taken[w.target_row] = (w.pk, key)
            continue
        found = [r for r in tab.rows_with_key(key) if r not in taken]
        if found:
            w.target_row = found[0]
            w.adopted = True  # 書きかけで落ちた行・人が先に足した行。全列を書き直す
        elif w.table == "day_settings" and not w.values.get("type"):
            w.skip_write = True  # 外した日でシートに行が無い（GAS も行を作らない）
            continue
        else:
            w.target_row = next_row
            next_row += 1
        taken[w.target_row] = (w.pk, key)


def adopted_attrs(tab: TabState, w: Work, tz: Any) -> list[str]:
    """拾った行の書く列: シートの今の値と DB が違う列だけ。

    DB が持っていない列（PRESERVE_ON_ADOPT）で DB が空・シートに値があるものは書かず、w.preserved に記録する。
    書かない列は w.assume_synced に入れ、DB の今の値で「反映済み」とする（次の回に空で書き直さない）。
    """
    spec = tab.spec
    urow = codec.grid_row(tab.grid, w.target_row, spec.start_row)
    protect = PRESERVE_ON_ADOPT.get(w.table, frozenset())
    out: list[str] = []
    for i, col in enumerate(spec.columns):
        raw = codec.cell_at(urow, i)
        value, _kind = codec.decode_cell(col, raw, "", tz)
        if col.kind == "date" and value is None and not codec.is_blank(raw):
            value = codec.js_string(raw)
        sheet = codec.canonical(col, value)
        current = codec.canonical(col, w.values.get(col.attr))
        if sheet == current:
            w.assume_synced.append(col.attr)
            continue
        db_empty = current in ("", "FALSE")
        sheet_has = sheet not in ("", "FALSE")
        if col.attr in protect and db_empty and sheet_has:
            w.assume_synced.append(col.attr)
            w.preserved.append({"table": w.table, "pk": w.pk, "row": w.target_row, "attr": col.attr,
                                "sheet": sheet[:200]})
            continue
        out.append(col.attr)
    return out


def changed_attrs(w: Work) -> list[str]:
    """書く列。新しい行は全列、今ある行は synced_values と違う列だけ（拾った行は adopted_attrs）。"""
    spec = w.spec
    if w.is_new:
        return [c.attr for c in spec.columns]
    out = []
    for c in spec.columns:
        current = codec.canonical(c, w.values.get(c.attr))
        if c.attr not in w.synced or w.synced.get(c.attr) != current:
            out.append(c.attr)
    return out


def cell_requests(tab: TabState, w: Work, tz: Any) -> tuple[list[dict], dict]:
    """1 行の書く列 → updateCells の要求（続いた列はまとめる）と、書いた型（属性名 → 型。空は None）。"""
    spec = tab.spec
    reqs: list[dict] = []
    kinds: dict = {}
    run: list[tuple[int, dict, str]] = []

    def flush() -> None:
        if not run:
            return
        fields = sorted({f for _, _, fs in run for f in fs.split(",")})
        reqs.append({"updateCells": {
            "start": {"sheetId": tab.sheet_id, "rowIndex": w.target_row - 1, "columnIndex": run[0][0]},
            "rows": [{"values": [cell for _, cell, _ in run]}],
            "fields": ",".join(fields),
        }})
        run.clear()

    wanted = set(w.attrs or [])
    for i, col in enumerate(spec.columns):
        if col.attr not in wanted:
            flush()
            continue
        enc = codec.encode_cell(col, w.values.get(col.attr), w.kinds.get(col.attr), tz)
        kinds[col.attr] = enc["kind"]
        if run and run[-1][2] != enc["fields"]:
            flush()
        run.append((i, enc["cell"], enc["fields"]))
    flush()
    return reqs, kinds


def merge_synced(current: dict | None, written: dict) -> dict:
    """今の synced_values に、書いた列だけを重ねる。"""
    out = dict(current or {})
    kinds = dict(out.get(codec.KINDS_KEY) or {})
    for attr, kind in (written.get(codec.KINDS_KEY) or {}).items():
        if kind is None:
            kinds.pop(attr, None)
        else:
            kinds[attr] = kind
    out.update({k: v for k, v in written.items() if k != codec.KINDS_KEY})
    out[codec.KINDS_KEY] = kinds
    return out


def _snap(w: Work, kinds: dict) -> dict:
    spec = w.spec
    attrs = list(w.attrs or []) + [a for a in w.assume_synced if a not in (w.attrs or [])]
    snap = {a: codec.canonical(spec.column(a), w.values.get(a)) for a in attrs}
    snap[codec.KINDS_KEY] = kinds
    return snap


def write_tab(api: SheetsApi, sid: str, tab: TabState, works: list[Work], tz: Any, *, purpose: str) -> None:
    """場所と列が決まった行を書く。失敗した行は work.error。UnsafeWriteError はそのまま投げる。"""
    plans: list[tuple[Work, list[dict], dict]] = []
    for w in works:
        if w.blocked or w.skip_write:
            continue
        if not w.attrs:
            w.written = _snap(w, {})
            continue
        reqs, kinds = cell_requests(tab, w, tz)
        plans.append((w, reqs, kinds))
    if not plans:
        return
    need = max(w.target_row for w, _, _ in plans)
    if need > tab.row_count:
        api.append_rows(sid, tab.spec.tab, need - tab.row_count, purpose=purpose)
        tab.row_count = need
    all_reqs = [r for _, reqs, _ in plans for r in reqs]
    try:
        api.batch_update(sid, all_reqs, tab=tab.spec.tab, purpose=purpose)
        for w, _, kinds in plans:
            w.written = _snap(w, kinds)
        return
    except UnsafeWriteError:
        raise
    except SheetsError as error:
        log.warning("row_sync: %s のまとめ書きが失敗しました。行ごとに書き直します: %s", tab.spec.tab, error)
    new_failed = False
    for w, reqs, kinds in plans:
        if w.is_new and new_failed:
            w.error = "前の新しい行が書けなかったため、作った順を守って待ちます"
            continue
        try:
            api.batch_update(sid, reqs, tab=tab.spec.tab, purpose=purpose)
        except UnsafeWriteError:
            raise
        except SheetsError as error:
            w.error = str(error)[:1000]
            new_failed = new_failed or w.is_new
            continue
        w.written = _snap(w, kinds)


def settings_row_for(db: Session, key: str) -> int | None:
    """01_Settings で key の行（上から最初。GAS の setGcalSyncSetting_ と同じ。safety が書く行の照合にも使う）。"""
    return safety.settings_row_for(db, key)


def write_setting(api: SheetsApi, sid: str, w: Work, row: int | None, *, purpose: str) -> None:
    if w.pk != KEY_GCAL_LAST_SYNC_AT:
        w.blocked = f"01_Settings のキー「{w.pk}」は書きません"
        return
    if row is None:
        w.blocked = f"01_Settings にキー「{w.pk}」の行がありません（VPS はキーの行を足しません）"
        return
    w.target_row = row
    value = str(w.values.get("value") or "")
    if w.synced.get("value") == value and w.sheet_row == row:
        w.written = {codec.KINDS_KEY: {}}
        w.attrs = []
        return
    try:
        api.write_setting_value(sid, w.pk, row, value, allowed_row=row, purpose=purpose)
    except UnsafeWriteError:
        raise
    except SheetsError as error:
        w.error = str(error)[:1000]
        return
    w.attrs = ["value"]
    w.written = {"value": value, codec.KINDS_KEY: {}}


# ===== 記録 =====


def _retry_delay(attempts: int) -> int:
    return RETRY_DELAYS[min(max(attempts, 1), len(RETRY_DELAYS)) - 1]


def _record(session_factory, ok: bool, summary: dict) -> None:
    now = timeutil.now_utc()
    with session_factory() as db:
        db.add(JobRun(kind=RUN_KIND, started_at=now, finished_at=now, ok=ok, summary_json=summary))
        db.commit()


def _halt(session_factory, reason: str) -> None:
    """止めた理由を記録する（理由が変わったときだけ job_runs に 1 行）。"""
    if _lane.halted != reason:
        log.error("row_sync halted: %s", reason)
        _record(session_factory, False, {"halted": True, "reason": reason})
    _lane.halted = reason


def _resume(session_factory) -> None:
    if _lane.halted:
        _record(session_factory, True, {"resumed": True, "previousReason": _lane.halted})
        _lane.halted = ""


def save_results(session_factory, works: list[Work], missing: list[tuple[str, str, str]], now: datetime) -> dict:
    counts = {"written": 0, "failed": 0, "blocked": 0}
    with session_factory() as db:
        for table, pk, reason in missing:
            st = db.get(Outbox, (table, pk))
            if st is not None:
                st.state, st.last_error = "blocked", reason
                counts["blocked"] += 1
        for w in works:
            st = db.get(Outbox, (w.table, w.pk))
            if st is None:
                continue
            if w.blocked:
                st.state, st.last_error = "blocked", w.blocked[:1000]
                counts["blocked"] += 1
                continue
            if w.error:
                st.attempts = int(st.attempts or 0) + 1
                st.state = "retry"
                st.last_error = w.error[:1000]
                st.next_try_at = now + timedelta(seconds=_retry_delay(st.attempts))
                counts["failed"] += 1
                continue
            if w.written is None and not w.skip_write:
                continue  # 書く所まで進まなかった（途中で止めた）
            st.synced_version = max(int(st.synced_version or 0), w.version)
            if w.written:
                st.synced_values = merge_synced(st.synced_values, w.written)
            st.state, st.attempts, st.last_error = "ok", 0, ""
            st.last_synced_at = now
            if st.desired_version <= st.synced_version:
                st.first_dirty_at = None
                st.next_try_at = None
            else:
                st.next_try_at = now
            if w.target_row is not None and w.target_row != w.sheet_row:
                model = SYNCED_TABLES[w.table]
                row = db.get(model, sheet_queue.pk_value(w.table, w.pk))
                if row is not None:
                    row.sheet_row = w.target_row
            if w.written and w.written.get(codec.KINDS_KEY) and w.table in ROW_TABLES:
                # 書いた型を行の cell_kinds に重ねる（次に書くときも同じ型で書く）
                model = SYNCED_TABLES[w.table]
                row = db.get(model, sheet_queue.pk_value(w.table, w.pk))
                if row is not None:
                    kinds = dict(row.cell_kinds or {})
                    for attr, kind in w.written[codec.KINDS_KEY].items():
                        if kind is not None:
                            kinds[attr] = kind
                    if kinds != (row.cell_kinds or {}):
                        row.cell_kinds = kinds
            counts["written"] += 1
        db.commit()
    return counts


# ===== 1 回分 =====


def run_once(session_factory: Callable[[], Session], limit: int = 50, *, api: SheetsApi | None = None,
             app_settings: Any = None) -> dict:
    """行の反映を 1 回。戻り値 {ok, written, skipped, blocked, failed, gate}（止めたときは halted も）。"""
    settings = _settings(app_settings)
    now = timeutil.now_utc()
    empty = {"ok": True, "written": 0, "skipped": 0, "blocked": 0, "failed": 0, "gate": ""}
    if _lane.backoff_until and now < _lane.backoff_until:
        return {**empty, "ok": False, "error": "一時的な失敗の後の待ち"}
    if not getattr(settings, "sheets_enabled", True):
        _halt(session_factory, "ステージングのシートがまだありません（STAGING_SPREADSHEET_ID が仮の値）")
        return {**empty, "ok": False, "halted": "STAGING_SHEET_NOT_SET"}
    with session_factory() as db:
        if not write_gate.migration_completed(db):
            _halt(session_factory, write_gate.NOT_MIGRATED_REASON)
            return {**empty, "ok": False, "halted": write_gate.NOT_MIGRATED_REASON}
        works, missing = select_work(db, limit, now)
    if not works and not missing:
        return empty
    if works:
        with session_factory() as db:
            allowed, reason = write_gate.check(db, settings, now)
        if not allowed:
            _halt(session_factory, "書き込みの関所: " + reason)
            return {**empty, "ok": False, "skipped": len(works), "gate": reason}
    sid = settings.db_spreadsheet_id
    tz = settings.db_sheet_tz
    try:
        if works:
            if api is None:
                api = api_factory(session_factory, settings)
            meta = api.get_spreadsheet(sid)
            sheet_tz = spreadsheet_timezone(meta)
            if sheet_tz != settings.db_sheet_timezone:
                raise LaneHalt(f"スプレッドシートの時間帯（{sheet_tz or '空'}）が DB_SHEET_TIMEZONE"
                               f"（{settings.db_sheet_timezone}）と違うため、行の反映を止めました。")
            # production: 書く直前に本番シートの移転モードの印を読み直す（DB に写した値は数分古いことがある）
            live_ok, live_reason = write_gate.live_check(api, sid, settings)
            if not live_ok:
                raise LaneHalt("書き込みの関所: " + live_reason)
            for table in ROW_TABLES:
                group = [w for w in works if w.table == table]
                if not group:
                    continue
                spec = codec.SPECS[table]
                try:
                    tab = load_tab(api, sid, meta, spec, tz)
                except TabMissing as missing_tab:
                    log.error("row_sync: %s", missing_tab)
                    for w in group:
                        w.blocked = str(missing_tab)
                    continue
                with session_factory() as db:
                    claimed = claimed_rows(db, spec)
                place_rows(tab, group, claimed)
                for w in group:
                    if not w.blocked and not w.skip_write:
                        w.attrs = adopted_attrs(tab, w, tz) if w.adopted else changed_attrs(w)
                write_tab(api, sid, tab, group, tz, purpose="row_sync")
            settings_works = [w for w in works if w.table == "sync_state"]
            if settings_works:
                with session_factory() as db:
                    rows = {w.pk: settings_row_for(db, w.pk) for w in settings_works}
                for w in settings_works:
                    write_setting(api, sid, w, rows[w.pk], purpose="row_sync")
    except UnsafeWriteError as error:
        reason = f"安全装置が書き込みを止めました: {error}"
        for w in works:
            if w.written is None and not w.error:
                w.blocked = reason
        _halt(session_factory, reason)
        counts = save_results(session_factory, works, missing, timeutil.now_utc())
        return {**empty, **counts, "ok": False, "halted": reason}
    except LaneHalt as halt:
        _halt(session_factory, str(halt))
        return {**empty, "ok": False, "halted": str(halt), "skipped": len(works)}
    except SheetsError as error:
        log.warning("row_sync: Sheets API が失敗しました: %s", error)
        _lane.backoff_until = now + timedelta(seconds=BACKOFF_SECONDS)
        for w in works:
            if w.written is None and not w.blocked and not w.skip_write:
                w.error = w.error or str(error)[:1000]
        counts = save_results(session_factory, works, missing, timeutil.now_utc())
        return {**empty, **counts, "ok": False, "error": str(error)[:500]}
    except Exception as error:  # noqa: BLE001 - 委任が無いなど。次の回にもう一度
        log.exception("row_sync failed")
        _lane.backoff_until = now + timedelta(seconds=BACKOFF_SECONDS)
        return {**empty, "ok": False, "error": f"{type(error).__name__}: {error}"[:500], "skipped": len(works)}
    _resume(session_factory)
    counts = save_results(session_factory, works, missing, timeutil.now_utc())
    preserved = [p for w in works for p in w.preserved]
    result = {**empty, **counts, "ok": counts["failed"] == 0 and counts["blocked"] == 0}
    if preserved:
        log.warning("row_sync: 拾った行で、DB が空・シートに値がある列を空で上書きしませんでした: %s", preserved[:20])
        _record(session_factory, True, {"preserved": preserved[:200], "preservedCount": len(preserved)})
        result["preserved"] = len(preserved)
    return result


# ===== 管理者の欄と手での操作 =====


def status(db: Session) -> dict:
    """反映の待ち・再試行・blocked の一覧・最後の停止（管理者の診断）。"""
    now = timeutil.now_utc()
    dirty = Outbox.desired_version > Outbox.synced_version
    pending = sheet_queue.pending_count(db)
    oldest = db.scalar(select(func.min(Outbox.first_dirty_at)).where(dirty))
    retry = int(db.scalar(select(func.count()).select_from(Outbox).where(Outbox.state == "retry")) or 0)
    blocked = [{"table": s.table_name, "pk": s.pk, "error": s.last_error}
               for s in db.scalars(select(Outbox).where(Outbox.state == "blocked").order_by(Outbox.seq).limit(50))]
    errors = [{"table": s.table_name, "pk": s.pk, "attempts": s.attempts, "error": s.last_error,
               "nextTryAt": s.next_try_at.isoformat() if s.next_try_at else ""}
              for s in db.scalars(select(Outbox).where(Outbox.state == "retry").order_by(Outbox.seq).limit(50))]
    last = db.scalars(select(JobRun).where(JobRun.kind == RUN_KIND).order_by(JobRun.id.desc()).limit(1)).first()
    halted = bool(last and not last.ok and (last.summary_json or {}).get("halted"))
    lag = (now - _aware(oldest)).total_seconds() if oldest else 0
    return {"pending": pending, "retry": retry, "retryRows": errors, "blocked": blocked,
            "oldestDirtySeconds": lag, "halted": halted,
            "haltReason": (last.summary_json or {}).get("reason", "") if halted else ""}


def unblock(db: Session, table: str, pk: str) -> bool:
    """blocked の行をもう一度試す（管理者がシートを直した後。commit は呼ぶ側）。"""
    st = db.get(Outbox, (table, str(pk)))
    if st is None or st.state != "blocked":
        return False
    st.state, st.attempts, st.last_error = "ok", 0, ""
    st.next_try_at = timeutil.now_utc()
    return True


def reappend_blocked(db: Session, table: str, pk: str) -> bool:
    """blocked の行（人がシートの行を消したなど）を、末尾に新しい行として書き直す印にする（commit は呼ぶ側）。"""
    st = db.get(Outbox, (table, str(pk)))
    model = SYNCED_TABLES.get(table)
    if st is None or st.state != "blocked" or model is None or table not in ROW_TABLES:
        return False
    row = db.get(model, sheet_queue.pk_value(table, str(pk)))
    if row is None:
        return False
    row.sheet_row = None
    st.state, st.attempts, st.last_error = "ok", 0, ""
    st.synced_values = {}
    st.next_try_at = timeutil.now_utc()
    db.flush()
    sheet_queue.mark_dirty(db, table, str(pk))
    return True


def register_worker() -> None:
    """行の反映のレーンは worker が run_once を 2 秒ごとに直接呼ぶ（app.worker の row_sync スレッド）。予定は足さない。"""
    return None


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - VPS で動かす
    """docker compose exec worker python -m app.services.row_sync status|unblock <table> <pk>|reappend <table> <pk>"""
    import argparse
    import json

    from app.db import get_sessionmaker

    parser = argparse.ArgumentParser(prog="python -m app.services.row_sync")
    parser.add_argument("op", choices=["status", "unblock", "reappend"])
    parser.add_argument("table", nargs="?", choices=list(SYNCED_TABLES))
    parser.add_argument("pk", nargs="?")
    args = parser.parse_args(argv)
    with get_sessionmaker()() as db:
        if args.op == "status":
            print(json.dumps(status(db), ensure_ascii=False, indent=1, default=str))
            return 0
        if not args.table or not args.pk:
            parser.error("table と pk が要ります")
        done = (unblock if args.op == "unblock" else reappend_blocked)(db, args.table, args.pk)
        db.commit()
    print("ok" if done else "blocked の行が見つかりません")
    return 0 if done else 1


if __name__ == "__main__":  # pragma: no cover
    import sys

    sys.exit(main())


__all__ = ["run_once", "status", "unblock", "reappend_blocked", "TabState", "Work", "load_tab"]
