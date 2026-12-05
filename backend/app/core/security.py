"""Helpers for generating and storing merchant API keys safely."""

import hashlib
import secrets


def generate_api_key() -> str:
    """Create a random test API key for a newly registered merchant."""
    return f"pk_test_{secrets.token_urlsafe(32)}"


def hash_api_key(key: str) -> str:
    """Return the stable SHA-256 digest used to look up an API key."""
    # Random API keys have high entropy, so brute-force-resistant password hashing is unnecessary.
    # A deterministic digest also lets us look up a merchant directly by the presented key.
    return hashlib.sha256(key.encode("utf-8")).hexdigest()
