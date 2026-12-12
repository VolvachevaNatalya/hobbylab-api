"""Tests for GET /admin/reviews and DELETE /admin/reviews/{review_id}."""
from app.core.security import create_access_token
from app.models.organization import Organization
from app.models.review import Review
from app.models.review_image import ReviewImage
from app.models.user import User

_EXPECTED_ITEM_FIELDS = {
    "id", "user_id", "user_name", "user_email",
    "organization_id", "organization_name",
    "rating", "comment", "status", "created_at", "images",
}


# ── Helpers ───────────────────────────────────────────────────────────────────

def _make_user(db, email, is_system_admin=False, name="Test User"):
    u = User(email=email, name=name, password_hash=None, is_system_admin=is_system_admin)
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _make_org(db, name="Test Org"):
    o = Organization(name=name, status="active")
    db.add(o)
    db.commit()
    db.refresh(o)
    return o


def _make_review(db, user_id, org_id, rating=5, comment="Great!", status="active"):
    r = Review(user_id=user_id, organization_id=org_id,
               rating=rating, comment=comment, status=status)
    db.add(r)
    db.commit()
    db.refresh(r)
    return r


def _make_image(db, review_id, url="https://static.hobbylab.co.il/img.jpg"):
    img = ReviewImage(review_id=review_id, image_url=url)
    db.add(img)
    db.commit()
    db.refresh(img)
    return img


def _auth(user_id):
    token = create_access_token({"user_id": user_id})
    return {"Authorization": f"Bearer {token}"}


# ══════════════════════════════════════════════════════════════════════════════
# GET /admin/reviews — access control
# ══════════════════════════════════════════════════════════════════════════════

def test_admin_reviews_200_for_system_admin(client, db):
    admin = _make_user(db, "ar_adm@x.com", is_system_admin=True)
    resp = client.get("/admin/reviews", headers=_auth(admin.id))
    assert resp.status_code == 200


def test_admin_reviews_403_for_normal_user(client, db):
    user = _make_user(db, "ar_usr@x.com")
    resp = client.get("/admin/reviews", headers=_auth(user.id))
    assert resp.status_code == 403


def test_admin_reviews_401_for_unauthenticated(client):
    resp = client.get("/admin/reviews")
    assert resp.status_code == 401


# ══════════════════════════════════════════════════════════════════════════════
# GET /admin/reviews — response shape
# ══════════════════════════════════════════════════════════════════════════════

def test_admin_reviews_envelope_fields(client, db):
    admin = _make_user(db, "ar_env@x.com", is_system_admin=True)
    resp = client.get("/admin/reviews", headers=_auth(admin.id))
    assert resp.status_code == 200
    assert set(resp.json().keys()) == {"items", "total", "limit", "offset"}


def test_admin_reviews_empty_when_no_reviews(client, db):
    admin = _make_user(db, "ar_empty@x.com", is_system_admin=True)
    resp = client.get("/admin/reviews", headers=_auth(admin.id))
    data = resp.json()
    assert data["items"] == []
    assert data["total"] == 0


def test_admin_reviews_item_fields_exact(client, db):
    admin = _make_user(db, "ar_fld_adm@x.com", is_system_admin=True)
    author = _make_user(db, "ar_fld_auth@x.com", name="Author Name")
    org = _make_org(db)
    _make_review(db, author.id, org.id)
    resp = client.get("/admin/reviews", headers=_auth(admin.id))
    items = resp.json()["items"]
    assert len(items) == 1
    assert set(items[0].keys()) == _EXPECTED_ITEM_FIELDS


def test_admin_reviews_author_info_populated(client, db):
    admin = _make_user(db, "ar_auth_adm@x.com", is_system_admin=True)
    author = _make_user(db, "ar_author@x.com", name="Jane Doe")
    org = _make_org(db)
    _make_review(db, author.id, org.id)
    resp = client.get("/admin/reviews", headers=_auth(admin.id))
    item = resp.json()["items"][0]
    assert item["user_id"] == author.id
    assert item["user_name"] == "Jane Doe"
    assert item["user_email"] == "ar_author@x.com"


def test_admin_reviews_org_info_populated(client, db):
    admin = _make_user(db, "ar_org_adm@x.com", is_system_admin=True)
    author = _make_user(db, "ar_org_auth@x.com")
    org = _make_org(db, name="My Studio")
    _make_review(db, author.id, org.id)
    resp = client.get("/admin/reviews", headers=_auth(admin.id))
    item = resp.json()["items"][0]
    assert item["organization_id"] == org.id
    assert item["organization_name"] == "My Studio"


def test_admin_reviews_images_included(client, db):
    admin = _make_user(db, "ar_img_adm@x.com", is_system_admin=True)
    author = _make_user(db, "ar_img_auth@x.com")
    org = _make_org(db)
    review = _make_review(db, author.id, org.id)
    _make_image(db, review.id, url="https://static.hobbylab.co.il/a.jpg")
    _make_image(db, review.id, url="https://static.hobbylab.co.il/b.jpg")
    resp = client.get("/admin/reviews", headers=_auth(admin.id))
    item = next(i for i in resp.json()["items"] if i["id"] == review.id)
    assert len(item["images"]) == 2
    assert "https://static.hobbylab.co.il/a.jpg" in item["images"]
    assert "https://static.hobbylab.co.il/b.jpg" in item["images"]


def test_admin_reviews_no_images_returns_empty_list(client, db):
    admin = _make_user(db, "ar_noimg_adm@x.com", is_system_admin=True)
    author = _make_user(db, "ar_noimg_auth@x.com")
    org = _make_org(db)
    _make_review(db, author.id, org.id)
    resp = client.get("/admin/reviews", headers=_auth(admin.id))
    assert resp.json()["items"][0]["images"] == []


def test_admin_reviews_shows_all_statuses(client, db):
    """Admin list must include reviews in any status, not just 'active'."""
    admin = _make_user(db, "ar_st_adm@x.com", is_system_admin=True)
    author = _make_user(db, "ar_st_auth@x.com")
    org = _make_org(db)
    _make_review(db, author.id, org.id, status="active")
    # Create a second org so the user can write another review
    org2 = _make_org(db, name="Org 2")
    _make_review(db, author.id, org2.id, status="pending")
    resp = client.get("/admin/reviews", headers=_auth(admin.id))
    statuses = {i["status"] for i in resp.json()["items"]}
    assert "active" in statuses
    assert "pending" in statuses


def test_admin_reviews_total_counts_all_statuses(client, db):
    admin = _make_user(db, "ar_tot_adm@x.com", is_system_admin=True)
    author = _make_user(db, "ar_tot_auth@x.com")
    org = _make_org(db)
    org2 = _make_org(db, name="Org B")
    _make_review(db, author.id, org.id, status="active")
    _make_review(db, author.id, org2.id, status="pending")
    data = client.get("/admin/reviews", headers=_auth(admin.id)).json()
    assert data["total"] == 2


# ══════════════════════════════════════════════════════════════════════════════
# GET /admin/reviews — pagination
# ══════════════════════════════════════════════════════════════════════════════

def test_admin_reviews_default_pagination(client, db):
    admin = _make_user(db, "ar_pg_adm@x.com", is_system_admin=True)
    data = client.get("/admin/reviews", headers=_auth(admin.id)).json()
    assert data["limit"] == 50
    assert data["offset"] == 0


def test_admin_reviews_limit_offset(client, db):
    admin = _make_user(db, "ar_lo_adm@x.com", is_system_admin=True)
    author = _make_user(db, "ar_lo_auth@x.com")
    orgs = [_make_org(db, name=f"Org{i}") for i in range(6)]
    for org in orgs:
        _make_review(db, author.id, org.id)

    p1 = client.get("/admin/reviews", params={"limit": 3, "offset": 0},
                    headers=_auth(admin.id)).json()
    p2 = client.get("/admin/reviews", params={"limit": 3, "offset": 3},
                    headers=_auth(admin.id)).json()

    ids_p1 = {i["id"] for i in p1["items"]}
    ids_p2 = {i["id"] for i in p2["items"]}
    assert len(ids_p1) == 3
    assert len(ids_p2) == 3
    assert ids_p1.isdisjoint(ids_p2)
    assert p1["total"] == p2["total"] == 6
    assert p1["limit"] == p2["limit"] == 3
    assert p2["offset"] == 3


def test_admin_reviews_limit_above_100_returns_422(client, db):
    admin = _make_user(db, "ar_cap_adm@x.com", is_system_admin=True)
    resp = client.get("/admin/reviews", params={"limit": 101},
                      headers=_auth(admin.id))
    assert resp.status_code == 422


def test_admin_reviews_newest_first(client, db):
    admin = _make_user(db, "ar_ord_adm@x.com", is_system_admin=True)
    author = _make_user(db, "ar_ord_auth@x.com")
    orgs = [_make_org(db, name=f"OrdOrg{i}") for i in range(3)]
    r1 = _make_review(db, author.id, orgs[0].id)
    r2 = _make_review(db, author.id, orgs[1].id)
    r3 = _make_review(db, author.id, orgs[2].id)
    items = client.get("/admin/reviews", headers=_auth(admin.id)).json()["items"]
    ids = [i["id"] for i in items]
    assert ids.index(r3.id) < ids.index(r2.id) < ids.index(r1.id)


# ══════════════════════════════════════════════════════════════════════════════
# DELETE /admin/reviews/{review_id} — access control
# ══════════════════════════════════════════════════════════════════════════════

def test_admin_delete_review_200_for_system_admin(client, db):
    admin = _make_user(db, "del_adm@x.com", is_system_admin=True)
    author = _make_user(db, "del_auth@x.com")
    org = _make_org(db)
    review = _make_review(db, author.id, org.id)
    resp = client.delete(f"/admin/reviews/{review.id}", headers=_auth(admin.id))
    assert resp.status_code == 200


def test_admin_delete_review_403_for_normal_user(client, db):
    user = _make_user(db, "del_usr@x.com")
    author = _make_user(db, "del_auth2@x.com")
    org = _make_org(db)
    review = _make_review(db, author.id, org.id)
    resp = client.delete(f"/admin/reviews/{review.id}", headers=_auth(user.id))
    assert resp.status_code == 403


def test_admin_delete_review_401_for_unauthenticated(client, db):
    author = _make_user(db, "del_anon@x.com")
    org = _make_org(db)
    review = _make_review(db, author.id, org.id)
    resp = client.delete(f"/admin/reviews/{review.id}")
    assert resp.status_code == 401


def test_admin_delete_review_404_for_missing_review(client, db):
    admin = _make_user(db, "del_404@x.com", is_system_admin=True)
    resp = client.delete("/admin/reviews/999999", headers=_auth(admin.id))
    assert resp.status_code == 404


# ══════════════════════════════════════════════════════════════════════════════
# DELETE /admin/reviews/{review_id} — behaviour
# ══════════════════════════════════════════════════════════════════════════════

def test_admin_delete_review_response_message(client, db):
    admin = _make_user(db, "del_msg@x.com", is_system_admin=True)
    author = _make_user(db, "del_msg_auth@x.com")
    org = _make_org(db)
    review = _make_review(db, author.id, org.id)
    resp = client.delete(f"/admin/reviews/{review.id}", headers=_auth(admin.id))
    assert "message" in resp.json()


def test_admin_delete_review_removes_row(client, db):
    admin = _make_user(db, "del_row@x.com", is_system_admin=True)
    author = _make_user(db, "del_row_auth@x.com")
    org = _make_org(db)
    review = _make_review(db, author.id, org.id)
    review_id = review.id
    client.delete(f"/admin/reviews/{review_id}", headers=_auth(admin.id))
    assert db.query(Review).filter(Review.id == review_id).first() is None


def test_admin_delete_review_removes_review_images(client, db):
    """Deleting a review must also remove its ReviewImage records."""
    admin = _make_user(db, "del_img@x.com", is_system_admin=True)
    author = _make_user(db, "del_img_auth@x.com")
    org = _make_org(db)
    review = _make_review(db, author.id, org.id)
    _make_image(db, review.id, url="https://static.hobbylab.co.il/x.jpg")
    _make_image(db, review.id, url="https://static.hobbylab.co.il/y.jpg")
    review_id = review.id

    resp = client.delete(f"/admin/reviews/{review_id}", headers=_auth(admin.id))
    assert resp.status_code == 200

    remaining = db.query(ReviewImage).filter(ReviewImage.review_id == review_id).count()
    assert remaining == 0


def test_admin_delete_review_does_not_delete_user_account(client, db):
    """Deleting a review must never delete the author's User account."""
    admin = _make_user(db, "del_usr_adm@x.com", is_system_admin=True)
    author = _make_user(db, "del_usr_keep@x.com", name="Keep Me")
    org = _make_org(db)
    review = _make_review(db, author.id, org.id)

    client.delete(f"/admin/reviews/{review.id}", headers=_auth(admin.id))

    still_exists = db.query(User).filter(User.id == author.id).first()
    assert still_exists is not None
    assert still_exists.email == "del_usr_keep@x.com"


def test_admin_delete_review_does_not_delete_organization(client, db):
    """Deleting a review must not remove the organization."""
    admin = _make_user(db, "del_org_adm@x.com", is_system_admin=True)
    author = _make_user(db, "del_org_auth@x.com")
    org = _make_org(db, name="StillHere")

    review = _make_review(db, author.id, org.id)
    client.delete(f"/admin/reviews/{review.id}", headers=_auth(admin.id))

    still_exists = db.query(Organization).filter(Organization.id == org.id).first()
    assert still_exists is not None


def test_admin_delete_review_idempotent_404_on_second_call(client, db):
    """Deleting an already-deleted review must return 404."""
    admin = _make_user(db, "del_idem@x.com", is_system_admin=True)
    author = _make_user(db, "del_idem_auth@x.com")
    org = _make_org(db)
    review = _make_review(db, author.id, org.id)

    client.delete(f"/admin/reviews/{review.id}", headers=_auth(admin.id))
    resp2 = client.delete(f"/admin/reviews/{review.id}", headers=_auth(admin.id))
    assert resp2.status_code == 404


def test_admin_delete_review_without_membership_succeeds(client, db):
    """Admin does not need to be an org member to delete a review."""
    admin = _make_user(db, "del_nonmem@x.com", is_system_admin=True)
    author = _make_user(db, "del_nonmem_auth@x.com")
    org = _make_org(db)
    review = _make_review(db, author.id, org.id)
    # admin is NOT a member of org
    resp = client.delete(f"/admin/reviews/{review.id}", headers=_auth(admin.id))
    assert resp.status_code == 200


def test_admin_delete_review_owner_cannot_use_admin_endpoint(client, db):
    """The review owner cannot delete via /admin/reviews — must use /reviews/{id}."""
    author = _make_user(db, "del_owner@x.com")  # not system admin
    org = _make_org(db)
    review = _make_review(db, author.id, org.id)
    resp = client.delete(f"/admin/reviews/{review.id}", headers=_auth(author.id))
    assert resp.status_code == 403
    # Review must still exist
    assert db.query(Review).filter(Review.id == review.id).first() is not None
