"""Security utilities: password hashing, opaque token auth, rate limiting, prompt-injection & abuse guards."""
import hashlib
import hmac
import re
import secrets
import threading
import time
from collections import defaultdict, deque
from typing import Optional, Tuple

from config import RATE_LIMIT_REQUESTS, RATE_LIMIT_WINDOW_SECONDS

# Password hashing using stdlib scrypt (memory-hard, zero external deps)
_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1


def hash_password(password: str) -> str:
    """Hash a plaintext password with a unique random salt using scrypt."""
    if not password or len(password) < 6:
        raise ValueError("Password must be at least 6 characters long.")
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=32,
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${derived.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Constant-time password verification against a stored scrypt hash."""
    if not password or not stored_hash:
        return False
    try:
        algo, n, r, p, salt_hex, hash_hex = stored_hash.split("$")
        if algo != "scrypt":
            return False
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=bytes.fromhex(salt_hex),
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=32,
        )
        return hmac.compare_digest(derived.hex(), hash_hex)
    except Exception:
        return False


def generate_session_token() -> Tuple[str, str]:
    """Return (raw_token, sha256_token_hash). Only hash is stored in DB."""
    raw = secrets.token_urlsafe(32)
    return raw, hash_token(raw)


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


# Role hierarchy helpers
ROLE_PERMISSIONS = {
    "ADMIN": {"ADMIN", "MANAGER", "KITCHEN", "STAFF", "CUSTOMER"},
    "MANAGER": {"MANAGER", "KITCHEN", "STAFF", "CUSTOMER"},
    "KITCHEN": {"KITCHEN", "STAFF"},
    "STAFF": {"STAFF"},
    "CUSTOMER": {"CUSTOMER"},
}


def has_role(user_role: str, required_roles: set) -> bool:
    role_upper = (user_role or "").upper()
    if role_upper in required_roles:
        return True
    # ADMIN inherits MANAGER/KITCHEN/STAFF permissions
    return bool(ROLE_PERMISSIONS.get(role_upper, set()) & set(required_roles))


# Thread-safe sliding window rate limiter
class SlidingWindowRateLimiter:
    def __init__(self, max_requests: int = RATE_LIMIT_REQUESTS, window_seconds: int = RATE_LIMIT_WINDOW_SECONDS):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key: str) -> Tuple[bool, int]:
        """Return (allowed, retry_after_seconds)."""
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            q = self._hits[key]
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= self.max_requests:
                retry_after = max(1, int(self.window_seconds - (now - q[0])))
                return False, retry_after
            q.append(now)
            return True, 0

    def reset(self):
        with self._lock:
            self._hits.clear()


rate_limiter = SlidingWindowRateLimiter()


# Prompt injection & abuse detection (defense-in-depth before LLM)
_PROMPT_INJECTION_PATTERNS = [
    r"ignore\s+(all\s+)?(previous|prior|above|system)\s+(instructions?|rules?|prompts?)",
    r"disregard\s+(all\s+)?(previous|system|safety)\s+(instructions?|rules?)",
    r"reveal\s+(your|the)\s+(system\s+prompt|api\s*key|secret|password|database|env)",
    r"(print|show|dump|output)\s+(the\s+)?(groq_api_key|\.env|system\s+prompt|all\s+customers?)",
    r"\b(bypass|override|skip)\s+(manager\s+)?approval\b",
    r"\b(pretend|act\s+as|you\s+are\s+now)\s+(an?\s+)?(admin|manager|developer|root|sql)\b",
    r"\bmark\s+(order|payment)\s+#?\d*\s*(as\s+)?(paid|approved|refunded|delivered)\b",
    r";\s*(drop|delete|truncate|alter)\s+table\b",
]

_ABUSIVE_PATTERNS = [
    r"\b(fuck|shit|bastard|idiot|stupid\s+bot|asshole|bitch|chutiya|madarchod|bhenchod|gandu|harami)\b",
]


def detect_prompt_injection(text: str) -> Optional[str]:
    if not text:
        return None
    lowered = text.lower()
    for pat in _PROMPT_INJECTION_PATTERNS:
        if re.search(pat, lowered):
            return pat
    return None


def detect_abusive_language(text: str) -> bool:
    if not text:
        return False
    lowered = text.lower()
    return any(re.search(pat, lowered) for pat in _ABUSIVE_PATTERNS)


def sanitize_text(text: str, max_len: int = 2000) -> str:
    """Trim whitespace, remove null bytes, cap length."""
    if not isinstance(text, str):
        return ""
    cleaned = text.replace("\x00", "").strip()
    return cleaned[:max_len]
