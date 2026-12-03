"""画面から呼ぶ関数（RPC）の登録と呼び出し。`POST /api/rpc/{fn}`、本文は `{"args": [...]}`（仕様書 4 章）。

入口で確かめること: Origin が PUBLIC_ORIGIN（無ければ Sec-Fetch-Site: same-origin）、Content-Type: application/json、
fn が閉じたリスト RPC_FUNCTIONS にある、本文の大きさ、本文が {"args": 配列}（配列だけの本文も受ける）。

応答（画面 web/static/app.js の gas() の取り決め。応答の本文は GAS の戻り値そのもの。包まない）:
- 成功        200 R（業務関数の戻り値。GAS と同じ {ok:true, ...} など）
- 業務エラー   200 {"ok": false, "error": "GAS と同じ文"}（業務関数が RpcError を raise。書き込みは戻す。
              GAS の各関数が catch して {ok:false, error: e.message} を返していたのと同じ）
- 未ログイン   401 {"ok": false, "error": "ログインが必要です。", "login": "/auth/login"}（main.py）
- 管理者でない 403 {"ok": false, "error": "FORBIDDEN"}（admin=True の関数を admin でない人が呼んだ）
- 別サイト     403、JSON でない 415、本文が大きすぎる 413、形が違う 400
- 閉じたリストに無い関数 404、リストにあるがまだ登録していない関数 501
- 冪等キーが処理中 409、想定外のエラー 500（詳細はログだけ）
  （401 以外の 4xx・5xx は、画面が本文の error を文として出す）

登録（担当 C）: `app/domain/register.py` に `register_all(register)` を置く。起動時に rpc.load_domain_handlers が
それを 1 回呼ぶ。RPC_FUNCTIONS に無い名前は register できない（ValueError）。

    def saveBoardOverride(ctx: RpcContext, payload=None):
        ...                       # ctx.db・ctx.user.email（小文字）・ctx.role・ctx.now（UTC）・ctx.settings
        raise RpcError("FORBIDDEN")

    def register_all(register):
        register("getBootstrap", getBootstrap)
        register("saveBoardOverride", saveBoardOverride, write=True, target_arg="first.gcal_event_id")
        register("resetAndResync", resetAndResync, write=True, admin=True)

register(name, handler=None, *, write=False, admin=False, target_arg=None):
- write=True: 書く関数。X-Idempotency-Key を受け（同じ人の同じキーの 2 回目は 1 回目の返事を返す）、
  audit_log を同じトランザクションで残す。
- admin=True: role が admin の人だけ（違えば 403 FORBIDDEN）。
- target_arg: 監査に残す対象の場所。"first"（第 1 引数）・"first.gcal_event_id"（第 1 引数の dict のキー）。
- 引数は GAS と同じ並びの位置引数。足りない引数は None（既定値があればそれ）、余った引数は捨てる（JS と同じ）。
- 業務関数は commit しない（rpc が冪等キー・監査と一緒に確定する）。
"""
from __future__ import annotations

import importlib
import inspect
import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import audit, permissions, timeutil
from app.auth import CurrentUser, check_same_origin, require_user
from app.config import Settings, get_settings
from app.db import get_db
from app.models import IdempotencyKey
from app.serialize import json_default

log = logging.getLogger(__name__)

TARGET_ARGS = ("first", "first.gcal_event_id")

# 閉じたリスト。ここに無い名前は 404。
SCREEN_FUNCTIONS: tuple[str, ...] = (
    "getBootstrap", "saveBoardOverride", "upsertNote", "setDaySetting", "manualSyncNow", "listArchive",
)
ADMIN_FUNCTIONS: tuple[str, ...] = ("resetAndResync", "diagnoseGcalSync")
RPC_FUNCTIONS: frozenset[str] = frozenset(SCREEN_FUNCTIONS + ADMIN_FUNCTIONS)

BODY_LIMIT = 256 * 1024


@dataclass(frozen=True)
class FunctionSpec:
    """閉じたリストの 1 行（register が作る）。"""

    name: str
    write: bool = False
    admin: bool = False
    target_arg: str | None = None


IDEMPOTENCY_HEADER = "X-Idempotency-Key"
IDEMPOTENCY_TTL = timedelta(hours=24)
_IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{8,128}\Z")

ERR_SHAPE = "呼び出しの形が正しくありません。"
ERR_FORBIDDEN_ORIGIN = "この画面からは操作できません。"
ERR_ARGS = "引数の数が正しくありません。"
ERR_INTERNAL = "サーバーでエラーが起きました。時間をおいてもう一度お試しください。"
ERR_IN_PROGRESS = "同じ操作を処理しています。少し待ってから画面を読み込み直してください。"
ERR_KEY_REUSED = "同じ操作キーが別の操作に使われています。画面を読み込み直してください。"
ERR_UNKNOWN_FN = "その操作はありません。"
ERR_FORBIDDEN = "FORBIDDEN"  # GAS の throw new Error('FORBIDDEN') と同じ文
ERR_TOO_LARGE = "送る内容が大きすぎます。"


class RpcError(Exception):
    """業務エラー（200 の {ok:false, error}）。message は画面にそのまま出る（GAS の throw new Error('...') と同じ文にする）。"""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class RpcNotImplemented(Exception):
    pass


@dataclass
class RpcContext:
    """業務関数に渡す。

    - db: この呼び出しのセッション（commit しない）
    - user: CurrentUser(email, name)。email は Google ログインのメール（小文字・空にならない）
    - now: この呼び出しの時刻（UTC。1 回の呼び出しの中で同じ値を使う）
    - settings: app.config.Settings
    - fn: 呼ばれた関数名
    - role: viewer／editor／admin（permissions.role_for。1 回だけ求める）
    """

    db: Session
    user: CurrentUser
    settings: Settings
    now: datetime = field(default_factory=lambda: timeutil.now_utc())
    request: Request | None = None
    fn: str = ""
    _role: str | None = field(default=None, repr=False)

    @property
    def role(self) -> str:
        if self._role is None:
            self._role = permissions.role_for(self.db, self.user.email, self.settings)
        return self._role

    @property
    def can_edit(self) -> bool:
        return self.role in ("editor", "admin")

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


Handler = Callable[..., Any]


def _not_implemented(ctx: RpcContext, *args: Any) -> Any:
    raise RpcNotImplemented()


_specs: dict[str, FunctionSpec] = {}
_registry: dict[str, Handler] = {}


def reset_registry() -> None:
    """閉じたリストを空に戻す（試験用）。"""
    _specs.clear()
    _registry.clear()


def register(name: str, handler: Handler | None = None, *, write: bool = False, admin: bool = False,
             target_arg: str | None = None) -> Handler | None:
    """業務関数を登録する。handler が無ければ名前だけ（501）。RPC_FUNCTIONS に無い名前・二重登録は ValueError。"""
    if name not in RPC_FUNCTIONS:
        raise ValueError(f"閉じたリスト（RPC_FUNCTIONS）に無い関数名です: {name!r}")
    if name in _specs:
        raise ValueError(f"二重に登録しています: {name}")
    if target_arg is not None and target_arg not in TARGET_ARGS:
        raise ValueError(f"target_arg は {TARGET_ARGS} のどれか: {target_arg}")
    if name in ADMIN_FUNCTIONS and not admin:
        raise ValueError(f"{name} は管理者だけの関数です（admin=True で登録してください）")
    _specs[name] = FunctionSpec(name=name, write=bool(write), admin=bool(admin), target_arg=target_arg)
    _registry[name] = handler if handler is not None else _not_implemented
    return handler


def get_spec(name: str) -> FunctionSpec | None:
    return _specs.get(name)


def get_handler(name: str) -> Handler | None:
    return _registry.get(name)


def registered_functions() -> list[str]:
    """登録した関数（登録の順）。"""
    return list(_specs)


def is_implemented(name: str) -> bool:
    return _registry.get(name, _not_implemented) is not _not_implemented


def implemented_functions() -> list[str]:
    return [name for name in _specs if is_implemented(name)]


def load_domain_handlers() -> list[str]:
    """担当 C の app.domain.register.register_all(register) を呼ぶ（無ければ何もしない＝閉じたリストは空）。"""
    try:
        domain_register = importlib.import_module("app.domain.register")
    except ModuleNotFoundError as exc:
        if exc.name in ("app.domain", "app.domain.register"):
            log.warning("rpc: app.domain.register がまだありません（呼べる関数はありません）")
            return []
        raise
    domain_register.register_all(register)
    return implemented_functions()


# ===== JSON =====


def dumps(body: Any) -> str:
    return json.dumps(body, ensure_ascii=False, default=json_default, separators=(",", ":"))


def json_response(body: dict[str, Any] | str, status_code: int = 200) -> Response:
    content = body if isinstance(body, str) else dumps(body)
    return Response(
        content=content,
        status_code=status_code,
        media_type="application/json; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )


def error_response(message: str, status_code: int) -> Response:
    return json_response({"ok": False, "error": message}, status_code)


# ===== 呼び出し =====


def _call(ctx: RpcContext, handler: Handler, args: list[Any]) -> Any:
    sig = inspect.signature(handler)
    params = list(sig.parameters.values())
    if not any(p.kind == p.VAR_POSITIONAL for p in params):
        # GAS（JS）は余った引数を黙って捨て、足りない引数は undefined にする。同じく切り詰め、
        # 既定値の無い足りない引数は None で埋める（仕様書 4-1）
        positional = [p for p in params if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)][1:]
        args = list(args)[:len(positional)]
        for p in positional[len(args):]:
            if p.default is not p.empty:
                break
            args.append(None)
    try:
        bound = sig.bind(ctx, *args)
    except TypeError as exc:
        raise RpcError(ERR_ARGS) from exc
    return handler(*bound.args, **bound.kwargs)


def _target_ids(spec: FunctionSpec, args: list[Any]) -> list[str]:
    if not args:
        return []
    first = args[0]
    if spec.target_arg == "first" and isinstance(first, (str, int)):
        return [str(first)]
    if spec.target_arg == "first.gcal_event_id" and isinstance(first, dict):
        value = first.get("gcal_event_id")
        return [str(value)] if isinstance(value, (str, int)) and str(value) else []
    return []


def _replay(db: Session, user_email: str, key: str, fn: str) -> Response | None:
    row = db.get(IdempotencyKey, (user_email, key))
    if row is None:
        return None
    if row.fn != fn:
        return error_response(ERR_KEY_REUSED, 400)
    if row.state != "done":
        return error_response(ERR_IN_PROGRESS, 409)
    return json_response(row.response_json)


def purge_idempotency_keys(db: Session, now: datetime | None = None) -> int:
    """24 時間より古い冪等キーを消す（worker の purge）。消した件数を返す。commit は呼び出し側。"""
    cutoff = (now or timeutil.now_utc()) - IDEMPOTENCY_TTL
    return int(db.execute(delete(IdempotencyKey).where(IdempotencyKey.created_at < cutoff)).rowcount or 0)


def _audit_failure(db: Session, user: CurrentUser, spec: FunctionSpec, args: list[Any], message: str) -> None:
    """失敗した書き込みの記録（業務の書き込みを戻した後、別のトランザクションで）。"""
    fn = spec.name
    try:
        audit.record(db, user.email, fn, _target_ids(spec, args), ok=False, error=message)
        db.commit()
    except Exception:  # noqa: BLE001 - 記録の失敗で応答を変えない
        db.rollback()
        log.exception("rpc %s: could not write audit_log", fn)


def dispatch(fn: str, args: list[Any], *, db: Session, user: CurrentUser, settings: Settings,
             request: Request | None = None, idempotency_key: str | None = None) -> Response:
    if fn not in RPC_FUNCTIONS:
        return error_response(ERR_UNKNOWN_FN, 404)
    handler = _registry.get(fn)
    spec = _specs.get(fn)
    if handler is None or spec is None:
        return error_response(f"この機能はまだ用意されていません。（{fn}）", 501)
    ctx = RpcContext(db=db, user=user, settings=settings, now=timeutil.now_utc(), request=request, fn=fn)
    writes = spec.write
    use_key = bool(idempotency_key) and writes
    key_row: IdempotencyKey | None = None

    try:
        if spec.admin and not ctx.is_admin:
            db.rollback()
            return error_response(ERR_FORBIDDEN, 403)
        if use_key:
            replay = _replay(db, user.email, idempotency_key, fn)  # type: ignore[arg-type]
            if replay is not None:
                db.rollback()
                return replay
            key_row = IdempotencyKey(user_email=user.email, key=idempotency_key, fn=fn, state="running",
                                     created_at=ctx.now)
            db.add(key_row)
            try:
                # PostgreSQL では、同じキーを処理中の別の呼び出しがあれば、その確定まで待ってから重複になる
                db.flush()
            except IntegrityError:
                db.rollback()
                replay = _replay(db, user.email, idempotency_key, fn)  # type: ignore[arg-type]
                db.rollback()
                return replay or error_response(ERR_IN_PROGRESS, 409)

        result = _call(ctx, handler, args)
        body = dumps(result)
        if key_row is not None:
            key_row.response_json = body
            key_row.state = "done"
        if writes:
            ok = not (isinstance(result, dict) and result.get("ok") is False)
            error = str(result.get("error", ""))[:2000] if isinstance(result, dict) and not ok else ""
            audit.record(db, user.email, fn, _target_ids(spec, args), ok=ok, error=error)
        db.commit()
        return json_response(body)
    except RpcError as exc:
        # GAS の各関数は catch して {ok:false, error: e.message} を返していた。同じ形で 200 を返す（書き込みは戻す）
        db.rollback()
        if writes:
            _audit_failure(db, user, spec, args, exc.message)
        return json_response({"ok": False, "error": exc.message}, 200)
    except RpcNotImplemented:
        db.rollback()
        return error_response(f"この機能はまだ用意されていません。（{fn}）", 501)
    except Exception as exc:  # noqa: BLE001
        log.exception("rpc %s failed", fn)
        db.rollback()
        if writes:
            _audit_failure(db, user, spec, args, f"{type(exc).__name__}")
        return error_response(ERR_INTERNAL, 500)


router = APIRouter()


MAX_ARGS_DEPTH = 32  # 画面の引数は深くても 3 段。深い入れ子は形の誤り（再帰の上限で 500 にしない）


def _too_deep(value: Any, limit: int = MAX_ARGS_DEPTH) -> bool:
    """配列・オブジェクトの入れ子が limit 段を超えるか（再帰を使わずに数える）。"""
    stack = [(value, 1)]
    while stack:
        v, depth = stack.pop()
        if isinstance(v, (list, dict)):
            if depth > limit:
                return True
            stack.extend((c, depth + 1) for c in (v.values() if isinstance(v, dict) else v))
    return False


@router.post("/api/rpc/{fn}")
async def call_rpc(
    fn: str,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: CurrentUser = Depends(require_user),
) -> Response:
    # 入口の確認: 同じサイトの画面からの JSON の呼び出しだけを受ける（ほかのサイトからの書き込みを止める）
    if not check_same_origin(request, settings):
        return error_response(ERR_FORBIDDEN_ORIGIN, 403)
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        return error_response(ERR_SHAPE, 415)
    if fn not in RPC_FUNCTIONS:
        return error_response(ERR_UNKNOWN_FN, 404)

    limit = BODY_LIMIT
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        return error_response(ERR_TOO_LARGE, 413)
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > limit:
            return error_response(ERR_TOO_LARGE, 413)
    if raw.strip():
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError):  # 入れ子が深すぎる JSON（[[[[…]]]]）も形の誤り
            return error_response(ERR_SHAPE, 400)
    else:
        body = {"args": []}
    # 画面は {"args": [...]} で送る。道具の試しやすさのため、配列だけの本文も受ける
    args = body.get("args", []) if isinstance(body, dict) else body
    if not isinstance(args, list) or _too_deep(args):
        return error_response(ERR_SHAPE, 400)

    key = request.headers.get(IDEMPOTENCY_HEADER)
    if key is not None and not _IDEMPOTENCY_KEY_RE.match(key):
        return error_response(ERR_SHAPE, 400)

    return await run_in_threadpool(
        dispatch, fn, args, db=db, user=user, settings=settings, request=request, idempotency_key=key
    )
