"""
PostgreSQL-only concurrency integration test for atomic rate-limit increments.

SKIP CONDITIONS
---------------
This test is skipped unless TEST_DATABASE_URL is set to a PostgreSQL connection
string.  It must NEVER run against the deployed Railway database.

To run locally:
    createdb hobbylab_test
    TEST_DATABASE_URL=postgresql://localhost/hobbylab_test pytest tests/test_concurrent_rate_limit_pg.py -v

WHAT THIS TESTS
---------------
N threads concurrently call db_check_rate_limit() for the same key.
SELECT...FOR UPDATE serializes the increments; the final hits count must equal
exactly N (no lost updates from concurrent ORM writes).

A second test verifies that when N > LIMIT, exactly LIMIT threads succeed and
the remaining N-LIMIT threads receive a 429 — no over-runs.

WHY SQLITE CANNOT TEST THIS
----------------------------
SQLite ignores with_for_update() — it has no row-level locking.  Concurrent
writes are serialized by the GIL and SQLite's internal mutex, not by FOR UPDATE,
so they cannot prove the PostgreSQL locking path works.
"""
import os
import threading
import pytest

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL.startswith("postgresql"),
    reason=(
        "Requires TEST_DATABASE_URL=postgresql://user:pass@localhost/hobbylab_test. "
        "Never set this to the Railway production database."
    ),
)


@pytest.fixture(scope="module")
def pg_engine():
    from sqlalchemy import create_engine
    from app.db.database import Base
    import app.models.rate_limit_bucket  # noqa: F401

    engine = create_engine(TEST_DATABASE_URL)
    Base.metadata.create_all(bind=engine)
    yield engine
    Base.metadata.drop_all(bind=engine)
    engine.dispose()


def test_concurrent_increments_no_lost_updates(pg_engine):
    """
    N threads concurrently call db_check_rate_limit for the same key with a
    limit well above N.  SELECT FOR UPDATE serializes each increment; the
    final hits value must equal exactly N.

    A lower count means lost updates (two threads read the same value and both
    wrote hits+1, so one write was silently discarded).
    """
    from datetime import timedelta
    from sqlalchemy.orm import sessionmaker
    from app.core.rate_limit import db_check_rate_limit
    from app.models.rate_limit_bucket import RateLimitBucket

    Session = sessionmaker(bind=pg_engine)
    N = 20
    LIMIT = 100  # well above N; no request should be blocked
    WINDOW = timedelta(minutes=1)
    KEY = "pgtest:concurrent_no_lost"

    setup = Session()
    setup.query(RateLimitBucket).filter_by(key=KEY).delete()
    setup.commit()
    setup.close()

    errors = []
    barrier = threading.Barrier(N)

    def _worker(_):
        session = Session()
        try:
            barrier.wait()
            db_check_rate_limit(session, KEY, LIMIT, WINDOW)
        except Exception as exc:
            errors.append(exc)
        finally:
            session.close()

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(N)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, f"Unexpected errors from workers: {errors}"

    verify = Session()
    row = verify.query(RateLimitBucket).filter_by(key=KEY).first()
    verify.close()
    assert row is not None, "Rate-limit bucket was not created"
    assert row.hits == N, (
        f"Expected hits={N}, got hits={row.hits}. "
        "Lost increments indicate SELECT FOR UPDATE is not serializing correctly."
    )


def test_concurrent_rate_limit_exact_enforcement(pg_engine):
    """
    N threads race against a LIMIT < N.  Exactly LIMIT threads must succeed
    (200-equivalent); the rest must be blocked (429).  With SELECT FOR UPDATE
    serializing increments there must be no over-runs.
    """
    from datetime import timedelta
    from fastapi import HTTPException
    from sqlalchemy.orm import sessionmaker
    from app.core.rate_limit import db_check_rate_limit
    from app.models.rate_limit_bucket import RateLimitBucket

    Session = sessionmaker(bind=pg_engine)
    LIMIT = 5
    N = LIMIT + 5
    WINDOW = timedelta(minutes=1)
    KEY = "pgtest:concurrent_enforcement"

    setup = Session()
    setup.query(RateLimitBucket).filter_by(key=KEY).delete()
    setup.commit()
    setup.close()

    successes = []
    blocked = []
    errors = []
    barrier = threading.Barrier(N)

    def _worker(i):
        session = Session()
        try:
            barrier.wait()
            db_check_rate_limit(session, KEY, LIMIT, WINDOW)
            successes.append(i)
        except HTTPException as exc:
            if exc.status_code == 429:
                blocked.append(i)
            else:
                errors.append(exc)
        except Exception as exc:
            errors.append(exc)
        finally:
            session.close()

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(N)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, f"Unexpected errors from workers: {errors}"
    assert len(successes) == LIMIT, (
        f"Expected exactly {LIMIT} successes, got {len(successes)}. "
        f"Blocked: {len(blocked)}. "
        "Over-runs indicate FOR UPDATE is not preventing concurrent excess."
    )
    assert len(blocked) == N - LIMIT, (
        f"Expected {N - LIMIT} blocked requests, got {len(blocked)}."
    )
