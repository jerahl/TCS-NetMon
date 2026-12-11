"""NetMonMilestoneAgent API client (spec 33) — GET only, bearer token.

The agent runs on the Milestone management host and keeps an outbox of
records. NetMon pulls; the agent never connects in. Three endpoints:

* ``GET /v1/records?after=N&limit=L`` — an explicit ``after`` ACKS (and the
  agent deletes) every record ``<= N``. ``peek=true`` never acks; neither does
  a request without ``after``. The collector always passes ``after`` = the
  highest seq it has *committed*, so a crash before commit only re-fetches.
* ``GET /v1/state`` — the agent's in-memory view; 503 ``starting`` until its
  inventory is loaded.
* ``GET /v1/health`` — the agent's own health.

TLS: the agent's certificate comes from the internal domain CA. ``ca_file``
(PEM) builds an SSL context that trusts that root *and keeps hostname
checking*; without it ``verify_ssl`` chooses httpx's default store or no
verification. The token is never logged and never put in an exception.
"""

from __future__ import annotations

import ssl
from typing import Any

import httpx


class AgentError(Exception):
    """The agent answered with an error, or could not be reached."""


class AgentAuthError(AgentError):
    """401 (token) or 403 (address not allow-listed)."""


class AgentStarting(AgentError):
    """503 on /v1/state: the agent has not loaded its inventory yet."""


def tls_verify(verify_ssl: bool, ca_file: str = "") -> ssl.SSLContext | bool:
    """What to pass as httpx ``verify=``.

    ``ca_file`` wins: a context trusting only that PEM, hostname checking on.
    A missing or unreadable file is a configuration error, raised loudly.
    """
    ca_file = (ca_file or "").strip()
    if ca_file:
        try:
            return ssl.create_default_context(cafile=ca_file)
        except (OSError, ssl.SSLError) as exc:
            raise AgentError(f"ca_file {ca_file!r} could not be loaded: {exc}") from None
    return bool(verify_ssl)


class AgentClient:
    def __init__(self, base_url: str, token: str, *, verify_ssl: bool = True,
                 ca_file: str = "", timeout: float = 30.0,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        base_url = (base_url or "").strip().rstrip("/")
        if not base_url.startswith(("https://", "http://")):
            raise AgentError("[milestone_agent] base_url must start with https://")
        if not (token or "").strip():
            raise AgentError("[milestone_agent] token is not set")
        self._base = base_url
        self._token = token.strip()
        self._verify = tls_verify(verify_ssl, ca_file)
        self._timeout = timeout
        self._transport = transport

    @property
    def base_url(self) -> str:
        return self._base

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self._base, timeout=self._timeout, verify=self._verify,
            transport=self._transport,
            headers={"Authorization": f"Bearer {self._token}",
                     "Accept": "application/json", "Accept-Encoding": "gzip"})

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> dict:
        try:
            async with self._client() as client:
                resp = await client.get(path, params=params)
        except httpx.HTTPError as exc:
            raise AgentError(f"GET {path}: {type(exc).__name__}: {exc}") from None
        if resp.status_code == 200:
            try:
                body = resp.json()
            except ValueError:
                raise AgentError(f"GET {path}: response is not JSON") from None
            if not isinstance(body, dict):
                raise AgentError(f"GET {path}: expected a JSON object")
            return body
        code, detail = _error_of(resp)
        msg = f"GET {path}: HTTP {resp.status_code} {code}: {detail}".rstrip(": ")
        if resp.status_code in (401, 403):
            raise AgentAuthError(msg)
        if resp.status_code == 503:
            raise AgentStarting(msg)
        raise AgentError(msg)

    async def records(self, after: int, limit: int = 1000, *, peek: bool = False) -> dict:
        params: dict[str, Any] = {"after": int(after), "limit": int(limit)}
        if peek:
            params["peek"] = "true"
        return await self._get("/v1/records", params)

    async def state(self) -> dict:
        return await self._get("/v1/state")

    async def health(self) -> dict:
        return await self._get("/v1/health")


def _error_of(resp: httpx.Response) -> tuple[str, str]:
    """The agent's ``{"error", "detail"}`` body, trimmed; never echoes headers."""
    try:
        body = resp.json()
    except ValueError:
        return "", resp.text[:200]
    if isinstance(body, dict):
        return str(body.get("error") or "")[:64], str(body.get("detail") or "")[:200]
    return "", ""
