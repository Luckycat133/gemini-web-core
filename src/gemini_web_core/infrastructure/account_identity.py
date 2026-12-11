"""Opaque account identity shared by the operation and cleanup ledgers."""

import hashlib
import os
from functools import lru_cache

def current_account_key() -> str | None:
    psid = os.environ.get("GEMINI_PSID", "")
    return hashlib.sha256(psid.encode()).hexdigest() if psid else None


@lru_cache(maxsize=4)
def _legacy_account_key(psid: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", psid.encode(), b"gemini-psid", 10_000).hex()


def current_account_keys() -> tuple[str, ...]:
    """Derive both persisted formats only from the same currently held PSID."""
    psid = os.environ.get("GEMINI_PSID", "")
    if not psid:
        return ()
    return hashlib.sha256(psid.encode()).hexdigest(), _legacy_account_key(psid)


def account_key_scope(account: str | None) -> tuple[str, ...]:
    """Expand a proven current credential scope; preserve other exact scopes."""
    if not account:
        return ()
    keys = current_account_keys()
    return keys if account in keys else (account,)


def canonical_account_key(bound: str | None) -> str | None:
    keys = current_account_keys()
    return keys[0] if keys and bound in keys else None


def account_matches(bound: str | None, current: str | None) -> bool:
    """Never use another account or silently assign a legacy unbound record."""
    if not bound or not current:
        return False
    if bound == current:
        return True
    keys = current_account_keys()
    return bound in keys and current in keys


def operation_account_matches(record: object) -> bool:
    bound = getattr(record, "account_key", None)
    return account_matches(bound, current_account_key())
