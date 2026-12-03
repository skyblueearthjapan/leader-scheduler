"""worker。docker compose の worker サービスで `python -m app.worker`。

2 本のスレッドを動かす（スレッドごとに DB のセッションを持つ。SIGTERM で止まる）:
  ① 行の反映のレーン: services.row_sync.run_once(session_factory, limit=50) を 2 秒ごと（担当 D）
  ② 予定: register_schedule で登録したものを 2 秒ごとに見て、枠が来たら動かす
     （calendar_sync＝C、master_sync・reconcile＝D、purge＝F）

予定は job_runs（kind='schedule:<名前>'）で枠を判定する。枠を始めるときに行を書いて確定してから動かすので、
同じ枠では 1 回だけ（失敗しても次の枠まで待つ。worker を再起動しても同じ枠で動き直さない）。
毎日の予定は「時刻 at から window_minutes 分の間」が枠で、その外で起動しても動かない。

登録の口（担当 C・D）: 下の REGISTRATION_MODULES のモジュールに `register_worker()` を書き、その中で
worker.register_schedule(...) を呼ぶ。モジュールがまだ無ければ飛ばす。

手で動かす: `python -m app.worker run <名前>`（例 `run calendar_sync`、`run reconcile --check`）。
`--check` は予定の関数に check_only=True を渡す。
"""
from __future__ import annotations

import importlib
import inspect
import logging
import signal
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app import timeutil
from app.models import JobRun

log = logging.getLogger(__name__)

SCHEDULE_PREFIX = "schedule:"
ROW_SYNC_SECONDS = 2.0
SCHEDULER_SECONDS = 2.0
JOB_RUNS_KEEP_DAYS = 30

# 担当 C・D が register_worker() を置くモジュール（無いものは飛ばす）
REGISTRATION_MODULES: tuple[str, ...] = (
    "app.services.calendar_sync",  # C: カレンダー同期（1 分ごと）
    "app.services.master_sync",  # D: 01_Settings・02_Users の取り込み（数分ごと）
    "app.services.row_sync",  # D: 行の反映（レーンは worker が回す。予定を足すなら register_worker）
    "app.services.reconcile",  # D: 毎晩の照合
)

TaskFn = Callable[..., Any]


@dataclass(frozen=True)
class Schedule:
    name: str
    task: TaskFn  # task(session_factory, **options) -> dict
    at: tuple[int, int] | None = None  # 日本時間の毎日この時刻から
    every_minutes: int | None = None  # この分ごと
    window_minutes: int = 60  # 毎日の予定の枠の長さ
    run_at_startup: bool = False  # 起動したとき、今の枠がまだでも動かす（master_sync・calendar_sync）


_schedules: dict[str, Schedule] = {}


def register_schedule(name: str, *, task: TaskFn, at: tuple[int, int] | None = None,
                      every_minutes: int | None = None, window_minutes: int = 60,
                      run_at_startup: bool = False) -> None:
    """予定を登録する。at=(時, 分)（日本時間の毎日）か every_minutes=n のどちらか 1 つ。"""
    if (at is None) == (every_minutes is None):
        raise ValueError("at か every_minutes のどちらか 1 つを指定してください")
    if at is not None and not (0 <= at[0] < 24 and 0 <= at[1] < 60):
        raise ValueError(f"時刻が正しくありません: {at}")
    if every_minutes is not None and not (1 <= every_minutes <= 24 * 60):
        raise ValueError(f"間隔が正しくありません: {every_minutes}")
    _schedules[name] = Schedule(name=name, task=task, at=at, every_minutes=every_minutes,
                                window_minutes=window_minutes, run_at_startup=run_at_startup)


def unregister_schedules() -> None:
    """試験用。"""
    _schedules.clear()


def schedules() -> dict[str, Schedule]:
    return dict(_schedules)


def slot_start(sched: Schedule, now: datetime) -> datetime | None:
    """今の時刻が予定の枠の中なら、その枠の始まり（UTC）。枠の外なら None。"""
    jst = timeutil.to_jst(now)
    if sched.every_minutes is not None:
        midnight = jst.replace(hour=0, minute=0, second=0, microsecond=0)
        elapsed = int((jst - midnight).total_seconds() // 60)
        start = midnight + timedelta(minutes=elapsed - elapsed % sched.every_minutes)
        return start.astimezone(timeutil.UTC)
    hour, minute = sched.at  # type: ignore[misc]
    start = jst.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if start > jst:
        start -= timedelta(days=1)
    if jst - start >= timedelta(minutes=sched.window_minutes):
        return None
    return start.astimezone(timeutil.UTC)


def _slot_taken(db: Session, name: str, start: datetime) -> bool:
    return db.scalars(select(JobRun.id).where(JobRun.kind == SCHEDULE_PREFIX + name,
                                               JobRun.started_at >= start).limit(1)).first() is not None


def _call_task(task: TaskFn, session_factory: Callable[[], Session], options: dict) -> Any:
    params = inspect.signature(task).parameters
    accepted = {k: v for k, v in options.items() if k in params}
    return task(session_factory, **accepted)


def run_task(session_factory: Callable[[], Session], name: str, *, marker: int | None = None,
             options: dict | None = None) -> JobRun:
    """予定を 1 つ動かし、job_runs（kind='schedule:<名前>'）に結果を書く。marker は先に書いた行の id。"""
    sched = _schedules[name]
    with session_factory() as db:
        if marker is None:
            row = JobRun(kind=SCHEDULE_PREFIX + name, started_at=timeutil.now_utc(), ok=False,
                          summary_json={"state": "running"})
            db.add(row)
            db.commit()
            marker = row.id
    ok, summary = False, {}
    try:
        result = _call_task(sched.task, session_factory, options or {})
        ok = not (isinstance(result, dict) and result.get("ok") is False)
        summary = result if isinstance(result, dict) else {"result": result}
    except Exception as error:  # noqa: BLE001 - 記録して次の枠を待つ
        log.exception("scheduled task failed: %s", name)
        summary = {"error": f"{type(error).__name__}: {error}"[:2000]}
    with session_factory() as db:
        row = db.get(JobRun, marker)
        row.finished_at = timeutil.now_utc()
        row.ok = ok
        try:
            import json

            json.dumps(summary, default=str)
            row.summary_json = summary
        except (TypeError, ValueError):
            row.summary_json = {"result": str(summary)[:2000]}
        db.commit()
        db.refresh(row)
        return row


def skip_daily_on_startup_env() -> bool:
    """SKIP_DAILY_ON_STARTUP=1: 起動した時に枠の中にある毎日の予定を、その回だけ飛ばす（切り替えの夜に使う）。"""
    import os

    return os.environ.get("SKIP_DAILY_ON_STARTUP", "").strip().lower() in ("1", "true", "yes")


@dataclass
class Scheduler:
    session_factory: Callable[[], Session]
    started: bool = False
    # 起動した時に枠の中にある毎日の予定（照合など）を動かさず、
    # 枠を「飛ばした」として記録する。切り替えの夜に worker を起動するとき、確かめの前に書き始めないため。
    skip_daily_on_startup: bool = False

    def due(self, now: datetime | None = None) -> list[tuple[str, int]]:
        """今の枠で動かす予定（名前と、先に書いた job_runs の id）。枠の行はここで書いて確定する。"""
        now = now or timeutil.now_utc()
        first = not self.started
        self.started = True
        out: list[tuple[str, int]] = []
        with self.session_factory() as db:
            for name, sched in _schedules.items():
                start = slot_start(sched, now)
                if start is None and not (first and sched.run_at_startup):
                    continue
                if start is not None and _slot_taken(db, name, start) and not (first and sched.run_at_startup):
                    continue
                if first and self.skip_daily_on_startup and sched.at is not None and start is not None:
                    db.add(JobRun(kind=SCHEDULE_PREFIX + name, started_at=now, finished_at=now, ok=True,
                                   summary_json={"state": "skipped", "reason": "SKIP_DAILY_ON_STARTUP"}))
                    db.commit()
                    log.warning("scheduled task skipped on startup (SKIP_DAILY_ON_STARTUP): %s", name)
                    continue
                row = JobRun(kind=SCHEDULE_PREFIX + name, started_at=now, ok=False,
                              summary_json={"state": "running"})
                db.add(row)
                db.commit()
                out.append((name, row.id))
        return out

    def tick(self, now: datetime | None = None) -> list[str]:
        ran = []
        for name, marker in self.due(now):
            log.info("scheduled task start: %s", name)
            run_task(self.session_factory, name, marker=marker)
            ran.append(name)
        return ran


# ===== F の予定: purge（毎日 3:30） =====


def purge(session_factory: Callable[[], Session]) -> dict:
    """冪等キー 24 時間・期限切れのセッション・30 日より古い job_runs を消す（audit_log は消さない）。"""
    from sqlalchemy import delete

    from app import rpc
    from app.models import UserSession

    now = timeutil.now_utc()
    with session_factory() as db:
        keys = rpc.purge_idempotency_keys(db, now)
        sessions = int(db.execute(delete(UserSession).where(UserSession.expires_at < now)).rowcount or 0)
        runs = int(db.execute(delete(JobRun).where(
            JobRun.started_at < now - timedelta(days=JOB_RUNS_KEEP_DAYS))).rowcount or 0)
        db.commit()
    return {"ok": True, "idempotencyKeys": keys, "sessions": sessions, "jobRuns": runs}


def register_builtin_schedules() -> None:
    register_schedule("purge", task=purge, at=(3, 30))


def load_registrations() -> list[str]:
    """担当 C・D のモジュールの register_worker() を呼ぶ。呼べたモジュールの名前を返す。"""
    loaded = []
    for module_name in REGISTRATION_MODULES:
        try:
            module = importlib.import_module(module_name)
        except ModuleNotFoundError as exc:
            if exc.name == module_name:
                continue
            raise
        hook = getattr(module, "register_worker", None)
        if callable(hook):
            hook()
            loaded.append(module_name)
    return loaded


def _resolve_row_sync() -> Callable[..., Any] | None:
    try:
        module = importlib.import_module("app.services.row_sync")
    except ModuleNotFoundError as exc:
        if exc.name == "app.services.row_sync":
            return None
        raise
    return getattr(module, "run_once", None)


# ===== スレッド =====


@dataclass
class Worker:
    session_factory: Callable[[], Session]
    app_settings: Any = None
    stop_event: threading.Event = field(default_factory=threading.Event)

    def _loop(self, name: str, seconds: float, body: Callable[[], Any]) -> None:
        log.info("worker thread start: %s", name)
        while not self.stop_event.is_set():
            try:
                body()
            except Exception:  # noqa: BLE001 - 1 回の失敗でスレッドを止めない
                log.exception("worker thread %s failed", name)
            self.stop_event.wait(seconds)
        log.info("worker thread stop: %s", name)

    def row_sync_body(self) -> None:
        fn = _resolve_row_sync()
        if fn is not None:
            fn(self.session_factory, limit=50)

    def scheduler_body(self, scheduler: Scheduler) -> None:
        scheduler.tick()

    def run_forever(self) -> None:
        scheduler = Scheduler(self.session_factory, skip_daily_on_startup=skip_daily_on_startup_env())
        threads = [
            threading.Thread(target=self._loop, args=("row_sync", ROW_SYNC_SECONDS, self.row_sync_body), daemon=True),
            threading.Thread(target=self._loop,
                             args=("scheduler", SCHEDULER_SECONDS, lambda: self.scheduler_body(scheduler)),
                             daemon=True),
        ]
        signal.signal(signal.SIGTERM, lambda *_: self.stop_event.set())
        signal.signal(signal.SIGINT, lambda *_: self.stop_event.set())
        for t in threads:
            t.start()
        while not self.stop_event.is_set():
            self.stop_event.wait(1.0)
        for t in threads:
            t.join(timeout=30)


def main(argv: list[str] | None = None) -> None:  # pragma: no cover - VPS で動かす
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    from app import safety
    from app.config import get_settings
    from app.db import get_sessionmaker

    settings = get_settings()  # fail-closed
    safety.verify_startup(settings)
    sf = get_sessionmaker()
    register_builtin_schedules()
    loaded = load_registrations()
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["run"] and len(args) >= 2 and args[1] in _schedules:
        options = {"check_only": True} if "--check" in args[2:] else {}
        row = run_task(sf, args[1], options=options)
        print(f"{args[1]}: ok={row.ok} {row.summary_json}")
        sys.exit(0 if row.ok else 1)
    if args:
        sys.exit("usage: python -m app.worker [run <" + "|".join(sorted(_schedules)) + "> [--check]]")
    # 罠 73: 起動ログの schedules= に calendar_sync・master_sync などが並んでいることを必ず目で見る
    log.info("starting leader worker (APP_ENV=%s, modules=%s, schedules=%s)", settings.app_env, loaded,
             sorted(_schedules))
    Worker(session_factory=sf, app_settings=settings).run_forever()


if __name__ == "__main__":  # pragma: no cover
    # `python -m app.worker` では、このファイルが `__main__` と `app.worker` の 2 つのモジュールとして読まれる。
    # 各担当の register_worker() は `from app import worker` で `app.worker` の _schedules に登録するので、
    # `__main__` の main() を呼ぶと予定が purge だけになる（2026-11-26 ステージングで発見）。必ず app.worker の main を呼ぶ。
    from app import worker as _worker_module

    _worker_module.main()
