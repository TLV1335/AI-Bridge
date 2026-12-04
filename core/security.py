"""Security helpers for Team Agent Bridge: fixed local token & Host/Origin validation."""

from http.cookies import SimpleCookie
import os
import secrets
import urllib.parse

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKEN_FILE = os.path.join(BASE_DIR, ".bridge_token")

DEFAULT_ALLOWED_HOSTS = frozenset({"127.0.0.1:8765", "localhost:8765"})
DEFAULT_ALLOWED_ORIGINS = frozenset({"http://127.0.0.1:8765", "http://localhost:8765"})


def _resolve_token_file(token_file: str = None) -> str:
    return token_file if token_file is not None else TOKEN_FILE


def _write_token_file(token: str, token_file: str = None) -> str:
    """Write token to disk with restrictive 0o600 permissions."""
    path = _resolve_token_file(token_file)
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (token + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(path, 0o600)
    return token


def ensure_token(token_file: str = None) -> str:
    """Read existing persistent token or generate one once with mode 0o600."""
    path = _resolve_token_file(token_file)
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                existing = f.read().strip()
            if existing:
                return existing
        except OSError:
            pass
    token = secrets.token_urlsafe(32)
    return _write_token_file(token, token_file=path)


def get_token(token_file: str = None) -> str:
    """Return the persistent bridge token, creating it if absent."""
    return ensure_token(token_file=token_file)


def rotate_token(token_file: str = None) -> str:
    """Generate and persist a new bridge token, replacing the old one."""
    token = secrets.token_urlsafe(32)
    return _write_token_file(token, token_file=token_file)


def _get_header(headers, name: str) -> str:
    """Case-insensitive header lookup supporting dict and HTTPMessage."""
    if not headers:
        return ""
    if hasattr(headers, "get"):
        val = headers.get(name)
        if val is not None:
            return str(val).strip()
    target = name.lower()
    if isinstance(headers, dict):
        for k, v in headers.items():
            if str(k).lower() == target and v is not None:
                return str(v).strip()
    return ""


def _extract_cookie_token(cookie_header: str, cookie_name: str = "bridge_token") -> str:
    """Parse Cookie header and return bridge_token value if present."""
    if not cookie_header:
        return ""
    cookie = SimpleCookie()
    try:
        cookie.load(cookie_header)
        if cookie_name in cookie:
            return cookie[cookie_name].value.strip()
    except Exception:
        pass
    for part in cookie_header.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip() == cookie_name:
                return v.strip()
    return ""


def _extract_query_token(query_params) -> str:
    """Extract 'token' from parsed query dict, MultiDictProxy, flat dict, or raw query string."""
    if not query_params:
        return ""
    if isinstance(query_params, str):
        parsed = urllib.parse.parse_qs(query_params)
        vals = parsed.get("token")
        return vals[0].strip() if vals else ""
    if hasattr(query_params, "get"):
        val = query_params.get("token")
        if isinstance(val, (list, tuple)):
            return str(val[0]).strip() if val else ""
        if val is not None:
            return str(val).strip()
    return ""


def is_valid_origin(origin: str, allowed_origins=None) -> bool:
    """Check whether an Origin header value is allowed."""
    if not origin:
        return True
    if any(ch.isspace() for ch in origin):
        return False
    allowed = DEFAULT_ALLOWED_ORIGINS if allowed_origins is None else set(allowed_origins)
    if origin in allowed:
        return True
    if origin.startswith("chrome-extension://") and len(origin) > len("chrome-extension://"):
        return True
    return False


def validate_host_and_origin(headers, allowed_hosts=None, allowed_origins=None):
    """Validate Host and Origin headers without checking token."""
    hosts = DEFAULT_ALLOWED_HOSTS if allowed_hosts is None else set(allowed_hosts)
    host = _get_header(headers, "Host")
    if not host or host not in hosts:
        return False, "invalid_host", None

    origin = _get_header(headers, "Origin")
    if origin and not is_valid_origin(origin, allowed_origins=allowed_origins):
        return False, "invalid_origin", None

    allowed_origin = origin if origin else None
    return True, "ok", allowed_origin


def validate_request(
    headers,
    query_params=None,
    allow_cookie: bool = False,
    token_file: str = None,
    allowed_hosts=None,
    allowed_origins=None,
):
    """
    Validate Host, Origin, and bridge token.

    Returns (ok: bool, reason: str, allowed_origin: str | None).
    """
    ok, reason, allowed_origin = validate_host_and_origin(
        headers,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )
    if not ok:
        return False, reason, None

    expected = ensure_token(token_file=token_file)
    candidate = _get_header(headers, "X-Bridge-Token")

    if not candidate and allow_cookie:
        candidate = _extract_cookie_token(_get_header(headers, "Cookie"))
        if not candidate:
            candidate = _extract_query_token(query_params)

    if not candidate or not secrets.compare_digest(candidate, expected):
        return False, "invalid_token", allowed_origin

    return True, "ok", allowed_origin
