"""Editing needs a password; viewing saved results does not.

ADMIN_PASSWORD in .env turns protection on (unset: everything is open, for local use). Signing in
sets an HttpOnly, SameSite=Strict cookie holding an expiry time and an HMAC keyed by the password,
so changing the password signs everyone out.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import time

COOKIE = "matcher_session"
MAX_AGE = 30 * 24 * 3600
# GET requests that spend money (OpenAlex searches, Claude spellings) or only serve editing.
PROTECTED_GETS = [re.compile(p) for p in (r"^/api/authors/search$", r"^/api/disciplines/\d+/discover$",
                                          r"^/api/imports(/.*)?$", r"^/api/settings$")]
OPEN_WRITES = {"/api/login", "/api/logout"}


def password() -> str:
    return os.getenv("ADMIN_PASSWORD", "")


def enabled() -> bool:
    return bool(password())


def _sig(exp: int) -> str:
    key = hashlib.sha256(("matcher-session:" + password()).encode()).digest()
    return hmac.new(key, str(exp).encode(), hashlib.sha256).hexdigest()


def make_token() -> str:
    exp = int(time.time()) + MAX_AGE
    return f"{exp}.{_sig(exp)}"


def valid(token: str | None) -> bool:
    if not enabled():
        return True
    try:
        exp_s, sig = (token or "").split(".", 1)
        exp = int(exp_s)
    except ValueError:
        return False
    return exp > time.time() and hmac.compare_digest(sig, _sig(exp))


def check_password(given: str) -> bool:
    return enabled() and hmac.compare_digest(given.encode(), password().encode())


def needs_auth(method: str, path: str) -> bool:
    if not enabled() or not path.startswith("/api/"):
        return False
    if method in ("GET", "HEAD", "OPTIONS"):
        return any(p.match(path) for p in PROTECTED_GETS)
    return path not in OPEN_WRITES
