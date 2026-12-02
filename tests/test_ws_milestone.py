"""Milestone ESS transport tests — no socket, no credentials, no live VMS."""

import asyncio
import json

import pytest

from netmon.collectors.milestone_client import MilestoneError
from netmon.collectors.ws_milestone import (
    PERMITTED_COMMANDS,
    EssProtocolError,
    ForbiddenCommand,
    MilestoneEss,
    send_command,
    ws_url,
)


class FakeConn:
    """Scripted ESS peer. Replies by commandId and can interleave events."""

    def __init__(self, *, interleave=None, fail_on=None, reply_extra=None):
        self.sent: list[dict] = []
        self._out: list[str] = []
        self._interleave = list(interleave or [])
        self._fail_on = fail_on
        self._reply_extra = reply_extra or {}

    async def send(self, raw):
        msg = json.loads(raw)
        self.sent.append(msg)
        # Unsolicited event frames arrive before the reply — the reader must
        # skip them rather than mistake one for its answer.
        while self._interleave:
            self._out.append(self._interleave.pop(0))
        reply = {"commandId": msg["commandId"], "success": True}
        if msg["command"] == "startSession":
            reply["sessionId"] = "SESSION-FAKE"
        if self._fail_on == msg["command"]:
            reply = {"commandId": msg["commandId"], "success": False, "error": "nope"}
        reply.update(self._reply_extra.get(msg["command"], {}))
        self._out.append(json.dumps(reply))

    async def recv(self):
        if self._out:
            return self._out.pop(0)
        await asyncio.sleep(3600)  # nothing more to say


class FakeClient:
    """Stands in for MilestoneClient without any credential."""

    base_url = "https://vms.example.invalid"
    verify_ssl = True

    def __init__(self):
        self.token_calls = 0

    async def bearer_token(self):
        self.token_calls += 1
        return "FAKE-TOKEN"


def test_ws_url_derivation():
    # The path carries a version segment. Without it the gateway 404s at the
    # HTTP upgrade, before any ESS command is sent (confirmed live 2026-09-04).
    assert ws_url("https://h") == "wss://h/api/ws/events/v1"
    assert ws_url("http://h") == "ws://h/api/ws/events/v1"
    assert ws_url("https://h", "/x") == "wss://h/x"
    with pytest.raises(MilestoneError):
        ws_url("ftp://h")


def test_handshake_sends_exactly_the_three_permitted_verbs_in_order():
    ess = MilestoneEss(FakeClient())
    conn = FakeConn()
    asyncio.run(ess.handshake(conn))

    assert [m["command"] for m in conn.sent] == [
        "startSession", "addSubscription", "getState",
    ]
    # commandIds are monotonic, and the session is threaded through.
    assert [m["commandId"] for m in conn.sent] == [1, 2, 3]
    assert ess.session_id == "SESSION-FAKE"
    assert conn.sent[1]["sessionId"] == "SESSION-FAKE"


def test_no_verb_outside_the_permitted_set_can_be_sent():
    """The read-only rule is enforced in code, not just in the spec.

    A docs-only rule is one careless commit away from being broken, and this
    one is a charter invariant (CLAUDE.md §4.1).
    """
    conn = FakeConn()
    for forbidden in ("setState", "ptzMove", "startRecording", "deleteCamera", "removeSubscription"):
        with pytest.raises(ForbiddenCommand):
            asyncio.run(send_command(conn, {"command": forbidden, "commandId": 1}))
    assert conn.sent == []          # nothing reached the wire
    assert "setState" not in PERMITTED_COMMANDS


def test_reply_matching_skips_interleaved_event_frames():
    """The server pushes events between request and reply."""
    conn = FakeConn(interleave=[
        json.dumps({"eventType": "CameraStateChanged"}),
        "not json at all",
        json.dumps(["a", "list", "not", "an", "object"]),
    ])
    reply = asyncio.run(send_command(conn, {"command": "getState", "commandId": 7}))
    assert reply["commandId"] == 7


def test_rejected_handshake_raises_so_ws_treats_it_as_a_failed_connection():
    ess = MilestoneEss(FakeClient())
    with pytest.raises(EssProtocolError, match="addSubscription"):
        asyncio.run(ess.handshake(FakeConn(fail_on="addSubscription")))


def test_unfamiliar_but_successful_reply_shape_is_not_rejected():
    """ESS replies vary; only an explicit failure should fail."""
    ess = MilestoneEss(FakeClient())
    conn = FakeConn(reply_extra={
        "startSession": {"success": None, "status": "OK"},
        "addSubscription": {"success": None, "status": "OK"},
    })
    # success=None would be falsy, but an explicit OK status must win.
    conn._reply_extra["startSession"].pop("success")
    conn._reply_extra["addSubscription"].pop("success")
    asyncio.run(ess.handshake(conn))
    assert [m["command"] for m in conn.sent][0] == "startSession"


def test_observe_event_types_counts_without_interpreting():
    """The placeholder handler must never write state — it has no engine."""
    ess = MilestoneEss(FakeClient())

    async def feed():
        await ess.observe_event_types(json.dumps({"eventType": "CameraStateChanged"}))
        await ess.observe_event_types(json.dumps({"eventType": "CameraStateChanged"}))
        await ess.observe_event_types(json.dumps({"type": "HardwareOffline"}))
        await ess.observe_event_types("{{{ not json")
        await ess.observe_event_types(json.dumps([1, 2, 3]))
        await ess.observe_event_types(json.dumps({"nothing": "named"}))

    asyncio.run(feed())
    assert ess.event_types == {
        "CameraStateChanged": 2,
        "HardwareOffline": 1,
        "<unparseable>": 1,
        "<non-object>": 1,
        "<unnamed>": 1,
    }


def test_a_fresh_token_is_fetched_per_connect():
    """A reconnect after a long outage must not present an expired token."""
    client = FakeClient()
    ess = MilestoneEss(client)

    async def drive():
        # connect() is an async CM; entering it is what fetches the token. The
        # socket itself is never opened here — _ws_connect would need a server —
        # so assert on the token fetch, which happens first.
        gen = ess.connect()
        with pytest.raises(Exception):
            await gen.__aenter__()   # DNS/connect failure on .invalid
        return client.token_calls

    assert asyncio.run(drive()) == 1


def test_subscription_carries_filters_or_it_subscribes_to_nothing():
    """An unfiltered addSubscription is *accepted* and yields no events.

    Live on 2026-09-04 that produced a green handshake and 45 seconds of silence
    against 2,659 cameras — a success signal that meant nothing. The filter is
    what makes the stream a stream.
    """
    ess = MilestoneEss(FakeClient())
    conn = FakeConn()
    asyncio.run(ess.handshake(conn))

    sub = next(m for m in conn.sent if m["command"] == "addSubscription")
    assert sub["filters"], "addSubscription must carry filters"
    f = sub["filters"][0]
    assert f["modifier"] == "include"
    assert f["resourceTypes"] == ["cameras"]
    assert f["sourceIds"] == ["*"] and f["eventTypes"] == ["*"]


def test_getstate_reply_is_kept_because_it_is_the_snapshot():
    """The reply to getState *is* the state; it does not arrive as an event.

    The client used to send the command and discard the response, then wait for
    state that would never come.
    """
    ess = MilestoneEss(FakeClient())
    conn = FakeConn()
    asyncio.run(ess.handshake(conn))
    assert ess.initial_state is not None
    assert "commandId" in ess.initial_state


def test_frame_limit_is_raised_above_the_websockets_default():
    """This estate's snapshot is ~4 MB; the library default is 1 MiB and closes
    the socket with 1009 above it, which presents as a dropped connection."""
    ess = MilestoneEss(FakeClient())
    assert ess.max_frame_bytes >= 4 * 1024 * 1024


def test_open_timeout_is_raised_above_the_websockets_default(monkeypatch):
    """The library default is 10s and this gateway does not always answer in it.

    In the week to 2026-09-17 the 120s snapshot logged 1,230 `timed out during
    opening handshake` failures — 6% of cycles rising to 73% — while the Config
    API on the same host answered every one. Each timeout costs a cycle of live
    camera status for the whole estate, so the ceiling is a deliberate value and
    it must actually reach the library, not merely sit on the object.
    """
    seen: dict = {}

    class FakeCM:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *exc):
            return False

    def fake_connect(url, **kwargs):
        seen.update(kwargs)
        return FakeCM()

    monkeypatch.setattr("netmon.collectors.ws_milestone._ws_connect", fake_connect)
    ess = MilestoneEss(FakeClient())

    async def drive():
        async with ess.connect():
            pass

    asyncio.run(drive())
    assert ess.open_timeout >= 30.0
    assert seen["open_timeout"] == ess.open_timeout


def test_open_timeout_is_tunable_without_a_deploy(monkeypatch):
    """Handshake latency is a property of the VMS, so the ceiling is config."""
    seen: dict = {}

    class FakeCM:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(
        "netmon.collectors.ws_milestone._ws_connect",
        lambda url, **kwargs: (seen.update(kwargs), FakeCM())[1],
    )
    ess = MilestoneEss(FakeClient(), open_timeout=90.0)

    async def drive():
        async with ess.connect():
            pass

    asyncio.run(drive())
    assert seen["open_timeout"] == 90.0


# ── narrowed subscription (2026-12-02) ──────────────────────────────────────

class TypedClient(FakeClient):
    """FakeClient plus the Config API's /eventTypes."""

    TYPES = {"g-start": "CommunicationStarted", "g-err": "CommunicationError",
             "g-motion": "MotionStart", "g-cpu": "CPU Usage Normal",
             "g-gpu": "GPU Decoding Undefined"}

    def __init__(self):
        super().__init__()
        self.type_calls = 0

    async def event_types(self):
        self.type_calls += 1
        return [{"id": k, "name": v} for k, v in self.TYPES.items()]


def test_narrowed_subscription_lists_only_the_wanted_event_type_ids():
    """The wildcard is the firehose (~190 events/s live): each resource type
    gets its own filter carrying only the GUIDs whose names are wanted."""
    ess = MilestoneEss(TypedClient(), resource_types=("cameras", "recordingServers"),
                       wanted={"cameras": lambda n: n.startswith("Communication"),
                               "recordingServers": lambda n: n.startswith("CPU")})
    conn = FakeConn()
    asyncio.run(ess.handshake(conn))
    sub = next(m for m in conn.sent if m["command"] == "addSubscription")
    assert sub["filters"] == [
        {"modifier": "include", "resourceTypes": ["cameras"], "sourceIds": ["*"],
         "eventTypes": ["g-err", "g-start"]},
        {"modifier": "include", "resourceTypes": ["recordingServers"], "sourceIds": ["*"],
         "eventTypes": ["g-cpu"]},
    ]
    # Still exactly the three permitted verbs.
    assert [m["command"] for m in conn.sent] == ["startSession", "addSubscription", "getState"]


def test_a_resource_type_without_a_predicate_keeps_the_wildcard():
    ess = MilestoneEss(TypedClient(), resource_types=("cameras", "recordingServers"),
                       wanted={"cameras": lambda n: n == "CommunicationStarted"})
    f = asyncio.run(ess.filters())
    assert f[0]["eventTypes"] == ["g-start"] and f[1]["eventTypes"] == ["*"]


def test_a_filter_that_matches_nothing_refuses_rather_than_widening_or_going_silent():
    ess = MilestoneEss(TypedClient(), wanted={"cameras": lambda n: n == "Renamed in 2027"})
    conn = FakeConn()
    with pytest.raises(EssProtocolError, match="no Milestone event type"):
        asyncio.run(ess.handshake(conn))
    assert conn.sent == []          # failed before a session was even opened


def test_event_type_names_are_fetched_once_per_instance():
    client = TypedClient()
    ess = MilestoneEss(client, wanted={"cameras": lambda n: n == "CommunicationStarted"})
    asyncio.run(ess.handshake(FakeConn()))
    asyncio.run(ess.handshake(FakeConn()))      # a reconnect
    assert client.type_calls == 1


def test_probe_is_a_getstate_on_the_same_session_with_the_next_command_id():
    ess = MilestoneEss(FakeClient())
    conn = FakeConn()

    async def go():
        await ess.handshake(conn)
        return await ess.probe(conn)

    reply = asyncio.run(go())
    probe = conn.sent[-1]
    assert probe["command"] == "getState" and probe["sessionId"] == "SESSION-FAKE"
    assert probe["commandId"] == 4 and reply["commandId"] == 4


def test_a_rejected_probe_raises_so_the_stream_reconnects():
    ess = MilestoneEss(FakeClient())
    conn = FakeConn()

    async def go():
        await ess.handshake(conn)
        conn._fail_on = "getState"
        await ess.probe(conn)

    with pytest.raises(EssProtocolError, match="probe"):
        asyncio.run(go())
