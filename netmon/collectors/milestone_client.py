"""Milestone XProtect API Gateway client — async httpx port of the reference
`milestone_rs_state.py`.

Read-only Config/REST API. OAuth2 password grant → bearer token. Used by the
polling collector for recording-server + camera state; the live Events/State
WebSocket is a separate resilient task (collectors/ws.py).
"""

from __future__ import annotations

import logging
import re

import httpx

log = logging.getLogger("netmon.collectors.milestone")

TIMEOUT = 30.0
# The hardware tree is ~2,500 records on this deployment and the 30s default
# reliably timed out against the live gateway (measured 2026-07-28; 180s
# succeeded). Scoped to that one call so every other failure stays fast.
#
# Note this exceeds the collector's own supervisor boundary (timeout_s =
# max(60, interval_s) = 120s at the default interval), so a genuinely hung
# /hardware is cancelled by the supervisor at 120s rather than by httpx here.
# Both paths record a failure, so it fails loud either way.
HARDWARE_TIMEOUT = 180.0
# /cameras returns ~2,662 records / 2.9 MB and its latency is highly variable:
# measured 5.5, 14.0, 18.9, 7.4, 19.2 and 8.5 seconds across six consecutive
# calls (2026-09-06). Against the 30s default that spikes over the limit often
# enough to cost roughly one cycle in four — 187 timeouts over three days,
# each one a skipped inventory and state refresh. Same reasoning as the
# hardware tree, and still well inside the supervisor's 120s boundary so a real
# hang is caught rather than waited out.
BULK_TIMEOUT = 60.0


class MilestoneError(Exception):
    pass


class MilestoneTaskUnavailable(MilestoneError):
    """The VMS does not offer this task on this hardware.

    Distinct from a failure: nothing was sent. Task availability is per
    hardware and driver-dependent, so this is a normal answer for some estates
    — including this one, where no hardware advertises ``UpdateHardware``.
    """


class MilestoneAuthError(MilestoneError):
    pass


#: Milestone ids are GUIDs. Used to validate anything that reaches a URL path
#: on the write side, where a malformed id must not become a different request.
_GUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                   r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")

#: The task that makes Milestone re-read a camera's driver settings.
TASK_UPDATE_HARDWARE = "UpdateHardware"


#: Alarm Manager state level for Closed (``/alarmStates``: New 1, In progress
#: 4, On hold 9, Closed 11 — the built-in levels, stable across installs).
ALARM_STATE_CLOSED = 11
ALARM_PAGE_SIZE = 500


def _items(resp: dict) -> list[dict]:
    """Milestone collections wrap in {array:[...]} or {data:[...]}; be lenient."""
    for key in ("array", "data"):
        v = resp.get(key)
        if isinstance(v, list):
            return v
    return resp if isinstance(resp, list) else []


IDP_TOKEN_PATHS = ("/IDP/connect/token", "/API/IDP/connect/token")


class MilestoneClient:
    def __init__(self, host: str, user: str, password: str, *, scheme: str = "https",
                 client_id: str = "GrantValidatorClient", verify_ssl: bool = True,
                 timeout: float = TIMEOUT) -> None:
        if not host:
            raise MilestoneError("Milestone host is empty")
        self._base = f"{scheme}://{host}"
        self._user = user
        self._password = password
        self._client_id = client_id
        self._verify = verify_ssl
        self._timeout = timeout
        self._token: str | None = None

    async def _get_token(self, client: httpx.AsyncClient) -> None:
        form = {
            "grant_type": "password",
            "username": self._user,
            "password": self._password,
            "client_id": self._client_id,
        }
        try:
            # The management server hosts the IDP at /IDP; a standalone API
            # Gateway proxies it under /API/IDP and 404s the bare path.
            resp = None
            for path in IDP_TOKEN_PATHS:
                resp = await client.post(path, data=form)
                if resp.status_code != 404:
                    break
        except httpx.HTTPError as exc:
            raise MilestoneError(f"Milestone IDP transport error: {exc}") from exc
        if resp.status_code >= 400:
            raise MilestoneAuthError(f"Milestone IDP failed (HTTP {resp.status_code})")
        tok = (resp.json() or {}).get("access_token")
        if not tok:
            raise MilestoneAuthError("Milestone IDP returned no access_token")
        self._token = tok

    async def bearer_token(self) -> str:
        """Fetch a bearer token for a caller that is not using ``_get``.

        The Events/State WebSocket authenticates with the same OAuth grant but
        cannot go through ``_get`` — it needs the raw token for a connection
        header. Kept here so the credential handling lives in exactly one place
        and ``ws_milestone`` never touches the password.
        """
        async with await self._mkclient() as client:
            await self._get_token(client)
        if not self._token:  # pragma: no cover — _get_token raises instead
            raise MilestoneAuthError("Milestone IDP returned no access_token")
        return self._token

    @property
    def base_url(self) -> str:
        """``scheme://host`` — the WebSocket URL is derived from this."""
        return self._base

    @property
    def verify_ssl(self) -> bool:
        return self._verify

    async def _get(self, client: httpx.AsyncClient, path: str) -> dict:
        if self._token is None:
            await self._get_token(client)
        for attempt in (1, 2):
            headers = {"Authorization": f"Bearer {self._token}", "Accept": "application/json"}
            try:
                resp = await client.get(path, headers=headers)
            except httpx.HTTPError as exc:
                # httpx timeout exceptions stringify to "", so interpolating the
                # exception alone produced "Milestone transport error on
                # /api/rest/v1/cameras: " in collector_health — an error that
                # names no cause. The class is the diagnosis here: ReadTimeout
                # says the gateway was slow, ConnectError says it was not there,
                # and those want different responses (§4.5).
                detail = str(exc) or "no detail"
                raise MilestoneError(
                    f"Milestone {type(exc).__name__} on {path}: {detail}") from exc
            if resp.status_code == 401 and attempt == 1:
                self._token = None
                await self._get_token(client)
                continue
            if resp.status_code >= 400:
                raise MilestoneError(f"Milestone HTTP {resp.status_code} on {path}")
            return resp.json() or {}
        raise MilestoneAuthError("Milestone auth failed after refresh")

    async def _mkclient(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=self._base, timeout=self._timeout, verify=self._verify)

    async def recording_servers(self) -> list[dict]:
        async with await self._mkclient() as client:
            data = await self._get(client, "/api/rest/v1/recordingServers")
        return _items(data)

    async def cameras(self) -> list[dict]:
        """Every camera. ~2,662 records / 2.9 MB here, so it gets BULK_TIMEOUT —
        the response is slow and jittery enough to cross the 30s default about
        one cycle in four, and a timeout here loses the whole cycle."""
        async with httpx.AsyncClient(base_url=self._base, timeout=BULK_TIMEOUT,
                                     verify=self._verify) as client:
            data = await self._get(client, "/api/rest/v1/cameras")
        return _items(data)

    async def storage(self, recording_server_ids: list[str] | None = None) -> list[dict]:
        """Storage volumes per recording server, with their archives.

        **There is no ``GET /storages`` collection endpoint.** It answers HTTP
        400 on this deployment, and that is not a version quirk to fail soft
        around — the collection simply does not exist in the Config API. Only
        ``/storages/{id}``, ``/storages/{id}/archiveStorages`` and
        ``/recordingServers/{id}/storages`` do. NetMon called the collection for
        months, caught the 400, and reported a clean cycle over an empty storage
        roll-up (spec 14 D-5; found by scripts/validate_payloads.py 2026-07-28).

        So the walk is per recording server: one call each, plus one per live
        storage for its archives. On this estate that is 22 + 22 = 44 GETs.

        Each returned row is a live storage annotated with ``archives`` and the
        recording server it belongs to, so the caller can roll up without
        re-deriving the parentage.
        """
        ids = recording_server_ids
        async with await self._mkclient() as client:
            if ids is None:
                ids = [str(r.get("id")) for r in
                       _items(await self._get(client, "/api/rest/v1/recordingServers"))
                       if r.get("id")]
            out: list[dict] = []
            for rid in ids:
                stores = _items(await self._get(
                    client, f"/api/rest/v1/recordingServers/{rid}/storages"))
                for st in stores:
                    sid = str(st.get("id") or "")
                    st["recordingServerId"] = rid
                    st["archives"] = _items(await self._get(
                        client, f"/api/rest/v1/storages/{sid}/archiveStorages")) if sid else []
                    out.append(st)
        return out

    async def event_types(self) -> list[dict]:
        """Event-type catalogue: GUID → name/displayName/stateGroupId.

        This is what turns the ESS's raw type GUIDs into something nameable, so
        the state mapping is a join against the install rather than a guess
        (reference/zabbix/milestone/milestone_ess_resolve.py does the same).
        """
        async with await self._mkclient() as client:
            data = await self._get(client, "/api/rest/v1/eventTypes?page=0&size=2000")
        return _items(data)

    async def hardware_driver_settings(self, hardware_id: str) -> dict:
        """The device's own identity: MAC, serial, firmware, vendor.

        **This is where the camera MAC lives.** Neither ``/cameras`` nor
        ``/hardware`` carries one — the collector looked on both for months and
        wrote NULL for the whole estate — but the Management Client displays a
        MAC for every camera, because it reads this resource. The parent
        ``/hardware/{id}`` object stops at name, model, address and driver path.

        Per hardware, not per camera: the 61 multi-camera devices have one NIC
        between them (migration 022), so every camera on a hardware shares this.

        One request per hardware record, ~300 ms each, with no collection form —
        ``/hardwareDriverSettings`` without a parent answers 400 telling you to
        prefix it. That is why the caller backfills in bounded batches rather
        than sweeping 2,489 records on every cycle.

        Returns the flattened ``hardwareDriverSettings`` block, or ``{}`` when
        the driver exposes none. Deliberately drops the sibling ``ptz`` block
        and the password-policy fields, which are of no interest here.
        """
        async with await self._mkclient() as client:
            data = await self._get(
                client, f"/api/rest/v1/hardware/{hardware_id}/hardwareDriverSettings")
        for entry in _items(data):
            settings = entry.get("hardwareDriverSettings")
            if isinstance(settings, dict):
                return settings
        return {}

    async def site_info(self) -> dict:
        """The management server's own record — name and XProtect version.

        `/sites` returns one row on a single-site deployment, carrying
        `displayName`, `computerName`, `domainName`, `timeZone` and `version`
        ("25.2.0.1" here, i.e. 2025 R2 — the version spec 19 §8 had to infer).
        """
        async with await self._mkclient() as client:
            data = await self._get(client, "/api/rest/v1/sites")
        rows = _items(data)
        return rows[0] if rows else {}

    async def open_alarms(self, page_size: int = ALARM_PAGE_SIZE,
                          max_pages: int = 10) -> tuple[list[dict], bool]:
        """Alarms Milestone does not report as Closed, newest first (spec 28).

        Returns ``(alarms, truncated)``. Paged with ``orderBy=desc:'time'`` and
        filtered HERE, not with a query filter: the Alarms API silently ignores
        a filter parameter it does not recognise, so a wrong guess would return
        everything while looking filtered. ``truncated`` is True when
        ``max_pages`` ran out before an empty page — the caller reports it
        rather than treating a partial list as the whole one. GET only.
        """
        out: list[dict] = []
        truncated = True
        async with await self._mkclient() as client:
            for page in range(max(1, max_pages)):
                rows = _items(await self._get(
                    client, f"/api/rest/v1/alarms?page={page}&size={page_size}"
                            "&orderBy=desc:'time'"))
                out += [a for a in rows
                        if ((a.get("state") or {}).get("level")) != ALARM_STATE_CLOSED]
                if len(rows) < page_size:
                    truncated = False
                    break
        return out, truncated

    async def license_details(self) -> list[dict]:
        """Per-licence-type activation counts.

        `/licenseDetails` returns one row per licence type — "Device License"
        is the one that counts cameras — with `activated`, `notLicensed` and
        `inGrace`. Note `activated` arrives as a STRING ("2491").

        There is no *total* anywhere in this response, and none in
        `/licenseInformations` either: XProtect Professional+ is licensed per
        activated device, so "used of total" — the ratio ZCD draws as a bar —
        does not exist to be read. The caller reports what is there.
        """
        async with await self._mkclient() as client:
            data = await self._get(client, "/api/rest/v1/licenseDetails")
        return _items(data)

    async def camera_groups(self) -> list[dict]:
        """The Smart Client organisational tree — one record per group, child
        cameras inline (migration 026).

        ``includeChildren=cameras,cameraGroups`` is what makes this one request
        instead of one per group. Confirmed live 2026-09-07: 26 groups named by
        school code, flat, with each child camera carrying ``id``, ``channel``
        and ``relations`` — so the caller can bucket cameras without a second
        fetch.

        Two shapes are tolerated because the API has used both: children inline
        at the top level (``node["cameras"]``, what 2025 R2 returns) and nested
        under ``node["children"]`` (what the reference collector was written
        against). :func:`group_children` reads either.

        One oversize page first, proper pagination only if the gateway rejects
        it — the same strategy the reference implementation uses, and on this
        estate the fast path is the only one that ever runs.
        """
        q = "includeChildren=cameras,cameraGroups"
        async with await self._mkclient() as client:
            try:
                data = await self._get(
                    client, f"/api/rest/v1/cameraGroups?{q}&page=0&size=10000")
                return _items(data)
            except MilestoneError as exc:
                # Oversize page refused → page properly. Anything else is a
                # real failure and is left to the caller to record.
                if not any(code in str(exc) for code in ("400", "404", "413", "414")):
                    raise
            out: list[dict] = []
            page = 0
            while True:
                data = await self._get(
                    client, f"/api/rest/v1/cameraGroups?{q}&page={page}&size=500")
                batch = _items(data)
                out.extend(batch)
                if len(batch) < 500:
                    return out
                page += 1
                if page > 40:  # 20k groups — a runaway, not a real estate
                    log.warning("cameraGroups pagination exceeded 40 pages; stopping")
                    return out

    async def view_groups(self, max_depth: int = 8) -> list[dict]:
        """Smart Client *views* — the camera layouts operators actually watch
        (migration 043, spec 20 §S3a).

        Not the same tree as :meth:`camera_groups`: a camera group is where a
        camera is *filed*; a view is a layout someone *looks at*. A camera can
        sit in a group and appear in no view, which means nobody is watching it.

        Confirmed live 2026-11-18 (read-only GET):

        * ``/viewGroups`` → 55 top-level groups, one per role's shared views
          (``BHS``, ``BHS TV``, ``CO Dock TV`` …) plus the service account's own
          empty ``Private`` group. Other users' *private* views are NOT
          visible through this API, so "in no view" means "in no shared view".
        * ``includeChildren`` is ignored on this resource, so the tree is walked
          one level at a time: ``/viewGroups/{id}/viewGroups`` and
          ``/viewGroups/{id}/views``. 149 subgroups, max depth 3, 395 views,
          409 GETs in ~6 s.
        * Each view row already carries ``viewItem[]`` with the camera GUID
          inside ``viewItemDefinitionXml`` — no per-view fetch is needed
          (``/views/{id}/viewItems`` answers HTTP 400 on this version).

        Returns the top-level groups with ``views`` and ``viewGroups`` filled in
        recursively. Any failed GET raises: a half-walked tree would read as
        "these cameras are in no view", which is the one wrong answer this
        exists to avoid (§4.5).
        """
        async with await self._mkclient() as client:
            async def fill(node: dict, depth: int) -> dict:
                gid = str(node.get("id") or "")
                if not gid:
                    return node
                node["views"] = _items(await self._get(
                    client, f"/api/rest/v1/viewGroups/{gid}/views"))
                subs = _items(await self._get(
                    client, f"/api/rest/v1/viewGroups/{gid}/viewGroups"))
                if depth >= max_depth and subs:
                    raise MilestoneError(
                        f"viewGroups nested deeper than {max_depth} under {gid}")
                node["viewGroups"] = [await fill(s, depth + 1)
                                      for s in subs if isinstance(s, dict)]
                return node

            top = _items(await self._get(client, "/api/rest/v1/viewGroups"))
            return [await fill(g, 0) for g in top if isinstance(g, dict)]

    async def hardware_tasks(self, hardware_id: str) -> list[str]:
        """Task ids this hardware advertises — ``GET /hardware/{id}?tasks``.

        The capability check that has to happen before any invocation. Task
        availability is per hardware and depends on the driver, so "the docs
        list it" is not evidence this device offers it.
        """
        hardware_id = self._guid_or_raise(hardware_id, "hardware_tasks")
        async with await self._mkclient() as client:
            body = await self._get(client, f"/api/rest/v1/hardware/{hardware_id}?tasks")
        return [str(t.get("id")) for t in (body.get("tasks") or [])
                if isinstance(t, dict) and t.get("id")]

    async def update_hardware(self, hardware_id: str) -> tuple[int, str]:
        """Ask Milestone to re-detect a camera — the ``UpdateHardware`` task.

        **The only non-GET in this client** besides the OAuth token, and the
        only write NetMon makes to Milestone (owner sign-off 2026-09-09).

        Why it exists: `hardwareDriverSettings.firmwareVersion` is a *cache*. It
        does not move when a camera is flashed — 50 cameras reported 7.93.0024
        from their own APIs while Milestone still said 7.10.0074 hours later.

        The invocation form is from the vendor reference: a task is a **query
        parameter**, not a path segment —

            POST /api/rest/v1/hardware/{id}?task=UpdateHardware

        Getting that wrong is not a harmless 404. The path form
        ``/recordingServers/{rs}/hardware/{hw}/tasks/UpdateHardware`` makes the
        gateway's managed handler die with ``0x800703e9``
        (ERROR_STACK_OVERFLOW) — an IIS 500 per request, i.e. we crash a worker
        request on the customer's Management Server. It was tried live on
        2026-09-09 and must not be tried again.

        Which is why this **discovers before it acts**. `UpdateHardware` is not
        universally available: on this estate (XProtect 25.2) no hardware
        advertises it — 23 records across 7 driver strings offer only
        ReadPasswordHardware, ChangePasswordHardware, MoveHardware and
        ReplaceHardware. So the honest outcome here is a refusal naming what the
        device actually offers, not a request the server cannot route.

        Returns ``(http_status, body_text)``. **Never retried**: a task that
        timed out may still be running.
        """
        hardware_id = self._guid_or_raise(hardware_id, "update_hardware")
        available = await self.hardware_tasks(hardware_id)
        if TASK_UPDATE_HARDWARE not in available:
            raise MilestoneTaskUnavailable(
                f"Milestone does not offer {TASK_UPDATE_HARDWARE} on hardware "
                f"{hardware_id}; it advertises {available or ['nothing']}. "
                "Not sending the request — the wrong URL form crashes the "
                "gateway rather than 404ing.")
        path = f"/api/rest/v1/hardware/{hardware_id}?task={TASK_UPDATE_HARDWARE}"
        async with await self._mkclient() as client:
            try:
                resp = await client.post(
                    path, json={},
                    headers={"Authorization": f"Bearer {await self.bearer_token()}",
                             "Accept": "application/json",
                             "Content-Type": "application/json"})
            except httpx.HTTPError as exc:
                raise MilestoneError(
                    f"Milestone {type(exc).__name__} on {TASK_UPDATE_HARDWARE}: "
                    f"{str(exc) or 'no detail'}") from exc
        return resp.status_code, (resp.text or "")[:2000]

    @staticmethod
    def _guid_or_raise(value: str, who: str) -> str:
        """Milestone ids are GUIDs; anything reaching a URL path must look like one."""
        value = (value or "").strip()
        if not _GUID.fullmatch(value):
            raise MilestoneError(f"{who} needs a Milestone hardware GUID, got {value!r}")
        return value

    async def hardware(self) -> list[dict]:
        """Hardware (a camera's physical host) → model and network address.

        Cameras link to hardware through ``camera.relations.parent``, **not** a
        ``hardwareId`` field — ``/cameras`` does not return one (confirmed live
        2026-07-28; the previous docstring asserted otherwise and the collector's
        lookup was built on it, which is why ``cameras.ip`` was always NULL).

        Carries no MAC, serial or firmware despite the name suggesting a
        physical device — those are one resource deeper, in
        :meth:`hardware_driver_settings`.

        Uses a longer timeout than the other calls: this is ~2,500 records and
        the default 30s reliably hit ``httpx.ReadTimeout`` on the live gateway.
        The short default stays everywhere else so an ordinary failure is still
        fast.
        """
        async with httpx.AsyncClient(base_url=self._base, timeout=HARDWARE_TIMEOUT,
                                     verify=self._verify) as client:
            data = await self._get(client, "/api/rest/v1/hardware")
        return _items(data)
