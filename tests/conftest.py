import os

# Must be set before any app module is imported so database.py, security.py,
# and rate_limit.py pick up the values at module-load time.
os.environ["DATABASE_URL"] = "sqlite://"
os.environ["JWT_SECRET"] = "pytest-test-secret-key"
# Trust forwarded headers in tests so TestClient requests that set X-Real-IP
# are treated identically to requests arriving through Railway's proxy.
# TRUST_PROXY_DEPTH=1 mirrors the production Railway setting; it must be set
# before any app module is imported (this file is the first import in conftest).
os.environ["TRUST_PROXY_DEPTH"] = "1"

import pytest
from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from fastapi.testclient import TestClient

from app.db.database import Base
from app.db.dependencies import get_db
from app.api.admin import router as admin_router
from app.api.auth import router as auth_router
from app.api.organizations import router as org_router
from app.api.organization_invites import router as org_invites_router, resolve_router as invite_resolve_router
from app.api.organization_members import router as org_members_router
from app.api.events import router as events_router
from app.api.cities import router as cities_router
from app.api.categories import router as categories_router
from app.api.support import router as support_router
from app.api.conversations import router as conversations_router
from app.api.messages import router as messages_router
from app.api.notifications import router as notifications_router
from app.api.classes import router as classes_router
from app.api.groups import router as groups_router
from app.api.group_schedules import router as group_schedules_router
from app.api.organization_photos import router as org_photos_router
from app.api.review_images import router as review_images_router
from app.api.payments import router as payments_router
from app.api.subscriptions import router as subscriptions_router
from app.api.me import router as me_router
from app.api.promotions import router as promotions_router
from app.api.reviews import router as reviews_router
from app.api.upload import router as upload_router
from app.api.providers import router as providers_router

# Import every model so that Base.metadata knows all tables and can resolve FKs.
import app.models.category          # noqa: F401
import app.models.classes           # noqa: F401
import app.models.conversation      # noqa: F401
import app.models.event             # noqa: F401
import app.models.favorite          # noqa: F401
import app.models.group             # noqa: F401
import app.models.group_schedule    # noqa: F401
import app.models.message           # noqa: F401
import app.models.notification      # noqa: F401
import app.models.organization      # noqa: F401
import app.models.organization_photo  # noqa: F401
import app.models.organization_user  # noqa: F401
import app.models.payment           # noqa: F401
import app.models.promotion         # noqa: F401
import app.models.review            # noqa: F401
import app.models.review_image      # noqa: F401
import app.models.subscription      # noqa: F401
import app.models.user              # noqa: F401
import app.models.organization_invite_code   # noqa: F401
import app.models.organization_join_request  # noqa: F401
import app.models.event_category             # noqa: F401
import app.models.organization_category      # noqa: F401
import app.models.city                      # noqa: F401
import app.models.event_series               # noqa: F401
import app.models.support_request            # noqa: F401
import app.models.user_auth_provider         # noqa: F401
import app.models.device_token               # noqa: F401
import app.models.facebook_nonce             # noqa: F401
import app.models.rate_limit_bucket          # noqa: F401

app = FastAPI()
app.include_router(admin_router)
app.include_router(auth_router)
app.include_router(cities_router)
app.include_router(org_router)
app.include_router(org_invites_router)
app.include_router(invite_resolve_router)
app.include_router(org_members_router)
app.include_router(org_photos_router)
app.include_router(events_router)
app.include_router(categories_router)
app.include_router(support_router)
app.include_router(conversations_router)
app.include_router(messages_router)
app.include_router(notifications_router)
app.include_router(classes_router)
app.include_router(groups_router)
app.include_router(group_schedules_router)
app.include_router(review_images_router)
app.include_router(payments_router)
app.include_router(me_router)
app.include_router(reviews_router)
app.include_router(subscriptions_router)
app.include_router(promotions_router)
app.include_router(upload_router)
app.include_router(providers_router)

import math
from sqlalchemy import event as sa_event

TEST_ENGINE = create_engine(
    "sqlite://",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)


@sa_event.listens_for(TEST_ENGINE, "connect")
def _register_sqlite_math(dbapi_conn, _rec):
    """Register trig functions needed by the Haversine geo-search query."""
    dbapi_conn.create_function("cos", 1, math.cos)
    dbapi_conn.create_function("sin", 1, math.sin)
    dbapi_conn.create_function("acos", 1, math.acos)
    dbapi_conn.create_function("radians", 1, math.radians)
    dbapi_conn.create_function("least", -1, lambda *args: min(args))
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=TEST_ENGINE)


@pytest.fixture(autouse=True)
def reset_db():
    Base.metadata.create_all(bind=TEST_ENGINE)
    yield
    Base.metadata.drop_all(bind=TEST_ENGINE)


@pytest.fixture(autouse=True)
def reset_rate_limits():
    """Clear all in-process rate limit buckets between tests."""
    from app.api.auth import _login_attempts, _refresh_attempts, _fb_jwks_last_force_refresh
    import app.api.auth as _auth_mod
    _login_attempts.clear()
    _refresh_attempts.clear()
    _auth_mod._fb_jwks_last_force_refresh = 0.0
    yield
    _login_attempts.clear()
    _refresh_attempts.clear()
    _auth_mod._fb_jwks_last_force_refresh = 0.0


@pytest.fixture
def db(reset_db):
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def client(db):
    def override_get_db():
        try:
            yield db
        finally:
            pass

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()
