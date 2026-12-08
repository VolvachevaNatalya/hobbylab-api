"""
Unit and integration tests for _get_client_ip() in app/api/auth.py.

Unit tests use a lightweight mock Request and monkeypatch to control
_TRUST_PROXY_DEPTH without restarting the interpreter.

Integration tests exercise the full rate-limiting pipeline through the
TestClient to verify that X-Real-IP headers are respected (depth=1 is set
by conftest.py) and that requests with different IPs land in separate buckets.
"""
import pytest
from unittest.mock import MagicMock

import app.api.auth as _auth_mod
from app.api.auth import _get_client_ip, _LOGIN_RATE_LIMIT


# ── Helpers ───────────────────────────────────────────────────────────────────

def _make_request(*, real_ip: str = "", xff: str = "", socket_host: str = "10.0.0.1"):
    """Return a minimal mock Request with configurable header/socket values."""
    req = MagicMock()
    req.client = MagicMock()
    req.client.host = socket_host

    def _header_get(name, default=""):
        m = {"X-Real-IP": real_ip, "X-Forwarded-For": xff}
        return m.get(name, default)

    req.headers.get = _header_get
    return req


def _make_no_client_request(*, real_ip: str = "", xff: str = ""):
    """Return a mock Request where request.client is None."""
    req = _make_request(real_ip=real_ip, xff=xff)
    req.client = None
    return req


# ── Unit tests: depth=0 ───────────────────────────────────────────────────────

def test_depth0_uses_socket_ip(monkeypatch):
    """depth=0: socket address is returned; forwarded headers are ignored."""
    monkeypatch.setattr(_auth_mod, "_TRUST_PROXY_DEPTH", 0)
    req = _make_request(real_ip="1.2.3.4", xff="5.6.7.8", socket_host="10.0.0.5")
    assert _get_client_ip(req) == "10.0.0.5"


def test_depth0_ignores_real_ip(monkeypatch):
    """depth=0: an X-Real-IP header from an attacker cannot override the socket IP."""
    monkeypatch.setattr(_auth_mod, "_TRUST_PROXY_DEPTH", 0)
    req = _make_request(real_ip="attacker-ip", socket_host="192.168.1.1")
    assert _get_client_ip(req) == "192.168.1.1"


def test_depth0_no_client_returns_unknown(monkeypatch):
    """depth=0 with no client object returns 'unknown'."""
    monkeypatch.setattr(_auth_mod, "_TRUST_PROXY_DEPTH", 0)
    req = _make_no_client_request()
    assert _get_client_ip(req) == "unknown"


# ── Unit tests: depth=1 ───────────────────────────────────────────────────────

def test_depth1_uses_real_ip(monkeypatch):
    """depth=1: X-Real-IP is the primary source."""
    monkeypatch.setattr(_auth_mod, "_TRUST_PROXY_DEPTH", 1)
    req = _make_request(real_ip="203.0.113.10", socket_host="172.16.0.1")
    assert _get_client_ip(req) == "203.0.113.10"


def test_depth1_real_ip_takes_priority_over_xff(monkeypatch):
    """depth=1: X-Real-IP wins when both X-Real-IP and X-Forwarded-For are present."""
    monkeypatch.setattr(_auth_mod, "_TRUST_PROXY_DEPTH", 1)
    req = _make_request(real_ip="1.2.3.4", xff="5.6.7.8, 9.10.11.12")
    assert _get_client_ip(req) == "1.2.3.4"


def test_depth1_falls_back_to_xff(monkeypatch):
    """depth=1: falls back to XFF[-1] when X-Real-IP is absent."""
    monkeypatch.setattr(_auth_mod, "_TRUST_PROXY_DEPTH", 1)
    req = _make_request(real_ip="", xff="203.0.113.10, 10.0.0.1")
    # XFF has 2 entries; depth=1 → index = max(0, 2-1) = 1 → "10.0.0.1"
    assert _get_client_ip(req) == "10.0.0.1"


def test_depth1_xff_single_entry(monkeypatch):
    """depth=1: single-entry XFF (Railway overwrite style) returns that entry."""
    monkeypatch.setattr(_auth_mod, "_TRUST_PROXY_DEPTH", 1)
    req = _make_request(real_ip="", xff="203.0.113.55")
    assert _get_client_ip(req) == "203.0.113.55"


def test_depth1_falls_back_to_socket_when_no_headers(monkeypatch):
    """depth=1: falls back to socket IP when neither X-Real-IP nor XFF is set."""
    monkeypatch.setattr(_auth_mod, "_TRUST_PROXY_DEPTH", 1)
    req = _make_request(real_ip="", xff="", socket_host="10.0.0.9")
    assert _get_client_ip(req) == "10.0.0.9"


def test_depth1_no_client_no_headers_returns_unknown(monkeypatch):
    """depth=1: no client and no headers → 'unknown'."""
    monkeypatch.setattr(_auth_mod, "_TRUST_PROXY_DEPTH", 1)
    req = _make_no_client_request(real_ip="", xff="")
    assert _get_client_ip(req) == "unknown"


# ── Unit tests: depth=2 ───────────────────────────────────────────────────────

def test_depth2_xff_three_entries(monkeypatch):
    """depth=2 with a 3-entry XFF chain returns the entry at index len-2."""
    monkeypatch.setattr(_auth_mod, "_TRUST_PROXY_DEPTH", 2)
    # client=A → proxy1 appends A → proxy2 appends proxy1's IP
    # XFF: "client_ip, proxy1_ip, proxy2_ip" → depth=2 → idx = max(0, 3-2) = 1
    req = _make_request(real_ip="", xff="203.0.113.1, 10.0.0.1, 10.0.0.2")
    assert _get_client_ip(req) == "10.0.0.1"


def test_depth2_xff_shorter_chain_clamps_to_leftmost(monkeypatch):
    """depth=2 when XFF has only 1 entry clamps to index 0 (leftmost)."""
    monkeypatch.setattr(_auth_mod, "_TRUST_PROXY_DEPTH", 2)
    req = _make_request(real_ip="", xff="203.0.113.99")
    assert _get_client_ip(req) == "203.0.113.99"


def test_depth2_real_ip_still_takes_priority(monkeypatch):
    """depth=2: X-Real-IP always wins over XFF regardless of depth."""
    monkeypatch.setattr(_auth_mod, "_TRUST_PROXY_DEPTH", 2)
    req = _make_request(real_ip="99.1.2.3", xff="1.1.1.1, 2.2.2.2, 3.3.3.3")
    assert _get_client_ip(req) == "99.1.2.3"


# ── Integration tests ─────────────────────────────────────────────────────────
# These use the full TestClient stack. conftest.py sets TRUST_PROXY_DEPTH=1,
# so X-Real-IP headers are trusted exactly as in a Railway deployment.

def test_rate_limit_isolated_per_ip(client):
    """Requests from two different X-Real-IPs land in independent rate-limit buckets."""
    ip_a = "203.0.113.10"
    ip_b = "203.0.113.20"

    # Exhaust ip_a's bucket.
    for _ in range(_LOGIN_RATE_LIMIT):
        client.post(
            "/auth/google-login",
            json={"id_token": "fake"},
            headers={"X-Real-IP": ip_a},
        )

    blocked = client.post(
        "/auth/google-login",
        json={"id_token": "fake"},
        headers={"X-Real-IP": ip_a},
    )
    assert blocked.status_code == 429

    # ip_b must still be allowed.
    allowed = client.post(
        "/auth/google-login",
        json={"id_token": "fake"},
        headers={"X-Real-IP": ip_b},
    )
    assert allowed.status_code != 429


def test_depth1_different_real_ips_different_buckets(client):
    """Changing X-Real-IP between requests routes to a fresh bucket each time."""
    ips = [f"203.0.113.{i}" for i in range(1, _LOGIN_RATE_LIMIT + 1)]
    for ip in ips:
        resp = client.post(
            "/auth/google-login",
            json={"id_token": "fake"},
            headers={"X-Real-IP": ip},
        )
        # Each IP is fresh — none should be rate-limited on its first attempt.
        assert resp.status_code != 429, f"Unexpected 429 for {ip}"
