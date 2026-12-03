"""カレンダー → DB の 1 方向同期（担当 C。仕様書 6 章）。土台（F）の段階では呼べる形だけを置く。

C が中身を作る。形（名前・引数・戻り値）は仕様書 8 章の表のとおりで、変えるときはディレクターに言う。
- sync_once(db, *, reason) -> dict: 範囲（今月 1 日 − margin 〜 再来月 margin 日）の全件を読み、events に入れる。
  戻り値は GAS の syncFromGcalToSheet と同じ形 {ok, created, updated}（失敗は {ok:false, error}）に、
  VPS の内訳（deleted・refetched・skipped）を足したもの。commit は呼び出し側。
- classify_event_type(title, description) -> str: 自動分類（癖 10: マスタのコードにそろえる）。
- register_worker(): worker の予定 calendar_sync（CALENDAR_SYNC_MINUTES ごと）を登録する。
"""
from __future__ import annotations

import re
from collections.abc import Callable

from sqlalchemy.orm import Session

# 同じ時刻に 2 本の同期（worker の予定と画面の「GCal同期」）が走らないための鍵（pg_advisory_xact_lock）
SYNC_LOCK_KEY = 739_510_001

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
    text = t + " " + str(description or "")
    for code, pattern, title_only in _RULES:
        if pattern.search(t if title_only else text):
            return code
    return "OTHER"


def sync_once(db: Session, *, reason: str) -> dict:
    """1 回の同期。reason は 'schedule'（worker）・'manual'（manualSyncNow）・'reset'（resetAndResync）。

    土台の段階では何もしない（0 件）。C が中身を作る。
    """
    return {"ok": True, "created": 0, "updated": 0, "deleted": 0, "refetched": 0, "skipped": 0, "reason": reason}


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
