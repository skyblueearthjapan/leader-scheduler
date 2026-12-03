"""権限。GAS の getRoleForEmail_ を写す（D8: 今と同じ）＋オーナーは常に admin。

- 02_Users（sheet_users 表。master_sync がシートから取り込む）を上の行から見て、最初にメールが合った行で決める。
  有効（C 列）が FALSE（真偽の false か文字の 'FALSE'。大小は問わない）なら viewer。
  権限（B 列）を trim・小文字にして viewer／editor／admin のどれかならそれ、ほかは viewer。空なら viewer。
- 登録の無い人・メールが空の人は viewer。
- BOOTSTRAP_ADMINS（オーナー imaizumi@）は 02_Users に関係なく常に admin。
- 編集できるのは editor と admin（GAS の `user.role === 'editor' || user.role === 'admin'`）。
- 管理者だけの関数（resetAndResync・diagnoseGcalSync）は admin。
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.constants import EDITOR_ROLES, ROLES
from app.models import SheetUser


def _norm(email: str | None) -> str:
    return (email or "").strip().lower()


def _is_false(text: str) -> bool:
    return (text or "").upper() == "FALSE"  # GAS: String(enabled).toUpperCase() === 'FALSE'（trim しない）


def role_for(db: Session, email: str | None, settings: Settings | None = None) -> str:
    """viewer／editor／admin。"""
    target = _norm(email)
    if not target:
        return "viewer"
    if target in (settings or get_settings()).bootstrap_admin_list:
        return "admin"
    for row in db.scalars(select(SheetUser).order_by(SheetUser.sheet_row)):
        if _norm(row.email) != target:
            continue
        if _is_false(row.enabled_text):
            return "viewer"
        role = (row.role or "viewer").strip().lower() or "viewer"
        return role if role in ROLES else "viewer"
    return "viewer"


def can_edit(db: Session, email: str | None, settings: Settings | None = None) -> bool:
    return role_for(db, email, settings) in EDITOR_ROLES


def is_admin(db: Session, email: str | None, settings: Settings | None = None) -> bool:
    return role_for(db, email, settings) == "admin"
