"""カレンダー → DB の 1 方向同期（担当 C。仕様書 6 章）。GAS の syncFromGcalToSheet・gcalEventToPatch_ を写す。

- sync_once(db, *, reason) -> dict: 範囲（今月 1 日 − margin 〜 再来月 margin 日、Asia/Tokyo）の全件を
  showDeleted・singleEvents で読み（ページ送りあり。syncToken は使わない＝癖 2）、events に入れる。
  戻り値は GAS と同じ {ok, created, updated}（失敗は {ok:false, error}）に、内訳 deleted・refetched・skipped を足したもの。
  commit は呼び出し側（worker は run_scheduled、RPC は rpc.py）。
- classify_event_type(title, description) -> str: 自動分類（癖 10: マスタのコードにそろえる。会議系は MEET）。
- register_worker(): worker の予定 calendar_sync（CALENDAR_SYNC_MINUTES ごと）を登録する。

決まり:
- カレンダーには書かない（CalendarApi の GET だけ）。
- gcal_ 列（A〜K・U）と DB だけの列（end_date・last_seen_at）だけを書く。board_ 列・display_order・pin・hidden は触らない。
  type は新しい予定のときだけ自動分類で入れる（その後は画面が正）。
- 既にある予定は、カレンダーの updated が DB の gcal_updated より新しいときだけ gcal_ 列を書き直す（GAS と同じ）。
  reason='reset'（管理者の resetAndResync）のときは updated を比べずに書き直す（board_ 列は消さない）。
- 癖 3: 範囲の全件取得に出てこなかった DB の予定（範囲内・削除でない）は events.get で読み直し、日付・削除を直す
  （404・410 は削除扱い）。読み直すのは last_seen_at が REFETCH_STALE_MINUTES（30 分）より古い行だけ（毎回同じ行を
  読み直さない）。404・410 以外の失敗は記録して残りを続け、失敗した予定は次の回に回す。
- 行を長くロックしない: カレンダーを読む（一覧・読み直し）間は DB を読むだけにし、書くのはすべて読み終えた後。
  last_seen_at は確定の直前にまとめて 1 回の UPDATE で書く。
- 移行済みの印（write_gate.migration_completed）が無ければ何もしない（{ok:false, error:'NOT_MIGRATED'}）。
  manual（画面の GCal同期）は鍵を待たない（使用中なら LOCK_TIMEOUT）。読み直しの件数も少なくする（MANUAL_REFETCH_LIMIT）。
- 変わった行は sheet_queue.enqueue_event_row で積む。終わったら sync_state の gcal_last_sync_at を書いて積む。
  結果は sync_state の calendar_last_result（DB だけ）、失敗は calendar_last_error（DB だけ）に残す。
- 同時に 2 本走らない: PostgreSQL は pg_try_advisory_xact_lock(SYNC_LOCK_KEY)（確定・取り消しで外れる）。
  ほかの DB（試験の SQLite）はプロセスの中の鍵を、トランザクションの終わりで外す。
"""
from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import event as sa_event
from sqlalchemy import and_, or_, select, text, update
from sqlalchemy.orm import Session

from app import masters, sheet_queue, timeutil
from app.constants import (
    ERR_NOT_MIGRATED,
    KEY_GCAL_CALENDAR_ID,
    KEY_GCAL_LAST_SYNC_AT,
    KEY_GCAL_RANGE_MARGIN_DAYS,
    KEY_GCAL_SYNC_ENABLED,
    STATE_CALENDAR_LAST_ERROR,
)
from app.models import Event, SyncState
from app.services import write_gate

log = logging.getLogger(__name__)

# 同じ時刻に 2 本の同期（worker の予定と画面の「GCal同期」）が走らないための鍵（pg_advisory_xact_lock）
SYNC_LOCK_KEY = 739_510_001
# 鍵を待つ長さ（GAS の LockService.waitLock(30000) と同じ）。試験で 0 にする
LOCK_WAIT_SECONDS = 30.0
LOCK_POLL_SECONDS = 0.5
# 1 回の同期で読み直す（events.get）予定の上限。残りは次の回に回す
REFETCH_LIMIT = 100
# 画面の「GCal同期」で読み直す上限（画面を 100 秒以上待たせない）
MANUAL_REFETCH_LIMIT = 20
# 読み直すのは、最後に見えた・確かめた時刻（last_seen_at）がこの分数より古い行だけ
REFETCH_STALE_MINUTES = 30
DEFAULT_MARGIN_DAYS = 7
# DB だけの状態のキー（シートへは書かない）
STATE_CALENDAR_LAST_RESULT = "calendar_last_result"

REASONS = ("schedule", "manual", "reset")

_RULES: tuple[tuple[str, re.Pattern[str], bool], ...] = (
    # (種別, 照合, タイトルだけを見るか)。GAS の classifyEventType_ の順。MEETING は MEET にそろえる（癖 10）
    ("MEET", re.compile(r"会議|MTG|ミーティング|打合せ|打ち合わせ|定例", re.I), False),
    ("VISIT", re.compile(r"来客|来社|ご来社", re.I), False),
    ("MEET", re.compile(r"面会|面談|1on1|1:1", re.I), False),
    ("VIP", re.compile(r"VIP|役員|取締役", re.I), False),
    ("TRAVEL", re.compile(r"出張", re.I), False),
    ("TRAVEL", re.compile(r"^★"), True),
    ("OUT", re.compile(r"外出|移動|訪問", re.I), False),
    ("DINNER", re.compile(r"会食|懇親|食事|ディナー|ランチ", re.I), False),
    ("HOLIDAY", re.compile(r"休|有給|休暇", re.I), False),
)


def classify_event_type(title: str | None, description: str | None) -> str:
    """タイトルと説明から種別のコードを決める（GAS と同じ順・同じ照合。会議系は MEET）。"""
    t = str(title or "")
    text_ = t + " " + str(description or "")
    for code, pattern, title_only in _RULES:
        if pattern.search(t if title_only else text_):
            return code
    return "OTHER"


# ===== Calendar API の口（試験で差し替える） =====


def _default_api_factory(db: Session):
    from app.config import get_settings
    from app.services.calendar_api import CalendarApi

    return CalendarApi.for_db(db, get_settings())


api_factory: Callable[[Session], Any] = _default_api_factory


# ===== 範囲 =====


def margin_days(db: Session) -> int:
    """GAS: Number(gcal_range_margin_days || 7)。空・0・読めない値は 7。"""
    n = masters.js_number(masters.setting_value(db, KEY_GCAL_RANGE_MARGIN_DAYS))
    if math.isnan(n) or n == 0:
        return DEFAULT_MARGIN_DAYS
    return int(n)


def sync_range(now: datetime, margin: int) -> tuple[datetime, datetime]:
    """(timeMin, timeMax)（JST の 0 時、時差付き）。

    GAS: new Date(y, m - 1, 1 - margin)・new Date(y, m + 1, margin)（スクリプトの時間帯は Asia/Tokyo）。
    つまり 今月 1 日の margin 日前 〜 再来月の margin 日（の 0 時）。
    """
    base = timeutil.base_month(now)
    start = timeutil.month_first_day(base) - timedelta(days=margin)
    end = timeutil.month_first_day(timeutil.add_months(base, 2)) + timedelta(days=margin - 1)
    return timeutil.jst_midnight(start), timeutil.jst_midnight(end)


# ===== 変換（GAS の gcalEventToPatch_） =====


def _parse_rfc3339(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timeutil.JST)


def _updated_ms(value: str | None) -> int:
    """GAS: new Date(updated).getTime()（読めない・空は 0）。"""
    parsed = _parse_rfc3339(value)
    return int(parsed.timestamp() * 1000) if parsed else 0


def _parse_date(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _when(ev: dict) -> dict | None:
    """日付・時刻の部分。start が無い（消された繰り返しの 1 回など）ときは originalStartTime で日付だけ。"""
    start = ev.get("start") or {}
    end = ev.get("end") or {}
    if start.get("date"):
        day = _parse_date(start["date"])
        if day is None:
            return None
        # 終日の end.date は翌日（含まない）。最後に表示する日はその前日（癖 4）
        end_day = _parse_date(end.get("date"))
        last = max(day, end_day - timedelta(days=1)) if end_day else day
        return {"is_all_day": True, "date": day, "start_time": "", "end_time": "", "end_date": last}
    if start.get("dateTime"):
        sd = _parse_rfc3339(start["dateTime"])
        if sd is None:
            return None
        sd = timeutil.to_jst(sd)
        ed = _parse_rfc3339(end.get("dateTime"))
        end_time = ""
        last = sd.date()
        if ed is not None:
            ed = timeutil.to_jst(ed)
            end_time = timeutil.to_jst_text(ed, "HH:mm")
            last = ed.date()
            # ちょうど 0 時に終わる予定（〜24:00）は前の日で終わる。翌日に「（続き）」を出さない
            if (ed.hour, ed.minute, ed.second) == (0, 0, 0) and last > sd.date():
                last -= timedelta(days=1)
            last = max(last, sd.date())
        return {"is_all_day": False, "date": sd.date(), "start_time": timeutil.to_jst_text(sd, "HH:mm"),
                "end_time": end_time, "end_date": last}
    original = ev.get("originalStartTime") or {}
    if original.get("date") or original.get("dateTime"):
        inner = _when({"start": original, "end": {}})
        if inner is not None:
            inner["end_date"] = inner["date"]
        return inner
    return None


def event_to_patch(ev: dict) -> dict:
    """カレンダーの予定 → events の gcal_ 列と日付の値。日付が分からない予定は 'when' が None。"""
    description = str(ev.get("description") or "").strip()
    return {
        "gcal_event_id": str(ev.get("id")),
        "gcal_title": str(ev.get("summary") or ""),
        "gcal_location": str(ev.get("location") or ""),
        "gcal_description": description,
        "gcal_updated": str(ev.get("updated") or ""),
        "gcal_status": str(ev.get("status") or ""),
        "gcal_is_deleted": ev.get("status") == "cancelled",
        "when": _when(ev),
    }


def _apply_patch(row: Event, patch: dict, now: datetime) -> None:
    """gcal_ 列（A〜K・U）と end_date だけを書く。board_ 列・type・display_order・pin・hidden は触らない。"""
    when = patch["when"]
    if when is not None:
        row.date = when["date"]
        row.start_time = when["start_time"]
        row.end_time = when["end_time"]
        row.is_all_day = when["is_all_day"]
        row.end_date = when["end_date"]
    row.gcal_title = patch["gcal_title"]
    row.gcal_location = patch["gcal_location"]
    row.gcal_description = patch["gcal_description"]
    row.gcal_updated = patch["gcal_updated"]
    row.gcal_status = patch["gcal_status"]
    row.gcal_is_deleted = patch["gcal_is_deleted"]
    row.gcal_imported_at = now
    row.gcal_imported_at_text = ""
    row.updated_at = now


def _new_row(patch: dict, now: datetime) -> Event:
    row = Event(gcal_event_id=patch["gcal_event_id"], board_title="", board_location="", board_memo="",
                type=classify_event_type(patch["gcal_title"], patch["gcal_description"]),
                display_order=None, pin=False, hidden=False, board_updated_at=None, board_updated_at_text="",
                board_updated_by="", created_at=now, cell_kinds={})
    _apply_patch(row, patch, now)
    return row


def _differs(row: Event, patch: dict) -> bool:
    """読み直した予定で、日付・削除の印が DB と違うか（癖 3。updated が同じでも直す）。"""
    when = patch["when"]
    if bool(row.gcal_is_deleted) != bool(patch["gcal_is_deleted"]):
        return True
    if when is None:
        return False
    return (row.date, row.end_date, row.start_time, row.end_time, bool(row.is_all_day)) != (
        when["date"], when["end_date"], when["start_time"], when["end_time"], when["is_all_day"])


# ===== 排他 =====

_local_lock = threading.Lock()


def _try_lock(db: Session, wait_seconds: float) -> bool:
    """同期の鍵を取る（トランザクションの終わりまで持つ）。wait_seconds 待っても取れなければ False。"""
    deadline = time.monotonic() + max(0.0, wait_seconds)
    if db.get_bind().dialect.name == "postgresql":
        while True:
            got = db.execute(text("SELECT pg_try_advisory_xact_lock(:k)"), {"k": SYNC_LOCK_KEY}).scalar()
            if got:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(LOCK_POLL_SECONDS)
    if db.info.get("calendar_sync_lock"):
        return True  # 同じトランザクションの 2 回目
    acquired = _local_lock.acquire(timeout=wait_seconds) if wait_seconds > 0 else _local_lock.acquire(blocking=False)
    if not acquired:
        return False
    db.info["calendar_sync_lock"] = True
    if not db.info.get("calendar_sync_listener"):
        sa_event.listen(db, "after_transaction_end", _release_local_lock)
        db.info["calendar_sync_listener"] = True
    return True


def _release_local_lock(session: Session, transaction: Any) -> None:
    """一番外のトランザクションが終わったら（確定・取り消し・close）鍵を外す。"""
    if transaction.parent is None and session.info.pop("calendar_sync_lock", None):
        _local_lock.release()


# ===== 状態 =====


def _set_state(db: Session, key: str, value: str, now: datetime) -> SyncState:
    row = db.get(SyncState, key)
    if row is None:
        row = SyncState(key=key, value=value, updated_at=now)
        db.add(row)
    else:
        row.value = value
        row.updated_at = now
    db.flush()
    return row


def _sync_enabled(db: Session) -> bool:
    return (masters.setting_value(db, KEY_GCAL_SYNC_ENABLED) or "") in ("TRUE", "true")


def _record(db: Session, result: dict, reason: str, now: datetime) -> dict:
    summary = {"at": timeutil.iso_utc_z(now), "reason": reason}
    summary.update({k: v for k, v in result.items() if k != "reason"})
    _set_state(db, STATE_CALENDAR_LAST_RESULT, json.dumps(summary, ensure_ascii=False), now)
    if result.get("ok") is False:
        _set_state(db, STATE_CALENDAR_LAST_ERROR,
                   f"{summary['at']} {result.get('error', '')}"[:2000], now)
    else:
        _set_state(db, STATE_CALENDAR_LAST_ERROR, "", now)
    return result


def last_result(db: Session) -> dict | None:
    """最後の同期の結果（診断に出す）。"""
    row = db.get(SyncState, STATE_CALENDAR_LAST_RESULT)
    if row is None or not row.value:
        return None
    try:
        return json.loads(row.value)
    except ValueError:
        return None


# ===== 同期 =====


def _load_rows(db: Session, ids: list[str]) -> dict[str, Event]:
    rows: dict[str, Event] = {}
    for i in range(0, len(ids), 500):
        for row in db.scalars(select(Event).where(Event.gcal_event_id.in_(ids[i:i + 500]))):
            rows[row.gcal_event_id] = row
    return rows


def sync_once(db: Session, *, reason: str, refetch_limit: int | None = None) -> dict:
    """1 回の同期。reason は 'schedule'（worker）・'manual'（manualSyncNow）・'reset'（resetAndResync）。"""
    if reason not in REASONS:
        raise ValueError(f"reason が正しくありません: {reason}")
    # 画面の「GCal同期」は鍵を待たない（使用中ならすぐ断る。画面と nginx を待たせない）
    if not _try_lock(db, 0 if reason == "manual" else LOCK_WAIT_SECONDS):
        log.info("calendar_sync: lock busy (%s)", reason)
        return {"ok": False, "error": "LOCK_TIMEOUT"}
    if not write_gate.migration_completed(db):
        # sync_state にも書かない（移行の道具は空の表に入れる）
        log.warning("calendar_sync (%s): %s", reason, write_gate.NOT_MIGRATED_REASON)
        return {"ok": False, "error": ERR_NOT_MIGRATED}

    now = timeutil.now_utc()
    if not _sync_enabled(db):
        return _record(db, {"ok": False, "error": "SYNC_DISABLED"}, reason, now)
    calendar_id = (masters.setting_value(db, KEY_GCAL_CALENDAR_ID) or "").strip()
    if not calendar_id:
        return _record(db, {"ok": False, "error": "CALENDAR_ID_NOT_SET"}, reason, now)

    time_min, time_max = sync_range(now, margin_days(db))
    try:
        api = api_factory(db)
        items = api.list_events(calendar_id, time_min=time_min, time_max=time_max)
    except Exception as exc:  # noqa: BLE001 - 委任なし・API の失敗・読めないカレンダー。記録して次の回を待つ
        log.warning("calendar_sync: list failed: %s", exc)
        return _record(db, {"ok": False, "error": str(exc) or type(exc).__name__}, reason, now)

    force = reason == "reset"
    if refetch_limit is None:
        refetch_limit = MANUAL_REFETCH_LIMIT if reason == "manual" else REFETCH_LIMIT
    counts = {"created": 0, "updated": 0, "deleted": 0, "refetched": 0, "skipped": 0}
    listed = [ev for ev in items if ev.get("id")]
    seen = {str(ev.get("id")) for ev in listed}

    # ---- 読む段（DB は読むだけ。行を書かない＝ロックを持たない） ----
    rows = _load_rows(db, sorted(seen))
    targets = _refetch_targets(db, time_min, time_max, seen, now, force)[:max(0, int(refetch_limit))]
    fetched, failures = _refetch(api, calendar_id, targets)

    # ---- 書く段（読み終えた後にまとめて書く。確定は呼び出し側がすぐ行う） ----
    for ev in listed:
        patch = event_to_patch(ev)
        gid = patch["gcal_event_id"]
        row = rows.get(gid)
        if row is None:
            row = _new_row(patch, now)
            row.last_seen_at = now
            db.add(row)
            db.flush()
            rows[gid] = row
            sheet_queue.enqueue_event_row(db, gid)
            counts["created"] += 1
            continue
        if not force and _updated_ms(patch["gcal_updated"]) <= _updated_ms(row.gcal_updated):
            # 同じか DB が新しい → 書き直さない。DB だけの end_date は埋めておく（移行で取り込んだ行など）
            when = patch["when"]
            if when is not None and row.date == when["date"] and row.end_date != when["end_date"]:
                row.end_date = when["end_date"]
            counts["skipped"] += 1
            continue
        was_deleted = bool(row.gcal_is_deleted)
        _apply_patch(row, patch, now)
        sheet_queue.enqueue_event_row(db, gid)
        counts["updated"] += 1
        if row.gcal_is_deleted and not was_deleted:
            counts["deleted"] += 1

    checked = _apply_refetched(db, targets, fetched, now, counts, force)

    last = _set_state(db, KEY_GCAL_LAST_SYNC_AT, timeutil.iso_utc_z(now), now)
    sheet_queue.enqueue_setting_cell(db, last.key)
    # 一覧に出た行と読み直せた行の last_seen_at を、確定の直前に 1 回の UPDATE で書く
    _touch_last_seen(db, seen | checked, now)

    result: dict[str, Any] = {"ok": True, **counts}
    if not items:
        result["imported"] = 0  # GAS は 0 件のとき {ok:true, imported:0}
    if failures:
        result["refetchError"] = failures[0][1]
        result["refetchFailed"] = len(failures)
    log.info("calendar_sync (%s): %s", reason, result)
    return _record(db, result, reason, now)


def _refetch_targets(db: Session, time_min: datetime, time_max: datetime, seen: set[str], now: datetime,
                     force: bool) -> list[Event]:
    """範囲の全件取得に出てこなかった DB の予定（範囲内・削除でない）。last_seen_at が古い行だけ（reset は全部）。"""
    first_day = timeutil.jst_date_of(time_min)
    end_day = timeutil.jst_date_of(time_max)  # timeMax はその日の 0 時（含まない）
    conditions = [
        Event.gcal_is_deleted.is_(False),
        Event.date.is_not(None),
        Event.date < end_day,
        or_(Event.end_date >= first_day, and_(Event.end_date.is_(None), Event.date >= first_day)),
    ]
    if not force:
        stale = now - timedelta(minutes=REFETCH_STALE_MINUTES)
        conditions.append(or_(Event.last_seen_at.is_(None), Event.last_seen_at < stale))
    candidates = db.scalars(select(Event).where(*conditions)
                            .order_by(Event.last_seen_at.is_not(None), Event.last_seen_at, Event.date,
                                      Event.gcal_event_id)).all()
    return [row for row in candidates if row.gcal_event_id not in seen]


def _refetch(api: Any, calendar_id: str, targets: list[Event]) -> tuple[dict[str, dict | None], list[tuple[str, str]]]:
    """events.get で読み直す（DB には書かない）。404・410 は None。ほかの失敗は failures に入れて残りを続ける。"""
    fetched: dict[str, dict | None] = {}
    failures: list[tuple[str, str]] = []
    for row in targets:
        gid = row.gcal_event_id
        try:
            fetched[gid] = api.get_event(calendar_id, gid)
        except Exception as exc:  # noqa: BLE001 - 失敗した予定は次の回に回す（ほかは続ける）
            log.warning("calendar_sync: refetch failed (%s): %s", gid, exc)
            failures.append((gid, str(exc) or type(exc).__name__))
    return fetched, failures


def _apply_refetched(db: Session, targets: list[Event], fetched: dict[str, dict | None], now: datetime,
                     counts: dict, force: bool) -> set[str]:
    """読み直した結果を書く（癖 3）。読み直せた予定の id を返す（last_seen_at を進める）。"""
    checked: set[str] = set()
    for row in targets:
        gid = row.gcal_event_id
        if gid not in fetched:
            continue  # 失敗した予定（次の回にもう一度）
        checked.add(gid)
        counts["refetched"] += 1
        ev = fetched[gid]
        if ev is None:
            # 404・410: カレンダーから消えた → 削除の印（行は消さない）
            row.gcal_is_deleted = True
            row.gcal_status = "cancelled"
            row.gcal_imported_at = now
            row.gcal_imported_at_text = ""
            row.updated_at = now
            sheet_queue.enqueue_event_row(db, gid)
            counts["updated"] += 1
            counts["deleted"] += 1
            continue
        patch = event_to_patch(ev)
        newer = _updated_ms(patch["gcal_updated"]) > _updated_ms(row.gcal_updated)
        if not (force or newer or _differs(row, patch)):
            continue
        was_deleted = bool(row.gcal_is_deleted)
        _apply_patch(row, patch, now)
        sheet_queue.enqueue_event_row(db, gid)
        counts["updated"] += 1
        if row.gcal_is_deleted and not was_deleted:
            counts["deleted"] += 1
    return checked


def _touch_last_seen(db: Session, ids: set[str], now: datetime) -> None:
    """last_seen_at をまとめて書く（1 回の UPDATE。件数が多いときだけ 1000 件ずつ）。"""
    ordered = sorted(ids)
    for i in range(0, len(ordered), 1000):
        db.execute(update(Event).where(Event.gcal_event_id.in_(ordered[i:i + 1000]))
                   .values(last_seen_at=now).execution_options(synchronize_session=False))


def run_scheduled(session_factory: Callable[[], Session]) -> dict:
    """worker の予定から呼ぶ（1 つのトランザクションで同期して確定する）。"""
    with session_factory() as db:
        result = sync_once(db, reason="schedule")
        db.commit()
    return result


def register_worker() -> None:
    from app import worker
    from app.config import get_settings

    worker.register_schedule("calendar_sync", task=run_scheduled,
                             every_minutes=get_settings().calendar_sync_minutes, run_at_startup=True)
