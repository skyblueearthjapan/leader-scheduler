"""01_Settings・02_Users の取り込み（担当 D。仕様書 7-3）。土台（F）の段階では呼べる形だけを置く。

D が中身を作る。sync_masters(db) は、この環境のシートの 01_Settings・02_Users を読み、sheet_settings・event_types・
event_statuses・sheet_users を丸ごと置き換え、読めたら sync_state の sheet_settings_read_at を今にする（write_gate が使う）。
元が読めない・空のときは置き換えない（read_at も進めない）。commit は呼び出し側。
土台の段階では何も読まず、何も変えない（read_at も進めないので、シートへの書き込みの関所は閉じたまま）。
"""
from __future__ import annotations

from collections.abc import Callable

from sqlalchemy.orm import Session


def sync_masters(db: Session) -> dict:
    return {"ok": True, "counts": {"sheet_settings": 0, "event_types": 0, "event_statuses": 0, "sheet_users": 0},
            "changed": False}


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
