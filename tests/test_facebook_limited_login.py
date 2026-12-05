"""
Regression tests for Facebook Limited Login (OIDC JWT flow).

Covers:
- GET /auth/facebook-nonce: issuance, uniqueness, rate-limiting
- POST /auth/facebook-login: Classic backward compat, Limited routing, bad inputs
- POST /me/auth-providers/facebook: Limited and Classic link paths
- _validate_facebook_limited_token: RS256 sig, iss, aud, exp, nonce hash, replay,
  forged nonce, missing claims, algorithm confusion
- token_type validation (unknown values rejected)
- Multi-instance: DB-backed nonce is atomic; in-memory nonce store is gone
"""
import hashlib
import os
import time
import pytest

from base64 import urlsafe_b64encode
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import serialization

from jose import jwt as jose_jwt

from app.core.security import create_access_token
from app.models.user import User
from app.models.user_auth_provider import UserAuthProvider


# ── RSA key pair (module-level, shared across the test session) ────────────────

def _gen_rsa_private_key():
    return rsa.generate_private_key(
        public_exponent=65537,
        key_size=2048,
        backend=default_backend(),
    )


def _private_key_pem(key) -> bytes:
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    )


def _int_to_b64url(n: int) -> str:
    n_bytes = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return urlsafe_b64encode(n_bytes).rstrip(b"=").decode()


def _public_key_jwk(key, kid: str = "test-kid-1") -> dict:
    nums = key.public_key().public_numbers()
    return {
        "kty": "RSA",
        "kid": kid,
        "alg": "RS256",
        "use": "sig",
        "n": _int_to_b64url(nums.n),
        "e": _int_to_b64url(nums.e),
    }


_RSA_KEY = _gen_rsa_private_key()
_RSA_KID = "test-kid-1"
_RSA_PRIVATE_PEM = _private_key_pem(_RSA_KEY)
_FAKE_JWKS = {_RSA_KID: _public_key_jwk(_RSA_KEY, _RSA_KID)}

FAKE_APP_ID = "2321146662055221"


def _make_limited_token(
    sub: str = "fb_limited_user_123",
    name: str = "Test User",
    email: str = "test@example.com",
    raw_nonce: str = "test-raw-nonce",
    iss: str = "https://www.facebook.com",
    aud: str = FAKE_APP_ID,
    exp_offset: int = 3600,
    kid: str = _RSA_KID,
    private_pem: bytes = _RSA_PRIVATE_PEM,
    include_nonce_claim: bool = True,
) -> str:
    now = int(time.time())
    claims = {
        "sub": sub,
        "name": name,
        "email": email,
        "iss": iss,
        "aud": aud,
        "iat": now,
        "exp": now + exp_offset,
        "jti": "test-jti-123",
    }
    if include_nonce_claim:
        claims["nonce"] = hashlib.sha256(raw_nonce.encode()).hexdigest()
    return jose_jwt.encode(claims, private_pem, algorithm="RS256", headers={"kid": kid})


def _bearer(user_id: int) -> dict:
    return {"Authorization": f"Bearer {create_access_token({'user_id': user_id})}"}


# ── GET /auth/facebook-nonce ───────────────────────────────────────────────────

class TestGetFacebookNonce:
    def test_returns_nonce(self, client):
        resp = client.get("/auth/facebook-nonce")
        assert resp.status_code == 200
        body = resp.json()
        assert "nonce" in body
        nonce = body["nonce"]
        assert isinstance(nonce, str)
        # Must be hex-only (alphanumeric) so FB LoginConfiguration accepts it
        assert nonce.isalnum(), f"nonce contains non-alphanumeric chars: {nonce!r}"
        assert len(nonce) == 64  # token_hex(32) → 64 hex chars

    def test_returns_unique_nonces(self, client):
        r1 = client.get("/auth/facebook-nonce")
        r2 = client.get("/auth/facebook-nonce")
        assert r1.json()["nonce"] != r2.json()["nonce"]

    def test_nonce_persisted_in_db(self, client, db):
        from app.models.facebook_nonce import FacebookNonce
        resp = client.get("/auth/facebook-nonce")
        assert resp.status_code == 200
        nonce = resp.json()["nonce"]
        row = db.query(FacebookNonce).filter_by(nonce=nonce).first()
        assert row is not None

    def test_rate_limited(self, client):
        for i in range(10):
            resp = client.get("/auth/facebook-nonce", headers={"X-Real-IP": "rate-test-ip"})
            assert resp.status_code in (200, 429)
        # After 10 requests in a window, further requests must be 429
        resp = client.get("/auth/facebook-nonce", headers={"X-Real-IP": "rate-test-ip"})
        assert resp.status_code == 429


# ── POST /auth/facebook-login (Classic — backward compat) ─────────────────────

class TestFacebookClassicLoginBackwardCompat:
    def test_classic_login_still_works(self, client, db):
        fb_me = {"id": "classic_user_1", "name": "Classic User", "email": "classic@example.com"}
        with patch("app.api.auth._validate_facebook_token", return_value=fb_me), \
             patch.dict(os.environ, {"FACEBOOK_APP_ID": FAKE_APP_ID, "FACEBOOK_APP_SECRET": "secret"}):
            resp = client.post("/auth/facebook-login", json={"access_token": "some-classic-token"})
        assert resp.status_code == 200
        assert "access_token" in resp.json()

    def test_classic_login_missing_access_token_returns_400(self, client):
        resp = client.post("/auth/facebook-login", json={})
        assert resp.status_code == 400

    def test_classic_login_explicit_type(self, client, db):
        fb_me = {"id": "classic_user_2", "name": "Classic User 2", "email": "c2@example.com"}
        with patch("app.api.auth._validate_facebook_token", return_value=fb_me), \
             patch.dict(os.environ, {"FACEBOOK_APP_ID": FAKE_APP_ID, "FACEBOOK_APP_SECRET": "secret"}):
            resp = client.post(
                "/auth/facebook-login",
                json={"token_type": "classic", "access_token": "some-classic-token"},
            )
        assert resp.status_code == 200

    def test_unknown_token_type_returns_400(self, client):
        resp = client.post(
            "/auth/facebook-login",
            json={"token_type": "GARBAGE", "access_token": "tok"},
        )
        assert resp.status_code == 400


# ── POST /auth/facebook-login (Limited Login endpoint routing) ─────────────────

class TestFacebookLimitedLoginEndpoint:
    def test_limited_login_success_new_user(self, client, db):
        from app.api.auth import _issue_nonce
        raw_nonce = _issue_nonce(db)
        fb_data = {"id": "limited_sub_new", "name": "Limited New", "email": "lnew@example.com"}
        with patch("app.api.auth._validate_facebook_limited_token", return_value=fb_data):
            resp = client.post(
                "/auth/facebook-login",
                json={"token_type": "limited", "id_token": "fake-jwt", "nonce": raw_nonce},
            )
        assert resp.status_code == 200
        body = resp.json()
        assert "access_token" in body
        assert "refresh_token" in body

    def test_limited_login_existing_classic_user_same_fb_id(self, client, db):
        """A user who previously signed in via Classic is found by the same app-scoped FB user ID."""
        user = User(email="classic_existing@example.com", name="Classic Existing", status="active")
        db.add(user)
        db.flush()
        ap = UserAuthProvider(
            user_id=user.id,
            provider="facebook",
            provider_user_id="shared_fb_id_123",
            provider_email="classic_existing@example.com",
        )
        db.add(ap)
        db.commit()

        fb_data = {"id": "shared_fb_id_123", "name": "Classic Existing", "email": "classic_existing@example.com"}
        with patch("app.api.auth._validate_facebook_limited_token", return_value=fb_data):
            resp = client.post(
                "/auth/facebook-login",
                json={"token_type": "limited", "id_token": "fake-jwt", "nonce": "any"},
            )
        assert resp.status_code == 200
        from app.core.auth import SECRET_KEY, ALGORITHM
        payload = jose_jwt.decode(resp.json()["access_token"], SECRET_KEY, algorithms=[ALGORITHM])
        assert payload["user_id"] == user.id

    def test_limited_login_missing_id_token_returns_400(self, client):
        resp = client.post(
            "/auth/facebook-login",
            json={"token_type": "limited", "nonce": "some-nonce"},
        )
        assert resp.status_code == 400

    def test_limited_login_missing_nonce_returns_400(self, client):
        resp = client.post(
            "/auth/facebook-login",
            json={"token_type": "limited", "id_token": "fake-jwt"},
        )
        assert resp.status_code == 400

    def test_limited_login_inactive_account_returns_403(self, client, db):
        user = User(email="inactive_limited@example.com", name="Inactive", status="deleted")
        db.add(user)
        db.flush()
        ap = UserAuthProvider(
            user_id=user.id,
            provider="facebook",
            provider_user_id="inactive_fb_limited_id",
            provider_email="inactive_limited@example.com",
        )
        db.add(ap)
        db.commit()

        fb_data = {"id": "inactive_fb_limited_id", "name": "Inactive", "email": "inactive_limited@example.com"}
        with patch("app.api.auth._validate_facebook_limited_token", return_value=fb_data):
            resp = client.post(
                "/auth/facebook-login",
                json={"token_type": "limited", "id_token": "fake-jwt", "nonce": "any"},
            )
        assert resp.status_code == 403


# ── _validate_facebook_limited_token (cryptographic validation) ───────────────

class TestFacebookLimitedTokenValidation:
    """Full end-to-end validation using real RSA-signed tokens.  Uses db fixture."""

    def test_valid_token_accepted(self, db):
        from app.api.auth import _validate_facebook_limited_token, _issue_nonce
        raw_nonce = _issue_nonce(db)
        token = _make_limited_token(raw_nonce=raw_nonce)

        with patch("app.api.auth._get_facebook_jwks", return_value=_FAKE_JWKS), \
             patch.dict(os.environ, {"FACEBOOK_APP_ID": FAKE_APP_ID}):
            result = _validate_facebook_limited_token(token, raw_nonce, db=db)

        assert result["id"] == "fb_limited_user_123"
        assert result["email"] == "test@example.com"

    def test_invalid_signature_rejected(self, db):
        from fastapi import HTTPException
        from app.api.auth import _validate_facebook_limited_token, _issue_nonce

        other_key = _gen_rsa_private_key()
        raw_nonce = _issue_nonce(db)
        token = _make_limited_token(raw_nonce=raw_nonce, private_pem=_private_key_pem(other_key))

        with patch("app.api.auth._get_facebook_jwks", return_value=_FAKE_JWKS), \
             patch.dict(os.environ, {"FACEBOOK_APP_ID": FAKE_APP_ID}):
            with pytest.raises(HTTPException) as exc:
                _validate_facebook_limited_token(token, raw_nonce, db=db)
        assert exc.value.status_code == 401

    def test_wrong_audience_rejected(self, db):
        from fastapi import HTTPException
        from app.api.auth import _validate_facebook_limited_token, _issue_nonce
        raw_nonce = _issue_nonce(db)
        token = _make_limited_token(raw_nonce=raw_nonce, aud="wrong-app-id")

        with patch("app.api.auth._get_facebook_jwks", return_value=_FAKE_JWKS), \
             patch.dict(os.environ, {"FACEBOOK_APP_ID": FAKE_APP_ID}):
            with pytest.raises(HTTPException) as exc:
                _validate_facebook_limited_token(token, raw_nonce, db=db)
        assert exc.value.status_code == 401

    def test_wrong_issuer_rejected(self, db):
        from fastapi import HTTPException
        from app.api.auth import _validate_facebook_limited_token, _issue_nonce
        raw_nonce = _issue_nonce(db)
        token = _make_limited_token(raw_nonce=raw_nonce, iss="https://evil.example.com")

        with patch("app.api.auth._get_facebook_jwks", return_value=_FAKE_JWKS), \
             patch.dict(os.environ, {"FACEBOOK_APP_ID": FAKE_APP_ID}):
            with pytest.raises(HTTPException) as exc:
                _validate_facebook_limited_token(token, raw_nonce, db=db)
        assert exc.value.status_code == 401

    def test_expired_token_rejected(self, db):
        from fastapi import HTTPException
        from app.api.auth import _validate_facebook_limited_token, _issue_nonce
        raw_nonce = _issue_nonce(db)
        token = _make_limited_token(raw_nonce=raw_nonce, exp_offset=-3600)

        with patch("app.api.auth._get_facebook_jwks", return_value=_FAKE_JWKS), \
             patch.dict(os.environ, {"FACEBOOK_APP_ID": FAKE_APP_ID}):
            with pytest.raises(HTTPException) as exc:
                _validate_facebook_limited_token(token, raw_nonce, db=db)
        assert exc.value.status_code == 401

    def test_nonce_mismatch_rejected(self, db):
        """JWT contains sha256 of a different nonce than the one we issued."""
        from fastapi import HTTPException
        from app.api.auth import _validate_facebook_limited_token, _issue_nonce
        raw_nonce = _issue_nonce(db)
        # Token is signed with a different raw nonce embedded
        token = _make_limited_token(raw_nonce="completely-different-nonce-value-99")

        with patch("app.api.auth._get_facebook_jwks", return_value=_FAKE_JWKS), \
             patch.dict(os.environ, {"FACEBOOK_APP_ID": FAKE_APP_ID}):
            with pytest.raises(HTTPException) as exc:
                _validate_facebook_limited_token(token, raw_nonce, db=db)
        assert exc.value.status_code == 401

    def test_replay_attempt_rejected(self, db):
        """Using the same nonce twice must fail even with a valid token."""
        from fastapi import HTTPException
        from app.api.auth import _validate_facebook_limited_token, _issue_nonce

        raw_nonce = _issue_nonce(db)
        token = _make_limited_token(raw_nonce=raw_nonce)

        with patch("app.api.auth._get_facebook_jwks", return_value=_FAKE_JWKS), \
             patch.dict(os.environ, {"FACEBOOK_APP_ID": FAKE_APP_ID}):
            # First call succeeds and consumes the nonce from the DB
            result = _validate_facebook_limited_token(token, raw_nonce, db=db)
            assert result["id"] == "fb_limited_user_123"

            # Second call with same nonce is rejected (nonce no longer in DB)
            with pytest.raises(HTTPException) as exc:
                _validate_facebook_limited_token(token, raw_nonce, db=db)
            assert exc.value.status_code == 401

    def test_non_server_issued_nonce_rejected(self, db):
        """A nonce not inserted by _issue_nonce() is never in the DB → rejected."""
        from fastapi import HTTPException
        from app.api.auth import _validate_facebook_limited_token

        forged_nonce = "attackerforgedvalue12345678901234567890123456789012345678901234"
        token = _make_limited_token(raw_nonce=forged_nonce)

        with patch("app.api.auth._get_facebook_jwks", return_value=_FAKE_JWKS), \
             patch.dict(os.environ, {"FACEBOOK_APP_ID": FAKE_APP_ID}):
            with pytest.raises(HTTPException) as exc:
                _validate_facebook_limited_token(token, forged_nonce, db=db)
        assert exc.value.status_code == 401

    def test_missing_nonce_claim_rejected(self, db):
        from fastapi import HTTPException
        from app.api.auth import _validate_facebook_limited_token, _issue_nonce
        raw_nonce = _issue_nonce(db)
        token = _make_limited_token(raw_nonce=raw_nonce, include_nonce_claim=False)

        with patch("app.api.auth._get_facebook_jwks", return_value=_FAKE_JWKS), \
             patch.dict(os.environ, {"FACEBOOK_APP_ID": FAKE_APP_ID}):
            with pytest.raises(HTTPException) as exc:
                _validate_facebook_limited_token(token, raw_nonce, db=db)
        assert exc.value.status_code == 401

    def test_missing_sub_claim_rejected(self, db):
        from fastapi import HTTPException
        from app.api.auth import _validate_facebook_limited_token, _issue_nonce
        raw_nonce = _issue_nonce(db)
        # Build token without sub
        import time as _time
        now = int(_time.time())
        claims = {
            "name": "No Sub",
            "iss": "https://www.facebook.com",
            "aud": FAKE_APP_ID,
            "iat": now,
            "exp": now + 3600,
            "nonce": hashlib.sha256(raw_nonce.encode()).hexdigest(),
        }
        token = jose_jwt.encode(claims, _RSA_PRIVATE_PEM, algorithm="RS256", headers={"kid": _RSA_KID})

        with patch("app.api.auth._get_facebook_jwks", return_value=_FAKE_JWKS), \
             patch.dict(os.environ, {"FACEBOOK_APP_ID": FAKE_APP_ID}):
            with pytest.raises(HTTPException) as exc:
                _validate_facebook_limited_token(token, raw_nonce, db=db)
        assert exc.value.status_code == 401

    def test_missing_exp_claim_rejected(self, db):
        """jose silently accepts tokens where exp is absent; our explicit check must catch it."""
        from fastapi import HTTPException
        from app.api.auth import _validate_facebook_limited_token, _issue_nonce
        raw_nonce = _issue_nonce(db)
        import time as _time
        now = int(_time.time())
        claims = {
            "sub": "fb_user_no_exp",
            "name": "No Exp",
            "iss": "https://www.facebook.com",
            "aud": FAKE_APP_ID,
            "iat": now,
            # exp deliberately omitted
            "nonce": hashlib.sha256(raw_nonce.encode()).hexdigest(),
        }
        token = jose_jwt.encode(claims, _RSA_PRIVATE_PEM, algorithm="RS256", headers={"kid": _RSA_KID})

        with patch("app.api.auth._get_facebook_jwks", return_value=_FAKE_JWKS), \
             patch.dict(os.environ, {"FACEBOOK_APP_ID": FAKE_APP_ID}):
            with pytest.raises(HTTPException) as exc:
                _validate_facebook_limited_token(token, raw_nonce, db=db)
        assert exc.value.status_code == 401

    def test_missing_aud_claim_rejected(self, db):
        """jose silently accepts tokens where aud is absent; our explicit check must catch it."""
        from fastapi import HTTPException
        from app.api.auth import _validate_facebook_limited_token, _issue_nonce
        raw_nonce = _issue_nonce(db)
        import time as _time
        now = int(_time.time())
        claims = {
            "sub": "fb_user_no_aud",
            "name": "No Aud",
            "iss": "https://www.facebook.com",
            # aud deliberately omitted
            "iat": now,
            "exp": now + 3600,
            "nonce": hashlib.sha256(raw_nonce.encode()).hexdigest(),
        }
        token = jose_jwt.encode(claims, _RSA_PRIVATE_PEM, algorithm="RS256", headers={"kid": _RSA_KID})

        with patch("app.api.auth._get_facebook_jwks", return_value=_FAKE_JWKS), \
             patch.dict(os.environ, {"FACEBOOK_APP_ID": FAKE_APP_ID}):
            with pytest.raises(HTTPException) as exc:
                _validate_facebook_limited_token(token, raw_nonce, db=db)
        assert exc.value.status_code == 401

    def test_no_app_id_env_var_returns_500(self, db):
        from fastapi import HTTPException
        from app.api.auth import _validate_facebook_limited_token, _issue_nonce
        raw_nonce = _issue_nonce(db)
        token = _make_limited_token(raw_nonce=raw_nonce)

        env = {k: v for k, v in os.environ.items() if k != "FACEBOOK_APP_ID"}
        with patch.dict(os.environ, env, clear=True):
            with pytest.raises(HTTPException) as exc:
                _validate_facebook_limited_token(token, raw_nonce, db=db)
        assert exc.value.status_code == 500

    def test_non_rs256_algorithm_rejected(self, db):
        """Token claiming a non-RS256 algorithm is rejected before JWKS lookup."""
        import json
        from base64 import urlsafe_b64encode
        from fastapi import HTTPException
        from app.api.auth import _validate_facebook_limited_token, _issue_nonce

        raw_nonce = _issue_nonce(db)
        header = urlsafe_b64encode(json.dumps({"alg": "HS256", "kid": _RSA_KID}).encode()).decode().rstrip("=")
        payload_part = urlsafe_b64encode(b"{}").decode().rstrip("=")
        fake_token = f"{header}.{payload_part}.fakesig"

        with patch.dict(os.environ, {"FACEBOOK_APP_ID": FAKE_APP_ID}):
            with pytest.raises(HTTPException) as exc:
                _validate_facebook_limited_token(fake_token, raw_nonce, db=db)
        assert exc.value.status_code in (400, 401)

    def test_no_db_session_returns_500(self, db):
        """Calling _validate_facebook_limited_token without a db session raises 500."""
        from fastapi import HTTPException
        from app.api.auth import _validate_facebook_limited_token, _issue_nonce
        raw_nonce = _issue_nonce(db)
        token = _make_limited_token(raw_nonce=raw_nonce)

        with pytest.raises(HTTPException) as exc:
            _validate_facebook_limited_token(token, raw_nonce, db=None)
        assert exc.value.status_code == 500


# ── POST /me/auth-providers/facebook (Limited Login link) ────────────────────

class TestFacebookLimitedLinkProvider:
    def _make_user_and_bearer(self, db, email: str):
        user = User(email=email, name="Test User", status="active")
        db.add(user)
        db.commit()
        db.refresh(user)
        return user, _bearer(user.id)

    def test_limited_link_success(self, client, db):
        user, headers = self._make_user_and_bearer(db, "link_limited@example.com")
        fb_data = {"id": "limited_link_sub_1", "name": "Link User", "email": "link_limited@example.com"}
        with patch("app.api.auth._validate_facebook_limited_token", return_value=fb_data):
            resp = client.post(
                "/me/auth-providers/facebook",
                json={"token_type": "limited", "id_token": "fake-jwt", "nonce": "any"},
                headers=headers,
            )
        assert resp.status_code == 200
        assert resp.json()["status"] == "linked"

        ap = db.query(UserAuthProvider).filter_by(user_id=user.id, provider="facebook").first()
        assert ap is not None
        assert ap.provider_user_id == "limited_link_sub_1"

    def test_limited_link_missing_id_token_returns_400(self, client, db):
        user, headers = self._make_user_and_bearer(db, "link_limited2@example.com")
        resp = client.post(
            "/me/auth-providers/facebook",
            json={"token_type": "limited", "nonce": "some-nonce"},
            headers=headers,
        )
        assert resp.status_code == 400

    def test_unknown_token_type_returns_400(self, client, db):
        user, headers = self._make_user_and_bearer(db, "link_bad_type@example.com")
        resp = client.post(
            "/me/auth-providers/facebook",
            json={"token_type": "UNKNOWN", "id_token": "tok", "nonce": "n"},
            headers=headers,
        )
        assert resp.status_code == 400

    def test_limited_link_replay_fails(self, client, db):
        """Linking twice with the same nonce must fail (DB-backed single-use)."""
        user, headers = self._make_user_and_bearer(db, "link_replay@example.com")
        from app.api.auth import _issue_nonce
        raw_nonce = _issue_nonce(db)
        token = _make_limited_token(sub="replay_link_sub", raw_nonce=raw_nonce)

        with patch("app.api.auth._get_facebook_jwks", return_value=_FAKE_JWKS), \
             patch.dict(os.environ, {"FACEBOOK_APP_ID": FAKE_APP_ID}):
            resp1 = client.post(
                "/me/auth-providers/facebook",
                json={"token_type": "limited", "id_token": token, "nonce": raw_nonce},
                headers=headers,
            )
            assert resp1.status_code == 200

            # Same nonce second time — rejected; link endpoint returns 409 (already linked)
            # or 401 (nonce consumed) depending on order; both indicate rejection.
            resp2 = client.post(
                "/me/auth-providers/facebook",
                json={"token_type": "limited", "id_token": token, "nonce": raw_nonce},
                headers=headers,
            )
            assert resp2.status_code in (401, 409)

    def test_classic_link_still_works(self, client, db):
        user, headers = self._make_user_and_bearer(db, "link_classic@example.com")
        fb_data = {"id": "classic_link_id_1", "name": "Classic Link", "email": "link_classic@example.com"}
        with patch("app.api.auth._validate_facebook_token", return_value=fb_data):
            resp = client.post(
                "/me/auth-providers/facebook",
                json={"access_token": "some-classic-token"},
                headers=headers,
            )
        assert resp.status_code == 200

    def test_link_conflict_already_linked_to_other_account(self, client, db):
        user_a, headers_a = self._make_user_and_bearer(db, "conflict_a@example.com")
        user_b, headers_b = self._make_user_and_bearer(db, "conflict_b@example.com")

        ap = UserAuthProvider(
            user_id=user_a.id,
            provider="facebook",
            provider_user_id="conflict_fb_id",
            provider_email="conflict_a@example.com",
        )
        db.add(ap)
        db.commit()

        fb_data = {"id": "conflict_fb_id", "name": "Conflict", "email": "conflict_b@example.com"}
        with patch("app.api.auth._validate_facebook_limited_token", return_value=fb_data):
            resp = client.post(
                "/me/auth-providers/facebook",
                json={"token_type": "limited", "id_token": "fake-jwt", "nonce": "any"},
                headers=headers_b,
            )
        assert resp.status_code == 409

    def test_link_missing_access_token_returns_400(self, client, db):
        user, headers = self._make_user_and_bearer(db, "missing_at@example.com")
        resp = client.post(
            "/me/auth-providers/facebook",
            json={},
            headers=headers,
        )
        assert resp.status_code == 400
