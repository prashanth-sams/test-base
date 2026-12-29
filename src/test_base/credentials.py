"""Tokens: how one is made, how it is stored, and how a presented one is checked.

Shared by the API, which checks tokens, the service layer, which issues stored
ones, and the CLI, which prints them — so it lives beside ``errors`` and
``config`` rather than inside any one of them. :mod:`test_base.api.security`
re-exports the names it has always exported.

Test Base stores **only hashes**. A stolen database gives an attacker a list of
PBKDF2 digests, not a list of working tokens. The plaintext exists exactly once,
in the output of ``test-base token create``, and it is the operator's job to put
it somewhere safe from there.

Why PBKDF2 rather than a bare SHA-256 of a random token: the tokens *we* generate
carry 256 bits of entropy and a bare hash would be fine for them, but nothing
stops an operator setting ``TEST_BASE_API_TOKENS=letmein``. PBKDF2 makes that
mistake expensive to exploit instead of free. To keep the per-request cost off
the hot path, a successful verification is memoized for the life of the process,
keyed on a SHA-256 of the presented token — so the KDF runs once per distinct
token, not once per request.

**Two formats** (ADR-0006 D2). A token for the environment is ``ths_`` and 43
URL-safe characters, checked against every configured hash. A token from the
token store is ``ths_<id>_<secret>`` — a 12-hex-character public id and 43
alphanumerics — so the server can find its one row by id instead of trying every
hash. The lengths differ (47 against 60), so neither can be mistaken for the
other, and the stored form has no ``-`` in it: a double-click selects all of it.

Everything here is timing-safe: :func:`hmac.compare_digest` for the comparison,
and a uniform "invalid token" response whether the token was unknown, malformed
or simply absent.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import string
from dataclasses import dataclass, field

from test_base.errors import AuthenticationError, ConfigurationError

__all__ = [
    "PBKDF2_ITERATIONS",
    "STORED_TOKEN_ID_LENGTH",
    "TokenVerifier",
    "fingerprint",
    "generate_stored_token",
    "generate_token",
    "hash_label",
    "hash_token",
    "stored_token_id",
    "verify_token_hash",
]

PBKDF2_ITERATIONS = 120_000
_ALGORITHM = "sha256"
_SALT_BYTES = 16
_TOKEN_BYTES = 32

#: Hex characters in a stored token's public id: 48 bits, so a collision among
#: the few hundred tokens a server will ever issue is not a thing to plan for —
#: and the insert would refuse one anyway.
STORED_TOKEN_ID_LENGTH = 12
_SECRET_LENGTH = 43  # 43 alphanumerics carry just over 256 bits
_ALPHANUMERIC = string.ascii_letters + string.digits
_STORED = re.compile(
    rf"ths_(?P<id>[0-9a-f]{{{STORED_TOKEN_ID_LENGTH}}})_[A-Za-z0-9]{{{_SECRET_LENGTH}}}"
)

#: How many distinct bad tokens a verifier remembers, so a flood of them cannot
#: grow the process without limit.
_REJECTED_LIMIT = 4096


def generate_token() -> str:
    """A fresh token for the environment: 256 bits, URL-safe, prefixed so it is greppable.

    The ``ths_`` prefix means a leaked token can be found by secret scanners and
    recognised in a log by a human, which is worth more than the four characters
    it costs.
    """
    return f"ths_{secrets.token_urlsafe(_TOKEN_BYTES)}"


def generate_stored_token() -> tuple[str, str]:
    """A fresh token for the token store, and its public id: ``(id, token)``."""
    token_id = secrets.token_hex(STORED_TOKEN_ID_LENGTH // 2)
    secret = "".join(secrets.choice(_ALPHANUMERIC) for _ in range(_SECRET_LENGTH))
    return token_id, f"ths_{token_id}_{secret}"


def stored_token_id(token: str | None) -> str | None:
    """The public id of a token from the token store; ``None`` for any other string.

    >>> stored_token_id("ths_0123456789ab_" + "A" * 43)
    '0123456789ab'
    >>> stored_token_id("ths_" + "A" * 43) is None
    True
    """
    if not token:
        return None
    match = _STORED.fullmatch(token)
    return match.group("id") if match else None


def fingerprint(token: str) -> str:
    """A SHA-256 of a presented token: what the memo is keyed on, never what is stored."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def hash_token(
    token: str, *, salt: bytes | None = None, iterations: int = PBKDF2_ITERATIONS
) -> str:
    """Hash a token into the storable ``pbkdf2_sha256$iterations$salt$hash`` form."""
    if not token:
        raise ConfigurationError("refusing to hash an empty token")
    salt = salt or secrets.token_bytes(_SALT_BYTES)
    digest = hashlib.pbkdf2_hmac(_ALGORITHM, token.encode("utf-8"), salt, iterations)
    return f"pbkdf2_{_ALGORITHM}${iterations}${salt.hex()}${digest.hex()}"


def verify_token_hash(token: str, stored: str) -> bool:
    """Constant-time check of ``token`` against one stored hash.

    Accepts the legacy ``sha256$salt$hash`` form as well, so an operator who
    generated hashes with an older build is not locked out by an upgrade.
    """
    if not token or not stored:
        return False
    parts = stored.split("$")
    try:
        if len(parts) == 4 and parts[0] == f"pbkdf2_{_ALGORITHM}":
            iterations = int(parts[1])
            salt = bytes.fromhex(parts[2])
            expected = bytes.fromhex(parts[3])
            actual = hashlib.pbkdf2_hmac(_ALGORITHM, token.encode("utf-8"), salt, iterations)
        elif len(parts) == 3 and parts[0] == _ALGORITHM:
            salt = bytes.fromhex(parts[1])
            expected = bytes.fromhex(parts[2])
            actual = hashlib.sha256(salt + token.encode("utf-8")).digest()
        else:
            return False
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


def hash_label(stored: str) -> str | None:
    """A short, stable name for a configured hash: the first 8 hex characters of its salt.

    The salt is random and already public — it sits in the configuration beside
    the digest — so naming a token by it gives nothing away, and the name holds
    for as long as that hash stays configured. ``None`` for a malformed hash.

    >>> hash_label("pbkdf2_sha256$120000$00112233445566778899aabbccddeeff$abcd")
    '00112233'
    """
    parts = stored.split("$")
    if len(parts) == 4 and parts[0] == f"pbkdf2_{_ALGORITHM}":
        salt = parts[2]
    elif len(parts) == 3 and parts[0] == _ALGORITHM:
        salt = parts[1]
    else:
        return None
    return salt[:8].lower() if re.fullmatch(r"[0-9a-fA-F]{8,}", salt) else None


@dataclass
class TokenVerifier:
    """Checks presented tokens against a list of configured hashes.

    Built once at startup from :class:`~test_base.config.Settings`. Plaintext
    tokens from configuration are hashed immediately and the plaintext is not
    retained anywhere on the instance.

    ``labels`` runs parallel to ``hashes`` and names each one in ``token list``
    and the audit log: the salt prefix for a configured hash (:func:`hash_label`),
    ``plain-<n>`` for a plaintext token, whose salt is new on every start.
    """

    hashes: list[str] = field(default_factory=list)
    enabled: bool = True
    labels: list[str] = field(default_factory=list)
    _accepted: dict[str, int] = field(default_factory=dict, repr=False)
    _rejected: set[str] = field(default_factory=set, repr=False)

    def __post_init__(self) -> None:
        if len(self.labels) != len(self.hashes):
            self.labels = [
                hash_label(stored) or f"hash-{index + 1}"
                for index, stored in enumerate(self.hashes)
            ]

    @classmethod
    def _build(cls, hashed: list[str], plaintext: list[str], *, enabled: bool) -> TokenVerifier:
        hashes = list(hashed)
        labels = [hash_label(stored) or f"hash-{index + 1}" for index, stored in enumerate(hashed)]
        for index, token in enumerate(plaintext):
            hashes.append(hash_token(token))
            labels.append(f"plain-{index + 1}")
        return cls(hashes=hashes, enabled=enabled, labels=labels)

    @classmethod
    def from_settings(cls, settings: object) -> TokenVerifier:
        return cls._build(
            list(getattr(settings, "api_token_hashes", []) or []),
            list(getattr(settings, "api_tokens", []) or []),
            enabled=bool(getattr(settings, "auth_enabled", False)),
        )

    @classmethod
    def admin_from_settings(cls, settings: object) -> TokenVerifier:
        """The verifier for destructive maintenance.

        Always ``enabled``, whatever ``auth_enabled`` says, and deliberately so:
        this verifier answers "is this caller an administrator", which is not the
        same question as "is authentication switched on". An instance with no
        admin tokens configured therefore accepts no admin token at all, and the
        API's guards are the only thing that decide whether an unauthenticated
        loopback caller may proceed without one.
        """
        return cls._build(
            list(getattr(settings, "admin_token_hashes", []) or []),
            list(getattr(settings, "admin_tokens", []) or []),
            enabled=True,
        )

    def __bool__(self) -> bool:
        return bool(self.hashes)

    def match(self, token: str | None) -> str | None:
        """The label of the configured hash ``token`` matches, whether or not auth is on.

        :meth:`verify` answers "may this request proceed"; this answers "which
        token is it", which the audit log wants to know even on a server that
        lets every request through.
        """
        if not token or not self.hashes:
            return None
        key = fingerprint(token)
        index = self._accepted.get(key)
        if index is not None:
            return self.labels[index]
        if key in self._rejected:
            return None
        for position, stored in enumerate(self.hashes):
            if verify_token_hash(token, stored):
                self._accepted[key] = position
                return self.labels[position]
        if len(self._rejected) < _REJECTED_LIMIT:
            self._rejected.add(key)
        return None

    def verify(self, token: str | None) -> bool:
        """True when ``token`` matches one configured hash, or when auth is off."""
        if not self.enabled:
            return True
        return self.match(token) is not None

    def require(self, header: str | None) -> None:
        """Raise :class:`AuthenticationError` unless the header carries a valid token.

        The message is identical for a missing, malformed and wrong token: telling
        a caller *which* of those it was is free information for an attacker.
        """
        if not self.enabled:
            return
        if not self.hashes:
            raise ConfigurationError(
                "authentication is enabled but no tokens are configured; "
                "create one with `test-base token create`"
            )
        if not self.verify(_bearer(header)):
            raise AuthenticationError(
                "a valid bearer token is required; send it as `Authorization: Bearer <token>`"
            )


def _bearer(header: str | None) -> str | None:
    """The token in an ``Authorization: Bearer …`` header, or ``None``."""
    if not header:
        return None
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer":
        return None
    return value.strip() or None
