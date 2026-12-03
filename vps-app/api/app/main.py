"""FastAPI の入口。/api/rpc/{fn}、/api/config、/auth/*（/auth/me・/auth/google-delegate/* を含む）、/healthz。

画面（index.html・styles.css・app.js）は nginx が web/static から返す（api は返さない）。
起動時に設定を読み（欠けていれば起動しない）、安全装置を確かめ、業務関数（app.domain.register。担当 C）を登録する。
起動: `uvicorn --factory app.main:create_app`
"""
from __future__ import annotations

import logging
from datetime import timedelta

from fastapi import Depends, FastAPI, Request
from fastapi.responses import Response
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app import auth, google_delegate, permissions, rpc, safety, sheet_queue, timeutil
from app.auth import CurrentUser, require_user
from app.config import Settings, get_settings
from app.db import get_db

log = logging.getLogger(__name__)

SYNC_DELAY_ALERT = timedelta(minutes=5)


def health_detail(db: Session, settings: Settings) -> dict:
    """管理者だけが見る /healthz の詳細（行の反映の遅れ・関所・最後のカレンダー同期）。"""
    from app.models import JobRun, Outbox
    from app.services import write_gate

    now = timeutil.now_utc()
    oldest = db.scalar(select(func.min(Outbox.first_dirty_at)).where(Outbox.desired_version > Outbox.synced_version))
    blocked = db.scalar(select(func.count()).select_from(Outbox).where(Outbox.state == "blocked")) or 0
    last_sync = db.scalars(select(JobRun).where(JobRun.kind == "schedule:calendar_sync")
                           .order_by(JobRun.started_at.desc()).limit(1)).first()
    return {
        "rowSync": {"pending": sheet_queue.pending_count(db), "blocked": int(blocked),
                    "oldestSeconds": int((now - oldest).total_seconds()) if oldest else 0,
                    "delayed": bool(oldest and now - oldest > SYNC_DELAY_ALERT)},
        "sheetWriteGate": write_gate.status(db, settings, now),
        "calendarSync": None if last_sync is None else {"at": last_sync.started_at, "ok": last_sync.ok},
    }


def create_app(load_handlers: bool = True) -> FastAPI:
    settings = get_settings()  # fail-closed: 必須の値が欠けていればここで止まる
    safety.verify_startup(settings)  # 書き込み先が許可リストを通らなければ止まる
    logging.basicConfig(level=logging.INFO)
    log.info("starting leader api (APP_ENV=%s)", settings.app_env)

    app = FastAPI(title="leader", docs_url=None, redoc_url=None, openapi_url=None)

    @app.exception_handler(auth.AuthRequired)
    async def _auth_required(request: Request, exc: auth.AuthRequired) -> Response:
        return rpc.json_response({"ok": False, "error": auth.ERR_LOGIN_REQUIRED, "login": auth.LOGIN_URL}, 401)

    @app.get("/healthz")
    def healthz(request: Request, detail: int = 0, db: Session = Depends(get_db),
                s: Settings = Depends(get_settings)) -> Response:
        # 外には {"ok", "env"} だけ。詳細はログインした管理者が ?detail=1 で見る。
        try:
            db.execute(text("SELECT 1"))
        except Exception:  # noqa: BLE001
            log.exception("healthz: db check failed")
            return rpc.json_response({"ok": False}, 503)
        body: dict = {"ok": True, "env": s.app_env}
        if detail:
            user = auth.get_optional_user(request, db, s)
            if user is not None and permissions.is_admin(db, user.email, s):
                body["detail"] = health_detail(db, s)
        return rpc.json_response(body)

    @app.get("/api/config")
    def api_config(user: CurrentUser = Depends(require_user), s: Settings = Depends(get_settings)) -> Response:
        """画面の起動時の設定。社内ポータルのリンク先（GAS の doGet の PORTAL_URL の代わり）。"""
        return rpc.json_response({"ok": True, "portalUrl": s.portal_url, "env": s.app_env})

    app.include_router(auth.router)
    app.include_router(google_delegate.router)
    app.include_router(rpc.router)

    if load_handlers:
        log.info("rpc handlers: %s", rpc.load_domain_handlers())
    return app
