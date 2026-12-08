"""
Regression tests for the December 2026 security hardening (Sessions 1–3):

  B-01: IP extraction uses TRUST_PROXY_DEPTH (integer env var) rather than an
        IP-allowlist.  depth=0 always uses the socket IP; depth>=1 trusts
        X-Real-IP, relying on Railway's public ingress to overwrite the header.
  B-02: Rate limits are DB-backed and work across Railway instances.
        Expired buckets are cleaned up without an external scheduler.
  B-03: POST /messages/ now enforces a per-user rate limit.
"""
from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest

from app.api.auth import _LOGIN_RATE_LIMIT
from app.core.rate_limit import MESSAGE_RATE_LIMIT
from app.core.security import create_access_token
from app.models.conversation import Conversation
from app.models.organization import Organization
from app.models.organization_user import OrganizationUser
from app.models.user import User


# ── Shared helpers ─────────────────────────────────────────────────────────────

def _make_user(db, email, name="User"):
    u = User(email=email, name=name, password_hash=None, status="active")
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _make_org(db, owner):
    org = Organization(name="Test Org", status="active", verified=True)
    db.add(org)
    db.flush()
    db.add(OrganizationUser(organization_id=org.id, user_id=owner.id, role="owner"))
    db.commit()
    db.refresh(org)
    return org


def _make_conversation(db, user, org):
    conv = Conversation(user_id=user.id, organization_id=org.id)
    db.add(conv)
    db.commit()
    db.refresh(conv)
    return conv


def _auth(user):
    token = create_access_token({"user_id": user.id})
    return {"Authorization": f"Bearer {token}"}


# ── B-01: TRUST_PROXY_DEPTH client-IP extraction ──────────────────────────────

def test_get_client_ip_depth_zero_ignores_x_real_ip(monkeypatch):
    """
    When TRUST_PROXY_DEPTH=0 (no trusted proxy), X-Real-IP is unconditionally
    ignored.  The rate-limit key is always the socket-level peer address, so a
    client cannot forge a fresh bucket by sending a crafted header.
    """
    import app.api.auth as _auth_mod

    monkeypatch.setattr(_auth_mod, "_TRUST_PROXY_DEPTH", 0)

    req = Mock()
    req.client.host = "192.168.1.5"
    req.headers = {"X-Real-IP": "203.0.113.1"}

    assert _auth_mod._get_client_ip(req) == "192.168.1.5"


def test_get_client_ip_depth_one_uses_x_real_ip(monkeypatch):
    """
    When TRUST_PROXY_DEPTH=1 (standard Railway deployment), X-Real-IP is used
    as the rate-limit key.  Railway's public ingress overwrites this header
    with the actual client IP before the request reaches the app container.
    """
    import app.api.auth as _auth_mod

    monkeypatch.setattr(_auth_mod, "_TRUST_PROXY_DEPTH", 1)

    req = Mock()
    req.client.host = "10.0.0.5"
    req.headers = {"X-Real-IP": "203.0.113.1"}

    assert _auth_mod._get_client_ip(req) == "203.0.113.1"


def test_get_client_ip_depth_one_falls_back_to_xff(monkeypatch):
    """
    When TRUST_PROXY_DEPTH=1 and X-Real-IP is absent, the entry added by the
    one trusted proxy is taken from X-Forwarded-For (index len-1).
    """
    import app.api.auth as _auth_mod

    monkeypatch.setattr(_auth_mod, "_TRUST_PROXY_DEPTH", 1)

    req = Mock()
    req.client.host = "10.0.0.5"
    req.headers = {"X-Forwarded-For": "203.0.113.1"}

    assert _auth_mod._get_client_ip(req) == "203.0.113.1"


# ── B-01: Spoofed forwarded headers with TRUST_PROXY_DEPTH ───────────────────

class TestSpoofedProxyHeaders:
    """
    With TRUST_PROXY_DEPTH=0, forwarded headers are ignored — clients cannot
    spoof their IP.  With TRUST_PROXY_DEPTH=1 (conftest default, mirroring
    Railway), X-Real-IP is trusted because Railway's edge overwrites any
    client-supplied value at the public ingress before the request reaches
    the app container.
    """

    def test_spoofed_xrealip_all_count_against_real_connection_ip(
        self, client, monkeypatch
    ):
        """
        When TRUST_PROXY_DEPTH=0 (no proxy trusted), every request carrying a
        different X-Real-IP still accumulates against the real socket-level IP.
        After _LOGIN_RATE_LIMIT such requests the connection is blocked even
        though each carried a unique claimed IP.
        """
        import app.api.auth as _auth_mod

        # Simulate no proxy trust: forwarded headers are ignored.
        monkeypatch.setattr(_auth_mod, "_TRUST_PROXY_DEPTH", 0)

        # Send _LOGIN_RATE_LIMIT requests, each claiming a different client IP.
        for i in range(_LOGIN_RATE_LIMIT):
            client.post(
                "/auth/google-login",
                json={"id_token": "fake"},
                headers={"X-Real-IP": f"203.0.113.{i}"},
            )

        # Next request from the same socket IP must be 429.
        resp = client.post(
            "/auth/google-login",
            json={"id_token": "fake"},
            headers={"X-Real-IP": "9.9.9.9"},
        )
        assert resp.status_code == 429, (
            "Rate limit should fire against the real socket IP, "
            "not the spoofed X-Real-IP value."
        )

    def test_trusted_proxy_xrealip_is_honoured(self, client):
        """
        When TRUST_PROXY_DEPTH=1 (conftest default), X-Real-IP is used as the
        rate-limit key.  Exhausting one IP's quota must trigger 429 on the next
        request carrying the same X-Real-IP value.
        """
        spoofed_ip = "203.0.113.42"
        for _ in range(_LOGIN_RATE_LIMIT):
            client.post(
                "/auth/google-login",
                json={"id_token": "fake"},
                headers={"X-Real-IP": spoofed_ip},
            )
        resp = client.post(
            "/auth/google-login",
            json={"id_token": "fake"},
            headers={"X-Real-IP": spoofed_ip},
        )
        assert resp.status_code == 429

    def test_trusted_proxy_different_ips_are_independent(self, client):
        """
        Exhausting one IP's quota (with TRUST_PROXY_DEPTH=1) must not affect
        a different IP; each client gets its own rate-limit bucket.
        """
        ip_a = "203.0.113.10"
        ip_b = "203.0.113.20"
        for _ in range(_LOGIN_RATE_LIMIT):
            client.post(
                "/auth/google-login",
                json={"id_token": "fake"},
                headers={"X-Real-IP": ip_a},
            )
        resp = client.post(
            "/auth/google-login",
            json={"id_token": "fake"},
            headers={"X-Real-IP": ip_b},
        )
        assert resp.status_code != 429


# ── B-02: DB-backed rate limit — window expiry and cleanup ────────────────────

def test_rate_limit_window_expires_allows_fresh_requests(db):
    """
    After the rate-limit window expires, the same key must accept requests
    again.  Simulated by directly back-dating the bucket's window_start.
    """
    from fastapi import HTTPException as _HTTPException
    from app.core.rate_limit import db_check_rate_limit
    from app.models.rate_limit_bucket import RateLimitBucket

    key = "test:expiry_window"
    limit = 3
    window = timedelta(minutes=1)

    # Exhaust the limit.
    for _ in range(limit):
        db_check_rate_limit(db, key, limit, window)

    # Next call must be 429.
    with pytest.raises(_HTTPException) as exc:
        db_check_rate_limit(db, key, limit, window)
    assert exc.value.status_code == 429

    # Back-date the bucket so its window is fully expired.
    row = db.query(RateLimitBucket).filter(RateLimitBucket.key == key).first()
    row.window_start = datetime.utcnow() - timedelta(minutes=5)
    db.commit()

    # Rate limit must reset and allow fresh requests.
    db_check_rate_limit(db, key, limit, window)  # must NOT raise


def test_cleanup_removes_expired_buckets(db):
    """
    _cleanup_expired_buckets() must delete rows whose window_start is older
    than _CLEANUP_OLDER_THAN and leave fresh rows untouched.
    """
    from app.core.rate_limit import _cleanup_expired_buckets, _CLEANUP_OLDER_THAN
    from app.models.rate_limit_bucket import RateLimitBucket

    expired_key = "expired:1.2.3.4"
    fresh_key = "fresh:1.2.3.5"

    db.add(RateLimitBucket(
        key=expired_key,
        window_start=datetime.utcnow() - _CLEANUP_OLDER_THAN - timedelta(seconds=1),
        hits=5,
    ))
    db.add(RateLimitBucket(
        key=fresh_key,
        window_start=datetime.utcnow(),
        hits=1,
    ))
    db.commit()

    _cleanup_expired_buckets(db)

    assert db.query(RateLimitBucket).filter_by(key=expired_key).first() is None
    assert db.query(RateLimitBucket).filter_by(key=fresh_key).first() is not None


def test_cleanup_leaves_active_window_rows(db):
    """
    Buckets that are within their window (window_start < 1 hour ago) must
    not be touched by cleanup.
    """
    from app.core.rate_limit import _cleanup_expired_buckets
    from app.models.rate_limit_bucket import RateLimitBucket

    # 30-minute-old row: within the 1-hour cleanup cutoff
    active_key = "active:5.6.7.8"
    db.add(RateLimitBucket(
        key=active_key,
        window_start=datetime.utcnow() - timedelta(minutes=30),
        hits=3,
    ))
    db.commit()

    _cleanup_expired_buckets(db)

    assert db.query(RateLimitBucket).filter_by(key=active_key).first() is not None


# ── B-03: POST /messages/ per-user rate limiting ──────────────────────────────

class TestMessageRateLimit:
    @pytest.fixture
    def actors(self, db):
        user = _make_user(db, "u@test.com")
        owner = _make_user(db, "owner@test.com", "Owner")
        org = _make_org(db, owner)
        conv = _make_conversation(db, user, org)
        return user, conv

    def test_messages_within_limit_all_succeed(self, client, actors):
        user, conv = actors
        for _ in range(MESSAGE_RATE_LIMIT):
            resp = client.post(
                "/messages/",
                json={"conversation_id": conv.id, "message_text": "hi"},
                headers=_auth(user),
            )
            assert resp.status_code == 200, f"Unexpected {resp.status_code}"

    def test_message_beyond_limit_returns_429(self, client, actors):
        user, conv = actors
        for _ in range(MESSAGE_RATE_LIMIT):
            client.post(
                "/messages/",
                json={"conversation_id": conv.id, "message_text": "hi"},
                headers=_auth(user),
            )
        resp = client.post(
            "/messages/",
            json={"conversation_id": conv.id, "message_text": "one too many"},
            headers=_auth(user),
        )
        assert resp.status_code == 429

    def test_message_rate_limit_includes_retry_after_header(self, client, actors):
        user, conv = actors
        for _ in range(MESSAGE_RATE_LIMIT):
            client.post(
                "/messages/",
                json={"conversation_id": conv.id, "message_text": "hi"},
                headers=_auth(user),
            )
        resp = client.post(
            "/messages/",
            json={"conversation_id": conv.id, "message_text": "over"},
            headers=_auth(user),
        )
        assert resp.status_code == 429
        assert "retry-after" in resp.headers
        assert int(resp.headers["retry-after"]) >= 1

    def test_message_rate_limit_is_per_user(self, client, db):
        """Exhausting user A's quota must not block user B."""
        owner = _make_user(db, "orgowner@test.com", "Owner")
        user_a = _make_user(db, "a@test.com", "A")
        user_b = _make_user(db, "b@test.com", "B")
        org = _make_org(db, owner)
        conv_a = _make_conversation(db, user_a, org)
        conv_b = _make_conversation(db, user_b, org)

        for _ in range(MESSAGE_RATE_LIMIT):
            client.post(
                "/messages/",
                json={"conversation_id": conv_a.id, "message_text": "hi"},
                headers=_auth(user_a),
            )

        resp = client.post(
            "/messages/",
            json={"conversation_id": conv_b.id, "message_text": "hi"},
            headers=_auth(user_b),
        )
        assert resp.status_code == 200

    def test_sequential_requests_do_not_exceed_limit(self, client, actors):
        """
        Sending more than MESSAGE_RATE_LIMIT requests in sequence must result
        in exactly MESSAGE_RATE_LIMIT successes — no over-run from race
        conditions when requests are sequential.
        """
        user, conv = actors
        successes = 0
        for _ in range(MESSAGE_RATE_LIMIT + 10):
            resp = client.post(
                "/messages/",
                json={"conversation_id": conv.id, "message_text": "hi"},
                headers=_auth(user),
            )
            if resp.status_code == 200:
                successes += 1
        assert successes == MESSAGE_RATE_LIMIT

    def test_unauthenticated_message_post_returns_401(self, client, actors):
        """Unauthenticated requests must be rejected before hitting the rate limiter."""
        _, conv = actors
        resp = client.post(
            "/messages/",
            json={"conversation_id": conv.id, "message_text": "no auth"},
        )
        assert resp.status_code == 401

    def test_rate_limit_not_consumed_on_failed_auth(self, client, actors):
        """
        Failed authentication (401) must not consume the user's rate-limit
        quota: get_current_user raises before db_check_rate_limit is reached,
        so the counter stays at zero.  All MESSAGE_RATE_LIMIT subsequent
        authenticated requests must succeed.
        """
        user, conv = actors
        # Unauthenticated — does NOT touch the rate limit counter.
        for _ in range(5):
            client.post(
                "/messages/",
                json={"conversation_id": conv.id, "message_text": "unauth"},
            )
        # Full quota must still be available.
        for _ in range(MESSAGE_RATE_LIMIT):
            resp = client.post(
                "/messages/",
                json={"conversation_id": conv.id, "message_text": "auth"},
                headers=_auth(user),
            )
            assert resp.status_code == 200

    def test_rate_limit_survives_subsequent_rollback(self, db, actors):
        """
        db_check_rate_limit commits its own transaction before returning.
        A subsequent db.rollback() (simulating a failed business operation)
        must NOT roll back the rate-limit counter — it is already committed.
        """
        from app.core.rate_limit import db_check_rate_limit
        from app.models.rate_limit_bucket import RateLimitBucket

        user, _ = actors
        key = f"msg:user:{user.id}"
        window = timedelta(minutes=1)

        db_check_rate_limit(db, key, limit=5, window=window)

        # Simulate a business operation failing and rolling back the transaction.
        db.rollback()

        # The committed counter must still be there.
        row = db.query(RateLimitBucket).filter_by(key=key).first()
        assert row is not None, "Rate-limit row was lost after rollback"
        assert row.hits == 1, (
            f"Expected hits=1 after one committed check, got {row.hits}. "
            "The rate-limit commit was incorrectly rolled back."
        )

    def test_message_window_resets_after_expiry(self, client, db, actors):
        """
        After the rate-limit window expires, the same user must be able to
        send messages again.  Simulated by back-dating the bucket.
        """
        from app.models.rate_limit_bucket import RateLimitBucket

        user, conv = actors
        headers = _auth(user)

        # Exhaust the limit.
        for _ in range(MESSAGE_RATE_LIMIT):
            client.post(
                "/messages/",
                json={"conversation_id": conv.id, "message_text": "hi"},
                headers=headers,
            )
        assert client.post(
            "/messages/",
            json={"conversation_id": conv.id, "message_text": "over"},
            headers=headers,
        ).status_code == 429

        # Expire the bucket.
        bucket_key = f"msg:user:{user.id}"
        row = db.query(RateLimitBucket).filter_by(key=bucket_key).first()
        assert row is not None
        row.window_start = datetime.utcnow() - timedelta(minutes=5)
        db.commit()

        # Should be allowed again.
        resp = client.post(
            "/messages/",
            json={"conversation_id": conv.id, "message_text": "fresh start"},
            headers=headers,
        )
        assert resp.status_code == 200
