"""
PostgreSQL-only concurrency integration test for atomic nonce consumption.

SKIP CONDITIONS
---------------
This test is skipped unless TEST_DATABASE_URL is set to a PostgreSQL connection
string.  It must NEVER run against the deployed Railway database.

To run locally:
    createdb hobbylab_test
    TEST_DATABASE_URL=postgresql://localhost/hobbylab_test pytest tests/test_concurrent_nonces_pg.py -v

WHAT THIS TESTS
---------------
Two concurrent calls to _consume_nonce() for the same nonce value race to delete
the row.  The SELECT...FOR UPDATE ensures only one transaction finds the row; the
other gets None and returns False.  After both finish, the nonce must be gone from
the DB and exactly one call must have returned True.

WHY SQLITE CANNOT TEST THIS
----------------------------
SQLite ignores with_for_update() — it has no row-level locking.  Concurrent writes
are serialized differently and do not prove the PostgreSQL FOR UPDATE path works.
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
    import app.models.user               # noqa: F401
    import app.models.user_auth_provider  # noqa: F401
    import app.models.facebook_nonce     # noqa: F401

    engine = create_engine(TEST_DATABASE_URL)
    Base.metadata.create_all(bind=engine)
    yield engine
    Base.metadata.drop_all(bind=engine)
    engine.dispose()


def test_concurrent_nonce_consumption_only_one_wins(pg_engine):
    """
    Two threads concurrently call _consume_nonce() for the same nonce.
    PostgreSQL SELECT...FOR UPDATE ensures exactly one returns True; the other
    returns False.  After both finish, the nonce row must not exist in the DB.

    VERIFIED: This test requires PostgreSQL and real concurrent DB connections.
    with_for_update() is a no-op on SQLite and cannot test this invariant.
    """
    from datetime import datetime, timedelta
    from secrets import token_hex
    from sqlalchemy.orm import sessionmaker
    from app.models.facebook_nonce import FacebookNonce
    from app.api.auth import _consume_nonce

    Session = sessionmaker(bind=pg_engine)

    # Setup: insert a single nonce directly
    nonce_value = token_hex(32)
    setup_session = Session()
    setup_session.add(FacebookNonce(
        nonce=nonce_value,
        expires_at=datetime.utcnow() + timedelta(seconds=300),
    ))
    setup_session.commit()
    setup_session.close()

    results = {}
    barrier = threading.Barrier(2)

    def _try_consume(thread_name):
        session = Session()
        try:
            barrier.wait()  # maximize concurrency at the FOR UPDATE point
            results[thread_name] = _consume_nonce(session, nonce_value)
        finally:
            session.close()

    t1 = threading.Thread(target=_try_consume, args=("t1",))
    t2 = threading.Thread(target=_try_consume, args=("t2",))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    # Exactly one thread must have consumed the nonce
    assert results.get("t1") is not None, "t1 did not set a result"
    assert results.get("t2") is not None, "t2 did not set a result"

    success_count = sum(1 for v in results.values() if v is True)
    failure_count = sum(1 for v in results.values() if v is False)

    assert success_count == 1, (
        f"Expected exactly 1 successful consumption, got: {results}. "
        "This indicates a locking failure — both threads consumed the nonce."
    )
    assert failure_count == 1, (
        f"Expected exactly 1 failed consumption, got: {results}."
    )

    # Nonce must be gone from DB
    verify_session = Session()
    row = verify_session.query(FacebookNonce).filter_by(nonce=nonce_value).first()
    verify_session.close()
    assert row is None, "Nonce row still exists after both consumption attempts."
