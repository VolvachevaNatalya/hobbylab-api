"""
Regression tests for PATCH /admin/users/{user_id} — admin user blocking.

Scenarios verified:
  - Unauthenticated request → 401
  - Non-admin regular user → 403
  - Target user not found → 404
  - Invalid action value → 422
  - Admin blocks themselves → 400
  - Admin blocks another system administrator → 400
  - Successful block sets status="blocked" and increments token_version
  - Successful unblock sets status="active"
  - After block, existing JWT is immediately rejected (403) on protected endpoints
  - After block, user cannot log in via Google / Facebook / Apple
  - After unblock, new social login succeeds and tokens work
"""
from unittest.mock import patch

from app.core.security import create_access_token
from app.models.user import User
from app.models.user_auth_provider import UserAuthProvider


# ── Helpers ───────────────────────────────────────────────────────────────────

def _make_user(db, email, is_system_admin=False, status="active"):
    u = User(email=email, name="Test", password_hash=None,
             is_system_admin=is_system_admin, status=status, token_version=0)
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _make_social_user(db, email, provider="google", provider_user_id=None):
    pid = provider_user_id or f"{provider}_{email}"
    u = User(email=email, name="Social", password_hash=None,
             status="active", token_version=0)
    db.add(u)
    db.flush()
    db.add(UserAuthProvider(user_id=u.id, provider=provider,
                            provider_user_id=pid, provider_email=email))
    db.commit()
    db.refresh(u)
    return u


def _auth(user_id: int, tv: int = 0) -> dict:
    return {"Authorization": f"Bearer {create_access_token({'user_id': user_id, 'tv': tv})}"}


def _patch_url(user_id: int) -> str:
    return f"/admin/users/{user_id}"


def _google_login(client, sub, email):
    id_info = {"sub": sub, "email": email, "name": "User", "email_verified": True}
    with patch("app.api.auth.os.getenv", return_value="fake-client-id"), \
         patch("google.oauth2.id_token.verify_oauth2_token", return_value=id_info):
        return client.post("/auth/google-login", json={"id_token": "fake"})


def _facebook_login(client, fb_id, email):
    fb_data = {"id": fb_id, "email": email, "name": "User"}
    with patch("app.api.auth._validate_facebook_token", return_value=fb_data):
        return client.post("/auth/facebook-login", json={"access_token": "fake"})


def _apple_login(client, apple_sub, email):
    claims = {"sub": apple_sub, "email": email, "email_verified": True}
    with patch("app.api.auth._validate_apple_token", return_value=claims):
        return client.post("/auth/apple-login", json={"id_token": "fake", "nonce": "fake-nonce"})


# ── Access control ─────────────────────────────────────────────────────────────

def test_block_unauthenticated_returns_401(client, db):
    target = _make_user(db, "target@test.com")
    resp = client.patch(_patch_url(target.id), json={"action": "block"})
    assert resp.status_code == 401


def test_block_non_admin_returns_403(client, db):
    regular = _make_user(db, "regular@test.com", is_system_admin=False)
    target = _make_user(db, "target2@test.com")
    resp = client.patch(_patch_url(target.id), json={"action": "block"},
                        headers=_auth(regular.id))
    assert resp.status_code == 403


# ── Input validation ──────────────────────────────────────────────────────────

def test_invalid_action_returns_422(client, db):
    admin = _make_user(db, "admin@test.com", is_system_admin=True)
    target = _make_user(db, "v_target@test.com")
    resp = client.patch(_patch_url(target.id), json={"action": "delete"},
                        headers=_auth(admin.id))
    assert resp.status_code == 422


def test_missing_action_returns_422(client, db):
    admin = _make_user(db, "admin2@test.com", is_system_admin=True)
    target = _make_user(db, "v_target2@test.com")
    resp = client.patch(_patch_url(target.id), json={},
                        headers=_auth(admin.id))
    assert resp.status_code == 422


def test_nonexistent_user_returns_404(client, db):
    admin = _make_user(db, "admin3@test.com", is_system_admin=True)
    resp = client.patch(_patch_url(99999), json={"action": "block"},
                        headers=_auth(admin.id))
    assert resp.status_code == 404


# ── Business rules ─────────────────────────────────────────────────────────────

def test_block_self_returns_400(client, db):
    admin = _make_user(db, "selfblock@test.com", is_system_admin=True)
    resp = client.patch(_patch_url(admin.id), json={"action": "block"},
                        headers=_auth(admin.id))
    assert resp.status_code == 400
    assert "own" in resp.json()["detail"].lower()


def test_block_sysadmin_returns_400(client, db):
    admin = _make_user(db, "admin4@test.com", is_system_admin=True)
    other_admin = _make_user(db, "other_admin@test.com", is_system_admin=True)
    resp = client.patch(_patch_url(other_admin.id), json={"action": "block"},
                        headers=_auth(admin.id))
    assert resp.status_code == 400
    assert "administrator" in resp.json()["detail"].lower()


# ── Successful block / unblock ─────────────────────────────────────────────────

def test_block_sets_status_blocked(client, db):
    admin = _make_user(db, "admin5@test.com", is_system_admin=True)
    target = _make_user(db, "block_me@test.com")
    resp = client.patch(_patch_url(target.id), json={"action": "block"},
                        headers=_auth(admin.id))
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "blocked"
    assert body["id"] == target.id


def test_block_increments_token_version(client, db):
    admin = _make_user(db, "admin6@test.com", is_system_admin=True)
    target = _make_user(db, "tv_target@test.com")
    original_tv = target.token_version or 0
    client.patch(_patch_url(target.id), json={"action": "block"},
                 headers=_auth(admin.id))
    db.refresh(target)
    assert (target.token_version or 0) == original_tv + 1


def test_unblock_sets_status_active(client, db):
    admin = _make_user(db, "admin7@test.com", is_system_admin=True)
    target = _make_user(db, "unblock_me@test.com", status="blocked")
    resp = client.patch(_patch_url(target.id), json={"action": "unblock"},
                        headers=_auth(admin.id))
    assert resp.status_code == 200
    assert resp.json()["status"] == "active"


def test_unblock_already_active_is_idempotent(client, db):
    admin = _make_user(db, "admin8@test.com", is_system_admin=True)
    target = _make_user(db, "already_active@test.com", status="active")
    resp = client.patch(_patch_url(target.id), json={"action": "unblock"},
                        headers=_auth(admin.id))
    assert resp.status_code == 200
    assert resp.json()["status"] == "active"


def test_response_contains_expected_fields(client, db):
    admin = _make_user(db, "admin9@test.com", is_system_admin=True)
    target = _make_user(db, "fields_target@test.com")
    resp = client.patch(_patch_url(target.id), json={"action": "block"},
                        headers=_auth(admin.id))
    assert resp.status_code == 200
    keys = set(resp.json().keys())
    assert keys == {"id", "name", "email", "provider", "status", "is_system_admin", "created_at"}


# ── JWT invalidation after block ──────────────────────────────────────────────

def test_existing_jwt_rejected_after_block(client, db):
    """A JWT issued before blocking must be rejected on protected endpoints."""
    admin = _make_user(db, "admin10@test.com", is_system_admin=True)
    target = _make_user(db, "jwt_target@test.com")
    # Issue a JWT for the target before blocking
    pre_block_headers = _auth(target.id, tv=0)

    # Confirm the JWT works before the block
    assert client.get("/me", headers=pre_block_headers).status_code == 200

    # Block the user
    client.patch(_patch_url(target.id), json={"action": "block"},
                 headers=_auth(admin.id))

    # The pre-block JWT must now be rejected
    resp = client.get("/me", headers=pre_block_headers)
    assert resp.status_code == 403


def test_unblock_does_not_restore_old_jwt(client, db):
    """After unblock, old pre-block JWTs must remain invalid (tv mismatch)."""
    admin = _make_user(db, "admin11@test.com", is_system_admin=True)
    target = _make_user(db, "jwt_target2@test.com")
    pre_block_headers = _auth(target.id, tv=0)

    client.patch(_patch_url(target.id), json={"action": "block"},
                 headers=_auth(admin.id))
    client.patch(_patch_url(target.id), json={"action": "unblock"},
                 headers=_auth(admin.id))

    # Old JWT still has tv=0, but token_version is now 1 — must be rejected
    resp = client.get("/me", headers=pre_block_headers)
    assert resp.status_code == 401


# ── Social login blocked after block ─────────────────────────────────────────

def test_blocked_user_cannot_login_via_google(client, db):
    sub = "google_sub_blocked"
    user = _make_social_user(db, "gblocked@test.com", provider="google",
                             provider_user_id=sub)
    admin = _make_user(db, "gadmin@test.com", is_system_admin=True)

    # Block the user
    client.patch(_patch_url(user.id), json={"action": "block"},
                 headers=_auth(admin.id))

    resp = _google_login(client, sub, "gblocked@test.com")
    assert resp.status_code == 403


def test_blocked_user_cannot_login_via_facebook(client, db):
    fb_id = "fb_id_blocked"
    user = _make_social_user(db, "fbblocked@test.com", provider="facebook",
                             provider_user_id=fb_id)
    admin = _make_user(db, "fbadmin@test.com", is_system_admin=True)

    client.patch(_patch_url(user.id), json={"action": "block"},
                 headers=_auth(admin.id))

    resp = _facebook_login(client, fb_id, "fbblocked@test.com")
    assert resp.status_code == 403


def test_blocked_user_cannot_login_via_apple(client, db):
    apple_sub = "apple_sub_blocked"
    user = _make_social_user(db, "appleblocked@test.com", provider="apple",
                             provider_user_id=apple_sub)
    admin = _make_user(db, "appleadmin@test.com", is_system_admin=True)

    client.patch(_patch_url(user.id), json={"action": "block"},
                 headers=_auth(admin.id))

    resp = _apple_login(client, apple_sub, "appleblocked@test.com")
    assert resp.status_code == 403


def test_unblocked_user_can_login_via_google(client, db):
    sub = "google_sub_unblocked"
    user = _make_social_user(db, "gunblocked@test.com", provider="google",
                             provider_user_id=sub)
    admin = _make_user(db, "gadmin2@test.com", is_system_admin=True)

    client.patch(_patch_url(user.id), json={"action": "block"},
                 headers=_auth(admin.id))
    client.patch(_patch_url(user.id), json={"action": "unblock"},
                 headers=_auth(admin.id))

    resp = _google_login(client, sub, "gunblocked@test.com")
    assert resp.status_code == 200
    body = resp.json()
    assert "access_token" in body

    # New token from login must work on protected endpoints
    new_token = body["access_token"]
    resp2 = client.get("/me", headers={"Authorization": f"Bearer {new_token}"})
    assert resp2.status_code == 200
