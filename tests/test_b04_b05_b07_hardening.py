"""
Regression tests for B-04, B-05, and B-07 security findings.

B-04: POST /upload is rate-limited per authenticated user (20/minute).
      Rate check runs before expensive file processing.
B-05: POST /reviews/ is rate-limited per authenticated user (5/hour).
      Existing one-review-per-organization check is preserved.
B-07: All user-editable URL fields reject non-http(s) schemes (javascript:,
      data:, etc.).  Validation occurs at the Pydantic schema layer, so
      dangerous URLs never reach the database.
"""
import io
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from app.core.rate_limit import UPLOAD_RATE_LIMIT, REVIEW_RATE_LIMIT
from app.core.security import create_access_token
from app.models.organization import Organization
from app.models.organization_user import OrganizationUser
from app.models.review import Review
from app.models.user import User
from app.schemas.organization import OrganizationCreate, OrganizationUpdate
from app.schemas.organization_photo import OrganizationPhotoCreate
from app.schemas.review import ReviewCreate
from app.schemas.review_image import ReviewImageCreate


# ── Helpers ───────────────────────────────────────────────────────────────────

def _make_user(db, email="test@test.com", status="active"):
    u = User(email=email, name="Test", password_hash=None, status=status)
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _make_org(db, name="Test Org"):
    o = Organization(name=name, status="active", verified=True)
    db.add(o)
    db.commit()
    db.refresh(o)
    return o


def _make_owner(db, org_id, user_id):
    m = OrganizationUser(organization_id=org_id, user_id=user_id, role="owner")
    db.add(m)
    db.commit()


def _make_review_in_db(db, user_id, org_id):
    r = Review(user_id=user_id, organization_id=org_id, rating=4)
    db.add(r)
    db.commit()
    db.refresh(r)
    return r


def _auth(user_id: int) -> dict:
    return {"Authorization": f"Bearer {create_access_token({'user_id': user_id})}"}


def _make_jpeg() -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color=(100, 100, 100)).save(buf, format="JPEG")
    return buf.getvalue()


def _upload(client, user_id):
    with patch("app.api.upload.storage_service.upload_file", return_value="https://cdn.example.com/x.jpg"):
        return client.post(
            "/upload",
            files={"file": ("img.jpg", _make_jpeg(), "image/jpeg")},
            headers=_auth(user_id),
        )


# ── B-04: Upload rate limiting ────────────────────────────────────────────────

class TestUploadRateLimit:
    def test_uploads_within_limit_all_succeed(self, client, db):
        user = _make_user(db, "up_ok@test.com")
        for i in range(UPLOAD_RATE_LIMIT):
            resp = _upload(client, user.id)
            assert resp.status_code == 200, f"Request {i + 1} failed: {resp.status_code}"

    def test_upload_beyond_limit_returns_429(self, client, db):
        user = _make_user(db, "up_block@test.com")
        for _ in range(UPLOAD_RATE_LIMIT):
            _upload(client, user.id)
        resp = _upload(client, user.id)
        assert resp.status_code == 429

    def test_upload_rate_limit_includes_retry_after_header(self, client, db):
        user = _make_user(db, "up_ra@test.com")
        for _ in range(UPLOAD_RATE_LIMIT):
            _upload(client, user.id)
        resp = _upload(client, user.id)
        assert resp.status_code == 429
        assert "retry-after" in resp.headers
        assert int(resp.headers["retry-after"]) >= 1

    def test_upload_rate_limit_is_per_user(self, client, db):
        """Exhausting user A's upload quota must not block user B."""
        user_a = _make_user(db, "up_a@test.com")
        user_b = _make_user(db, "up_b@test.com")
        for _ in range(UPLOAD_RATE_LIMIT):
            _upload(client, user_a.id)
        resp = _upload(client, user_b.id)
        assert resp.status_code == 200


# ── B-05: Review rate limiting ────────────────────────────────────────────────

class TestReviewRateLimit:
    def _create_orgs(self, db, n):
        return [_make_org(db, f"Org {i}") for i in range(n)]

    def test_reviews_within_limit_all_succeed(self, client, db):
        user = _make_user(db, "rev_ok@test.com")
        orgs = self._create_orgs(db, REVIEW_RATE_LIMIT)
        for org in orgs:
            resp = client.post(
                "/reviews/",
                json={"organization_id": org.id, "rating": 4},
                headers=_auth(user.id),
            )
            assert resp.status_code == 200, f"Review for org {org.id} failed: {resp.status_code}"

    def test_review_beyond_limit_returns_429(self, client, db):
        user = _make_user(db, "rev_block@test.com")
        orgs = self._create_orgs(db, REVIEW_RATE_LIMIT + 1)
        for org in orgs[:REVIEW_RATE_LIMIT]:
            client.post(
                "/reviews/",
                json={"organization_id": org.id, "rating": 4},
                headers=_auth(user.id),
            )
        resp = client.post(
            "/reviews/",
            json={"organization_id": orgs[-1].id, "rating": 4},
            headers=_auth(user.id),
        )
        assert resp.status_code == 429

    def test_review_rate_limit_includes_retry_after_header(self, client, db):
        user = _make_user(db, "rev_ra@test.com")
        orgs = self._create_orgs(db, REVIEW_RATE_LIMIT + 1)
        for org in orgs[:REVIEW_RATE_LIMIT]:
            client.post(
                "/reviews/",
                json={"organization_id": org.id, "rating": 4},
                headers=_auth(user.id),
            )
        resp = client.post(
            "/reviews/",
            json={"organization_id": orgs[-1].id, "rating": 4},
            headers=_auth(user.id),
        )
        assert resp.status_code == 429
        assert "retry-after" in resp.headers
        assert int(resp.headers["retry-after"]) >= 1

    def test_review_rate_limit_is_per_user(self, client, db):
        """Exhausting user A's review quota must not block user B."""
        user_a = _make_user(db, "rev_a@test.com")
        user_b = _make_user(db, "rev_b@test.com")
        orgs = self._create_orgs(db, REVIEW_RATE_LIMIT + 1)
        for org in orgs[:REVIEW_RATE_LIMIT]:
            client.post(
                "/reviews/",
                json={"organization_id": org.id, "rating": 4},
                headers=_auth(user_a.id),
            )
        # User B reviews the last org — must succeed even though A is blocked.
        resp = client.post(
            "/reviews/",
            json={"organization_id": orgs[-1].id, "rating": 4},
            headers=_auth(user_b.id),
        )
        assert resp.status_code == 200

    def test_review_duplicate_org_still_returns_400_within_limit(self, client, db):
        """
        Within the rate limit, trying to review the same org twice must still
        return 400 (not 429).  The one-review-per-org constraint is preserved.
        """
        user = _make_user(db, "rev_dup@test.com")
        org = _make_org(db)
        client.post(
            "/reviews/",
            json={"organization_id": org.id, "rating": 4},
            headers=_auth(user.id),
        )
        resp = client.post(
            "/reviews/",
            json={"organization_id": org.id, "rating": 3},
            headers=_auth(user.id),
        )
        assert resp.status_code == 400


# ── B-07: URL validation — schema-level tests ─────────────────────────────────

class TestUrlValidation:
    # ── OrganizationCreate / OrganizationUpdate ────────────────────────────────

    def test_org_create_rejects_javascript_logo_url(self):
        with pytest.raises(ValidationError):
            OrganizationCreate(
                name="X", category_ids=[1],
                logo_url="javascript:alert(document.cookie)",
            )

    def test_org_create_rejects_data_uri_website(self):
        with pytest.raises(ValidationError):
            OrganizationCreate(
                name="X", category_ids=[1],
                website="data:text/html,<script>alert(1)</script>",
            )

    def test_org_create_accepts_https_url(self):
        # Must not raise — a plain https URL is valid.
        o = OrganizationCreate(
            name="X", category_ids=[1],
            logo_url="https://cdn.example.com/logo.png",
            website="https://example.com",
            instagram_url="https://instagram.com/example",
        )
        assert o.logo_url == "https://cdn.example.com/logo.png"

    def test_org_create_accepts_http_url(self):
        o = OrganizationCreate(
            name="X", category_ids=[1],
            website="http://example.com",
        )
        assert o.website == "http://example.com"

    def test_org_update_rejects_javascript_facebook_url(self):
        with pytest.raises(ValidationError):
            OrganizationUpdate(facebook_url="javascript:void(0)")

    def test_org_update_accepts_none(self):
        # None must always be accepted for optional URL fields.
        o = OrganizationUpdate(logo_url=None)
        assert o.logo_url is None

    # ── ReviewCreate ──────────────────────────────────────────────────────────

    def test_review_create_rejects_javascript_photo_url(self):
        with pytest.raises(ValidationError):
            ReviewCreate(
                organization_id=1, rating=5,
                photo_urls=["javascript:alert(1)"],
            )

    def test_review_create_rejects_data_uri_in_photo_list(self):
        with pytest.raises(ValidationError):
            ReviewCreate(
                organization_id=1, rating=5,
                photo_urls=["https://ok.com/img.jpg", "data:image/png;base64,abc"],
            )

    def test_review_create_accepts_https_photo_urls(self):
        r = ReviewCreate(
            organization_id=1, rating=5,
            photo_urls=["https://cdn.example.com/a.jpg", "https://cdn.example.com/b.jpg"],
        )
        assert len(r.photo_urls) == 2

    # ── ReviewImageCreate ─────────────────────────────────────────────────────

    def test_review_image_create_rejects_javascript_url(self):
        with pytest.raises(ValidationError):
            ReviewImageCreate(review_id=1, image_url="javascript:alert(1)")

    def test_review_image_create_accepts_https_url(self):
        img = ReviewImageCreate(review_id=1, image_url="https://cdn.example.com/img.jpg")
        assert img.image_url == "https://cdn.example.com/img.jpg"

    # ── OrganizationPhotoCreate ───────────────────────────────────────────────

    def test_org_photo_create_rejects_javascript_url(self):
        with pytest.raises(ValidationError):
            OrganizationPhotoCreate(photo_url="javascript:void(0)")

    def test_org_photo_create_rejects_data_uri(self):
        with pytest.raises(ValidationError):
            OrganizationPhotoCreate(photo_url="data:image/png;base64,iVBOR")

    def test_org_photo_create_accepts_https_url(self):
        p = OrganizationPhotoCreate(photo_url="https://cdn.example.com/photo.jpg")
        assert p.photo_url == "https://cdn.example.com/photo.jpg"


# ── B-07: URL validation — HTTP integration tests ────────────────────────────

class TestUrlValidationHttp:
    def test_patch_me_rejects_javascript_avatar_url(self, client, db):
        """PATCH /me with a javascript: avatar_url must return 422."""
        user = _make_user(db, "url_me@test.com")
        resp = client.patch(
            "/me",
            json={"avatar_url": "javascript:alert(document.cookie)"},
            headers=_auth(user.id),
        )
        assert resp.status_code == 422

    def test_patch_me_accepts_https_avatar_url(self, client, db):
        user = _make_user(db, "url_me2@test.com")
        resp = client.patch(
            "/me",
            json={"avatar_url": "https://cdn.example.com/avatar.jpg"},
            headers=_auth(user.id),
        )
        assert resp.status_code == 200
        assert resp.json()["avatar_url"] == "https://cdn.example.com/avatar.jpg"

    def test_add_org_photo_rejects_data_uri(self, client, db):
        """POST /organizations/{id}/photos with a data: URL must return 422."""
        user = _make_user(db, "url_photo@test.com")
        org = _make_org(db)
        _make_owner(db, org.id, user.id)
        resp = client.post(
            f"/organizations/{org.id}/photos",
            json={"photo_url": "data:text/html,<script>alert(1)</script>"},
            headers=_auth(user.id),
        )
        assert resp.status_code == 422

    def test_add_review_image_rejects_javascript_url(self, client, db):
        """POST /review-images/ with a javascript: URL must return 422."""
        user = _make_user(db, "url_ri@test.com")
        org = _make_org(db)
        review = _make_review_in_db(db, user.id, org.id)
        resp = client.post(
            "/review-images/",
            json={"review_id": review.id, "image_url": "javascript:void(0)"},
            headers=_auth(user.id),
        )
        assert resp.status_code == 422
