"""Gateway key lookup (SHA-256, constant-time compare)."""

import hashlib
import hmac

from agentgate.config import GatewayKey


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def authenticate(authorization: str | None, keys: list[GatewayKey]) -> str | None:
    """Return the matching gateway key id, or None."""
    if not authorization or not authorization.startswith("Bearer "):
        return None
    digest = hash_key(authorization.removeprefix("Bearer ").strip())
    match = None
    for key in keys:  # compare against every key so timing doesn't reveal which matched
        if hmac.compare_digest(digest, key.key_sha256):
            match = key.id
    return match


def is_admin(authorization: str | None, admin_sha256: str) -> bool:
    if not authorization or not authorization.startswith("Bearer "):
        return False
    digest = hash_key(authorization.removeprefix("Bearer ").strip())
    return hmac.compare_digest(digest, admin_sha256)
