"""DB の表（F が全表を作る。列名は docs/vps-implementation-spec.md 5 章が取り決め）。

共通:
- 文字の列は NOT NULL DEFAULT ''（空とシートの空を同じに扱う）。
- 日付は date、日時は UTCDateTime（timestamptz。時差のない値は拒む）。
- 行単位でシートへ書く表（events・notes・day_settings、sync_state の gcal_last_sync_at）は
  row_version（書くたびに +1。sheet_queue.mark_dirty）と sheet_row（シートの行番号。まだ書いていない新しい行は NULL）、
  cell_kinds（移行で読んだセルの型。{"date": "serial"|"string", ...}。D が使う）を持つ。
- マスタ（01_Settings・02_Users）の表はシートが正。master_sync が丸ごと置き換える。VPS はシートへ書かない。
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

_Date = date  # 列名 date と型の名前が重ならないように

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    Index,
    Integer,
    Sequence,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.constants import IDEMPOTENCY_STATES, OUTBOX_STATES
from app.db import Base, UTCDateTime

# 自動で増える整数の主キー（PostgreSQL は BIGINT、SQLite は INTEGER でないと自動採番されない）
BigIntPK = BigInteger().with_variant(Integer, "sqlite")
# PostgreSQL は jsonb、SQLite は JSON（文字）
JsonB = JSON().with_variant(JSONB(), "postgresql")

# outbox.seq（新しい行を作った順）の連番。PostgreSQL だけで使う（SQLite は sheet_queue が max+1）
OUTBOX_SEQ = Sequence("outbox_seq", metadata=Base.metadata)


def _in(column: str, values: tuple[str, ...], allow_empty: bool = False) -> str:
    allowed = list(values) + ([""] if allow_empty else [])
    quoted = ", ".join("'" + v.replace("'", "''") + "'" for v in allowed)
    return f"{column} IN ({quoted})"


def _text(**kw: Any):
    return mapped_column(Text, nullable=False, default="", server_default="", **kw)


def _bool(default: bool = False):
    return mapped_column(Boolean, nullable=False, default=default, server_default="true" if default else "false")


def _row_version():
    return mapped_column(Integer, nullable=False, default=1, server_default="1")


def _sheet_row():
    return mapped_column(Integer, nullable=True)


def _cell_kinds():
    return mapped_column(JsonB, nullable=False, default=dict, server_default="{}")


def _ts_null():
    return mapped_column(UTCDateTime, nullable=True)


# ===== 業務の表（VPS が正。行単位でシートへ反映する） =====


class Event(Base):
    """03_Events の 1 行（A〜U の 21 列）＋ DB だけの列。主キーはカレンダーのイベント ID（A 列）。

    gcal_* はカレンダーから取り込む値（calendar_sync だけが書く）。board_*・type・display_order・pin は画面の上書き
    （saveBoardOverride だけが書く。同期は上書きしない）。新しい予定の type だけは同期が自動分類で入れる。
    """

    __tablename__ = "events"

    gcal_event_id: Mapped[str] = mapped_column(String(1024), primary_key=True)  # A
    date: Mapped[_Date | None] = mapped_column(Date, nullable=True)  # B（開始日。JST の日付）
    start_time: Mapped[str] = _text()  # C 'HH:mm'（終日は ''）
    end_time: Mapped[str] = _text()  # D 'HH:mm'
    is_all_day: Mapped[bool] = _bool()  # E
    gcal_title: Mapped[str] = _text()  # F
    gcal_location: Mapped[str] = _text()  # G
    gcal_description: Mapped[str] = _text()  # H（前後の空白を取った値）
    gcal_updated: Mapped[str] = _text()  # I（カレンダーの updated。RFC 3339 の文字のまま）
    gcal_status: Mapped[str] = _text()  # J（confirmed／tentative／cancelled）
    gcal_is_deleted: Mapped[bool] = _bool()  # K（カレンダーで消された。行は消さない）
    board_title: Mapped[str] = _text()  # L
    board_location: Mapped[str] = _text()  # M
    board_memo: Mapped[str] = _text()  # N
    type: Mapped[str] = _text()  # O（種別コード）
    display_order: Mapped[int | None] = mapped_column(Integer, nullable=True)  # P（空のセルは NULL）
    pin: Mapped[bool] = _bool()  # Q
    hidden: Mapped[bool] = _bool()  # R（使っていない。FALSE のまま）
    board_updated_at: Mapped[datetime | None] = _ts_null()  # S（画面で上書きした時刻）
    board_updated_at_text: Mapped[str] = _text()  # S が日時として読めない古い値の文字
    board_updated_by: Mapped[str] = _text()  # T
    gcal_imported_at: Mapped[datetime | None] = _ts_null()  # U（同期が書いた時刻）
    gcal_imported_at_text: Mapped[str] = _text()

    # DB だけの列
    end_date: Mapped[_Date | None] = mapped_column(Date, nullable=True)  # 最後に表示する日（複数日の予定＝癖 4）
    last_seen_at: Mapped[datetime | None] = _ts_null()  # 範囲の全件取得に最後に出てきた時刻（癖 3）
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)

    row_version: Mapped[int] = _row_version()
    sheet_row: Mapped[int | None] = _sheet_row()
    cell_kinds: Mapped[dict] = _cell_kinds()

    __table_args__ = (
        Index("ix_events_date", "date"),
        Index("ix_events_deleted_date", "gcal_is_deleted", "date"),
    )


class Note(Base):
    """05_Notes の 1 行（A 月キー・B 備考・C 更新日時・D 更新者）。"""

    __tablename__ = "notes"

    month_key: Mapped[str] = mapped_column(String(7), primary_key=True)  # 'yyyy-MM'
    note: Mapped[str] = _text()
    updated_at: Mapped[datetime | None] = _ts_null()
    updated_at_text: Mapped[str] = _text()
    updated_by: Mapped[str] = _text()

    row_version: Mapped[int] = _row_version()
    sheet_row: Mapped[int | None] = _sheet_row()
    cell_kinds: Mapped[dict] = _cell_kinds()


class DaySetting(Base):
    """04_DaySettings の 1 行（A 日付・B 種別・C メモ・D 更新日時・E 更新者）。

    設定を外したとき、GAS は行を消していた（deleteRow）。VPS は行を消さず、type='' にして同じ行の値を空にする
    （行の位置がずれないように。GAS は空の行を読み飛ばすので、戻しても困らない）。
    """

    __tablename__ = "day_settings"

    date: Mapped[_Date] = mapped_column(Date, primary_key=True)
    type: Mapped[str] = _text()  # WORKDAY／HOLIDAY／''（外した）
    memo: Mapped[str] = _text()
    updated_at: Mapped[datetime | None] = _ts_null()
    updated_at_text: Mapped[str] = _text()
    updated_by: Mapped[str] = _text()

    row_version: Mapped[int] = _row_version()
    sheet_row: Mapped[int | None] = _sheet_row()
    cell_kinds: Mapped[dict] = _cell_kinds()


class SyncState(Base):
    """DB だけの状態（キーと値）。gcal_last_sync_at は 01_Settings の同じキーの B 列へ行単位で反映する。"""

    __tablename__ = "sync_state"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = _text()
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)

    row_version: Mapped[int] = _row_version()
    sheet_row: Mapped[int | None] = _sheet_row()


# ===== マスタ（シートが正。master_sync が丸ごと置き換える） =====


class SheetSetting(Base):
    """01_Settings の A2:B（最終行まで）の 1 行。key は A 列を trim した文字、value は B 列を JS の String() にした文字。

    同じキーが 2 行あれば下の行が勝つ（GAS の getGcalSyncSettings_ と同じ）。B6（編集できる月数）・B7（時間帯）は
    行番号で読む（permissions・domain が sheet_row=6・7 の行を見る）。
    """

    __tablename__ = "sheet_settings"

    sheet_row: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    key: Mapped[str] = _text()
    value: Mapped[str] = _text()
    value_kind: Mapped[str] = _text()  # bool／number／string／date／empty（読んだセルの型）


class EventType(Base):
    """01_Settings の 13 行目からの種別マスタ（A code・B label・C color・D sort・E enabled）。A が空の行は入れない。

    GAS は「13 行目から最終行まで」を読んで E が TRUE の行だけ使う（状態マスタや gcal_ のキーの行も読むが E が空なので落ちる）。
    master_sync は同じ取り方で、A が空でない行をすべて入れる（enabled の判定は読む側）。
    """

    __tablename__ = "event_types"

    sheet_row: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    code: Mapped[str] = _text()
    label: Mapped[str] = _text()
    color: Mapped[str] = _text()
    sort_text: Mapped[str] = _text()
    enabled_text: Mapped[str] = _text()  # JS の String()（true／TRUE／FALSE／''）


class EventStatus(Base):
    """01_Settings の 25 行目からの状態マスタ（A code・B label・C sort・D enabled）。"""

    __tablename__ = "event_statuses"

    sheet_row: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    code: Mapped[str] = _text()
    label: Mapped[str] = _text()
    sort_text: Mapped[str] = _text()
    enabled_text: Mapped[str] = _text()


class SheetUser(Base):
    """02_Users の 6 行目からの 1 行（A メール・B 権限・C 有効）。メールが空の行は入れない。"""

    __tablename__ = "sheet_users"

    sheet_row: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    email: Mapped[str] = _text()  # trim して小文字
    role: Mapped[str] = _text()  # 生の文字（trim・小文字は読む側）
    enabled_text: Mapped[str] = _text()  # JS の String()


# ===== 土台の表 =====


class UserSession(Base):
    """ログインのセッション。クッキーには署名付きの乱数、DB には その SHA-256 だけ。"""

    __tablename__ = "sessions"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    email: Mapped[str] = mapped_column(String(256), nullable=False, index=True)
    name: Mapped[str] = _text()
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, index=True)


class GoogleCredential(Base):
    """委任トークン（DELEGATE_EMAIL の Sheets・Calendar 読み取りの権限）。リフレッシュトークンは Fernet で暗号化。"""

    __tablename__ = "google_credentials"

    name: Mapped[str] = mapped_column(String(32), primary_key=True)  # 'delegate'
    account_email: Mapped[str] = mapped_column(String(256), nullable=False, default="", server_default="")
    refresh_token_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    scopes: Mapped[str] = _text()  # 空白区切り（実際に許可されたスコープ）
    granted_by_email: Mapped[str] = mapped_column(String(256), nullable=False, default="", server_default="")
    granted_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)


class IdempotencyKey(Base):
    """二重押し対策。同じ人の同じキーの 2 回目は、1 回目の結果を返す。24 時間で消す。"""

    __tablename__ = "idempotency_keys"

    user_email: Mapped[str] = mapped_column(String(256), primary_key=True)
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    fn: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="running", server_default="running")
    response_json: Mapped[str] = _text()
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, index=True)

    __table_args__ = (CheckConstraint(_in("state", IDEMPOTENCY_STATES), name="ck_idempotency_keys_state"),)


class Outbox(Base):
    """行の反映の待ち行列（決定 A）。desired_version > synced_version の行を worker（D の row_sync）が書く。

    table_name: events／notes／day_settings／sync_state。pk: その表の主キーの文字（day_settings は 'yyyy-MM-dd'）。
    """

    __tablename__ = "outbox"

    table_name: Mapped[str] = mapped_column(String(32), primary_key=True)
    pk: Mapped[str] = mapped_column(String(1024), primary_key=True)
    desired_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    synced_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # 最後にシートへ書いた、またはシートにあると分かっている値（列ごと）
    synced_values: Mapped[dict] = mapped_column(JsonB, nullable=False, default=dict, server_default="{}")
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="ok", server_default="ok")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    next_try_at: Mapped[datetime | None] = _ts_null()
    last_error: Mapped[str] = _text()
    first_dirty_at: Mapped[datetime | None] = _ts_null()
    last_synced_at: Mapped[datetime | None] = _ts_null()
    # 新しい行を作った順（PostgreSQL は outbox_seq、SQLite は max+1。sheet_queue が振る）
    seq: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")

    __table_args__ = (
        CheckConstraint(_in("state", OUTBOX_STATES), name="ck_outbox_state"),
        Index("ix_outbox_pending", "state", "next_try_at"),
        Index("ix_outbox_seq", "seq"),
    )


class JobRun(Base):
    """定期処理（カレンダー同期・マスタ同期・照合・purge）の記録。worker は kind='schedule:<名前>' で予定の枠を判定する。"""

    __tablename__ = "job_runs"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    finished_at: Mapped[datetime | None] = _ts_null()
    ok: Mapped[bool] = _bool()
    summary_json: Mapped[dict] = mapped_column(JsonB, nullable=False, default=dict, server_default="{}")

    __table_args__ = (Index("ix_job_runs_kind_started", "kind", "started_at"),)


class AuditLog(Base):
    """書き込みの RPC の記録（rpc.py が業務の書き込みと同じトランザクションで残す。消さない）。"""

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, index=True)
    user_email: Mapped[str] = mapped_column(String(256), nullable=False, default="", server_default="")
    fn: Mapped[str] = mapped_column(String(64), nullable=False)
    target_ids: Mapped[str] = mapped_column(Text, nullable=False, default="[]", server_default="[]")  # JSON 配列
    ok: Mapped[bool] = _bool()
    error: Mapped[str] = _text()


# sheet_queue が扱う表（table_name → モデル）
SYNCED_TABLES: dict[str, type[Base]] = {
    "events": Event,
    "notes": Note,
    "day_settings": DaySetting,
    "sync_state": SyncState,
}

__all__ = [
    "AuditLog",
    "DaySetting",
    "Event",
    "EventStatus",
    "EventType",
    "GoogleCredential",
    "IdempotencyKey",
    "JobRun",
    "Note",
    "OUTBOX_SEQ",
    "Outbox",
    "SYNCED_TABLES",
    "SheetSetting",
    "SheetUser",
    "SyncState",
    "UserSession",
]
