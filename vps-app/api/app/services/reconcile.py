"""毎晩の照合（担当 D。仕様書 7-4）。土台（F）の段階では呼べる形だけを置く。

D が中身を作る。run(session_factory, *, check_only) は 03_Events・04_DaySettings・05_Notes の全行を読み、DB と違う行を数える
（check_only=False なら、違う行を outbox に積み直して row_sync に直させる）。差 0 を切り替え直後の確かめにも使う。
土台の段階では読まない（0 件）。
"""
from __future__ import annotations

from collections.abc import Callable

from sqlalchemy.orm import Session


def run(session_factory: Callable[[], Session], *, check_only: bool = True) -> dict:
    return {"ok": True, "checkOnly": check_only, "diffs": 0, "tabs": {}}


def register_worker() -> None:
    from app import worker

    worker.register_schedule("reconcile", task=run, at=(2, 10))
