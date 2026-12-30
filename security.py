"""Security, session token, upload token, and CORS configuration helpers for Niyukti."""
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

DEFAULT_DEV_CORS_ORIGINS: List[str] = [
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:5174",
    "http://127.0.0.1:5174",
    "http://localhost:8000",
    "http://127.0.0.1:8000",
    "http://localhost:8001",
    "http://127.0.0.1:8001",
]

# Ephemeral fallback key only when SESSION_SECRET_KEY is unset (local dev).
# Always set SESSION_SECRET_KEY in production so tokens survive restarts/workers.
_EPHEMERAL_SECRET = secrets.token_urlsafe(32)
_WARNED_EPHEMERAL = False
_PBKDF2_ITERATIONS = 200_000


def _get_session_secret() -> str:
    global _WARNED_EPHEMERAL
    env_secret = (os.getenv("SESSION_SECRET_KEY") or "").strip()
    if env_secret:
        return env_secret
    if not _WARNED_EPHEMERAL:
        logger.warning(
            "SESSION_SECRET_KEY is not set; using an ephemeral per-process secret. "
            "Set SESSION_SECRET_KEY in production."
        )
        _WARNED_EPHEMERAL = True
    return _EPHEMERAL_SECRET


def hash_password(password: str) -> str:
    """Hash a password with salted PBKDF2-HMAC-SHA256 (stdlib, no extra deps)."""
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${_PBKDF2_ITERATIONS}${_b64url_encode(salt)}${_b64url_encode(dk)}"


def verify_password(plain_password: str, stored_password: Any) -> bool:
    """Verify a password against a PBKDF2 hash or legacy plaintext record in constant time."""
    if not isinstance(plain_password, str) or not isinstance(stored_password, str):
        return False
    if not plain_password or not stored_password:
        return False

    if stored_password.startswith("pbkdf2_sha256$"):
        parts = stored_password.split("$")
        if len(parts) != 4:
            return False
        _, iter_str, salt_b64, expected_b64 = parts
        try:
            iterations = int(iter_str)
            salt = _b64url_decode(salt_b64)
            expected_dk = _b64url_decode(expected_b64)
        except Exception:
            return False
        actual_dk = hashlib.pbkdf2_hmac(
            "sha256", plain_password.encode("utf-8"), salt, iterations
        )
        return hmac.compare_digest(actual_dk, expected_dk)

    # Legacy plaintext fallback for existing MongoDB records pending migration
    return hmac.compare_digest(plain_password, stored_password)


def get_integration_secret() -> str:
    """Optional shared secret for server-to-server Resume Parser -> Niyukti callbacks."""
    return (os.getenv("NIYUKTI_INTEGRATION_SECRET") or "").strip()


def get_session_ttl_seconds() -> int:
    raw = os.getenv("SESSION_TOKEN_TTL_SECONDS", "3600").strip()
    try:
        return max(60, int(raw))
    except ValueError:
        return 3600


def get_upload_token_ttl_seconds() -> int:
    raw = os.getenv("RESUME_UPLOAD_TOKEN_TTL_SECONDS", "600").strip()
    try:
        return max(60, int(raw))
    except ValueError:
        return 600


def parse_cors_origins(raw_value: Optional[str]) -> List[str]:
    """Parse CORS_ORIGINS from a JSON array string or comma-separated list."""
    if not raw_value or not raw_value.strip():
        return list(DEFAULT_DEV_CORS_ORIGINS)

    text = raw_value.strip()
    origins: List[str] = []
    if text.startswith("[") and text.endswith("]"):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                origins = [str(item).strip().rstrip("/") for item in parsed if str(item).strip()]
        except json.JSONDecodeError:
            origins = []
    else:
        origins = [item.strip().rstrip("/") for item in text.split(",") if item.strip()]

    return origins if origins else list(DEFAULT_DEV_CORS_ORIGINS)


def resolve_cors_config(
    raw_origins: Optional[str] = None,
    requested_credentials: bool = True,
) -> Tuple[List[str], bool]:
    """Return (allow_origins, allow_credentials), forbidding wildcard with credentials."""
    origins = parse_cors_origins(raw_origins)
    if "*" in origins:
        return ["*"], False
    return origins, bool(requested_credentials)


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode((data + padding).encode("ascii"))


def create_session_token(user_id: str, role: str, ttl_seconds: Optional[int] = None) -> str:
    """Create a compact HMAC-SHA256 signed session token (payload.signature)."""
    now = int(time.time())
    ttl = ttl_seconds if ttl_seconds is not None else get_session_ttl_seconds()
    payload = {
        "sub": user_id,
        "role": role,
        "iat": now,
        "exp": now + ttl,
        "jti": secrets.token_hex(8),
    }
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = hmac.new(
        _get_session_secret().encode("utf-8"),
        payload_b64.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return f"{payload_b64}.{_b64url_encode(sig)}"


def verify_session_token(token: str) -> Optional[Dict[str, Any]]:
    """Verify signature and expiration of a session token. Returns payload or None."""
    if not token or "." not in token:
        return None
    parts = token.split(".")
    if len(parts) != 2:
        return None
    payload_b64, sig_b64 = parts

    expected_sig = hmac.new(
        _get_session_secret().encode("utf-8"),
        payload_b64.encode("ascii"),
        hashlib.sha256,
    ).digest()
    expected_sig_b64 = _b64url_encode(expected_sig)

    if not hmac.compare_digest(sig_b64, expected_sig_b64):
        return None

    try:
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except Exception:
        return None

    if not isinstance(payload, dict):
        return None
    exp = payload.get("exp")
    if not isinstance(exp, (int, float)) or int(time.time()) >= int(exp):
        return None
    if not isinstance(payload.get("sub"), str) or not payload.get("sub").strip():
        return None
    if payload.get("role") not in ("student", "tnp"):
        return None
    return payload


def extract_bearer_token(authorization_header: Optional[str]) -> Optional[str]:
    """Extract token from an 'Authorization: Bearer <token>' header."""
    if not authorization_header:
        return None
    parts = authorization_header.strip().split()
    if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
        return parts[1].strip()
    return None


def generate_upload_token() -> str:
    """Generate a high-entropy single-use token for Resume Parser handoff."""
    return secrets.token_urlsafe(32)


def hash_upload_token(token: str) -> str:
    """Hash an integration token with SHA-256 so raw tokens are never stored in MongoDB."""
    return hashlib.sha256(token.strip().encode("utf-8")).hexdigest()


def check_integration_secret(provided_key: Optional[str]) -> Optional[Tuple[int, str]]:
    """Fail-closed check for server-to-server X-Integration-Key authentication.

    Returns None when valid, or (http_status_code, message) when rejected.
    """
    expected = get_integration_secret()
    if not expected:
        return (503, "NIYUKTI_INTEGRATION_SECRET is not configured on the server")
    if not provided_key or not provided_key.strip():
        return (401, "Missing integration key")
    if not hmac.compare_digest(provided_key.strip(), expected):
        return (401, "Invalid integration key")
    return None


def verify_integration_secret(provided_key: Optional[str]) -> bool:
    """Boolean wrapper around check_integration_secret (fail-closed)."""
    return check_integration_secret(provided_key) is None
