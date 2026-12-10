from __future__ import annotations

import asyncio
import contextlib
import hmac
import ipaddress
import logging
import time
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

from apctl import __version__
from apctl.alerts import Alert, AlertManager
from apctl.client_actions import kick_client
from apctl.config_diff import NETWORK_MARKER, config_diff
from apctl.deploy_history import count_results, deploy_status, group_fingerprint, record_deploy
from apctl.deploy_service import deploy_group
from apctl.history import History
from apctl.metrics import apply_syslog, render_metrics
from apctl.telemetry import Telemetry
from apctl.firmware_service import (
    FirmwareError,
    FirmwareImage,
    flash_host,
    image_for_board,
    inspect_host,
    load_manifest,
)
from apctl.models import ALERT_CHANNELS, ClientInfo, RateLimit, RootConfig, SyslogTarget
from apctl.ntp_service import ChronyManager
from apctl import rf_api
from apctl.rf_service import RfManager
from apctl.stream_service import StreamManager
from apctl.poll_service import poll_all
from apctl.scripts_service import list_scripts
from apctl.settings import Settings, cors_list
from apctl.ssh_runner import SshConfig
from apctl.status_service import build_activity, build_status
from apctl.store import ConfigStore
from apctl.ssh_runner import run_cmd, scp_upload, ssh_exec
from apctl.uci_import import parse_uci_export
from apctl.validation import mac_address, safe_ident

log = logging.getLogger("apctl")

# Reject request bodies larger than this (memory-exhaustion guard).
MAX_BODY_BYTES = 1 * 1024 * 1024


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_store(request: Request) -> ConfigStore:
    return request.app.state.store


def _state_dir(settings: Settings) -> Path:
    return settings.resolved_state_dir()


def _ssh_cfg(settings: Settings) -> SshConfig:
    return SshConfig(
        strict=settings.ssh_strict,
        known_hosts=settings.resolved_state_dir() / "known_hosts",
        # Shared connections: commands to an AP reuse its status stream.
        control_dir=settings.resolved_state_dir() / "ssh",
    )


def resolve_bind(settings: Settings) -> tuple[str, int]:
    """Return (host, port) to bind, failing closed on unsafe exposure.

    A non-loopback bind with no API key and no explicit opt-out is refused so
    the service never comes up unauthenticated on a reachable interface.
    """
    host = settings.host
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host.lower() in ("localhost", "localhost.localdomain")
    if not loopback and not settings.api_key and not settings.allow_insecure_bind:
        raise RuntimeError(
            f"Refusing to bind {host}:{settings.port} with no APCTRL_API_KEY set. "
            "Set APCTRL_API_KEY, bind 127.0.0.1, or (only if exposure is controlled "
            "externally) set APCTRL_ALLOW_INSECURE_BIND=1."
        )
    return host, settings.port


async def require_api_key(
    request: Request,
    x_api_key: Annotated[str | None, Header()] = None,
) -> None:
    settings: Settings = request.app.state.settings
    if settings.api_key and not hmac.compare_digest(x_api_key or "", settings.api_key):
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key")


router = APIRouter(prefix="/api/v1", dependencies=[Depends(require_api_key)])


@router.get("/status")
async def api_status(
    request: Request,
    include_secrets: bool = Query(False),
) -> dict:
    settings = get_settings(request)
    cfg = get_store(request).load()
    return build_status(cfg, state_dir=_state_dir(settings), include_secrets=include_secrets)


@router.get("/hosts/{section}/activity")
async def api_activity(request: Request, section: str) -> dict:
    settings = get_settings(request)
    cfg = get_store(request).load()
    for h in cfg.hosts:
        if h.id == section:
            return build_activity(h, state_dir=_state_dir(settings))
    raise HTTPException(404, "Unknown host section")


@router.get("/scripts")
async def api_scripts(request: Request) -> dict:
    scripts_dir = get_settings(request).bundle_path / "scripts"
    return list_scripts(scripts_dir)


def _strip_config_secrets(data: dict) -> dict:
    for h in data.get("hosts", []):
        if "password" in h:
            h["password"] = ""
    for w in data.get("wifis", []):
        if "key" in w:
            w["key"] = ""
    alerts = data.get("alerts")
    if isinstance(alerts, dict):
        for section, field in (("webhook", "header"), ("ntfy", "token"), ("email", "password")):
            inner = alerts.get(section)
            if isinstance(inner, dict) and field in inner:
                inner[field] = ""
    return data


@router.get("/config")
async def api_get_config(request: Request, include_secrets: bool = Query(False)) -> dict:
    data = get_store(request).load().model_dump(by_alias=True, mode="json")
    if not include_secrets:
        return _strip_config_secrets(data)
    return data


def _preserve_secrets(incoming: RootConfig, current: RootConfig) -> None:
    """Carry stored secrets forward when the client sends a blank value.

    The UI (and other clients) may hold a secret-stripped copy of the config; a
    blank password/key on save means "unchanged", not "erase", so a stripped GET
    can never wipe stored credentials on the next PUT.
    """
    old_hosts = {h.id: h for h in current.hosts}
    for h in incoming.hosts:
        if not h.password and old_hosts.get(h.id) and old_hosts[h.id].password:
            h.password = old_hosts[h.id].password
    old_wifis = {w.id: w for w in current.wifis}
    for w in incoming.wifis:
        if not w.key and old_wifis.get(w.id) and old_wifis[w.id].key:
            w.key = old_wifis[w.id].key
    # Notification secrets: a blank value means "unchanged", like passwords.
    old_alerts = current.alerts
    for section, field in (("webhook", "header"), ("ntfy", "token"), ("email", "password")):
        new_inner = getattr(incoming.alerts, section)
        old_inner = getattr(old_alerts, section)
        if not getattr(new_inner, field) and getattr(old_inner, field):
            setattr(new_inner, field, getattr(old_inner, field))


@router.put("/config")
async def api_put_config(request: Request, body: RootConfig) -> dict:
    store = get_store(request)
    _preserve_secrets(body, store.load())
    store.save(body)
    telemetry: Telemetry | None = getattr(request.app.state, "telemetry", None)
    if telemetry is not None:
        telemetry.settings = body.history
        telemetry.aliases = {c.mac: c.alias for c in body.clients if c.alias}
        telemetry.event("config_saved", "Configuration saved")
    ntp: ChronyManager | None = getattr(request.app.state, "ntp", None)
    if ntp is not None:
        await ntp.apply(body.ntp, body.hosts)
    apply_syslog(body.observability.syslog)
    streams: StreamManager | None = getattr(request.app.state, "streams", None)
    if streams is not None:
        streams.reconcile(body)
    return {"ok": True}


@router.get("/ntp")
async def api_ntp(request: Request) -> dict:
    """The controller's NTP relay: mode, chronyd state and sync, and what APs are told."""
    ntp: ChronyManager | None = getattr(request.app.state, "ntp", None)
    if ntp is None:
        return {"mode": None, "available": False, "running": False}
    return await ntp.status()


@router.post("/alerts/test")
async def api_alerts_test(request: Request, channel: str = Query("webhook")) -> dict:
    """Send one test notification through a configured channel."""
    if channel not in ALERT_CHANNELS:
        raise HTTPException(400, f"channel must be one of {', '.join(ALERT_CHANNELS)}")
    cfg = get_store(request).load()
    manager: AlertManager | None = getattr(request.app.state, "alerts", None)
    if manager is None:
        raise HTTPException(503, "Alerts are not running")
    alert = Alert(
        "test", "AP Controller: test notification",
        "This is a test notification from AP Controller.", severity="info",
    )
    ok, failed = await manager.notifier.send(cfg.alerts, alert, [channel])
    return {"ok": ok, "failed": failed}


@router.get("/additional-script", response_class=PlainTextResponse)
async def api_get_additional_script(request: Request) -> str:
    return get_store(request).load().additional_script


@router.put("/additional-script", response_class=PlainTextResponse)
async def api_put_additional_script(request: Request) -> str:
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        raise HTTPException(413, "Request body too large")
    body = raw.decode("utf-8")
    store = get_store(request)

    def fn(c: RootConfig) -> RootConfig:
        c.additional_script = body
        return c

    store.mutate(fn)
    return body


@router.post("/poll")
async def api_poll(request: Request) -> dict:
    settings = get_settings(request)
    lock: asyncio.Lock = request.app.state.poll_lock
    if lock.locked():
        raise HTTPException(409, "A poll is already in progress")
    async with lock:
        cfg = get_store(request).load()
        await poll_all(
            cfg,
            bundle_path=settings.bundle_path,
            state_dir=_state_dir(settings),
            ssh_cfg=_ssh_cfg(settings),
            telemetry=getattr(request.app.state, "telemetry", None),
        )
        request.app.state.last_poll = time.monotonic()
    return {"ok": True}


@router.post("/groups/{group_id}/deploy")
async def api_deploy(
    request: Request,
    group_id: str,
    verbose: bool = Query(True),
) -> dict:
    settings = get_settings(request)
    cfg = get_store(request).load()
    group = next((g for g in cfg.groups if g.id == group_id), None)
    if not group:
        raise HTTPException(404, "Unknown group")
    lock: asyncio.Lock = request.app.state.deploy_lock
    if lock.locked():
        raise HTTPException(409, "A deploy is already in progress")
    async with lock:
        out = await deploy_group(
            cfg,
            group,
            bundle_path=settings.bundle_path,
            state_dir=_state_dir(settings),
            ssh_cfg=_ssh_cfg(settings),
            verbose=verbose,
        )
        ok, total = count_results(out) if verbose else (None, None)
        record_deploy(
            _state_dir(settings),
            group.id,
            fingerprint=group_fingerprint(cfg, group),
            ok=ok,
            total=total,
        )
        telemetry: Telemetry | None = getattr(request.app.state, "telemetry", None)
        if telemetry is not None and ok is not None and total:
            succeeded = ok == total
            telemetry.event(
                "deploy_ok" if succeeded else "deploy_failed",
                f"Deploy of {group.name or group.id}: {ok}/{total} APs succeeded",
                severity="info" if succeeded else "warning",
                data={"group": group.id, "ok": ok, "total": total},
            )
    return {"stdout": out, "stderr": ""}


@router.get("/deploys")
async def api_deploys(request: Request) -> dict:
    """Per-group last deploy time/result and whether saved config differs from it."""
    settings = get_settings(request)
    cfg = get_store(request).load()
    return {"groups": deploy_status(cfg, _state_dir(settings))}


# -- history, events and clients ----------------------------------------------

HISTORY_RANGES = {"1h": 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400, "1y": 365 * 86400}


def _history_window(range_: str) -> tuple[int, int, int]:
    """(since, until, resolution) for a range name, matching retention."""
    span = HISTORY_RANGES.get(range_)
    if span is None:
        raise HTTPException(400, f"range must be one of {', '.join(HISTORY_RANGES)}")
    until = int(time.time())
    # Raw samples live 48 h, 5-minute rollups 30 days, hourly rollups a year.
    res = 3600 if span > 30 * 86400 else 300 if span > 48 * 3600 else 60
    return until - span, until, res


def _history(request: Request) -> History:
    return request.app.state.history


@router.get("/events")
async def api_events(
    request: Request,
    since: int = Query(0, ge=0),
    kind: str | None = None,
    host: str | None = None,
    mac: str | None = None,
    limit: int = Query(200, ge=1, le=2000),
) -> dict:
    return {"events": _history(request).events(since=since, kind=kind, host=host, mac=mac, limit=limit)}


@router.get("/hosts/{host_id}/history")
async def api_host_history(
    request: Request,
    host_id: str,
    range_: str = Query("24h", alias="range"),
) -> dict:
    cfg = get_store(request).load()
    if not any(h.id == host_id for h in cfg.hosts):
        raise HTTPException(404, "Unknown host")
    since, until, res = _history_window(range_)
    return {
        "host": host_id,
        "range": range_,
        "res": res,
        "samples": _history(request).ap_history(host_id, since, until, res),
    }


@router.get("/clients")
async def api_clients(
    request: Request,
    state: str = Query("known", pattern="^(connected|known)$"),
    q: str = "",
    limit: int = Query(500, ge=1, le=2000),
) -> dict:
    return {"clients": _history(request).clients(state=state, q=q, limit=limit)}


@router.get("/clients/{mac}")
async def api_client(request: Request, mac: str) -> dict:
    h = _history(request)
    client = h.client(mac)
    if client is None:
        raise HTTPException(404, "Unknown client")
    m = client["mac"]
    return {"client": client, "sessions": h.sessions(m), "roams": h.roams(m)}


@router.get("/clients/{mac}/history")
async def api_client_history(
    request: Request,
    mac: str,
    range_: str = Query("24h", alias="range"),
) -> dict:
    h = _history(request)
    client = h.client(mac)
    if client is None:
        raise HTTPException(404, "Unknown client")
    since, until, _ = _history_window(range_)
    return {"mac": client["mac"], "range": range_, "samples": h.client_history(mac, since, until)}


class ClientInfoBody(BaseModel):
    alias: str | None = None
    note: str | None = None
    blocked: bool | None = None
    rate_limit: RateLimit | None = None


async def _kick_client(request: Request, mac: str, ban_secs: int) -> list[dict]:
    """Kick ``mac`` from the APs that list it (or all enabled APs)."""
    settings = get_settings(request)
    cfg = get_store(request).load()
    listed: set[str] = set()
    for h in build_status(cfg, state_dir=_state_dir(settings))["hosts"]:
        for band in ("2g", "5g", "6g"):
            for c in h.get(f"clientslist{band}") or []:
                if str(c.get("mac", "")).lower() == mac:
                    listed.add(h["section"])
    targets = [h for h in cfg.hosts if h.id in listed] or [h for h in cfg.hosts if h.enabled]
    return await kick_client(targets, mac, ban_secs=ban_secs, ssh_cfg=_ssh_cfg(settings))


@router.post("/clients/{mac}/kick")
async def api_kick_client(
    request: Request,
    mac: str,
    ban_secs: int = Query(0, ge=0, le=86400),
) -> dict:
    """Deauthenticate a client (optionally banning it for a while)."""
    try:
        m = mac_address(mac)
    except ValueError as e:
        raise HTTPException(400, str(e))
    results = await _kick_client(request, m, ban_secs)
    telemetry: Telemetry | None = getattr(request.app.state, "telemetry", None)
    if telemetry is not None:
        telemetry.event(
            "kick", f"Kicked {m}" + (f" (banned {ban_secs} s)" if ban_secs else ""),
            mac=m, data={"results": results},
        )
    return {"results": results}


@router.put("/clients/{mac}/info")
async def api_put_client_info(request: Request, mac: str, body: ClientInfoBody) -> dict:
    """Set a client's alias, note or blocked flag (blocking kicks it at once)."""
    try:
        m = mac_address(mac)
    except ValueError as e:
        raise HTTPException(400, str(e))
    store = get_store(request)

    def fn(c: RootConfig) -> RootConfig:
        cur = next((x for x in c.clients if x.mac == m), None)
        entry = ClientInfo(
            mac=m,
            alias=body.alias if body.alias is not None else (cur.alias if cur else ""),
            note=body.note if body.note is not None else (cur.note if cur else ""),
            blocked=body.blocked if body.blocked is not None else (cur.blocked if cur else False),
            rate_limit=body.rate_limit
            if body.rate_limit is not None
            else (cur.rate_limit if cur else RateLimit()),
        )
        c.clients = [x for x in c.clients if x.mac != m] + [entry]
        return c

    try:
        cfg = store.mutate(fn)
    except ValidationError as e:
        raise HTTPException(422, str(e)) from e
    telemetry: Telemetry | None = getattr(request.app.state, "telemetry", None)
    if telemetry is not None:
        telemetry.aliases = {c.mac: c.alias for c in cfg.clients if c.alias}
    entry = next(c for c in cfg.clients if c.mac == m)
    results: list[dict] = []
    if entry.blocked and (body.blocked is True):
        results = await _kick_client(request, m, 86400)
        if telemetry is not None:
            telemetry.event(
                "block", f"Blocked {entry.alias or m} (banned 24 h)", mac=m,
                data={"results": results},
            )
    return {"ok": True, "client": entry.model_dump(), "results": results}


@router.delete("/clients/{mac}/info")
async def api_delete_client_info(request: Request, mac: str) -> dict:
    try:
        m = mac_address(mac)
    except ValueError as e:
        raise HTTPException(400, str(e))

    def fn(c: RootConfig) -> RootConfig:
        c.clients = [x for x in c.clients if x.mac != m]
        return c

    cfg = get_store(request).mutate(fn)
    telemetry: Telemetry | None = getattr(request.app.state, "telemetry", None)
    if telemetry is not None:
        telemetry.aliases = {c.mac: c.alias for c in cfg.clients if c.alias}
    return {"ok": True}


@router.get("/groups/{group_id}/config-diff")
async def api_group_config_diff(
    request: Request,
    group_id: str,
    host_id: str = Query(..., min_length=1),
) -> dict:
    """An AP's running Wi-Fi/network config against what this group deploys.

    Read-only: runs ``uci show wireless`` and ``uci show network`` over SSH.
    Rows pair the running config (left) with the controller's (right).
    """
    settings = get_settings(request)
    cfg = get_store(request).load()
    group = next((g for g in cfg.groups if g.id == group_id), None)
    if group is None:
        raise HTTPException(404, "Unknown group")
    if host_id not in group.host:
        raise HTTPException(400, "Host is not in this group")
    host = next((h for h in cfg.hosts if h.id == host_id), None)
    if host is None or not host.ipaddr or not host.username:
        raise HTTPException(400, "Host has no address or username")
    code, out, err = await ssh_exec(
        f"uci show wireless; echo {NETWORK_MARKER}; uci show network",
        user=host.username,
        host=host.ipaddr,
        port=host.port,
        use_key=host.usekeyfile,
        keyfile=Path(host.keyfile) if host.keyfile else None,
        password=host.password,
        cfg=_ssh_cfg(settings),
    )
    if code != 0:
        detail = (err or out).strip()[-300:] or f"ssh exited {code}"
        raise HTTPException(502, f"Could not read the AP config: {detail}")
    wireless, _, network = out.partition(NETWORK_MARKER)
    result = config_diff(cfg, group, host, wireless, network)
    return {"host": host.id, "host_name": host.name or host.id, **result}


@router.post("/hosts/{host_id}/ping")
async def api_ping(request: Request, host_id: str) -> dict:
    cfg = get_store(request).load()
    host = next((h for h in cfg.hosts if h.id == host_id), None)
    if not host:
        raise HTTPException(404, "Unknown host")
    if not host.ipaddr:
        raise HTTPException(400, "Host has no address")
    # host.ipaddr is model-validated (valid IP/hostname, no leading '-'), so it
    # cannot be reparsed as a ping option.
    code, out, err = await run_cmd(
        ["ping", "-4", "-c", "5", "-W", "1", host.ipaddr],
        timeout=20,
    )
    return {"code": code, "stdout": out, "stderr": err}


def _host_or_404(cfg: RootConfig, host_id: str):
    host = next((h for h in cfg.hosts if h.id == host_id), None)
    if not host:
        raise HTTPException(404, "Unknown host")
    if not host.ipaddr or not host.username:
        raise HTTPException(400, "Host has no address or username")
    return host


def _firmware_images(settings: Settings) -> list[FirmwareImage]:
    if not settings.firmware_dir:
        raise HTTPException(404, "Firmware flashing is not configured (APCTRL_FIRMWARE_DIR)")
    try:
        return load_manifest(settings.firmware_dir)
    except FirmwareError as e:
        raise HTTPException(500, str(e)) from e


@router.get("/hosts/{host_id}/firmware")
async def api_host_firmware(request: Request, host_id: str) -> dict:
    settings = get_settings(request)
    host = _host_or_404(get_store(request).load(), host_id)
    images = _firmware_images(settings)
    try:
        fw = await inspect_host(host, ssh_cfg=_ssh_cfg(settings))
    except FirmwareError as e:
        raise HTTPException(502, str(e)) from e
    image = image_for_board(images, fw.board_name)
    return {
        "board_name": fw.board_name,
        "model": fw.model,
        "release": fw.release,
        "managed_version": fw.managed_version,
        "available_version": image.version if image else None,
        "up_to_date": bool(image and fw.managed_version == image.version),
    }


@router.post("/hosts/{host_id}/firmware/flash")
async def api_host_firmware_flash(
    request: Request,
    host_id: str,
    force: bool = Query(False),
) -> dict:
    """Sysupgrade the host to the controller image for its board (settings kept)."""
    settings = get_settings(request)
    host = _host_or_404(get_store(request).load(), host_id)
    images = _firmware_images(settings)
    lock: asyncio.Lock = request.app.state.deploy_lock
    if lock.locked():
        raise HTTPException(409, "A deploy or flash is already in progress")
    async with lock:
        ssh_cfg = _ssh_cfg(settings)
        telemetry: Telemetry | None = getattr(request.app.state, "telemetry", None)
        try:
            fw = await inspect_host(host, ssh_cfg=ssh_cfg)
            image = image_for_board(images, fw.board_name)
            if not image:
                raise HTTPException(409, f"No controller image for board {fw.board_name}")
            if fw.managed_version == image.version and not force:
                raise HTTPException(409, f"Already running {image.version}")
            out = await flash_host(host, image, ssh_cfg=ssh_cfg)
        except FirmwareError as e:
            if telemetry is not None:
                telemetry.event(
                    "flash_failed", f"Firmware flash of {host.name or host.id} failed: {e}",
                    severity="warning", host=host.id,
                )
            raise HTTPException(502, str(e)) from e
        if telemetry is not None:
            telemetry.event(
                "flash_ok", f"Firmware flashed on {host.name or host.id}",
                host=host.id, data={"version": image.version},
            )
    return {"stdout": out, "stderr": ""}


class ScriptRunResult(BaseModel):
    stdout: str = ""
    stderr: str = ""


@router.post("/hosts/{host_id}/scripts/{script_name}/run", response_model=ScriptRunResult)
async def api_run_script(request: Request, host_id: str, script_name: str) -> ScriptRunResult:
    settings = get_settings(request)
    cfg = get_store(request).load()
    host = next((h for h in cfg.hosts if h.id == host_id), None)
    if not host:
        raise HTTPException(404, "Unknown host")
    # Reject anything that is not a plain script basename (blocks path traversal
    # and shell metacharacters reaching the remote `sh /tmp/<name>`).
    try:
        safe_ident(script_name, field="script_name", maxlen=128)
    except ValueError:
        raise HTTPException(400, "Invalid script name")
    script_path = settings.bundle_path / "scripts" / script_name
    if not script_path.is_file():
        raise HTTPException(404, "Unknown script")
    use_key = host.usekeyfile
    key_path = Path(host.keyfile) if host.keyfile else None
    pw = host.password
    ssh_cfg = _ssh_cfg(settings)
    rc, _, e1 = await scp_upload(
        script_path,
        f"/tmp/{script_name}",
        user=host.username,
        host=host.ipaddr,
        port=host.port,
        use_key=use_key,
        keyfile=key_path,
        password=pw,
        cfg=ssh_cfg,
    )
    if rc != 0:
        return ScriptRunResult(stderr=e1 or "scp failed")
    code, o2, e2 = await ssh_exec(
        f"sh /tmp/{script_name}",
        user=host.username,
        host=host.ipaddr,
        port=host.port,
        use_key=use_key,
        keyfile=key_path,
        password=pw,
        cfg=ssh_cfg,
    )
    err = e2 or ""
    if err:
        err = err.replace("Caution, skipping hostkey check for ", "")
    return ScriptRunResult(stdout=o2, stderr=err)


@router.get("/host-hints")
async def api_host_hints() -> dict:
    return {}


class UciImportBody(BaseModel):
    uci_text: str = Field(..., description="Contents of `uci export apcontroller`")


@router.post("/import/uci")
async def api_import_uci(request: Request, body: UciImportBody) -> dict:
    try:
        cfg = parse_uci_export(body.uci_text)
    except (ValueError, ValidationError) as e:
        raise HTTPException(422, f"Invalid UCI export: {e}")
    get_store(request).save(cfg)
    return {"ok": True, "hosts": len(cfg.hosts), "wifis": len(cfg.wifis), "groups": len(cfg.groups)}


async def _scheduler(app: FastAPI) -> None:
    """Keep one status stream per enabled AP, in line with the config.

    Workers reconnect on their own; this loop only picks up config changes
    made outside the API (and recovers from errors).
    """
    await asyncio.sleep(2)
    manager: StreamManager = app.state.streams
    while True:
        try:
            manager.reconcile(app.state.store.load())
        except asyncio.CancelledError:
            break
        except Exception:
            log.exception("stream scheduler error")
        await asyncio.sleep(15)


async def _rf_loop(app: FastAPI) -> None:
    """Radio management, once a minute: neighbour reports, radar fallback
    and the maintenance window (scan, plan, apply)."""
    await asyncio.sleep(20)
    while True:
        try:
            await app.state.rf.tick(app.state.store.load())
        except asyncio.CancelledError:
            break
        except Exception:
            log.exception("radio management error")
        await asyncio.sleep(60)


async def _alert_loop(app: FastAPI) -> None:
    """Re-evaluate duration conditions (AP offline, flapping, clock skew)."""
    manager: AlertManager = app.state.alerts
    while True:
        await asyncio.sleep(15)
        try:
            await manager.check()
        except Exception:
            log.exception("alert check failed")


async def _maintenance(app: FastAPI) -> None:
    """Roll up and prune the history database hourly."""
    telemetry: Telemetry = app.state.telemetry
    while True:
        await asyncio.sleep(3600)
        telemetry.maintenance()


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.last_poll = 0.0
    app.state.poll_lock = asyncio.Lock()
    app.state.deploy_lock = asyncio.Lock()
    settings: Settings = app.state.settings
    app.state.history = History(_state_dir(settings) / "history.db")
    app.state.telemetry = Telemetry(app.state.history, app.state.store.load().history)
    app.state.streams = StreamManager(
        bundle_path=settings.bundle_path,
        state_dir=_state_dir(settings),
        ssh_cfg=_ssh_cfg(settings),
        telemetry=app.state.telemetry,
    )
    app.state.poll_task = asyncio.create_task(_scheduler(app))
    app.state.maintenance_task = asyncio.create_task(_maintenance(app))
    app.state.alerts = AlertManager(
        app.state.telemetry, app.state.store.load, app.state.history, _state_dir(settings)
    )
    app.state.telemetry.listeners.append(app.state.alerts.on_event)
    app.state.alert_task = asyncio.create_task(_alert_loop(app))
    app.state.ntp = ChronyManager(_state_dir(settings))
    app.state.rf = RfManager(
        bundle_path=settings.bundle_path,
        state_dir=_state_dir(settings),
        ssh_cfg=_ssh_cfg(settings),
        event=app.state.telemetry.event,
    )
    app.state.rf_task = asyncio.create_task(_rf_loop(app))
    try:
        cfg = app.state.store.load()
        app.state.telemetry.aliases = {c.mac: c.alias for c in cfg.clients if c.alias}
        await app.state.ntp.apply(cfg.ntp, cfg.hosts)
        apply_syslog(cfg.observability.syslog)
    except Exception:
        log.exception("starting the NTP relay failed")
    yield
    app.state.poll_task.cancel()
    app.state.maintenance_task.cancel()
    app.state.alert_task.cancel()
    app.state.rf_task.cancel()
    for task in (app.state.poll_task, app.state.maintenance_task, app.state.alert_task, app.state.rf_task):
        with contextlib.suppress(asyncio.CancelledError):
            await task
    await app.state.streams.stop_all()
    await app.state.ntp.stop()
    apply_syslog(SyslogTarget())
    app.state.history.close()


router.include_router(rf_api.router)


async def _limit_body_size(request: Request, call_next):
    cl = request.headers.get("content-length")
    if cl is not None:
        try:
            if int(cl) > MAX_BODY_BYTES:
                return PlainTextResponse("Request body too large", status_code=413)
        except ValueError:
            return PlainTextResponse("Invalid Content-Length", status_code=400)
    return await call_next(request)


def _setup_logging() -> None:
    """Send the controller's own INFO messages (events, radio management) to
    stderr next to uvicorn's; without a handler Python drops everything below
    WARNING."""
    logger = logging.getLogger("apctl")
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s:     %(name)s: %(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)


def create_app(settings: Settings | None = None) -> FastAPI:
    _setup_logging()
    settings = settings or Settings()
    app = FastAPI(title="AP Controller", version=__version__, lifespan=lifespan)
    app.state.settings = settings
    app.state.store = ConfigStore(settings.config_path)

    app.middleware("http")(_limit_body_size)

    # Same-origin SPA needs no CORS; only enable it when explicit origins are
    # configured, and never combine a wildcard with credentials.
    origins = cors_list(settings.cors_origins)
    if origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=False,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok"}

    @app.get("/metrics")
    async def metrics(
        request: Request,
        x_api_key: Annotated[str | None, Header()] = None,
        authorization: Annotated[str | None, Header()] = None,
    ) -> PlainTextResponse:
        """Prometheus exposition. Authorized by the API key or the metrics token."""
        s: Settings = request.app.state.settings
        authorized = not s.api_key and not s.metrics_token
        if s.api_key and x_api_key and hmac.compare_digest(x_api_key, s.api_key):
            authorized = True
        if s.metrics_token and authorization and hmac.compare_digest(
            authorization, f"Bearer {s.metrics_token}"
        ):
            authorized = True
        if not authorized:
            return PlainTextResponse("Unauthorized", status_code=401)
        return PlainTextResponse(
            render_metrics(
                app.state.store.load(), _state_dir(s), include_clients=s.metrics_clients
            ),
            media_type="text/plain; version=0.0.4",
        )

    app.include_router(router)

    static = settings.static_dir
    if static and static.is_dir() and (static / "index.html").is_file():
        assets = static / "assets"
        if assets.is_dir():
            app.mount("/assets", StaticFiles(directory=assets), name="assets")

        @app.get("/")
        async def spa_index() -> FileResponse:
            return FileResponse(static / "index.html")

    return app


app = create_app()


def run() -> None:
    import uvicorn

    settings: Settings = app.state.settings
    host, port = resolve_bind(settings)
    uvicorn.run(app, host=host, port=port)
