"""シートへ書く前の関所（write_gate）。GAS の移転モードと VPS のシートへの書き込みを連動させる。

このアプリの GAS には内部用の入口（doPost）が無いので、移転モードの印はスプレッドシートに置く:
GAS の enterMigrationMode(url) が 01_Settings のキー vps_migrated_to_url の B 列に移った先の URL を書き、
exitMigrationMode() が空にする（シートの編集者は持ち主だけ＝00-investigation 5-2）。
VPS は master_sync が数分おきに 01_Settings を読み、sheet_settings 表と sync_state の sheet_settings_read_at を更新する。

- production: 01_Settings を最後に読めたのが SHEET_WRITE_GATE_MAX_MINUTES 分以内で、vps_migrated_to_url が
  PUBLIC_ORIGIN と同じ（末尾の / は無視）ときだけ書ける。GAS が移転モードでない（切り替えの前・戻した後）なら書かない。
- staging: 同じ時間内に 01_Settings（ステージングのシート）を読めていれば書ける（移転モードは問わない）。

行の反映（row_sync）・照合（reconcile）は、シートへ書く前に check() を通す。DB への取り込み（カレンダー同期）は止めない。
止めた理由は呼ぶ側が job_runs に残し、管理者の診断（diagnoseGcalSync の sheetWriteGate）に出る。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import timeutil
from app.constants import KEY_VPS_MIGRATED_TO_URL, STATE_SHEET_SETTINGS_READ_AT
from app.models import SheetSetting, SyncState


def _max_age(settings: Any) -> timedelta:
    return timedelta(minutes=int(getattr(settings, "sheet_write_gate_max_minutes", 10) or 10))


def settings_read_at(db: Session) -> datetime | None:
    row = db.get(SyncState, STATE_SHEET_SETTINGS_READ_AT)
    if row is None or not row.value:
        return None
    try:
        value = datetime.fromisoformat(row.value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timeutil.UTC)


def migrated_to_url(db: Session) -> str:
    """01_Settings の vps_migrated_to_url（同じキーが 2 行あれば下の行。無ければ ''）。"""
    rows = db.scalars(select(SheetSetting).where(SheetSetting.key == KEY_VPS_MIGRATED_TO_URL)
                      .order_by(SheetSetting.sheet_row.desc())).all()
    return rows[0].value.strip() if rows else ""


def evaluate(db: Session, settings: Any, now: datetime | None = None) -> tuple[bool, str]:
    """シートへ書いてよいか（理由つき）。"""
    now = now or timeutil.now_utc()
    env = "staging" if getattr(settings, "is_staging", False) else "production"
    read_at = settings_read_at(db)
    if read_at is None:
        return False, f"01_Settings をまだ読めていません（{env}）。シートへの書き込みを止めています"
    limit = _max_age(settings)
    if now - read_at > limit:
        return False, (f"01_Settings を {int(limit.total_seconds() // 60)} 分以上読めていません（最後 {read_at.isoformat()}）。"
                       "シートへの書き込みを止めています")
    if env == "production":
        url = migrated_to_url(db).rstrip("/")
        if not url:
            return False, ("本番の GAS が移転モードではありません（01_Settings の vps_migrated_to_url が空）。"
                           "GAS と VPS が同じシートを書き合わないよう、シートへの書き込みを止めています")
        if url != str(getattr(settings, "public_origin", "")).rstrip("/"):
            return False, "01_Settings の vps_migrated_to_url がこのアプリの URL と違います。シートへの書き込みを止めています"
    return True, ""


def check(db: Session, settings: Any, now: datetime | None = None) -> tuple[bool, str]:
    """呼ぶ側はこれを使う（試験の土台が差し替える）。"""
    return evaluate(db, settings, now)


def status(db: Session, settings: Any, now: datetime | None = None) -> dict:
    """管理者の診断に出す形。"""
    ok, reason = evaluate(db, settings, now)
    read_at = settings_read_at(db)
    return {"allowed": ok, "reason": reason, "settingsReadAt": read_at.isoformat() if read_at else "",
            "migratedToUrl": migrated_to_url(db)}
