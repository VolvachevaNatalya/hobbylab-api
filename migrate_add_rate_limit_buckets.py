"""
Migration: add rate_limit_buckets table for database-backed rate limiting.

Fixes B-02 (process-local rate limits bypass multi-instance enforcement).
The table stores per-key sliding-window hit counters that are shared across
all Railway instances without requiring Redis.

Safe to re-run (uses IF NOT EXISTS).
"""
import os
import psycopg2
from dotenv import load_dotenv

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL", "")

if DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg2://", 1)
elif DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql+psycopg2://", 1)

raw_url = (
    DATABASE_URL
    .replace("postgresql+psycopg2://", "postgresql://")
    .replace("postgres+psycopg2://", "postgres://")
)

conn = psycopg2.connect(raw_url)
conn.autocommit = True
cur = conn.cursor()

cur.execute("""
CREATE TABLE IF NOT EXISTS rate_limit_buckets (
    key          VARCHAR(255) PRIMARY KEY,
    window_start TIMESTAMP    NOT NULL,
    hits         INTEGER      NOT NULL DEFAULT 0
);
""")

cur.execute("""
CREATE INDEX IF NOT EXISTS ix_rate_limit_buckets_window_start
    ON rate_limit_buckets (window_start);
""")

cur.close()
conn.close()

print("Migration complete: rate_limit_buckets table ready.")
