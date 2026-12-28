"""API authentication, signed session tokens, CSRF protection, and login rate limiting.

Supports single-manager deployment via ``AUTH_USERNAME`` + ``AUTH_PASSWORD_HASH``
(or ``AUTH_PASSWORD`` for local dev setup only) and multi-user expansion via
``AUTH_USERS_JSON``.

Deployment note:
    Token revocation and login rate-limiting state are stored in process memory.
    Only **one backend worker process** is supported for the initial deployment
    (e.g., ``uvicorn backend.app:app --workers 1``).

Generate a scrypt password hash with::

    python -m backend.auth --hash-password
"""

from __future__ import annotations

import base64
import getpass
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import sys
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Deque, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from fastapi import HTTPException, Request, Response, status

from backend.dependencies import get_allowed_origins

logger = logging.getLogger("rbi_monitor.auth")

SESSION_COOKIE_NAME = "rbi_session"
CSRF_COOKIE_NAME = "rbi_csrf"
CSRF_HEADER_NAME = "x-csrf-token"

MIN_SESSION_SECRET_LENGTH = 32
DEFAULT_SESSION_TTL_SECONDS = 28800  # 8 hours
MAX_SESSION_TTL_SECONDS = 86400  # 24 hours
MIN_SESSION_TTL_SECONDS = 300  # 5 minutes
MAX_RATE_LIMIT_KEYS = 10000

_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_PUBLIC_PATHS = frozenset({
    "/api/health",
    "/api/auth/login",
    "/api/auth/logout",
    "/api/auth/session",
})
_DEV_DOC_PATHS = frozenset({"/docs", "/redoc", "/openapi.json"})

# Process-local fallback secret when AUTH_SESSION_SECRET is not set (dev/test ONLY)
_EPHEMERAL_SECRET = secrets.token_hex(32)
# In-memory revoked JTIs mapped to their expiry unix timestamp (single-worker deployment)
_REVOKED_JTIS: Dict[str, int] = {}
_REVOKE_LOCK = threading.Lock()
_DUMMY_PASSWORD_HASH: Optional[str] = None


@dataclass(frozen=True)
class AuthenticatedUser:
    """Verified user identity extracted from a session token."""

    username: str
    role: str
    jti: str
    expires_at: int
    auth_method: str  # "cookie" | "bearer"


def hash_password(password: str, salt: Optional[bytes] = None) -> str:
    """Hash a plaintext password using stdlib scrypt with a random 16-byte salt."""
    raw_salt = salt if salt is not None else secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=raw_salt,
        n=2**14,
        r=8,
        p=1,
        dklen=32,
    )
    return f"scrypt${raw_salt.hex()}${derived.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a password against a ``scrypt$<salt>$<hash>`` digest in constant time."""
    if not password or not stored_hash:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 3 or parts[0] != "scrypt":
        return False
    try:
        salt = bytes.fromhex(parts[1])
        expected = bytes.fromhex(parts[2])
    except ValueError:
        return False
    candidate = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=2**14,
        r=8,
        p=1,
        dklen=len(expected),
    )
    return hmac.compare_digest(candidate, expected)


def _get_dummy_hash() -> str:
    """Lazy-init dummy scrypt hash to equalize timing when a username does not exist."""
    global _DUMMY_PASSWORD_HASH
    if _DUMMY_PASSWORD_HASH is None:
        _DUMMY_PASSWORD_HASH = hash_password(secrets.token_hex(16))
    return _DUMMY_PASSWORD_HASH


def is_production_env() -> bool:
    """Return True when APP_ENV / ENVIRONMENT indicates production."""
    env = (os.getenv("APP_ENV") or os.getenv("ENVIRONMENT") or "development").strip().lower()
    return env in ("production", "prod")


def is_auth_enabled() -> bool:
    """Determine whether API authentication is enforced.

    - Explicitly controlled via ``AUTH_ENABLED=true|false``.
    - Defaults to ``True`` in production (fail-closed) and ``False`` in local dev/test.
    """
    raw = os.getenv("AUTH_ENABLED")
    if raw is not None and raw.strip() != "":
        return raw.strip().lower() in ("1", "true", "yes", "on")
    return is_production_env()


def _is_secure_cookie() -> bool:
    return is_production_env() or (
        os.getenv("AUTH_COOKIE_SECURE", "").strip().lower() in ("1", "true", "yes")
    )


def _get_session_secret() -> bytes:
    configured = os.getenv("AUTH_SESSION_SECRET", "").strip()
    if configured:
        if is_production_env() and len(configured) < MIN_SESSION_SECRET_LENGTH:
            raise RuntimeError(
                f"AUTH_SESSION_SECRET must be at least {MIN_SESSION_SECRET_LENGTH} characters in production."
            )
        return configured.encode("utf-8")
    if is_production_env():
        raise RuntimeError(
            "AUTH_SESSION_SECRET is required in production and cannot be empty."
        )
    return _EPHEMERAL_SECRET.encode("utf-8")


def _get_session_ttl_seconds() -> int:
    raw = os.getenv("AUTH_SESSION_TTL_SECONDS", str(DEFAULT_SESSION_TTL_SECONDS)).strip()
    try:
        return min(MAX_SESSION_TTL_SECONDS, max(MIN_SESSION_TTL_SECONDS, int(raw)))
    except ValueError:
        return DEFAULT_SESSION_TTL_SECONDS


def _load_users() -> Dict[str, Tuple[str, str]]:
    """Return mapping of username -> (scrypt_hash, role)."""
    users: Dict[str, Tuple[str, str]] = {}

    users_json = os.getenv("AUTH_USERS_JSON", "").strip()
    if users_json:
        try:
            parsed = json.loads(users_json)
            if isinstance(parsed, dict):
                for uname, entry in parsed.items():
                    clean_name = str(uname).strip()
                    if not clean_name:
                        continue
                    if isinstance(entry, str) and entry.startswith("scrypt$"):
                        users[clean_name] = (entry, "employee")
                    elif isinstance(entry, dict) and isinstance(entry.get("password_hash"), str):
                        if entry["password_hash"].startswith("scrypt$"):
                            users[clean_name] = (
                                entry["password_hash"],
                                str(entry.get("role") or "employee"),
                            )
        except json.JSONDecodeError:
            logger.error("Invalid AUTH_USERS_JSON configuration; ignoring multi-user map.")

    single_user = os.getenv("AUTH_USERNAME", "").strip()
    single_hash = os.getenv("AUTH_PASSWORD_HASH", "").strip()
    single_plain = os.getenv("AUTH_PASSWORD", "")
    if single_user:
        if single_hash:
            if single_hash.startswith("scrypt$"):
                users[single_user] = (single_hash, "admin")
            else:
                logger.error("AUTH_PASSWORD_HASH must use the scrypt$ format; ignoring entry.")
        elif single_plain:
            if is_production_env():
                logger.error(
                    "Plaintext AUTH_PASSWORD is not permitted in production; configure AUTH_PASSWORD_HASH."
                )
            else:
                users[single_user] = (hash_password(single_plain), "admin")

    return users


def validate_auth_config() -> None:
    """Fail-closed validation of required authentication secrets in production."""
    if not (is_production_env() and is_auth_enabled()):
        return
    # Validates presence and minimum length of AUTH_SESSION_SECRET
    _get_session_secret()
    if os.getenv("AUTH_PASSWORD", "") and not os.getenv("AUTH_PASSWORD_HASH", "").strip():
        raise RuntimeError(
            "Plaintext AUTH_PASSWORD is not permitted in production; use AUTH_PASSWORD_HASH."
        )
    if not _load_users():
        raise RuntimeError(
            "No valid authentication users configured for production. "
            "Set AUTH_USERNAME + AUTH_PASSWORD_HASH or AUTH_USERS_JSON."
        )


def authenticate_credentials(username: str, password: str) -> Optional[Tuple[str, str]]:
    """Validate username/password and return ``(username, role)`` or ``None``."""
    clean_user = (username or "").strip()
    if not clean_user or not password:
        return None
    users = _load_users()
    entry = users.get(clean_user)
    if entry is None:
        # Equalize scrypt work factor to avoid timing-based username enumeration
        verify_password(password, _get_dummy_hash())
        return None
    stored_hash, role = entry
    if not verify_password(password, stored_hash):
        return None
    return (clean_user, role)


def _prune_revoked_locked(now: int) -> None:
    expired = [jti for jti, exp in _REVOKED_JTIS.items() if exp <= now]
    for jti in expired:
        _REVOKED_JTIS.pop(jti, None)


def create_session_token(username: str, role: str) -> Tuple[str, str, int]:
    """Create a signed HMAC-SHA256 session token. Returns ``(token, jti, expires_at)``."""
    now = int(time.time())
    expires_at = now + _get_session_ttl_seconds()
    jti = secrets.token_hex(16)
    payload = {
        "sub": username,
        "role": role,
        "iat": now,
        "exp": expires_at,
        "jti": jti,
    }
    payload_b64 = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":")).encode("utf-8")
    ).rstrip(b"=").decode("ascii")
    sig = hmac.new(_get_session_secret(), payload_b64.encode("ascii"), hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).rstrip(b"=").decode("ascii")
    return f"{payload_b64}.{sig_b64}", jti, expires_at


def verify_session_token(token: str, auth_method: str) -> Optional[AuthenticatedUser]:
    """Verify HMAC signature, expiration, and revocation status of a session token."""
    if not token or "." not in token:
        return None
    parts = token.split(".")
    if len(parts) != 2:
        return None
    payload_b64, sig_b64 = parts
    try:
        secret = _get_session_secret()
    except RuntimeError:
        return None
    expected_sig = hmac.new(
        secret, payload_b64.encode("ascii"), hashlib.sha256
    ).digest()
    expected_b64 = base64.urlsafe_b64encode(expected_sig).rstrip(b"=").decode("ascii")
    if not hmac.compare_digest(sig_b64, expected_b64):
        return None
    try:
        padded = payload_b64 + "=" * (-len(payload_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except Exception:
        return None
    now = int(time.time())
    iat = int(payload.get("iat") or 0)
    exp = int(payload.get("exp") or 0)
    jti = str(payload.get("jti") or "")
    sub = str(payload.get("sub") or "")
    role = str(payload.get("role") or "employee")
    if not sub or not jti or exp <= now or iat > now + 60:
        return None
    with _REVOKE_LOCK:
        _prune_revoked_locked(now)
        if jti in _REVOKED_JTIS:
            return None
    return AuthenticatedUser(
        username=sub,
        role=role,
        jti=jti,
        expires_at=exp,
        auth_method=auth_method,
    )


def revoke_token_jti(jti: str, expires_at: Optional[int] = None) -> None:
    """Revoke a token ID so it can no longer authenticate requests."""
    if not jti:
        return
    now = int(time.time())
    exp = expires_at if expires_at and expires_at > now else now + _get_session_ttl_seconds()
    with _REVOKE_LOCK:
        _prune_revoked_locked(now)
        _REVOKED_JTIS[jti] = exp


def reset_auth_runtime_state() -> None:
    """Clear revoked tokens and login rate limiter state (intended for tests)."""
    with _REVOKE_LOCK:
        _REVOKED_JTIS.clear()
    _login_rate_limiter.reset()


def generate_csrf_token(jti: str) -> str:
    """Generate an HMAC-signed CSRF token cryptographically bound to the session ``jti``."""
    nonce = secrets.token_hex(16)
    msg = f"csrf:{jti}:{nonce}".encode("utf-8")
    sig = hmac.new(_get_session_secret(), msg, hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).rstrip(b"=").decode("ascii")
    return f"{nonce}.{sig_b64}"


def verify_csrf_token(csrf_token: str, jti: str) -> bool:
    """Verify that a CSRF token has a valid HMAC signature bound to ``jti``."""
    if not csrf_token or not jti or "." not in csrf_token:
        return False
    parts = csrf_token.split(".")
    if len(parts) != 2:
        return False
    nonce, sig_b64 = parts
    if not nonce or not sig_b64:
        return False
    try:
        secret = _get_session_secret()
    except RuntimeError:
        return False
    msg = f"csrf:{jti}:{nonce}".encode("utf-8")
    expected_sig = hmac.new(secret, msg, hashlib.sha256).digest()
    expected_b64 = base64.urlsafe_b64encode(expected_sig).rstrip(b"=").decode("ascii")
    return hmac.compare_digest(sig_b64, expected_b64)


def extract_request_user(request: Request) -> Optional[AuthenticatedUser]:
    """Extract and verify authenticated user from Authorization Bearer header or cookie."""
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        bearer_token = auth_header[7:].strip()
        return verify_session_token(bearer_token, auth_method="bearer")
    cookie_token = request.cookies.get(SESSION_COOKIE_NAME)
    if cookie_token:
        return verify_session_token(cookie_token, auth_method="cookie")
    return None


def set_session_cookies(response: Response, token: str, csrf_token: str, max_age: int) -> None:
    """Attach HttpOnly session cookie and session-bound double-submit CSRF cookie."""
    secure_cookie = _is_secure_cookie()
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=max_age,
        httponly=True,
        samesite="lax",
        secure=secure_cookie,
        path="/",
    )
    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=csrf_token,
        max_age=max_age,
        httponly=False,
        samesite="lax",
        secure=secure_cookie,
        path="/",
    )


def clear_session_cookies(response: Response) -> None:
    """Clear session and CSRF cookies on logout with matching security attributes."""
    secure_cookie = _is_secure_cookie()
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=secure_cookie,
    )
    response.delete_cookie(
        key=CSRF_COOKIE_NAME,
        path="/",
        httponly=False,
        samesite="lax",
        secure=secure_cookie,
    )


def _normalize_origin(raw_url: str) -> Optional[str]:
    """Return lowercase ``scheme://netloc`` or ``None`` if invalid."""
    raw = (raw_url or "").strip()
    if not raw or raw.lower() == "null":
        return None
    parts = urlsplit(raw)
    if not parts.scheme or not parts.netloc:
        return None
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}"


def verify_origin_header(request: Request) -> bool:
    """Validate Origin (or Referer fallback) against allowed origins and request host."""
    origin_hdr = request.headers.get("origin")
    referer_hdr = request.headers.get("referer")
    candidate_raw = origin_hdr if origin_hdr is not None else referer_hdr
    if candidate_raw is None:
        return True

    candidate = _normalize_origin(candidate_raw)
    if candidate is None:
        return False

    allowed = {o.lower().rstrip("/") for o in get_allowed_origins()}
    request_origin = f"{request.url.scheme.lower()}://{request.url.netloc.lower()}"
    allowed.add(request_origin)

    host_hdr = request.headers.get("host", "").strip().lower()
    if host_hdr:
        allowed.add(f"{request.url.scheme.lower()}://{host_hdr}")
        if request.headers.get("x-forwarded-proto", "").strip().lower() == "https":
            allowed.add(f"https://{host_hdr}")

    return candidate in allowed


def verify_host_header(request: Request) -> bool:
    """Validate Host header when ``ALLOWED_HOSTS`` is explicitly configured."""
    raw = os.getenv("ALLOWED_HOSTS", "").strip()
    if not raw:
        return True
    allowed_hosts = {h.strip().lower() for h in raw.split(",") if h.strip()}
    if not allowed_hosts or "*" in allowed_hosts:
        return True
    host_hdr = request.headers.get("host", "").strip().lower()
    if not host_hdr:
        return False
    hostname = host_hdr.split(":")[0]
    return host_hdr in allowed_hosts or hostname in allowed_hosts


def verify_csrf_for_cookie_request(
    request: Request,
    user: Optional[AuthenticatedUser] = None,
) -> bool:
    """Enforce Origin check + signed session-bound double-submit CSRF on cookie writes."""
    if request.method.upper() not in _UNSAFE_METHODS:
        return True
    if not verify_origin_header(request):
        return False
    csrf_cookie = request.cookies.get(CSRF_COOKIE_NAME, "")
    csrf_header = request.headers.get(CSRF_HEADER_NAME, "")
    if not csrf_cookie or not csrf_header:
        return False
    if not hmac.compare_digest(csrf_cookie, csrf_header):
        return False
    if user is not None:
        return verify_csrf_token(csrf_header, user.jti)
    return True


def _parse_trusted_proxies() -> List[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    raw = os.getenv("TRUSTED_PROXY_IPS", "").strip()
    if not raw:
        return []
    networks: List[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for entry in raw.split(","):
        item = entry.strip()
        if not item:
            continue
        try:
            networks.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            logger.warning("Ignoring invalid TRUSTED_PROXY_IPS entry.")
    return networks


def _is_ip_trusted(ip_str: str, trusted: List[ipaddress.IPv4Network | ipaddress.IPv6Network]) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return any(addr in net for net in trusted)


def get_client_ip(request: Request) -> str:
    """Return client IP, trusting ``X-Forwarded-For`` ONLY from configured proxies."""
    peer_ip = (request.client.host if request.client else "unknown").strip()
    trusted = _parse_trusted_proxies()
    if not trusted or not _is_ip_trusted(peer_ip, trusted):
        return peer_ip

    xff = request.headers.get("x-forwarded-for", "").strip()
    if not xff:
        return peer_ip

    hops = [h.strip() for h in xff.split(",") if h.strip()]
    for hop in reversed(hops):
        if not _is_ip_trusted(hop, trusted):
            return hop
    return hops[0] if hops else peer_ip


def is_public_path(path: str) -> bool:
    """Return True if path does not require authentication."""
    if path in _PUBLIC_PATHS:
        return True
    if not is_production_env() and path in _DEV_DOC_PATHS:
        return True
    return False


class LoginRateLimiter:
    """Sliding-window rate limiter keyed by client IP and username (single-worker memory)."""

    def __init__(self, max_attempts: int = 10, window_seconds: int = 300) -> None:
        self._max_attempts = max_attempts
        self._window_seconds = window_seconds
        self._attempts: Dict[str, Deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def _prune_stale_locked(self, cutoff: float) -> None:
        if len(self._attempts) <= MAX_RATE_LIMIT_KEYS:
            return
        stale = [k for k, q in self._attempts.items() if not q or q[-1] <= cutoff]
        for k in stale:
            self._attempts.pop(k, None)

    def _check_bucket_locked(self, key: str, max_attempts: int, window_seconds: int, now: float) -> Tuple[bool, int]:
        cutoff = now - window_seconds
        q = self._attempts[key]
        while q and q[0] <= cutoff:
            q.popleft()
        if len(q) >= max_attempts:
            retry_after = max(1, int(window_seconds - (now - q[0])))
            return False, retry_after
        return True, 0

    def check_and_record(self, client_key: str, username: Optional[str] = None) -> Tuple[bool, int]:
        """Return ``(allowed, retry_after_seconds)``."""
        max_attempts = int(os.getenv("AUTH_LOGIN_MAX_ATTEMPTS", str(self._max_attempts)))
        user_max_attempts = int(os.getenv("AUTH_LOGIN_USER_MAX_ATTEMPTS", str(max_attempts * 3)))
        window_seconds = int(os.getenv("AUTH_LOGIN_WINDOW_SECONDS", str(self._window_seconds)))
        now = time.monotonic()
        cutoff = now - window_seconds
        ip_bucket = f"ip:{client_key}"
        user_bucket = f"user:{username.strip().lower()}" if username and username.strip() else None

        with self._lock:
            self._prune_stale_locked(cutoff)
            ok_ip, retry_ip = self._check_bucket_locked(ip_bucket, max_attempts, window_seconds, now)
            if not ok_ip:
                return False, retry_ip
            if user_bucket is not None:
                ok_u, retry_u = self._check_bucket_locked(user_bucket, user_max_attempts, window_seconds, now)
                if not ok_u:
                    return False, retry_u
            self._attempts[ip_bucket].append(now)
            if user_bucket is not None:
                self._attempts[user_bucket].append(now)
            return True, 0

    def reset_key(self, client_key: str, username: Optional[str] = None) -> None:
        with self._lock:
            self._attempts.pop(f"ip:{client_key}", None)
            if username and username.strip():
                self._attempts.pop(f"user:{username.strip().lower()}", None)

    def reset(self) -> None:
        with self._lock:
            self._attempts.clear()


_login_rate_limiter = LoginRateLimiter()


def check_login_rate_limit(client_key: str, username: Optional[str] = None) -> None:
    """Raise HTTP 429 if client or username exceeded login rate limit."""
    allowed, retry_after = _login_rate_limiter.check_and_record(client_key, username=username)
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many login attempts. Please try again later.",
            headers={"Retry-After": str(retry_after)},
        )


def clear_login_rate_limit(client_key: str, username: Optional[str] = None) -> None:
    """Clear login failure buckets after successful authentication."""
    _login_rate_limiter.reset_key(client_key, username=username)


def get_session_ttl_seconds() -> int:
    return _get_session_ttl_seconds()


def _cli() -> None:
    if len(sys.argv) >= 2 and sys.argv[1] == "--hash-password":
        pw = getpass.getpass("Enter password to hash: ")
        if not pw:
            print("Error: password cannot be empty.", file=sys.stderr)
            sys.exit(1)
        print(hash_password(pw))
        return
    print("Usage: python -m backend.auth --hash-password")


if __name__ == "__main__":
    _cli()
