from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
from pathlib import Path

from apctl import collect, dhcp_bindings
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
# Run the ucode collector; fall back to the shell agent when ucode or one of
# its modules is missing (stock or older firmware). The collector prints only
# at the very end, so a failed run leaves no partial output.
REMOTE_CMD = f"ucode /tmp/{COLLECTOR} 2>/dev/null || /tmp/{LEGACY_AGENT}"


def raw_path(basepath: Path, host: Host) -> Path:
    """Last raw collector output (format 4), kept for diagnostics."""
    return confine_path(basepath, f"{host.ipaddr}-{host.id}.raw.json")


def _write_private(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass


async def poll_host(host: Host, *, basepath: Path, agent_paths: list[Path], ssh_cfg: SshConfig) -> None:
    if not host.enabled or not host.ipaddr or not host.username:
        return
    use_key = host.usekeyfile
    key_path = Path(host.keyfile) if host.keyfile else None
    pw = host.password

    now = time.time()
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

    sem = asyncio.Semaphore(POLL_CONCURRENCY)
    per_host = _per_host_timeout(ssh_cfg)

    async def _one(h: Host) -> None:
        async with sem:
            try:
                await asyncio.wait_for(
                    poll_host(h, basepath=base, agent_paths=agent_paths, ssh_cfg=ssh_cfg),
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
