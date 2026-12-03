"""移行の後に 1 回だけ: 過去分の予定を、範囲を広げてカレンダーから取り直す（end_date と削除を直す）。

移行の道具（migrate_from_sheets）は、シートの行の end_date を開始日と同じにして入れる（シートに終わりの日の列が無い）。
worker のカレンダー同期は「今月 1 日 − margin 日」より前を読まないので、それより前の複数日の予定の end_date と、
GAS が見落とした削除（範囲の外へ動かした・消した予定＝癖 3）は直らない。この道具が 1 回だけ直す。

- 範囲: シート（DB）にある最も古い予定の日付 〜 同期の範囲の始まり（calendar_sync.sync_range の timeMin）の前日。
- 範囲の全件を showDeleted・singleEvents で読み（読むだけ）、DB にある予定だけを直す（DB に無い過去の予定は足さない。
  数だけ報告する）。
  - DB だけの end_date が違う → end_date だけを直す（シートに列が無いので積まない）。
  - 日付・時刻・削除の印・カレンダーの値が変わった → gcal_ 列と end_date を直し、シートへ積む（変わった行だけ）。
  - board_ 列（L〜N）・種別・表示順・ピン・非表示・S・T は触らない。
- 一覧に出てこなかった DB の予定（範囲内・削除でない）は events.get で読み直す（404・410 は削除の印。--limit 件まで）。
- 移行済みの印が無ければ止める。worker のカレンダー同期と同じ鍵を取る（同時に動かない）。

使い方（VPS。worker のコンテナ。移行の後、worker を起動した後でよい）:
  docker compose exec -T worker python -m tools.backfill_calendar --dry-run
  docker compose exec -T worker python -m tools.backfill_calendar
終了コード: 0＝成功、2＝止めた。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timedelta
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import masters, sheet_queue, timeutil
from app.constants import KEY_GCAL_CALENDAR_ID
from app.models import Event
from app.services import calendar_sync, write_gate

DEFAULT_REFETCH_LIMIT = 500


class BackfillStop(RuntimeError):
    """取り直しを止める理由。"""


def backfill_range(db: Session, now: datetime) -> tuple[date, date] | None:
    """(最も古い予定の日付, 同期の範囲の始まりの日)。取り直す過去分が無ければ None。終わりの日は含まない。"""
    oldest = db.scalar(select(func.min(Event.date)))
    time_min, _ = calendar_sync.sync_range(now, calendar_sync.margin_days(db))
    end = timeutil.jst_date_of(time_min)
    if oldest is None or oldest >= end:
        return None
    return oldest, end


def run(db: Session, *, api: Any = None, dry_run: bool = False, refetch_limit: int = DEFAULT_REFETCH_LIMIT,
        now: datetime | None = None) -> dict:
    """過去分を取り直す（commit しない。dry_run なら取り消す）。戻り値は数の報告。"""
    now = now or timeutil.now_utc()
    if not write_gate.migration_completed(db):
        raise BackfillStop(write_gate.NOT_MIGRATED_REASON)
    if not calendar_sync._try_lock(db, calendar_sync.LOCK_WAIT_SECONDS):
        raise BackfillStop("カレンダー同期が動いています。少し待ってからもう一度動かしてください")
    calendar_id = (masters.setting_value(db, KEY_GCAL_CALENDAR_ID) or "").strip()
    if not calendar_id:
        raise BackfillStop("01_Settings の gcal_calendar_id が空です")
    span = backfill_range(db, now)
    report: dict[str, Any] = {"ok": True, "dryRun": dry_run, "listed": 0, "endDateFixed": 0, "updated": 0,
                              "deleted": 0, "refetched": 0, "refetchFailed": 0, "notInDb": 0, "unchanged": 0}
    if span is None:
        report["range"] = []
        return report
    first, end = span
    report["range"] = [first.isoformat(), (end - timedelta(days=1)).isoformat()]
    api = api or calendar_sync.api_factory(db)
    items = [ev for ev in api.list_events(calendar_id, time_min=timeutil.jst_midnight(first),
                                          time_max=timeutil.jst_midnight(end)) if ev.get("id")]
    report["listed"] = len(items)
    seen = {str(ev["id"]) for ev in items}
    rows = calendar_sync._load_rows(db, sorted(seen))
    for ev in items:
        row = rows.get(str(ev["id"]))
        if row is None:
            report["notInDb"] += 1
            continue
        _fix(db, row, calendar_sync.event_to_patch(ev), now, report)

    # 一覧に出てこなかった DB の予定（範囲内・削除でない）は 1 件ずつ読み直す
    unseen = [row for row in db.scalars(select(Event).where(
        Event.gcal_is_deleted.is_(False), Event.date.is_not(None), Event.date >= first, Event.date < end)
        .order_by(Event.date, Event.gcal_event_id)) if row.gcal_event_id not in seen]
    report["unseen"] = len(unseen)
    for row in unseen[:max(0, int(refetch_limit))]:
        try:
            ev = api.get_event(calendar_id, row.gcal_event_id)
        except Exception as exc:  # noqa: BLE001 - 失敗した予定は数えて残りを続ける
            report["refetchFailed"] += 1
            report.setdefault("refetchErrors", []).append({"id": row.gcal_event_id, "error": str(exc)[:200]})
            continue
        report["refetched"] += 1
        if ev is None:
            row.gcal_is_deleted = True
            row.gcal_status = "cancelled"
            row.gcal_imported_at = now
            row.gcal_imported_at_text = ""
            row.updated_at = now
            sheet_queue.enqueue_event_row(db, row.gcal_event_id)
            report["updated"] += 1
            report["deleted"] += 1
            continue
        _fix(db, row, calendar_sync.event_to_patch(ev), now, report)
    if dry_run:
        db.rollback()
    return report


def _fix(db: Session, row: Event, patch: dict, now: datetime, report: dict) -> None:
    """1 件を直す。シートに出る列が変わったときだけ積む。board_ 列などは触らない。"""
    newer = calendar_sync._updated_ms(patch["gcal_updated"]) > calendar_sync._updated_ms(row.gcal_updated)
    if newer or _sheet_differs(row, patch):
        was_deleted = bool(row.gcal_is_deleted)
        calendar_sync._apply_patch(row, patch, now)
        sheet_queue.enqueue_event_row(db, row.gcal_event_id)
        report["updated"] += 1
        if row.gcal_is_deleted and not was_deleted:
            report["deleted"] += 1
        return
    when = patch["when"]
    if when is not None and row.end_date != when["end_date"]:
        row.end_date = when["end_date"]  # DB だけの列（シートへは積まない）
        report["endDateFixed"] += 1
        return
    report["unchanged"] += 1


def _sheet_differs(row: Event, patch: dict) -> bool:
    """シートに出る列（日付・時刻・終日・削除の印）がカレンダーと違うか（DB だけの end_date は見ない）。"""
    if bool(row.gcal_is_deleted) != bool(patch["gcal_is_deleted"]):
        return True
    when = patch["when"]
    if when is None:
        return False
    return (row.date, row.start_time or "", row.end_time or "", bool(row.is_all_day)) != (
        when["date"], when["start_time"], when["end_time"], when["is_all_day"])


def main(argv: Optional[list] = None) -> int:  # pragma: no cover - VPS で動かす
    parser = argparse.ArgumentParser(prog="python -m tools.backfill_calendar")
    parser.add_argument("--dry-run", action="store_true", help="数えるだけ。DB に書かない")
    parser.add_argument("--limit", type=int, default=DEFAULT_REFETCH_LIMIT, help="events.get で読み直す上限")
    args = parser.parse_args(argv)
    from app.db import get_sessionmaker

    try:
        with get_sessionmaker()() as db:
            report = run(db, dry_run=args.dry_run, refetch_limit=args.limit)
            if not args.dry_run:
                db.commit()
    except BackfillStop as error:
        print(f"止めました: {error}", file=sys.stderr)
        return 2
    except Exception as error:  # noqa: BLE001 - 委任が無い・Calendar API の失敗など
        print(f"止めました: {type(error).__name__}: {error}", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=1, default=str))
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
