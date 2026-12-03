"""worker の予定の登録と枠の判定。"""
from datetime import datetime, timezone

from app import worker
from app.models import JobRun


def test_registrations_register_expected_schedules():
    worker.register_builtin_schedules()
    loaded = worker.load_registrations()
    assert "app.services.calendar_sync" in loaded and "app.services.master_sync" in loaded
    names = set(worker.schedules())
    assert {"purge", "calendar_sync", "master_sync", "reconcile"} <= names
    assert worker.schedules()["calendar_sync"].every_minutes == 1
    assert worker.schedules()["master_sync"].every_minutes == 5
    assert worker.schedules()["reconcile"].at == (2, 10)


def test_each_slot_runs_once(session_factory):
    calls = []
    worker.register_schedule("calendar_sync", task=lambda sf: calls.append(1) or {"ok": True}, every_minutes=1)
    sched = worker.Scheduler(session_factory)
    t = datetime(2026, 12, 3, 3, 0, 10, tzinfo=timezone.utc)
    assert sched.tick(t) == ["calendar_sync"]
    assert sched.tick(t.replace(second=40)) == []
    assert sched.tick(t.replace(minute=1)) == ["calendar_sync"]
    assert len(calls) == 2
    with session_factory() as db:
        assert db.query(JobRun).filter(JobRun.kind == "schedule:calendar_sync", JobRun.ok.is_(True)).count() == 2


def test_daily_schedule_outside_window_does_not_run(session_factory):
    worker.register_schedule("reconcile", task=lambda sf: {"ok": True}, at=(2, 10))
    sched = worker.Scheduler(session_factory)
    assert sched.tick(datetime(2026, 12, 3, 3, 0, tzinfo=timezone.utc)) == []  # 12:00 JST
    assert sched.tick(datetime(2026, 12, 3, 17, 15, tzinfo=timezone.utc)) == ["reconcile"]  # 2:15 JST


def test_failed_task_is_recorded(session_factory):
    def boom(sf):
        raise RuntimeError("x")

    worker.register_schedule("master_sync", task=boom, every_minutes=5)
    row = worker.run_task(session_factory, "master_sync")
    assert row.ok is False and "RuntimeError" in row.summary_json["error"]


def test_purge_runs(session_factory):
    result = worker.purge(session_factory)
    assert result["ok"] is True


def test_worker_main_uses_app_worker_module():
    """罠 73: `python -m app.worker` で app.worker の main を呼ぶ（__main__ の予定は空になる）。"""
    import inspect

    src = inspect.getsource(worker)
    assert "from app import worker as _worker_module" in src
