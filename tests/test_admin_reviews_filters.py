"""
Regression tests for GET /admin/reviews — search, filter, sort, and pagination.

Parameters added:
  search        — case-insensitive match across user name, user email,
                  organization name, and review comment
  rating        — exact rating filter (1–5)
  status        — exact status filter (active / pending / rejected)
  organization_id — filter to a single organization
  sort          — newest (default) | oldest | rating_asc | rating_desc

All new parameters are optional and compose with each other and with
limit/offset.  `total` always reflects the filtered row count before pagination.
"""
import pytest

from app.core.security import create_access_token
from app.models.organization import Organization
from app.models.review import Review
from app.models.user import User


# ── Helpers ───────────────────────────────────────────────────────────────────

def _make_admin(db, email="adm@test.com"):
    u = User(email=email, name="Admin", password_hash=None, is_system_admin=True)
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _make_user(db, email, name="User"):
    u = User(email=email, name=name, password_hash=None, is_system_admin=False)
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _make_org(db, name="Org"):
    o = Organization(name=name, status="active")
    db.add(o)
    db.commit()
    db.refresh(o)
    return o


def _make_review(db, user_id, org_id, rating=5, comment="", status="active"):
    r = Review(user_id=user_id, organization_id=org_id,
               rating=rating, comment=comment, status=status)
    db.add(r)
    db.commit()
    db.refresh(r)
    return r


def _auth(user_id: int) -> dict:
    return {"Authorization": f"Bearer {create_access_token({'user_id': user_id})}"}


def _get(client, admin, **params):
    return client.get("/admin/reviews", params=params, headers=_auth(admin.id))


# ── Invalid parameter values ──────────────────────────────────────────────────

class TestInvalidParams:
    def test_invalid_status_returns_422(self, client, db):
        admin = _make_admin(db, "inv_st@test.com")
        resp = _get(client, admin, status="nonsense")
        assert resp.status_code == 422

    def test_invalid_sort_returns_422(self, client, db):
        admin = _make_admin(db, "inv_so@test.com")
        resp = _get(client, admin, sort="random")
        assert resp.status_code == 422

    def test_rating_below_1_returns_422(self, client, db):
        admin = _make_admin(db, "inv_r0@test.com")
        resp = _get(client, admin, rating=0)
        assert resp.status_code == 422

    def test_rating_above_5_returns_422(self, client, db):
        admin = _make_admin(db, "inv_r6@test.com")
        resp = _get(client, admin, rating=6)
        assert resp.status_code == 422

    def test_search_too_long_returns_422(self, client, db):
        admin = _make_admin(db, "inv_sl@test.com")
        resp = _get(client, admin, search="x" * 201)
        assert resp.status_code == 422

    def test_valid_statuses_accepted(self, client, db):
        admin = _make_admin(db, "val_st@test.com")
        for s in ("active", "pending", "rejected"):
            resp = _get(client, admin, status=s)
            assert resp.status_code == 200, f"status={s!r} should be accepted"

    def test_valid_sort_values_accepted(self, client, db):
        admin = _make_admin(db, "val_so@test.com")
        for s in ("newest", "oldest", "rating_asc", "rating_desc"):
            resp = _get(client, admin, sort=s)
            assert resp.status_code == 200, f"sort={s!r} should be accepted"


# ── Status filter ─────────────────────────────────────────────────────────────

class TestStatusFilter:
    def test_filter_active_returns_only_active(self, client, db):
        admin = _make_admin(db, "sf_adm@test.com")
        user = _make_user(db, "sf_u@test.com")
        org1 = _make_org(db, "SF Org1")
        org2 = _make_org(db, "SF Org2")
        org3 = _make_org(db, "SF Org3")
        _make_review(db, user.id, org1.id, status="active")
        _make_review(db, user.id, org2.id, status="pending")
        _make_review(db, user.id, org3.id, status="rejected")
        data = _get(client, admin, status="active").json()
        assert data["total"] == 1
        assert all(i["status"] == "active" for i in data["items"])

    def test_filter_pending_returns_only_pending(self, client, db):
        admin = _make_admin(db, "pf_adm@test.com")
        user = _make_user(db, "pf_u@test.com")
        org1 = _make_org(db, "PF Org1")
        org2 = _make_org(db, "PF Org2")
        _make_review(db, user.id, org1.id, status="active")
        _make_review(db, user.id, org2.id, status="pending")
        data = _get(client, admin, status="pending").json()
        assert data["total"] == 1
        assert data["items"][0]["status"] == "pending"

    def test_filter_rejected_returns_only_rejected(self, client, db):
        admin = _make_admin(db, "rf_adm@test.com")
        user = _make_user(db, "rf_u@test.com")
        org1 = _make_org(db, "RF Org1")
        org2 = _make_org(db, "RF Org2")
        _make_review(db, user.id, org1.id, status="active")
        _make_review(db, user.id, org2.id, status="rejected")
        data = _get(client, admin, status="rejected").json()
        assert data["total"] == 1
        assert data["items"][0]["status"] == "rejected"

    def test_no_status_filter_returns_all(self, client, db):
        admin = _make_admin(db, "nf_adm@test.com")
        user = _make_user(db, "nf_u@test.com")
        org1 = _make_org(db, "NF Org1")
        org2 = _make_org(db, "NF Org2")
        org3 = _make_org(db, "NF Org3")
        _make_review(db, user.id, org1.id, status="active")
        _make_review(db, user.id, org2.id, status="pending")
        _make_review(db, user.id, org3.id, status="rejected")
        data = _get(client, admin).json()
        assert data["total"] == 3

    def test_total_reflects_filtered_count(self, client, db):
        admin = _make_admin(db, "tot_adm@test.com")
        user = _make_user(db, "tot_u@test.com")
        orgs = [_make_org(db, f"TF Org{i}") for i in range(5)]
        for i, org in enumerate(orgs):
            _make_review(db, user.id, org.id,
                         status="active" if i < 3 else "pending")
        data = _get(client, admin, status="active").json()
        assert data["total"] == 3
        data2 = _get(client, admin, status="pending").json()
        assert data2["total"] == 2


# ── Rating filter ─────────────────────────────────────────────────────────────

class TestRatingFilter:
    def test_filter_exact_rating(self, client, db):
        admin = _make_admin(db, "rat_adm@test.com")
        user = _make_user(db, "rat_u@test.com")
        orgs = [_make_org(db, f"R Org{i}") for i in range(5)]
        for i, org in enumerate(orgs):
            _make_review(db, user.id, org.id, rating=i + 1)
        data = _get(client, admin, rating=3).json()
        assert data["total"] == 1
        assert data["items"][0]["rating"] == 3

    def test_filter_rating_excludes_others(self, client, db):
        admin = _make_admin(db, "rex_adm@test.com")
        user = _make_user(db, "rex_u@test.com")
        org1 = _make_org(db, "RX Org1")
        org2 = _make_org(db, "RX Org2")
        org3 = _make_org(db, "RX Org3")
        _make_review(db, user.id, org1.id, rating=5)
        _make_review(db, user.id, org2.id, rating=5)
        _make_review(db, user.id, org3.id, rating=3)
        data = _get(client, admin, rating=5).json()
        assert data["total"] == 2
        assert all(i["rating"] == 5 for i in data["items"])

    def test_filter_rating_no_matches_returns_empty(self, client, db):
        admin = _make_admin(db, "rno_adm@test.com")
        user = _make_user(db, "rno_u@test.com")
        org = _make_org(db, "RN Org")
        _make_review(db, user.id, org.id, rating=4)
        data = _get(client, admin, rating=1).json()
        assert data["total"] == 0
        assert data["items"] == []


# ── Organization filter ───────────────────────────────────────────────────────

class TestOrganizationFilter:
    def test_filter_by_org_id(self, client, db):
        admin = _make_admin(db, "org_adm@test.com")
        user = _make_user(db, "org_u@test.com")
        org1 = _make_org(db, "Org Filter 1")
        org2 = _make_org(db, "Org Filter 2")
        r1 = _make_review(db, user.id, org1.id)
        _make_review(db, user.id, org2.id)
        data = _get(client, admin, organization_id=org1.id).json()
        assert data["total"] == 1
        assert data["items"][0]["id"] == r1.id
        assert data["items"][0]["organization_id"] == org1.id

    def test_filter_by_nonexistent_org_returns_empty(self, client, db):
        admin = _make_admin(db, "orgne_adm@test.com")
        data = _get(client, admin, organization_id=99999).json()
        assert data["total"] == 0
        assert data["items"] == []

    def test_org_filter_total_matches_org_reviews_only(self, client, db):
        admin = _make_admin(db, "orgto_adm@test.com")
        user = _make_user(db, "orgto_u@test.com")
        org1 = _make_org(db, "OT Org1")
        org2 = _make_org(db, "OT Org2")
        orgs_extra = [_make_org(db, f"OT Extra{i}") for i in range(3)]
        for org in [org1, org1, org2]:
            # one user can't review same org twice; use different orgs
            pass
        # Use separate users to review same org
        u2 = _make_user(db, "orgto_u2@test.com")
        u3 = _make_user(db, "orgto_u3@test.com")
        _make_review(db, user.id, org1.id)
        _make_review(db, u2.id, org1.id)
        _make_review(db, user.id, org2.id)
        data = _get(client, admin, organization_id=org1.id).json()
        assert data["total"] == 2


# ── Search filter ─────────────────────────────────────────────────────────────

class TestSearchFilter:
    def test_search_by_user_name(self, client, db):
        admin = _make_admin(db, "s_name_adm@test.com")
        user_a = _make_user(db, "s_alice@test.com", name="Alice Wonder")
        user_b = _make_user(db, "s_bob@test.com", name="Bob Builder")
        org1 = _make_org(db, "S Name Org1")
        org2 = _make_org(db, "S Name Org2")
        _make_review(db, user_a.id, org1.id)
        _make_review(db, user_b.id, org2.id)
        data = _get(client, admin, search="alice").json()
        assert data["total"] == 1
        assert data["items"][0]["user_name"] == "Alice Wonder"

    def test_search_by_user_name_case_insensitive(self, client, db):
        admin = _make_admin(db, "s_ci_adm@test.com")
        user = _make_user(db, "s_carol@test.com", name="Carol Smith")
        org = _make_org(db, "S CI Org")
        _make_review(db, user.id, org.id)
        for term in ("carol", "Carol", "CAROL", "arol"):
            data = _get(client, admin, search=term).json()
            assert data["total"] == 1, f"search={term!r} should find 1 review"

    def test_search_by_user_email(self, client, db):
        admin = _make_admin(db, "s_email_adm@test.com")
        user = _make_user(db, "unique_email_xyz@example.com", name="Email User")
        org = _make_org(db, "S Email Org")
        _make_review(db, user.id, org.id)
        data = _get(client, admin, search="unique_email_xyz").json()
        assert data["total"] == 1

    def test_search_by_org_name(self, client, db):
        admin = _make_admin(db, "s_org_adm@test.com")
        user = _make_user(db, "s_org_u@test.com")
        org1 = _make_org(db, "Pianissimo Studio")
        org2 = _make_org(db, "Guitar Center")
        _make_review(db, user.id, org1.id)
        u2 = _make_user(db, "s_org_u2@test.com")
        _make_review(db, u2.id, org2.id)
        data = _get(client, admin, search="pianissimo").json()
        assert data["total"] == 1
        assert data["items"][0]["organization_name"] == "Pianissimo Studio"

    def test_search_by_comment(self, client, db):
        admin = _make_admin(db, "s_cmt_adm@test.com")
        user = _make_user(db, "s_cmt_u@test.com")
        org1 = _make_org(db, "S Cmt Org1")
        org2 = _make_org(db, "S Cmt Org2")
        _make_review(db, user.id, org1.id, comment="absolutely wonderful experience")
        u2 = _make_user(db, "s_cmt_u2@test.com")
        _make_review(db, u2.id, org2.id, comment="nothing special")
        data = _get(client, admin, search="wonderful").json()
        assert data["total"] == 1
        assert "wonderful" in data["items"][0]["comment"]

    def test_search_no_match_returns_empty(self, client, db):
        admin = _make_admin(db, "s_nm_adm@test.com")
        user = _make_user(db, "s_nm_u@test.com", name="Regular User")
        org = _make_org(db, "S NM Org")
        _make_review(db, user.id, org.id)
        data = _get(client, admin, search="xyzzy_no_match_ever").json()
        assert data["total"] == 0
        assert data["items"] == []

    def test_empty_search_returns_all(self, client, db):
        admin = _make_admin(db, "s_empty_adm@test.com")
        user = _make_user(db, "s_empty_u@test.com")
        org1 = _make_org(db, "S Empty Org1")
        org2 = _make_org(db, "S Empty Org2")
        _make_review(db, user.id, org1.id)
        u2 = _make_user(db, "s_empty_u2@test.com")
        _make_review(db, u2.id, org2.id)
        data = _get(client, admin, search="").json()
        assert data["total"] == 2

    def test_search_matches_across_fields(self, client, db):
        """A single search term can match by user name in one review and org name in another."""
        admin = _make_admin(db, "s_cross_adm@test.com")
        user = _make_user(db, "s_cross_u@test.com", name="CrossMatch Alpha")
        org = _make_org(db, "CrossMatch Beta")
        u2 = _make_user(db, "s_cross_u2@test.com")
        org2 = _make_org(db, "Unrelated Studio")
        _make_review(db, user.id, org.id)
        _make_review(db, u2.id, org2.id)
        # "CrossMatch" appears in user name AND org name — first review matches both
        data = _get(client, admin, search="CrossMatch").json()
        assert data["total"] == 1  # only 1 review (user+org both match the same review)

    def test_search_total_reflects_matched_count(self, client, db):
        admin = _make_admin(db, "s_tot_adm@test.com")
        user1 = _make_user(db, "s_tot_u1@test.com", name="Searchable Name")
        user2 = _make_user(db, "s_tot_u2@test.com", name="Other Person")
        org1 = _make_org(db, "S Tot Org1")
        org2 = _make_org(db, "S Tot Org2")
        org3 = _make_org(db, "S Tot Org3")
        _make_review(db, user1.id, org1.id)
        _make_review(db, user1.id, org2.id)
        _make_review(db, user2.id, org3.id)
        data = _get(client, admin, search="Searchable", limit=1).json()
        assert data["total"] == 2    # 2 reviews match
        assert len(data["items"]) == 1  # but only 1 returned due to limit


# ── Sort order ────────────────────────────────────────────────────────────────

class TestSortOrder:
    def _setup(self, db, prefix):
        admin = _make_admin(db, f"{prefix}_adm@test.com")
        user = _make_user(db, f"{prefix}_u@test.com")
        org1 = _make_org(db, f"{prefix} Org1")
        org2 = _make_org(db, f"{prefix} Org2")
        org3 = _make_org(db, f"{prefix} Org3")
        r1 = _make_review(db, user.id, org1.id, rating=5)
        r2 = _make_review(db, user.id, org2.id, rating=2)
        r3 = _make_review(db, user.id, org3.id, rating=4)
        return admin, [r1, r2, r3]

    def test_sort_newest_default(self, client, db):
        admin, (r1, r2, r3) = self._setup(db, "sn")
        ids = [i["id"] for i in _get(client, admin).json()["items"]]
        assert ids.index(r3.id) < ids.index(r2.id) < ids.index(r1.id)

    def test_sort_newest_explicit(self, client, db):
        admin, (r1, r2, r3) = self._setup(db, "sne")
        ids = [i["id"] for i in _get(client, admin, sort="newest").json()["items"]]
        assert ids.index(r3.id) < ids.index(r2.id) < ids.index(r1.id)

    def test_sort_oldest(self, client, db):
        admin, (r1, r2, r3) = self._setup(db, "so")
        ids = [i["id"] for i in _get(client, admin, sort="oldest").json()["items"]]
        assert ids.index(r1.id) < ids.index(r2.id) < ids.index(r3.id)

    def test_sort_rating_asc(self, client, db):
        admin, (r1, r2, r3) = self._setup(db, "sra")
        # r1=5, r2=2, r3=4 → sorted asc: r2(2) < r3(4) < r1(5)
        items = _get(client, admin, sort="rating_asc").json()["items"]
        ratings = [i["rating"] for i in items]
        assert ratings == sorted(ratings)

    def test_sort_rating_desc(self, client, db):
        admin, (r1, r2, r3) = self._setup(db, "srd")
        # r1=5, r2=2, r3=4 → sorted desc: r1(5) > r3(4) > r2(2)
        items = _get(client, admin, sort="rating_desc").json()["items"]
        ratings = [i["rating"] for i in items]
        assert ratings == sorted(ratings, reverse=True)


# ── Combined filters ──────────────────────────────────────────────────────────

class TestCombinedFilters:
    def test_status_and_rating(self, client, db):
        admin = _make_admin(db, "comb_sr_adm@test.com")
        user = _make_user(db, "comb_sr_u@test.com")
        orgs = [_make_org(db, f"CSR Org{i}") for i in range(4)]
        _make_review(db, user.id, orgs[0].id, rating=5, status="active")
        _make_review(db, user.id, orgs[1].id, rating=3, status="active")
        _make_review(db, user.id, orgs[2].id, rating=5, status="pending")
        u2 = _make_user(db, "comb_sr_u2@test.com")
        _make_review(db, u2.id, orgs[3].id, rating=5, status="active")
        data = _get(client, admin, status="active", rating=5).json()
        assert data["total"] == 2
        assert all(i["status"] == "active" and i["rating"] == 5 for i in data["items"])

    def test_search_and_status(self, client, db):
        admin = _make_admin(db, "comb_ss_adm@test.com")
        user = _make_user(db, "comb_ss_u@test.com", name="Searchable Person")
        org1 = _make_org(db, "CSS Org1")
        org2 = _make_org(db, "CSS Org2")
        _make_review(db, user.id, org1.id, status="active")
        _make_review(db, user.id, org2.id, status="pending")
        data = _get(client, admin, search="Searchable", status="pending").json()
        assert data["total"] == 1
        assert data["items"][0]["status"] == "pending"

    def test_org_and_status(self, client, db):
        admin = _make_admin(db, "comb_os_adm@test.com")
        user = _make_user(db, "comb_os_u@test.com")
        org1 = _make_org(db, "COS Org1")
        org2 = _make_org(db, "COS Org2")
        u2 = _make_user(db, "comb_os_u2@test.com")
        _make_review(db, user.id, org1.id, status="active")
        _make_review(db, u2.id, org1.id, status="pending")
        _make_review(db, user.id, org2.id, status="active")
        data = _get(client, admin, organization_id=org1.id, status="active").json()
        assert data["total"] == 1
        assert data["items"][0]["organization_id"] == org1.id
        assert data["items"][0]["status"] == "active"

    def test_all_filters_together(self, client, db):
        admin = _make_admin(db, "comb_all_adm@test.com")
        user = _make_user(db, "comb_all_u@test.com", name="AllFilter User")
        org = _make_org(db, "AllFilter Org")
        org2 = _make_org(db, "AllFilter Org2")
        # Only this review should match all filters
        target = _make_review(db, user.id, org.id, rating=4, status="active",
                              comment="target comment")
        # Various mismatches
        u2 = _make_user(db, "comb_all_u2@test.com")
        _make_review(db, u2.id, org2.id, rating=4, status="active")     # wrong user/org
        _make_review(db, user.id, org2.id, rating=3, status="active")   # wrong rating
        data = _get(client, admin,
                    search="AllFilter",
                    organization_id=org.id,
                    rating=4,
                    status="active").json()
        assert data["total"] == 1
        assert data["items"][0]["id"] == target.id

    def test_filtered_pagination_total_before_pagination(self, client, db):
        admin = _make_admin(db, "cpag_adm@test.com")
        user = _make_user(db, "cpag_u@test.com")
        orgs = [_make_org(db, f"CP Org{i}") for i in range(10)]
        for org in orgs:
            _make_review(db, user.id, org.id, rating=5, status="active")
        # 10 matching reviews, page of 3
        data = _get(client, admin, rating=5, status="active", limit=3, offset=0).json()
        assert data["total"] == 10
        assert len(data["items"]) == 3

    def test_search_and_sort(self, client, db):
        admin = _make_admin(db, "cso_adm@test.com")
        user = _make_user(db, "cso_u@test.com", name="SortSearch User")
        orgs = [_make_org(db, f"SSO Org{i}") for i in range(3)]
        r1 = _make_review(db, user.id, orgs[0].id, rating=5)
        r2 = _make_review(db, user.id, orgs[1].id, rating=1)
        r3 = _make_review(db, user.id, orgs[2].id, rating=3)
        # Another user whose reviews must NOT appear
        u2 = _make_user(db, "cso_u2@test.com", name="Different User")
        org_other = _make_org(db, "SSO Other Org")
        _make_review(db, u2.id, org_other.id, rating=5)

        items = _get(client, admin, search="SortSearch", sort="rating_asc").json()["items"]
        assert len(items) == 3
        ratings = [i["rating"] for i in items]
        assert ratings == sorted(ratings)


# ── Pagination with filters ───────────────────────────────────────────────────

class TestFilteredPagination:
    def test_offset_skips_filtered_results(self, client, db):
        admin = _make_admin(db, "fpag_adm@test.com")
        user = _make_user(db, "fpag_u@test.com")
        orgs = [_make_org(db, f"FP Org{i}") for i in range(5)]
        for org in orgs:
            _make_review(db, user.id, org.id, rating=5)
        # Noise: different rating
        noise_org = _make_org(db, "FP Noise Org")
        u2 = _make_user(db, "fpag_u2@test.com")
        _make_review(db, u2.id, noise_org.id, rating=3)

        p1 = _get(client, admin, rating=5, limit=3, offset=0).json()
        p2 = _get(client, admin, rating=5, limit=3, offset=3).json()
        ids_p1 = {i["id"] for i in p1["items"]}
        ids_p2 = {i["id"] for i in p2["items"]}
        assert p1["total"] == 5
        assert p2["total"] == 5
        assert len(ids_p1) == 3
        assert len(ids_p2) == 2
        assert ids_p1.isdisjoint(ids_p2)
