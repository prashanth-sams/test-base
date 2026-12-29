"""Which reverse proxies are believed, and whether a request came from this site (ADR-0006).

**A header is only as trustworthy as whoever set it.** ``X-Forwarded-Email``
naming the signed-in person, ``X-Forwarded-For`` naming the client, and
``X-Forwarded-Proto`` saying the connection was HTTPS are all believed only when
the request's immediate peer is in ``TEST_BASE_TRUSTED_PROXIES`` — otherwise
anyone who can reach the port could type them. That is also why ``serve`` runs
Uvicorn with its own proxy-header handling off: it would replace the peer
address with the forwarded one before this module could ask who the peer was.

**An ambient credential needs a same-origin request** (D11). A session cookie
and a proxy's identity header reach the server whether or not the person meant
to send them — a hostile page can make their browser post a form here — so a
write carrying only those must show it came from this site: ``Sec-Fetch-Site:
same-origin``, or an ``Origin`` whose host is this request's own.
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from fastapi import Request

__all__ = ["SAFE_METHODS", "ProxyTrust"]

#: Methods that change nothing, and so need no proof of origin.
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

_Network = ipaddress.IPv4Network | ipaddress.IPv6Network


@dataclass
class ProxyTrust:
    """The configured trusted proxies, parsed once."""

    networks: list[_Network] = field(default_factory=list)
    names: set[str] = field(default_factory=set)

    @classmethod
    def from_settings(cls, trusted: list[str]) -> ProxyTrust:
        trust = cls()
        for item in trusted:
            try:
                trust.networks.append(ipaddress.ip_network(item, strict=False))
            except ValueError:
                trust.names.add(item)
        return trust

    def __bool__(self) -> bool:
        return bool(self.networks or self.names)

    def trusts(self, address: str | None) -> bool:
        """Whether ``address`` is one of the trusted proxies."""
        if not address:
            return False
        if address in self.names:
            return True
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return False
        return any(ip in network for network in self.networks)

    @staticmethod
    def peer(request: Request) -> str | None:
        """The address the connection really came from."""
        return request.client.host if request.client else None

    def from_proxy(self, request: Request) -> bool:
        """Whether this request arrived through a trusted proxy."""
        return self.trusts(self.peer(request))

    def client(self, request: Request) -> str | None:
        """The client's address: through ``X-Forwarded-For`` when a trusted proxy sent it.

        Walked from the right, skipping trusted proxies, so a client cannot
        choose its own address by sending an ``X-Forwarded-For`` of its own —
        the leftmost entries are whatever it typed.
        """
        peer = self.peer(request)
        if not self.trusts(peer):
            return peer
        forwarded = request.headers.get("x-forwarded-for", "")
        hops = [hop.strip() for hop in forwarded.split(",") if hop.strip()]
        for hop in reversed(hops):
            if not self.trusts(hop):
                return hop
        return hops[0] if hops else peer

    def scheme(self, request: Request) -> str:
        """``https`` or ``http`` as the browser saw it, which decides a cookie's ``Secure``."""
        if self.from_proxy(request):
            proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
            if proto in ("http", "https"):
                return proto
        return request.url.scheme

    def host(self, request: Request) -> str:
        """The host the browser addressed: ``X-Forwarded-Host`` behind a trusted proxy."""
        if self.from_proxy(request):
            forwarded = request.headers.get("x-forwarded-host", "").split(",")[0].strip()
            if forwarded:
                return forwarded.lower()
        return request.headers.get("host", "").lower()

    def same_origin(self, request: Request) -> bool:
        """Whether a browser sent this request from this site's own pages."""
        site = request.headers.get("sec-fetch-site")
        if site is not None:
            return site == "same-origin"
        origin = request.headers.get("origin")
        if not origin or origin == "null":
            return False
        return urlsplit(origin).netloc.lower() == self.host(request)

    def browser_says_cross_site(self, request: Request) -> bool:
        """True only when a browser's own headers say the request is from elsewhere.

        For signing in, where the credential is in the body rather than ambient:
        a client that sends neither header is not a browser, and a browser that
        says "same-origin" is the dashboard.
        """
        if request.headers.get("sec-fetch-site") is None and request.headers.get("origin") is None:
            return False
        return not self.same_origin(request)
