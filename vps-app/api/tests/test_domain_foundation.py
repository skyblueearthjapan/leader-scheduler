"""土台の段階の業務 RPC（C が中身を作る前の最小の形）。形と権限だけを確かめる。"""
from datetime import datetime, timezone

from app.services.calendar_sync import classify_event_type
from conftest import freeze_now, rpc_call, set_role

EMAIL = "tanaka@lineworks-local.info"


def test_bootstrap_shape(client, db, login_as, register_domain, monkeypatch):
    freeze_now(monkeypatch, datetime(2026, 11, 30, 16, 0, tzinfo=timezone.utc))  # JST 12/1 1:00
    set_role(db, EMAIL, "editor")
    login_as(EMAIL)
    body = rpc_call(client, "getBootstrap").json()
    assert body["ok"] is True
    assert body["user"] == {"email": EMAIL, "role": "editor"}
    assert body["settings"] == {"tz": "Asia/Tokyo", "baseMonth": "2026-12", "editableMonths": 2}
    assert body["range"] == {"fromISO": "2026-12-01", "toISO": "2027-01-31"}
    assert body["masters"] == {"types": [], "statuses": []}
    assert body["events"] == [] and body["notes"] == {} and body["daySettings"] == {}
    assert body["syncStatus"] == {"enabled": False, "lastSyncAt": None, "calendarId": None}


def test_viewer_cannot_write(client, db, login_as, register_domain):
    login_as(EMAIL)
    assert rpc_call(client, "upsertNote", "2026-12", "x").json() == {"ok": False, "error": "FORBIDDEN"}
    assert rpc_call(client, "setDaySetting", "2026-12-05", "HOLIDAY", "").json() == {"ok": False, "error": "FORBIDDEN"}
    assert rpc_call(client, "saveBoardOverride", {"gcal_event_id": "e"}).json() == {"ok": False, "error": "FORBIDDEN"}
    assert rpc_call(client, "resetAndResync").status_code == 403


def test_sync_and_archive_are_callable(client, login_as, register_domain):
    login_as(EMAIL)
    # 01_Settings を取り込む前は同期が無効（GAS と同じ SYNC_DISABLED）
    assert rpc_call(client, "manualSyncNow").json() == {"ok": False, "error": "SYNC_DISABLED"}
    assert rpc_call(client, "listArchive", "2026-10").json() == {"ok": True, "events": []}
    assert rpc_call(client, "listArchive", "bad").json() == {"ok": False, "error": "INVALID_MONTH"}


def test_classify_matches_gas_with_meet_fix():
    assert classify_event_type("定例会議", "") == "MEET"  # GAS は MEETING（癖 10 でマスタの MEET にそろえる）
    assert classify_event_type("A社 ご来社", "") == "VISIT"
    assert classify_event_type("1on1", "") == "MEET"
    assert classify_event_type("★大阪", "") == "TRAVEL"
    assert classify_event_type("移動", "★") == "OUT"  # ★ はタイトルの先頭だけ
    assert classify_event_type("ランチ", "") == "DINNER"
    assert classify_event_type("有給", "") == "HOLIDAY"
    assert classify_event_type("", "") == "OTHER"
