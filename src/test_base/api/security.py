"""Bearer-token parsing for the API, and the token names it has always exported.

How a token is made, hashed and checked lives in :mod:`test_base.credentials`,
because the service layer issues stored tokens and the CLI prints them, and
neither may import the API. What stays here is the one HTTP-shaped piece:
reading the token out of an ``Authorization`` header. Who the caller is, and
what it may do, is decided in :mod:`test_base.api.deps` (ADR-0006 D1).
"""

from __future__ import annotations

from test_base.credentials import (
    PBKDF2_ITERATIONS,
    TokenVerifier,
    generate_stored_token,
    generate_token,
    hash_token,
    verify_token_hash,
)

__all__ = [
    "PBKDF2_ITERATIONS",
    "TokenVerifier",
    "generate_stored_token",
    "generate_token",
    "hash_token",
    "parse_authorization",
    "verify_token_hash",
]


def parse_authorization(header: str | None) -> str | None:
    """Extract the token from an ``Authorization: Bearer …`` header.

    Returns ``None`` for anything else — including ``Basic`` — rather than
    raising, so the caller decides whether a missing credential is an error.
    """
    if not header:
        return None
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer":
        return None
    token = value.strip()
    return token or None
