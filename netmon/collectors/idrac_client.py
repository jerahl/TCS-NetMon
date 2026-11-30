"""iDRAC9 Redfish client — read-only, GET only (spec 27 §2).

One client per collector; ``fetch(host)`` returns the raw Redfish documents
the parser in ``idrac.py`` needs, so parsing stays pure and fixture-tested.
iDRACs ship self-signed certificates, hence ``verify_ssl`` defaults off in
config (it is still a setting, not a hard-coded ``False``).
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

log = logging.getLogger("netmon.collectors.idrac")

SYSTEM = "/redfish/v1/Systems/System.Embedded.1"
MANAGER = "/redfish/v1/Managers/iDRAC.Embedded.1"
CHASSIS = "/redfish/v1/Chassis/System.Embedded.1"
EXPAND = {"$expand": "*($levels=1)"}
SEL_KEEP = 10


class IdracError(Exception):
    pass


class IdracClient:
    def __init__(self, user: str, password: str, verify_ssl: bool = False,
                 timeout: float = 20.0) -> None:
        if not user or not password:
            raise IdracError("[idrac] user and pass are required")
        self._auth = httpx.BasicAuth(user, password)
        self._verify = verify_ssl
        self._timeout = timeout

    async def fetch(self, host: str) -> dict[str, Any]:
        """All documents for one iDRAC. Raises IdracError on transport/auth failure
        of the core System resource; optional sections degrade to empty."""
        async with httpx.AsyncClient(base_url=f"https://{host}", auth=self._auth,
                                     verify=self._verify, timeout=self._timeout,
                                     headers={"Accept": "application/json"}) as c:

            async def get(path: str, params: dict | None = None, required: bool = False) -> dict:
                try:
                    r = await c.get(path, params=params)
                except httpx.HTTPError as exc:
                    if required:
                        raise IdracError(f"{host}: transport error on {path}: {exc!r}") from exc
                    log.warning("idrac %s: %s failed: %r", host, path, exc)
                    return {}
                if r.status_code >= 400:
                    if required:
                        raise IdracError(f"{host}: HTTP {r.status_code} on {path}")
                    log.warning("idrac %s: HTTP %s on %s", host, r.status_code, path)
                    return {}
                try:
                    return r.json() or {}
                except ValueError:
                    return {}

            async def members(path: str) -> list[dict]:
                doc = await get(path, EXPAND)
                rows = doc.get("Members") or []
                # $expand refused or ignored → links only; fetch each member.
                if rows and set(rows[0]) <= {"@odata.id"}:
                    rows = [await get(m["@odata.id"]) for m in rows if m.get("@odata.id")]
                return [m for m in rows if m]

            system = await get(SYSTEM, required=True)
            manager = await get(MANAGER)
            storage = []
            for ctl in await members(SYSTEM + "/Storage"):
                drives = [await get(d["@odata.id"]) for d in ctl.get("Drives") or []
                          if d.get("@odata.id")]
                vol_link = (ctl.get("Volumes") or {}).get("@odata.id")
                volumes = await members(vol_link) if vol_link else []
                storage.append({"controller": ctl, "drives": [d for d in drives if d],
                                "volumes": volumes})
            power = await get(CHASSIS + "/Power")
            thermal = await get(CHASSIS + "/Thermal")
            sel = await get(MANAGER + "/LogServices/Sel/Entries")
            return {"system": system, "manager": manager, "storage": storage,
                    "power": power, "thermal": thermal, "sel": sel}
