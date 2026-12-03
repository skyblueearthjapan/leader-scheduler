"""行の反映（担当 D。仕様書 7-1・7-2）。土台（F）の段階では呼べる形だけを置く。

D が中身を作る。run_once(session_factory, limit=50) は outbox の desired_version > synced_version の行を最大 limit 件取り、
write_gate.check が通るときだけ、DB の今の値でシートの同じ行の変わった列を書く（新しい行は「どれかの列に値がある
最後の行」の次）。worker の行の反映のレーンが 2 秒ごとに呼ぶ。
土台の段階では何も書かない（0 件）。
"""
from __future__ import annotations

from collections.abc import Callable

from sqlalchemy.orm import Session

from app import sheet_queue


def run_once(session_factory: Callable[[], Session], limit: int = 50) -> dict:
    return {"ok": True, "written": 0, "skipped": 0, "blocked": 0, "gate": ""}


def status(db: Session) -> dict:
    """管理者の診断に出す形（待ちの数など）。"""
    return {"pending": sheet_queue.pending_count(db)}
