"""RPC の口（POST /api/rpc/<name>）の取り決め。応答の本文は GAS の戻り値そのもの。"""
import json

import pytest

from app import rpc
from app.models import AuditLog, IdempotencyKey, Note
from conftest import rpc_call, set_role

EMAIL = "tanaka@lineworks-local.info"


@pytest.fixture
def logged_in(login_as):
    login_as(EMAIL)


def test_closed_list_matches_gas_screen_functions():
    assert set(rpc.SCREEN_FUNCTIONS) == {"getBootstrap", "saveBoardOverride", "upsertNote", "setDaySetting",
                                         "manualSyncNow", "listArchive"}
    assert set(rpc.ADMIN_FUNCTIONS) == {"resetAndResync", "diagnoseGcalSync"}
    # GAS で誰でも呼べてしまった管理用の関数は出さない（癖 7）
    for name in ("clearAllEvents", "syncFromGcalToSheet", "installGcalSyncTrigger", "setupGcalSync"):
        assert name not in rpc.RPC_FUNCTIONS


def test_register_rejects_unknown_and_double_and_non_admin_registration():
    with pytest.raises(ValueError):
        rpc.register("clearAllEvents", lambda ctx: None)
    rpc.register("listArchive", lambda ctx, m=None: None)
    with pytest.raises(ValueError):
        rpc.register("listArchive", lambda ctx, m=None: None)
    with pytest.raises(ValueError):
        rpc.register("resetAndResync", lambda ctx: None)  # admin=True が要る


def test_response_body_is_the_gas_return_value(client, logged_in):
    rpc.register("listArchive", lambda ctx, month=None: {"ok": True, "events": [], "month": month})
    resp = rpc_call(client, "listArchive", "2026-11")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "events": [], "month": "2026-11"}
    assert resp.headers["cache-control"] == "no-store"


def test_bare_array_body_is_also_accepted(client, logged_in):
    rpc.register("listArchive", lambda ctx, month=None: {"ok": True, "month": month})
    resp = client.post("/api/rpc/listArchive", json=["2026-10"])
    assert resp.json()["month"] == "2026-10"


def test_missing_args_are_none_and_extra_args_are_dropped(client, logged_in):
    rpc.register("setDaySetting", lambda ctx, d=None, t=None, m=None: {"ok": True, "got": [d, t, m]}, write=True)
    assert rpc_call(client, "setDaySetting", "2026-12-01").json()["got"] == ["2026-12-01", None, None]
    assert rpc_call(client, "setDaySetting", "a", "b", "c", "d").json()["got"] == ["a", "b", "c"]


def test_rpc_error_returns_gas_shaped_error_and_rolls_back(client, db, logged_in):
    def handler(ctx, month_key=None, text=None):
        ctx.db.add(Note(month_key="2026-12", note="x"))
        ctx.db.flush()
        raise rpc.RpcError("OUT_OF_EDITABLE_RANGE")

    rpc.register("upsertNote", handler, write=True, target_arg="first")
    resp = rpc_call(client, "upsertNote", "2026-12", "x")
    assert resp.status_code == 200
    assert resp.json() == {"ok": False, "error": "OUT_OF_EDITABLE_RANGE"}
    db.expire_all()
    assert db.query(Note).count() == 0
    row = db.query(AuditLog).one()
    assert row.ok is False and row.fn == "upsertNote" and json.loads(row.target_ids) == ["2026-12"]


def test_write_is_audited_with_target(client, db, logged_in):
    rpc.register("saveBoardOverride", lambda ctx, p=None: {"ok": True, "gcal_event_id": p["gcal_event_id"]},
                 write=True, target_arg="first.gcal_event_id")
    assert rpc_call(client, "saveBoardOverride", {"gcal_event_id": "ev1"}).json()["ok"] is True
    row = db.query(AuditLog).one()
    assert row.ok is True and row.user_email == EMAIL and json.loads(row.target_ids) == ["ev1"]


def test_admin_functions_are_403_for_non_admin(client, db, logged_in):
    rpc.register("resetAndResync", lambda ctx: {"ok": True}, write=True, admin=True)
    resp = rpc_call(client, "resetAndResync")
    assert resp.status_code == 403 and resp.json() == {"ok": False, "error": "FORBIDDEN"}
    set_role(db, EMAIL, "admin")
    assert rpc_call(client, "resetAndResync").json() == {"ok": True}


def test_owner_is_always_admin(client, db, login_as):
    set_role(db, "owner@lineworks-local.info", "viewer", enabled="FALSE")
    login_as("owner@lineworks-local.info")
    rpc.register("diagnoseGcalSync", lambda ctx: {"ok": True, "role": ctx.role}, admin=True)
    assert rpc_call(client, "diagnoseGcalSync").json() == {"ok": True, "role": "admin"}


@pytest.mark.parametrize("headers,status", [
    ({"origin": "https://evil.example.com"}, 403),
    ({"origin": "https://leader.lineworks-local.net"}, 200),
])
def test_origin_is_checked(client, logged_in, headers, status):
    rpc.register("listArchive", lambda ctx, m=None: {"ok": True})
    assert rpc_call(client, "listArchive", "2026-11", headers=headers).status_code == status


def test_without_origin_requires_same_origin_fetch(client, logged_in):
    rpc.register("listArchive", lambda ctx, m=None: {"ok": True})
    resp = client.post("/api/rpc/listArchive", json={"args": []}, headers={"Sec-Fetch-Site": "cross-site"})
    assert resp.status_code == 403


def test_shape_errors(client, logged_in):
    rpc.register("listArchive", lambda ctx, m=None: {"ok": True})
    assert client.post("/api/rpc/listArchive", content=b"[]", headers={"content-type": "text/plain"}).status_code == 415
    assert client.post("/api/rpc/listArchive", content=b"{bad", headers={"content-type": "application/json"}).status_code == 400
    assert client.post("/api/rpc/listArchive", json={"args": "x"}).status_code == 400
    assert client.post("/api/rpc/nope", json={"args": []}).status_code == 404
    assert client.post("/api/rpc/listArchive", content=b"[" + b'"' + b"a" * (300 * 1024) + b'"]',
                       headers={"content-type": "application/json"}).status_code == 413


def test_closed_list_name_without_handler_is_501(client, logged_in):
    assert rpc_call(client, "getBootstrap").status_code == 501
    rpc.register("getBootstrap")
    assert rpc_call(client, "getBootstrap").status_code == 501


def test_unexpected_error_is_500_without_details(client, logged_in):
    def boom(ctx):
        raise RuntimeError("secret detail")

    rpc.register("getBootstrap", boom)
    resp = rpc_call(client, "getBootstrap")
    assert resp.status_code == 500 and "secret" not in resp.text


def test_idempotency_key_replays_first_result(client, db, logged_in):
    calls = []

    def handler(ctx, month_key=None, text=None):
        calls.append(month_key)
        return {"ok": True, "n": len(calls)}

    rpc.register("upsertNote", handler, write=True, target_arg="first")
    headers = {"X-Idempotency-Key": "key-0123456789"}
    first = rpc_call(client, "upsertNote", "2026-12", "a", headers=headers).json()
    second = rpc_call(client, "upsertNote", "2026-12", "a", headers=headers).json()
    assert first == second == {"ok": True, "n": 1} and calls == ["2026-12"]
    assert db.query(IdempotencyKey).one().state == "done"


def test_api_config_returns_portal_url(client, login_as):
    assert client.get("/api/config").status_code == 401
    login_as(EMAIL)
    body = client.get("/api/config").json()
    assert body == {"ok": True, "portalUrl": "https://portal.example.invalid/exec", "env": "staging"}


def test_healthz_is_minimal_outside(client):
    assert client.get("/healthz").json() == {"ok": True, "env": "staging"}
    assert "detail" not in client.get("/healthz?detail=1").json()
