"""FastAPI application factory + lifespan task supervisor.

Boot sequence (lifespan startup):
  1. load + validate config (fail loud on missing secrets)
  2. build the DB engine
  3. optionally apply pending migrations ([db] auto_migrate)
  4. build the session store
  5. start the supervised-task scaffold

Shutdown reverses (4)–(5): the supervisor cancels every task cleanly.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

WEB_DIR = Path(__file__).resolve().parent / "web"

from netmon import __version__, db, migrate
from netmon import settings as settings_engine
from netmon.api import (
    actions, alerts, auth_routes, automation, camera_ops, ddi, devices, events,
    health, history as history_api, nac, registry, search, settings, sites, status, summary,
    surveillance, switches, voip, wireless,
)
from netmon.auth.sessions import DbSessionStore, SessionStore
from netmon.engine.engine import AlertEngine
from netmon.history import HistorySampler
from netmon.reachability import ReachabilityDeriver
from netmon.collectors.ess_live import EssLive
from netmon.collectors.milestone import MilestoneCollector, MilestoneError
from netmon.collectors import milestone_agent
from netmon.collectors.milestone_agent_client import AgentError
from netmon.collectors.packetfence import PfCollector
from netmon.collectors.pf_client import PfError
from netmon.collectors.ddi_mac_check import DdiMacCheckCollector
from netmon.collectors.idrac import IdracCollector
from netmon.collectors.idrac_client import IdracError
from netmon.collectors.rconfig import RConfigCollector
from netmon.collectors.rconfig_client import RConfigError
from netmon.collectors.threecx import ThreeCxCollector
from netmon.collectors.threecx_client import ThreeCxError
from netmon.collectors.xiq import XiqCollector
from netmon.collectors.xiq_client import XiqError
from netmon.config import Config, load_config
from netmon.poller.poller import Poller
from netmon.poller.snmp_inventory import SnmpInventory
from netmon.supervisor import Supervisor, _heartbeat

log = logging.getLogger("netmon.app")


def configure_logging() -> None:
    """Give netmon's own loggers a level and a handler.

    uvicorn configures only the ``uvicorn*`` loggers and leaves the root at
    WARNING, so every INFO this codebase emits — sweep durations, per-pass
    progress, the collector timings you need to diagnose anything — was being
    dropped on the deployed box. docs/design/109 §4.1 asks the next agent to
    "turn on DEBUG for one full run"; until now there was no way to do that
    short of editing code, and no way to see INFO at all.

    Level comes from ``NETMON_LOG_LEVEL`` (default INFO), and
    ``NETMON_DEBUG_LOGGERS`` takes a comma-separated list of logger names to
    raise to DEBUG on their own — targeted tracing without drowning the journal:

        systemctl set-environment NETMON_DEBUG_LOGGERS=netmon.snmp_inventory

    SQLAlchemy is pinned at WARNING because its INFO level means "echo every
    statement", which is not what asking netmon for detail should mean.
    """
    level = os.environ.get("NETMON_LOG_LEVEL", "INFO").upper()
    netmon_log = logging.getLogger("netmon")
    netmon_log.setLevel(getattr(logging, level, logging.INFO))
    if not netmon_log.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
        netmon_log.addHandler(handler)
    # Propagation is left ON deliberately. Muting it stops duplicate lines if
    # something ever adds a root handler, but it also blindfolds every consumer
    # that listens at the root — pytest's caplog included — and a test that
    # cannot see a warning is worse than a line printed twice.
    for name in os.environ.get("NETMON_DEBUG_LOGGERS", "").split(","):
        if name.strip():
            logging.getLogger(name.strip()).setLevel(logging.DEBUG)
    logging.getLogger("sqlalchemy").setLevel(logging.WARNING)


def register_tasks(app: FastAPI, cfg: Config, engine) -> None:
    """Register supervised tasks once the engine exists (called in lifespan).

    Always runs the heartbeat self-task; adds the poller and enabled source
    collectors. A misconfigured source is logged and skipped, never fatal.
    """
    supervisor: Supervisor = app.state.supervisor
    supervisor.register("heartbeat", _heartbeat, interval_s=30.0, timeout_s=5.0)

    if cfg.poller.enabled and cfg.poller.in_process:
        poller = Poller(engine, cfg.poller)  # one instance → shared hysteresis state
        supervisor.register(
            "poller_ping", poller.run_ping,
            interval_s=cfg.poller.ping_interval_s, timeout_s=cfg.poller.ping_interval_s,
        )
        supervisor.register(
            "poller_snmp", poller.run_snmp,
            interval_s=cfg.poller.snmp_interval_s, timeout_s=cfg.poller.snmp_interval_s,
        )
        log.info("poller enabled: ping/%ss, snmp/%ss", cfg.poller.ping_interval_s, cfg.poller.snmp_interval_s)
    elif cfg.poller.enabled:
        # netmon-poller.service owns the sweeps (it has CAP_NET_RAW; this unit
        # must not). Registering here too would double-write device_state with a
        # second, independent hysteresis tracker.
        log.info("poller enabled but in_process=false — sweeps run in netmon-poller.service")

    if cfg.snmp_inventory.enabled:
        snmp_inv = SnmpInventory.from_config(engine, cfg)
        supervisor.register(
            "snmp_inventory", snmp_inv.run_guarded,
            interval_s=snmp_inv.interval_s, timeout_s=snmp_inv.timeout_s,
        )
        log.info("SNMP inventory sweeps enabled: base interval %ss", snmp_inv.interval_s)

    if cfg.source_enabled("xiq"):
        try:
            xiq = XiqCollector.from_config(engine, cfg)
        except XiqError as exc:
            log.error("XIQ collector not started: %s", exc)
        else:
            supervisor.register("xiq", xiq.run_guarded, interval_s=xiq.interval_s, timeout_s=xiq.timeout_s)
            log.info("XIQ collector enabled: status/%ss", xiq.interval_s)

    if cfg.source_enabled("packetfence"):
        try:
            pf = PfCollector.from_config(engine, cfg)
        except PfError as exc:
            log.error("PacketFence collector not started: %s", exc)
        else:
            # 10.3: the NAC API reads pf_nodes/snapshot_cache from the DB —
            # the old in-memory app.state.pf snapshot is gone.
            supervisor.register("packetfence", pf.run_guarded, interval_s=pf.interval_s, timeout_s=pf.timeout_s)
            log.info("PacketFence collector enabled: %ss", pf.interval_s)

    if cfg.source_enabled("milestone"):
        try:
            ms = MilestoneCollector.from_config(engine, cfg)
        except MilestoneError as exc:
            log.error("Milestone collector not started: %s", exc)
        else:
            supervisor.register("milestone", ms.run_guarded, interval_s=ms.interval_s, timeout_s=ms.timeout_s)
            log.info("Milestone collector enabled: %ss", ms.interval_s)

            # Live Events/State subscription (spec 20 S7). Default OFF: it is a
            # second writer of camera `source_status` and a socket held open for
            # hours, so it is a deliberate switch rather than something that
            # arrives with an upgrade. With it off, the 120s snapshot inside the
            # cycle above is unchanged and remains the only ESS reader.
            ms_settings = (cfg.sources.get("milestone").settings
                           if cfg.sources.get("milestone") else {})
            if ms.agent_state:
                # Spec 36: status comes from the Milestone agent only. The ESS
                # snapshot and live stream are off; drop their Status rows so
                # they do not sit there as failing forever.
                db.execute(engine, "DELETE FROM collector_health WHERE name IN "
                                   "('milestone_ess_snapshot', 'milestone_ess_live')")
                log.info("Milestone status source: agent (ESS snapshot and live stream off)")
            elif str(ms_settings.get("ess_live", "")).strip().lower() in ("1", "true", "yes", "on"):
                ess_live = EssLive.from_collector(engine, ms, ms_settings)
                app.state.ess_live = ess_live
                supervisor.register("milestone_ess_live", ess_live.run,
                                    interval_s=30.0, timeout_s=0.0, long_running=True)
                log.info("Milestone live ESS enabled: flush %ss, watchdog %ss "
                         "(camera source_status deltas)",
                         ess_live.flush_s, ess_live.watchdog_s)

    # Milestone agent on MIMON (spec 33). Default off. Writes its own tables,
    # recorder retention (spec 35), and — with `[milestone] state_source =
    # agent` — Milestone camera/recorder status (spec 36); otherwise shadow.
    if cfg.source_enabled("milestone_agent"):
        try:
            ma_records, ma_state = milestone_agent.build(engine, cfg)
        except AgentError as exc:
            log.error("Milestone agent ingestion not started: %s", exc)
        else:
            supervisor.register(ma_records.name, ma_records.run_guarded,
                                interval_s=ma_records.interval_s, timeout_s=ma_records.timeout_s)
            supervisor.register(ma_state.name, ma_state.run_guarded,
                                interval_s=ma_state.interval_s, timeout_s=ma_state.timeout_s)
            log.info("Milestone agent ingestion enabled: records %ss, state %ss",
                     ma_records.interval_s, ma_state.interval_s)

    if cfg.source_enabled("threecx"):
        try:
            tcx = ThreeCxCollector.from_config(engine, cfg)
        except ThreeCxError as exc:
            log.error("3CX collector not started: %s", exc)
        else:
            supervisor.register("threecx", tcx.run_guarded, interval_s=tcx.interval_s, timeout_s=tcx.timeout_s)
            log.info("3CX collector enabled: %ss", tcx.interval_s)

    if cfg.source_enabled("rconfig"):
        try:
            rc = RConfigCollector.from_config(engine, cfg)
        except RConfigError as exc:
            log.error("rConfig collector not started: %s", exc)
        else:
            supervisor.register("rconfig", rc.run_guarded, interval_s=rc.interval_s, timeout_s=rc.timeout_s)
            log.info("rConfig collector enabled: %ss", rc.interval_s)

    # Recorder hardware via iDRAC Redfish (spec 27) — the DVRs only, a narrow
    # carve-out from "servers stay in Zabbix". Default off.
    if cfg.source_enabled("idrac"):
        try:
            idr = IdracCollector.from_config(engine, cfg)
        except IdracError as exc:
            log.error("iDRAC collector not started: %s", exc)
        else:
            supervisor.register("idrac", idr.run_guarded, interval_s=idr.interval_s, timeout_s=idr.timeout_s)
            log.info("iDRAC collector enabled: %d host(s), %ss", len(idr.hosts), idr.interval_s)

    # Micetro is deliberately NOT registered here (owner, 2026-09-09; spec 21
    # §7b). It is the only source with no scheduled task: mirroring the address
    # space cost ~2,000 requests per sweep to answer questions nobody had asked
    # yet, so lookups are now on-demand via /api/ddi/resolve, and the
    # `MicetroCollector` survives only as a deliberate `--once` refresh for the
    # DHCP-scope table. `[micetro] enabled` therefore no longer means "poll" —
    # it means "NetMon may query Micetro at all".
    #
    # One scheduled exception (owner, 2026-12-09; spec 29): the nightly AP and
    # camera DHCP MAC check, ~523 GETs once a night, behind its own
    # `[micetro] mac_check_enabled` (default off).
    if cfg.source_enabled("micetro"):
        ms_settings = cfg.sources["micetro"].settings
        if str(ms_settings.get("mac_check_enabled", "false")).strip().lower() in ("1", "true", "yes", "on"):
            chk = DdiMacCheckCollector.from_config(engine, cfg)
            supervisor.register("ddi_mac_check", chk.run_guarded,
                                interval_s=chk.interval_s, timeout_s=chk.timeout_s)
            log.info("DHCP MAC check enabled: nightly at %02d:00", chk.hour)

    if cfg.engine.enabled:
        alert_engine = AlertEngine(engine, cfg.engine)
        supervisor.register("engine", alert_engine.run_guarded,
                            interval_s=alert_engine.interval_s, timeout_s=alert_engine.timeout_s)
        log.info("alert engine enabled: %ss, shadow=%s", cfg.engine.interval_s, cfg.engine.shadow)

    if cfg.history.enabled:
        sampler = HistorySampler.from_config(engine, cfg)
        supervisor.register("history", sampler.run_guarded,
                            interval_s=sampler.interval_s, timeout_s=sampler.timeout_s)
        log.info("history sampler enabled: %ss, retain %dh",
                 cfg.history.interval_s, cfg.history.retention_hours)

    if cfg.automation.enabled:
        from netmon.automation.portmemory import PortMemory
        from netmon.automation.runner import WorkflowRunner

        # The sampler runs whenever the engine does, and is the reason the
        # engine can act at all: it records each powered device's access port
        # while the device is healthy, because a device that has gone down has
        # already aged out of the switch forwarding tables (spec 22 §2b).
        port_memory = PortMemory(engine, interval_s=cfg.automation.port_memory_interval_s)
        supervisor.register("port_memory", port_memory.run_guarded,
                            interval_s=port_memory.interval_s,
                            timeout_s=port_memory.timeout_s)

        def _action_enabled(key: str) -> bool:
            """G10, delegated to the same flags the operator-facing actions use.

            Deliberately not reimplemented inside the guards: an action that
            reads as disabled in Settings must not fire from a workflow.
            """
            if key in ("camera_reboot", "camera_firmware_update"):
                return bool(cfg.camera_ops.enabled)
            return bool(cfg.actions.enabled and getattr(cfg.actions, key, False))

        from netmon.api.camera_ops import _milestone_factory

        workflows = WorkflowRunner(engine, cfg.automation,
                                   action_enabled=_action_enabled,
                                   milestone_factory=_milestone_factory(cfg))
        supervisor.register("automation", workflows.run_guarded,
                            interval_s=workflows.interval_s, timeout_s=workflows.timeout_s)
        log.info("automation engine enabled: %ss (per-workflow enabled/shadow flags "
                 "still apply)", cfg.automation.interval_s)

    # Derives the reachability tier from source_status + ping. Pure DB, no
    # source calls, so it is always on: it cannot fail an integration and its
    # absence would leave the tier rules matching nothing at all.
    reach = ReachabilityDeriver(engine)
    supervisor.register("reachability", reach.run_guarded,
                        interval_s=reach.interval_s, timeout_s=reach.timeout_s)


@asynccontextmanager
async def lifespan(app: FastAPI):
    cfg: Config = app.state.config  # set by create_app before the app runs
    app.state.started_at = time.time()  # /api/netmon-status uptime
    app.state.engine = db.make_engine(cfg.db.url)

    if cfg.db.auto_migrate:
        applied = migrate.apply_migrations(app.state.engine)
        if applied:
            log.info("auto-migrate applied: %s", ", ".join(applied))

    # Settings overlay (spec 12): DB overrides on top of the file config.
    # base_config stays the pristine file view (the settings API needs it);
    # everything downstream — routes via get_config, tasks below — sees the
    # overlaid config. Fail-soft: no app_settings table => file config only.
    app.state.base_config = cfg
    cfg = settings_engine.overlay_config(cfg, app.state.engine)
    app.state.config = cfg

    # DB-backed sessions (migration 007): survive restarts, safe for
    # multi-worker uvicorn. If the table is missing (migrations not applied),
    # fall back to the in-process store and say so loudly — logins still work,
    # they just don't survive a restart.
    try:
        db.fetch_one(app.state.engine, "SELECT COUNT(*) FROM sessions")
        app.state.sessions = DbSessionStore(app.state.engine, ttl_seconds=cfg.web.session_ttl)
    except Exception:
        log.warning(
            "sessions table missing (apply migration 007) — using the "
            "in-process session store; sessions will not survive a restart"
        )
        app.state.sessions = SessionStore(ttl_seconds=cfg.web.session_ttl)

    if cfg.auth.saml_debug:
        log.warning(
            "[auth] saml_debug is ON: the SAML ACS dumps assertion attributes "
            "and issues NO session. Turn it off and restart once role mapping "
            "is done."
        )

    supervisor: Supervisor = app.state.supervisor
    register_tasks(app, cfg, app.state.engine)
    await supervisor.start()
    try:
        yield
    finally:
        await supervisor.stop()
        app.state.engine.dispose()


def create_app(
    config: Config | None = None,
    supervisor: Supervisor | None = None,
) -> FastAPI:
    """Build the app.

    ``config``/``supervisor`` are injectable for tests; production passes
    neither and the config is loaded from disk.
    """
    configure_logging()
    cfg = config or load_config()

    app = FastAPI(
        title="TCS NetMon",
        version=__version__,
        description="Federated network/wireless/voice/surveillance monitoring.",
        lifespan=lifespan,
    )
    app.state.config = cfg
    # Pristine file config; the lifespan overlays DB settings onto
    # app.state.config while the settings API reads/edits against this base.
    app.state.base_config = cfg
    # Bare supervisor; tasks are registered in the lifespan once the engine
    # exists (register_tasks). Tests may inject their own.
    app.state.supervisor = supervisor or Supervisor()
    # Serializes POST /api/settings/apply (config swap + supervisor restart).
    app.state.apply_lock = asyncio.Lock()

    app.include_router(health.router)
    app.include_router(auth_routes.router)
    app.include_router(auth_routes.page_router)
    app.include_router(devices.router)
    app.include_router(status.router)
    app.include_router(sites.router)
    app.include_router(summary.router)
    app.include_router(search.router)
    app.include_router(history_api.router)
    app.include_router(events.router)
    app.include_router(switches.router)
    app.include_router(wireless.router)
    app.include_router(surveillance.router)
    app.include_router(voip.router)
    app.include_router(registry.router)
    app.include_router(nac.router)
    app.include_router(ddi.router)
    app.include_router(alerts.router)
    app.include_router(settings.router)
    app.include_router(actions.router)
    app.include_router(automation.router)
    # Camera-hardware writes (spec 20 S8 / D11): admin-only, dry-run by default,
    # and refused outright unless [camera_ops] says otherwise. Registered after
    # surveillance so its /api/surveillance/* paths sit beside the read ones.
    app.include_router(camera_ops.router)

    # Static React UI (Phase 4), if built. Guarded so the app still boots when
    # the bundle is absent (fresh clone / API-only dev). Build with
    # `npm --prefix frontend ci && npm --prefix frontend run build`.
    ui_built = (WEB_DIR / "index.html").is_file()

    # Root → the UI (or /docs when the UI isn't built) so visiting the bare host
    # doesn't 404. Registered before the mount.
    @app.get("/", include_in_schema=False)
    def _root() -> RedirectResponse:
        return RedirectResponse(url="/ui/" if ui_built else "/docs")

    if ui_built:
        app.mount("/ui", StaticFiles(directory=WEB_DIR, html=True), name="ui")
    else:
        log.warning("UI bundle not found at %s; /ui disabled (run the frontend build)", WEB_DIR)

    return app
