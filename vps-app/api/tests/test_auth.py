"""Google ログイン（社内ドメインだけ）とセッション。"""
import time
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app import auth, rpc, timeutil
from app.models import UserSession
from conftest import rpc_call

CLIENT_ID = "test-client-id.apps.googleusercontent.com"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def make_id_token(nonce, key=KEY, **overrides):
    now = int(time.time())
    claims = {
        "iss": "https://accounts.google.com", "aud": CLIENT_ID, "azp": CLIENT_ID, "sub": "1234567890",
        "iat": now, "exp": now + 600, "nonce": nonce, "email": "Tanaka@lineworks-local.info",
        "email_verified": True, "hd": "lineworks-local.info",
    }
    claims.update(overrides)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": "k1"})


@pytest.fixture(autouse=True)
def fake_google(monkeypatch):
    monkeypatch.setattr(auth, "resolve_signing_key", lambda token: KEY.public_key())
    holder = {"claims": {}, "key": KEY, "calls": []}

    def _exchange(code, redirect_uri, verifier, settings):
        holder["calls"].append((code, redirect_uri, verifier))
        claims = {"nonce": holder["nonce"], **holder["claims"]}
        return {"id_token": make_id_token(claims.pop("nonce"), key=holder["key"], **claims)}

    monkeypatch.setattr(auth, "exchange_code", _exchange)
    return holder


def start_login(client, next_path=None):
    resp = client.get("/auth/login", params={"next": next_path} if next_path else None)
    assert resp.status_code == 302
    q = parse_qs(urlparse(resp.headers["location"]).query)
    return resp, {k: v[0] for k, v in q.items()}


def finish_login(client, fake_google, params, state=None):
    fake_google["nonce"] = params["nonce"]
    return client.get("/auth/callback", params={"code": "abc", "state": state or params["state"]})


def test_login_redirect_has_state_nonce_pkce_and_hd(client):
    resp, q = start_login(client)
    assert resp.headers["location"].startswith(auth.GOOGLE_AUTH_URL)
    assert q["client_id"] == CLIENT_ID
    assert q["redirect_uri"] == "https://leader.lineworks-local.net/auth/callback"
    assert q["hd"] == "lineworks-local.info"
    assert q["code_challenge_method"] == "S256" and len(q["code_challenge"]) == 43
    assert len(q["state"]) > 30 and len(q["nonce"]) > 30
    assert "prompt" not in q
    assert q["scope"] == "openid email profile"
    cookie = resp.headers["set-cookie"]
    assert auth.LOGIN_FLOW_COOKIE in cookie and "HttpOnly" in cookie and "Secure" in cookie


def test_successful_login_returns_to_next(client, db, fake_google):
    _, q = start_login(client, "/?month=2026-12")
    resp = finish_login(client, fake_google, q)
    assert resp.status_code == 302 and resp.headers["location"] == "/?month=2026-12"
    assert auth.SESSION_COOKIE in ";".join(resp.headers.get_list("set-cookie"))
    row = db.query(UserSession).one()
    assert row.email == "tanaka@lineworks-local.info" and row.name == "tanaka"
    assert fake_google["calls"][0][2]  # PKCE の verifier


def test_state_mismatch_is_rejected(client, fake_google, db):
    _, q = start_login(client)
    assert finish_login(client, fake_google, q, state="wrong-state").status_code == 403
    assert db.query(UserSession).count() == 0


@pytest.mark.parametrize("claims", [
    {"nonce": "other-nonce"}, {"aud": "someone-else"}, {"azp": "someone-else"}, {"iss": "https://evil.example.com"},
    {"exp": int(time.time()) - 3600, "iat": int(time.time()) - 7200}, {"email_verified": False},
    {"hd": "gmail.com"}, {"hd": None}, {"email": "tanaka@gmail.com"}, {"sub": None},
])
def test_bad_id_token_claims_are_rejected(client, fake_google, db, claims):
    fake_google["claims"] = claims
    _, q = start_login(client)
    assert finish_login(client, fake_google, q).status_code == 403
    assert db.query(UserSession).count() == 0


def test_bad_signature_is_rejected(client, fake_google, db):
    fake_google["key"] = OTHER_KEY
    _, q = start_login(client)
    assert finish_login(client, fake_google, q).status_code == 403


@pytest.mark.parametrize("value,expected", [
    ("/?month=2026-12", "/?month=2026-12"), ("//evil.example.com/", "/"), ("https://evil.example.com/", "/"),
    ("/\\evil.example.com", "/"), ("/auth/login", "/"), ("", "/"), (None, "/"), ("/a\nb", "/"),
])
def test_safe_next(value, expected):
    assert auth.safe_next(value) == expected


def test_rpc_requires_login_and_logout_revokes(client, db, login_as):
    rpc.register("listArchive", lambda ctx, month=None: {"ok": True, "events": []})
    resp = rpc_call(client, "listArchive", "2026-11")
    assert resp.status_code == 401
    assert resp.json() == {"ok": False, "error": auth.ERR_LOGIN_REQUIRED, "login": "/auth/login"}
    login_as("tanaka@lineworks-local.info")
    assert rpc_call(client, "listArchive", "2026-11").status_code == 200
    assert client.post("/auth/logout").status_code == 200
    assert db.query(UserSession).count() == 0


def test_logout_from_other_site_is_refused(client, login_as):
    login_as("tanaka@lineworks-local.info")
    assert client.post("/auth/logout", headers={"origin": "https://evil.example.com"}).status_code == 403


def test_session_expires_after_max_age(client, db, login_as, monkeypatch):
    login_as("tanaka@lineworks-local.info")
    assert client.get("/auth/me").status_code == 200
    later = timeutil.now_utc() + timedelta(days=91)
    monkeypatch.setattr(timeutil, "now_utc", lambda: later)
    assert client.get("/auth/me").status_code == 401


def test_tampered_session_cookie_is_rejected(client, login_as):
    login_as("tanaka@lineworks-local.info")
    client.cookies.set(auth.SESSION_COOKIE, "tampered")
    assert client.get("/auth/me").status_code == 401


def test_cookie_names_are_leader():
    assert auth.SESSION_COOKIE == "__Host-leader_session"
    assert auth.LOGIN_FLOW_COOKIE == "__Host-leader_login"


def test_bootstrap_admin_is_the_owner_only(settings):
    assert auth.is_bootstrap_admin("OWNER@lineworks-local.info", settings)
    assert not auth.is_bootstrap_admin("tanaka@lineworks-local.info", settings)
    assert not auth.is_bootstrap_admin("", settings)
