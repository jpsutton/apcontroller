from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
from pathlib import Path

import hashlib
import shlex

from apctl import collect, dhcp_bindings, ntp_service
from apctl.models import Host, RootConfig
from apctl.ssh_runner import SshConfig, scp_upload, ssh_exec
from apctl.validation import confine_path

# Cap the untrusted stdout a managed AP can push back, so a compromised/hostile
# AP cannot exhaust controller memory or disk via a giant agent payload.
MAX_AGENT_BYTES = 1024 * 1024
POLL_CONCURRENCY = 8


def _hour_bucket_ts(ts: float) -> int:
    dt = datetime.fromtimestamp(ts)
    floor = dt.replace(minute=0, second=0, microsecond=0)
    return int(floor.timestamp())


def _activity_append(basepath: Path, ipaddr: str, now_ts: float, val: int) -> None:
    line_ts = _hour_bucket_ts(now_ts)
    path = confine_path(basepath, f"{ipaddr}.txt")
    path.parent.mkdir(parents=True, exist_ok=True)
    line = f"{line_ts} {val}\n"
    existing = path.read_text(encoding="utf-8") if path.is_file() else ""
    if line.strip() not in {l.strip() for l in existing.splitlines()}:
        with path.open("a", encoding="utf-8") as f:
            if existing and not existing.endswith("\n"):
                f.write("\n")
            f.write(line)


def poll_state_path(basepath: Path, host: Host) -> Path:
    """Outcome of the most recent poll attempt (JSON: ts, ok, error)."""
    return confine_path(basepath, f"{host.ipaddr}-{host.id}.poll")


def _record_poll(basepath: Path, host: Host, now_ts: float, ok: bool, error: str = "") -> None:
    """Persist this attempt's outcome and its hourly reachability sample.

    The agent cache file only ever holds the last *successful* payload, so
    without this record a failed poll would be indistinguishable from a
    successful one until the cache aged out.
    """
    path = poll_state_path(basepath, host)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"ts": int(now_ts), "ok": ok, "error": error}), encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass
    _activity_append(basepath, host.ipaddr, now_ts, 1 if ok else 0)


def _per_host_timeout(ssh_cfg: SshConfig) -> float:
    # scp + ssh, each bounded by ssh_cfg.timeout, plus a little slack.
    return ssh_cfg.timeout * 2 + 10


COLLECTOR = "apctl-collect.uc"
LEGACY_AGENT = "apcontroller-agent"
NTP_SETUP = "apctl-ntp-setup"
# Re-check an AP's NTP config this often even when nothing changed (a
# sysupgrade can drop our custom service, someone can edit the AP...).
NTP_RECHECK_SECS = 3600
# After the AP could not reach the chosen server (or the script failed),
# try again this often; each failed probe costs the AP ~8 s.
NTP_RETRY_SECS = 600
# Run the ucode collector; fall back to the shell agent when ucode or one of
# its modules is missing (stock or older firmware). The collector prints only
# at the very end, so a failed run leaves no partial output.
REMOTE_CMD = f"ucode /tmp/{COLLECTOR} 2>/dev/null || /tmp/{LEGACY_AGENT}"


def raw_path(basepath: Path, host: Host) -> Path:
    """Last raw collector output (format 4), kept for diagnostics."""
    return confine_path(basepath, f"{host.ipaddr}-{host.id}.raw.json")


def ntp_state_path(basepath: Path, host: Host) -> Path:
    """Last NTP apply on this AP (JSON: key, ts, mode, servers, result)."""
    return confine_path(basepath, f"{host.ipaddr}-{host.id}.ntp")


def _read_json(path: Path) -> dict | None:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) else None


def _ntp_due(
    plan: tuple[str, list[str]] | None, key: str | None, state: dict | None, now: float, reconnected: bool
) -> tuple[str, list[str]] | None:
    """The plan to apply on this poll, or None.

    Mode "off" (plan None) leaves APs alone, except one this controller
    configured before: that one is returned to OpenWrt's defaults once.
    """
    if plan is None:
        managed = bool(state) and state.get("mode") in ("uci", "custom") and state.get("result") in (
            "changed",
            "unchanged",
        )
        return ("default", []) if managed else None
    if not state or state.get("key") != key or reconnected:
        return plan
    age = now - float(state.get("ts", 0))
    if state.get("result") not in ("changed", "unchanged"):
        return plan if age >= NTP_RETRY_SECS else None
    return plan if age >= NTP_RECHECK_SECS else None


async def _apply_ntp(host: Host, plan: tuple[str, list[str]], key: str, *, basepath: Path, kw: dict, ssh_cfg: SshConfig) -> None:
    cmd = " ".join(shlex.quote(x) for x in ["sh", f"/tmp/{NTP_SETUP}", plan[0], *plan[1]])
    code, out, _ = await ssh_exec(cmd, cfg=ssh_cfg, **kw)
    line = (out.strip().splitlines() or [""])[-1][:200] if code == 0 else f"error exit {code}"
    result = line.split(" ", 1)[0] if line else "error"
    state = {"key": key, "ts": int(time.time()), "mode": plan[0], "servers": plan[1], "result": result, "detail": line}
    _write_private(ntp_state_path(basepath, host), json.dumps(state))


def _write_private(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass


async def poll_host(
    host: Host,
    *,
    basepath: Path,
    agent_paths: list[Path],
    ssh_cfg: SshConfig,
    ntp_plan: tuple[str, list[str]] | None = None,
    ntp_key: str | None = None,
) -> None:
    if not host.enabled or not host.ipaddr or not host.username:
        return
    use_key = host.usekeyfile
    key_path = Path(host.keyfile) if host.keyfile else None
    pw = host.password

    now = time.time()
    prev = _read_json(poll_state_path(basepath, host))
    rc, _, _ = await scp_upload(
        agent_paths,
        "/tmp/",
        user=host.username,
        host=host.ipaddr,
        port=host.port,
        use_key=use_key,
        keyfile=key_path,
        password=pw,
        cfg=ssh_cfg,
    )
    if rc != 0:
        _record_poll(basepath, host, now, False, f"agent upload failed (exit {rc})")
        return
    remote = REMOTE_CMD if any(p.name == COLLECTOR for p in agent_paths) else f"/tmp/{LEGACY_AGENT}"
    code, out, _ = await ssh_exec(
        remote,
        user=host.username,
        host=host.ipaddr,
        port=host.port,
        use_key=use_key,
        keyfile=key_path,
        password=pw,
        cfg=ssh_cfg,
    )
    received_at = time.time()
    if code != 0 or not out.strip():
        # Keep the last good payload; the poll record marks it as stale.
        _record_poll(basepath, host, now, False, f"agent run failed (exit {code})")
        return
    # Untrusted output: cap it, then parse defensively.
    text = out[:MAX_AGENT_BYTES]
    try:
        doc = json.loads(text)
    except (ValueError, RecursionError):
        doc = None
    if not isinstance(doc, dict):
        _record_poll(basepath, host, now, False, "agent output is not a JSON object")
        return
    if doc.get("format") == collect.FORMAT:
        status = collect.normalize(doc, received_at)
        if status is None:
            _record_poll(basepath, host, now, False, "collector output is malformed")
            return
        _write_private(raw_path(basepath, host), text)
    else:
        status = doc  # legacy shell agent: already in the status shape
    _write_private(confine_path(basepath, f"{host.ipaddr}-{host.id}"), json.dumps(status))
    _record_poll(basepath, host, now, True)
    # Fold this AP's DHCP-snooped bindings into the controller-wide table.
    try:
        dhcp_bindings.merge(basepath, status, int(received_at))
    except (ValueError, OSError):
        pass

    # Point the AP's time sync at the controller's choice when it changed,
    # after a reconnect, and hourly. A failure here never fails the poll.
    if any(p.name == NTP_SETUP for p in agent_paths):
        reconnected = bool(prev) and prev.get("ok") is False
        due = _ntp_due(ntp_plan, ntp_key, _read_json(ntp_state_path(basepath, host)), now, reconnected)
        if due is not None:
            kw = {
                "user": host.username, "host": host.ipaddr, "port": host.port,
                "use_key": use_key, "keyfile": key_path, "password": pw,
            }
            key = ntp_key if due == ntp_plan and ntp_key else ntp_service.plan_key(due, "default")
            try:
                await _apply_ntp(host, due, key, basepath=basepath, kw=kw, ssh_cfg=ssh_cfg)
            except OSError:
                pass


async def poll_all(cfg: RootConfig, *, bundle_path: Path, state_dir: Path, ssh_cfg: SshConfig) -> None:
    base = state_dir
    base.mkdir(parents=True, exist_ok=True)
    try:
        base.chmod(0o700)
    except OSError:
        pass
    agent = bundle_path / LEGACY_AGENT
    if not agent.is_file():
        raise FileNotFoundError(f"Missing agent at {agent}")
    collector = bundle_path / COLLECTOR
    agent_paths = [collector, agent] if collector.is_file() else [agent]
    ntp_setup = bundle_path / NTP_SETUP
    ntp_plan = ntp_key = None
    if ntp_setup.is_file():
        agent_paths.append(ntp_setup)
        ntp_plan = ntp_service.ap_plan(cfg.ntp)
        if ntp_plan is not None:
            version = hashlib.sha256(ntp_setup.read_bytes()).hexdigest()[:12]
            ntp_key = ntp_service.plan_key(ntp_plan, version)

    sem = asyncio.Semaphore(POLL_CONCURRENCY)
    per_host = _per_host_timeout(ssh_cfg)

    async def _one(h: Host) -> None:
        async with sem:
            try:
                await asyncio.wait_for(
                    poll_host(
                        h, basepath=base, agent_paths=agent_paths, ssh_cfg=ssh_cfg,
                        ntp_plan=ntp_plan, ntp_key=ntp_key,
                    ),
                    timeout=per_host,
                )
            except (asyncio.TimeoutError, OSError) as e:
                # A single dead/hostile host must not wedge the others or the
                # scheduler; record the failure and skip it this cycle.
                reason = "timed out" if isinstance(e, asyncio.TimeoutError) else f"error: {e}"
                try:
                    _record_poll(base, h, time.time(), False, f"poll {reason}"[:200])
                except OSError:
                    pass

    # Run hosts concurrently (bounded) so one unreachable AP can't stall polling.
    await asyncio.gather(*(_one(h) for h in cfg.hosts))
