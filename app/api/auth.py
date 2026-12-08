import logging
import os
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.auth import decode_refresh_token, get_current_user
from app.core.rate_limit import db_check_rate_limit
from app.db.dependencies import get_db
from app.models.user import User
from app.models.user_auth_provider import UserAuthProvider
from app.schemas.user import UserResponse
from app.core.security import create_access_token, create_refresh_token

logger = logging.getLogger(__name__)

router = APIRouter()

# Rate limiter shared by all social login endpoints (Google, Facebook, Apple).
_LOGIN_RATE_LIMIT = 10
_LOGIN_RATE_WINDOW = timedelta(minutes=15)

# Legacy stubs kept for backward compatibility with existing tests that import them.
_login_attempts: Dict[str, List[datetime]] = defaultdict(list)
_login_lock = threading.Lock()

# Separate, more lenient rate limiter for POST /auth/refresh.
_REFRESH_RATE_LIMIT = 30
_REFRESH_RATE_WINDOW = timedelta(minutes=15)

# Legacy stubs.
_refresh_attempts: Dict[str, List[datetime]] = defaultdict(list)
_refresh_lock = threading.Lock()

# ── Client-IP extraction ───────────────────────────────────────────────────────
#
# TRUST_PROXY_DEPTH (integer, default 0):
#
#   0  No proxy between this process and the internet.  Always use the
#      socket-level peer address (request.client.host).  X-Real-IP and
#      X-Forwarded-For are ignored — clients cannot spoof their IP.
#
#   1  One trusted proxy hop in front of this process (the standard Railway
#      deployment).  X-Real-IP is used as the authoritative client IP, with
#      X-Forwarded-For as a fallback.
#
#   N  N trusted proxy hops.  X-Real-IP is preferred; if absent,
#      X-Forwarded-For[-N] is used (the entry added by the N-th-nearest proxy).
#
# Why this works on Railway without a stable IP allowlist:
#   Railway's public HTTP ingress *overwrites* (not appends to) X-Real-IP and
#   X-Forwarded-For before the request reaches the app container.  A client
#   sending a forged "X-Real-IP: 1.2.3.4" header will have that value
#   discarded and replaced by Railway's edge.  Because the header is set at
#   the network boundary rather than by an IP we enumerate, it remains correct
#   even as Railway's internal proxy IPs rotate.
#
# Trust-boundary limitation:
#   TRUST_PROXY_DEPTH >= 1 is a *platform trust*: we rely on the deployment
#   platform to strip or overwrite client-supplied forwarded headers at the
#   edge.  Setting TRUST_PROXY_DEPTH >= 1 in an environment that exposes
#   uvicorn directly to the internet (no edge proxy) allows any client to
#   forge an arbitrary IP and bypass rate limits.  Only set this value when
#   the deployment platform (Railway, AWS ALB, Cloudflare, etc.) is confirmed
#   to overwrite these headers at its public ingress.
#
# Local development / tests:
#   Leave TRUST_PROXY_DEPTH unset (defaults to 0) for local uvicorn.
#   In pytest, conftest.py sets TRUST_PROXY_DEPTH=1 so TestClient requests
#   that set X-Real-IP are handled identically to production.
_TRUST_PROXY_DEPTH: int = max(0, int(os.getenv("TRUST_PROXY_DEPTH", "0")))


def _warn_if_proxy_depth_zero() -> None:
    if _TRUST_PROXY_DEPTH == 0:
        logger.warning(
            "TRUST_PROXY_DEPTH=0 (default). If this process runs behind a "
            "reverse proxy (e.g. Railway), all users will share one rate-limit "
            "bucket until TRUST_PROXY_DEPTH=1 is set in the environment."
        )


_warn_if_proxy_depth_zero()

# Apple JWKS cache: keyed by kid, 1-hour TTL.
_jwks_cache: Dict[str, dict] = {}
_jwks_fetched_at: float = 0.0
_JWKS_TTL = 3600.0
_jwks_lock = threading.Lock()

APPLE_JWKS_URL = "https://appleid.apple.com/auth/keys"
APPLE_ISSUER = "https://appleid.apple.com"
APPLE_CLIENT_ID = "il.co.hobbylab.app"

# Facebook JWKS cache: keyed by kid, 1-hour TTL.
_fb_jwks_cache: Dict[str, dict] = {}
_fb_jwks_fetched_at: float = 0.0
_fb_jwks_last_force_refresh: float = 0.0  # rate-limit force-refreshes
_fb_jwks_lock = threading.Lock()

FACEBOOK_JWKS_URL = "https://www.facebook.com/.well-known/oauth/openid/jwks/"
FACEBOOK_ISSUER = "https://www.facebook.com"
_FB_JWKS_MIN_FORCE_REFRESH_INTERVAL = 60.0  # prevent JWKS flooding via crafted kid values

# TTL for server-issued nonces (Facebook Limited Login).
_NONCE_TTL = 300.0  # 5 minutes


def _get_client_ip(request: Request) -> str:
    """Return the best-available client IP for rate limiting.

    TRUST_PROXY_DEPTH=0 (default, local/direct):
        Returns request.client.host (the socket-level peer address).
        All forwarded headers are ignored — no spoofing possible.

    TRUST_PROXY_DEPTH >= 1 (Railway and similar platforms):
        1. X-Real-IP — preferred; Railway's public ingress overwrites this
           header with the actual client IP, discarding any client-supplied
           value.  Stable across Railway's internal IP rotation.
        2. X-Forwarded-For — fallback; take the entry at index [-depth],
           which is the IP added by the depth-th nearest trusted proxy.
           Handles both append-style (index math) and overwrite-style
           (single-entry) proxies correctly.
        3. request.client.host — final fallback when neither header is set.
    """
    if _TRUST_PROXY_DEPTH <= 0:
        return request.client.host if request.client else "unknown"

    # 1. X-Real-IP: set (not appended) by Railway's public ingress.
    real_ip = (request.headers.get("X-Real-IP") or "").strip()
    if real_ip:
        return real_ip

    # 2. X-Forwarded-For: proxy appends; take the TRUST_PROXY_DEPTH-th entry
    #    from the right (the one added by the nearest trusted proxy).
    xff = request.headers.get("X-Forwarded-For", "")
    if xff:
        entries = [e.strip() for e in xff.split(",") if e.strip()]
        if entries:
            # Clamp to the leftmost entry when the chain is shorter than depth.
            idx = max(0, len(entries) - _TRUST_PROXY_DEPTH)
            return entries[idx]

    return request.client.host if request.client else "unknown"


def _check_login_rate_limit(ip: str, db: Session) -> None:
    db_check_rate_limit(
        db,
        key=f"login:{ip}",
        limit=_LOGIN_RATE_LIMIT,
        window=_LOGIN_RATE_WINDOW,
        detail="Too many login attempts. Try again later.",
    )


def _check_refresh_rate_limit(ip: str, db: Session) -> None:
    db_check_rate_limit(
        db,
        key=f"refresh:{ip}",
        limit=_REFRESH_RATE_LIMIT,
        window=_REFRESH_RATE_WINDOW,
        detail="Too many refresh attempts. Try again later.",
    )


# ── Apple JWKS cache ───────────────────────────────────────────────────────────

def _get_apple_jwks() -> Dict[str, dict]:
    """Fetch Apple JWKS and cache by kid with a 1-hour TTL."""
    import httpx
    global _jwks_fetched_at

    with _jwks_lock:
        now = time.monotonic()
        if _jwks_cache and (now - _jwks_fetched_at) < _JWKS_TTL:
            return dict(_jwks_cache)

    try:
        resp = httpx.get(APPLE_JWKS_URL, timeout=10)
    except httpx.RequestError as e:
        logger.warning("apple_jwks_unreachable | error=%s", e)
        with _jwks_lock:
            if _jwks_cache:
                return dict(_jwks_cache)
        raise HTTPException(status_code=502, detail="Could not reach Apple authentication service")

    if resp.status_code != 200:
        with _jwks_lock:
            if _jwks_cache:
                return dict(_jwks_cache)
        raise HTTPException(status_code=502, detail="Failed to fetch Apple public keys")

    new_keys = {k["kid"]: k for k in resp.json().get("keys", [])}

    with _jwks_lock:
        _jwks_cache.clear()
        _jwks_cache.update(new_keys)
        _jwks_fetched_at = time.monotonic()

    return new_keys


def _get_apple_public_key(kid: str) -> dict:
    """Return the Apple JWK for the given kid; refresh cache once on unknown kid."""
    global _jwks_fetched_at
    keys = _get_apple_jwks()
    if kid in keys:
        return keys[kid]
    with _jwks_lock:
        _jwks_fetched_at = 0.0
    keys = _get_apple_jwks()
    if kid not in keys:
        raise HTTPException(status_code=401, detail="Invalid credentials")
    return keys[kid]


# ── Facebook JWKS cache ────────────────────────────────────────────────────────

def _get_facebook_jwks() -> Dict[str, dict]:
    """Fetch Facebook JWKS and cache by kid with a 1-hour TTL."""
    import httpx
    global _fb_jwks_fetched_at

    with _fb_jwks_lock:
        now = time.monotonic()
        if _fb_jwks_cache and (now - _fb_jwks_fetched_at) < _JWKS_TTL:
            return dict(_fb_jwks_cache)

    try:
        resp = httpx.get(FACEBOOK_JWKS_URL, timeout=10)
    except httpx.RequestError as e:
        logger.warning("facebook_jwks_unreachable | error=%s", e)
        with _fb_jwks_lock:
            if _fb_jwks_cache:
                return dict(_fb_jwks_cache)
        raise HTTPException(status_code=502, detail="Could not reach Facebook authentication service")

    if resp.status_code != 200:
        with _fb_jwks_lock:
            if _fb_jwks_cache:
                return dict(_fb_jwks_cache)
        raise HTTPException(status_code=502, detail="Failed to fetch Facebook public keys")

    new_keys = {k["kid"]: k for k in resp.json().get("keys", [])}

    with _fb_jwks_lock:
        _fb_jwks_cache.clear()
        _fb_jwks_cache.update(new_keys)
        _fb_jwks_fetched_at = time.monotonic()

    return new_keys


def _get_facebook_public_key(kid: str) -> dict:
    """Return the Facebook JWK for the given kid; force-refresh once on unknown kid.

    Force-refreshes are rate-limited to _FB_JWKS_MIN_FORCE_REFRESH_INTERVAL seconds
    to prevent JWKS endpoint flooding via tokens with crafted kid values.
    """
    global _fb_jwks_fetched_at, _fb_jwks_last_force_refresh
    keys = _get_facebook_jwks()
    if kid in keys:
        return keys[kid]

    with _fb_jwks_lock:
        now = time.monotonic()
        if now - _fb_jwks_last_force_refresh < _FB_JWKS_MIN_FORCE_REFRESH_INTERVAL:
            raise HTTPException(status_code=401, detail="Invalid credentials")
        _fb_jwks_fetched_at = 0.0
        _fb_jwks_last_force_refresh = now

    keys = _get_facebook_jwks()
    if kid not in keys:
        raise HTTPException(status_code=401, detail="Invalid credentials")
    return keys[kid]


# ── Nonce management (Facebook Limited Login) ──────────────────────────────────
# Nonces are stored in PostgreSQL so they survive worker restarts and are
# shared across all processes/instances.  Single-use consumption uses
# SELECT...FOR UPDATE + DELETE to be atomic under concurrent workers.

def _issue_nonce(db: Session) -> str:
    """Generate a server-issued nonce, persist it in the DB, and return the raw value.

    Uses token_hex (hex-only alphabet) because Facebook's LoginConfiguration
    rejects nonces containing non-alphanumeric characters such as '-' or '_'.
    Prunes expired nonces on each call for bounded table size.
    """
    import secrets
    from datetime import datetime, timedelta
    from app.models.facebook_nonce import FacebookNonce

    nonce = secrets.token_hex(32)  # 64 lowercase hex chars — always alphanumeric
    expiry = datetime.utcnow() + timedelta(seconds=_NONCE_TTL)

    # Prune expired entries (index on expires_at keeps this fast)
    db.query(FacebookNonce).filter(FacebookNonce.expires_at < datetime.utcnow()).delete()

    db.add(FacebookNonce(nonce=nonce, expires_at=expiry))
    db.commit()
    return nonce


def _consume_nonce(db: Session, raw_nonce: str) -> bool:
    """Atomically consume a nonce. Returns True iff it existed, was unexpired, and not yet used.

    SELECT...FOR UPDATE + DELETE ensures only one worker succeeds for a given nonce,
    providing multi-instance replay protection.
    """
    from datetime import datetime
    from app.models.facebook_nonce import FacebookNonce

    row = (
        db.query(FacebookNonce)
        .filter(
            FacebookNonce.nonce == raw_nonce,
            FacebookNonce.expires_at > datetime.utcnow(),
        )
        .with_for_update()
        .first()
    )
    if not row:
        return False
    db.delete(row)
    db.commit()
    return True


# ── Token validation helpers ───────────────────────────────────────────────────

def _validate_facebook_token(access_token: str, ip: str = "unknown") -> dict:
    """Validate a Facebook access token using debug_token then /me.

    Verifies is_valid and app_id match before accepting the token.
    """
    import httpx

    app_id = os.getenv("FACEBOOK_APP_ID", "")
    app_secret = os.getenv("FACEBOOK_APP_SECRET", "")

    if not app_id or not app_secret:
        raise HTTPException(status_code=500, detail="Facebook login not configured on server")

    try:
        debug_resp = httpx.get(
            "https://graph.facebook.com/debug_token",
            params={"input_token": access_token, "access_token": f"{app_id}|{app_secret}"},
            timeout=10,
        )
    except httpx.RequestError as e:
        logger.warning("facebook_debug_token_unreachable | ip=%s | error=%s", ip, e)
        raise HTTPException(status_code=502, detail="Could not reach Facebook API")

    if debug_resp.status_code != 200:
        raise HTTPException(status_code=401, detail="Invalid Facebook access token")

    debug_data = debug_resp.json().get("data", {})
    if not debug_data.get("is_valid"):
        raise HTTPException(status_code=401, detail="Invalid Facebook access token")
    if str(debug_data.get("app_id", "")) != str(app_id):
        logger.warning("facebook_token_wrong_app | ip=%s | token_app_id=%s", ip, debug_data.get("app_id"))
        raise HTTPException(status_code=401, detail="Invalid Facebook access token")

    expires_at = int(debug_data.get("expires_at", 0))
    if expires_at > 0 and expires_at < int(time.time()):
        logger.warning("facebook_token_expired | ip=%s | expires_at=%s", ip, expires_at)
        raise HTTPException(status_code=401, detail="Invalid Facebook access token")

    token_user_id = str(debug_data.get("user_id", ""))

    try:
        me_resp = httpx.get(
            "https://graph.facebook.com/me",
            params={"fields": "id,name,email", "access_token": access_token},
            timeout=10,
        )
    except httpx.RequestError as e:
        logger.warning("facebook_api_unreachable | ip=%s | error=%s", ip, e)
        raise HTTPException(status_code=502, detail="Could not reach Facebook API")

    if me_resp.status_code != 200:
        raise HTTPException(status_code=401, detail="Invalid Facebook access token")

    me_data = me_resp.json()
    if "error" in me_data:
        raise HTTPException(status_code=401, detail="Invalid Facebook access token")

    if token_user_id and str(me_data.get("id", "")) != token_user_id:
        logger.warning("facebook_token_id_mismatch | ip=%s", ip)
        raise HTTPException(status_code=401, detail="Invalid Facebook access token")

    return me_data


def _validate_facebook_limited_token(
    id_token: str,
    raw_nonce: str,
    ip: str = "unknown",
    db: Session = None,
) -> dict:
    """Validate a Facebook Limited Login JWT (OIDC, RS256) and return {id, name, email}.

    Validation order:
      1. Nonce consumed from DB (single-use, multi-instance replay protection)
      2. JWT header: alg must be RS256, kid must be present
      3. RS256 signature + iss + aud + exp verified by jose
      4. sub, nonce claims present and correct (sha256(raw_nonce) == JWT.nonce)
    """
    import hashlib
    from jose import jwt as jose_jwt, JWTError

    if not raw_nonce:
        raise HTTPException(status_code=400, detail="Nonce is required for Limited Login")
    if db is None:
        raise HTTPException(status_code=500, detail="Internal configuration error")

    # 1. Consume nonce atomically — rejects replays and forged nonces
    if not _consume_nonce(db, raw_nonce):
        logger.warning("facebook_limited_nonce_invalid | ip=%s", ip)
        raise HTTPException(status_code=401, detail="Invalid credentials")

    app_id = os.getenv("FACEBOOK_APP_ID", "")
    if not app_id:
        raise HTTPException(status_code=500, detail="Facebook login not configured on server")

    # 2. Inspect header before trusting any JWKS lookup
    try:
        header = jose_jwt.get_unverified_header(id_token)
    except JWTError as e:
        logger.warning("facebook_limited_token_invalid_header | ip=%s | error=%s", ip, e)
        raise HTTPException(status_code=401, detail="Invalid credentials")

    if header.get("alg") != "RS256":
        logger.warning("facebook_limited_token_wrong_alg | ip=%s | alg=%s", ip, header.get("alg"))
        raise HTTPException(status_code=401, detail="Invalid credentials")

    kid = header.get("kid")
    if not kid:
        raise HTTPException(status_code=401, detail="Invalid credentials")

    public_key = _get_facebook_public_key(kid)

    # 3. Verify RS256 signature, iss (jose rejects missing iss when issuer= is set),
    #    aud value (jose validates it when present), and exp value (jose validates it
    #    when present).  jose does NOT reject tokens where aud or exp are absent —
    #    we add explicit presence checks in step 4.
    try:
        claims = jose_jwt.decode(
            id_token,
            public_key,
            algorithms=["RS256"],
            audience=app_id,
            issuer=FACEBOOK_ISSUER,
        )
    except JWTError as e:
        logger.warning("facebook_limited_token_validation_failed | ip=%s | error=%s", ip, e)
        raise HTTPException(status_code=401, detail="Invalid credentials")

    # 4. Mandatory claim presence checks.
    #    jose enforces iss (rejects missing), validates aud/exp values when present,
    #    but silently accepts tokens where aud or exp claims are entirely absent.
    #    Facebook Limited Login tokens MUST carry aud and exp; reject if either is missing.
    if not claims.get("exp"):
        logger.warning("facebook_limited_token_missing_exp | ip=%s", ip)
        raise HTTPException(status_code=401, detail="Invalid credentials")

    if not claims.get("aud"):
        logger.warning("facebook_limited_token_missing_aud | ip=%s", ip)
        raise HTTPException(status_code=401, detail="Invalid credentials")

    sub = claims.get("sub", "")
    if not sub:
        logger.warning("facebook_limited_token_missing_sub | ip=%s", ip)
        raise HTTPException(status_code=401, detail="Invalid credentials")

    token_nonce_claim = claims.get("nonce")
    if not token_nonce_claim:
        logger.warning("facebook_limited_token_missing_nonce | ip=%s", ip)
        raise HTTPException(status_code=401, detail="Invalid credentials")

    if token_nonce_claim != hashlib.sha256(raw_nonce.encode()).hexdigest():
        logger.warning("facebook_limited_nonce_mismatch | ip=%s", ip)
        raise HTTPException(status_code=401, detail="Invalid credentials")

    return {
        "id": sub,
        "name": claims.get("name", ""),
        "email": claims.get("email", ""),
    }


def _validate_apple_token(id_token: str, ip: str = "unknown", nonce: str = "") -> dict:
    """Validate an Apple identity token and return its claims.

    nonce is the raw random nonce generated by the client.  The backend verifies
    sha256(nonce) == claims["nonce"], binding the token to this specific request
    and preventing replay of a stolen Apple ID token.  A nonce is always required.
    """
    import hashlib
    from jose import jwt as jose_jwt, JWTError

    try:
        header = jose_jwt.get_unverified_header(id_token)
    except JWTError as e:
        logger.warning("apple_token_invalid_header | ip=%s | error=%s", ip, e)
        raise HTTPException(status_code=401, detail="Invalid credentials")

    kid = header.get("kid")
    if not kid:
        raise HTTPException(status_code=401, detail="Invalid credentials")

    public_key = _get_apple_public_key(kid)

    try:
        claims = jose_jwt.decode(
            id_token,
            public_key,
            algorithms=["RS256"],
            audience=APPLE_CLIENT_ID,
            issuer=APPLE_ISSUER,
        )
    except JWTError as e:
        logger.warning("apple_token_validation_failed | ip=%s | error=%s", ip, e)
        raise HTTPException(status_code=401, detail="Invalid credentials")

    # Nonce validation is mandatory: the client always generates a secure random nonce,
    # passes its sha256 hash to Apple, and sends the raw nonce here.  Apple embeds the
    # hash in the token's "nonce" claim.  We verify the round-trip to prevent replay.
    if not nonce:
        raise HTTPException(status_code=400, detail="Apple nonce is required")
    token_nonce = claims.get("nonce")
    if not token_nonce:
        raise HTTPException(status_code=400, detail="Apple token missing nonce claim")
    expected = hashlib.sha256(nonce.encode()).hexdigest()
    if token_nonce != expected:
        raise HTTPException(status_code=400, detail="Apple nonce mismatch")

    return claims


# ── Provider-based account lookup / creation ───────────────────────────────────

def _get_or_create_user_by_provider(
    db: Session,
    provider: str,
    provider_user_id: str,
    provider_email: str,
    name: str,
) -> User:
    """Look up a user by provider identity (never email alone).

    1. Primary lookup by (provider, provider_user_id) in user_auth_providers.
    2. Migration compat: if no row found, check by email for pre-migration users
       with no UserAuthProvider row yet.
    3. New user: create User + UserAuthProvider atomically with IntegrityError retry.
    """
    # 1. Canonical lookup
    auth_prov = (
        db.query(UserAuthProvider)
        .filter(
            UserAuthProvider.provider == provider,
            UserAuthProvider.provider_user_id == provider_user_id,
        )
        .with_for_update()
        .first()
    )
    if auth_prov:
        # Update provider_email if the provider reports a changed address.
        # The users.email field is NOT changed — it is the account's stable identifier.
        if provider_email and auth_prov.provider_email != provider_email:
            auth_prov.provider_email = provider_email
            db.commit()
        return auth_prov.user

    # 2. Migration path: existing user without a UserAuthProvider row yet
    email_for_new_user = provider_email
    if provider_email:
        existing = db.query(User).filter(User.email == provider_email).first()
        if existing:
            if existing.password_hash is not None:
                raise HTTPException(status_code=403, detail="Account registered with a different provider")

            if existing.status == "deleted":
                # The account was deleted; allow a completely fresh registration.
                # Lazily anonymize the email for accounts deleted before the fix
                # so the email is free for the new account created in step 3.
                if not (existing.email or "").startswith("deleted_"):
                    existing.email = f"deleted_{existing.id}@deleted.local"
                    db.flush()
                # fall through to step 3 — do NOT backfill the provider onto the
                # deleted account; the new account gets a new row and a new ID.
            else:
                # Only backfill if the user has no other provider already linked.
                # If another provider is linked, they're a different person — create a new account.
                other_prov = (
                    db.query(UserAuthProvider)
                    .filter(
                        UserAuthProvider.user_id == existing.id,
                        UserAuthProvider.provider != provider,
                    )
                    .first()
                )
                if other_prov is None:
                    try:
                        ap = UserAuthProvider(
                            user_id=existing.id,
                            provider=provider,
                            provider_user_id=provider_user_id,
                            provider_email=provider_email,
                        )
                        db.add(ap)
                        db.commit()
                        return existing
                    except IntegrityError:
                        db.rollback()
                        auth_prov = (
                            db.query(UserAuthProvider)
                            .filter(
                                UserAuthProvider.provider == provider,
                                UserAuthProvider.provider_user_id == provider_user_id,
                            )
                            .first()
                        )
                        if auth_prov:
                            return auth_prov.user
                        return existing
                else:
                    # Different person owns this email — fall through to new account with fallback email
                    email_for_new_user = ""

    # 3. Brand new user
    email = email_for_new_user if email_for_new_user else f"{provider}_{provider_user_id}@noemail.local"
    try:
        user = User(email=email, name=name or email.split("@")[0], password_hash=None)
        db.add(user)
        db.flush()
        ap = UserAuthProvider(
            user_id=user.id,
            provider=provider,
            provider_user_id=provider_user_id,
            provider_email=provider_email if provider_email else None,
        )
        db.add(ap)
        db.commit()
        db.refresh(user)
    except IntegrityError:
        db.rollback()
        auth_prov = (
            db.query(UserAuthProvider)
            .filter(
                UserAuthProvider.provider == provider,
                UserAuthProvider.provider_user_id == provider_user_id,
            )
            .first()
        )
        if auth_prov:
            return auth_prov.user
        raise HTTPException(status_code=500, detail="Account creation conflict. Please try again.")

    return user


# ── Request models ─────────────────────────────────────────────────────────────

class GoogleLoginRequest(BaseModel):
    id_token: str


class FacebookLoginRequest(BaseModel):
    # Classic Login (OAuth 2.0 access token) — backward-compatible default
    access_token: Optional[str] = None
    # Limited Login (OIDC JWT, iOS only)
    token_type: Optional[str] = None  # "classic" | "limited"
    id_token: Optional[str] = None
    nonce: Optional[str] = None


class AppleLoginRequest(BaseModel):
    id_token: str
    nonce: str  # raw nonce from client; backend verifies sha256(nonce) == token.nonce


class RefreshRequest(BaseModel):
    refresh_token: str


# ── Endpoints ──────────────────────────────────────────────────────────────────

@router.post("/auth/refresh")
def refresh_tokens(request: Request, payload: RefreshRequest, db: Session = Depends(get_db)):
    """Exchange a valid refresh token for a new access token and rotated refresh token."""
    _check_refresh_rate_limit(_get_client_ip(request), db)
    user = decode_refresh_token(payload.refresh_token, db)
    tv = user.token_version or 0
    return {
        "access_token": create_access_token({"user_id": user.id, "tv": tv}),
        "refresh_token": create_refresh_token({"user_id": user.id, "tv": tv}),
        "token_type": "bearer",
    }


@router.post("/auth/google-login")
def google_login(request: Request, payload: GoogleLoginRequest, db: Session = Depends(get_db)):
    ip = _get_client_ip(request)
    _check_login_rate_limit(ip, db)

    from google.oauth2 import id_token as google_id_token
    from google.auth.transport import requests as google_requests

    client_ids = [cid.strip() for cid in os.getenv("GOOGLE_CLIENT_ID", "").split(",") if cid.strip()]
    if not client_ids:
        raise HTTPException(status_code=500, detail="Google login not configured on server")

    try:
        id_info = google_id_token.verify_oauth2_token(
            payload.id_token,
            google_requests.Request(),
            client_ids,
        )
    except ValueError as e:
        logger.warning("google_token_validation_failed | ip=%s | error=%s", ip, e)
        raise HTTPException(status_code=401, detail="Invalid credentials")

    if id_info.get("email_verified") is not True:
        raise HTTPException(status_code=400, detail="Google account email is not verified")

    email: str = id_info.get("email", "")
    name: str = id_info.get("name") or email.split("@")[0]
    google_sub: str = id_info.get("sub", "")

    if not email:
        raise HTTPException(status_code=400, detail="Google token did not include an email address")

    user = _get_or_create_user_by_provider(db, "google", google_sub, email, name)

    if user.status != "active":
        raise HTTPException(status_code=403, detail="Account is not active")

    tv = user.token_version or 0
    return {
        "access_token": create_access_token({"user_id": user.id, "tv": tv}),
        "refresh_token": create_refresh_token({"user_id": user.id, "tv": tv}),
        "token_type": "bearer",
    }


@router.get("/auth/facebook-nonce")
def get_facebook_nonce(request: Request, db: Session = Depends(get_db)):
    """Issue a server-side nonce for use with Facebook Limited Login.

    Rate-limited via the shared login rate limiter — getting a nonce is a
    precursor to a login attempt, so the same IP-based limit applies.
    """
    _check_login_rate_limit(_get_client_ip(request), db)
    return {"nonce": _issue_nonce(db)}


@router.post("/auth/facebook-login")
def facebook_login(request: Request, payload: FacebookLoginRequest, db: Session = Depends(get_db)):
    ip = _get_client_ip(request)
    _check_login_rate_limit(ip, db)

    if payload.token_type not in (None, "classic", "limited"):
        raise HTTPException(status_code=400, detail="Invalid token_type")

    if payload.token_type == "limited":
        if not payload.id_token or not payload.nonce:
            raise HTTPException(status_code=400, detail="id_token and nonce are required for Limited Login")
        data = _validate_facebook_limited_token(payload.id_token, payload.nonce, ip, db)
    else:
        if not payload.access_token:
            raise HTTPException(status_code=400, detail="access_token is required")
        data = _validate_facebook_token(payload.access_token, ip)

    email: str = data.get("email", "")
    name: str = data.get("name") or ""
    facebook_id: str = data.get("id", "")

    user = _get_or_create_user_by_provider(db, "facebook", facebook_id, email, name)

    if user.status != "active":
        raise HTTPException(status_code=403, detail="Account is not active")

    tv = user.token_version or 0
    return {
        "access_token": create_access_token({"user_id": user.id, "tv": tv}),
        "refresh_token": create_refresh_token({"user_id": user.id, "tv": tv}),
        "token_type": "bearer",
    }


@router.post("/auth/apple-login")
def apple_login(request: Request, payload: AppleLoginRequest, db: Session = Depends(get_db)):
    ip = _get_client_ip(request)
    _check_login_rate_limit(ip, db)

    claims = _validate_apple_token(payload.id_token, ip, nonce=payload.nonce)

    apple_sub: str = claims.get("sub", "")
    if not apple_sub:
        raise HTTPException(status_code=400, detail="Apple token missing sub claim")

    email: str = claims.get("email", "")
    # email_verified may be a bool or the string "true"/"false".
    # Absent claim is treated as unverified (do not default to True).
    email_verified = claims.get("email_verified")
    if email_verified is not True and email_verified != "true":
        email = ""

    name: str = email.split("@")[0] if email else f"apple_{apple_sub[:8]}"

    user = _get_or_create_user_by_provider(db, "apple", apple_sub, email, name)

    if user.status != "active":
        raise HTTPException(status_code=403, detail="Account is not active")

    tv = user.token_version or 0
    return {
        "access_token": create_access_token({"user_id": user.id, "tv": tv}),
        "refresh_token": create_refresh_token({"user_id": user.id, "tv": tv}),
        "token_type": "bearer",
    }
