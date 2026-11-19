"""The HTTP underneath both services: a few retries, and refusals that explain themselves.

Retried: a connection that failed, a 429, a 5xx — the answers GitHub and GitLab
give when they are briefly unwell, and which the same request survives a second
later. Not retried: any other 4xx, which will be just as refused the second
time. A refusal becomes an :class:`~test_base.errors.IntegrationError` naming
what was being done and what usually fixes it, because "403 Forbidden" in a CI
log is the start of an afternoon, and "the token cannot write commit statuses;
give the job `permissions: statuses: write`" is the end of one.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from typing import Any

import httpx

from test_base.errors import IntegrationError
from test_base.version import __version__

__all__ = ["USER_AGENT", "explain", "send"]

USER_AGENT = f"test-base/{__version__}"

_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
_RETRIES = 2

#: Replaced in tests, so a retry costs no wall-clock time.
_sleep: Callable[[float], None] = time.sleep


def send(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    what: str,
    json: Any = None,
    params: Mapping[str, Any] | None = None,
) -> httpx.Response:
    """Send one request, retrying what is worth retrying; the last response either way."""
    for attempt in range(_RETRIES + 1):
        try:
            response = client.request(method, url, json=json, params=params)
        except httpx.RequestError as exc:
            if attempt == _RETRIES:
                raise IntegrationError(
                    f"could not reach {client.base_url.host or url} to {what}: {exc}",
                    detail={"url": str(client.base_url)},
                ) from exc
            _sleep(1.0 + attempt)
            continue
        if response.status_code in _RETRY_STATUSES and attempt < _RETRIES:
            _sleep(_retry_after(response, attempt))
            continue
        return response
    raise AssertionError("unreachable")  # pragma: no cover - the loop always returns or raises


def explain(response: httpx.Response, *, what: str, hints: Mapping[int, str]) -> IntegrationError:
    """The error for a refused request: what was refused, the service's words, and a fix."""
    message = _message_of(response)
    hint = hints.get(response.status_code)
    text = f"{what} was refused ({response.status_code} {response.reason_phrase})"
    if message:
        text += f": {message}"
    if hint:
        text += f". {hint}"
    return IntegrationError(text, detail={"status": response.status_code})


def _message_of(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return response.text.strip()[:300]
    if isinstance(payload, dict):
        for key in ("message", "error_description", "error"):
            value = payload.get(key)
            if isinstance(value, str) and value:
                return value[:300]
            if isinstance(value, (list, dict)) and value:
                return str(value)[:300]
    return ""


def _retry_after(response: httpx.Response, attempt: int) -> float:
    header = response.headers.get("retry-after")
    if header:
        try:
            return min(10.0, max(0.0, float(header)))
        except ValueError:
            pass
    return 1.0 + attempt
