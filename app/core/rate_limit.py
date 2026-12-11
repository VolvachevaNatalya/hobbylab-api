import random
from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

MESSAGE_RATE_LIMIT = 30
MESSAGE_RATE_WINDOW = timedelta(minutes=1)

UPLOAD_RATE_LIMIT = 20
UPLOAD_RATE_WINDOW = timedelta(minutes=1)

REVIEW_RATE_LIMIT = 5
REVIEW_RATE_WINDOW = timedelta(hours=1)

# Rows whose window_start is older than this are definitely expired for all
# window sizes used by this app (longest is 1 hour for review rate limiting).
_CLEANUP_OLDER_THAN = timedelta(hours=1)
# Max rows deleted per cleanup call — keeps the DELETE O(batch) not O(table).
_CLEANUP_BATCH = 200
# Probability of running cleanup on any given db_check_rate_limit call (1-in-N).
_CLEANUP_ODDS = 50


def _cleanup_expired_buckets(db: Session) -> None:
    """Delete a bounded batch of long-expired rate-limit rows.

    Called probabilistically from db_check_rate_limit so no scheduler is
    needed.  Uses a fixed 1-hour cutoff to cover all window sizes safely.
    """
    from app.models.rate_limit_bucket import RateLimitBucket

    cutoff = datetime.utcnow() - _CLEANUP_OLDER_THAN
    # SQLAlchemy does not support LIMIT on DELETE for all dialects, so fetch
    # PKs first (bounded) then delete by PK — works on both PG and SQLite.
    stale_keys = [
        row.key
        for row in db.query(RateLimitBucket.key)
        .filter(RateLimitBucket.window_start < cutoff)
        .limit(_CLEANUP_BATCH)
        .all()
    ]
    if stale_keys:
        db.query(RateLimitBucket).filter(
            RateLimitBucket.key.in_(stale_keys)
        ).delete(synchronize_session=False)
        db.commit()


def _maybe_cleanup(db: Session) -> None:
    """Run cleanup probabilistically; swallow any error so callers are unaffected."""
    if random.randint(1, _CLEANUP_ODDS) != 1:
        return
    try:
        _cleanup_expired_buckets(db)
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass


def db_check_rate_limit(
    db: Session,
    key: str,
    limit: int,
    window: timedelta,
    detail: str = "Too many attempts. Try again later.",
) -> None:
    """Check and increment a rate-limit bucket in the database.

    Provides cross-instance rate limiting without Redis.  Uses a sliding
    window keyed by `key`.

    On PostgreSQL the SELECT uses FOR UPDATE row-locking, so concurrent
    requests are serialized at the DB level and no increments are lost.
    On SQLite (tests) with_for_update() is a no-op; single-threaded test
    execution makes this safe.

    MUST be called before any business writes in the same request so that
    the IntegrityError rollback path cannot discard unrelated changes.
    """
    from app.models.rate_limit_bucket import RateLimitBucket

    now = datetime.utcnow()
    cutoff = now - window

    row = (
        db.query(RateLimitBucket)
        .filter(RateLimitBucket.key == key)
        .with_for_update()
        .first()
    )

    if row is None:
        try:
            row = RateLimitBucket(key=key, window_start=now, hits=1)
            db.add(row)
            db.flush()
            db.commit()
            _maybe_cleanup(db)
            return
        except IntegrityError:
            db.rollback()
            row = (
                db.query(RateLimitBucket)
                .filter(RateLimitBucket.key == key)
                .with_for_update()
                .first()
            )
            if row is None:
                return  # concurrent insert race; allow the request

    if row.window_start < cutoff:
        row.window_start = now
        row.hits = 1
        db.flush()
        db.commit()
        _maybe_cleanup(db)
        return

    if row.hits >= limit:
        retry_after = max(1, int((row.window_start + window - now).total_seconds()) + 1)
        raise HTTPException(
            status_code=429,
            detail=detail,
            headers={"Retry-After": str(retry_after)},
        )

    row.hits += 1
    db.flush()
    db.commit()
    _maybe_cleanup(db)
