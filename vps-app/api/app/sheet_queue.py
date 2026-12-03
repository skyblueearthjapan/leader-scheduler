"""行の反映の印付け（決定 A）。outbox 表に「この行をシートへ書く」を積む。

業務の関数（C）は、events・notes・day_settings・sync_state（gcal_last_sync_at）の行を書いたら、同じトランザクションで
enqueue_*（＝mark_dirty）を呼ぶ。row_version を +1 し、outbox.desired_version をそれに合わせる（新しい行は outbox を作り、
seq＝作った順を振る）。worker の行の反映のレーン（D の row_sync）が、desired_version > synced_version の行を、
DB の今の値でシートへ書く。write_gate が閉じている間は書かずに待つ（積んだ印は残る）。

- 新しい行は先に db.add・flush してから呼ぶ。commit は呼び出し側（rpc.py・calendar_sync）。
- 01_Settings に書くのは sync_state の gcal_last_sync_at だけ（constants.WRITABLE_SETTING_KEYS）。
"""
from __future__ import annotations

from datetime import date
from typing import Any

from sqlalchemy import func, inspect, select, update
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

from app import timeutil
from app.constants import WRITABLE_SETTING_KEYS
from app.models import OUTBOX_SEQ, SYNCED_TABLES, Outbox


def _model(table_name: str):
    model = SYNCED_TABLES.get(table_name)
    if model is None:
        raise ValueError(f"行の反映の対象ではない表です: {table_name}")
    return model


def pk_text(table_name: str, pk: Any) -> str:
    """outbox.pk に入れる文字（day_settings は 'yyyy-MM-dd'）。"""
    _model(table_name)
    if isinstance(pk, date):
        return pk.isoformat()
    return str(pk)


def pk_value(table_name: str, pk: str) -> Any:
    """outbox.pk の文字 → その表の主キーの値。"""
    _model(table_name)
    if table_name == "day_settings":
        return date.fromisoformat(str(pk))
    return str(pk)


def _load(db: Session, table_name: str, pk: Any):
    key = pk if not isinstance(pk, str) else pk_value(table_name, pk)
    row = db.get(_model(table_name), key)
    if row is None:
        raise ValueError(f"{table_name} に行がありません: {pk}")
    return row


def next_seq(db: Session) -> int:
    """新しい行の作った順の番号。PostgreSQL は連番、SQLite は今の最大 + 1。"""
    if db.get_bind().dialect.name == "postgresql":
        return int(db.execute(OUTBOX_SEQ.next_value()).scalar_one())
    current = db.scalar(select(func.max(Outbox.seq))) or 0
    return int(current) + 1


def _bump_version(db: Session, table_name: str, row: Any) -> int:
    """row_version を SQL の式（row_version + 1、RETURNING）で上げる。

    同期（calendar_sync）と画面の保存が同じ行を同時に書いても、どちらの +1 も抜けない（PostgreSQL は行ロックで
    後の UPDATE が前の確定を待ち、その値に +1 する）。読んだ時点の古い値に +1 して書き戻すと、片方の反映が抜ける。
    """
    model = _model(table_name)
    mapper = inspect(model)
    pk_cols = mapper.primary_key
    ident = mapper.primary_key_from_instance(row)
    stmt = (update(model)
            .where(*[c == v for c, v in zip(pk_cols, ident)])
            .values(row_version=model.row_version + 1)
            .returning(model.row_version)
            .execution_options(synchronize_session=False))
    new_version = int(db.execute(stmt).scalar_one())
    set_committed_value(row, "row_version", new_version)
    return new_version


def mark_dirty(db: Session, table_name: str, pk: Any) -> int:
    """行を「シートへ書く」印にする。新しい row_version を返す（同じトランザクション。commit しない）。"""
    if table_name == "sync_state" and str(pk) not in WRITABLE_SETTING_KEYS:
        raise ValueError(f"sync_state のキー「{pk}」はシートへ書きません")
    row = _load(db, table_name, pk)
    db.flush()  # 業務の変更を先に書く（その後で row_version だけを SQL で上げる）
    version = _bump_version(db, table_name, row)
    key = pk_text(table_name, pk)
    state = db.get(Outbox, (table_name, key))
    now = timeutil.now_utc()
    if state is None:
        state = Outbox(table_name=table_name, pk=key, desired_version=version, synced_version=0,
                       synced_values={}, state="ok", attempts=0, next_try_at=now, last_error="",
                       first_dirty_at=now, seq=next_seq(db))
        db.add(state)
    else:
        was_clean = state.desired_version <= state.synced_version
        state.desired_version = max(int(state.desired_version or 0), version)
        if was_clean or state.first_dirty_at is None:
            state.first_dirty_at = now
            state.next_try_at = now
            state.attempts = 0
            if state.state == "retry":
                state.state = "ok"
    db.flush()
    return version


def enqueue_event_row(db: Session, event_id: str) -> int:
    """03_Events の行（gcal_event_id）。"""
    return mark_dirty(db, "events", event_id)


def enqueue_note_row(db: Session, month_key: str) -> int:
    """05_Notes の行（'yyyy-MM'）。"""
    return mark_dirty(db, "notes", month_key)


def enqueue_day_setting_row(db: Session, day: date) -> int:
    """04_DaySettings の行（日付）。外した日（type=''）も積む（その行の値を空にする）。"""
    return mark_dirty(db, "day_settings", day)


def enqueue_setting_cell(db: Session, key: str) -> int:
    """01_Settings の値の 1 セル（sync_state の同じキー。gcal_last_sync_at だけ）。"""
    return mark_dirty(db, "sync_state", key)


def is_synced(db: Session, table_name: str, pk: Any, version: int) -> bool:
    """その版まで行の反映が済んだか。"""
    state = db.get(Outbox, (table_name, pk_text(table_name, pk)))
    return state is not None and int(state.synced_version) >= int(version)


def pending_count(db: Session) -> int:
    """まだシートへ書いていない行の数（管理者の診断）。"""
    return int(db.scalar(select(func.count()).select_from(Outbox)
                         .where(Outbox.desired_version > Outbox.synced_version)) or 0)
