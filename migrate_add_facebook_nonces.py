"""
Migration: add facebook_nonces table for Limited Login replay protection.

Run once against the production PostgreSQL database before deploying
the Limited Login backend changes.  Safe to re-run (uses IF NOT EXISTS).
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

# psycopg2 wants a plain postgres:// URL, not the sqlalchemy dialect prefix
raw_url = (
    DATABASE_URL
    .replace("postgresql+psycopg2://", "postgresql://")
    .replace("postgres+psycopg2://", "postgres://")
)

conn = psycopg2.connect(raw_url)
conn.autocommit = True
cur = conn.cursor()

cur.execute("""
CREATE TABLE IF NOT EXISTS facebook_nonces (
    nonce       VARCHAR(64)  PRIMARY KEY,
    expires_at  TIMESTAMP    NOT NULL
);
""")

cur.execute("""
CREATE INDEX IF NOT EXISTS ix_facebook_nonces_expires_at
    ON facebook_nonces (expires_at);
""")

cur.close()
conn.close()

print("Migration complete: facebook_nonces table ready.")
